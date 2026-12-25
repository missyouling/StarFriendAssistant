// Package hdc 管理随安装器内嵌的绿色 hdc：静默释放到 LOCALAPPDATA 并封装常用命令。
package hdc

import (
	"bytes"
	"context"
	"embed"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"

	"sfa-installer/internal/codeutil"
)

//go:embed bin/hdc.exe bin/libusb_shared.dll
var embedded embed.FS

const (
	// EmbeddedVersion 对应内嵌 hdc 的版本目录名（换 hdc 时递增即可强制重新释放）。
	EmbeddedVersion = "1.0.0"
	hdcExeName      = "hdc.exe"
	dllName         = "libusb_shared.dll"
	// DefaultCommandTimeout 单条 hdc 命令默认超时（安装/重连可能稍慢）。
	DefaultCommandTimeout = 30 * time.Second
)

var embeddedFiles = []string{hdcExeName, dllName}

// ErrNoDevice 未检测到已连接/已授权的手机。
var ErrNoDevice = errors.New("未检测到已连接且已授权的手机")

// 默认路径根：%LOCALAPPDATA%\StarFriendHelper\hdc\<version>\。
func DefaultVersionDir() (string, error) {
	base := strings.TrimSpace(os.Getenv("LOCALAPPDATA"))
	if base == "" {
		cache, err := os.UserCacheDir()
		if err != nil {
			return "", fmt.Errorf("无法确定本地应用数据目录：%w", err)
		}
		base = cache
	}
	return filepath.Join(base, starFriendDirName(), "hdc", EmbeddedVersion), nil
}

// StarFriendDir 返回 %LOCALAPPDATA%\StarFriendHelper（下载目录等共用）。
func StarFriendDir() (string, error) {
	base := strings.TrimSpace(os.Getenv("LOCALAPPDATA"))
	if base == "" {
		cache, err := os.UserCacheDir()
		if err != nil {
			return "", fmt.Errorf("无法确定本地应用数据目录：%w", err)
		}
		base = cache
	}
	return filepath.Join(base, starFriendDirName()), nil
}

func starFriendDirName() string { return "StarFriendHelper" }

// EnsureExtracted 把内嵌的 hdc.exe 与依赖 DLL 释放到 versionDir。
// 已存在且大小一致时直接跳过（重复启动零耗时）；大小异常则原子覆盖重写。
func EnsureExtracted(versionDir string) (string, error) {
	if err := os.MkdirAll(versionDir, 0o755); err != nil {
		return "", fmt.Errorf("创建 hdc 目录失败：%w", err)
	}
	for _, name := range embeddedFiles {
		dst := filepath.Join(versionDir, name)
		data, err := fs.ReadFile(embedded, "bin/"+name)
		if err != nil {
			return "", fmt.Errorf("内嵌资源缺失 %s：%w", name, err)
		}
		if info, statErr := os.Stat(dst); statErr == nil && info.Size() == int64(len(data)) {
			continue
		}
		tmp := dst + ".tmp"
		if writeErr := os.WriteFile(tmp, data, 0o755); writeErr != nil {
			return "", fmt.Errorf("释放 %s 失败：%w", name, writeErr)
		}
		if renameErr := os.Rename(tmp, dst); renameErr != nil {
			// Windows 上目标被其它进程占用时退化为直接覆盖写入
			if writeErr := os.WriteFile(dst, data, 0o755); writeErr != nil {
				_ = os.Remove(tmp)
				return "", fmt.Errorf("写入 %s 失败：%w", name, writeErr)
			}
			_ = os.Remove(tmp)
		}
	}
	exe := filepath.Join(versionDir, hdcExeName)
	if _, err := os.Stat(exe); err != nil {
		return "", fmt.Errorf("hdc.exe 释放后仍不可用：%w", err)
	}
	return exe, nil
}

// Locate 优先释放内嵌 hdc，失败时回退系统 PATH 中的 hdc(.exe)。
func Locate(versionDir string) (string, bool, error) {
	if versionDir == "" {
		dir, err := DefaultVersionDir()
		if err != nil {
			return "", false, err
		}
		versionDir = dir
	}
	if exe, err := EnsureExtracted(versionDir); err == nil {
		return exe, true, nil
	} else if fallback, lookErr := lookPathHdc(); lookErr == nil {
		return fallback, false, nil
	} else {
		return "", false, fmt.Errorf("内嵌 hdc 释放失败（%v），且 PATH 中未找到 hdc：%w", err, lookErr)
	}
}

func lookPathHdc() (string, error) {
	for _, name := range []string{"hdc.exe", "hdc"} {
		if p, err := exec.LookPath(name); err == nil {
			return p, nil
		}
	}
	return "", errors.New("hdc not found in PATH")
}

// RunResult 是一次 hdc 调用的标准输出与标准错误（去噪裁剪后）。
type RunResult struct {
	Stdout string
	Stderr string
}

// CommandError 保留失败 hdc 命令的完整 stdout / stderr，供日志与红色报错卡片透出诊断。
type CommandError struct {
	Args   []string
	Stdout string
	Stderr string
	Err    error
}

func (e *CommandError) Error() string {
	parts := []string{fmt.Sprintf("hdc %s 执行失败：%v", strings.Join(e.Args, " "), e.Err)}
	if text := strings.TrimSpace(e.Stdout); text != "" {
		parts = append(parts, "stdout: "+text)
	}
	if text := strings.TrimSpace(e.Stderr); text != "" {
		parts = append(parts, "stderr: "+text)
	}
	return strings.Join(parts, "；")
}

func (e *CommandError) Unwrap() error { return e.Err }

// Output 返回合并后的 stdout + stderr（不含命令前缀），用于诊断与中文排查提示。
func (e *CommandError) Output() string {
	return CombineOutput(e.Stdout, e.Stderr)
}

// Client 封装 hdc 命令。Runner / Exec 可注入（测试用），为空时走真实进程。
type Client struct {
	ExePath string
	Timeout time.Duration
	// Runner 兼容旧测试钩子：返回合并输出；新代码请用 Exec 以区分 stdout / stderr。
	Runner func(ctx context.Context, args ...string) (string, error)
	// Exec 测试钩子：分别返回 stdout / stderr。
	Exec func(ctx context.Context, args ...string) (RunResult, error)
}

const maxOutputBytes = 8000

// cleanOutput 裁剪去噪：统一换行、去除首尾空白与空行，并限制单流最大长度（保留首尾关键信息）。
func cleanOutput(raw string) string {
	text := strings.ReplaceAll(raw, "\r\n", "\n")
	text = strings.ReplaceAll(text, "\r", "\n")
	lines := strings.Split(text, "\n")
	kept := make([]string, 0, len(lines))
	for _, line := range lines {
		line = strings.TrimSpace(line)
		if line != "" {
			kept = append(kept, line)
		}
	}
	joined := strings.Join(kept, "\n")
	if len(joined) > maxOutputBytes {
		joined = joined[:maxOutputBytes] + "…（输出过长已截断）"
	}
	return joined
}

// CombineOutput 合并 stdout 与 stderr（各自去噪，空串忽略）。
func CombineOutput(stdout, stderr string) string {
	out := strings.TrimSpace(stdout)
	errText := strings.TrimSpace(stderr)
	switch {
	case out == "" && errText == "":
		return ""
	case out == "":
		return errText
	case errText == "":
		return out
	default:
		return out + "\n" + errText
	}
}

// NewClient 解析 hdc 路径并创建客户端。
func NewClient(versionDir string) (*Client, error) {
	exe, _, err := Locate(versionDir)
	if err != nil {
		return nil, err
	}
	return &Client{ExePath: exe, Timeout: DefaultCommandTimeout}, nil
}

// runDetailed 执行 hdc 命令并分别保留 stdout / stderr（绝不吞掉失败输出）。
func (c *Client) runDetailed(ctx context.Context, args ...string) (RunResult, error) {
	if c.Exec != nil {
		res, err := c.Exec(ctx, args...)
		return RunResult{Stdout: cleanOutput(res.Stdout), Stderr: cleanOutput(res.Stderr)}, err
	}
	if c.Runner != nil {
		out, err := c.Runner(ctx, args...)
		return RunResult{Stdout: cleanOutput(out)}, err
	}
	timeout := c.Timeout
	if timeout <= 0 {
		timeout = DefaultCommandTimeout
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.CommandContext(runCtx, c.ExePath, args...)
	configureBackground(cmd)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	if err != nil && runCtx.Err() != nil {
		err = fmt.Errorf("命令超时（%s）：%w", timeout, runCtx.Err())
	}
	return RunResult{Stdout: cleanOutput(stdout.String()), Stderr: cleanOutput(stderr.String())}, err
}

// run 兼容旧调用：返回合并输出；失败时附带完整 stdout/stderr 的错误。
func (c *Client) run(ctx context.Context, args ...string) (string, error) {
	res, err := c.runDetailed(ctx, args...)
	text := CombineOutput(res.Stdout, res.Stderr)
	if err != nil {
		return text, &CommandError{Args: append([]string(nil), args...), Stdout: res.Stdout, Stderr: res.Stderr, Err: err}
	}
	return text, nil
}

// ListTargets 返回当前 hdc 可见设备列表。
func (c *Client) ListTargets(ctx context.Context) ([]string, error) {
	out, err := c.run(ctx, "list", "targets")
	if err != nil {
		return nil, err
	}
	targets := codeutil.ParseTargetsOutput(out)
	if len(targets) == 0 {
		return nil, ErrNoDevice
	}
	return targets, nil
}

// Connect 连接无线调试地址（IP:端口）。
func (c *Client) Connect(ctx context.Context, address string) error {
	if !codeutil.ValidWirelessAddr(address) {
		return fmt.Errorf("无线调试地址格式不正确，应为 IP:端口（例如 192.168.1.5:42555）")
	}
	_, err := c.run(ctx, "tconn", strings.TrimSpace(address))
	return err
}

// ReadUDID 执行 `hdc shell bm get --udid` 并解析严格 64 位十六进制 UDID。
func (c *Client) ReadUDID(ctx context.Context) (string, error) {
	out, err := c.run(ctx, "shell", "bm", "get", "--udid")
	if err != nil {
		return "", fmt.Errorf("读取 UDID 失败：%w", err)
	}
	udid, ok := codeutil.ParseUDIDOutput(out)
	if !ok {
		return "", fmt.Errorf("未读取到 64 位 UDID，请确认手机已解锁亮屏并允许调试授权")
	}
	return udid, nil
}

// DeviceInfo 连接手机后的结果（用于后续侧载安装）。
type DeviceInfo struct {
	UDID   string
	Target string
}

// PrepareDevice 按模式（usb / wifi）连接并读取 UDID。
func (c *Client) PrepareDevice(ctx context.Context, mode, address string) (*DeviceInfo, error) {
	if strings.EqualFold(strings.TrimSpace(mode), "wifi") {
		if err := c.Connect(ctx, address); err != nil {
			return nil, err
		}
	}
	targets, err := c.ListTargets(ctx)
	if err != nil {
		return nil, err
	}
	udid, err := c.ReadUDID(ctx)
	if err != nil {
		return nil, err
	}
	return &DeviceInfo{UDID: udid, Target: targets[0]}, nil
}

// RemoteHapPath 稳健三步安装时手机端临时安装包路径。
const RemoteHapPath = "/data/local/tmp/sfa_install.hap"

// Reconnect 安装前确认手机通道存活：
//   - 无线模式先 `hdc tconn <ip:port>` 重新连接（等签发/下载期间无线连接可能已断开）；
//   - 再 `hdc -t <target> shell echo ok` 验证通道真的可用。
func (c *Client) Reconnect(ctx context.Context, mode, target string) error {
	t := strings.TrimSpace(target)
	if t == "" {
		return errors.New("缺少目标设备标识，无法重连手机")
	}
	wireless := strings.EqualFold(strings.TrimSpace(mode), "wifi") ||
		(codeutil.ValidWirelessAddr(t) && !strings.EqualFold(strings.TrimSpace(mode), "usb"))
	if wireless {
		if _, err := c.run(ctx, "tconn", t); err != nil {
			return fmt.Errorf("无线调试重连失败（tconn %s）：%w", t, err)
		}
	}
	out, err := c.run(ctx, "-t", t, "shell", "echo", "ok")
	if err != nil {
		return fmt.Errorf("手机通道不可用（shell echo ok）：%w", err)
	}
	if !strings.Contains(strings.ToLower(out), "ok") {
		return fmt.Errorf("手机通道不可用（shell echo ok 返回：%q）", strings.TrimSpace(out))
	}
	return nil
}

// Install 覆盖安装专属 .hap（保留数据）。失败时返回包含完整 stdout/stderr 的 *CommandError。
func (c *Client) Install(ctx context.Context, target, hapPath string) (string, error) {
	if strings.TrimSpace(target) == "" {
		return "", errors.New("缺少目标设备标识，无法安装")
	}
	if strings.TrimSpace(hapPath) == "" {
		return "", errors.New("缺少安装包路径")
	}
	return c.run(ctx, "-t", target, "install", "-r", hapPath)
}

var installErrorCodeRe = regexp.MustCompile(`(?i)9568\d{3}|code\s*[:=]\s*\d{4,}`)

// shouldFallbackInstall 判断是否回退稳健三步安装：
// `install -r` 返回非 0 且输出为空（仅 exit status 1）或属于 hdc 传输/封装异常（没有精确错误码）。
func shouldFallbackInstall(output string) bool {
	text := strings.TrimSpace(output)
	if text == "" {
		return true
	}
	return !installErrorCodeRe.MatchString(text)
}

// installOutputOK 判断安装命令输出是否为成功结果（无错误码且无失败/错误文本）。
// hdc / bm install 的成功文案随版本略有差异（install bundle successfully. 等），
// 以「未出现错误码与失败关键字」为准，避免误判成功为失败而重复安装。
func installOutputOK(output string) bool {
	lower := strings.ToLower(output)
	if installErrorCodeRe.MatchString(output) {
		return false
	}
	if strings.Contains(lower, "fail") || strings.Contains(lower, "error:") {
		return false
	}
	return true
}

// InstallRobust 稳健安装：先 `hdc -t <target> install -r <hap>`；
// 若失败且输出为空或属于 hdc 传输/封装异常，自动回退为与服务端 OTA 同款三步：
// `file send` → `shell bm install -p /data/local/tmp/sfa_install.hap` → `shell rm -f`。
func (c *Client) InstallRobust(ctx context.Context, target, hapPath string, log func(string)) (string, error) {
	if strings.TrimSpace(target) == "" {
		return "", errors.New("缺少目标设备标识，无法安装")
	}
	if strings.TrimSpace(hapPath) == "" {
		return "", errors.New("缺少安装包路径")
	}
	emit := func(line string) {
		if log != nil && strings.TrimSpace(line) != "" {
			log(line)
		}
	}
	firstArgs := []string{"-t", target, "install", "-r", hapPath}
	res, err := c.runDetailed(ctx, firstArgs...)
	firstOut := CombineOutput(res.Stdout, res.Stderr)
	if err == nil && installOutputOK(firstOut) {
		return firstOut, nil
	}
	if err == nil {
		err = errors.New("hdc install 返回异常输出（未确认安装成功）")
	}
	if !shouldFallbackInstall(firstOut) {
		return firstOut, &CommandError{Args: firstArgs, Stdout: res.Stdout, Stderr: res.Stderr, Err: err}
	}
	if strings.TrimSpace(firstOut) == "" {
		emit("hdc install -r 执行失败且未输出任何 stdout/stderr，自动回退稳健三步安装（file send + bm install -p）…")
	} else {
		emit("hdc install -r 输出异常，自动回退稳健三步安装（file send + bm install -p）…")
		emit("hdc install 输出：" + firstOut)
	}
	var collected []string
	push := func(text string) {
		text = strings.TrimSpace(text)
		if text == "" {
			return
		}
		if len(collected) == 0 || collected[len(collected)-1] != text {
			collected = append(collected, text)
		}
	}
	sendArgs := []string{"-t", target, "file", "send", hapPath, RemoteHapPath}
	sendRes, sendErr := c.runDetailed(ctx, sendArgs...)
	sendOut := CombineOutput(sendRes.Stdout, sendRes.Stderr)
	push(sendOut)
	if sendErr != nil {
		emit("hdc file send 失败：" + sendErr.Error())
		rmRes, _ := c.runDetailed(ctx, "-t", target, "shell", "rm", "-f", RemoteHapPath)
		_ = rmRes
		return strings.Join(collected, "\n"), &CommandError{Args: sendArgs, Stdout: sendRes.Stdout, Stderr: sendRes.Stderr, Err: sendErr}
	}
	emit("安装包已推送到手机：" + RemoteHapPath)
	bmArgs := []string{"-t", target, "shell", "bm", "install", "-p", RemoteHapPath}
	bmRes, bmErr := c.runDetailed(ctx, bmArgs...)
	bmOut := CombineOutput(bmRes.Stdout, bmRes.Stderr)
	push(bmOut)
	rmRes, _ := c.runDetailed(ctx, "-t", target, "shell", "rm", "-f", RemoteHapPath)
	_ = rmRes
	if bmErr != nil || !installOutputOK(bmOut) {
		if bmErr == nil {
			bmErr = errors.New("bm install 未返回安装成功")
		}
		return strings.Join(collected, "\n"), &CommandError{Args: bmArgs, Stdout: bmRes.Stdout, Stderr: bmRes.Stderr, Err: bmErr}
	}
	return strings.Join(collected, "\n"), nil
}

// PlatformNote 仅用于日志展示（windows/amd64 等）。
func PlatformNote() string { return runtime.GOOS + "/" + runtime.GOARCH }
