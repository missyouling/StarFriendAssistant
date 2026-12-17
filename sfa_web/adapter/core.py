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
# 模块名统一加 farm_core. 前缀：真实源码已移植进 sfa_web/farm_core/，
# 与 main 分支逐字节一致（只改了 import 为包内相对导入）。
CORE_MODULES: tuple[str, ...] = (
    "sfa_web.farm_core.crops",
    "sfa_web.farm_core.page_positions",
    "sfa_web.farm_core.farm",
    "sfa_web.farm_core.farm_board",
    "sfa_web.farm_core.farm_grid_model",
    "sfa_web.farm_core.garden_orders",
    "sfa_web.farm_core.garden_capture",
    "sfa_web.farm_core.seedbar_calibration",
    "sfa_web.farm_core.saved_previews",
    "sfa_web.farm_core.diagnostics",
    "sfa_web.farm_core.screen_awake",
    # v0.2.53+ 新增：11 项图标模板共享库 + 实时识别监视器（离线分析用）
    "sfa_web.farm_core.friend_icons",
    "sfa_web.farm_core.recognition_monitor",
    "sfa_web.farm_core.device_preflight",
)

# Windows-only 或已裁剪的上游模块，健康检查里单独说明，避免被误判成部署故障。
UNAVAILABLE_BY_DESIGN: dict[str, str] = {
    "harvest_reminder": "依赖 wol_push → msvcrt，仅 Windows 可用；Web 版由邮件通知替代",
    "wol_push": "WOL / Push Kit 已在 Web 版停用",
    "wol_notifications": "同上",
    "scheduling": "依赖 msvcrt（Windows 定时任务），仅 Windows 可用；Web 版由任务队列替代",
    "desktop_ui": "PySide6 桌面界面，容器内不加载",
    "app": "桌面主程序，含 PySide6 与窗口句柄，容器内不加载",
}

# 别名映射：调用方按 main 分支的原名（farm / crops / ...）取模块，
# 实际导入的是包内路径。这样 runner.py 等旧代码不用改，
# 也不会再出现 "farm 不在允许加载的模块清单里"。
ALIASES: dict[str, str] = {
    "farm": "sfa_web.farm_core.farm",
    "crops": "sfa_web.farm_core.crops",
    "page_positions": "sfa_web.farm_core.page_positions",
    "farm_board": "sfa_web.farm_core.farm_board",
    "farm_grid_model": "sfa_web.farm_core.farm_grid_model",
    "garden_orders": "sfa_web.farm_core.garden_orders",
    "garden_capture": "sfa_web.farm_core.garden_capture",
    "seedbar_calibration": "sfa_web.farm_core.seedbar_calibration",
    "saved_previews": "sfa_web.farm_core.saved_previews",
    "diagnostics": "sfa_web.farm_core.diagnostics",
    "screen_awake": "sfa_web.farm_core.screen_awake",
    "friend_icons": "sfa_web.farm_core.friend_icons",
    "recognition_monitor": "sfa_web.farm_core.recognition_monitor",
    "device_preflight": "sfa_web.farm_core.device_preflight",
}

_CACHE: dict[str, Any] = {}
_ERROR: str = ""


class CoreUnavailable(RuntimeError):
    """业务核心无法加载，通常意味着镜像里缺依赖或仓库根目录位置不对。"""


def repo_root() -> Path:
    """仓库根：farm_core 的 assets 通过它定位（根/assets/farm/*.png）。"""
    return Path(__file__).resolve().parents[2]


def assets_root() -> Path:
    """assets 根目录：保持 main 分支原始结构。

    main 的代码有两套路径约定：
      - FarmVision:   assets/<name>.png        （扁平，需要 farm 模板在根）
      - OrderVision:  assets.parent/'farm'|'friend'/<name>.png
    所以镜像里必须是 assets/ 根目录同时含 png、farm/、orders/、friend/ 子目录。
    """
    packaged = Path(__file__).resolve().parents[1] / "assets"
    if packaged.is_dir():
        return packaged
    return repo_root() / "assets"


def farm_assets() -> Path:
    """FarmVision / OrderVision 的 assets 参数。

    main 的约定：
      FarmVision:  assets/<name>.png            → 需要扁平
      OrderVision: assets.parent/'farm'|'friend'/<name>.png
    所以这里必须返回 assets/farm：
      - assets/farm/basket.png        ✓ FarmVision
      - assets/farm/entry.png         ✓ OrderVision（订单模板已复制进来）
      - assets.parent = assets/       ✓ 其下有 farm/ 与 friend/
    """
    root = assets_root()
    farm = root / "farm"
    return farm if farm.is_dir() else root


def _ensure_path() -> None:
    # 包内导入：sfa_web 的父目录必须在 sys.path 上，farm_core 才能被 import
    root = str(repo_root())
    if root not in sys.path:
        sys.path.insert(0, root)


def load(name: str) -> Any:
    global _ERROR
    if name in _CACHE:
        return _CACHE[name]
    target = ALIASES.get(name, name)
    if target not in CORE_MODULES:
        raise CoreUnavailable(f"{name} 不在允许加载的模块清单里")
    _ensure_path()
    try:
        module = importlib.import_module(target)
    except Exception as exc:  # noqa: BLE001 - 要把原始原因带给运维
        _ERROR = f"{name}: {type(exc).__name__}: {exc}"
        raise CoreUnavailable(f"加载 {name} 失败：{_ERROR}") from exc
    _CACHE[name] = module
    _CACHE[target] = module
    return module


def probe() -> dict[str, Any]:
    """健康检查用：逐个尝试加载，返回成功与失败清单，绝不抛异常。"""
    global _ERROR
    _ERROR = ""
    ok: list[str] = []
    failed: dict[str, str] = {}
    for alias, target in ALIASES.items():
        try:
            load(alias)
            ok.append(target)
        except CoreUnavailable as exc:
            failed[alias] = str(exc)
    return {
        "ok": not failed,
        "root": str(repo_root()),
        "loaded": ok,
        "failed": failed,
        "by_design": UNAVAILABLE_BY_DESIGN,
        "last_error": _ERROR,
    }