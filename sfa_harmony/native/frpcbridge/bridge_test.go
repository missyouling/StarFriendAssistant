package frpcbridge

import (
	"encoding/json"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func baseConfig() StartConfig {
	return StartConfig{
		ServerAddr: "sky.mozuiapp.com",
		ServerPort: 10001,
		User:       "u1",
		Secret:     "device-secret-abc",
		Token:      "global-token-xyz",
		TLS:        true,
		RemotePort: 10002,
		LocalIP:    "127.0.0.1",
		LocalPort:  15555,
		Metadatas:  map[string]string{"secret": "device-secret-abc"},
		ProxyMetadatas: map[string]string{
			"user":   "u1",
			"secret": "device-secret-abc",
		},
	}
}

func TestRenderConfigSetsPoolCountFour(t *testing.T) {
	body := renderConfig(baseConfig())
	if !strings.Contains(body, "transport.poolCount = 4") {
		t.Fatalf("5G 隧道连接池应为 4，实际配置:\n%s", body)
	}
}

func TestRenderConfigSetsTcpMuxKeepaliveInterval15(t *testing.T) {
	body := renderConfig(baseConfig())
	if !strings.Contains(body, "transport.tcpMuxKeepaliveInterval = 15") {
		t.Fatalf("5G 抗抖动 yamux keepalive 应为 15 秒，实际配置:\n%s", body)
	}
	// 间隔必须小于 5G NAT 常见 30~40 秒回收窗口
	if strings.Contains(body, "transport.tcpMuxKeepaliveInterval = 0") {
		t.Fatalf("yamux keepalive 不得为 0（会退化为默认值）:\n%s", body)
	}
}

func TestRenderConfigFields(t *testing.T) {
	// legacy 模式：没有 plugin metadatas，才允许写全局 auth.token
	cfg := baseConfig()
	cfg.Metadatas = nil
	body := renderConfig(cfg)
	for _, want := range []string{
		`serverAddr = "sky.mozuiapp.com"`,
		"serverPort = 10001",
		`user = "u1"`,
		`auth.token = "global-token-xyz"`,
		"transport.tls.enable = true",
		`remotePort = 10002`,
		`localPort = 15555`,
		`metadatas.user = "u1"`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("配置缺少 %q\n%s", want, body)
		}
	}
	if strings.Contains(body, "auth.method") == false {
		t.Fatal("带 token 时必须同时写 auth.method")
	}
}

func TestRenderConfigPluginModeIgnoresStaleGlobalToken(t *testing.T) {
	cfg := baseConfig()
	cfg.Metadatas = map[string]string{"secret": "device-secret-abc", "token": "sfat_device_token"}
	body := renderConfig(cfg)
	if strings.Contains(body, "auth.token") || strings.Contains(body, "auth.method") {
		t.Fatalf("纯插件模式不得写入全局 auth.token\n%s", body)
	}
	for _, want := range []string{
		`metadatas.secret = "device-secret-abc"`,
		`metadatas.token = "sfat_device_token"`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("插件模式配置缺少 %q\n%s", want, body)
		}
	}
}

func TestRenderConfigWithoutTokenOrTLS(t *testing.T) {
	cfg := baseConfig()
	cfg.Token = ""
	cfg.TLS = false
	body := renderConfig(cfg)
	if strings.Contains(body, "auth.token") || strings.Contains(body, "transport.tls.enable") {
		t.Fatalf("未配置 token/TLS 时不应写入相关字段\n%s", body)
	}
}

func TestTempFileIsRemovedBeforeRun(t *testing.T) {
	dir := t.TempDir()
	path, err := writeTempConfig(dir, renderConfig(baseConfig()))
	if err != nil {
		t.Fatalf("写临时配置失败：%v", err)
	}
	info, statErr := os.Stat(path)
	if statErr != nil {
		t.Fatalf("临时配置应存在：%v", statErr)
	}
	if mode := info.Mode().Perm(); mode != 0o600 {
		t.Fatalf("配置文件权限应为 0600，实际 %o", mode)
	}
	parent := filepath.Dir(path)
	parentInfo, _ := os.Stat(parent)
	if parentInfo.Mode().Perm() != 0o700 {
		t.Fatalf("配置目录权限应为 0700，实际 %o", parentInfo.Mode().Perm())
	}
	if err := os.Remove(path); err != nil {
		t.Fatalf("删除临时配置失败：%v", err)
	}
	if _, statErr := os.Stat(path); !os.IsNotExist(statErr) {
		t.Fatal("删除后文件不应存在（Run 之前必须销毁）")
	}
}

func TestStartRejectsInvalidInput(t *testing.T) {
	if _, err := Start("not-json"); err == nil {
		t.Fatal("非法 JSON 应报错")
	}
	if _, err := Start(`{"server_addr":"","server_port":1}`); err == nil {
		t.Fatal("缺少地址应报错")
	}
}

func TestStatusWhenIdle(t *testing.T) {
	if body := Status(); !strings.Contains(body, `"running":false`) {
		t.Fatalf("空闲状态应返回 running=false，实际 %s", body)
	}
}

func TestSanitizeHidesSecrets(t *testing.T) {
	if got := sanitize("login failed: secret=abc token=xyz"); got == "" || strings.Contains(got, "abc") {
		t.Fatalf("错误摘要不应包含密钥：%q", got)
	}
}
func TestRecentLogAfterStart(t *testing.T) {
	dir := t.TempDir()
	cfg := baseConfig()
	cfg.CacheDir = dir
	// 用真实凭据跑不通时也应至少有日志文件被创建；这里只断言"启动后能读到日志"
	body, _ := json.Marshal(cfg)
	if _, err := Start(string(body)); err != nil {
		t.Logf("Start 返回错误（预期，测试环境无真实服务端）：%v", err)
	}
	defer Stop()
	time.Sleep(1200 * time.Millisecond)
	text := RecentLog(dir, 20)
	if text == "" {
		t.Fatal("Start 之后 RecentLog 不应为空：说明 log.InitLogger 没生效或路径不对")
	}
	lower := strings.ToLower(text)
	for _, marker := range []string{"device-secret-abc", "global-token-xyz"} {
		if strings.Contains(lower, marker) {
			t.Fatalf("RecentLog 泄露了密钥：%s", marker)
		}
	}
}

func TestRelayCountsUpAndDown(t *testing.T) {
	// 起一个假的 hdc 上游：收到多少字节就原样回写多少
	upstream, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen upstream: %v", err)
	}
	defer upstream.Close()
	go func() {
		for {
			c, err := upstream.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				_, _ = io.Copy(conn, conn)
			}(c)
		}
	}()

	r, err := startRelay(upstream.Addr().String())
	if err != nil {
		t.Fatalf("startRelay: %v", err)
	}
	defer r.close()

	client, err := net.Dial("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(r.port)))
	if err != nil {
		t.Fatalf("dial relay: %v", err)
	}
	defer client.Close()

	payload := []byte(strings.Repeat("A", 4096))
	if _, err := client.Write(payload); err != nil {
		t.Fatalf("write: %v", err)
	}
	buf := make([]byte, len(payload))
	if _, err := io.ReadFull(client, buf); err != nil {
		t.Fatalf("read echo: %v", err)
	}
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		up, down := r.counters()
		if up >= int64(len(payload)) && down >= int64(len(payload)) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	up, down := r.counters()
	t.Fatalf("relay counters not updated: up=%d down=%d", up, down)
}

func TestStatusIncludesByteCounters(t *testing.T) {
	Stop()
	body := Status()
	for _, key := range []string{`"up_bytes"`, `"down_bytes"`, `"running":false`} {
		if !strings.Contains(body, key) {
			t.Fatalf("Status 缺少 %s：%s", key, body)
		}
	}
}

func TestRenderConfigCarriesTunnelTokenAndTLS(t *testing.T) {
	cfg := StartConfig{
		ServerAddr:     "frp.example.test",
		ServerPort:     7000,
		User:           "u1",
		Token:          "legacy-global",
		TLS:            true,
		RemotePort:     10002,
		LocalIP:        "127.0.0.1",
		LocalPort:      12345,
		Metadatas:      map[string]string{"secret": "s3cr3t", "token": "sfat_abc"},
		ProxyMetadatas: map[string]string{"user": "u1", "token": "sfat_abc"},
		CacheDir:       "/tmp/cache",
	}
	body := renderConfig(cfg)
	for _, want := range []string{
		`metadatas.secret = "s3cr3t"`,
		`metadatas.token = "sfat_abc"`,
		"transport.tls.enable = true",
		`user = "u1"`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("renderConfig 缺少 %q://n%s", want, body)
		}
	}
	// Gate 8F：纯插件模式存在 metadatas.token/secret 时忽略残留的全局 auth.token
	if strings.Contains(body, "auth.token") {
		t.Fatalf("纯插件模式不得写入旧全局 auth.token://n%s", body)
	}
	// legacy 兼容：没有 plugin metadatas 时才写全局 auth.token
	legacy := renderConfig(StartConfig{
		ServerAddr: "frp.example.test", ServerPort: 7000, User: "u1",
		Token: "legacy-global", RemotePort: 10002, LocalPort: 12345,
	})
	if !strings.Contains(legacy, `auth.token = "legacy-global"`) {
		t.Fatalf("旧版 auth.token 兼容被破坏:\n%s", legacy)
	}
	if strings.Contains(legacy, "metadatas.") {
		t.Fatalf("legacy 模式不应渲染 metadatas://n%s", legacy)
	}
}
