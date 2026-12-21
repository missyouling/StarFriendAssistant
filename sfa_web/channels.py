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
# Gate 13B：账号/邀请码允许的通道（app / frp / any）
ALLOWED_CHANNELS = ("app", "frp", "any")
ALLOWED_LABELS = {"app": "星空助手", "frp": "FRP助手", "any": "通用"}
ALLOWED_DESCRIPTIONS = {
    "frp": "FRP 助手通道（通道 B）",
    "app": "鸿蒙星空助手通道（通道 A）",
    "any": "通用通道（A/B 均可）",
}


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
    return {"active_channel": channel, "active_channel_label": channel_label(channel),
            "allowed_channel": allowed_channel_of(user_id)}


def allowed_channel_of(user_id: int) -> str:
    """Gate 13B：账号允许使用的通道（app / frp / any；缺失回落 any）。"""
    row = db.q1("SELECT role, allowed_channel FROM users WHERE id = ?", (int(user_id),))
    if not row:
        return "any"
    # 管理员固定 any
    if str(row.get("role") or "") == "admin":
        return "any"
    value = str(row.get("allowed_channel") or "any").strip().lower()
    return value if value in ALLOWED_CHANNELS else "any"


def allowed_label(value: str) -> str:
    return ALLOWED_LABELS.get(str(value or "any"), "通用")


def channel_permitted(user_id: int, target: str) -> bool:
    """Gate 13B：账号是否允许使用指定通道（app / frp）。"""
    allowed = allowed_channel_of(user_id)
    if allowed == "any":
        return True
    return str(target) == allowed


def allowed_gate_message(allowed: str) -> str:
    """通道被账号限制时的提示文案。"""
    if allowed == "frp":
        return "当前账号仅限 FRP 通道，请使用通道 B（frp助手）接入"
    if allowed == "app":
        return "当前账号仅限星空助手通道，请使用通道 A 接入"
    return ""


def display_channel(user_id: int) -> str:
    """Gate 14A：用户管理列表/裂变树的客户端类型（优先 active_channel，其次允许通道/未绑定）。"""
    channel = channel_of(user_id)
    if channel:
        return channel
    return ""


def client_badge(channel: str) -> dict[str, str]:
    """Gate 13B：裂变树节点客户端徽章（app 蓝 / frp 绿 / 未绑定 灰）。"""
    value = str(channel or "").strip().lower()
    if value == "app":
        return {"label": "星空助手", "kind": "app"}
    if value == "frp":
        return {"label": "FRP助手", "kind": "frp"}
    return {"label": "未绑定", "kind": "none"}
