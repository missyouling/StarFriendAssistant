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
    payload.update(context)
    return templates.TemplateResponse(request, name, payload, status_code=status_code)