package api

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const testUDID = "61BCBFF0A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4"

func TestSubmitUDIDSuccessAndErrors(t *testing.T) {
	var gotPath, gotMethod, gotBody string
	var gotCode string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath, gotMethod = r.URL.Path, r.Method
		var payload map[string]string
		_ = json.NewDecoder(r.Body).Decode(&payload)
		gotBody = payload["udid"]
		gotCode = payload["code"]
		w.Header().Set("Content-Type", "application/json")
		switch gotCode {
		case "BAD-CODE-2345":
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"ok":false,"msg":"接入码无效，请在网页「连接向导」重新生成"}`))
		case "CONF-CODE-2345":
			w.WriteHeader(http.StatusConflict)
			_, _ = w.Write([]byte(`{"ok":false,"need_confirm":true,"msg":"当前账号已绑定其它接入通道"}`))
		default:
			_, _ = w.Write([]byte(`{"ok":true,"request_id":7,"status":"pending","message":"已登记"}`))
		}
	}))
	defer server.Close()
	client := New(server.URL)
	ctx := context.Background()

	res, err := client.SubmitUDID(ctx, "GOOD-CODE-2345", testUDID)
	if err != nil {
		t.Fatalf("SubmitUDID: %v", err)
	}
	if res.RequestID != 7 || res.Status != "pending" || res.Message != "已登记" {
		t.Fatalf("SubmitResult 异常：%+v", res)
	}
	if gotMethod != http.MethodPost || gotPath != "/api/v1/install-helper/submit-udid" || gotBody != testUDID {
		t.Fatalf("请求异常：%s %s body=%s", gotMethod, gotPath, gotBody)
	}

	_, err = client.SubmitUDID(ctx, "BAD-CODE-2345", testUDID)
	if err == nil || !IsUnauthorized(err) {
		t.Fatalf("预期 401 Unauthorized，实际：%v", err)
	}
	if !strings.Contains(err.Error(), "接入码无效") {
		t.Fatalf("401 错误文案未透传：%v", err)
	}

	_, err = client.SubmitUDID(ctx, "CONF-CODE-2345", testUDID)
	apiErr, ok := err.(*Error)
	if !ok || !apiErr.NeedConfirm || apiErr.StatusCode != http.StatusConflict {
		t.Fatalf("预期 409 need_confirm，实际：%v", err)
	}
}

func TestStatusSendsCodeHeaderAndParsesLifecycle(t *testing.T) {
	var gotHeader string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotHeader = r.Header.Get("X-Helper-Code")
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/v1/install-helper/status/1":
			_, _ = w.Write([]byte(`{"ok":true,"request_id":1,"status":"signing","progress_text":"正在重签专属安装包","message":"m"}`))
		case "/api/v1/install-helper/status/2":
			_, _ = w.Write([]byte(`{"ok":true,"request_id":2,"status":"queued_manual","progress_text":"已转入管理员人工队列","message":"自动签发失败，已转入人工队列：AgcError"}`))
		case "/api/v1/install-helper/status/3":
			_, _ = w.Write([]byte(`{"ok":true,"request_id":3,"status":"signed","progress_text":"签发完成","filename":"sfa-61BCBFF0.hap","sha256":"abc","size":123}`))
		default:
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"ok":false,"msg":"接入码已过期"}`))
		}
	}))
	defer server.Close()
	client := New(server.URL)
	ctx := context.Background()

	signing, err := client.Status(ctx, "GOOD-CODE-2345", 1)
	if err != nil || signing.Status != "signing" || signing.ProgressText != "正在重签专属安装包" {
		t.Fatalf("signing 状态解析异常：%+v err=%v", signing, err)
	}
	if gotHeader != "GOOD-CODE-2345" {
		t.Fatalf("未携带 X-Helper-Code：%q", gotHeader)
	}
	manual, err := client.Status(ctx, "GOOD-CODE-2345", 2)
	if err != nil || manual.Status != "queued_manual" || !strings.Contains(manual.Message, "AgcError") {
		t.Fatalf("queued_manual 解析异常：%+v err=%v", manual, err)
	}
	signed, err := client.Status(ctx, "GOOD-CODE-2345", 3)
	if err != nil || signed.SHA256 != "abc" || signed.Filename != "sfa-61BCBFF0.hap" || signed.Size != 123 {
		t.Fatalf("signed 解析异常：%+v err=%v", signed, err)
	}
	_, err = client.Status(ctx, "OLD-CODE-2345", 9)
	if err == nil || !IsUnauthorized(err) || !strings.Contains(err.Error(), "过期") {
		t.Fatalf("401 状态错误未透传：%v", err)
	}
}

func TestDownloadHAPStreamsVerifiesSHAAndCleansOnMismatch(t *testing.T) {
	payload := []byte("PK\x03\x04fake-hap-payload-" + strings.Repeat("x", 200000))
	sum := sha256.Sum256(payload)
	digest := hex.EncodeToString(sum[:])
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Helper-Code") != "GOOD-CODE-2345" {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"ok":false,"msg":"缺接入码"}`))
			return
		}
		w.Header().Set("X-File-SHA256", digest)
		w.Header().Set("Content-Type", "application/octet-stream")
		_, _ = w.Write(payload)
	}))
	defer server.Close()
	client := New(server.URL)
	dest := t.TempDir()
	var lastDone, lastTotal int64
	res, err := client.DownloadHAP(context.Background(), "GOOD-CODE-2345", 1, dest, testUDID, digest,
		func(done, total int64) { lastDone, lastTotal = done, total })
	if err != nil {
		t.Fatalf("DownloadHAP: %v", err)
	}
	if res.SHA256 != digest || res.Size != int64(len(payload)) || lastDone != int64(len(payload)) {
		t.Fatalf("下载结果异常：%+v last=%d/%d", res, lastDone, lastTotal)
	}
	if filepath.Base(res.Path) != "sfa-61BCBFF0.hap" {
		t.Fatalf("文件命名异常：%s", res.Path)
	}
	got, err := os.ReadFile(res.Path)
	if err != nil || string(got) != string(payload) {
		t.Fatalf("落盘字节不一致：%v", err)
	}
	// 校验失败：header 给错 hash → IsChecksum，且不留下 .part / 临时文件
	badServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-File-SHA256", strings.Repeat("0", 64))
		_, _ = w.Write(payload)
	}))
	defer badServer.Close()
	dest2 := t.TempDir()
	_, err = New(badServer.URL).DownloadHAP(context.Background(), "GOOD-CODE-2345", 1, dest2, testUDID, digest, nil)
	if err == nil || !IsChecksum(err) {
		t.Fatalf("预期校验失败，实际：%v", err)
	}
	entries, _ := os.ReadDir(dest2)
	if len(entries) != 0 {
		t.Fatalf("校验失败后仍残留临时文件：%v", entries)
	}
	// 非 200：透传服务端中文错误且不报校验错误
	errServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"ok":false,"msg":"安装包尚未就绪"}`))
	}))
	defer errServer.Close()
	_, err = New(errServer.URL).DownloadHAP(context.Background(), "GOOD-CODE-2345", 1, t.TempDir(), testUDID, digest, nil)
	if err == nil || !strings.Contains(err.Error(), "尚未就绪") || IsChecksum(err) {
		t.Fatalf("非 200 下载错误异常：%v", err)
	}
}
