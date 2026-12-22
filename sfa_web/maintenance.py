"""Gate 13C：系统维护模式（后端状态机 + 拦截 + 隧道 / 任务处置）。

状态存放：`system_settings` 四个键（`maintenance_enabled` / `maintenance_resume_at` /
`maintenance_message` / `maintenance_exempt_admin_device`），沿用既有键值表，
不新增数据库结构迁移（SCHEMA_VERSION 保持 13）。

状态流转与权限边界：
  - 仅管理员可开启 / 关闭（`routes/settings.py` 的 `require_admin` 门禁）；
  - 开启：记录状态 → 立即失效非豁免设备在线存活信号（frps 插件随后拒绝
    Login / NewProxy / Ping / NewWorkConn，已建立隧道随之断开）→ 优雅停止
    非豁免用户运行中的种植任务（**保留 `farm_desired_state` 期望状态**）→ 异步群发维护通知；
  - 生效期间：管理员（且开启「豁免管理员本人设备」）可正常访问控制台所有页面与 API；
    普通用户访问 `/app/*` 统一 303 跳转 `/maintenance`，调用业务 API 统一 503
    `{error: "maintenance", message, resume_at}`，WebSocket 主动关闭并拒绝新连接；
  - 关闭：清除标记 → frps 插件恢复放行 → 隧道重连（NewProxy）与既有 reconciler 定时兜底
    按保留的 `farm_desired_state` 自动恢复种植任务。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db, desired_state, system_settings

DEFAULT_MESSAGE = "系统正在进行例行升级与维护，预计完成后自动恢复服务。"
_CST = timezone(timedelta(hours=8))

# 维护期间仍放行的路径（登录 / 管理员入口 / 维护页 / 手册 / 健康检查 / 静态资源 / frps 插件）
PUBLIC_PATHS = {
    "/", "/login", "/register", "/logout", "/admin", "/admin/login", "/admin/password/reset",
    "/disclaimer", "/disclaimer/ack", "/healthz", "/maintenance", "/manual", "/about",
    "/api/v1/email-code",
}
PUBLIC_PREFIXES = ("/static/", "/plugin/", "/internal/", "/api/v1/maintenance/", "/manual")


# ---------------------------------------------------------------- 时间换算


def resume_ts(text: Any) -> int:
    """把 `YYYY-MM-DDTHH:MM`（北京时间）换算为 Unix 秒；空 / 非法返回 0。"""
    raw = "" if text is None else str(text).strip()
    if not raw:
        return 0
    try:
        canonical = system_settings.normalize_resume_at(raw)
        if not canonical:
            return 0
        moment = datetime.strptime(canonical, "%Y-%m-%dT%H:%M").replace(tzinfo=_CST)
        return int(moment.timestamp())
    except (TypeError, ValueError):
        return 0


def fmt_resume(text: Any) -> str:
    """展示用预计恢复时间：`2026-12-22 02:00`；未设置返回空串。"""
    raw = "" if text is None else str(text).strip()
    if not raw:
        return ""
    try:
        canonical = system_settings.normalize_resume_at(raw)
        return canonical.replace("T", " ") if canonical else ""
    except (TypeError, ValueError):
        return ""


# ---------------------------------------------------------------- 状态读取


def is_enabled() -> bool:
    try:
        return bool(system_settings.get("maintenance_enabled", False))
    except Exception:  # noqa: BLE001 - 配置读取失败按未开启处理
        return False


def admin_exempt_flag() -> bool:
    """「豁免管理员本人设备」开关（默认 True）。"""
    try:
        return bool(system_settings.get("maintenance_exempt_admin_device", True))
    except Exception:  # noqa: BLE001
        return True


def state() -> dict[str, Any]:
    """当前维护状态：enabled / message / resume_at / resume_ts / resume_text / exempt_admin_device。"""
    eff: dict[str, Any] = {}
    try:
        eff = system_settings.effective()
    except Exception:  # noqa: BLE001
        eff = {}
    enabled = bool(eff.get("maintenance_enabled", False))
    resume_at = ""
    try:
        resume_at = system_settings.normalize_resume_at(eff.get("maintenance_resume_at") or "")
    except (TypeError, ValueError):
        resume_at = ""
    message = str(eff.get("maintenance_message") or "").strip() or DEFAULT_MESSAGE
    return {
        "enabled": enabled,
        "message": message,
        "resume_at": resume_at,
        "resume_ts": resume_ts(resume_at),
        "resume_text": fmt_resume(resume_at),
        "exempt_admin_device": bool(eff.get("maintenance_exempt_admin_device", True)),
    }


# ---------------------------------------------------------------- 身份与豁免


def exempt(user_id: int) -> bool:
    """该用户是否豁免维护拦截（管理员 + 豁免开关开启）。与是否处于维护无关。"""
    if not admin_exempt_flag():
        return False
    try:
        row = db.q1("SELECT role FROM users WHERE id = ?", (int(user_id),))
    except Exception:  # noqa: BLE001
        return False
    return bool(row and str(row.get("role") or "") == "admin")


def blocked_user_id(user_id: int) -> bool:
    return is_enabled() and not exempt(int(user_id))


def blocked_user(user: dict[str, Any] | None) -> bool:
    if not user or not is_enabled():
        return False
    return not (str(user.get("role") or "") == "admin" and admin_exempt_flag())


def blocked_device(device: dict[str, Any] | None) -> bool:
    if not device or not is_enabled():
        return False
    try:
        return blocked_user_id(int(device.get("user_id") or 0))
    except (TypeError, ValueError):
        return False


def path_allowed(path: str) -> bool:
    """维护期间仍放行的请求路径。"""
    p = str(path or "/")
    if p in PUBLIC_PATHS:
        return True
    return p.startswith(PUBLIC_PREFIXES)


def request_identity(request: Any) -> dict[str, Any] | None:
    """解析请求身份（Cookie 会话优先，其次设备 Bearer）；未登录 / 会话失效返回 None。"""
    from . import moderation, security, tunnel

    try:
        data = security.read_session(request.cookies.get("sfa_session"))
    except Exception:  # noqa: BLE001
        data = None
    if data:
        try:
            row = db.q1("SELECT * FROM users WHERE id = ?", (data.get("uid"),))
        except Exception:  # noqa: BLE001
            row = None
        if row and row["status"] == "active" and row["session_ver"] == data.get("ver"):
            fresh = moderation.refresh(row) or row
            return {
                "user_id": int(row["id"]),
                "role": str(row["role"] or ""),
                "banned": bool(moderation.is_banned(fresh)),
            }
    try:
        token = security.bearer_token(request)
    except Exception:  # noqa: BLE001
        token = ""
    if token:
        device = tunnel.device_by_token(token)
        if device:
            owner = db.q1("SELECT * FROM users WHERE id = ?", (int(device["user_id"]),))
            if owner and owner["status"] == "active":
                fresh = moderation.refresh(owner) or owner
                return {
                    "user_id": int(owner["id"]),
                    "role": str(owner["role"] or ""),
                    "banned": bool(moderation.is_banned(fresh)),
                }
    return None


def blocked_identity(ident: dict[str, Any] | None) -> bool:
    """普通用户（未封禁）在维护期间被拦截；管理员豁免；封禁用户交给封禁流程。"""
    if not ident or not is_enabled():
        return False
    if bool(ident.get("banned")):
        return False
    return not (str(ident.get("role") or "") == "admin" and admin_exempt_flag())


# ---------------------------------------------------------------- 开启 / 关闭


def kick_tunnels() -> dict[str, int]:
    """失效非豁免设备的在线存活信号：立即显示离线，frps 插件随后拒绝其重连与心跳。"""
    kicked = 0
    try:
        rows = db.q("SELECT id, user_id FROM devices WHERE revoked_at = 0")
    except Exception:  # noqa: BLE001
        rows = []
    for row in rows:
        try:
            if exempt(int(row["user_id"])):
                continue
            db.set_setting(f"hb_seen_{int(row['id'])}", "0")
            db.set_setting(f"frp_login_{int(row['id'])}", "0")
            kicked += 1
        except Exception:  # noqa: BLE001
            continue
    return {"devices": kicked}


def suspend_tasks(tasks: Any = None) -> list[int]:
    """优雅暂停非豁免用户的运行中种植任务；绝不改写 `farm_desired_state`。"""
    manager = tasks
    if manager is None:
        try:
            from . import app as app_module

            manager = app_module.current_tasks()
        except Exception:  # noqa: BLE001
            manager = None
    stopped: list[int] = []
    if manager is None:
        return stopped
    try:
        pending = desired_state.list_running()
    except Exception:  # noqa: BLE001
        pending = []
    for user_id in pending:
        try:
            if exempt(int(user_id)):
                continue
        except Exception:  # noqa: BLE001
            continue
        try:
            try:
                manager.stop(int(user_id), wait=1.0)
            except TypeError:
                manager.stop(int(user_id))
            stopped.append(int(user_id))
        except Exception:  # noqa: BLE001 - 单个任务停止失败不影响其余账号
            continue
    return stopped


def enable(actor_id: int = 0, *, resume_at: str = "", message: str = "",
           exempt_admin_device: bool | None = None, notify: bool = True,
           tasks: Any = None) -> dict[str, Any]:
    """开启维护模式：落库 → 断隧道 → 优雅暂停任务（保留期望状态）→ 异步批量通知。"""
    payload: dict[str, Any] = {
        "maintenance_enabled": True,
        "maintenance_resume_at": system_settings.normalize_resume_at(resume_at),
        "maintenance_message": str(message or "").strip()[:300],
    }
    if exempt_admin_device is not None:
        payload["maintenance_exempt_admin_device"] = bool(exempt_admin_device)
    system_settings.update(payload, actor_id=int(actor_id or 0), source="admin")
    db.audit("maintenance.start", actor_type="user", actor_id=int(actor_id or 0),
             detail=f"resume_at={payload['maintenance_resume_at']}")
    kicked = kick_tunnels()
    stopped = suspend_tasks(tasks)
    if notify:
        try:
            from . import notifier

            notifier.queue_maintenance_broadcast(
                "start", resume_at=payload["maintenance_resume_at"],
                message=payload["maintenance_message"])
        except Exception:  # noqa: BLE001 - 通知失败不影响维护状态切换
            pass
    snapshot = state()
    snapshot["kicked_devices"] = kicked["devices"]
    snapshot["stopped_tasks"] = stopped
    return snapshot


def disable(actor_id: int = 0, *, notify: bool = True) -> dict[str, Any]:
    """关闭维护模式：放行隧道接入；种植任务交由既有 reconciler 按期望状态恢复。"""
    system_settings.update({"maintenance_enabled": False}, actor_id=int(actor_id or 0),
                           source="admin")
    db.audit("maintenance.stop", actor_type="user", actor_id=int(actor_id or 0), detail="resumed")
    if notify:
        try:
            from . import notifier

            notifier.queue_maintenance_broadcast("resume")
        except Exception:  # noqa: BLE001
            pass
    return state()


def now() -> int:
    return int(time.time())
