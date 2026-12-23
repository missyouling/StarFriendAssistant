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
    "order_interval_ms": 600,          # 订单连点间隔 50~3000
    "order_auto_submit": True,         # 订单气泡出现绿勾时自动提交
    "custom_name": "",
    "device_batch": True,
    "auto_open": True,
    "auto_recover": True,
    # Gate 16C：默认开启「等待时关闭星空」，避免新用户/换绑后一直停在元服务亮屏不熄屏
    "close_star_after_planting": True,
    "slow_mode": False,
    # Gate 8F：重新开放 4.3 KB 超轻量线性分类器（180 维权重 + 毫秒级、零内存压力），
    # 在满作物遮挡导致原生检测不确定时补识别地块，减少 15/16 抖动。
    "grid_model_beta": True,
    # Gate 9C：云端视觉模型辅助定位（开启且系统设置已配置云端视觉 API 时才生效）
    "cloud_vlm_assist": True,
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
    out["order_interval_ms"] = _clamp_int(src.get("order_interval_ms"), 50, 3000, 600)

    name = src.get("custom_name")
    out["custom_name"] = name.strip()[:30] if isinstance(name, str) else ""

    for key in ("device_batch", "auto_open", "auto_recover", "close_star_after_planting",
                "slow_mode", "order_auto_submit", "grid_model_beta", "cloud_vlm_assist",
                "running"):
        out[key] = bool(src.get(key, DEFAULTS[key]))

    # 选了作物但没填成熟时间 → 按 PRESETS 自动回填（与桌面端联动一致）；
    # 自定义作物没有预设周期时兜底 60 分钟，避免 0 分钟导致调度异常。
    if out["minutes"] <= 0:
        if out["crop"] in crops_mod.PRESETS:
            out["minutes"] = crops_mod.PRESETS[out["crop"]][0]
        elif out["crop"] == CUSTOM_CROP or out["custom_name"]:
            out["minutes"] = 60

    return out


def crop_minutes_map() -> dict[str, int]:
    """13 种内置作物 → 默认成熟分钟数（供 App 选作物自动联动）。"""
    return {name: int(preset[0]) for name, preset in crops_mod.PRESETS.items()}


def _clamp_int(raw: Any, low: int, high: int, fallback: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, value))


def runner_kwargs(cfg: dict[str, Any]) -> dict[str, Any]:
    """映射成执行器参数（FarmRunner 构造 + live_setting + 订单/恢复开关）。

    返回的 dict 同时作为 TaskManager 的 options 与 settings_provider() 的返回值，
    所以必须包含全部保留键 —— 缺任何一个，执行器就会回落到旧默认值。
    """
    return {
        "crop_name": cfg.get("custom_name") or cfg.get("crop") or "",
        "minutes": cfg.get("minutes", 0),
        "click_interval_ms": cfg.get("click_interval_ms", 600),
        "click_interval": cfg.get("click_interval_ms", 600) / 1000.0,
        "seedbar_scroll_speed": cfg.get("seedbar_scroll_speed", 600),
        "order_scroll_speed": cfg.get("order_scroll_speed", 500),
        "order_interval_ms": cfg.get("order_interval_ms", 600),
        "order_auto_submit": cfg.get("order_auto_submit", True),
        "device_batch": cfg.get("device_batch", True),
        "auto_open": cfg.get("auto_open", True),
        "auto_recover": cfg.get("auto_recover", True),
        "close_star_after_planting": cfg.get("close_star_after_planting", True),
        "slow_mode": cfg.get("slow_mode", False),
        "grid_model_beta": cfg.get("grid_model_beta", True),
        "cloud_vlm_assist": cfg.get("cloud_vlm_assist", True),
    }
