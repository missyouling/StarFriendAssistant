//go:build !windows

package hdc

import "os/exec"

func configureBackground(cmd *exec.Cmd) {}
