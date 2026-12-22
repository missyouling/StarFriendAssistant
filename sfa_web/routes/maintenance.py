"""Gate 13C：独立维护页 / 维护状态接口 / 公开图解使用手册。

  GET /maintenance                 独立维护页（免登录可达；未开启维护时回到首页）
  GET /api/v1/maintenance/status    维护状态（公开只读：enabled / message / resume_at / resume_ts）
  GET /manual                      公开双栏图解手册（免登录 200，无敏感信息）
  GET /about                       Gate 14H：Apple 风公开项目介绍页（免登录 200）
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import maintenance, moderation, ui
from . import deps

router = APIRouter()


@router.get("/maintenance")
async def maintenance_page(request: Request):
    """独立维护页：柔和星轨动效 + 维护说明 + 预计恢复倒计时（无侧栏 / 无业务模块）。"""
    banned = deps.banned_user(request)
    if banned:
        return ui.render(request, "banned.html", user=banned,
                         ban=moderation.ban_info(banned), status_code=403)
    user = deps.current_user(request)
    state = maintenance.state()
    if not state["enabled"]:
        return RedirectResponse("/app" if user else "/", status_code=303)
    return ui.render(
        request, "maintenance.html", user=user,
        maint=state,
        resume_text=state.get("resume_text") or "",
        resume_ts=int(state.get("resume_ts") or 0),
        page_title="系统维护",
    )


@router.get("/api/v1/maintenance/status")
async def maintenance_status():
    """维护状态公开只读接口（维护页刷新 / 管理员横幅轮询使用）。"""
    state = maintenance.state()
    return JSONResponse({"ok": True, **state, "server_now": int(time.time())})


@router.get("/manual")
async def manual_page(request: Request):
    """公开双栏图解使用手册（免登录 200；登录态走控制台外壳）。"""
    user = deps.current_user(request)
    return ui.render(request, "manual.html", user=user, page_title="使用手册")


@router.get("/about")
async def about_page(request: Request):
    """Gate 14H：Apple 风公开项目介绍页（免登录 200，维护模式期间同样放行）。"""
    user = deps.current_user(request)
    return ui.render(request, "about.html", user=user, page_title="项目介绍")
