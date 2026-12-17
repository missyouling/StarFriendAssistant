"""应用功能配置的**唯一白名单**。

为什么要有这一层
----------------
`main` 分支的设置项散落在 Tkinter 界面与 `live_setting()` 调用里，Web 端不能照抄：
桌面端的 WOL 手机提醒、Push Kit 备用推送、悬浮窗、屏幕常亮都属于「依赖本机 GUI 或第三方推送」
的能力，在 Docker 里既跑不了也不该暴露。所以这里只声明三类东西：

1. `RUN_ITEMS`：`farm.py` 真正消费的参数。键名逐条对上 `FarmRunner.__init__` 与
   `farm.py` / `garden_orders.py` 里的 `live_setting('...')` 调用，来源写在 `source` 字段里。
2. `NOTIFY_CHANNELS`：只保留 email。
3. `LEGACY_DISABLED`：明确弃用的桌面端能力，命中即拒（防止旧配置被静默带进来）。
"""
from __future__ import annotations

from typing import Any

CROP_CHOICES = ["白晶", "粉初心", "蓝听海", "粉筑梦", "蓝筑梦", "紫听海", "珊瑚幸运", "彩虹"]

RUN_ITEMS: list[dict[str, Any]] = [
    {"key": "crop_name", "label": "种植作物", "type": "choice", "choices": CROP_CHOICES,
     "default": "白晶", "source": "FarmRunner(crop_name)"},
    {"key": "minutes", "label": "成熟等待（分钟）", "type": "int", "min": 1, "max": 720,
     "default": 60, "source": "FarmRunner(minutes)"},
    {"key": "click_interval_ms", "label": "连点间隔（毫秒）", "type": "int", "min": 50, "max": 3000,
     "default": 600, "source": "live_setting('click_interval_ms')"},
    {"key": "order_scroll_speed", "label": "订单滑动速度（像素/秒）", "type": "int", "min": 100,
     "max": 2000, "default": 500, "source": "live_setting('order_scroll_speed')"},
    {"key": "order_interval_ms", "label": "订单点击间隔（毫秒）", "type": "int", "min": 50,
     "max": 3000, "default": 600, "source": "live_setting('order_interval_ms')"},
    {"key": "order_auto_submit", "label": "自动提交订单", "type": "bool", "default": True,
     "source": "TaskManager(_run) -> GardenOrders.step(can_submit=)"},
    {"key": "seedbar_scroll_speed", "label": "作物栏滑动速度（像素/秒）", "type": "int", "min": 100,
     "max": 2000, "default": 600, "source": "live_setting('seedbar_scroll_speed')"},
    {"key": "slow_mode", "label": "慢速兼容模式", "type": "bool", "default": False,
     "source": "live_setting('slow_mode')"},
    {"key": "device_batch", "label": "设备端批量点击", "type": "bool", "default": True,
     "source": "live_setting('device_batch')"},
    {"key": "auto_open", "label": "自动打开鸿蒙星空", "type": "bool", "default": True,
     "source": "FarmRunner(auto_open)"},
    {"key": "auto_recover", "label": "异常后自动恢复", "type": "bool", "default": True,
     "source": "TaskManager(_run)"},
    {"key": "close_star_after_planting", "label": "等待时关闭星空", "type": "bool", "default": False,
     "source": "PowerManager.enter_wait(close_star)"},
]

NOTIFY_CHANNELS: tuple[str, ...] = ("email",)

NOTIFY_ITEMS: list[dict[str, Any]] = [
    {"key": "notify_email_enabled", "label": "邮件通知", "type": "bool", "default": False},
    {"key": "notify_on_task_error", "label": "任务异常时通知", "type": "bool", "default": True},
    {"key": "notify_on_harvest_ready", "label": "好友可收获时通知", "type": "bool", "default": False},
    {"key": "notify_on_orders_ready", "label": "订单到点时通知", "type": "bool", "default": False},
]

# 桌面端专有能力：Web 版一律不提供，后端执行时直接跳过。
LEGACY_DISABLED: tuple[str, ...] = (
    "wol_",
    "push_kit",
    "harmony_push",
    "overlay",
    "screen_awake",
    "tailscale",
    "wireguard",
)

GROUPS: list[dict[str, Any]] = [
    {"key": "run", "title": "运行参数", "items": RUN_ITEMS},
    {"key": "notify", "title": "通知", "items": NOTIFY_ITEMS},
]

_ITEMS_BY_KEY = {item["key"]: item for item in (*RUN_ITEMS, *NOTIFY_ITEMS)}


def defaults() -> dict[str, Any]:
    return {key: item["default"] for key, item in _ITEMS_BY_KEY.items()}


def is_legacy_disabled(key: str) -> bool:
    lowered = (key or "").lower()
    return any(lowered.startswith(prefix) for prefix in LEGACY_DISABLED)


def sanitize(patch: dict[str, Any]) -> dict[str, Any]:
    """只接受白名单内的键，并按声明类型收敛。未知键、桌面端键一律丢弃。"""
    cleaned: dict[str, Any] = {}
    for key, raw in (patch or {}).items():
        if is_legacy_disabled(key):
            raise ValueError(f"{key} 在 Web 版已停用")
        item = _ITEMS_BY_KEY.get(key)
        if item is None:
            continue
        kind = item["type"]
        if kind == "bool":
            cleaned[key] = bool(raw)
        elif kind == "int":
            try:
                value = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{item['label']} 必须是整数") from exc
            low, high = item.get("min", value), item.get("max", value)
            cleaned[key] = max(int(low), min(int(high), value))
        elif kind == "choice":
            if raw not in item["choices"]:
                raise ValueError(f"{item['label']} 取值不在允许范围内")
            cleaned[key] = raw
        else:
            cleaned[key] = str(raw)
    return cleaned


def merged(stored: dict[str, Any] | None) -> dict[str, Any]:
    data = defaults()
    data.update(sanitize(stored or {}))
    return data


def schema() -> dict[str, Any]:
    return {
        "groups": GROUPS,
        "notify_channels": list(NOTIFY_CHANNELS),
        "legacy_disabled": list(LEGACY_DISABLED),
    }