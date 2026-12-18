"""通道 A 第一步：生成「获取手机 UDID」工具包 ZIP（Gate 7C，热修 0.2.5 内置精简 hdc）。

内容：
  - `获取手机UDID.bat`：双击后优先调用同目录 `hdc\\hdc.exe` 读取 64 位 UDID 并复制到剪贴板；
    支持 USB 直连与输入无线调试 IP:端口两种模式；
  - `使用说明.txt`：操作步骤与常见问题；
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
README_NAME = "使用说明.txt"
HDC_DIR_ENV = "SFA_HDC_TOOLS_DIR"
DEFAULT_HDC_TOOLS_DIR = "/data/tools/hdc"
HDC_ARCHIVE_DIR = "hdc"
HDC_EXE_NAME = "hdc.exe"

BAT_CONTENT = (
    "@echo off\r\n"
    "chcp 65001 >nul\r\n"
    "setlocal enabledelayedexpansion\r\n"
    "cd /d \"%~dp0\"\r\n"
    "echo ============================================\r\n"
    "echo   星友助手 · 获取手机 UDID\r\n"
    "echo ============================================\r\n"
    "echo.\r\n"
    "set \"HDC=%~dp0hdc\\hdc.exe\"\r\n"
    "if exist \"!HDC!\" (\r\n"
    "  echo 使用工具包内置 hdc: !HDC!\r\n"
    ") else (\r\n"
    "  set \"HDC=\"\r\n"
    "  for %%P in (hdc.exe hdc) do (\r\n"
    "    if not defined HDC (\r\n"
    "      for /f \"delims=\" %%F in ('where %%P 2^>nul') do if not defined HDC set \"HDC=%%F\"\r\n"
    "    )\r\n"
    "  )\r\n"
    ")\r\n"
    "if not defined HDC (\r\n"
    "  echo [错误] 未找到 hdc：请确认已完整解压工具包（保留 hdc 子目录），或安装 DevEco Studio 并把 hdc 加入 PATH。\r\n"
    "  pause\r\n"
    "  exit /b 1\r\n"
    ")\r\n"
    "echo 使用 hdc: !HDC!\r\n"
    "echo 请确认手机已开启「开发者模式 / 无线调试」或已用数据线连接，并在授权弹窗点「始终信任」。\r\n"
    "echo.\r\n"
    "set \"WIRELESS=\"\r\n"
    "set /p \"WIRELESS=无线调试请输入 IP:端口（例如 192.168.1.5:42555）；USB 直连直接回车：\"\r\n"
    "if defined WIRELESS (\r\n"
    "  echo 正在连接无线调试 !WIRELESS! ...\r\n"
    "  \"!HDC!\" tconn !WIRELESS!\r\n"
    "  echo.\r\n"
    ")\r\n"
    "echo 当前 hdc 目标列表：\r\n"
    "\"!HDC!\" list targets\r\n"
    "echo.\r\n"
    "set \"UDID=\"\r\n"
    "for /f \"tokens=*\" %%A in ('\"!HDC!\" shell bm get --udid 2^>nul') do (\r\n"
    "  set \"LINE=%%A\"\r\n"
    "  set \"CLEAN=!LINE!\"\r\n"
    "  echo(!LINE!| findstr /c:\":\" >nul && for /f \"tokens=2 delims=:\" %%C in (\"!LINE!\") do set \"CLEAN=%%C\"\r\n"
    "  for /f \"tokens=1\" %%D in (\"!CLEAN!\") do set \"CLEAN=%%D\"\r\n"
    "  echo(!CLEAN!| findstr /r /c:\"^[0-9a-fA-F][0-9a-fA-F]*$\" >nul && set \"UDID=!CLEAN!\"\r\n"
    ")\r\n"
    "if not defined UDID (\r\n"
    "  echo [错误] 未读取到 UDID，请检查数据线/无线调试连接与授权弹窗。\r\n"
    "  pause\r\n"
    "  exit /b 1\r\n"
    ")\r\n"
    "if \"!UDID:~63!\"==\"\" (\r\n"
    "  echo [错误] 读取到的内容不是 64 位 UDID：!UDID!\r\n"
    "  pause\r\n"
    "  exit /b 1\r\n"
    ")\r\n"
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
    "3. 工具包已内置精简 hdc（hdc 子目录），无需安装 DevEco Studio。\r\n"
    "\r\n"
    "步骤\r\n"
    "----\r\n"
    "1. 完整解压工具包（保留 hdc 子目录），双击运行「获取手机UDID.bat」。\r\n"
    "2. 按提示选择连接方式：\r\n"
    "   - USB 直连：直接按回车；\r\n"
    "   - 无线调试：输入手机上显示的 IP:端口（例如 192.168.1.5:42555）后回车。\r\n"
    "3. 屏幕会打印 64 位 UDID，并自动复制到剪贴板。\r\n"
    "4. 回到网页新手向导，粘贴到「录入 64 位 UDID」输入框，点击提交。\r\n"
    "\r\n"
    "手动方式（脚本失败时）\r\n"
    "----------------------\r\n"
    "在命令行执行：hdc shell bm get --udid\r\n"
    "输出形如：udid of current device is : 0123456789abcdef...（共 64 位字母数字）\r\n"
    "也可以双击 hdc\\hdc.exe 所在目录，在命令行运行：hdc.exe shell bm get --udid\r\n"
    "\r\n"
    "常见问题\r\n"
    "--------\r\n"
    "- 提示未找到 hdc：请确认已完整解压（hdc\\hdc.exe 与 DLL 在同一目录），不要只复制 bat。\r\n"
    "- Windows 安全提示：确认文件来自本工具包后点「更多信息 → 仍要运行」。\r\n"
    "- 提示设备未连接：确认手机与电脑在同一网络（无线调试）或数据线已连接。\r\n"
    "- 输出不是 64 位：手机可能未授权，重新点「允许」后再试。\r\n"
)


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


def build_zip() -> bytes:
    """生成 ZIP 字节流：脚本无凭据；工具目录存在 hdc.exe 时附带 hdc/ 子目录。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(BAT_NAME, BAT_CONTENT.encode("utf-8-sig"))
        archive.writestr(README_NAME, README_CONTENT.encode("utf-8-sig"))
        for path in bundled_hdc_files():
            archive.write(path, arcname=f"{HDC_ARCHIVE_DIR}/{path.name}")
    return buffer.getvalue()
