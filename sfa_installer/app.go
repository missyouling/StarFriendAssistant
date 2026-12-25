package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"sfa-installer/internal/api"
	"sfa-installer/internal/codeutil"
	"sfa-installer/internal/flow"
	"sfa-installer/internal/hdc"

	"github.com/wailsapp/wails/v2/pkg/runtime"
)

// Version 安装器版本（与 wails.json info.productVersion 保持一致）。
const Version = "1.0.1"

// App 是暴露给前端（window.go.main.App.*）的应用控制器。
type App struct {
	ctx context.Context

	mu               sync.Mutex
	baseURL          string
	code             string
	codeFromFilename bool
	exeName          string
	exePath          string
	hdcClient        *hdc.Client
	hdcPath          string
	hdcSource        string
	hdcErr           string
	cancel           context.CancelFunc
	running          bool
	logs             []string
}

// AppInfo 是启动后前端读取的初始状态。
type AppInfo struct {
	Version          string `json:"version"`
	DefaultBaseURL   string `json:"default_base_url"`
	BaseURL          string `json:"base_url"`
	HelperCode       string `json:"helper_code"`
	CodeFromFilename bool   `json:"code_from_filename"`
	ExecutableName   string `json:"executable_name"`
	HdcReady         bool   `json:"hdc_ready"`
	HdcSource        string `json:"hdc_source"`
	HdcError         string `json:"hdc_error"`
	Platform         string `json:"platform"`
}

// ReadUDIDResult 是「仅读取 UDID」的返回。
type ReadUDIDResult struct {
	UDID   string `json:"udid"`
	Target string `json:"target"`
}

// ErrorEvent 是流水线失败时推送给前端的事件。
type ErrorEvent struct {
	Step    int    `json:"step"`
	Kind    string `json:"kind"`
	Message string `json:"message"`
	Hint    string `json:"hint"`
}

// NewApp 创建应用（baseURLOverride 为空时用默认地址）。
func NewApp(baseURLOverride string) *App {
	base := strings.TrimSpace(baseURLOverride)
	if base == "" {
		base = strings.TrimSpace(os.Getenv("SFA_INSTALLER_API_BASE"))
	}
	if base == "" {
		base = api.DefaultBaseURL
	}
	app := &App{baseURL: strings.TrimRight(base, "/")}
	app.mu.Lock()
	app.initIdentityLocked()
	app.mu.Unlock()
	return app
}

// initIdentityLocked 解析自身文件名中的接入码并准备内嵌 hdc（调用方需持锁）。
func (a *App) initIdentityLocked() {
	exe, err := os.Executable()
	if err != nil {
		exe = "sfa-installer.exe"
	}
	a.exePath = exe
	a.exeName = filepath.Base(exe)
	if code, ok := codeutil.ExtractHelperCode(a.exeName); ok {
		a.code = code
		a.codeFromFilename = true
	}
	versionDir, dirErr := hdc.DefaultVersionDir()
	if dirErr != nil {
		a.hdcErr = dirErr.Error()
		return
	}
	exePath, embedded, err := hdc.Locate(versionDir)
	if err != nil {
		a.hdcErr = err.Error()
		return
	}
	a.hdcPath = exePath
	if embedded {
		a.hdcSource = "embedded"
	} else {
		a.hdcSource = "path"
	}
	client, clientErr := hdc.NewClient(versionDir)
	if clientErr != nil {
		a.hdcErr = clientErr.Error()
		return
	}
	client.ExePath = exePath
	a.hdcClient = client
}

// Startup 由 Wails 在窗口创建后回调。
func (a *App) startup(ctx context.Context) {
	a.mu.Lock()
	a.ctx = ctx
	a.mu.Unlock()
	a.appendLog("星空助手安装器 v" + Version + " 已启动（" + hdc.PlatformNote() + "）")
	a.appendLog("程序文件名：" + a.exeName)
	if a.codeFromFilename {
		a.appendLog("已从安装包文件名自动识别接入码：" + a.code + "（10 分钟内有效）")
	} else {
		a.appendLog("文件名中未检测到接入码，请粘贴网页「连接向导」生成的 10 分钟接入码")
	}
	if a.hdcErr != "" {
		a.appendLog("hdc 初始化失败：" + a.hdcErr)
	} else {
		a.appendLog("hdc 已就绪（来源：" + a.hdcSource + "）：" + a.hdcPath)
	}
}

func (a *App) shutdown(context.Context) {
	a.mu.Lock()
	if a.cancel != nil {
		a.cancel()
	}
	a.mu.Unlock()
}

// GetInfo 返回初始状态（前端 onload 调用）。
func (a *App) GetInfo() AppInfo {
	a.mu.Lock()
	defer a.mu.Unlock()
	info := AppInfo{
		Version:          Version,
		DefaultBaseURL:   api.DefaultBaseURL,
		BaseURL:          a.baseURL,
		HelperCode:       a.code,
		CodeFromFilename: a.codeFromFilename,
		ExecutableName:   a.exeName,
		HdcReady:         a.hdcClient != nil,
		HdcSource:        a.hdcSource,
		HdcError:         a.hdcErr,
		Platform:         hdc.PlatformNote(),
	}
	return info
}

// SetBaseURL 修改服务端地址（高级设置，本地调试/自部署用）。
func (a *App) SetBaseURL(raw string) error {
	value := strings.TrimRight(strings.TrimSpace(raw), "/")
	if value == "" {
		return errors.New("服务端地址不能为空")
	}
	if !strings.HasPrefix(value, "http://") && !strings.HasPrefix(value, "https://") {
		return errors.New("服务端地址需以 http:// 或 https:// 开头")
	}
	a.mu.Lock()
	a.baseURL = value
	a.mu.Unlock()
	a.appendLog("已切换服务端地址：" + value)
	return nil
}

func (a *App) appendLog(line string) {
	text := strings.TrimSpace(line)
	if text == "" {
		return
	}
	a.mu.Lock()
	stamp := time.Now().Format("15:04:05")
	entry := "[" + stamp + "] " + text
	a.logs = append(a.logs, entry)
	if len(a.logs) > 500 {
		a.logs = a.logs[len(a.logs)-500:]
	}
	ctx := a.ctx
	a.mu.Unlock()
	if ctx != nil {
		runtime.EventsEmit(ctx, "log", entry)
	}
}

func (a *App) emit(event string, payload any) {
	a.mu.Lock()
	ctx := a.ctx
	a.mu.Unlock()
	if ctx != nil {
		runtime.EventsEmit(ctx, event, payload)
	}
}

// CopyDiagnostics 返回诊断日志全文（前端写入剪贴板）。
func (a *App) CopyDiagnostics() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	header := "星空助手安装器 v" + Version + " 诊断日志\n" +
		"时间：" + time.Now().Format("2006-01-02 15:04:05") + "\n" +
		"程序：" + a.exeName + "\n" +
		"服务端：" + a.baseURL + "\n" +
		"hdc：" + a.hdcPath + "（" + a.hdcSource + "）\n" +
		"------------------------------\n"
	return header + strings.Join(a.logs, "\n")
}

// ReadUDIDOnly 仅读取 UDID（不提交安装，方便排查与人工签发）。
func (a *App) ReadUDIDOnly(mode, address string) (*ReadUDIDResult, error) {
	a.mu.Lock()
	client := a.hdcClient
	a.mu.Unlock()
	if client == nil {
		return nil, errors.New("未找到可用的 hdc.exe：请确认工具包完整，或安装 DevEco Studio 并把 hdc 加入 PATH")
	}
	mode = strings.ToLower(strings.TrimSpace(mode))
	if mode == "" {
		mode = "usb"
	}
	if mode == "wifi" && !codeutil.ValidWirelessAddr(address) {
		return nil, errors.New("无线调试地址格式不正确，应为 IP:端口（例如 192.168.1.5:42555）")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	if mode == "wifi" {
		a.appendLog("正在通过无线调试连接手机：" + strings.TrimSpace(address))
	} else {
		a.appendLog("正在通过 USB 检测已授权的手机…")
	}
	info, err := client.PrepareDevice(ctx, mode, address)
	if err != nil {
		if errors.Is(err, hdc.ErrNoDevice) {
			if mode == "wifi" {
				return nil, errors.New("未检测到无线调试设备：请确认同一 Wi-Fi、已开启无线调试并输入最新 IP:端口")
			}
			return nil, errors.New("未检测到已授权的手机：请确认数据线支持数据传输、已开启 USB 调试，并在手机弹窗点“始终信任”")
		}
		return nil, err
	}
	a.appendLog("已读取到 64 位 UDID：" + info.UDID)
	return &ReadUDIDResult{UDID: info.UDID, Target: info.Target}, nil
}

// StartInstall 启动 5 步全自动流水线（异步执行，进度通过 progress/log/done/error 事件推送）。
func (a *App) StartInstall(mode, address, code string) error {
	a.mu.Lock()
	if a.running {
		a.mu.Unlock()
		return errors.New("正在执行安装流程，请稍候")
	}
	client := a.hdcClient
	baseURL := a.baseURL
	a.mu.Unlock()
	mode = strings.ToLower(strings.TrimSpace(mode))
	if mode != "wifi" {
		mode = "usb"
	}
	if mode == "wifi" && !codeutil.ValidWirelessAddr(address) {
		return errors.New("无线调试地址格式不正确，应为 IP:端口（例如 192.168.1.5:42555）")
	}
	normalized := codeutil.NormalizeCode(code)
	if !codeutil.ValidCode(normalized) {
		return errors.New("请输入正确的接入码（格式 XXXX-XXXX-XXXX，10 分钟内有效）")
	}
	formatted := codeutil.FormatCode(normalized)
	if client == nil {
		return errors.New("未找到可用的 hdc.exe：请确认工具包完整，或安装 DevEco Studio 并把 hdc 加入 PATH")
	}
	workDir, err := hdc.StarFriendDir()
	if err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(context.Background())
	a.mu.Lock()
	a.running = true
	a.cancel = cancel
	a.logs = a.logs[:0]
	a.code = formatted
	a.mu.Unlock()
	go func() {
		defer func() {
			if recovered := recover(); recovered != nil {
				a.appendLog(fmt.Sprintf("内部异常：%v", recovered))
				a.emit("error", ErrorEvent{Step: 0, Kind: "internal",
					Message: fmt.Sprintf("安装器内部异常：%v", recovered)})
			}
			a.mu.Lock()
			a.running = false
			a.cancel = nil
			a.mu.Unlock()
		}()
		a.appendLog("开始一键安装：模式=" + mode + "，接入码=" + formatted)
		opts := flow.Options{
			Mode: mode, Address: strings.TrimSpace(address), Code: formatted,
			WorkDir: workDir,
		}
		observer := appObserver{app: a}
		backend := api.New(baseURL)
		result, runErr := flow.Run(ctx, client, backend, observer, opts)
		if runErr != nil {
			event := ErrorEvent{Message: runErr.Error()}
			var userErr *flow.UserError
			if errors.As(runErr, &userErr) {
				event.Step = userErr.Step
				event.Kind = userErr.Kind
				event.Message = userErr.Message
				event.Hint = userErr.Hint
			} else {
				event.Kind = "unknown"
			}
			a.appendLog("流程失败：" + event.Message)
			a.emit("error", event)
			return
		}
		a.emit("done", result)
	}()
	return nil
}

// Cancel 取消正在执行的流程。
func (a *App) Cancel() {
	a.mu.Lock()
	cancel := a.cancel
	a.mu.Unlock()
	if cancel != nil {
		cancel()
		a.appendLog("已请求取消当前流程")
	}
}

// OpenDownloads 在资源管理器中打开下载目录。
func (a *App) OpenDownloads() error {
	dir, err := hdc.StarFriendDir()
	if err != nil {
		return err
	}
	target := filepath.Join(dir, "downloads")
	_ = os.MkdirAll(target, 0o755)
	cmd := exec.Command("explorer", target)
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("打开下载目录失败：%w", err)
	}
	return nil
}

// SelfTestReport 供命令行 --selftest 输出（CI / 本地冒烟验证用）。
type SelfTestReport struct {
	Version          string `json:"version"`
	ExecutableName   string `json:"executable_name"`
	HelperCode       string `json:"helper_code,omitempty"`
	CodeFromFilename bool   `json:"code_from_filename"`
	HdcReady         bool   `json:"hdc_ready"`
	HdcSource        string `json:"hdc_source"`
	HdcPath          string `json:"hdc_path,omitempty"`
	HdcError         string `json:"hdc_error,omitempty"`
	BaseURL          string `json:"base_url"`
}

// SelfTest 返回当前进程的自检信息。
func (a *App) SelfTest() SelfTestReport {
	a.mu.Lock()
	defer a.mu.Unlock()
	return SelfTestReport{
		Version:          Version,
		ExecutableName:   a.exeName,
		HelperCode:       a.code,
		CodeFromFilename: a.codeFromFilename,
		HdcReady:         a.hdcClient != nil,
		HdcSource:        a.hdcSource,
		HdcPath:          a.hdcPath,
		HdcError:         a.hdcErr,
		BaseURL:          a.baseURL,
	}
}

type appObserver struct{ app *App }

func (o appObserver) Log(line string) { o.app.appendLog(line) }

func (o appObserver) Progress(p flow.Progress) { o.app.emit("progress", p) }
