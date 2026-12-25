package hdc

import (
	"context"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestEnsureExtractedWritesAndSkipsWhenIntact(t *testing.T) {
	dir := t.TempDir()
	exe, err := EnsureExtracted(dir)
	if err != nil {
		t.Fatalf("EnsureExtracted: %v", err)
	}
	if filepath.Base(exe) != hdcExeName {
		t.Fatalf("返回路径异常：%s", exe)
	}
	for _, name := range embeddedFiles {
		dst := filepath.Join(dir, name)
		want, err := fs.ReadFile(embedded, "bin/"+name)
		if err != nil {
			t.Fatalf("读取内嵌 %s: %v", name, err)
		}
		info, err := os.Stat(dst)
		if err != nil {
			t.Fatalf("释放文件不存在 %s: %v", name, err)
		}
		if info.Size() != int64(len(want)) {
			t.Fatalf("%s 大小不一致：got %d want %d", name, info.Size(), len(want))
		}
	}
	// 重复启动：文件已存在且大小一致 → 不重写（修改时间保持不变）
	hdcPath := filepath.Join(dir, hdcExeName)
	before, err := os.Stat(hdcPath)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := EnsureExtracted(dir); err != nil {
		t.Fatalf("第二次 EnsureExtracted: %v", err)
	}
	after, err := os.Stat(hdcPath)
	if err != nil {
		t.Fatal(err)
	}
	if !before.ModTime().Equal(after.ModTime()) {
		t.Fatal("文件未损坏时不应重复写入 hdc.exe")
	}
	// 模拟损坏：大小异常 → 自动重写恢复
	if err := os.WriteFile(hdcPath, []byte("broken"), 0o755); err != nil {
		t.Fatal(err)
	}
	if _, err := EnsureExtracted(dir); err != nil {
		t.Fatalf("损坏后 EnsureExtracted: %v", err)
	}
	want, _ := fs.ReadFile(embedded, "bin/"+hdcExeName)
	got, _ := os.ReadFile(hdcPath)
	if len(got) != len(want) {
		t.Fatalf("损坏文件未被完整重写：got %d want %d", len(got), len(want))
	}
}

func TestClientPrepareDeviceUSBAndWireless(t *testing.T) {
	udid := "61BCBFF0A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4"
	var calls [][]string
	client := &Client{ExePath: "hdc", Runner: func(_ context.Context, args ...string) (string, error) {
		calls = append(calls, append([]string(nil), args...))
		switch args[0] {
		case "list":
			return "127.0.0.1:5555\r\n", nil
		case "shell":
			return "udid of current device is : " + udid + "\r\n", nil
		default:
			return "", nil
		}
	}}
	ctx := context.Background()
	usb, err := client.PrepareDevice(ctx, "usb", "")
	if err != nil {
		t.Fatalf("USB PrepareDevice: %v", err)
	}
	if usb.UDID != udid || usb.Target != "127.0.0.1:5555" {
		t.Fatalf("USB 结果异常：%+v", usb)
	}
	wifi, err := client.PrepareDevice(ctx, "wifi", "192.168.1.5:42555")
	if err != nil {
		t.Fatalf("无线 PrepareDevice: %v", err)
	}
	if wifi.UDID != udid {
		t.Fatalf("无线 UDID 异常：%+v", wifi)
	}
	foundTconn := false
	for _, call := range calls {
		if call[0] == "tconn" && call[1] == "192.168.1.5:42555" {
			foundTconn = true
		}
	}
	if !foundTconn {
		t.Fatalf("无线模式未调用 tconn：%v", calls)
	}
	// 无线地址非法：明确报错且不执行命令
	if _, err := client.PrepareDevice(ctx, "wifi", "not-an-addr"); err == nil {
		t.Fatal("非法无线地址应报错")
	}
}

func TestClientInstallAndErrors(t *testing.T) {
	ctx := context.Background()
	var gotArgs []string
	client := &Client{ExePath: "hdc", Runner: func(_ context.Context, args ...string) (string, error) {
		gotArgs = append([]string(nil), args...)
		return "install bundle successfully", nil
	}}
	out, err := client.Install(ctx, "127.0.0.1:5555", `C:\temp\sfa.hap`)
	if err != nil {
		t.Fatalf("Install: %v", err)
	}
	if out == "" {
		t.Fatal("缺少安装输出")
	}
	want := []string{"-t", "127.0.0.1:5555", "install", "-r", `C:\temp\sfa.hap`}
	if len(gotArgs) != len(want) {
		t.Fatalf("安装参数异常：%v", gotArgs)
	}
	for i := range want {
		if gotArgs[i] != want[i] {
			t.Fatalf("安装参数[%d] = %q，want %q", i, gotArgs[i], want[i])
		}
	}
	// 空目标 / 空路径拒绝
	if _, err := client.Install(ctx, "", "x.hap"); err == nil {
		t.Fatal("空目标应报错")
	}
	// 无设备：[Empty] 解析为空列表 → ErrNoDevice
	emptyClient := &Client{ExePath: "hdc", Runner: func(_ context.Context, args ...string) (string, error) {
		return "[Empty]\r\n", nil
	}}
	if _, err := emptyClient.ListTargets(ctx); err != ErrNoDevice {
		t.Fatalf("应返回 ErrNoDevice，实际：%v", err)
	}
	// 读不到 UDID：输出不含 64 位 hex
	badClient := &Client{ExePath: "hdc", Runner: func(_ context.Context, args ...string) (string, error) {
		return "error: no device", nil
	}}
	if _, err := badClient.ReadUDID(ctx); err == nil {
		t.Fatal("无 UDID 输出应报错")
	}
}

// ================================================================ Gate 19A-Installer-Hotfix
func TestCommandErrorExposesStdoutAndStderr(t *testing.T) {
	ctx := context.Background()
	client := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		return RunResult{Stdout: "stdout-line-1", Stderr: "stderr-line-1"}, errors.New("exit status 1")
	}}
	out, err := client.Install(ctx, "10.247.84.20:43925", `C:/tmp/sfa-61BCBFF0.hap`)
	if err == nil {
		t.Fatal("非 0 退出应返回错误")
	}
	if !strings.Contains(out, "stdout-line-1") || !strings.Contains(out, "stderr-line-1") {
		t.Fatalf("合并输出缺少 stdout/stderr：%q", out)
	}
	var cmdErr *CommandError
	if !errors.As(err, &cmdErr) {
		t.Fatalf("错误应为 *CommandError：%T", err)
	}
	if strings.TrimSpace(cmdErr.Stdout) != "stdout-line-1" || strings.TrimSpace(cmdErr.Stderr) != "stderr-line-1" {
		t.Fatalf("CommandError 未保留完整 stdout/stderr：%+v", cmdErr)
	}
	for _, want := range []string{"install", "exit status 1", "stdout-line-1", "stderr-line-1"} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("错误文本缺少 %q：%s", want, err.Error())
		}
	}
	// 空输出失败也必须保留 exit status 语义（不再只显示 exit status 1 而无命令上下文）
	empty := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		return RunResult{}, errors.New("exit status 1")
	}}
	out, err = empty.Install(ctx, "10.247.84.20:43925", `C:/tmp/x.hap`)
	if err == nil || out != "" {
		t.Fatalf("空输出失败应返回错误：out=%q err=%v", out, err)
	}
	if !strings.Contains(err.Error(), "install -r") || !strings.Contains(err.Error(), "exit status 1") {
		t.Fatalf("空输出失败错误信息缺少命令/退出码：%v", err)
	}
}

func TestDiagnoseMapsCommonHarmonyErrors(t *testing.T) {
	cases := []struct {
		input string
		want  string
	}{
		{"hdc tconn 执行失败：Device not founded", "无线调试连接已断开"},
		{"Connect failed: connection refused", "无线调试连接已断开"},
		{"error: failed to install bundle. code:9568322", "描述文件未包含此设备"},
		{"error: failed to install bundle. code:9568332", "描述文件未包含此设备"},
		{"verify failed: udid not match", "描述文件未包含此设备"},
		{"error: failed to install bundle. code:9568347", "卸载旧版"},
		{"signature inconsistent", "卸载旧版"},
		{"error: failed to install bundle. code:9568289", "权限校验未通过"},
		{"permission denied", "权限校验未通过"},
		{"something totally unknown", DiagnosisDefault},
		{"", DiagnosisDefault},
	}
	for _, tc := range cases {
		got := Diagnose(tc.input)
		if !strings.Contains(got, tc.want) {
			t.Fatalf("Diagnose(%q) = %q，期望包含 %q", tc.input, got, tc.want)
		}
	}
}

func TestReconnectWirelessRunsTconnAndEchoOk(t *testing.T) {
	ctx := context.Background()
	var calls [][]string
	client := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		calls = append(calls, append([]string(nil), args...))
		if args[0] == "-t" && len(args) >= 5 && args[3] == "echo" {
			return RunResult{Stdout: "ok"}, nil
		}
		return RunResult{Stdout: "connected"}, nil
	}}
	if err := client.Reconnect(ctx, "wifi", "10.247.84.20:43925"); err != nil {
		t.Fatalf("Reconnect: %v", err)
	}
	if len(calls) != 2 {
		t.Fatalf("无线重连应执行 2 条命令，实际：%v", calls)
	}
	if calls[0][0] != "tconn" || calls[0][1] != "10.247.84.20:43925" {
		t.Fatalf("第一条命令应为 tconn：%v", calls[0])
	}
	wantEcho := []string{"-t", "10.247.84.20:43925", "shell", "echo", "ok"}
	for i := range wantEcho {
		if calls[1][i] != wantEcho[i] {
			t.Fatalf("第二条命令应为 shell echo ok：%v", calls[1])
		}
	}
	// USB 模式即使 target 形如 ip:port 也不做 tconn，仍校验 echo ok
	calls = nil
	usb := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		calls = append(calls, append([]string(nil), args...))
		return RunResult{Stdout: "ok"}, nil
	}}
	if err := usb.Reconnect(ctx, "usb", "127.0.0.1:5555"); err != nil {
		t.Fatalf("USB Reconnect: %v", err)
	}
	if len(calls) != 1 || calls[0][0] == "tconn" {
		t.Fatalf("USB 模式不应执行 tconn：%v", calls)
	}
	// echo ok 返回异常 → 报错并包含输出
	bad := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		if args[0] == "tconn" {
			return RunResult{}, nil
		}
		return RunResult{Stdout: "Device not founded"}, nil
	}}
	if err := bad.Reconnect(ctx, "wifi", "10.247.84.20:43925"); err == nil || !strings.Contains(err.Error(), "Device not founded") {
		t.Fatalf("echo ok 异常应报错：%v", err)
	}
}

func TestInstallRobustFallsBackToFileSendAndBmInstall(t *testing.T) {
	ctx := context.Background()
	var calls [][]string
	client := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		calls = append(calls, append([]string(nil), args...))
		joined := strings.Join(args, " ")
		switch {
		case strings.Contains(joined, "install -r"):
			// 现场故障：exit status 1 且 stdout/stderr 全空
			return RunResult{}, errors.New("exit status 1")
		case strings.Contains(joined, "file send"):
			return RunResult{Stdout: "FileTransfer finish, Size:18641996"}, nil
		case strings.Contains(joined, "bm install"):
			return RunResult{Stdout: "install bundle successfully."}, nil
		case strings.Contains(joined, "rm -f"):
			return RunResult{Stdout: ""}, nil
		default:
			return RunResult{}, nil
		}
	}}
	var logs []string
	out, err := client.InstallRobust(ctx, "10.247.84.20:43925", `C:/downloads/sfa-61BCBFF0.hap`,
		func(line string) { logs = append(logs, line) })
	if err != nil {
		t.Fatalf("回退三步安装应成功：%v（out=%s）", err, out)
	}
	if !strings.Contains(out, "install bundle successfully") {
		t.Fatalf("输出缺少安装成功标记：%q", out)
	}
	if len(calls) != 4 {
		t.Fatalf("应依次执行 install -r → file send → bm install → rm，实际：%v", calls)
	}
	if calls[0][2] != "install" || calls[1][2] != "file" || calls[1][3] != "send" ||
		calls[2][2] != "shell" || calls[2][3] != "bm" || calls[2][4] != "install" ||
		calls[3][2] != "shell" || calls[3][3] != "rm" {
		t.Fatalf("回退命令顺序异常：%v", calls)
	}
	if calls[1][5] != RemoteHapPath || calls[2][6] != RemoteHapPath {
		t.Fatalf("回退路径应使用 %s：%v", RemoteHapPath, calls)
	}
	joinedLogs := strings.Join(logs, "\n")
	if !strings.Contains(joinedLogs, "自动回退稳健三步安装") {
		t.Fatalf("日志缺少回退说明：%s", joinedLogs)
	}
}

func TestInstallRobustDirectSuccessAndPreciseErrorNoFallback(t *testing.T) {
	ctx := context.Background()
	// 直接成功：不触发回退
	var calls [][]string
	okClient := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		calls = append(calls, append([]string(nil), args...))
		return RunResult{Stdout: "install bundle successfully."}, nil
	}}
	out, err := okClient.InstallRobust(ctx, "127.0.0.1:5555", "sfa.hap", nil)
	if err != nil || !strings.Contains(out, "successfully") {
		t.Fatalf("直接安装应成功：%q %v", out, err)
	}
	if len(calls) != 1 {
		t.Fatalf("直接成功后不应回退：%v", calls)
	}
	// 精确错误码（9568322）：不回退，直接把错误码透出
	var preciseCalls [][]string
	precise := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		preciseCalls = append(preciseCalls, append([]string(nil), args...))
		return RunResult{Stdout: "error: failed to install bundle. code:9568322 error: verify failed"}, errors.New("exit status 1")
	}}
	out, err = precise.InstallRobust(ctx, "127.0.0.1:5555", "sfa.hap", nil)
	if err == nil {
		t.Fatal("精确错误码应返回失败")
	}
	if len(preciseCalls) != 1 {
		t.Fatalf("已有精确错误码时不应回退：%v", preciseCalls)
	}
	if !strings.Contains(out, "9568322") || !strings.Contains(err.Error(), "9568322") {
		t.Fatalf("精确错误码未透出：out=%q err=%v", out, err)
	}
}

func TestInstallRobustBmInstallFailureStillCleansUpAndReportsCode(t *testing.T) {
	ctx := context.Background()
	var rmCalled bool
	client := &Client{ExePath: "hdc", Exec: func(_ context.Context, args ...string) (RunResult, error) {
		joined := strings.Join(args, " ")
		switch {
		case strings.Contains(joined, "install -r"):
			return RunResult{}, errors.New("exit status 1")
		case strings.Contains(joined, "file send"):
			return RunResult{Stdout: "FileTransfer finish"}, nil
		case strings.Contains(joined, "bm install"):
			return RunResult{Stdout: "error: failed to install bundle. code:9568347 error: signature inconsistent"},
				errors.New("exit status 1")
		case strings.Contains(joined, "rm -f"):
			rmCalled = true
			return RunResult{}, nil
		}
		return RunResult{}, nil
	}}
	out, err := client.InstallRobust(ctx, "10.247.84.20:43925", "sfa.hap", nil)
	if err == nil {
		t.Fatal("bm install 失败应返回错误")
	}
	if !rmCalled {
		t.Fatal("安装失败后仍应清理手机端临时安装包")
	}
	var cmdErr *CommandError
	if !errors.As(err, &cmdErr) {
		t.Fatalf("应为 *CommandError：%T", err)
	}
	if !strings.Contains(out, "9568347") || !strings.Contains(err.Error(), "9568347") {
		t.Fatalf("bm install 错误码未透出：out=%q err=%v", out, err)
	}
	if !strings.Contains(Diagnose(out), "卸载旧版") {
		t.Fatalf("诊断映射未识别 9568347：%s", Diagnose(out))
	}
}
