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
    return user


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
        raise ValueError("禁止封禁管理员账号")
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
