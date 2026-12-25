// Package api 封装 Gate 18D 的 /api/v1/install-helper 接口（无 Cookie，接入码鉴权）。
package api

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// HeaderCode 接入码请求头（与后端一致）。
const HeaderCode = "X-Helper-Code"

// DefaultBaseURL 生产默认服务端地址。
const DefaultBaseURL = "https://sky.mozuiapp.com"

// Error 是带状态码与可读中文说明的接口错误。
type Error struct {
	StatusCode   int
	Message      string
	Unauthorized bool
	NeedConfirm  bool
	Network      bool
}

func (e *Error) Error() string { return e.Message }

// IsUnauthorized 判断是否接入码无效/过期（401）。
func IsUnauthorized(err error) bool {
	var apiErr *Error
	return errors.As(err, &apiErr) && apiErr.Unauthorized
}

// IsChecksum 判断是否下载校验失败。
func IsChecksum(err error) bool { return errors.Is(err, ErrChecksum) }

// ErrChecksum 下载完成后 SHA256 与服务端不一致。
var ErrChecksum = errors.New("安装包 SHA256 校验不一致")

// Client 调用安装助手 API 的 HTTP 客户端。
type Client struct {
	BaseURL    string
	HTTPClient *http.Client
	UserAgent  string
}

// New 创建客户端（baseURL 形如 https://sky.mozuiapp.com）。
func New(baseURL string) *Client {
	base := strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if base == "" {
		base = DefaultBaseURL
	}
	return &Client{
		BaseURL:    base,
		HTTPClient: &http.Client{Timeout: 45 * time.Second},
		UserAgent:  "sfa-installer/1.0",
	}
}

// SubmitResult 对应 POST /api/v1/install-helper/submit-udid 响应。
type SubmitResult struct {
	OK          bool   `json:"ok"`
	RequestID   int    `json:"request_id"`
	Status      string `json:"status"`
	Message     string `json:"message"`
	IDempotent  bool   `json:"idempotent"`
	Msg         string `json:"msg"`
	NeedConfirm bool   `json:"need_confirm"`
}

// StatusResult 对应 GET /api/v1/install-helper/status/{id} 响应。
type StatusResult struct {
	OK           bool   `json:"ok"`
	RequestID    int    `json:"request_id"`
	Status       string `json:"status"`
	ProgressText string `json:"progress_text"`
	Message      string `json:"message"`
	Filename     string `json:"filename"`
	SHA256       string `json:"sha256"`
	Size         int64  `json:"size"`
	Msg          string `json:"msg"`
}

// DownloadResult 是下载并校验后的结果。
type DownloadResult struct {
	Path         string
	SHA256       string
	Size         int64
	HeaderSHA256 string
}

// ErrorMessage 从响应体里提取可读中文错误（msg / message）。
func ErrorMessage(body []byte) string {
	var parsed struct {
		Msg     string `json:"msg"`
		Message string `json:"message"`
	}
	if json.Unmarshal(body, &parsed) == nil {
		if parsed.Msg != "" {
			return parsed.Msg
		}
		if parsed.Message != "" {
			return parsed.Message
		}
	}
	return strings.TrimSpace(string(body))
}

func (c *Client) doJSON(ctx context.Context, method, path string, payload any, headerCode string) ([]byte, int, error) {
	var reader io.Reader
	if payload != nil {
		data, err := json.Marshal(payload)
		if err != nil {
			return nil, 0, err
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.BaseURL+path, reader)
	if err != nil {
		return nil, 0, &Error{Message: "请求地址无效：" + err.Error(), Network: true}
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set("Accept", "application/json")
	if c.UserAgent != "" {
		req.Header.Set("User-Agent", c.UserAgent)
	}
	if headerCode != "" {
		req.Header.Set(HeaderCode, headerCode)
	}
	resp, err := c.HTTPClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, 0, ctx.Err()
		}
		return nil, 0, &Error{Message: "网络异常：无法连接服务端，请检查网络后重试", Network: true}
	}
	defer resp.Body.Close()
	body, readErr := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if readErr != nil {
		return nil, resp.StatusCode, &Error{Message: "读取响应失败，请重试", Network: true}
	}
	return body, resp.StatusCode, nil
}

func statusError(status int, body []byte) *Error {
	msg := ErrorMessage(body)
	if msg == "" {
		msg = fmt.Sprintf("服务端返回 HTTP %d", status)
	}
	apiErr := &Error{StatusCode: status, Message: msg}
	if status == http.StatusUnauthorized {
		apiErr.Unauthorized = true
	}
	return apiErr
}

// SubmitUDID 提交 64 位 UDID 触发云端自动签发。
func (c *Client) SubmitUDID(ctx context.Context, code, udid string) (*SubmitResult, error) {
	body, status, err := c.doJSON(ctx, http.MethodPost, "/api/v1/install-helper/submit-udid",
		map[string]string{"code": strings.TrimSpace(code), "udid": strings.TrimSpace(udid)}, "")
	if err != nil {
		return nil, err
	}
	var parsed SubmitResult
	_ = json.Unmarshal(body, &parsed)
	if status != http.StatusOK || !parsed.OK {
		apiErr := statusError(status, body)
		if status == http.StatusConflict && parsed.NeedConfirm {
			apiErr.NeedConfirm = true
		}
		return nil, apiErr
	}
	if parsed.RequestID <= 0 {
		return nil, &Error{StatusCode: status, Message: "服务端未返回签发请求编号，请稍后重试"}
	}
	return &parsed, nil
}

// Status 查询签发进度（X-Helper-Code 头鉴权）。
func (c *Client) Status(ctx context.Context, code string, requestID int) (*StatusResult, error) {
	path := fmt.Sprintf("/api/v1/install-helper/status/%d", requestID)
	body, status, err := c.doJSON(ctx, http.MethodGet, path, nil, strings.TrimSpace(code))
	if err != nil {
		return nil, err
	}
	var parsed StatusResult
	_ = json.Unmarshal(body, &parsed)
	if status != http.StatusOK || !parsed.OK {
		return nil, statusError(status, body)
	}
	return &parsed, nil
}

// HapFilename 返回专属安装包文件名 sfa-<udid8>.hap（与后端 Content-Disposition 一致）。
func HapFilename(udid string) string {
	short := strings.TrimSpace(udid)
	if len(short) > 8 {
		short = short[:8]
	}
	if short == "" {
		short = "device"
	}
	return "sfa-" + short + ".hap"
}

// DownloadHAP 流式下载专属 .hap 到 destDir/sfa-<udid8>.hap，并校验 X-File-SHA256 与 expectedSHA。
// 校验不一致会删除临时文件并返回可被 IsChecksum 识别的错误。
func (c *Client) DownloadHAP(ctx context.Context, code string, requestID int, destDir, udid,
	expectedSHA string, onProgress func(downloaded, total int64)) (*DownloadResult, error) {
	url := fmt.Sprintf("%s/api/v1/install-helper/download/%d", c.BaseURL, requestID)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, &Error{Message: "下载地址无效：" + err.Error(), Network: true}
	}
	req.Header.Set(HeaderCode, strings.TrimSpace(code))
	req.Header.Set("Accept", "application/octet-stream")
	if c.UserAgent != "" {
		req.Header.Set("User-Agent", c.UserAgent)
	}
	resp, err := c.HTTPClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, &Error{Message: "下载失败：无法连接服务端，请检查网络后重试", Network: true}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
		return nil, statusError(resp.StatusCode, body)
	}
	if err := os.MkdirAll(destDir, 0o755); err != nil {
		return nil, fmt.Errorf("创建下载目录失败：%w", err)
	}
	tmpPath := filepath.Join(destDir, HapFilename(udid)+".part")
	finalPath := filepath.Join(destDir, HapFilename(udid))
	file, err := os.Create(tmpPath)
	if err != nil {
		return nil, fmt.Errorf("创建安装包文件失败：%w", err)
	}
	hasher := sha256.New()
	written, copyErr := copyWithProgress(ctx, file, resp.Body, hasher, resp.ContentLength, onProgress)
	closeErr := file.Close()
	if copyErr != nil {
		_ = os.Remove(tmpPath)
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, &Error{Message: "下载异常中断，请检查网络后重试", Network: true}
	}
	if closeErr != nil {
		_ = os.Remove(tmpPath)
		return nil, fmt.Errorf("写入安装包失败：%w", closeErr)
	}
	sum := hex.EncodeToString(hasher.Sum(nil))
	headerSHA := strings.ToLower(strings.TrimSpace(resp.Header.Get("X-File-SHA256")))
	want := strings.ToLower(strings.TrimSpace(expectedSHA))
	if (headerSHA != "" && headerSHA != sum) || (want != "" && want != sum) {
		_ = os.Remove(tmpPath)
		reference := headerSHA
		if reference == "" {
			reference = want
		}
		return nil, fmt.Errorf("%w（本地 %s / 服务端 %s）", ErrChecksum, shortSHA(sum), shortSHA(reference))
	}
	if err := os.Rename(tmpPath, finalPath); err != nil {
		// Windows 上目标已存在时先删再改名
		_ = os.Remove(finalPath)
		if err2 := os.Rename(tmpPath, finalPath); err2 != nil {
			_ = os.Remove(tmpPath)
			return nil, fmt.Errorf("保存安装包失败：%w", err2)
		}
	}
	return &DownloadResult{Path: finalPath, SHA256: sum, Size: written, HeaderSHA256: headerSHA}, nil
}

func shortSHA(value string) string {
	if len(value) > 12 {
		return value[:12]
	}
	return value
}

func copyWithProgress(ctx context.Context, dst io.Writer, src io.Reader, hasher io.Writer,
	total int64, onProgress func(int64, int64)) (int64, error) {
	buf := make([]byte, 64*1024)
	var written int64
	for {
		if err := ctx.Err(); err != nil {
			return written, err
		}
		n, readErr := src.Read(buf)
		if n > 0 {
			if _, err := dst.Write(buf[:n]); err != nil {
				return written, err
			}
			_, _ = hasher.Write(buf[:n])
			written += int64(n)
			if onProgress != nil {
				onProgress(written, total)
			}
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			return written, readErr
		}
	}
	return written, nil
}
