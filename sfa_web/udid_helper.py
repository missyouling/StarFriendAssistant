"""通道 A 第一步：生成「获取手机 UDID」工具包 ZIP（Gate 7C / Gate 18A-Hotfix 重构脚本）。

内容：
  - `获取手机UDID.bat`：**无 UTF-8 BOM** 保存；双击后优先调用同目录 `hdc\\hdc.exe`，
    清屏展示「USB 数据线 / 无线调试」双选项菜单与手机端开启步骤，读取 64 位 UDID 后
    复制到剪贴板并在工具包根目录生成 `<UDID>.txt`；在压缩包内直接双击会先被拦截提示；
  - `使用说明.txt`：操作步骤与常见问题（统一引导使用本脚本，不再引导第三方工具）；
  - `hdc/hdc.exe` + 依赖 DLL（+ NOTICE.txt）：仅当工具目录（默认 `/data/tools/hdc`，
    可用环境变量 `SFA_HDC_TOOLS_DIR` 覆盖）存在 `hdc.exe` 时打入，解压即用，无需安装
    DevEco Studio；二进制不进入 Git 仓库。
"""
from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

BAT_NAME = "获取手机UDID.bat"
INSTALL_BAT_NAME = "一键安装星空助手.bat"
README_NAME = "使用说明.txt"
HDC_DIR_ENV = "SFA_HDC_TOOLS_DIR"
DEFAULT_HDC_TOOLS_DIR = "/data/tools/hdc"
HDC_ARCHIVE_DIR = "hdc"
HDC_EXE_NAME = "hdc.exe"
# Gate 18A-Hotfix：批处理严格以无 BOM 的 UTF-8 保存（BOM 会让 CMD 第一行 @echo off 失效）
BAT_ENCODING = "utf-8"

BAT_CONTENT = (
    "@echo off\r\n"
    "chcp 65001 >nul\r\n"
    "setlocal enabledelayedexpansion\r\n"
    "rem Gate 18A-Hotfix: this .bat is pure ASCII on purpose.\r\n"
    "rem cmd.exe under chcp 65001 mis-reads batch lines that contain multi-byte\r\n"
    "rem characters (the parser re-seeks by character count), which makes the next\r\n"
    "rem line execute as a command. All Chinese UI text lives in ui-text.txt and is\r\n"
    "rem loaded into S_* variables below, so this file stays byte-exact.\r\n"
    "set \"HERE=%~dp0\"\r\n"
    "set \"HDC=%~dp0hdc\\hdc.exe\"\r\n"
    "set \"UITXT=%~dp0ui-text.txt\"\r\n"
    "if not exist \"!UITXT!\" goto NO_UI\r\n"
    "for /f \"usebackq tokens=1* delims==\" %%A in (\"!UITXT!\") do set \"S_%%A=%%B\"\r\n"
    "title !S_TITLE!\r\n"
    "rem ---- guard: double-clicked inside the zip (%TEMP% + no bundled hdc) ----\r\n"
    "set \"IS_TEMP=0\"\r\n"
    "if /i not \"!HERE!\"==\"!HERE:%TEMP%=!\" set \"IS_TEMP=1\"\r\n"
    "if \"!IS_TEMP!\"==\"1\" if not exist \"!HDC!\" goto INSIDE_ZIP\r\n"
    "rem ---- locate hdc: bundled first, then PATH ----\r\n"
    "if not exist \"!HDC!\" (\r\n"
    "  set \"HDC=\"\r\n"
    "  for %%P in (hdc.exe hdc) do (\r\n"
    "    if not defined HDC for /f \"delims=\" %%F in ('where %%P 2^>nul') do if not defined HDC set \"HDC=%%F\"\r\n"
    "  )\r\n"
    ")\r\n"
    "if not defined HDC goto NO_HDC\r\n"
    "\r\n"
    ":MENU\r\n"
    "cls\r\n"
    "echo ============================================================\r\n"
    "echo   !S_TITLE!\r\n"
    "echo ============================================================\r\n"
    "echo.\r\n"
    "echo !S_OPT1!\r\n"
    "echo !S_OPT2!\r\n"
    "echo.\r\n"
    "echo !S_GUIDE_HEAD!\r\n"
    "echo.\r\n"
    "echo !S_USB_HEAD!\r\n"
    "echo !S_USB_1!\r\n"
    "echo !S_USB_2!\r\n"
    "echo !S_USB_3!\r\n"
    "echo.\r\n"
    "echo !S_WIFI_HEAD!\r\n"
    "echo !S_WIFI_1!\r\n"
    "echo !S_WIFI_2!\r\n"
    "echo !S_WIFI_3!\r\n"
    "echo !S_WIFI_4!\r\n"
    "echo.\r\n"
    "echo ============================================================\r\n"
    "echo.\r\n"
    "set \"PICK=\"\r\n"
    "set /p \"PICK=!S_ASK!\"\r\n"
    "if \"!PICK!\"==\"1\" goto USB_MODE\r\n"
    "if \"!PICK!\"==\"2\" goto WIFI_MODE\r\n"
    "echo.\r\n"
    "echo !S_BADPICK!\r\n"
    "echo !S_BACK!\r\n"
    "pause >nul\r\n"
    "goto MENU\r\n"
    "\r\n"
    ":USB_MODE\r\n"
    "cls\r\n"
    "echo !S_USB_DETECT!\r\n"
    "echo.\r\n"
    "set \"TARGET=\"\r\n"
    "for /f \"tokens=*\" %%T in ('call \"!HDC!\" list targets 2^>nul') do (\r\n"
    "  set \"TL=%%T\"\r\n"
    "  if not \"!TL!\"==\"\" set \"TARGET=!TL!\"\r\n"
    ")\r\n"
    "if not defined TARGET goto USB_FAIL\r\n"
    "echo(!TARGET!| findstr /i /c:\"Empty\" >nul\r\n"
    "if not errorlevel 1 goto USB_FAIL\r\n"
    "echo !S_FOUND!!TARGET!\r\n"
    "goto READ_UDID\r\n"
    "\r\n"
    ":USB_FAIL\r\n"
    "echo.\r\n"
    "echo !S_USBFAIL_HEAD!\r\n"
    "echo !S_USBFAIL_1!\r\n"
    "echo !S_USBFAIL_2!\r\n"
    "echo !S_USBFAIL_3!\r\n"
    "echo !S_USBFAIL_4!\r\n"
    "echo.\r\n"
    "echo !S_BACK!\r\n"
    "pause >nul\r\n"
    "goto MENU\r\n"
    "\r\n"
    ":WIFI_MODE\r\n"
    "cls\r\n"
    "echo !S_WIFI_ASK!\r\n"
    "echo !S_WIFI_FMT!\r\n"
    "echo.\r\n"
    "set \"ADDR=\"\r\n"
    "set /p \"ADDR=!S_ADDR_PROMPT!\"\r\n"
    "if not defined ADDR goto WIFI_BAD\r\n"
    "set \"ADDR=!ADDR: =!\"\r\n"
    "echo(!ADDR!| findstr /r /c:\"^[0-9][0-9.]*:[0-9][0-9]*$\" >nul\r\n"
    "if errorlevel 1 goto WIFI_BAD\r\n"
    "echo.\r\n"
    "echo !S_CONN_PRE!!ADDR!!S_CONN_SUF!\r\n"
    "call \"!HDC!\" tconn !ADDR! >nul 2>nul\r\n"
    "set \"TARGET=\"\r\n"
    "for /f \"tokens=*\" %%T in ('call \"!HDC!\" list targets 2^>nul') do (\r\n"
    "  set \"TL=%%T\"\r\n"
    "  if not \"!TL!\"==\"\" set \"TARGET=!TL!\"\r\n"
    ")\r\n"
    "if not defined TARGET goto WIFI_FAIL\r\n"
    "echo(!TARGET!| findstr /i /c:\"Empty\" >nul\r\n"
    "if not errorlevel 1 goto WIFI_FAIL\r\n"
    "echo !S_WIFI_OK!!TARGET!\r\n"
    "goto READ_UDID\r\n"
    "\r\n"
    ":WIFI_BAD\r\n"
    "echo.\r\n"
    "echo !S_WIFIBAD!\r\n"
    "echo.\r\n"
    "echo !S_BACK!\r\n"
    "pause >nul\r\n"
    "goto MENU\r\n"
    "\r\n"
    ":WIFI_FAIL\r\n"
    "echo.\r\n"
    "echo !S_WIFIFAIL_HEAD!\r\n"
    "echo !S_WIFIFAIL_1!\r\n"
    "echo !S_WIFIFAIL_2!\r\n"
    "echo !S_WIFIFAIL_3!\r\n"
    "echo !S_WIFIFAIL_4!\r\n"
    "echo.\r\n"
    "echo !S_BACK!\r\n"
    "pause >nul\r\n"
    "goto MENU\r\n"
    "\r\n"
    ":READ_UDID\r\n"
    "set \"UDID=\"\r\n"
    "for /f \"tokens=*\" %%A in ('call \"!HDC!\" shell bm get --udid 2^>nul') do (\r\n"
    "  if not defined UDID (\r\n"
    "    set \"LINE=%%A\"\r\n"
    "    set \"LINE=!LINE: =!\"\r\n"
    "    set \"CAND=!LINE!\"\r\n"
    "    for /f \"tokens=2 delims=:\" %%B in (\"!LINE!\") do set \"CAND=%%B\"\r\n"
    "    if not \"!CAND:~63!\"==\"\" if \"!CAND:~64!\"==\"\" set \"UDID=!CAND!\"\r\n"
    "  )\r\n"
    ")\r\n"
    "if not defined UDID goto READ_FAIL\r\n"
    "if \"!UDID:~63!\"==\"\" goto READ_FAIL\r\n"
    "goto SHOW_RESULT\r\n"
    "\r\n"
    ":READ_FAIL\r\n"
    "echo.\r\n"
    "echo !S_READFAIL_HEAD!\r\n"
    "echo !S_READFAIL_1!\r\n"
    "echo !S_READFAIL_2!\r\n"
    "echo !S_READFAIL_3!\r\n"
    "echo.\r\n"
    "echo !S_BACK!\r\n"
    "pause >nul\r\n"
    "goto MENU\r\n"
    "\r\n"
    ":SHOW_RESULT\r\n"
    "cls\r\n"
    "<nul set /p=\"!UDID!\"| clip\r\n"
    "> \"!HERE!!UDID!.txt\" <nul set /p=\"!UDID!\"\r\n"
    "echo ============================================================\r\n"
    "echo   !S_RESULT_HEAD!\r\n"
    "echo ============================================================\r\n"
    "echo.\r\n"
    "echo   !UDID!\r\n"
    "echo.\r\n"
    "echo !S_COPIED!\r\n"
    "if exist \"!HERE!!UDID!.txt\" echo !S_SAVED!!UDID!.txt\r\n"
    "if not exist \"!HERE!!UDID!.txt\" echo !S_SAVE_FAIL!\r\n"
    "echo !S_FILE_PATH!!HERE!!UDID!.txt\r\n"
    "echo.\r\n"
    "echo !S_CLOSE!\r\n"
    "pause >nul\r\n"
    "exit /b 0\r\n"
    "\r\n"
    ":INSIDE_ZIP\r\n"
    "cls\r\n"
    "echo ============================================================\r\n"
    "echo   !S_ZIP_HEAD!\r\n"
    "echo ============================================================\r\n"
    "echo.\r\n"
    "echo !S_ZIP_1!\r\n"
    "echo !S_ZIP_2!\r\n"
    "echo.\r\n"
    "echo !S_ZIP_3!\r\n"
    "echo.\r\n"
    "echo !S_CLOSE!\r\n"
    "pause >nul\r\n"
    "exit /b 0\r\n"
    "\r\n"
    ":NO_HDC\r\n"
    "cls\r\n"
    "echo ============================================================\r\n"
    "echo   !S_NOHDC_HEAD!\r\n"
    "echo ============================================================\r\n"
    "echo.\r\n"
    "echo !S_NOHDC_1!\r\n"
    "echo !S_NOHDC_2!\r\n"
    "echo.\r\n"
    "echo !S_CLOSE!\r\n"
    "pause >nul\r\n"
    "exit /b 1\r\n"
    "\r\n"
    ":NO_UI\r\n"
    "cls\r\n"
    "echo ============================================================\r\n"
    "echo   [ERROR] ui-text.txt is missing.\r\n"
    "echo ============================================================\r\n"
    "echo.\r\n"
    "echo Please extract the whole sfa-udid-helper.zip again and keep\r\n"
    "echo the file ui-text.txt next to this .bat, then run it again.\r\n"
    "echo.\r\n"
    "pause >nul\r\n"
    "exit /b 1\r\n"
)

# Gate 18A-Hotfix：界面中文文案（UTF-8 无 BOM 的 KEY=VALUE，由批处理启动时载入 S_* 变量）。
# 之所以不把中文直接写进 .bat：cmd.exe 在 chcp 65001 下解析含多字节字符的批处理行会按
# 字符数回退文件指针，导致下一行被当成命令执行（实测会把 "3." 当命令、输出乱码并漏行）。
UI_TEXT_NAME = "ui-text.txt"
UI_TEXT_CONTENT = (
    "TITLE=星空助手 · 获取手机 UDID\r\n"
    "OPT1=    [1] USB 数据线调试（推荐，插线直连）\r\n"
    "OPT2=    [2] 无线调试（同一 Wi-Fi 下免数据线）\r\n"
    "GUIDE_HEAD=    ---------- 请先在手机上按下面步骤开启调试 ----------\r\n"
    "USB_HEAD=    USB 调试开启步骤（Mate80 为例）：\r\n"
    "USB_1=      1. 设置--点击设备名称--连续点击软件版本7次，开启开发者模式（或者下滑屏幕--搜索关键词--“关于本机”）\r\n"
    "USB_2=      2. 设置--系统--开发者选项--开启USB调试（或者下滑屏幕--搜索关键词--“USB调试”）\r\n"
    "USB_3=      3. 插上数据线后，手机弹窗点“始终信任”（没有弹窗重新插线）\r\n"
    "WIFI_HEAD=    无线调试开启步骤：\r\n"
    "WIFI_1=      1. 设置--点击设备名称--连续点击软件版本7次，开启开发者模式（或者下滑屏幕--搜索关键词--“关于本机”）\r\n"
    "WIFI_2=      2. 手机与电脑连接同一个 Wi-Fi\r\n"
    "WIFI_3=      3. 设置--系统--开发者选项--开启「无线调试」（或者下滑屏幕--搜索关键词--“无线调试”）\r\n"
    "WIFI_4=      4. 点进「无线调试」，记下「IP 地址和端口」（如 192.168.1.5:42555）\r\n"
    "ASK=请输入 1 或 2 后按回车：\r\n"
    "BADPICK=    输入无效，请输入数字 1 或 2。\r\n"
    "BACK=    请按任意键返回菜单重新选择…\r\n"
    "USB_DETECT=正在通过 USB 检测手机，请保持数据线连接与屏幕解锁…\r\n"
    "FOUND=  已发现设备：\r\n"
    "USBFAIL_HEAD=    【未检测到已授权的手机】\r\n"
    "USBFAIL_1=      1. 请使用支持数据传输的 USB 数据线直连电脑（不要用仅充电线）\r\n"
    "USBFAIL_2=      2. 确认手机已开启「设置--系统--开发者选项 → USB 调试」\r\n"
    "USBFAIL_3=      3. 插线后手机弹窗必须点「始终信任 / 允许」\r\n"
    "USBFAIL_4=      4. 若之前误点「取消」：设置--系统--开发者选项 → 撤销 USB 调试授权，再重新插线\r\n"
    "WIFI_ASK=请输入手机「无线调试」页面显示的网络地址。\r\n"
    "WIFI_FMT=格式为 IP:端口，例如 192.168.1.5:42555\r\n"
    "ADDR_PROMPT=IP:端口：\r\n"
    "CONN_PRE=正在连接 \r\n"
    "CONN_SUF=，请稍候…\r\n"
    "WIFI_OK=  连接成功：\r\n"
    "WIFIBAD=    【输入格式不正确】请按 IP:端口 的格式输入，例如 192.168.1.5:42555\r\n"
    "WIFIFAIL_HEAD=    【连接失败】未能通过无线调试连接到手机\r\n"
    "WIFIFAIL_1=      1. 确认手机与电脑连接同一个 Wi-Fi（不要用访客网络 / 别开 AP 隔离）\r\n"
    "WIFIFAIL_2=      2. 确认手机「设置--系统--开发者选项 → 无线调试」处于开启状态\r\n"
    "WIFIFAIL_3=      3. 「IP 地址和端口」每次开启都会变化，请重新进入页面核对后再试\r\n"
    "WIFIFAIL_4=      4. 手机弹窗出现授权请求时请点「允许」\r\n"
    "READFAIL_HEAD=    【读取失败】未读到 64 位 UDID\r\n"
    "READFAIL_1=      1. 确认手机已解锁亮屏，且已授权调试（弹窗点「始终信任」）\r\n"
    "READFAIL_2=      2. 确认数据线 / 无线连接仍然有效，可返回菜单重新选择一次\r\n"
    "READFAIL_3=      3. 部分机型需在开发者选项里额外开启「USB 调试（安全设置）」\r\n"
    "RESULT_HEAD=读取成功！你的 64 位 UDID：\r\n"
    "COPIED=  已复制到剪贴板：回到网页「连接向导」，粘贴到 64 位 UDID 输入框即可。\r\n"
    "SAVED=  已保存至文件：\r\n"
    "SAVE_FAIL=  【提示】文件保存失败，请直接复制上面的 UDID 到网页。\r\n"
    "FILE_PATH=  文件位置：\r\n"
    "CLOSE=  按任意键关闭本窗口…\r\n"
    "ZIP_HEAD=【注意】检测到你正在压缩包内直接运行！\r\n"
    "ZIP_1=请先右键 sfa-udid-helper.zip → 全部解压缩到独立文件夹，\r\n"
    "ZIP_2=再双击解压后的「获取手机UDID.bat」。\r\n"
    "ZIP_3=在压缩包内直接双击会缺少 hdc 子目录，无法读取手机 UDID。\r\n"
    "NOHDC_HEAD=【错误】未找到 hdc.exe\r\n"
    "NOHDC_1=    1. 请确认已完整解压工具包（hdc 子目录与 bat 位于同一层）\r\n"
    "NOHDC_2=    2. 或安装 DevEco Studio 并把 hdc 加入 PATH 环境变量后重试\r\n"
    "INST_TITLE=星空助手 · 一键自动签发并安装\r\n"
    "INST_STEP1=第 1 步 / 共 5 步：连接手机并读取 64 位 UDID\r\n"
    "INST_STEP2=第 2 步 / 共 5 步：校验接入码并提交 UDID\r\n"
    "INST_STEP3=第 3 步 / 共 5 步：等待云端自动签发（每 3 秒刷新，最长 180 秒）\r\n"
    "INST_STEP4=第 4 步 / 共 5 步：下载专属安装包并校验 SHA256\r\n"
    "INST_STEP5=第 5 步 / 共 5 步：自动侧载安装到手机\r\n"
    "DEFAULT_API=https://sky.mozuiapp.com\r\n"
    "INST_READ_OK=已读取到 64 位 UDID：\r\n"
    "INST_NEXT=按任意键继续下一步（校验接入码并提交 UDID）…\r\n"
    "INST_CODE_FOUND=检测到工具包已内置 10 分钟接入码（按回车直接使用，或粘贴新接入码覆盖）：\r\n"
    "INST_CODE_TIP=请到网页「连接向导 → 通道 A」生成 10 分钟接入码后粘贴到下面（有效期内仅可使用一次闭环）。\r\n"
    "INST_CODE_PROMPT=接入码（格式 XXXX-XXXX-XXXX）：\r\n"
    "INST_CODE_MISSING=【错误】未输入接入码，无法提交 UDID。请先在网页「连接向导」生成接入码。\r\n"
    "INST_SUBMIT_WAIT=正在提交 UDID 并触发云端自动签发，请稍候…\r\n"
    "INST_SUBMIT_OK=已提交 UDID，服务端签发请求编号：\r\n"
    "INST_REQ_ID=请求编号：\r\n"
    "INST_SUBMIT_FAIL=【提交失败】服务端返回：\r\n"
    "INST_SUBMIT_NET=网络异常：无法连接服务端，请检查网络后重试。\r\n"
    "INST_NEED_CONFIRM=【需要确认】当前账号已绑定其它接入通道，请先到网页「连接向导」确认换绑后再运行本工具。\r\n"
    "INST_RETRY=   按任意键重试…\r\n"
    "INST_SERVER_MSG=  服务端说明：\r\n"
    "INST_MANUAL_TITLE=【已转入人工队列】UDID 已成功登记，云端自动签发暂不可用，已转交管理员人工处理\r\n"
    "INST_MANUAL_TIP=请稍后回到网页「连接向导」查看签发状态（签发完成后可在网页手动下载安装包）。本窗口可以关闭。\r\n"
    "INST_SIGN_FAIL=【签发失败】服务端返回：\r\n"
    "INST_POLL_TIMEOUT=【等待超时】超过 180 秒仍未完成签发。\r\n"
    "INST_POLL_TIMEOUT_TIP=可回到网页「连接向导」查看状态；也可以按任意键继续等待或重试。\r\n"
    "INST_DL_WAIT=正在下载专属安装包…\r\n"
    "INST_DL_RETRY=【下载中断】正在重试下载…\r\n"
    "INST_DL_FAIL=【下载失败】无法下载安装包，请检查网络后重试。\r\n"
    "INST_HASH_RETRY=【校验失败】安装包 SHA256 与服务器不一致，正在重试下载…\r\n"
    "INST_HASH_BAD=【校验失败】安装包 SHA256 校验仍不一致，已中止安装（避免安装被篡改的包）。\r\n"
    "INST_HASH_OK=已下载并校验安装包 SHA256 通过。\r\n"
    "INST_NO_HAP=【提示】云端已签发，但服务端暂无可下载的安装包，请联系管理员。\r\n"
    "INST_HAP_PATH=安装包：  \r\n"
    "INST_INSTALL_WAIT=正在安装星空助手（保留数据覆盖安装）…\r\n"
    "INST_DONE=安装完成！请在手机打开『星空助手』扫描网页二维码完成绑定。\r\n"
    "INST_INST_FAIL_HEAD=【安装失败】hdc install 返回错误，请按下面提示排查：\r\n"
    "INST_INST_FAIL_1=  1. 确认手机已解锁亮屏，并在调试授权弹窗点了「始终信任」\r\n"
    "INST_INST_FAIL_2=  2. 若提示签名冲突 / 版本过低：先在手机卸载旧版「星空助手」后重试\r\n"
    "INST_INST_FAIL_3=  3. 仍失败可手动安装：hdc -t 设备号 install -r 安装包路径\r\n"
    "INST_INST_FAIL_4=  安装包已保留在本机，可直接拖到「一键安装星空助手.bat」上重试\r\n"
    "INST_ZIP_HEAD=【注意】检测到你正在压缩包内直接运行！\r\n"
    "INST_ZIP_1=请先右键 sfa-udid-helper.zip → 全部解压缩到独立文件夹，\r\n"
    "INST_ZIP_2=再双击解压后的「一键安装星空助手.bat」。\r\n"
    "INST_ZIP_3=在压缩包内直接双击会缺少 hdc 子目录，既无法读取手机 UDID 也无法安装。\r\n"
    "INST_CURL_MISSING=【错误】系统缺少 curl.exe，无法执行自动签发与下载。\r\n"
    "INST_CURL_TIP=请升级到 Windows 10 1803 及以上版本（系统自带 curl.exe）后重试。\r\n"
)

# Gate 10A：一键侧载安装脚本（随 udid-helper.zip 一并打包，也可在向导 A2 单独下载）
INSTALL_BAT_CONTENT = (
    '@echo off\r\n'
    'chcp 65001 >nul\r\n'
    'setlocal enabledelayedexpansion\r\n'
    'rem Gate 18D: pure ASCII on purpose. All Chinese UI text lives in ui-text.txt\r\n'
    'rem (loaded into S_* variables below) to avoid cmd.exe chcp 65001 parse drift.\r\n'
    'rem HAP files are downloaded to .\\downloads\\ as *.hap and installed by hdc.\r\n'
    'set "HERE=%~dp0"\r\n'
    'set "HDC=%~dp0hdc\\hdc.exe"\r\n'
    'set "UITXT=%~dp0ui-text.txt"\r\n'
    'set "CFG=%~dp0helper-config.txt"\r\n'
    'set "API_BASE="\r\n'
    'set "HELPER_CODE="\r\n'
    'if not exist "!UITXT!" goto NO_UI\r\n'
    'for /f "usebackq tokens=1* delims==" %%A in ("!UITXT!") do set "S_%%A=%%B"\r\n'
    'title !S_INST_TITLE!\r\n'
    'if exist "!CFG!" for /f "usebackq tokens=1* delims==" %%A in ("!CFG!") do set "C_%%A=%%B"\r\n'
    'if defined C_API_BASE set "API_BASE=!C_API_BASE!"\r\n'
    'if defined C_HELPER_CODE set "HELPER_CODE=!C_HELPER_CODE!"\r\n'
    'rem ---- guard: double-clicked inside the zip (%TEMP% + no bundled hdc) ----\r\n'
    'set "IS_TEMP=0"\r\n'
    'if /i not "!HERE!"=="!HERE:%TEMP%=!" set "IS_TEMP=1"\r\n'
    'if "!IS_TEMP!"=="1" if not exist "!HDC!" goto INSIDE_ZIP\r\n'
    'rem ---- locate hdc: bundled first, then PATH ----\r\n'
    'if not exist "!HDC!" (\r\n'
    '  set "HDC="\r\n'
    '  for %%P in (hdc.exe hdc) do (\r\n'
    '    if not defined HDC for /f "delims=" %%F in (\'where %%P 2^>nul\') do if not defined HDC set "HDC=%%F"\r\n'
    '  )\r\n'
    ')\r\n'
    'if not defined HDC goto NO_HDC\r\n'
    'where curl.exe >nul 2>nul\r\n'
    'if errorlevel 1 goto NO_CURL\r\n'
    '\r\n'
    ':MENU\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_TITLE!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo !S_OPT1!\r\n'
    'echo !S_OPT2!\r\n'
    'echo.\r\n'
    'echo !S_GUIDE_HEAD!\r\n'
    'echo.\r\n'
    'echo !S_USB_HEAD!\r\n'
    'echo !S_USB_1!\r\n'
    'echo !S_USB_2!\r\n'
    'echo !S_USB_3!\r\n'
    'echo.\r\n'
    'echo !S_WIFI_HEAD!\r\n'
    'echo !S_WIFI_1!\r\n'
    'echo !S_WIFI_2!\r\n'
    'echo !S_WIFI_3!\r\n'
    'echo !S_WIFI_4!\r\n'
    'echo.\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'set "PICK="\r\n'
    'set /p "PICK=!S_ASK!"\r\n'
    'if "!PICK!"=="1" goto USB_MODE\r\n'
    'if "!PICK!"=="2" goto WIFI_MODE\r\n'
    'echo.\r\n'
    'echo !S_BADPICK!\r\n'
    'echo !S_BACK!\r\n'
    'pause >nul\r\n'
    'goto MENU\r\n'
    '\r\n'
    ':USB_MODE\r\n'
    'cls\r\n'
    'echo !S_USB_DETECT!\r\n'
    'echo.\r\n'
    'set "TARGET="\r\n'
    'for /f "tokens=*" %%T in (\'call "!HDC!" list targets 2^>nul\') do (\r\n'
    '  set "TL=%%T"\r\n'
    '  if not "!TL!"=="" set "TARGET=!TL!"\r\n'
    ')\r\n'
    'if not defined TARGET goto USB_FAIL\r\n'
    'echo(!TARGET!| findstr /i /c:"Empty" >nul\r\n'
    'if not errorlevel 1 goto USB_FAIL\r\n'
    'echo !S_FOUND!!TARGET!\r\n'
    'goto READ_UDID\r\n'
    '\r\n'
    ':USB_FAIL\r\n'
    'echo.\r\n'
    'echo !S_USBFAIL_HEAD!\r\n'
    'echo !S_USBFAIL_1!\r\n'
    'echo !S_USBFAIL_2!\r\n'
    'echo !S_USBFAIL_3!\r\n'
    'echo !S_USBFAIL_4!\r\n'
    'echo.\r\n'
    'echo !S_BACK!\r\n'
    'pause >nul\r\n'
    'goto MENU\r\n'
    '\r\n'
    ':WIFI_MODE\r\n'
    'cls\r\n'
    'echo !S_WIFI_ASK!\r\n'
    'echo !S_WIFI_FMT!\r\n'
    'echo.\r\n'
    'set "ADDR="\r\n'
    'set /p "ADDR=!S_ADDR_PROMPT!"\r\n'
    'if not defined ADDR goto WIFI_BAD\r\n'
    'set "ADDR=!ADDR: =!"\r\n'
    'echo(!ADDR!| findstr /r /c:"^[0-9][0-9.]*:[0-9][0-9]*$" >nul\r\n'
    'if errorlevel 1 goto WIFI_BAD\r\n'
    'echo.\r\n'
    'echo !S_CONN_PRE!!ADDR!!S_CONN_SUF!\r\n'
    'call "!HDC!" tconn !ADDR! >nul 2>nul\r\n'
    'set "TARGET="\r\n'
    'for /f "tokens=*" %%T in (\'call "!HDC!" list targets 2^>nul\') do (\r\n'
    '  set "TL=%%T"\r\n'
    '  if not "!TL!"=="" set "TARGET=!TL!"\r\n'
    ')\r\n'
    'if not defined TARGET goto WIFI_FAIL\r\n'
    'echo(!TARGET!| findstr /i /c:"Empty" >nul\r\n'
    'if not errorlevel 1 goto WIFI_FAIL\r\n'
    'echo !S_WIFI_OK!!TARGET!\r\n'
    'goto READ_UDID\r\n'
    '\r\n'
    ':WIFI_BAD\r\n'
    'echo.\r\n'
    'echo !S_WIFIBAD!\r\n'
    'echo.\r\n'
    'echo !S_BACK!\r\n'
    'pause >nul\r\n'
    'goto MENU\r\n'
    '\r\n'
    ':WIFI_FAIL\r\n'
    'echo.\r\n'
    'echo !S_WIFIFAIL_HEAD!\r\n'
    'echo !S_WIFIFAIL_1!\r\n'
    'echo !S_WIFIFAIL_2!\r\n'
    'echo !S_WIFIFAIL_3!\r\n'
    'echo !S_WIFIFAIL_4!\r\n'
    'echo.\r\n'
    'echo !S_BACK!\r\n'
    'pause >nul\r\n'
    'goto MENU\r\n'
    '\r\n'
    ':READ_UDID\r\n'
    'set "UDID="\r\n'
    'for /f "tokens=*" %%A in (\'call "!HDC!" shell bm get --udid 2^>nul\') do (\r\n'
    '  if not defined UDID (\r\n'
    '    set "LINE=%%A"\r\n'
    '    set "LINE=!LINE: =!"\r\n'
    '    set "CAND=!LINE!"\r\n'
    '    for /f "tokens=2 delims=:" %%B in ("!LINE!") do set "CAND=%%B"\r\n'
    '    if not "!CAND:~63!"=="" if "!CAND:~64!"=="" set "UDID=!CAND!"\r\n'
    '  )\r\n'
    ')\r\n'
    'if not defined UDID goto READ_FAIL\r\n'
    'if "!UDID:~63!"=="" goto READ_FAIL\r\n'
    'goto SAVE_UDID\r\n'
    '\r\n'
    ':READ_FAIL\r\n'
    'echo.\r\n'
    'echo !S_READFAIL_HEAD!\r\n'
    'echo !S_READFAIL_1!\r\n'
    'echo !S_READFAIL_2!\r\n'
    'echo !S_READFAIL_3!\r\n'
    'echo.\r\n'
    'echo !S_BACK!\r\n'
    'pause >nul\r\n'
    'goto MENU\r\n'
    '\r\n'
    ':SAVE_UDID\r\n'
    'cls\r\n'
    '<nul set /p="!UDID!"| clip\r\n'
    '> "!HERE!!UDID!.txt" <nul set /p="!UDID!"\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_STEP1!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo !S_INST_READ_OK!\r\n'
    'echo   !UDID!\r\n'
    'echo.\r\n'
    'if exist "!HERE!!UDID!.txt" echo !S_SAVED!!UDID!.txt\r\n'
    'if not exist "!HERE!!UDID!.txt" echo !S_SAVE_FAIL!\r\n'
    'echo !S_COPIED!\r\n'
    'echo.\r\n'
    'echo !S_INST_NEXT!\r\n'
    'pause >nul\r\n'
    '\r\n'
    ':STEP_CODE\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_STEP2!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'if not defined API_BASE set "API_BASE=!S_DEFAULT_API!"\r\n'
    'if defined HELPER_CODE echo !S_INST_CODE_FOUND!\r\n'
    'if defined HELPER_CODE echo   !HELPER_CODE!\r\n'
    'if defined HELPER_CODE echo.\r\n'
    'echo !S_INST_CODE_TIP!\r\n'
    'echo.\r\n'
    'set "INPUT_CODE="\r\n'
    'set /p "INPUT_CODE=!S_INST_CODE_PROMPT!"\r\n'
    'if defined INPUT_CODE set "HELPER_CODE=!INPUT_CODE!"\r\n'
    'if not defined HELPER_CODE goto CODE_MISSING\r\n'
    'set "HELPER_CODE=!HELPER_CODE: =!"\r\n'
    'if not defined HELPER_CODE goto CODE_MISSING\r\n'
    'echo.\r\n'
    'echo !S_INST_SUBMIT_WAIT!\r\n'
    'goto SUBMIT\r\n'
    '\r\n'
    ':CODE_MISSING\r\n'
    'echo.\r\n'
    'echo !S_INST_CODE_MISSING!\r\n'
    'echo !S_INST_RETRY!\r\n'
    'pause >nul\r\n'
    'goto STEP_CODE\r\n'
    '\r\n'
    ':SUBMIT\r\n'
    'set "JF=!HERE!helper-submit.json"\r\n'
    'if exist "!JF!" del "!JF!" >nul 2>nul\r\n'
    'if exist "!HERE!helper-resp.txt" del "!HERE!helper-resp.txt" >nul 2>nul\r\n'
    'curl -s -S -m 30 -o "!JF!" -X POST "!API_BASE!/api/v1/install-helper/submit-udid" -H "Content-Type: application/json" -d "{\\"code\\":\\"!HELPER_CODE!\\",\\"udid\\":\\"!UDID!\\"}"\r\n'
    'if errorlevel 1 goto SUBMIT_NET\r\n'
    'if not exist "!JF!" goto SUBMIT_NET\r\n'
    '>"!HERE!helper-resp.txt" powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference=\'SilentlyContinue\'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; try { $d=Get-Content -Raw -Encoding UTF8 -LiteralPath \'!JF!\' | ConvertFrom-Json } catch { Write-Output \'ST=error\'; Write-Output \'MS=bad-json\'; exit 0 }; $m=[string]$d.message; if (-not $m) { $m=[string]$d.msg }; $m=($m -replace \'\\r?\\n\',\' \').Replace([char]34,[char]39); if ($d.ok) { Write-Output (\'ST=\' + $d.status); Write-Output (\'RID=\' + $d.request_id); Write-Output (\'MS=\' + $m) } else { Write-Output \'ST=error\'; Write-Output (\'MS=\' + $m); if ($d.need_confirm) { Write-Output \'NC=1\' } }"\r\n'
    'set "R_ST="\r\n'
    'set "R_RID="\r\n'
    'set "R_MS="\r\n'
    'set "R_NC="\r\n'
    'if exist "!HERE!helper-resp.txt" for /f "usebackq tokens=1* delims==" %%A in ("!HERE!helper-resp.txt") do set "R_%%A=%%B"\r\n'
    'if "!R_ST!"=="error" goto SUBMIT_FAIL\r\n'
    'if not defined R_RID goto SUBMIT_NET\r\n'
    'if not defined R_ST goto SUBMIT_NET\r\n'
    'goto SUBMIT_OK\r\n'
    '\r\n'
    ':SUBMIT_NET\r\n'
    'set "R_MS=!S_INST_SUBMIT_NET!"\r\n'
    ':SUBMIT_FAIL\r\n'
    'echo.\r\n'
    'echo !S_INST_SUBMIT_FAIL!\r\n'
    'if defined R_MS echo   !R_MS!\r\n'
    'if "!R_NC!"=="1" echo !S_INST_NEED_CONFIRM!\r\n'
    'echo.\r\n'
    'echo !S_INST_RETRY!\r\n'
    'pause >nul\r\n'
    'goto STEP_CODE\r\n'
    '\r\n'
    ':SUBMIT_OK\r\n'
    'echo.\r\n'
    'echo !S_INST_SUBMIT_OK!\r\n'
    'echo   !S_INST_REQ_ID!!R_RID!\r\n'
    'goto POLL_INIT\r\n'
    '\r\n'
    ':POLL_INIT\r\n'
    'set "ELAPSED=0"\r\n'
    ':POLL_LOOP\r\n'
    'if !ELAPSED! GEQ 180 goto POLL_TIMEOUT\r\n'
    'set "SF=!HERE!helper-status.json"\r\n'
    'if exist "!SF!" del "!SF!" >nul 2>nul\r\n'
    'if exist "!HERE!helper-resp.txt" del "!HERE!helper-resp.txt" >nul 2>nul\r\n'
    'curl -s -S -m 20 -o "!SF!" "!API_BASE!/api/v1/install-helper/status/!R_RID!" -H "X-Helper-Code: !HELPER_CODE!"\r\n'
    'if not exist "!SF!" goto POLL_TICK\r\n'
    '>"!HERE!helper-resp.txt" powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference=\'SilentlyContinue\'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; try { $d=Get-Content -Raw -Encoding UTF8 -LiteralPath \'!SF!\' | ConvertFrom-Json } catch { Write-Output \'ST=error\'; Write-Output \'MS=bad-json\'; exit 0 }; $m=[string]$d.message; if (-not $m) { $m=[string]$d.msg }; $m=($m -replace \'\\r?\\n\',\' \').Replace([char]34,[char]39); if ($d.ok) { Write-Output (\'ST=\' + $d.status); Write-Output (\'PT=\' + $d.progress_text); Write-Output (\'MS=\' + $m); Write-Output (\'FN=\' + $d.filename); Write-Output (\'SH=\' + $d.sha256); Write-Output (\'SZ=\' + $d.size) } else { Write-Output \'ST=error\'; Write-Output (\'MS=\' + $m) }"\r\n'
    'set "R_ST="\r\n'
    'set "R_PT="\r\n'
    'set "R_MS="\r\n'
    'set "R_FN="\r\n'
    'set "R_SH="\r\n'
    'set "R_SZ="\r\n'
    'for /f "usebackq tokens=1* delims==" %%A in ("!HERE!helper-resp.txt") do set "R_%%A=%%B"\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_STEP3!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo   [!ELAPSED!s / 180s] !R_PT!\r\n'
    'echo.\r\n'
    'if defined R_MS echo !S_INST_SERVER_MSG!!R_MS!\r\n'
    'if "!R_ST!"=="signed" goto SIGNED_OK\r\n'
    'if "!R_ST!"=="queued_manual" goto MANUAL_QUEUE\r\n'
    'if "!R_ST!"=="failed" goto SIGN_FAILED\r\n'
    'if "!R_ST!"=="error" goto POLL_ERROR\r\n'
    ':POLL_TICK\r\n'
    'ping -n 4 127.0.0.1 >nul\r\n'
    'set /a ELAPSED+=3\r\n'
    'goto POLL_LOOP\r\n'
    '\r\n'
    ':POLL_ERROR\r\n'
    'echo.\r\n'
    'echo !S_INST_SIGN_FAIL!\r\n'
    'echo !S_INST_RETRY!\r\n'
    'pause >nul\r\n'
    'goto STEP_CODE\r\n'
    '\r\n'
    ':SIGN_FAILED\r\n'
    'echo.\r\n'
    'echo !S_INST_SIGN_FAIL!\r\n'
    'if defined R_MS echo   !R_MS!\r\n'
    'echo.\r\n'
    'echo !S_INST_RETRY!\r\n'
    'pause >nul\r\n'
    'goto STEP_CODE\r\n'
    '\r\n'
    ':POLL_TIMEOUT\r\n'
    'echo.\r\n'
    'echo !S_INST_POLL_TIMEOUT!\r\n'
    'echo !S_INST_POLL_TIMEOUT_TIP!\r\n'
    'echo !S_INST_RETRY!\r\n'
    'pause >nul\r\n'
    'goto POLL_INIT\r\n'
    '\r\n'
    ':MANUAL_QUEUE\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_MANUAL_TITLE!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'if defined R_MS echo !S_INST_SERVER_MSG!!R_MS!\r\n'
    'echo.\r\n'
    'echo !S_INST_MANUAL_TIP!\r\n'
    'echo.\r\n'
    'echo !S_CLOSE!\r\n'
    'pause >nul\r\n'
    'exit /b 0\r\n'
    '\r\n'
    ':SIGNED_OK\r\n'
    'if not defined R_SH goto NO_HAP\r\n'
    'set "UDID8=!UDID:~0,8!"\r\n'
    'set "HAPDIR=!HERE!downloads"\r\n'
    'if not exist "!HAPDIR!" mkdir "!HAPDIR!" >nul 2>nul\r\n'
    'set "HAPFILE=!HAPDIR!\\sfa-!UDID8!.hap"\r\n'
    'set "DL_TRIES=0"\r\n'
    ':DOWNLOAD\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_STEP4!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo !S_INST_DL_WAIT!\r\n'
    'set /a DL_TRIES+=1\r\n'
    'if exist "!HAPFILE!" del "!HAPFILE!" >nul 2>nul\r\n'
    'curl -s -S -m 300 -L -o "!HAPFILE!" "!API_BASE!/api/v1/install-helper/download/!R_RID!" -H "X-Helper-Code: !HELPER_CODE!"\r\n'
    'if errorlevel 1 goto DL_FAIL\r\n'
    'if not exist "!HAPFILE!" goto DL_FAIL\r\n'
    'call :FILE_SHA256 "!HAPFILE!"\r\n'
    'if /i "!LOCAL_SHA!"=="!R_SH!" goto DOWNLOAD_OK\r\n'
    'if !DL_TRIES! GEQ 2 goto DL_HASH_BAD\r\n'
    'echo.\r\n'
    'echo !S_INST_HASH_RETRY!\r\n'
    'ping -n 3 127.0.0.1 >nul\r\n'
    'goto DOWNLOAD\r\n'
    '\r\n'
    ':NO_HAP\r\n'
    'echo.\r\n'
    'echo !S_INST_NO_HAP!\r\n'
    'echo.\r\n'
    'echo !S_CLOSE!\r\n'
    'pause >nul\r\n'
    'exit /b 1\r\n'
    '\r\n'
    ':DL_FAIL\r\n'
    'if !DL_TRIES! GEQ 2 goto DL_FAIL_FINAL\r\n'
    'echo.\r\n'
    'echo !S_INST_DL_RETRY!\r\n'
    'ping -n 3 127.0.0.1 >nul\r\n'
    'goto DOWNLOAD\r\n'
    ':DL_FAIL_FINAL\r\n'
    'echo.\r\n'
    'echo !S_INST_DL_FAIL!\r\n'
    'echo !S_INST_RETRY!\r\n'
    'pause >nul\r\n'
    'goto STEP_CODE\r\n'
    '\r\n'
    ':DL_HASH_BAD\r\n'
    'echo.\r\n'
    'echo !S_INST_HASH_BAD!\r\n'
    'echo.\r\n'
    'echo !S_INST_RETRY!\r\n'
    'pause >nul\r\n'
    'exit /b 1\r\n'
    '\r\n'
    ':DOWNLOAD_OK\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_STEP5!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo !S_INST_HASH_OK!\r\n'
    'echo !S_INST_HAP_PATH!!HAPFILE!\r\n'
    'echo.\r\n'
    'echo !S_INST_INSTALL_WAIT!\r\n'
    'call "!HDC!" -t !TARGET! install -r "!HAPFILE!"\r\n'
    'if errorlevel 1 goto INSTALL_FAIL\r\n'
    'echo.\r\n'
    'echo !S_INST_DONE!\r\n'
    'call "!HDC!" shell aa start -a EntryAbility -b com.mozuiapp.sfa >nul 2>nul\r\n'
    'echo.\r\n'
    'echo !S_CLOSE!\r\n'
    'pause >nul\r\n'
    'exit /b 0\r\n'
    '\r\n'
    ':INSTALL_FAIL\r\n'
    'echo.\r\n'
    'echo !S_INST_INST_FAIL_HEAD!\r\n'
    'echo !S_INST_INST_FAIL_1!\r\n'
    'echo !S_INST_INST_FAIL_2!\r\n'
    'echo !S_INST_INST_FAIL_3!\r\n'
    'echo !S_INST_INST_FAIL_4!\r\n'
    'echo.\r\n'
    'echo !S_INST_HAP_PATH!!HAPFILE!\r\n'
    'echo.\r\n'
    'echo !S_CLOSE!\r\n'
    'pause >nul\r\n'
    'exit /b 1\r\n'
    '\r\n'
    ':FILE_SHA256\r\n'
    'set "LOCAL_SHA="\r\n'
    'for /f "usebackq delims=" %%H in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "try { (Get-FileHash -Algorithm SHA256 -LiteralPath \'%~1\').Hash.ToLower() } catch { \'\' }"`) do set "LOCAL_SHA=%%H"\r\n'
    'if not defined LOCAL_SHA call :CERT_SHA256 "%~1"\r\n'
    'exit /b 0\r\n'
    '\r\n'
    ':CERT_SHA256\r\n'
    'if exist "!HERE!helper-hash.txt" del "!HERE!helper-hash.txt" >nul 2>nul\r\n'
    'certutil -hashfile "%~1" SHA256 > "!HERE!helper-hash.txt" 2>nul\r\n'
    'set "CERT_LINE=0"\r\n'
    'for /f "usebackq delims=" %%H in ("!HERE!helper-hash.txt") do call :CERT_LINE_PICK "%%H"\r\n'
    'exit /b 0\r\n'
    '\r\n'
    ':CERT_LINE_PICK\r\n'
    'set /a CERT_LINE+=1\r\n'
    'if not "%CERT_LINE%"=="2" exit /b 0\r\n'
    'set "CL=%~1"\r\n'
    'set "CL=!CL: =!"\r\n'
    'if defined CL set "LOCAL_SHA=!CL!"\r\n'
    'exit /b 0\r\n'
    '\r\n'
    ':INSIDE_ZIP\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_ZIP_HEAD!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo !S_INST_ZIP_1!\r\n'
    'echo !S_INST_ZIP_2!\r\n'
    'echo.\r\n'
    'echo !S_INST_ZIP_3!\r\n'
    'echo.\r\n'
    'echo !S_CLOSE!\r\n'
    'pause >nul\r\n'
    'exit /b 0\r\n'
    '\r\n'
    ':NO_HDC\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_NOHDC_HEAD!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo !S_NOHDC_1!\r\n'
    'echo !S_NOHDC_2!\r\n'
    'echo.\r\n'
    'echo !S_CLOSE!\r\n'
    'pause >nul\r\n'
    'exit /b 1\r\n'
    '\r\n'
    ':NO_CURL\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   !S_INST_CURL_MISSING!\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo !S_INST_CURL_TIP!\r\n'
    'echo.\r\n'
    'echo !S_CLOSE!\r\n'
    'pause >nul\r\n'
    'exit /b 1\r\n'
    '\r\n'
    ':NO_UI\r\n'
    'cls\r\n'
    'echo ============================================================\r\n'
    'echo   [ERROR] ui-text.txt is missing.\r\n'
    'echo ============================================================\r\n'
    'echo.\r\n'
    'echo Please extract the whole helper zip again and keep\r\n'
    'echo ui-text.txt next to this .bat, then run it again.\r\n'
    'echo.\r\n'
    'pause >nul\r\n'
    'exit /b 1\r\n'
)

README_CONTENT = (
    "星空助手 · 一键安装工具包使用说明\r\n"
    "====================================\r\n"
    "\r\n"
    "第一步：先解压（非常重要）\r\n"
    "--------------------------\r\n"
    "右键 sfa-udid-helper.zip → 全部解压缩到一个独立文件夹，再双击里面的脚本。\r\n"
    "直接在压缩包内双击会提示「检测到你正在压缩包内直接运行」，因为压缩包里\r\n"
    "缺少 hdc 子目录，无法连接手机。\r\n"
    "注意：同目录的 ui-text.txt 是脚本的界面文案，请保留不要删除。\r\n"
    "工具包已内置精简 hdc（hdc 子目录），无需安装 DevEco Studio，解压即用。\r\n"
    "\r\n"
    "推荐方式：一键自动签发并安装（5 步全自动）\r\n"
    "---------------------------------------------\r\n"
    "1. 在网页「连接向导 → 通道 A」点击「下载一键安装包」（登录态下载会自动内置\r\n"
    "   一个 10 分钟有效的接入码 helper-config.txt）；\r\n"
    "2. 解压后双击「一键安装星空助手.bat」；\r\n"
    "3. 按菜单选择连接方式（USB 数据线调试 / 无线调试 IP:端口）；\r\n"
    "4. 脚本自动读取 64 位 UDID、校验接入码并提交、轮询云端自动签发进度；\r\n"
    "5. 签发完成后自动下载专属 .hap 并校验 SHA256，再调用 hdc 自动安装到手机；\r\n"
    "6. 安装完成后在手机打开「星空助手」，扫描网页上的二维码完成绑定。\r\n"
    "\r\n"
    "接入码说明\r\n"
    "------------\r\n"
    "- 接入码有效期 10 分钟，格式形如 XXXX-XXXX-XXXX，由网页「连接向导」生成；\r\n"
    "- 工具包已内置时按回车即可直接使用，也可以粘贴网页新生成的接入码覆盖；\r\n"
    "- 若下载时未登录，脚本会提示手动粘贴接入码，到网页生成后复制粘贴即可。\r\n"
    "- 同一账号生成新接入码会自动作废此前未使用的旧码。\r\n"
    "\r\n"
    "单独获取手机 UDID（只读，不安装）\r\n"
    "----------------------------------\r\n"
    "双击「获取手机UDID.bat」：按菜单选择 USB 或无线调试，脚本会校验 64 位 UDID、\r\n"
    "自动复制到剪贴板，并在工具包根目录生成 <UDID>.txt（内容为纯 64 位 UDID）。\r\n"
    "也可用于把 UDID 粘贴到网页「手动提交 UDID（高级 / 备用）」区域。\r\n"
    "\r\n"
    "在手机上开启调试\r\n"
    "------------------\r\n"
    "（以下以 Mate80 为例）\r\n"
    "USB 调试：\r\n"
    "  1. 设置--点击设备名称--连续点击软件版本7次，开启开发者模式\r\n"
    "     （或者下滑屏幕--搜索关键词--“关于本机”）\r\n"
    "  2. 设置--系统--开发者选项--开启USB调试（或者下滑屏幕--搜索关键词--“USB调试”）\r\n"
    "  3. 插上数据线后，手机弹窗点“始终信任”（没有弹窗重新插线）\r\n"
    "无线调试：\r\n"
    "  1. 设置--点击设备名称--连续点击软件版本7次，开启开发者模式\r\n"
    "     （或者下滑屏幕--搜索关键词--“关于本机”）\r\n"
    "  2. 手机与电脑连接同一个 Wi-Fi\r\n"
    "  3. 设置--系统--开发者选项--开启「无线调试」（或者下滑屏幕--搜索关键词--“无线调试”）\r\n"
    "  4. 点进「无线调试」，记下「IP 地址和端口」（如 192.168.1.5:42555）\r\n"
    "\r\n"
    "安装失败怎么办\r\n"
    "----------------\r\n"
    "- 提示未找到 hdc：请确认已完整解压（hdc\\hdc.exe 与 DLL 在同一目录），不要只复制 bat。\r\n"
    "- 提示设备未连接：确认数据线支持数据传输 / 手机与电脑同一 Wi-Fi，且授权弹窗点了「始终信任」。\r\n"
    "- 安装失败：确认手机解锁亮屏；若提示签名冲突或版本过低，先卸载旧版「星空助手」再重试；\r\n"
    "  已下载的安装包保留在 downloads 目录，可手动执行 hdc -t 设备号 install -r 安装包路径。\r\n"
    "- 提示接入码过期：回到网页「连接向导」重新生成，10 分钟内完成提交即可。\r\n"
    "- 手动方式（脚本异常时）：在命令行执行 hdc shell bm get --udid\r\n"
    "  输出形如：udid of current device is : 0123456789abcdef...（共 64 位字母数字）\r\n"
    "- 运行后界面几乎空白或提示缺少 ui-text.txt：请重新完整解压整个工具包。\r\n"
    "- Windows 安全提示：确认文件来自本工具包后点「更多信息 → 仍要运行」。\r\n"
)

HELPER_CONFIG_NAME = "helper-config.txt"


def tools_dir() -> Path:
    """内置 hdc 工具目录：优先读 SFA_HDC_TOOLS_DIR，默认 /data/tools/hdc。"""
    override = os.environ.get(HDC_DIR_ENV, "").strip()
    return Path(override) if override else Path(DEFAULT_HDC_TOOLS_DIR)


def bundled_hdc_files() -> list[Path]:
    """返回需要打入 ZIP 的 hdc 文件（hdc.exe + *.dll + NOTICE.txt）。

    目录不存在或缺少 hdc.exe 时返回空列表，保持纯文本工具包向下兼容；
    `NOTICE.txt` 作为第三方许可声明随包附带。
    """
    root = tools_dir()
    if not root.is_dir():
        return []
    exe = root / HDC_EXE_NAME
    if not exe.is_file():
        return []
    files: list[Path] = [exe]
    files.extend(sorted(path for path in root.glob("*.dll") if path.is_file()))
    notice = root / "NOTICE.txt"
    if notice.is_file():
        files.append(notice)
    return files


def install_bat_bytes() -> bytes:
    """Gate 18D：一键安装脚本字节（纯 ASCII 无 BOM；中文全部来自 ui-text.txt）。"""
    return INSTALL_BAT_CONTENT.encode(BAT_ENCODING)


def udid_bat_bytes() -> bytes:
    """Gate 18A-Hotfix：获取 UDID 脚本字节（严格无 BOM 的 UTF-8，首行 @echo off 才生效）。"""
    return BAT_CONTENT.encode(BAT_ENCODING)


def ui_text_bytes() -> bytes:
    """Gate 18A-Hotfix：界面中文文案（UTF-8 无 BOM，随包附带，批处理启动时载入）。"""
    return UI_TEXT_CONTENT.encode("utf-8")


def helper_config_bytes(helper_code: str, api_base: str, *,
                        expires_in: int = 600) -> bytes:
    """Gate 18D：登录态下载时预置的 10 分钟接入码配置（helper-config.txt）。"""
    text = (
        f"API_BASE={str(api_base or '').strip().rstrip('/')}\r\n"
        f"HELPER_CODE={str(helper_code or '').strip()}\r\n"
        f"HELPER_EXPIRES_IN={int(expires_in)}\r\n"
        "HELPER_TIP=接入码 10 分钟内有效；过期后请回到网页「连接向导」重新生成。\r\n"
    )
    return text.encode("utf-8")


def build_zip(*, helper_code: str = "", api_base: str = "",
              expires_in: int = 600) -> bytes:
    """生成 ZIP 字节流：脚本无凭据；登录态下载时附带 helper-config.txt（10 分钟接入码）。

    工具目录存在 hdc.exe 时附带 hdc/ 子目录（解压即用，免装 DevEco Studio）。
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(BAT_NAME, udid_bat_bytes())
        archive.writestr(UI_TEXT_NAME, ui_text_bytes())
        archive.writestr(INSTALL_BAT_NAME, install_bat_bytes())
        archive.writestr(README_NAME, README_CONTENT.encode("utf-8-sig"))
        if helper_code and api_base:
            archive.writestr(
                HELPER_CONFIG_NAME,
                helper_config_bytes(helper_code, api_base, expires_in=expires_in),
            )
        for path in bundled_hdc_files():
            archive.write(path, arcname=f"{HDC_ARCHIVE_DIR}/{path.name}")
    return buffer.getvalue()
