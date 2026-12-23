"""双通道互斥（Gate 10C）：`app`（星空助手 App）与 `frp`（应用市场 frp助手）。

规则：
  - `users.active_channel` 持久化当前生效通道（'' / 'app' / 'frp'）；
  - 已绑定某通道并尝试切换另一通道时，必须二次确认；确认后立刻轮换 `tunnel_token`
    （旧客户端立即离线），再更新 `active_channel`；
  - 通道 A 全局名额 100：`app_quota_used` 按 `sign_requests` 不同 UDID 计数。
"""
from __future__ import annotations

from typing import Any

from . import config, db, security, tunnel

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


def current_channel(user_id: int) -> str:
    """Gate 16C：当前生效通道（优先 active_channel；存量已绑定但字段为空按通道 A 处理）。"""
    current = channel_of(user_id)
    if current:
        return current
    try:
        if tunnel.is_bound(int(user_id)):
            return APP_CHANNEL
    except Exception:  # noqa: BLE001
        pass
    return ""


def switch_required(user_id: int, target: str) -> bool:
    """Gate 16C：账号已绑定另一通道时必须二次确认（含管理员，单账号严格单通道互斥）。"""
    current = current_channel(user_id)
    if not current or current == target:
        return False
    return tunnel.is_bound(user_id)


def switch_message(user_id: int, target: str) -> str:
    """统一换绑二次确认文案：明确当前通道 / 目标通道与中断影响。"""
    current = current_channel(user_id)
    cur_label = channel_label(current)
    dst_label = channel_label(target)
    return (f"当前已绑定「{cur_label}」，切换到「{dst_label}」将先解绑原通道并中断现有隧道，确认继续吗？")


def switch_payload(user_id: int, target: str) -> dict[str, Any]:
    """409 冲突响应体（附带前后端统一的通道标签，供 Apple 风格确认弹窗展示）。"""
    current = current_channel(user_id)
    return {
        "ok": False,
        "need_confirm": True,
        "channel": current,
        "current_channel": current,
        "current_channel_label": channel_label(current),
        "target_channel": target,
        "target_channel_label": channel_label(target),
        "msg": switch_message(user_id, target),
    }


def atomic_switch(user_id: int, target: str) -> dict[str, Any]:
    """Gate 16C：单事务原子切换通道 —— 先解绑旧通道（吊销全部活动设备 + 旧令牌失效），
    再写入新的占位设备并切换 active_channel。

    - 旧 device_token 记入 kicked_tokens(reason=REVOKED)，App 立即识别 device_unbound；
    - 旧 tunnel_token / secret / 网络字段全部清空，FRP 旧配置立即失效；
    - 仅清空运行态 desired_running（保留用户已保存的种植参数快照）。
    返回新的占位设备行。
    """
    uid = int(user_id)
    dst = str(target or "")
    if dst not in {APP_CHANNEL, FRP_CHANNEL}:
        raise ValueError("目标通道不合法")
    cfg = config.get()
    moment = db.now()
    placeholder: dict[str, Any] | None = None
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT id, token_hash FROM devices WHERE user_id = ? AND revoked_at = 0", (uid,),
        ).fetchall()
        for row in rows:
            if row["token_hash"]:
                conn.execute(
                    "INSERT INTO kicked_tokens(token_hash, reason, created_at) VALUES (?,?,?)"
                    " ON CONFLICT(token_hash) DO UPDATE SET reason = excluded.reason,"
                    " created_at = excluded.created_at",
                    (row["token_hash"], "REVOKED", moment),
                )
            conn.execute(
                "UPDATE devices SET revoked_at = ?, revoked_reason = 'REVOKED', token_hash = ?,"
                " secret_hash = ?, tunnel_token_hash = '', tunnel_token_plain = '',"
                " local_ip = '', hdc_port = NULL WHERE id = ?",
                (moment, security.digest(security.new_secret(8)),
                 security.digest(security.new_secret(8)), int(row["id"])),
            )
        used = {
            int(r[0]) for r in conn.execute(
                "SELECT remote_port FROM devices WHERE revoked_at = 0").fetchall()
        }
        port = next(
            (p for p in range(cfg.frp_port_start, cfg.frp_port_end + 1) if p not in used), None,
        )
        if port is None:
            raise tunnel.TunnelError("穿透端口池已用完，请联系管理员扩容")
        from . import crypto

        device_token = security.new_secret(32, security.DEVICE_PREFIX)
        secret = security.new_secret(24)
        tunnel_token = security.new_secret(32, tunnel.TUNNEL_PREFIX)
        new_id = conn.execute(
            "INSERT INTO devices(user_id, name, platform, token_hash, secret_hash, frp_user,"
            " remote_port, tunnel_token_hash, tunnel_token_plain, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (uid, "我的手机", "HarmonyOS", security.digest(device_token),
             security.digest(secret), tunnel.frp_user_for(uid), port,
             security.digest(tunnel_token), crypto.encrypt(tunnel_token), moment),
        ).lastrowid
        conn.execute("UPDATE users SET active_channel = ? WHERE id = ?", (dst, uid))
        placeholder = {"id": int(new_id), "user_id": uid, "frp_user": tunnel.frp_user_for(uid),
                       "remote_port": port, "token_hash": security.digest(device_token)}
    # 解绑仅置运行态 desired_running=0（desired_state.clear 保留 config 快照）
    try:
        from . import desired_state

        desired_state.clear(uid)
    except Exception:  # noqa: BLE001 - 期望状态清理失败不影响切换
        pass
    db.audit("channel.switch", actor_type="user", actor_id=uid, target=dst,
             detail="atomic_unbind_rebind")
    return placeholder or {}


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
