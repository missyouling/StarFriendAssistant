// Package main 把 frpcbridge 暴露成 C ABI，供鸿蒙 N-API 桥接层直接调用。
//
// 为什么用 c-archive 而不是 c-shared：
// 鸿蒙的 musl 加载器对 c-shared 的 TLS/构造段兼容性不稳定，
// 改成静态库 + 自己编一个 .so，符号与依赖完全由我们控制。
package main

/*
#include <stdlib.h>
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
		// C ABI 只有一个返回值：把错误也编码成 JSON，避免 ArkTS 侧无法区分成败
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
