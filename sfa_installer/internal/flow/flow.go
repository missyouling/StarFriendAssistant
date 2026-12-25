// Package flow 编排「读 UDID → 提交 → 轮询签发 → 下载校验 → 侧载安装」5 步流水线。
package flow

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"sfa-installer/internal/api"
	"sfa-installer/internal/hdc"
)

// TotalSteps 流水线总步数。
const TotalSteps = 5

// Device 抽象 hdc 设备操作（测试可替换）。
type Device interface {
	PrepareDevice(ctx context.Context, mode, address string) (*hdc.DeviceInfo, error)
	Reconnect(ctx context.Context, mode, target string) error
	Install(ctx context.Context, target, hapPath string) (string, error)
	InstallRobust(ctx context.Context, target, hapPath string, log func(string)) (string, error)
}

// Backend 抽象安装助手 HTTP API（*api.Client 满足）。
type Backend interface {
	SubmitUDID(ctx context.Context, code, udid string) (*api.SubmitResult, error)
	Status(ctx context.Context, code string, requestID int) (*api.StatusResult, error)
	DownloadHAP(ctx context.Context, code string, requestID int, destDir, udid, expectedSHA string,
		onProgress func(downloaded, total int64)) (*api.DownloadResult, error)
}

// Progress 是推送给前端的进度事件。
type Progress struct {
	Step    int    `json:"step"`
	Total   int    `json:"total"`
	Phase   string `json:"phase"`
	Title   string `json:"title"`
	Message string `json:"message"`
	Percent int    `json:"percent"`
	Status  string `json:"status"` // running / done / manual / error
}

// Observer 接收日志与进度（Wails app 通过事件发射实现）。
type Observer interface {
	Log(line string)
	Progress(p Progress)
}

// Options 是一次安装的参数。
type Options struct {
	Mode          string // usb / wifi
	Address       string // wifi: IP:端口
	Code          string // 10 分钟接入码
	WorkDir       string // %LOCALAPPDATA%\StarFriendHelper（下载到 downloads 子目录）
	PollInterval  time.Duration
	PollTimeout   time.Duration
	DownloadTries int
}

// Result 是成功（或转入人工队列）后的结果。
type Result struct {
	UDID      string `json:"udid"`
	Target    string `json:"target"`
	RequestID int    `json:"request_id"`
	Status    string `json:"status"`
	Manual    bool   `json:"manual"`
	Message   string `json:"message"`
	HAPPath   string `json:"hap_path"`
	SHA256    string `json:"sha256"`
	Size      int64  `json:"size"`
}

// UserError 带步骤与可读归类的错误（前端据此展示对应引导）。
type UserError struct {
	Step    int
	Kind    string // udid / unauthorized / need_confirm / submit / timeout / failed / download / checksum / install
	Message string
	Hint    string // 中文排查建议（由 hdc 错误码/关键字翻译而来）
	Cause   error
}

func (e *UserError) Error() string { return e.Message }
func (e *UserError) Unwrap() error { return e.Cause }

func userError(step int, kind, message string, cause error) *UserError {
	return &UserError{Step: step, Kind: kind, Message: message, Cause: cause}
}

// Run 执行完整 5 步流水线。queued_manual 不算错误：返回 Result{Manual:true}。
func Run(ctx context.Context, device Device, backend Backend, obs Observer, opts Options) (*Result, error) {
	if opts.PollInterval <= 0 {
		opts.PollInterval = 3 * time.Second
	}
	if opts.PollTimeout <= 0 {
		opts.PollTimeout = 180 * time.Second
	}
	if opts.DownloadTries <= 0 {
		opts.DownloadTries = 2 // 首次 + 校验失败重试 1 次
	}
	log := func(line string) {
		if obs != nil {
			obs.Log(line)
		}
	}
	progress := func(p Progress) {
		p.Total = TotalSteps
		if p.Percent < 0 {
			p.Percent = 0
		}
		if p.Percent > 100 {
			p.Percent = 100
		}
		if obs != nil {
			obs.Progress(p)
		}
	}
	code := strings.TrimSpace(opts.Code)
	if code == "" {
		return nil, userError(2, "unauthorized", "请输入网页「连接向导」生成的 10 分钟接入码", nil)
	}

	// ---------------- 第 1 步：连接手机并读取 UDID
	progress(Progress{Step: 1, Phase: "read_udid", Title: "连接手机并读取 UDID",
		Message: modeLabel(opts.Mode), Percent: 4, Status: "running"})
	if strings.EqualFold(opts.Mode, "wifi") {
		log("正在通过无线调试连接手机：" + strings.TrimSpace(opts.Address))
	} else {
		log("正在通过 USB 检测已授权的手机…")
	}
	info, err := device.PrepareDevice(ctx, opts.Mode, opts.Address)
	if err != nil {
		log("读取 UDID 失败（hdc 完整输出）：" + err.Error())
		return nil, userError(1, "udid", readableUDIDError(opts.Mode, err), err)
	}
	log("已读取到 64 位 UDID：" + info.UDID)
	progress(Progress{Step: 1, Phase: "read_udid", Title: "连接手机并读取 UDID",
		Message: "已读取 64 位 UDID", Percent: 15, Status: "done"})

	// ---------------- 第 2 步：提交 UDID
	progress(Progress{Step: 2, Phase: "submit", Title: "提交 UDID 并触发云端签发",
		Message: "正在提交接入码与 UDID…", Percent: 20, Status: "running"})
	log("正在提交 UDID 并触发云端自动签发…")
	submitted, err := backend.SubmitUDID(ctx, code, info.UDID)
	if err != nil {
		if api.IsUnauthorized(err) {
			return nil, userError(2, "unauthorized", "接入码无效或已过期："+err.Error(), err)
		}
		var apiErr *api.Error
		if errors.As(err, &apiErr) && apiErr.NeedConfirm {
			return nil, userError(2, "need_confirm", apiErr.Message, err)
		}
		return nil, userError(2, "submit", "提交失败："+err.Error(), err)
	}
	requestID := submitted.RequestID
	log(fmt.Sprintf("已提交 UDID，签发请求编号 #%d", requestID))
	progress(Progress{Step: 2, Phase: "submit", Title: "提交 UDID 并触发云端签发",
		Message: fmt.Sprintf("请求 #%d 已受理", requestID), Percent: 30, Status: "done"})
	if submitted.Status == "queued_manual" {
		progress(Progress{Step: 3, Phase: "manual", Title: "已转入人工队列",
			Message: "已登记 UDID 并转入管理员人工队列，请稍后在网页查看或联系管理员",
			Percent: 30, Status: "manual"})
		log("服务端返回 queued_manual：" + submitted.Message)
		return &Result{UDID: info.UDID, Target: info.Target, RequestID: requestID,
			Status: "queued_manual", Manual: true, Message: submitted.Message}, nil
	}

	// ---------------- 第 3 步：轮询签发进度
	progress(Progress{Step: 3, Phase: "poll", Title: "等待云端自动签发",
		Message: "正在登记设备并重签专属安装包…", Percent: 36, Status: "running"})
	started := time.Now()
	deadline := started.Add(opts.PollTimeout)
	var signed *api.StatusResult
	lastText := ""
	for {
		if err := ctx.Err(); err != nil {
			return nil, userError(3, "canceled", "已取消", err)
		}
		status, statusErr := backend.Status(ctx, code, requestID)
		if statusErr != nil {
			if api.IsUnauthorized(statusErr) {
				return nil, userError(3, "unauthorized", "接入码无效或已过期："+statusErr.Error(), statusErr)
			}
			log("查询进度暂时失败（将自动重试）：" + statusErr.Error())
		} else {
			text := strings.TrimSpace(status.ProgressText)
			if text == "" {
				text = strings.TrimSpace(status.Message)
			}
			if text != "" && text != lastText {
				lastText = text
				log("签发进度：" + text)
			}
			switch status.Status {
			case "signed":
				signed = status
			case "queued_manual":
				progress(Progress{Step: 3, Phase: "manual", Title: "已转入人工队列",
					Message: "已登记 UDID 并转入管理员人工队列，请稍后在网页查看或联系管理员",
					Percent: 36, Status: "manual"})
				return &Result{UDID: info.UDID, Target: info.Target, RequestID: requestID,
					Status: "queued_manual", Manual: true, Message: status.Message}, nil
			case "failed":
				return nil, userError(3, "failed", "签发失败："+fallbackText(status.Message, "服务端返回 failed"), nil)
			}
			if signed != nil {
				break
			}
			if text == "" {
				text = "正在云端自动签发…"
			}
			elapsed := int(time.Since(started).Seconds())
			progress(Progress{Step: 3, Phase: "poll", Title: "等待云端自动签发",
				Message: text, Percent: 40 + minInt(30, elapsed/6), Status: "running"})
		}
		if time.Now().After(deadline) {
			return nil, userError(3, "timeout", "等待签发超时（超过 180 秒），请稍后在网页查看状态或重试", nil)
		}
		select {
		case <-ctx.Done():
			return nil, userError(3, "canceled", "已取消", ctx.Err())
		case <-time.After(opts.PollInterval):
		}
	}
	log("云端签发完成，专属安装包已就绪")
	progress(Progress{Step: 3, Phase: "poll", Title: "等待云端自动签发",
		Message: "签发完成", Percent: 66, Status: "done"})

	// ---------------- 第 4 步：下载 .hap 并校验 SHA256（不一致自动重试 1 次）
	if opts.WorkDir == "" {
		opts.WorkDir = "."
	}
	destDir := filepath.Join(opts.WorkDir, "downloads")
	progress(Progress{Step: 4, Phase: "download", Title: "下载专属安装包并校验 SHA256",
		Message: "正在下载…", Percent: 70, Status: "running"})
	var downloaded *api.DownloadResult
	localPath := filepath.Join(destDir, api.HapFilename(info.UDID))
	if sum, size, cacheErr := localHapMatches(localPath, signed.SHA256); cacheErr == nil {
		// Gate 19A-Installer-Hotfix：第 5 步失败重试时，本地已存在且 SHA256 与本次签发一致的
		// 安装包直接复用，跳过重新下载（几秒内即可重测）。
		downloaded = &api.DownloadResult{Path: localPath, SHA256: sum, Size: size}
		log(fmt.Sprintf("检测到本地已校验一致的安装包，跳过重新下载：%s（%d 字节，SHA256 %s）",
			localPath, size, shortSum(sum)))
		progress(Progress{Step: 4, Phase: "download", Title: "下载专属安装包并校验 SHA256",
			Message: "复用本地已校验安装包", Percent: 90, Status: "done"})
	} else {
		var dlErr error
		for attempt := 1; attempt <= opts.DownloadTries; attempt++ {
			lastPercent := -1
			downloaded, dlErr = backend.DownloadHAP(ctx, code, requestID, destDir, info.UDID,
				signed.SHA256, func(done, total int64) {
					if total <= 0 {
						return
					}
					percent := 70 + int(done*20/total)
					if percent != lastPercent {
						lastPercent = percent
						progress(Progress{Step: 4, Phase: "download",
							Title: "下载专属安装包并校验 SHA256",
							Message: fmt.Sprintf("已下载 %d%%", done*100/total),
							Percent: percent, Status: "running"})
					}
				})
			if dlErr == nil {
				break
			}
			if ctx.Err() != nil {
				return nil, userError(4, "canceled", "已取消", ctx.Err())
			}
			if api.IsChecksum(dlErr) && attempt < opts.DownloadTries {
				log("安装包 SHA256 校验不一致，正在重新下载（第 " + fmt.Sprint(attempt+1) + " 次）…")
				continue
			}
			kind := "download"
			msg := "下载失败：" + dlErr.Error()
			if api.IsChecksum(dlErr) {
				kind = "checksum"
				msg = "安装包 SHA256 校验失败，已中止安装：" + dlErr.Error()
			}
			return nil, userError(4, kind, msg, dlErr)
		}
		log(fmt.Sprintf("安装包已下载并校验通过：%s（%d 字节）", downloaded.Path, downloaded.Size))
		progress(Progress{Step: 4, Phase: "download", Title: "下载专属安装包并校验 SHA256",
			Message: "SHA256 校验通过", Percent: 90, Status: "done"})
	}

	// ---------------- 第 5 步：侧载安装
	progress(Progress{Step: 5, Phase: "install", Title: "自动侧载安装到手机",
		Message: "正在确认手机连接并安装（保留数据覆盖安装）…", Percent: 94, Status: "running"})
	log("正在确认手机连接（无线调试会自动 tconn 保活重连）…")
	if rcErr := device.Reconnect(ctx, opts.Mode, info.Target); rcErr != nil {
		detail := strings.TrimSpace(rcErr.Error())
		hint := hdc.Diagnose(detail)
		log("安装前重连失败：" + detail)
		return nil, &UserError{Step: 5, Kind: "install",
			Message: "安装前重连手机失败：" + detail + "\n排查建议：" + hint, Hint: hint, Cause: rcErr}
	}
	log("正在执行 hdc 安装（优先 install -r，传输/封装异常自动回退 file send + bm install -p）：" + downloaded.Path)
	out, installErr := device.InstallRobust(ctx, info.Target, downloaded.Path, log)
	for _, line := range splitOutputLines(out) {
		log("hdc 输出：" + line)
	}
	if installErr != nil {
		full := strings.TrimSpace(out)
		if full == "" {
			full = installErr.Error()
		} else if !strings.Contains(installErr.Error(), full) {
			full = strings.TrimSpace(installErr.Error() + "\n" + full)
		}
		hint := hdc.Diagnose(full + "\n" + installErr.Error())
		log("安装失败，hdc 完整输出：" + full)
		return nil, &UserError{Step: 5, Kind: "install",
			Message: "安装失败：" + full + "\n排查建议：" + hint, Hint: hint, Cause: installErr}
	}
	progress(Progress{Step: 5, Phase: "done", Title: "安装完成",
		Message: "安装完成！请在手机打开『星空助手』扫描网页二维码完成绑定",
		Percent: 100, Status: "done"})
	return &Result{UDID: info.UDID, Target: info.Target, RequestID: requestID,
		Status: "signed", HAPPath: downloaded.Path, SHA256: downloaded.SHA256,
		Size: downloaded.Size}, nil
}

func modeLabel(mode string) string {
	if strings.EqualFold(strings.TrimSpace(mode), "wifi") {
		return "通过无线调试读取 UDID"
	}
	return "通过 USB 数据线读取 UDID"
}

func readableUDIDError(mode string, err error) string {
	msg := err.Error()
	if errors.Is(err, hdc.ErrNoDevice) {
		if strings.EqualFold(mode, "wifi") {
			return "未检测到无线调试设备：请确认手机与电脑在同一 Wi-Fi、已开启无线调试并输入最新的 IP:端口"
		}
		return "未检测到已授权的手机：请确认数据线支持数据传输、已开启 USB 调试，并在手机弹窗点“始终信任”"
	}
	return "读取 UDID 失败：" + msg
}

// localHapMatches 校验本地已下载的 .hap 是否与本次签发 SHA256 一致（可安全复用）。
func localHapMatches(path, expectedSHA string) (string, int64, error) {
	want := strings.ToLower(strings.TrimSpace(expectedSHA))
	if want == "" {
		return "", 0, errors.New("缺少期望 SHA256，不复用本地安装包")
	}
	info, err := os.Stat(path)
	if err != nil || info.IsDir() || info.Size() <= 0 {
		return "", 0, errors.New("本地没有可复用的安装包")
	}
	file, err := os.Open(path)
	if err != nil {
		return "", 0, err
	}
	defer file.Close()
	hasher := sha256.New()
	if _, err := io.Copy(hasher, file); err != nil {
		return "", 0, err
	}
	sum := hex.EncodeToString(hasher.Sum(nil))
	if sum != want {
		return "", 0, errors.New("本地安装包 SHA256 与本次签发不一致")
	}
	return sum, info.Size(), nil
}

func shortSum(sum string) string {
	if len(sum) > 12 {
		return sum[:12]
	}
	return sum
}

// splitOutputLines 把 hdc 输出按行拆开（供逐行写入实时日志）。
func splitOutputLines(text string) []string {
	text = strings.ReplaceAll(text, "\r\n", "\n")
	text = strings.ReplaceAll(text, "\r", "\n")
	var lines []string
	for _, raw := range strings.Split(text, "\n") {
		line := strings.TrimSpace(raw)
		if line != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

func fallbackText(value, fallback string) string {
	if strings.TrimSpace(value) == "" {
		return fallback
	}
	return strings.TrimSpace(value)
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}
