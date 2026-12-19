// Package frpcbridge 把 frp 客户端包成 gomobile 可绑定的最小接口。
//
// 设计约束（都来自线上实测与安全要求）：
//  1. 只有三个导出函数，参数与返回值都是 string，避免 gomobile 绑定复杂类型。
//  2. 配置以 TOML 文本写入 cacheDir 下 0700 目录、权限 0600，LoadClientConfig
//     解析到内存后**立即删除**，绝不等 Run 返回——隧道运行期间磁盘上不能留密钥。
//  3. 任何日志与错误都不得包含 TOML 原文、token 或 secret。
package frpcbridge

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/fatedier/frp/client"
	"github.com/fatedier/frp/pkg/config"
	"github.com/fatedier/frp/pkg/config/source"
	"github.com/fatedier/frp/pkg/util/log"
)

// StartConfig 由 Kotlin 侧以 JSON 传入，字段名与 /api/v1/bind/claim 的 tunnel 段一致。
type StartConfig struct {
	ServerAddr      string            `json:"server_addr"`
	ServerPort      int               `json:"server_port"`
	User            string            `json:"user"`
	Secret          string            `json:"secret"`
	Token           string            `json:"token"`
	TLS             bool              `json:"tls"`
	RemotePort      int               `json:"remote_port"`
	LocalIP         string            `json:"local_ip"`
	LocalPort       int               `json:"local_port"`
	ProxyMetadatas  map[string]string `json:"proxy_metadatas"`
	Metadatas       map[string]string `json:"metadatas"`
	CacheDir        string            `json:"cache_dir"`
	ReconnectSecond int               `json:"reconnect_seconds"`
}

type instance struct {
	cancel   context.CancelFunc
	done     chan struct{}
	mu       sync.Mutex
	err      string
	alive    bool
	cacheDir string
	start    time.Time
	relay    *relay
}

// relay 是本地 TCP 流量中继：frpc 连接 relay，relay 转发到真正的 hdc 端口。
//
// 为什么需要它：frps 未开启 dashboard/统计 API，服务端拿不到「服务端→客户端」的
// 真实代理流量；在客户端隧道层做一次透明中继即可精确统计本次连接的上/下行字节，
// 供连接页监测面板展示真实网速与流量曲线（纯转发，不改变任何协议行为）。
//
// 方向约定（以手机客户端视角）：
//   - 下行 = 服务端→客户端：frpc(relay 的 client 连接) → relay → hdc，计入 down
//   - 上行 = 客户端→服务端：hdc → relay → frpc，计入 up
type relay struct {
	listener net.Listener
	target   string
	port     int
	up       atomic.Int64
	down     atomic.Int64
}

func startRelay(target string) (*relay, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	addr, ok := ln.Addr().(*net.TCPAddr)
	if !ok {
		_ = ln.Close()
		return nil, errors.New("无法获取中继端口")
	}
	r := &relay{listener: ln, target: target, port: addr.Port}
	go r.serve()
	return r, nil
}

func (r *relay) serve() {
	for {
		client, err := r.listener.Accept()
		if err != nil {
			return
		}
		go r.handle(client)
	}
}

// countingWriter 在每次写入成功后立刻累加计数，保证连接存活期间也能读到实时速率
// （不能等 io.Copy 返回才统计——那样要等连接断开才有数）。
type countingWriter struct {
	dst     io.Writer
	counter *atomic.Int64
}

func (w *countingWriter) Write(p []byte) (int, error) {
	n, err := w.dst.Write(p)
	if n > 0 {
		w.counter.Add(int64(n))
	}
	return n, err
}

func (r *relay) handle(client net.Conn) {
	defer client.Close()
	upstream, err := net.DialTimeout("tcp", r.target, 5*time.Second)
	if err != nil {
		return
	}
	defer upstream.Close()
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		// client → upstream（hdc → frpc）：客户端上行
		_, _ = io.Copy(&countingWriter{dst: upstream, counter: &r.up}, client)
		if tcp, ok := upstream.(*net.TCPConn); ok {
			_ = tcp.CloseWrite()
		}
	}()
	go func() {
		defer wg.Done()
		// upstream → client（frpc → hdc）：服务端下行
		_, _ = io.Copy(&countingWriter{dst: client, counter: &r.down}, upstream)
		if tcp, ok := client.(*net.TCPConn); ok {
			_ = tcp.CloseWrite()
		}
	}()
	wg.Wait()
}

func (r *relay) close() {
	if r == nil || r.listener == nil {
		return
	}
	_ = r.listener.Close()
}

func (r *relay) counters() (int64, int64) {
	if r == nil {
		return 0, 0
	}
	return r.up.Load(), r.down.Load()
}

var (
	mu      sync.Mutex
	current *instance
)

// renderConfig 生成 frpc TOML 文本。保持未导出：gomobile 无法绑定结构体参数。
func renderConfig(cfg StartConfig) string {
	var b strings.Builder
	b.WriteString(fmt.Sprintf("serverAddr = %q\n", cfg.ServerAddr))
	b.WriteString(fmt.Sprintf("serverPort = %d\n", cfg.ServerPort))
	if cfg.User != "" {
		b.WriteString(fmt.Sprintf("user = %q\n", cfg.User))
	}
	// Gate 8F：纯插件模式（存在 metadatas.token / metadatas.secret）时忽略残留的全局 auth.token，
	// 否则新 frps（无静态 token）会报 "token in login doesn't match token from configuration"。
	pluginAuth := cfg.Metadatas["token"] != "" || cfg.Metadatas["secret"] != ""
	if cfg.Token != "" && !pluginAuth {
		b.WriteString("auth.method = \"token\"\n")
		b.WriteString(fmt.Sprintf("auth.token = %q\n", cfg.Token))
	}
	if cfg.TLS {
		b.WriteString("transport.tls.enable = true\n")
	}
	for _, key := range sortedKeys(cfg.Metadatas) {
		b.WriteString(fmt.Sprintf("metadatas.%s = %q\n", key, cfg.Metadatas[key]))
	}
	// 断网/切网后要能快速感知死连接：心跳 10 秒、超时 30 秒。
	// 心跳调优：35s/90s。移动网络下太短会频繁唤醒 5G 基带（耗电），
	// 太长则 NAT 表项可能先过期。35/90 是经验上的平衡点。
	heartbeat := cfg.ReconnectSecond
	if heartbeat <= 0 {
		heartbeat = 35
	}
	b.WriteString(fmt.Sprintf("transport.heartbeatInterval = %d\n", heartbeat))
	b.WriteString(fmt.Sprintf("transport.heartbeatTimeout = %d\n", heartbeat*3))
	// Gate 9E：5G 抗抖动 —— 显式设置 yamux keepalive 间隔 15 秒，
	// 避免移动网络 30~40 秒 NAT 回收导致隧道精确 40 秒断连。
	b.WriteString("transport.tcpMuxKeepaliveInterval = 15\n")
	// 登录失败不要退出进程，否则切网后无法自动重连。
	b.WriteString("loginFailExit = false\n")
	// Gate 8C：连接池调为 4，适配 5G 隧道下的 HDC 并发握手与文件传输
	// （Gate 8A 曾固定 1：当时是为了让服务端 workConnCh 容量 = min(poolCount, maxPoolCount)+10
	// 足够小、配合冻结后的恢复；但 poolCount=1 时 5G 下并发握手/传图容易排队超时）。
	// 保留 watchPool 看门狗：仍出现「work connection pool is full」时回收重建隧道会话。
	b.WriteString("transport.poolCount = 4\n")
	// frpc 自身日志落到 cacheDir，供 Status 回读失败原因（手机端 dial 失败只能从这里看到）。
	if cfg.CacheDir != "" {
		b.WriteString(fmt.Sprintf("log.to = %q\n", filepath.Join(cfg.CacheDir, "frpc", "frpc.log")))
		b.WriteString("log.level = \"info\"\n")
		b.WriteString("log.maxDays = 1\n")
	}

	localIP := cfg.LocalIP
	if localIP == "" {
		localIP = "127.0.0.1"
	}
	b.WriteString("\n[[proxies]]\n")
	b.WriteString("name = \"sfa-phone\"\n")
	b.WriteString("type = \"tcp\"\n")
	b.WriteString(fmt.Sprintf("localIP = %q\n", localIP))
	b.WriteString(fmt.Sprintf("localPort = %d\n", cfg.LocalPort))
	b.WriteString(fmt.Sprintf("remotePort = %d\n", cfg.RemotePort))
	// 实测 frp 0.72 的 NewProxy 回调里 content.user 是对象，服务端需要代理级 metadatas
	// 才能在建立代理时再校验一次设备密钥。
	for _, key := range sortedKeys(cfg.ProxyMetadatas) {
		b.WriteString(fmt.Sprintf("metadatas.%s = %q\n", key, cfg.ProxyMetadatas[key]))
	}
	return b.String()
}

func sortedKeys(m map[string]string) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	for i := 0; i < len(keys); i++ {
		for j := i + 1; j < len(keys); j++ {
			if keys[j] < keys[i] {
				keys[i], keys[j] = keys[j], keys[i]
			}
		}
	}
	return keys
}

// writeTempConfig 在 cacheDir 下写 0600 的临时 TOML，返回路径与清理函数。
func writeTempConfig(cacheDir string, body string) (string, error) {
	dir := filepath.Join(cacheDir, "frpc")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", errors.New("无法创建隧道配置目录")
	}
	if err := os.Chmod(dir, 0o700); err != nil {
		return "", errors.New("无法收紧隧道配置目录权限")
	}
	file, err := os.CreateTemp(dir, "frpc-*.toml")
	if err != nil {
		return "", errors.New("无法创建隧道配置")
	}
	path := file.Name()
	if err := file.Chmod(0o600); err != nil {
		file.Close()
		os.Remove(path)
		return "", errors.New("无法设置隧道配置文件权限")
	}
	if _, err := file.WriteString(body); err != nil {
		file.Close()
		os.Remove(path)
		return "", errors.New("无法写入隧道配置")
	}
	if err := file.Close(); err != nil {
		os.Remove(path)
		return "", errors.New("无法关闭隧道配置")
	}
	return path, nil
}

// Start 启动隧道；已有实例时先 Stop 再重启，保证幂等。
func Start(configJSON string) (string, error) {
	// 先解析出 cacheDir 并记录，再落盘标记：顺序不能反，
	// 否则 markStart 不知道往哪写。
	var peek struct {
		CacheDir string `json:"cache_dir"`
	}
	_ = json.Unmarshal([]byte(configJSON), &peek)
	setCacheDir(peek.CacheDir)

	// 落盘一行 "starting frpc..."：真机上如果诊断日志里连这行都没有，
	// 说明根本没进 Go 层（ArkTS 侧 import/调用就失败了），这是最快的分流判据。
	markStart()
	var cfg StartConfig
	if err := json.Unmarshal([]byte(configJSON), &cfg); err != nil {
		return "", errors.New("参数不是合法 JSON")
	}
	if cfg.ServerAddr == "" || cfg.ServerPort <= 0 || cfg.RemotePort <= 0 {
		return "", errors.New("缺少服务端地址或端口")
	}
	if cfg.CacheDir == "" {
		return "", errors.New("缺少 cacheDir")
	}
	if cfg.LocalPort <= 0 {
		return "", errors.New("缺少本机调试端口")
	}
	// Gate 8A：连接池看门狗需要知道当前实例的配置（回收时复用同一份）。
	if cfg.ReconnectSecond <= 0 {
		cfg.ReconnectSecond = 35
	}

	// 注意：这里不再因本机端口探测失败而中止。
	// 探测结果只作为诊断信息由 Diagnose 提供给 UI；启动流程始终继续，
	// 否则在容器 loopback 不通的场景下隧道永远起不来（v0.1.3/v0.1.4 的教训）。
	Stop()

	// 本地流量中继：frpc 连 relay，relay 转发到 cfg.LocalIP:cfg.LocalPort，
	// 在转发过程中累计真实上/下行字节（供连接页实时网速与流量曲线使用）。
	localIP := cfg.LocalIP
	if localIP == "" {
		localIP = "127.0.0.1"
	}
	relaySrv, relayErr := startRelay(net.JoinHostPort(localIP, strconv.Itoa(cfg.LocalPort)))
	if relayErr != nil {
		return "", errors.New("隧道本地流量中继启动失败")
	}
	frpCfg := cfg
	frpCfg.LocalIP = "127.0.0.1"
	frpCfg.LocalPort = relaySrv.port

	path, err := writeTempConfig(cfg.CacheDir, renderConfig(frpCfg))
	if err != nil {
		return "", err
	}
	// 解析完成就删：绝不能等到 Run 返回，否则密钥会在磁盘上停留整个隧道生命周期。
	common, proxies, visitors, _, loadErr := config.LoadClientConfig(path, false)
	os.Remove(path)
	if loadErr != nil {
		relaySrv.close()
		return "", errors.New("隧道配置解析失败")
	}
	// 关键：NewConfigSource() 是空的，必须把解析出的 proxies/visitors 注入，
	// 否则登录能成功但一个代理都不会建（实测 10002 端口始终不监听）。
	configSource := source.NewConfigSource()
	if err := configSource.ReplaceAll(proxies, visitors); err != nil {
		return "", errors.New("隧道代理配置无效")
	}
	aggregator := source.NewAggregator(configSource)
	// 关键：client.NewService 不会初始化日志。命令行版在 cmd/frpc/sub/root.go 里
	// 显式调用 log.InitLogger(cfg.Log.To, ...)，库集成必须自己做，
	// 否则 log.to 只是配置项、frpc.log 永远不落盘，RecentLog 自然一直是空。
	log.InitLogger(common.Log.To, common.Log.Level, int(common.Log.MaxDays), common.Log.DisablePrintColor)

	svr, err := client.NewService(client.ServiceOptions{
		Common:                 common,
		ConfigSourceAggregator: aggregator,
	})
	if err != nil {
		relaySrv.close()
		return "", errors.New("隧道服务初始化失败")
	}

	ctx, cancel := context.WithCancel(context.Background())
	inst := &instance{cancel: cancel, done: make(chan struct{}), alive: true,
		cacheDir: cfg.CacheDir, start: time.Now(), relay: relaySrv}
	mu.Lock()
	current = inst
	mu.Unlock()

	go func() {
		defer close(inst.done)
		defer relaySrv.close()
		runErr := svr.Run(ctx)
		inst.mu.Lock()
		inst.alive = false
		if runErr != nil && ctx.Err() == nil {
			inst.err = "隧道已断开：" + sanitize(runErr.Error())
		}
		inst.mu.Unlock()
	}()
	// Gate 8A：连接池回收看门狗（每 10 秒扫一次 frpc.log，阈值 3 次，同一实例只回收一次）
	go watchPool(inst, cfg, 10*time.Second)
	// 把探测结果随返回值一起交给 UI：这是界面能显示"本机探测 可达/失败"的唯一来源
	diag := Diagnose(cfg.LocalIP, cfg.LocalPort)
	return `{"ok":true,"probe":` + diag + `}`, nil
}

// markStart 在进入 Go 层的第一时间落盘一行标记。
//
// 为什么单独一个文件：frpc 自己的日志要等 InitLogger 之后才有，
// 而"是否进到 Go 层"必须在此之前就能判断。
// markEvent 往 bridge.log 追加一条带时间戳的事件，用于追踪生命周期。
func markEvent(text string) {
	defer func() { _ = recover() }()
	dir := filepath.Join(lastCacheDir(), "frpc")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return
	}
	file, err := os.OpenFile(filepath.Join(dir, "bridge.log"),
		os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return
	}
	defer file.Close()
	stamp := time.Now().Format("2006-01-02 15:04:05.000")
	_, _ = file.WriteString(stamp + " [bridge] " + text + "\n")
}

func markStart() {
	defer func() { _ = recover() }()
	dir := filepath.Join(lastCacheDir(), "frpc")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return
	}
	file, err := os.OpenFile(filepath.Join(dir, "bridge.log"),
		os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return
	}
	defer file.Close()
	stamp := time.Now().Format("2006-01-02 15:04:05.000")
	_, _ = file.WriteString(stamp + " [bridge] starting frpc...\n")
}

// lastCacheDir 记录最近一次 Start 传入的 cacheDir，供 markStart 使用。
var cacheDirMu sync.Mutex
var cacheDirValue string

func setCacheDir(dir string) {
	cacheDirMu.Lock()
	cacheDirValue = dir
	cacheDirMu.Unlock()
}

func lastCacheDir() string {
	cacheDirMu.Lock()
	defer cacheDirMu.Unlock()
	return cacheDirValue
}

// Diagnose 探测本机调试端口，返回 JSON 诊断（不阻断启动）。
//
// 为什么不再拦截：卓易通容器里的 loopback 与鸿蒙宿主不是同一个命名空间，
// 探测失败只说明"这条路径不通"，并不等于隧道本身不能用。
// 早期版本拿探测结果直接 return，导致隧道永远起不来、屏幕上还看不到原因。
func Diagnose(host string, port int) string {
	if host == "" {
		host = "127.0.0.1"
	}
	target := net.JoinHostPort(host, strconv.Itoa(port))
	started := time.Now()
	conn, err := net.DialTimeout("tcp", target, 2*time.Second)
	elapsed := time.Since(started).Milliseconds()
	result := map[string]any{
		"target":  target,
		"ok":      err == nil,
		"elapsed": elapsed,
		"error":   "",
	}
	if err != nil {
		result["error"] = classifyDialError(err)
	} else {
		conn.Close()
	}
	body, _ := json.Marshal(result)
	return string(body)
}

// classifyDialError 把底层 socket 错误归成可读类别，便于真机一眼判断。
func classifyDialError(err error) string {
	text := strings.ToLower(err.Error())
	switch {
	case strings.Contains(text, "connection refused"):
		return "ECONNREFUSED 连接被拒绝（端口没在监听）"
	case strings.Contains(text, "no route to host"):
		return "EHOSTUNREACH 主机不可达（网络隔离或不在同一网段）"
	case strings.Contains(text, "network is unreachable"):
		return "ENETUNREACH 网络不可达（容器无路由）"
	case strings.Contains(text, "i/o timeout"), strings.Contains(text, "deadline exceeded"):
		return "ETIMEDOUT 连接超时（被防火墙丢包或地址不可达）"
	default:
		return sanitize(err.Error())
	}
}

// tailLog 读取 frpc 日志尾部，供 Status 回显脱敏原因。
func tailLog(cacheDir string) string {
	if cacheDir == "" {
		return ""
	}
	// 优先读 bridge.log（含"是否进到 Go 层"的标记），再拼 frpc.log
	var parts []string
	if mark, err := os.ReadFile(filepath.Join(cacheDir, "frpc", "bridge.log")); err == nil {
		parts = append(parts, strings.TrimRight(string(mark), "\n"))
	}
	body, err := os.ReadFile(filepath.Join(cacheDir, "frpc", "frpc.log"))
	if err != nil {
		return strings.Join(parts, "\n")
	}
	parts = append(parts, strings.TrimRight(string(body), "\n"))
	body = []byte(strings.Join(parts, "\n"))
	text := string(body)
	lines := strings.Split(strings.TrimRight(text, "\n"), "\n")
	if len(lines) > 6 {
		lines = lines[len(lines)-6:]
	}
	joined := strings.Join(lines, " | ")
	// 只保留与失败相关的行，避免把连接参数带出去
	for _, marker := range []string{"error", "failed", "refused", "timeout", "no route"} {
		if strings.Contains(strings.ToLower(joined), marker) {
			return sanitize(joined)
		}
	}
	return ""
}

// RecentLog 返回 frpc 最近若干行日志（已脱敏）。
//
// 为什么需要它：frpc 收到 frps 转来的连接后，会去 dial 本机调试端口；
// 这一步失败只会写进 frpc 自己的日志，Kotlin 侧看不到。
// 真机排障时必须把这几行原样展示出来，否则永远在猜"是不是网络隔离"。
func RecentLog(cacheDir string, lines int) string {
	if cacheDir == "" || lines <= 0 {
		return ""
	}
	// 优先读 bridge.log（含"是否进到 Go 层"的标记），再拼 frpc.log
	var parts []string
	if mark, err := os.ReadFile(filepath.Join(cacheDir, "frpc", "bridge.log")); err == nil {
		parts = append(parts, strings.TrimRight(string(mark), "\n"))
	}
	body, err := os.ReadFile(filepath.Join(cacheDir, "frpc", "frpc.log"))
	if err != nil {
		return strings.Join(parts, "\n")
	}
	parts = append(parts, strings.TrimRight(string(body), "\n"))
	body = []byte(strings.Join(parts, "\n"))
	all := strings.Split(strings.TrimRight(string(body), "\n"), "\n")
	if len(all) > lines {
		all = all[len(all)-lines:]
	}
	cleaned := make([]string, 0, len(all))
	for _, line := range all {
		if strings.TrimSpace(line) == "" {
			continue
		}
		cleaned = append(cleaned, sanitize(line))
	}
	return strings.Join(cleaned, "\n")
}

// poolFullMarker 是 frpc 日志里连接池被打满的特征串（见 frp client/control.go）。
const poolFullMarker = "work connection pool is full"

// poolFullCount 统计 frpc.log 中连接池打满的次数（每次调用重读，日志很小）。
func poolFullCount(cacheDir string) int {
	if cacheDir == "" {
		return 0
	}
	body, err := os.ReadFile(filepath.Join(cacheDir, "frpc", "frpc.log"))
	if err != nil {
		return 0
	}
	return strings.Count(string(body), poolFullMarker)
}

// watchPool 在隧道运行期间周期检查 frpc 日志：
// 一旦连接池打满次数持续增长（说明客户端长时间无法及时回应 ReqWorkConn，
// 典型原因是进程被系统冻结后恢复），就主动回收重建一次隧道会话，拿到干净连接池。
// 限制：同一实例最多回收一次、且实例存活不足 60 秒不回收，避免抖动时反复重启。
func watchPool(inst *instance, cfg StartConfig, interval time.Duration) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	baseline := poolFullCount(cfg.CacheDir)
	recycled := false
	for {
		select {
		case <-inst.done:
			return
		case <-ticker.C:
			if recycled || time.Since(inst.start) < 60*time.Second {
				continue
			}
			current := poolFullCount(cfg.CacheDir)
			if current-baseline >= 3 {
				recycled = true
				markEvent("work connection pool full detected, recycling tunnel")
				inst.mu.Lock()
				inst.err = ""
				inst.mu.Unlock()
				// 回收：先停止当前实例，再用同一份配置重建（复用 Start 的幂等 Stop）。
				inst.cancel()
				select {
				case <-inst.done:
				case <-time.After(8 * time.Second):
				}
				body, _ := json.Marshal(cfg)
				if _, err := Start(string(body)); err != nil {
					markEvent("recycle failed: " + sanitize(err.Error()))
				} else {
					markEvent("recycle done")
				}
				return
			}
		}
	}
}

// Stop 幂等停止，超出 8 秒仍不退出也会返回，避免调用方被拖死。
func Stop() (string, error) {
	// 记录 stop 来源：真机上隧道"自己断了"时，先看这行是谁触发的。
	markEvent("stop() called")
	mu.Lock()
	inst := current
	current = nil
	mu.Unlock()
	if inst == nil {
		return `{"ok":true,"stopped":false}`, nil
	}
	inst.relay.close()
	inst.cancel()
	select {
	case <-inst.done:
	case <-time.After(8 * time.Second):
	}
	return `{"ok":true,"stopped":true}`, nil
}

// Status 只返回状态与脱敏后的错误摘要，绝不回显任何连接参数。
func Status() string {
	mu.Lock()
	inst := current
	mu.Unlock()
	if inst == nil {
		return `{"running":false,"since":0,"error":"","up_bytes":0,"down_bytes":0}`
	}
	inst.mu.Lock()
	errText := inst.err
	alive := inst.alive
	cacheDir := inst.cacheDir
	inst.mu.Unlock()
	if errText == "" && alive {
		errText = tailLog(cacheDir)
	}
	upBytes, downBytes := inst.relay.counters()
	payload := map[string]any{
		"running":    alive,
		"since":      inst.start.Unix(),
		"error":      errText,
		"up_bytes":   upBytes,
		"down_bytes": downBytes,
	}
	body, _ := json.Marshal(payload)
	return string(body)
}

// sanitize 把可能的密钥、地址类内容从错误文本里抹掉。
func sanitize(text string) string {
	if len(text) > 200 {
		text = text[:200]
	}
	replacer := strings.NewReplacer("\n", " ")
	out := replacer.Replace(text)
	for _, marker := range []string{"token", "secret", "metadatas"} {
		if strings.Contains(strings.ToLower(out), marker) {
			return "隧道运行异常（详情已省略）"
		}
	}
	return out
}
