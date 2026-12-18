"""通道 A 第一步：生成「获取手机 UDID」工具包 ZIP（Gate 7C）。

内容：
  - `获取手机UDID.bat`：双击后调用 hdc 读取 64 位 UDID 并复制到剪贴板；
  - `使用说明.txt`：两步操作与常见问题。

为什么服务端生成而不是仓库里放一个二进制：用户拿到的必须是最新脚本；
ZIP 内全部是纯文本，无任何凭据，可安全公开下载。
"""
from __future__ import annotations

import io
import zipfile

BAT_NAME = "获取手机UDID.bat"
README_NAME = "使用说明.txt"

BAT_CONTENT = (
    "@echo off\r\n"
    "chcp 65001 >nul\r\n"
    "setlocal enabledelayedexpansion\r\n"
    "echo ============================================\r\n"
    "echo   星友助手 · 获取手机 UDID\r\n"
    "echo ============================================\r\n"
    "echo.\r\n"
    "set HDC=\r\n"
    "for %%P in (hdc.exe hdc) do (\r\n"
    "  if not defined HDC (\r\n"
    "    for /f \"delims=\" %%F in ('where %%P 2^>nul') do if not defined HDC set HDC=%%F\r\n"
    "  )\r\n"
    ")\r\n"
    "if not defined HDC (\r\n"
    "  echo [错误] 未找到 hdc，请先安装华为 DevEco Studio 或把 hdc 加入 PATH。\r\n"
    "  pause\r\n"
    "  exit /b 1\r\n"
    ")\r\n"
    "echo 使用 hdc: !HDC!\r\n"
    "echo 请确认手机已开启「开发者模式 / 无线调试」并点「始终信任」。\r\n"
    "echo.\r\n"
    "set UDID=\r\n"
    "for /f \"tokens=*\" %%A in ('\"!HDC!\" shell bm get --udid 2^>nul') do (\r\n"
    "  set \"LINE=%%A\"\r\n"
    "  for /f \"delims=\" %%B in ('echo !LINE! ^| findstr /r /c:\"[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]\"') do set UDID=!LINE!\r\n"
    ")\r\n"
    "if not defined UDID (\r\n"
    "  echo [错误] 未读取到 UDID，请检查数据线/无线调试连接与授权弹窗。\r\n"
    "  pause\r\n"
    "  exit /b 1\r\n"
    ")\r\n"
    "echo !UDID! | findstr /r /c:\"^[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]*$\" >nul\r\n"
    "echo.\r\n"
    "echo 已读取到 UDID：\r\n"
    "echo !UDID!\r\n"
    "echo !UDID!| clip\r\n"
    "echo.\r\n"
    "echo 已复制到剪贴板，回到网页粘贴到「录入 64 位 UDID」输入框即可。\r\n"
    "echo.\r\n"
    "pause\r\n"
)

README_CONTENT = (
    "星友助手 · 获取手机 UDID 使用说明\r\n"
    "====================================\r\n"
    "\r\n"
    "前提\r\n"
    "----\r\n"
    "1. 手机已开启「开发者模式」与「无线调试」（或 USB 调试）。\r\n"
    "2. 手机上出现调试授权弹窗时，勾选「始终信任」并点「允许」。\r\n"
    "3. 电脑已安装 hdc（DevEco Studio 自带，或把 hdc 加入 PATH）。\r\n"
    "\r\n"
    "步骤\r\n"
    "----\r\n"
    "1. 双击运行「获取手机UDID.bat」。\r\n"
    "2. 屏幕会打印 64 位 UDID，并自动复制到剪贴板。\r\n"
    "3. 回到网页新手向导，粘贴到「录入 64 位 UDID」输入框，点击提交。\r\n"
    "\r\n"
    "手动方式（脚本失败时）\r\n"
    "----------------------\r\n"
    "在命令行执行：hdc shell bm get --udid\r\n"
    "输出形如：udid of current device is : 0123456789abcdef...（共 64 位字母数字）\r\n"
    "\r\n"
    "常见问题\r\n"
    "--------\r\n"
    "- 提示未找到 hdc：安装 DevEco Studio，或把其 toolchains 目录加入 PATH。\r\n"
    "- 提示设备未连接：确认手机与电脑在同一网络（无线调试）或数据线已连接。\r\n"
    "- 输出不是 64 位：手机可能未授权，重新点「允许」后再试。\r\n"
)


def build_zip() -> bytes:
    """生成 ZIP 字节流（纯文本，无凭据）。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(BAT_NAME, BAT_CONTENT.encode("utf-8-sig"))
        archive.writestr(README_NAME, README_CONTENT.encode("utf-8-sig"))
    return buffer.getvalue()
