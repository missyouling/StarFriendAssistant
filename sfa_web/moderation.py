"""Gate 14A：账号封禁 / 启封与到期自动解封。

封禁字段（users 表）：
  - banned_until：0 未封禁；-1 永久封禁；>0 到期 Unix 秒；
  - ban_reason / banned_at / banned_by；
  - ban_logs 审计表记录每一次 ban / unban / auto_unban，供用户详情抽屉历史追溯。

封禁即时联动：
  1. 立即停止该用户运行中的种植任务（TaskManager.stop）；
  2. 清除 farm_desired_state（防止对账器重新拉起）；
  3. 会话与设备令牌访问业务 API 由 routes/deps.py 统一拦截返回 403（BANNED）；
  4. frps 插件登录 / 建代理拒绝被封禁账号（tunnel.plugin_login / plugin_new_proxy）。
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any

from . import db

# 封禁时长白名单：days → 展示文案（0 表示永久）
BAN_DURATIONS: dict[int, str] = {
    1: "1 天",
    3: "3 天",
    30: "1 个月（30 天）",
    0: "永久",
}
BAN_REASON_TAGS: tuple[str, ...] = (
    "流量用量异常过大",
    "账号违规共享或滥用",
    "频繁异常触发风控",
    "违反免责声明条款",
)
PERMANENT = -1

# ---------------------------------------------------------------- Gate 14I：聊天禁言
# 禁言时长白名单：key → (秒数或 -1 永久, 展示文案)
MUTE_DURATIONS: dict[str, tuple[int, str]] = {
    "10m": (600, "10 分钟"),
    "1h": (3600, "1 小时"),
    "1d": (86400, "1 天"),
    "7d": (604800, "7 天"),
    "permanent": (-1, "永久禁言"),
}
MUTE_REASON_TAGS: tuple[str, ...] = ("刷屏灌水", "不当言论", "广告引流", "恶意骚扰")
MUTE_MAX_REASON = 120


class AdminProtectionError(PermissionError, ValueError):
    """Gate 16C：管理员分级保护（403）—— 初始管理员不可降级 / 封禁 / 删除等。"""


def _now(now: int | None = None) -> int:
    return db.now() if now is None else int(now)


def is_banned(user: dict[str, Any] | None, *, now: int | None = None) -> bool:
    """用户当前是否处于封禁中（永久或未到期）。"""
    if not user:
        return False
    try:
        until = int(user.get("banned_until") or 0)
    except (TypeError, ValueError):
        until = 0
    if until == 0:
        return False
    if until == PERMANENT:
        return True
    return until > _now(now)


def ban_info(user: dict[str, Any] | None, *, now: int | None = None) -> dict[str, Any]:
    """封禁状态视图（给封禁动态页与用户详情接口共用）。"""
    moment = _now(now)
    if not user:
        return {"banned": False, "permanent": False, "banned_until": 0, "remaining": 0,
                "reason": "", "banned_at": 0, "banned_by": 0}
    until = int(user.get("banned_until") or 0)
    banned = is_banned(user, now=moment)
    permanent = banned and until == PERMANENT
    remaining = 0 if (not banned or permanent) else max(0, until - moment)
    return {
        "banned": banned,
        "permanent": permanent,
        "banned_until": until if banned else 0,
        "remaining": remaining,
        "reason": str(user.get("ban_reason") or ""),
        "banned_at": int(user.get("banned_at") or 0),
        "banned_by": int(user.get("banned_by") or 0),
    }


def expire_due(*, now: int | None = None) -> int:
    """批量解封到期账号（写 auto_unban 审计），返回解封数量；供定时任务与访问路径调用。"""
    moment = _now(now)
    rows = db.q(
        "SELECT id FROM users WHERE banned_until > 0 AND banned_until != ? AND banned_until <= ?",
        (PERMANENT, moment),
    )
    count = 0
    for row in rows:
        uid = int(row["id"])
        db.ex(
            "UPDATE users SET banned_until = 0, ban_reason = '', banned_at = 0, banned_by = 0"
            " WHERE id = ? AND banned_until > 0 AND banned_until != ? AND banned_until <= ?",
            (uid, PERMANENT, moment),
        )
        db.ex(
            "INSERT INTO ban_logs(user_id, action, reason, days, banned_until, actor_id, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (uid, "auto_unban", "封禁到期自动解封", 0, 0, 0, moment),
        )
        db.audit("user.auto_unban", actor_type="system", actor_id=uid, detail="到期自动解封")
        count += 1
    return count


def refresh(user: dict[str, Any] | None, *, now: int | None = None) -> dict[str, Any] | None:
    """访问时自动解封：到期封禁清零字段并写 auto_unban 审计，返回最新用户行。"""
    if not user:
        return None
    until = int(user.get("banned_until") or 0)
    if until > 0 and until != PERMANENT and until <= _now(now):
        uid = int(user["id"])
        stamp = _now(now)
        db.ex(
            "UPDATE users SET banned_until = 0, ban_reason = '', banned_at = 0, banned_by = 0"
            " WHERE id = ?", (uid,),
        )
        db.ex(
            "INSERT INTO ban_logs(user_id, action, reason, days, banned_until, actor_id, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (uid, "auto_unban", "封禁到期自动解封", 0, 0, 0, stamp),
        )
        db.audit("user.auto_unban", actor_type="system", actor_id=uid, detail="到期自动解封")
        return db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    # Gate 14I：禁言到期自动恢复发言（惰性清理，无需后台任务）
    try:
        muted_until = int(user.get("muted_until") or 0)
    except (TypeError, ValueError):
        muted_until = 0
    if muted_until > 0 and muted_until != PERMANENT and muted_until <= _now(now):
        uid = int(user["id"])
        db.ex(
            "UPDATE users SET muted_until = 0, mute_reason = '', muted_at = 0, muted_by = 0"
            " WHERE id = ?", (uid,),
        )
        db.audit("user.mute.expire", actor_type="system", actor_id=uid, detail="禁言到期自动解禁")
        return db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    return user


def is_muted(user: dict[str, Any] | None, *, now: int | None = None) -> bool:
    """用户当前是否处于禁言中（永久或未到期）。"""
    if not user:
        return False
    try:
        until = int(user.get("muted_until") or 0)
    except (TypeError, ValueError):
        until = 0
    if until == 0:
        return False
    if until == PERMANENT:
        return True
    return until > _now(now)


def mute_info(user: dict[str, Any] | None, *, now: int | None = None) -> dict[str, Any]:
    """禁言状态视图（供聊天页提示条、成员卡片、接口返回共用）。"""
    moment = _now(now)
    if not user:
        return {"muted": False, "permanent": False, "muted_until": 0, "remaining": 0,
                "reason": "", "muted_at": 0, "muted_by": 0}
    until = int(user.get("muted_until") or 0)
    muted = is_muted(user, now=moment)
    permanent = muted and until == PERMANENT
    remaining = 0 if (not muted or permanent) else max(0, until - moment)
    return {
        "muted": muted,
        "permanent": permanent,
        "muted_until": until if muted else 0,
        "remaining": remaining,
        "reason": str(user.get("mute_reason") or ""),
        "muted_at": int(user.get("muted_at") or 0),
        "muted_by": int(user.get("muted_by") or 0),
    }


def mute_text(info: dict[str, Any]) -> str:
    """禁言提示文案：包含原因与解禁时间 / 永久禁言。"""
    if not info.get("muted"):
        return ""
    reason = str(info.get("reason") or "").strip() or "违反聊天规范"
    if info.get("permanent"):
        return f"你已被永久禁言（原因：{reason}）"
    until = int(info.get("muted_until") or 0)
    clock = time.strftime("%Y-%m-%d %H:%M", time.localtime(until)) if until else ""
    return f"你已被禁言至 {clock}（原因：{reason}）"


def mute_user(user_id: int, *, duration: str = "10m", reason: str = "",
              actor_id: int = 0, now: int | None = None) -> dict[str, Any]:
    """禁言用户（仅管理员）；禁止禁言管理员账号。"""
    key = str(duration or "").strip().lower()
    if key not in MUTE_DURATIONS:
        raise ValueError("禁言时长仅支持 10m / 1h / 1d / 7d / permanent")
    target = db.q1("SELECT * FROM users WHERE id = ?", (int(user_id),))
    if not target:
        raise ValueError("用户不存在")
    if str(target.get("role") or "") == "admin":
        raise ValueError("禁止禁言管理员账号")
    if is_banned(target, now=now):
        raise ValueError("该用户已被封禁，无需单独禁言")
    text = str(reason or "").strip()[:MUTE_MAX_REASON]
    seconds, _label = MUTE_DURATIONS[key]
    stamp = _now(now)
    until = PERMANENT if seconds < 0 else stamp + int(seconds)
    db.ex(
        "UPDATE users SET muted_until = ?, mute_reason = ?, muted_at = ?, muted_by = ?"
        " WHERE id = ?",
        (until, text, stamp, int(actor_id or 0), int(user_id)),
    )
    updated = db.q1("SELECT * FROM users WHERE id = ?", (int(user_id),))
    info = mute_info(updated, now=stamp)
    db.audit("user.mute.action", actor_type="user", actor_id=int(actor_id or 0),
             target=str(int(user_id)),
             detail=f"duration={key} until={until} reason={text[:80]}")
    return {"user": dict(updated) if updated else None, "mute": info,
            "duration": key, "label": MUTE_DURATIONS[key][1], "msg": f"已禁言该用户（{MUTE_DURATIONS[key][1]}）"}


def unmute_user(user_id: int, *, actor_id: int = 0) -> dict[str, Any]:
    """解除禁言（仅管理员）。"""
    target = db.q1("SELECT * FROM users WHERE id = ?", (int(user_id),))
    if not target:
        raise ValueError("用户不存在")
    db.ex(
        "UPDATE users SET muted_until = 0, mute_reason = '', muted_at = 0, muted_by = 0"
        " WHERE id = ?", (int(user_id),),
    )
    updated = db.q1("SELECT * FROM users WHERE id = ?", (int(user_id),))
    db.audit("user.mute.remove", actor_type="user", actor_id=int(actor_id or 0),
             target=str(int(user_id)), detail="解除禁言")
    return {"user": dict(updated) if updated else None, "mute": mute_info(updated),
            "msg": "已解除禁言"}



def _stop_user_activity(user_id: int) -> dict[str, Any]:
    """封禁即时联动：停止运行中任务 + 清期望状态 + 广播账号事件。"""
    stopped = False
    try:
        from . import app as app_module

        tasks = app_module.current_tasks()
        if tasks is not None:
            result = tasks.stop(int(user_id), wait=2.0)
            stopped = bool((result or {}).get("stopped"))
    except Exception:  # noqa: BLE001 - 任务停止失败不阻断封禁落库
        stopped = False
    try:
        from . import desired_state

        desired_state.clear(int(user_id))
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import events

        events.publish(int(user_id), {"type": "account", "action": "banned", "source": "admin"})
    except Exception:  # noqa: BLE001
        pass
    # Gate 14B：封禁后立即推送聊天未读清零并断开该用户聊天 WebSocket
    try:
        from . import chat as _chat

        _chat.sync_user_unread(int(user_id))
        hub = getattr(__import__("sfa_web.routes.chat", fromlist=["hub"]), "hub", None)
        if hub is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(hub.disconnect_user(int(user_id), reason="banned"))
            except RuntimeError:
                pass
    except Exception:  # noqa: BLE001
        pass
    return {"task_stopped": stopped}


def ban_user(user_id: int, *, days: int, reason: str, actor_id: int = 0,
             now: int | None = None) -> dict[str, Any]:
    """封禁用户：校验非管理员 / 时长白名单 / 原因必填，落库并即时停止任务。"""
    uid = int(user_id)
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    if not row:
        raise ValueError("用户不存在")
    if str(row.get("role") or "") == "admin":
        if int(row.get("is_initial_admin") or 0) == 1:
            raise AdminProtectionError("初始管理员不可被封禁")
        raise AdminProtectionError("禁止封禁管理员账号")
    try:
        duration = int(days)
    except (TypeError, ValueError) as exc:
        raise ValueError("封禁时长不合法") from exc
    if duration not in BAN_DURATIONS:
        raise ValueError("封禁时长仅支持 1 天 / 3 天 / 30 天 / 永久")
    text = str(reason or "").strip()
    if not text:
        raise ValueError("请填写封禁原因")
    if len(text) > 200:
        raise ValueError("封禁原因最长 200 字")
    stamp = _now(now)
    until = PERMANENT if duration == 0 else stamp + duration * 86400
    db.ex(
        "UPDATE users SET banned_until = ?, ban_reason = ?, banned_at = ?, banned_by = ?"
        " WHERE id = ?",
        (until, text, stamp, int(actor_id or 0), uid),
    )
    db.ex(
        "INSERT INTO ban_logs(user_id, action, reason, days, banned_until, actor_id, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (uid, "ban", text, duration, until, int(actor_id or 0), stamp),
    )
    linked = _stop_user_activity(uid)
    db.audit("user.ban", actor_type="user", actor_id=int(actor_id or 0), target=str(uid),
             detail=f"days={duration} until={until} reason={text[:80]}")
    updated = db.q1("SELECT * FROM users WHERE id = ?", (uid,)) or row
    return {"user": updated, "ban": ban_info(updated, now=stamp), **linked}


def unban_user(user_id: int, *, actor_id: int = 0, reason: str = "",
               now: int | None = None) -> dict[str, Any]:
    """管理员手动启封：清空封禁字段并写 unban 审计。"""
    uid = int(user_id)
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    if not row:
        raise ValueError("用户不存在")
    was_banned = is_banned(row, now=now)
    stamp = _now(now)
    db.ex(
        "UPDATE users SET banned_until = 0, ban_reason = '', banned_at = 0, banned_by = 0"
        " WHERE id = ?", (uid,),
    )
    if was_banned:
        db.ex(
            "INSERT INTO ban_logs(user_id, action, reason, days, banned_until, actor_id, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (uid, "unban", str(reason or "管理员手动启封")[:200], 0, 0, int(actor_id or 0), stamp),
        )
        db.audit("user.unban", actor_type="user", actor_id=int(actor_id or 0), target=str(uid))
    updated = db.q1("SELECT * FROM users WHERE id = ?", (uid,)) or row
    return {"user": updated, "unbanned": was_banned}


def history(user_id: int, limit: int = 30) -> list[dict[str, Any]]:
    """封禁 / 启封历史记录（最新在前）。"""
    rows = db.q(
        "SELECT l.*, u.email AS actor_email FROM ban_logs l"
        " LEFT JOIN users u ON u.id = l.actor_id"
        " WHERE l.user_id = ? ORDER BY l.id DESC LIMIT ?",
        (int(user_id), max(1, min(100, int(limit)))),
    )
    labels = {"ban": "封禁", "unban": "启封", "auto_unban": "自动解封"}
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        action = str(item.get("action") or "")
        item["action_label"] = labels.get(action, action)
        out.append(item)
    return out


# ---------------------------------------------------------------- 后台到期解封巡检（Gate 14A）

_expiry_started = False
_expiry_lock = threading.Lock()


def _expiry_loop() -> None:
    import time

    while True:
        time.sleep(60)
        try:
            expire_due()
        except Exception:  # noqa: BLE001 - 巡检失败下轮再试
            pass


def maybe_start_expiry_from_env() -> bool:
    """启动后台到期解封巡检线程（60 秒一轮）；pytest 环境默认不启动避免跨用例串扰。"""
    global _expiry_started
    if os.environ.get("SFA_UNBAN_LOOP", "1") == "0":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    with _expiry_lock:
        if _expiry_started:
            return False
        _expiry_started = True
    threading.Thread(target=_expiry_loop, name="sfa-unban", daemon=True).start()
    return True


# ---------------------------------------------------------------- Gate 14D：彻底删除用户

def delete_user(user_id: int, *, actor_id: int = 0, now: int | None = None) -> dict[str, Any]:
    """管理员彻底删除普通用户及其全部关联数据（事务内级联清理）。

    - 禁止删除管理员账号（含管理员自身）；
    - 删除前先停止运行中的种植任务、清期望状态、断开聊天 WS 与会话；
    - 清理 users / devices（含心跳、配置、事件）/ tickets / user_settings / farm_desired_state /
      task_duration / notify_queue / ban_logs / chat_read_state / chat_messages（该用户发送的）/
      invite_uses / invite_codes（专属码删除、他人用其码的记录回滚占用、其创建的管理码解除归属）/
      verify_codes / sign_requests / app_settings 中的心跳键 / kicked_tokens；
    - 删除后该邮箱等同从未注册，无法登录；旧 Cookie 因用户行不存在立即失效。
    """
    uid = int(user_id)
    row = db.q1("SELECT * FROM users WHERE id = ?", (uid,))
    if not row:
        raise ValueError("用户不存在")
    if str(row.get("role") or "") == "admin":
        if int(row.get("is_initial_admin") or 0) == 1:
            raise AdminProtectionError("初始管理员不可被删除")
        if int(actor_id or 0) == uid:
            raise AdminProtectionError("禁止删除管理员自身")
        actor = db.q1("SELECT * FROM users WHERE id = ?", (int(actor_id or 0),))
        if not (actor and str(actor.get("role") or "") == "admin"
                and int(actor.get("is_initial_admin") or 0) == 1):
            raise AdminProtectionError("仅初始管理员可删除已授权的管理员账号")
    moment = _now(now)
    linked = _stop_user_activity(uid)
    email = str(row.get("email") or "").lower()
    counts: dict[str, int] = {}
    with db.tx() as conn:
        # 设备：收集设备 ID 与令牌哈希，级联清理设备相关表
        devices = conn.execute(
            "SELECT id, token_hash, tunnel_token_hash FROM devices WHERE user_id = ?", (uid,),
        ).fetchall()
        device_ids = [int(d["id"]) for d in devices]
        token_hashes: list[str] = []
        for d in devices:
            for key in ("token_hash", "tunnel_token_hash"):
                value = str(d[key] or "")
                if value:
                    token_hashes.append(value)
        if device_ids:
            marks = ",".join("?" for _ in device_ids)
            for table in ("heartbeats", "device_config", "config_events"):
                cur = conn.execute(f"DELETE FROM {table} WHERE device_id IN ({marks})", tuple(device_ids))
                counts[table] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            for did in device_ids:
                for key in (f"hb_seen_{did}", f"frp_login_{did}"):
                    conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))
        cur = conn.execute("DELETE FROM devices WHERE user_id = ?", (uid,))
        counts["devices"] = max(0, cur.rowcount or 0)
        for token_hash in token_hashes:
            conn.execute(
                "INSERT INTO kicked_tokens(token_hash, reason, created_at) VALUES (?,?,?)"
                " ON CONFLICT(token_hash) DO UPDATE SET reason = excluded.reason,"
                " created_at = excluded.created_at",
                (token_hash, "DELETED", moment),
            )
        # 聊天：删除该用户发送的消息与其读状态（他人读状态保留，房间消息中 sender 显示兜底）
        cur = conn.execute("DELETE FROM chat_messages WHERE sender_id = ?", (uid,))
        counts["chat_messages"] = max(0, cur.rowcount or 0)
        conn.execute("DELETE FROM chat_read_state WHERE user_id = ?", (uid,))
        conn.execute("DELETE FROM chat_read_state WHERE room_key = ?", (dm_room_key(uid),))
        # 邀请码：删除其专属码；他人用其码注册的记录回滚占用；其创建的管理码解除归属
        cur = conn.execute("DELETE FROM invite_codes WHERE owner_user_id = ?", (uid,))
        counts["invite_codes_owner"] = max(0, cur.rowcount or 0)
        conn.execute(
            "UPDATE invite_codes SET created_by = 0 WHERE created_by = ?", (uid,),
        )
        used_rows = conn.execute(
            "SELECT id, used_count FROM invite_codes WHERE used_by_user_id = ?", (uid,),
        ).fetchall()
        for ur in used_rows:
            new_count = max(0, int(ur["used_count"] or 0) - 1)
            conn.execute(
                "UPDATE invite_codes SET used_by_user_id = 0, used_at = 0, used_count = ? WHERE id = ?",
                (new_count, int(ur["id"])),
            )
        counts["invite_codes_used"] = len(used_rows)
        conn.execute("DELETE FROM invite_uses WHERE user_id = ?", (uid,))
        # 其余按 user_id 关联的表
        for table in ("tickets", "user_settings", "farm_desired_state", "task_duration",
                      "notify_queue", "ban_logs", "sign_requests"):
            cur = conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (uid,))
            counts[table] = max(0, cur.rowcount or 0)
        if email:
            conn.execute("DELETE FROM verify_codes WHERE email = ?", (email,))
        cur = conn.execute("DELETE FROM users WHERE id = ?", (uid,))
        counts["users"] = max(0, cur.rowcount or 0)
    db.audit("user.delete", actor_type="user", actor_id=int(actor_id or 0),
             target=email or str(uid), detail=f"uid={uid} devices={counts.get('devices', 0)}")
    return {"deleted": True, "user_id": uid, "email": email, "counts": counts, **linked}


def dm_room_key(user_id: int) -> str:
    """Gate 14D：删除用户时清理其私聊房间的读状态（避免模块循环依赖，内联构造 room_key）。"""
    return f"dm:{int(user_id)}"
