"""登录后的页面：连接、应用功能配置、下载。

页面只负责渲染与表单落库，执行在 `adapter/runner.py`；任务状态与日志一律走
`/api/v1/*`，保证 Web 与安卓端看到的是同一份数据。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, db, features, qr, store, tunnel, ui
from . import deps
from .links import apk_info

router = APIRouter(prefix="/app")


# 容器默认 UTC，直接 fromtimestamp 会比北京时间慢 8 小时。
# 统一用固定偏移而不是 zoneinfo：避免镜像缺 tzdata 时抛 ZoneInfoNotFoundError。
_CST = timezone(timedelta(hours=8))


def _fmt_ts(value) -> str:
    """把 Unix 秒格式化成北京时间（UTC+8）；0/空值显示"尚无"。"""
    try:
        stamp = int(value or 0)
    except (TypeError, ValueError):
        return "尚无"
    if stamp <= 0:
        return "尚无"
    return datetime.fromtimestamp(stamp, _CST).strftime("%Y-%m-%d %H:%M:%S")


def _guard(request: Request):
    """统一前置检查：登录 + 免责声明版本。"""
    user = deps.current_user(request)
    if not user:
        return None, RedirectResponse("/", status_code=303)
    if user["disclaimer_version"] != config.get().disclaimer_version:
        return None, RedirectResponse("/disclaimer", status_code=303)
    return user, None


@router.get("/connect")
async def connect(request: Request):
    user, redirect = _guard(request)
    if redirect:
        return redirect

    device = tunnel.device_for(user["id"]) or tunnel.allocate_port(user["id"])
    ticket = tunnel.issue_ticket(user["id"])
    return ui.render(
        request,
        "connect.html",
        user=user,
        device=device,
        ticket=ticket,
        status=tunnel.link_status(user["id"]),
        last_seen_text=_fmt_ts(
            ((tunnel.link_status(user["id"]) or {}).get("device") or {}).get("last_seen_at")
        ),
        qr_svg=qr.svg(ticket["payload"]),
        tunnel_mode=config.frp_auth_mode(),
        active="connect",
    )


@router.get("/onboarding")
async def onboarding_page(request: Request):
    """双通道新手向导：通道 A 星友助手（UDID 自动签发）+ 通道 B 备用 frp助手。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    helper_url = config.get().frp_helper_url
    return ui.render(
        request, "onboarding.html", user=user, active="onboarding",
        frp_helper_url=helper_url,
        frp_qr_svg=qr.svg(helper_url) if helper_url else "",
    )


@router.get("/farm")
async def farm_page(request: Request):
    """自动种植控制台。数据全部由 /api/v1/* 异步拉取，页面只负责骨架。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return ui.render(request, "farm.html", user=user, active="farm")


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


# ---------------------------------------------------------------- 识别与定位管理

@router.get("/recognition")
async def recognition_page(request: Request):
    """识别与定位管理：11 项共享模板、新设备体检、6 项页面基准与重识别。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return ui.render(request, "recognition.html", user=user, active="recognition")


@router.get("/logs")
async def logs_page(request: Request):
    """运行日志：实时日志流（东八区时间）+ 诊断图预览。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return ui.render(request, "logs.html", user=user, active="logs")


# 旧「设备与设置」页已废弃：统一收敛到「识别与定位管理」。
@router.get("/config")
async def config_page(request: Request):
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return RedirectResponse("/app/recognition", status_code=303)


@router.post("/config")
async def config_save(request: Request):
    deps.browser_guard(request)
    user = deps.require_user(request)
    form = await request.form()

    patch: dict[str, object] = {}
    for item in (*features.RUN_ITEMS, *features.NOTIFY_ITEMS):
        if item["type"] == "bool":
            patch[item["key"]] = str(form.get(item["key"], "")).lower() in {"on", "1", "true"}
        else:
            patch[item["key"]] = str(form.get(item["key"], "")).strip()

    try:
        store.save(user["id"], patch)
    except ValueError as exc:
        return RedirectResponse(f"/app/recognition?error={str(exc)}", status_code=303)
    db.audit("config.save", actor_type="user", actor_id=user["id"], detail="form")
    return RedirectResponse("/app/recognition?saved=1", status_code=303)


# ---------------------------------------------------------------- 下载

@router.get("/download")
async def download_page(request: Request):
    user, redirect = _guard(request)
    if redirect:
        return redirect

    links = store.short_links()
    app_url = f"{config.get().public_url}/d/app"
    info = apk_info()
    ticket = tunnel.issue_ticket(user["id"])
    return ui.render(
        request,
        "download.html",
        user=user,
        ticket=ticket,
        qr_app=qr.svg(app_url),
        qr_conf=qr.svg(ticket["payload"]),
        app_ready=bool(links["app"]) or info["ready"],
        app_local=info["ready"],
        app_size_mb=round(info["size"] / 1048576, 1),
        active="download",
    )