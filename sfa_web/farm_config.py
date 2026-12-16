"""自动种植配置：字段与 main 分支 farm_ui.json 一一对应。

唯一真相源是 device_config 表里的 farm 模块；这里只定义
「默认值 + 校验 + 与 FarmRunner 参数的映射」，不重复实现业务逻辑。
"""
from __future__ import annotations

from typing import Any

from .farm_core import crops as crops_mod

# 与 main 分支 desktop_ui 的默认值保持一致（逐项核对过）
DEFAULTS: dict[str, Any] = {
    "crop": "",
    "minutes": 0,
    "click_interval_ms": 600,          # 50~3000
    "seedbar_scroll_speed": 600,       # 像素/秒
    "order_scroll_speed": 500,
    "custom_name": "",
    "device_batch": True,
    "auto_open": True,
    "auto_recover": True,
    "close_star_after_planting": False,
    "slow_mode": False,
    "grid_model_beta": False,
    "local_model_diagnostics": False,
    "overlay_when_star_closed": False,
    "keep_screen_on": False,
    "resume_current_garden": False,
    "friend_harvest": False,           # P2
    "friend_harvest_high": False,      # P2
    "running": False,                  # 运行态，不参与表单
}

# 13 种内置作物 + 自定义，来自 main 分支 crops.py 的 PRESETS，不自己编
CROP_CHOICES: list[dict[str, Any]] = [
    {"name": name, "minutes": preset[0], "template": preset[1]}
    for name, preset in crops_mod.PRESETS.items()
]
CUSTOM_CROP = crops_mod.CUSTOM


def normalize(value: dict[str, Any] | None) -> dict[str, Any]:
    """把任意输入归一成合法配置：非法值回落到默认，越界夹紧。"""
    src = value if isinstance(value, dict) else {}
    out: dict[str, Any] = dict(DEFAULTS)

    crop = src.get("crop")
    if isinstance(crop, str) and (crop in crops_mod.CHOICES):
        out["crop"] = crop

    out["minutes"] = _clamp_int(src.get("minutes"), 0, 1440, 0)
    out["click_interval_ms"] = _clamp_int(src.get("click_interval_ms"), 50, 3000, 600)
    out["seedbar_scroll_speed"] = _clamp_int(src.get("seedbar_scroll_speed"), 100, 2000, 600)
    out["order_scroll_speed"] = _clamp_int(src.get("order_scroll_speed"), 100, 2000, 500)

    name = src.get("custom_name")
    out["custom_name"] = name.strip()[:30] if isinstance(name, str) else ""

    for key in ("device_batch", "auto_open", "auto_recover", "close_star_after_planting",
                "slow_mode", "grid_model_beta", "local_model_diagnostics",
                "overlay_when_star_closed", "keep_screen_on", "resume_current_garden",
                "friend_harvest", "friend_harvest_high", "running"):
        out[key] = bool(src.get(key, DEFAULTS[key]))

    # 选了作物但没填成熟时间 → 按 PRESETS 自动回填（与桌面端联动一致）
    if out["crop"] in crops_mod.PRESETS and out["minutes"] <= 0:
        out["minutes"] = crops_mod.PRESETS[out["crop"]][0]

    return out


def _clamp_int(raw: Any, low: int, high: int, fallback: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, value))


def runner_kwargs(cfg: dict[str, Any]) -> dict[str, Any]:
    """映射成 FarmRunner 的构造参数（真实签名，不是自造的）。"""
    return {
        "crop_name": cfg.get("custom_name") or cfg.get("crop") or "",
        "minutes": cfg.get("minutes", 0),
        "click_interval": cfg.get("click_interval_ms", 600) / 1000.0,
        "device_batch": cfg.get("device_batch", True),
        "auto_open": cfg.get("auto_open", True),
        "overlay_when_star_closed": cfg.get("overlay_when_star_closed", False),
        "friend_harvest": cfg.get("friend_harvest", False),
        "grid_model_beta": cfg.get("grid_model_beta", False),
        "slow_mode": cfg.get("slow_mode", False),
        "seedbar_scroll_speed": cfg.get("seedbar_scroll_speed", 600),
        "resume_current_garden": cfg.get("resume_current_garden", False),
        "local_seedbar_model": cfg.get("grid_model_beta", False),
        "local_model_diagnostics": cfg.get("local_model_diagnostics", False),
    }
