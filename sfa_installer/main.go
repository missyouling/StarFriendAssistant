package main

import (
	"embed"
	"encoding/json"
	"flag"
	"fmt"
	"os"

	"github.com/wailsapp/wails/v2"
	"github.com/wailsapp/wails/v2/pkg/options"
	"github.com/wailsapp/wails/v2/pkg/options/assetserver"
	"github.com/wailsapp/wails/v2/pkg/options/windows"
)

//go:embed all:frontend/dist
var assets embed.FS

func main() {
	selftest := flag.Bool("selftest", false, "打印自检信息后退出")
	apiBase := flag.String("api-base", "", "覆盖服务端地址（默认 https://sky.mozuiapp.com）")
	flag.Parse()

	app := NewApp(*apiBase)
	if *selftest {
		report := app.SelfTest()
		data, _ := json.MarshalIndent(report, "", "  ")
		fmt.Println(string(data))
		return
	}

	err := wails.Run(&options.App{
		Title:         "星空助手安装器",
		Width:         540,
		Height:        700,
		MinWidth:      540,
		MinHeight:     700,
		MaxWidth:      540,
		MaxHeight:     700,
		DisableResize: true,
		AssetServer:   &assetserver.Options{Assets: assets},
		BackgroundColour: &options.RGBA{R: 11, G: 11, B: 13, A: 1},
		OnStartup:     app.startup,
		OnShutdown:    app.shutdown,
		Bind:          []interface{}{app},
		Windows: &windows.Options{
			WebviewIsTransparent: false,
			WindowIsTranslucent:  false,
			DisableWindowIcon:    false,
		},
	})
	if err != nil {
		message := "星空助手安装器启动失败：\n" + err.Error() +
			"\n\n如提示缺少 Microsoft Edge WebView2 Runtime，请安装后重试；\n也可以改用网页「连接向导」下载批处理工具包（.zip）完成安装。"
		showFatal("星空助手安装器", message)
		fmt.Fprintln(os.Stderr, message)
		os.Exit(1)
	}
}
