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
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/fatedier/frp/client"
	"github.com/fatedier/frp/pkg/config"
	"github.com/fatedier/frp/pkg/config/source"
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
	cancel context.CancelFunc
	done   chan struct{}
	mu     sync.Mutex
	err    string
	alive  bool
	start  time.Time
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
	if cfg.Token != "" {
		b.WriteString("auth.method = \"token\"\n")
		b.WriteString(fmt.Sprintf("auth.token = %q\n", cfg.Token))
	}
	if cfg.TLS {
		b.WriteString("transport.tls.enable = true\n")
	}
	for _, key := range sortedKeys(cfg.Metadatas) {
		b.WriteString(fmt.Sprintf("metadatas.%s = %q\n", key, cfg.Metadatas[key]))
	}
	if cfg.ReconnectSecond > 0 {
		b.WriteString(fmt.Sprintf("transport.heartbeatInterval = %d\n", cfg.ReconnectSecond))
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

	Stop()

	path, err := writeTempConfig(cfg.CacheDir, renderConfig(cfg))
	if err != nil {
		return "", err
	}
	// 解析完成就删：绝不能等到 Run 返回，否则密钥会在磁盘上停留整个隧道生命周期。
	common, proxies, visitors, _, loadErr := config.LoadClientConfig(path, false)
	os.Remove(path)
	if loadErr != nil {
		return "", errors.New("隧道配置解析失败")
	}
	// 关键：NewConfigSource() 是空的，必须把解析出的 proxies/visitors 注入，
	// 否则登录能成功但一个代理都不会建（实测 10002 端口始终不监听）。
	configSource := source.NewConfigSource()
	if err := configSource.ReplaceAll(proxies, visitors); err != nil {
		return "", errors.New("隧道代理配置无效")
	}
	aggregator := source.NewAggregator(configSource)
	svr, err := client.NewService(client.ServiceOptions{
		Common:                 common,
		ConfigSourceAggregator: aggregator,
	})
	if err != nil {
		return "", errors.New("隧道服务初始化失败")
	}

	ctx, cancel := context.WithCancel(context.Background())
	inst := &instance{cancel: cancel, done: make(chan struct{}), alive: true, start: time.Now()}
	mu.Lock()
	current = inst
	mu.Unlock()

	go func() {
		defer close(inst.done)
		runErr := svr.Run(ctx)
		inst.mu.Lock()
		inst.alive = false
		if runErr != nil && ctx.Err() == nil {
			inst.err = "隧道已断开：" + sanitize(runErr.Error())
		}
		inst.mu.Unlock()
	}()
	return `{"ok":true}`, nil
}

// Stop 幂等停止，超出 8 秒仍不退出也会返回，避免调用方被拖死。
func Stop() (string, error) {
	mu.Lock()
	inst := current
	current = nil
	mu.Unlock()
	if inst == nil {
		return `{"ok":true,"stopped":false}`, nil
	}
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
		return `{"running":false,"since":0,"error":""}`
	}
	inst.mu.Lock()
	errText := inst.err
	alive := inst.alive
	inst.mu.Unlock()
	payload := map[string]any{
		"running": alive,
		"since":   inst.start.Unix(),
		"error":   errText,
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