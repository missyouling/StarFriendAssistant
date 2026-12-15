"""机器接口 `/api/v1/*`：浏览器与安卓 App 共用，响应统一 `{ok, msg, ...}`。

鉴权二选一：浏览器带签名 Cookie，App 带 `Authorization: Bearer <device_token>`。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import codes, config, db, mailer, security, tunnel
from . import deps

router = APIRouter(prefix="/api/v1")


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message}, status_code=status)


class EmailCodeIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    purpose: str = Field(default="register", pattern="^(register|login)$")


class ClaimIn(BaseModel):
    ticket: str = Field(min_length=8, max_length=128)


@router.post("/email-code")
async def email_code(request: Request, body: EmailCodeIn):
    ip = security.client_ip(request)
    try:
        codes.issue(body.email, body.purpose, ip=ip)
    except codes.CodeError as exc:
        return fail(str(exc), 429 if "频繁" in str(exc) else 400)
    return ok(ttl=config.get().code_ttl, cooldown=config.get().code_cooldown)


@router.post("/bind/claim")
async def bind_claim(request: Request, body: ClaimIn):
    ip = security.client_ip(request)
    if not security.limiter.allow("claim-ip", ip or "-", 30, 3600):
        return fail("尝试过于频繁，请稍后再试", 429)
    try:
        payload = tunnel.claim(body.ticket, ip=ip)
    except tunnel.TunnelError as exc:
        return fail(str(exc), 400)
    return ok(**payload)


@router.get("/link/status")
async def link_status(request: Request):
    user = deps.current_user(request)
    if user:
        payload = tunnel.link_status(user["id"])
    else:
        device = deps.require_device(request)
        tunnel.touch(device["id"])
        payload = tunnel.link_status(device["user_id"])
    payload["server_time"] = db.now()
    return ok(**payload)


@router.post("/link/ping")
async def link_ping(request: Request):
    device = deps.require_device(request)
    tunnel.touch(device["id"])
    return ok(server_time=db.now(), mail_ready=mailer.ready())


@router.get("/meta")
async def meta():
    """App 启动时核对服务端能力，避免把已停用的桌面端能力误发给用户。"""
    cfg = config.get()
    return ok(
        app_name=cfg.app_name,
        disclaimer_version=cfg.disclaimer_version,
        tunnel_mode=config.frp_auth_mode(),
        notify_channels=["email"],
        mail_ready=mailer.ready(),
    )