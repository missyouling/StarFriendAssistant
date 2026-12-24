//go:build windows

package hdc

import (
	"os/exec"
	"syscall"
)

// configureBackground 隐藏子进程控制台窗口，避免安装器运行 hdc 时闪黑框。
func configureBackground(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
}
