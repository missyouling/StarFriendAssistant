//go:build !windows

package main

import "log"

func showFatal(title, message string) {
	log.Printf("%s: %s", title, message)
}
