// sfa-frpcd：把 frpcbridge 包装成独立守护进程。
//
// 为什么不做成 .so：
// Go runtime 在 linux/arm64 上对 cgo TLS 硬编码 initial-exec 模型
// （重定位 R_AARCH64_TLS_TPREL64），而鸿蒙 musl 的 dlopen 无法满足 IE 模型，
// 加载时报 "initial-exec TLS resolves to dynamic definition" 后失败。
// 该限制无法通过编译选项改变（c-archive / c-shared / -ftls-model 都试过），
// 所以改成独立进程：进程启动时由内核分配 TLS，不存在动态加载问题。
//
// 协议：stdin 收一行 JSON 命令，stdout 回一行 JSON 结果。
// 这样 ArkTS 只需 childProcess 起进程 + 读写管道，无需 socket 端口管理。
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"

	"sfa/frpcbridge"
)

type request struct {
	Cmd      string `json:"cmd"`
	Config   string `json:"config"`
	CacheDir string `json:"cache_dir"`
	Lines    int    `json:"lines"`
	Host     string `json:"host"`
	Port     int    `json:"port"`
}

type response struct {
	OK    bool   `json:"ok"`
	Data  string `json:"data"`
	Error string `json:"error"`
}

func reply(enc *json.Encoder, body response) {
	_ = enc.Encode(body)
}

func main() {
	// 进入进程先落一行到 stderr：ArkTS 侧能据此判断"进程真的起来了"
	fmt.Fprintln(os.Stderr, "[frpcd] started")

	in := bufio.NewScanner(os.Stdin)
	in.Buffer(make([]byte, 0, 64*1024), 1<<20)
	enc := json.NewEncoder(os.Stdout)

	for in.Scan() {
		line := in.Bytes()
		if len(line) == 0 {
			continue
		}
		var req request
		if err := json.Unmarshal(line, &req); err != nil {
			reply(enc, response{OK: false, Error: "请求格式错误"})
			continue
		}

		switch req.Cmd {
		case "start":
			out, err := frpcbridge.Start(req.Config)
			if err != nil {
				reply(enc, response{OK: false, Error: err.Error()})
				continue
			}
			reply(enc, response{OK: true, Data: out})
		case "stop":
			out, _ := frpcbridge.Stop()
			reply(enc, response{OK: true, Data: out})
		case "status":
			reply(enc, response{OK: true, Data: frpcbridge.Status()})
		case "recentLog":
			reply(enc, response{OK: true, Data: frpcbridge.RecentLog(req.CacheDir, req.Lines)})
		case "diagnose":
			reply(enc, response{OK: true, Data: frpcbridge.Diagnose(req.Host, req.Port)})
		case "ping":
			reply(enc, response{OK: true, Data: "pong"})
		case "exit":
			frpcbridge.Stop()
			reply(enc, response{OK: true, Data: "bye"})
			return
		default:
			reply(enc, response{OK: false, Error: "未知命令：" + req.Cmd})
		}
	}
}
