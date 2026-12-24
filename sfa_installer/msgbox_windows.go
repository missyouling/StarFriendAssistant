//go:build windows

package main

import (
	"syscall"
	"unsafe"
)

// showFatal 在极少数缺少 WebView2 的老机器上弹原生中文提示框。
func showFatal(title, message string) {
	user32 := syscall.NewLazyDLL("user32.dll")
	messageBox := user32.NewProc("MessageBoxW")
	titlePtr, _ := syscall.UTF16PtrFromString(title)
	messagePtr, _ := syscall.UTF16PtrFromString(message)
	// MB_OK | MB_ICONERROR
	_, _, _ = messageBox.Call(0,
		uintptr(unsafe.Pointer(messagePtr)),
		uintptr(unsafe.Pointer(titlePtr)),
		0x10)
}
