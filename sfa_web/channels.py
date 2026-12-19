"""双通道互斥（Gate 10C）：`app`（星空助手 App）与 `frp`（应用市场 frp助手）。

规则：
  - `users.active_channel` 持久化当前生效通道（'' / 'app' / 'frp'）；
  - 已绑定某通道并尝试切换另一通道时，必须二次确认；确认后立刻轮换 `tunnel_token`
    （旧客户端立即离线），再更新 `active_channel`；
  - 通道 A 全局名额 100：`app_quota_used` 按 `sign_requests` 不同 UDID 计数。
"""
from __future__ import annotations

from typing import Any

from . import db, tunnel

APP_CHANNEL = "app"
FRP_CHANNEL = "frp"
APP_QUOTA_LIMIT = 100
CHANNEL_LABELS = {"app": "通道 A · 星空助手", "frp": "通道 B · frp助手", "": "未选择"}


def channel_of(user_id: int) -> str:
    row = db.q1("SELECT active_channel FROM users WHERE id = ?", (int(user_id),))
    value = str((row or {}).get("active_channel") or "")
    return value if value in {"app", "frp"} else ""


def set_channel(user_id: int, channel: str) -> str:
    value = channel if channel in {"app", "frp"} else ""
    db.ex("UPDATE users SET active_channel = ? WHERE id = ?", (value, int(user_id)))
    return value


def channel_label(channel: str) -> str:
    return CHANNEL_LABELS.get(channel or "", "未选择")


def channel_label_for_device(channel: str, device: dict[str, Any] | None) -> str:
    """Gate 10G：存量已绑定 App 设备未写 active_channel 时，按心跳版本兜底显示通道 A。"""
    if channel:
        return channel_label(channel)
    try:
        code = int((device or {}).get("app_version_code") or 0)
    except (TypeError, ValueError):
        code = 0
    if code > 0:
        return CHANNEL_LABELS["app"]
    return channel_label("")


def app_quota_used() -> int:
    row = db.q1("SELECT COUNT(DISTINCT udid) AS n FROM sign_requests")
    return int((row or {}).get("n") or 0)


def app_quota() -> dict[str, int]:
    used = app_quota_used()
    limit = APP_QUOTA_LIMIT
    return {"app_quota_used": used, "app_quota_limit": limit,
            "app_quota_left": max(0, limit - used)}


def switch_required(user_id: int, target: str) -> bool:
    """已绑定另一通道时需要二次确认。"""
    current = channel_of(user_id)
    if not current or current == target:
        return False
    return tunnel.is_bound(user_id)


def rotate_for_switch(user_id: int, target: str) -> str:
    """切换通道：立刻轮换 tunnel_token 吊销旧凭证并更新 active_channel。"""
    token = tunnel.reset_tunnel_token(user_id)
    set_channel(user_id, target)
    db.audit("channel.switch", actor_type="user", actor_id=int(user_id),
             target=target, detail="tunnel_token rotated")
    return token


def describe(user_id: int) -> dict[str, Any]:
    channel = channel_of(user_id)
    return {"active_channel": channel, "active_channel_label": channel_label(channel)}
