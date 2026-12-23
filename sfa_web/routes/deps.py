"""路由公共件：会话读取、登录态依赖、模板渲染入口。"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, Response

from .. import config, db, security

SESSION_COOKIE = "sfa_session"


def _raw_user(request: Request) -> dict[str, Any] | None:
    """会话校验通过但可能处于封禁态的用户行（供封禁拦截页读取原因/到期时间）。"""
    data = security.read_session(request.cookies.get(SESSION_COOKIE))
    if not data:
        return None
    user = db.q1("SELECT * FROM users WHERE id = ?", (data.get("uid"),))
    if not user or user["status"] != "active" or user["session_ver"] != data.get("ver"):
        return None
    return user


def current_user(request: Request) -> dict[str, Any] | None:
    """正常登录用户；被封禁账号（含到期自动解封判定后仍封禁）返回 None。"""
    from .. import moderation

    user = _raw_user(request)
    if not user:
        return None
    user = moderation.refresh(user)
    if not user or moderation.is_banned(user):
        return None
    return user


def banned_user(request: Request) -> dict[str, Any] | None:
    """当前会话若命中封禁则返回用户行（封禁页 / 403 提示使用）。"""
    from .. import moderation

    user = _raw_user(request)
    if not user:
        return None
    user = moderation.refresh(user)
    if user and moderation.is_banned(user):
        return user
    return None


def _banned_exception(user: dict[str, Any]) -> HTTPException:
    from .. import moderation

    info = moderation.ban_info(user)
    return HTTPException(
        status_code=403,
        detail={"code": "BANNED", "msg": "账号已被封禁",
                "ban": info},
    )


def require_user(request: Request) -> dict[str, Any]:
    """API 专用：未登录返回 401；被封禁返回 403（code=BANNED），不跳转。"""
    banned = banned_user(request)
    if banned:
        raise _banned_exception(banned)
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录或会话已失效")
    return user


def require_admin(request: Request) -> dict[str, Any]:
    user = require_user(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def current_device(request: Request) -> dict[str, Any] | None:
    from .. import tunnel

    token = security.bearer_token(request)
    return tunnel.device_by_token(token) if token else None


def token_revoke_reason(request: Request) -> str:
    """设备令牌在 kicked_tokens 中的吊销原因（KICKED_OUT / REVOKED / ''）。"""
    token = security.bearer_token(request)
    if not token:
        return ""
    row = db.q1(
        "SELECT reason FROM kicked_tokens WHERE token_hash = ?",
        (security.digest(token),),
    )
    return str((row or {}).get("reason") or "")


def kicked_out(request: Request) -> bool:
    """设备令牌是否因「被其他设备顶号」而失效（Gate 7B）。"""
    return token_revoke_reason(request) == "KICKED_OUT"


def _device_auth_error(request: Request) -> HTTPException:
    """Gate 10D / 16C：把设备令牌失效细分为 KICKED_OUT / TOKEN_REVOKED，并附带明确 reason。

    reason 语义：channel_switched（被新绑定顶号 / 切通道）、device_unbound（主动解绑）、
    token_expired（未知或已失效令牌），供 App 精准区分「旧请求」与「当前凭证确实失效」。
    """
    reason = token_revoke_reason(request)
    if reason == "KICKED_OUT":
        return HTTPException(
            status_code=401,
            detail={"code": "KICKED_OUT", "reason": "channel_switched",
                    "msg": "您的账号已在其他设备重新绑定，当前连接已退出"},
        )
    if reason == "REVOKED":
        return HTTPException(
            status_code=401,
            detail={"code": "TOKEN_REVOKED", "reason": "device_unbound",
                    "msg": "设备已解绑或已切换至其他通道，请重新扫码绑定"},
        )
    return HTTPException(
        status_code=401,
        detail={"code": "TOKEN_INVALID", "reason": "token_expired",
                "msg": "设备令牌无效或已失效，请重新扫码绑定"},
    )


def require_device(request: Request) -> dict[str, Any]:
    device = current_device(request)
    if not device:
        raise _device_auth_error(request)
    # Gate 14A：被封禁账号的设备令牌同样 403（封禁即时生效，手机端不再续跑任务）
    from .. import moderation

    owner = db.q1("SELECT * FROM users WHERE id = ?", (device["user_id"],))
    if owner:
        owner = moderation.refresh(owner)
        if owner and moderation.is_banned(owner):
            raise _banned_exception(owner)
    return device


def actor_user(request: Request) -> dict[str, Any]:
    """Cookie 或 Bearer 二选一，解析成同一个用户。

    Web 页面走 Cookie，安卓 App 走设备令牌。两条路径最终都落到 `users` 表的一行，
    所以下游 handler 只需要关心 user，不需要关心调用方是谁。
    Gate 14A：被封禁账号一律 403（code=BANNED），封禁即时生效、后台不再跑任务。
    """
    from .. import moderation

    banned = banned_user(request)
    if banned:
        raise _banned_exception(banned)
    user = current_user(request)
    if user:
        return user
    device = current_device(request)
    if device:
        owner = db.q1("SELECT * FROM users WHERE id = ?", (device["user_id"],))
        if owner:
            owner = moderation.refresh(owner)
        if owner and owner["status"] == "active":
            if moderation.is_banned(owner):
                raise _banned_exception(owner)
            return owner
    raise _device_auth_error(request)


def set_session(response: Response, user: dict[str, Any]) -> None:
    cfg = config.get()
    response.set_cookie(
        SESSION_COOKIE,
        security.issue_session(user["id"], user["session_ver"]),
        max_age=cfg.session_max_age,
        httponly=True,
        secure=cfg.cookie_secure,
        samesite="lax",
        path="/",
    )


def drop_session(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")


def browser_guard(request: Request) -> None:
    """写操作的同源校验，失败抛 403。"""
    if not security.origin_ok(request):
        raise HTTPException(status_code=403, detail="请求来源不被允许")