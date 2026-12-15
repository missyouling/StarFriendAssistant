"""登录后的页面：连接（专属配置二维码）。

M1 只交付连接页。配置页与下载页在 M2 追加，路由前缀保持一致：`/app/...`。
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, db, qr, tunnel, ui
from . import deps

router = APIRouter(prefix="/app")


@router.get("/connect")
async def connect(request: Request):
    user = deps.current_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    if user["disclaimer_version"] != config.get().disclaimer_version:
        return RedirectResponse("/disclaimer", status_code=303)

    device = tunnel.device_for(user["id"]) or tunnel.allocate_port(user["id"])
    ticket = tunnel.issue_ticket(user["id"])
    return ui.render(
        request,
        "connect.html",
        user=user,
        device=device,
        ticket=ticket,
        status=tunnel.link_status(user["id"]),
        qr_svg=qr.svg(ticket["payload"]),
        tunnel_mode=config.frp_auth_mode(),
    )


@router.post("/reconnect")
async def reconnect(request: Request):
    deps.browser_guard(request)
    user = deps.require_user(request)
    tunnel.revoke_device(user["id"])
    tunnel.allocate_port(user["id"])
    return RedirectResponse("/app/connect", status_code=303)


@router.get("/status")
async def status(request: Request):
    user = deps.require_user(request)
    payload = tunnel.link_status(user["id"])
    payload["server_time"] = db.now()
    return payload