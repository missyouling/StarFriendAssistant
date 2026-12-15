"""定位并加载 `main` 分支的业务模块。

模块清单固定为纯算法/纯业务文件：它们只依赖 Pillow、numpy、opencv，不依赖 PySide6、Tkinter
或任何 Windows API。凡是带界面的文件（`app.py`、`desktop_*.py`）一律不在这里加载 ——
这是 Web 版能在 Linux 容器里跑起来的前提。
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

# `app.py` / `desktop_*.py` 故意不在列表里：它们需要 PySide6 与窗口句柄。
# `harvest_reminder` 也不在列表里：它 import 的 `wol_push` 依赖 Windows 的 msvcrt，
# 在 Linux 容器里必然 ImportError；其职责由邮件通知（M2）接管。
CORE_MODULES: tuple[str, ...] = (
    "crops",
    "page_positions",
    "farm",
    "garden_orders",
    "garden_capture",
    "garden_alerts",
)

# Windows-only 或已裁剪的上游模块，健康检查里单独说明，避免被误判成部署故障。
UNAVAILABLE_BY_DESIGN: dict[str, str] = {
    "harvest_reminder": "依赖 wol_push → msvcrt，仅 Windows 可用；Web 版由邮件通知替代",
    "wol_push": "WOL / Push Kit 已在 Web 版停用",
    "wol_notifications": "同上",
    "desktop_ui": "PySide6 桌面界面，容器内不加载",
    "app": "桌面主程序，含 PySide6 与窗口句柄，容器内不加载",
}

_CACHE: dict[str, Any] = {}
_ERROR: str = ""


class CoreUnavailable(RuntimeError):
    """业务核心无法加载，通常意味着镜像里缺依赖或仓库根目录位置不对。"""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _ensure_path() -> None:
    root = str(repo_root())
    if root not in sys.path:
        sys.path.insert(0, root)


def load(name: str) -> Any:
    global _ERROR
    if name in _CACHE:
        return _CACHE[name]
    if name not in CORE_MODULES:
        raise CoreUnavailable(f"{name} 不在允许加载的模块清单里")
    _ensure_path()
    try:
        module = importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 - 要把原始原因带给运维
        _ERROR = f"{name}: {type(exc).__name__}: {exc}"
        raise CoreUnavailable(f"加载 {name} 失败：{_ERROR}") from exc
    _CACHE[name] = module
    return module


def probe() -> dict[str, Any]:
    """健康检查用：逐个尝试加载，返回成功与失败清单，绝不抛异常。"""
    global _ERROR
    _ERROR = ""
    ok: list[str] = []
    failed: dict[str, str] = {}
    for name in CORE_MODULES:
        try:
            load(name)
            ok.append(name)
        except CoreUnavailable as exc:
            failed[name] = str(exc)
    return {
        "ok": not failed,
        "root": str(repo_root()),
        "loaded": ok,
        "failed": failed,
        "by_design": UNAVAILABLE_BY_DESIGN,
        "last_error": _ERROR,
    }