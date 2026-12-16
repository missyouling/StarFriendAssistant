// Package main 把 frpcbridge 暴露成 C ABI，供鸿蒙 N-API 桥接层直接调用。
//
// 关键约束：必须 buildmode=c-archive，而它强制要求 cgo。
// Go runtime 在 linux/arm64 上对 cgo TLS 用 initial-exec 模型
// （go.o 里 runtime.tls_g 的 TLSIE 重定位），鸿蒙 musl 的 dlopen 无法满足，
// 加载时报 "initial-exec TLS resolves to dynamic definition" 后失败。
//
// 但真正的业务代码（frpcbridge → frp 客户端）本身不需要 cgo：
// 这里只用 cgo 来导出 C 符号，所有网络/文件操作都是纯 Go。
package main

/*
#include <stdlib.h>
#include "node_api.h"

// 把 N-API 方法注册进 exports。用 C 实现，避免引入 C++ 运行时。
napi_value SfaStart(napi_env env, napi_callback_info info);
napi_value SfaStop(napi_env env, napi_callback_info info);
napi_value SfaStatus(napi_env env, napi_callback_info info);
napi_value SfaRecentLog(napi_env env, napi_callback_info info);
napi_value SfaDiagnose(napi_env env, napi_callback_info info);
napi_value SfaInit(napi_env env, napi_value exports);

static napi_module sfaModule = {
    .nm_version = 1,
    .nm_flags = 0,
    .nm_filename = NULL,
    .nm_register_func = SfaInit,
    .nm_modname = "frpcbridge",
    .nm_priv = NULL,
    .reserved = {0},
};

__attribute__((constructor)) static void RegisterSfaModule(void) {
  napi_module_register(&sfaModule);
}
*/
import "C"

import (
	"encoding/json"
	"unsafe"

	"sfa/frpcbridge"
)

//export sfa_start
func sfa_start(configJSON *C.char) *C.char {
	out, err := frpcbridge.Start(C.GoString(configJSON))
	if err != nil {
		body, _ := json.Marshal(map[string]any{"ok": false, "error": err.Error()})
		return C.CString(string(body))
	}
	return C.CString(out)
}

//export sfa_stop
func sfa_stop() *C.char {
	out, _ := frpcbridge.Stop()
	return C.CString(out)
}

//export sfa_status
func sfa_status() *C.char {
	return C.CString(frpcbridge.Status())
}

//export sfa_recent_log
func sfa_recent_log(cacheDir *C.char, lines C.long) *C.char {
	return C.CString(frpcbridge.RecentLog(C.GoString(cacheDir), int(lines)))
}

//export sfa_diagnose
func sfa_diagnose(host *C.char, port C.long) *C.char {
	return C.CString(frpcbridge.Diagnose(C.GoString(host), int(port)))
}

//export sfa_free
func sfa_free(p *C.char) {
	C.free(unsafe.Pointer(p))
}

func main() {}
