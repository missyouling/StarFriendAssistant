package flow

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"sfa-installer/internal/api"
	"sfa-installer/internal/hdc"
)

const testUDID = "61BCBFF0A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4"

type fakeDevice struct {
	info           *hdc.DeviceInfo
	prepareErr     error
	reconnectErr   error
	reconnectCalls int
	installErr     error
	installOutput  string
	installArg     string
	installed      int
	robustLogs     []string
}

func (f *fakeDevice) PrepareDevice(_ context.Context, mode, address string) (*hdc.DeviceInfo, error) {
	if f.prepareErr != nil {
		return nil, f.prepareErr
	}
	return f.info, nil
}

func (f *fakeDevice) Reconnect(_ context.Context, mode, target string) error {
	f.reconnectCalls++
	return f.reconnectErr
}

func (f *fakeDevice) Install(_ context.Context, target, hapPath string) (string, error) {
	f.installed++
	f.installArg = target + "|" + hapPath
	if f.installErr != nil {
		return "error: install failed", f.installErr
	}
	return "install bundle successfully.", nil
}

func (f *fakeDevice) InstallRobust(_ context.Context, target, hapPath string, log func(string)) (string, error) {
	f.installed++
	f.installArg = target + "|" + hapPath
	if f.installErr != nil {
		out := f.installOutput
		if out == "" {
			out = "error: install failed"
		}
		if log != nil {
			log("hdc install -r 输出异常，自动回退稳健三步安装（file send + bm install -p）…")
		}
		return out, f.installErr
	}
	if log != nil {
		log("hdc 回退三步安装完成")
	}
	return "install bundle successfully.", nil
}

type fakeBackend struct {
	submitResult *api.SubmitResult
	submitErr    error
	statuses     []*api.StatusResult
	statusCalls  int
	downloads    []*api.DownloadResult
	downloadErrs []error
	downloadCall int
	lastExpected string
}

func (f *fakeBackend) SubmitUDID(_ context.Context, code, udid string) (*api.SubmitResult, error) {
	if f.submitErr != nil {
		return nil, f.submitErr
	}
	return f.submitResult, nil
}

func (f *fakeBackend) Status(_ context.Context, code string, requestID int) (*api.StatusResult, error) {
	idx := f.statusCalls
	f.statusCalls++
	if idx >= len(f.statuses) {
		idx = len(f.statuses) - 1
	}
	return f.statuses[idx], nil
}

func (f *fakeBackend) DownloadHAP(_ context.Context, code string, requestID int, destDir, udid,
	expectedSHA string, onProgress func(int64, int64)) (*api.DownloadResult, error) {
	f.lastExpected = expectedSHA
	idx := f.downloadCall
	f.downloadCall++
	if idx < len(f.downloadErrs) && f.downloadErrs[idx] != nil {
		return nil, f.downloadErrs[idx]
	}
	if onProgress != nil {
		onProgress(50, 100)
		onProgress(100, 100)
	}
	if idx >= len(f.downloads) {
		idx = len(f.downloads) - 1
	}
	return f.downloads[idx], nil
}

type recordObserver struct {
	logs     []string
	progress []Progress
}

func (r *recordObserver) Log(line string) { r.logs = append(r.logs, line) }
func (r *recordObserver) Progress(p Progress) { r.progress = append(r.progress, p) }

func baseOptions(t *testing.T) Options {
	return Options{
		Mode: "usb", Code: "GOOD-CODE-2345", WorkDir: t.TempDir(),
		PollInterval: 5 * time.Millisecond, PollTimeout: 200 * time.Millisecond,
	}
}

func TestRunHappyPath(t *testing.T) {
	dev := &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "127.0.0.1:5555"}}
	back := &fakeBackend{
		submitResult: &api.SubmitResult{OK: true, RequestID: 9, Status: "pending", Message: "已登记"},
		statuses: []*api.StatusResult{
			{OK: true, Status: "signing", ProgressText: "正在重签专属安装包"},
			{OK: true, Status: "signed", ProgressText: "签发完成", SHA256: "digest", Size: 100},
		},
		downloads: []*api.DownloadResult{{Path: "/tmp/sfa-61BCBFF0.hap", SHA256: "digest", Size: 100}},
	}
	obs := &recordObserver{}
	res, err := Run(context.Background(), dev, back, obs, baseOptions(t))
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if res.UDID != testUDID || res.RequestID != 9 || res.Status != "signed" || res.Manual {
		t.Fatalf("结果异常：%+v", res)
	}
	if back.lastExpected != "digest" {
		t.Fatalf("下载未传入签名中的 sha256：%q", back.lastExpected)
	}
	if dev.installed != 1 || !strings.Contains(dev.installArg, "127.0.0.1:5555|") {
		t.Fatalf("未调用安装：%+v", dev)
	}
	steps := map[int]bool{}
	for _, p := range obs.progress {
		steps[p.Step] = true
	}
	for step := 1; step <= TotalSteps; step++ {
		if !steps[step] {
			t.Fatalf("缺少第 %d 步进度事件：%+v", step, obs.progress)
		}
	}
	last := obs.progress[len(obs.progress)-1]
	if last.Status != "done" || last.Percent != 100 || !strings.Contains(last.Message, "安装完成") {
		t.Fatalf("最终进度异常：%+v", last)
	}
	joined := strings.Join(obs.logs, "\n")
	for _, want := range []string{"已读取到 64 位 UDID", "签发请求编号 #9", "正在重签专属安装包", "校验通过", "install"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("日志缺少 %q：\n%s", want, joined)
		}
	}
}

func TestRunQueuedManualStopsWithoutPolling(t *testing.T) {
	obs := &recordObserver{}
	back := &fakeBackend{submitResult: &api.SubmitResult{OK: true, RequestID: 3, Status: "queued_manual",
		Message: "自动签发失败，已转入人工队列：AgcError"}}
	res, err := Run(context.Background(), &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "t"}},
		back, obs, baseOptions(t))
	if err != nil {
		t.Fatalf("queued_manual 不应返回错误：%v", err)
	}
	if !res.Manual || res.Status != "queued_manual" || !strings.Contains(res.Message, "AgcError") {
		t.Fatalf("queued_manual 结果异常：%+v", res)
	}
	if back.statusCalls != 0 {
		t.Fatalf("queued_manual 不应继续轮询，实际轮询 %d 次", back.statusCalls)
	}
	if back.downloadCall != 0 {
		t.Fatalf("queued_manual 不应下载")
	}
	last := obs.progress[len(obs.progress)-1]
	if last.Status != "manual" || !strings.Contains(last.Message, "人工队列") {
		t.Fatalf("人工队列进度异常：%+v", last)
	}
}

func TestRunStatusQueuedManualStopsPolling(t *testing.T) {
	back := &fakeBackend{
		submitResult: &api.SubmitResult{OK: true, RequestID: 4, Status: "pending"},
		statuses: []*api.StatusResult{
			{OK: true, Status: "signing", ProgressText: "正在重签"},
			{OK: true, Status: "queued_manual", Message: "自动签发失败，已转入人工队列"},
		},
	}
	obs := &recordObserver{}
	res, err := Run(context.Background(), &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "t"}},
		back, obs, baseOptions(t))
	if err != nil || !res.Manual {
		t.Fatalf("轮询到 queued_manual 应返回 Manual：res=%+v err=%v", res, err)
	}
	if back.statusCalls != 2 {
		t.Fatalf("应在 queued_manual 立即停止，实际轮询 %d 次", back.statusCalls)
	}
}

func TestRunUnauthorizedAtSubmitReturnsCodeError(t *testing.T) {
	back := &fakeBackend{submitErr: &api.Error{StatusCode: 401, Message: "接入码已过期", Unauthorized: true}}
	_, err := Run(context.Background(), &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "t"}},
		back, &recordObserver{}, baseOptions(t))
	var uerr *UserError
	if !errors.As(err, &uerr) || uerr.Kind != "unauthorized" || uerr.Step != 2 {
		t.Fatalf("预期 unauthorized 错误，实际：%v", err)
	}
	if !strings.Contains(uerr.Message, "过期") {
		t.Fatalf("错误文案未透传：%s", uerr.Message)
	}
}

func TestRunTimeoutAndFailedAndDownloadRetryAndInstallFail(t *testing.T) {
	t.Run("轮询超时", func(t *testing.T) {
		back := &fakeBackend{
			submitResult: &api.SubmitResult{OK: true, RequestID: 5, Status: "pending"},
			statuses:     []*api.StatusResult{{OK: true, Status: "signing", ProgressText: "正在重签"}},
		}
		opts := baseOptions(t)
		opts.PollInterval = 10 * time.Millisecond
		opts.PollTimeout = 35 * time.Millisecond
		_, err := Run(context.Background(), &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "t"}},
			back, &recordObserver{}, opts)
		var uerr *UserError
		if !errors.As(err, &uerr) || uerr.Kind != "timeout" || uerr.Step != 3 {
			t.Fatalf("预期 timeout：%v", err)
		}
	})
	t.Run("failed 状态", func(t *testing.T) {
		back := &fakeBackend{
			submitResult: &api.SubmitResult{OK: true, RequestID: 5, Status: "pending"},
			statuses:     []*api.StatusResult{{OK: true, Status: "failed", Message: "重签失败：mock"}},
		}
		_, err := Run(context.Background(), &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "t"}},
			back, &recordObserver{}, baseOptions(t))
		var uerr *UserError
		if !errors.As(err, &uerr) || uerr.Kind != "failed" || !strings.Contains(uerr.Message, "重签失败") {
			t.Fatalf("预期 failed：%v", err)
		}
	})
	t.Run("校验失败自动重试一次后成功", func(t *testing.T) {
		back := &fakeBackend{
			submitResult: &api.SubmitResult{OK: true, RequestID: 6, Status: "pending"},
			statuses:     []*api.StatusResult{{OK: true, Status: "signed", SHA256: "digest"}},
			downloads:    []*api.DownloadResult{{Path: "p", SHA256: "digest", Size: 1}},
			downloadErrs: []error{api.ErrChecksum, nil},
		}
		obs := &recordObserver{}
		dev := &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "t"}}
		res, err := Run(context.Background(), dev, back, obs, baseOptions(t))
		if err != nil || res == nil {
			t.Fatalf("重试后应成功：%v", err)
		}
		if back.downloadCall != 2 {
			t.Fatalf("预期下载 2 次，实际 %d", back.downloadCall)
		}
		if !strings.Contains(strings.Join(obs.logs, "\n"), "重新下载") {
			t.Fatal("缺少重新下载日志")
		}
	})
	t.Run("安装失败", func(t *testing.T) {
		back := &fakeBackend{
			submitResult: &api.SubmitResult{OK: true, RequestID: 8, Status: "pending"},
			statuses:     []*api.StatusResult{{OK: true, Status: "signed", SHA256: "digest"}},
			downloads:    []*api.DownloadResult{{Path: "p", SHA256: "digest", Size: 1}},
		}
		dev := &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "t"},
			installErr: errors.New("安装失败：设备未授权")}
		_, err := Run(context.Background(), dev, back, &recordObserver{}, baseOptions(t))
		var uerr *UserError
		if !errors.As(err, &uerr) || uerr.Kind != "install" || uerr.Step != 5 {
			t.Fatalf("预期 install 错误：%v", err)
		}
	})
	t.Run("读 UDID 失败", func(t *testing.T) {
		dev := &fakeDevice{prepareErr: hdc.ErrNoDevice}
		_, err := Run(context.Background(), dev, &fakeBackend{}, &recordObserver{}, baseOptions(t))
		var uerr *UserError
		if !errors.As(err, &uerr) || uerr.Kind != "udid" || uerr.Step != 1 {
			t.Fatalf("预期 udid 错误：%v", err)
		}
		if !strings.Contains(uerr.Message, "始终信任") {
			t.Fatalf("USB 未授权提示不清晰：%s", uerr.Message)
		}
	})
}

func TestRunRequiresCode(t *testing.T) {
	opts := baseOptions(t)
	opts.Code = " "
	_, err := Run(context.Background(), &fakeDevice{}, &fakeBackend{}, &recordObserver{}, opts)
	var uerr *UserError
	if !errors.As(err, &uerr) || uerr.Kind != "unauthorized" {
		t.Fatalf("缺接入码应提示：%v", err)
	}
}

// ================================================================ Gate 19A-Installer-Hotfix
func TestRunReusesVerifiedLocalHapOnRetry(t *testing.T) {
	opts := baseOptions(t)
	dest := filepath.Join(opts.WorkDir, "downloads")
	if err := os.MkdirAll(dest, 0o755); err != nil {
		t.Fatal(err)
	}
	content := []byte("verified-hap-payload")
	local := filepath.Join(dest, "sfa-61BCBFF0.hap")
	if err := os.WriteFile(local, content, 0o644); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(content)
	digest := hex.EncodeToString(sum[:])
	back := &fakeBackend{
		submitResult: &api.SubmitResult{OK: true, RequestID: 11, Status: "signed", Message: "已签发"},
		statuses:     []*api.StatusResult{{OK: true, Status: "signed", SHA256: digest, Size: int64(len(content))}},
	}
	dev := &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "192.168.1.5:42555"}}
	obs := &recordObserver{}
	res, err := Run(context.Background(), dev, back, obs, opts)
	if err != nil {
		t.Fatalf("复用本地安装包重试失败：%v", err)
	}
	if back.downloadCall != 0 {
		t.Fatalf("本地已校验一致时不应重新下载，实际调用 %d 次", back.downloadCall)
	}
	if res.HAPPath != local || res.SHA256 != digest {
		t.Fatalf("结果未指向复用的本地安装包：%+v", res)
	}
	if dev.reconnectCalls != 1 || dev.installed != 1 {
		t.Fatalf("重试应执行重连 + 安装：reconnect=%d installed=%d", dev.reconnectCalls, dev.installed)
	}
	joined := strings.Join(obs.logs, "\n")
	if !strings.Contains(joined, "跳过重新下载") || !strings.Contains(joined, "确认手机连接") {
		t.Fatalf("日志缺少复用/重连说明：\n%s", joined)
	}
}

func TestRunReconnectsBeforeInstallAndLogsFullHdcOutput(t *testing.T) {
	back := &fakeBackend{
		submitResult: &api.SubmitResult{OK: true, RequestID: 12, Status: "pending"},
		statuses:     []*api.StatusResult{{OK: true, Status: "signed", SHA256: "digest"}},
		downloads:    []*api.DownloadResult{{Path: "sfa-61BCBFF0.hap", SHA256: "digest", Size: 1}},
	}
	output := "error: failed to install bundle. code:9568347 error: install failed due to signature inconsistent"
	dev := &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "192.168.1.5:42555"},
		installErr: errors.New("exit status 1"), installOutput: output}
	obs := &recordObserver{}
	_, err := Run(context.Background(), dev, back, obs, baseOptions(t))
	var uerr *UserError
	if !errors.As(err, &uerr) || uerr.Step != 5 || uerr.Kind != "install" {
		t.Fatalf("预期第 5 步 install 错误：%v", err)
	}
	if dev.reconnectCalls != 1 {
		t.Fatalf("安装前必须重连确认通道，实际 %d 次", dev.reconnectCalls)
	}
	for _, want := range []string{"9568347", "signature inconsistent", "排查建议", "卸载旧版"} {
		if !strings.Contains(uerr.Message, want) {
			t.Fatalf("错误信息缺少 %q：\n%s", want, uerr.Message)
		}
	}
	if !strings.Contains(uerr.Hint, "卸载旧版") {
		t.Fatalf("Hint 未映射 9568347：%q", uerr.Hint)
	}
	joined := strings.Join(obs.logs, "\n")
	if !strings.Contains(joined, "hdc 输出：error: failed to install bundle. code:9568347") {
		t.Fatalf("实时日志未逐行透出 hdc 输出：\n%s", joined)
	}
}

func TestRunReconnectFailureGivesWirelessHint(t *testing.T) {
	back := &fakeBackend{
		submitResult: &api.SubmitResult{OK: true, RequestID: 13, Status: "pending"},
		statuses:     []*api.StatusResult{{OK: true, Status: "signed", SHA256: "digest"}},
		downloads:    []*api.DownloadResult{{Path: "p", SHA256: "digest", Size: 1}},
	}
	dev := &fakeDevice{info: &hdc.DeviceInfo{UDID: testUDID, Target: "192.168.1.5:42555"},
		reconnectErr: errors.New("无线调试重连失败：hdc tconn 执行失败：Device not founded")}
	_, err := Run(context.Background(), dev, back, &recordObserver{}, baseOptions(t))
	var uerr *UserError
	if !errors.As(err, &uerr) || uerr.Step != 5 || uerr.Kind != "install" {
		t.Fatalf("预期第 5 步错误：%v", err)
	}
	if dev.installed != 0 {
		t.Fatalf("重连失败后不应继续安装")
	}
	if !strings.Contains(uerr.Message, "无线调试连接已断开") || !strings.Contains(uerr.Hint, "无线调试") {
		t.Fatalf("重连失败缺少中文排查提示：%s / %s", uerr.Message, uerr.Hint)
	}
}
