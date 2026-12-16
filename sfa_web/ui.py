"""模板渲染入口：统一注入站点名、当前用户与免责声明版本。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from . import config

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def render(request: Request, name: str, *, status_code: int = 200, **context: Any) -> HTMLResponse:
    cfg = config.get()
    payload = {
        "request": request,
        "app_name": cfg.app_name,
        "disclaimer_version": cfg.disclaimer_version,
        "public_url": cfg.public_url,
    }
    # 全局注入隧道在线状态：所有页面顶栏与各页看板读同一个值，
    # 彻底消除「/app/connect 说在线、/app/farm 说离线」的分裂。
    payload.setdefault("tunnel_online", _tunnel_online(request))
    payload.update(context)
    return templates.TemplateResponse(request, name, payload, status_code=status_code)


def _tunnel_online(request: Request) -> bool:
    """唯一真相源：tunnel.link_status() 内部的 online(remote_port) 探测。"""
    try:
        from . import deps, tunnel
        user = deps.current_user(request)
        if not user:
            return False
        return bool(tunnel.link_status(user["id"]).get("online"))
    except Exception:  # noqa: BLE001 - 渲染不能因探测失败而崩
        return False