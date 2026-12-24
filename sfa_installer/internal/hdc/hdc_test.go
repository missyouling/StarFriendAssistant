package hdc

import (
	"context"
	"io/fs"
	"os"
	"path/filepath"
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
