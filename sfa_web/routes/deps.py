"""路由公共件：会话读取、登录态依赖、模板渲染入口。"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, Response

from .. import config, db, security

SESSION_COOKIE = "sfa_session"


def current_user(request: Request) -> dict[str, Any] | None:
    data = security.read_session(request.cookies.get(SESSION_COOKIE))
    if not data:
        return None
    user = db.q1("SELECT * FROM users WHERE id = ?", (data.get("uid"),))
    if not user or user["status"] != "active" or user["session_ver"] != data.get("ver"):
        return None
    return user


def require_user(request: Request) -> dict[str, Any]:
    """API 专用：未登录返回 401，不跳转。"""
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


def require_device(request: Request) -> dict[str, Any]:
    device = current_device(request)
    if not device:
        raise HTTPException(status_code=401, detail="设备令牌无效或已吊销")
    return device


def actor_user(request: Request) -> dict[str, Any]:
    """Cookie 或 Bearer 二选一，解析成同一个用户。

    Web 页面走 Cookie，安卓 App 走设备令牌。两条路径最终都落到 `users` 表的一行，
    所以下游 handler 只需要关心 user，不需要关心调用方是谁。
    """
    user = current_user(request)
    if user:
        return user
    device = current_device(request)
    if device:
        owner = db.q1("SELECT * FROM users WHERE id = ?", (device["user_id"],))
        if owner and owner["status"] == "active":
            return owner
    raise HTTPException(status_code=401, detail="未登录或设备令牌无效")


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