"""登录后的页面：连接向导、服务状态、自动种植、好友采集/添加、运行日志与下载。

页面只负责渲染与表单落库，执行在 `adapter/runner.py`；任务状态与日志一律走
`/api/v1/*`，保证 Web 与 App 看到的是同一份数据。

Gate 8B 导航与分流：
  - `/app` 是登录后的统一入口：未完成绑定 → `/app/onboarding`（连接向导）；
    已完成绑定 → `/app/status`（服务状态默认主页）。
  - `/app/connect` 保留兼容，一律指向 `/app/status`。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import (
    admin,
    channels,
    config,
    db,
    features,
    maintenance,
    moderation,
    qr,
    security,
    store,
    tunnel,
    ui,
    user_settings,
)
from . import deps
from .links import apk_info

logger = logging.getLogger(__name__)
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
    """统一前置检查：登录 + 封禁拦截（独立动态星空页）+ 免责声明版本。"""
    banned = deps.banned_user(request)
    if banned:
        return None, ui.render(request, "banned.html", user=banned,
                               ban=moderation.ban_info(banned), status_code=403)
    user = deps.current_user(request)
    if not user:
        return None, RedirectResponse("/", status_code=303)
    if user["disclaimer_version"] != config.get().disclaimer_version:
        return None, RedirectResponse("/disclaimer", status_code=303)
    # Gate 13C：维护模式拦截普通用户（管理员豁免）；中间件已统一拦截，这里做双保险
    if maintenance.blocked_user(user):
        return None, RedirectResponse("/maintenance", status_code=303)
    return user, None


def _home_target(user_id: int) -> str:
    """登录后的默认落地页：未绑定先去连接向导，已绑定进服务状态。"""
    return "/app/status" if tunnel.is_bound(user_id) else "/app/onboarding"


@router.get("")
@router.get("/")
async def home(request: Request):
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return RedirectResponse(_home_target(user["id"]), status_code=303)


@router.get("/connect")
async def connect_legacy(request: Request):
    """旧「连接与隧道」入口：登录后一律指向新的服务状态默认主页。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return RedirectResponse("/app/status", status_code=303)


@router.get("/status")
async def status_page(request: Request):
    """服务状态默认主页：与鸿蒙 App 连接页同层级、同配色、同视觉语言。

    未绑定用户也必须可直达（200 + 扫码绑定二维码）：仅 `/app` 根入口做首次分流，
    这里绝不 303 回 `/app/onboarding`，否则会与向导页 A3 形成跳转死循环。
    """
    user, redirect = _guard(request)
    if redirect:
        return redirect

    # 全量防御：未绑定 / 设备为 None / 设备已吊销（含 KICKED_OUT）/ 字段为空时，
    # 状态页也绝不能 500，必须稳定 200 并渲染扫码绑定二维码。
    bound = False
    device: dict | None = None
    device_error = ""
    try:
        bound = bool(tunnel.is_bound(user["id"]))
        device = tunnel.device_for(user["id"])
        if not device:
            device = tunnel.allocate_port(user["id"])
    except tunnel.TunnelError as exc:
        device_error = str(exc) or "设备分配失败，请稍后重试"
        device = None
    except Exception:  # noqa: BLE001 - 状态页是登录默认主页，任何分配异常都降级提示
        logger.exception("status page device allocation failed user=%s", user["id"])
        device_error = "设备分配失败，请稍后重试"
        device = None

    link = tunnel.link_status(user["id"])
    status = link if isinstance(link, dict) else {}
    status["online"] = bool(status.get("online"))
    link_device = status.get("device") if isinstance(status.get("device"), dict) else {}
    device_row = device if isinstance(device, dict) else {}
    device_name = str(device_row.get("name") or "").strip() or "我的手机"
    device_port = device_row.get("remote_port")
    channel = channels.channel_of(user["id"])
    from .. import cf_monitor

    try:
        cf_enabled = bool(cf_monitor.configured())
    except Exception:  # noqa: BLE001 - 配置读取异常时按未启用处理，绝不阻断状态页
        cf_enabled = False
    try:
        personal_invite = admin.personal_invite(int(user["id"]))
    except Exception:  # noqa: BLE001 - 专属邀请码读取失败不影响状态页
        personal_invite = {"code": "", "status": "active", "status_label": "未使用"}
    return ui.render(
        request,
        "status.html",
        user=user,
        device=device_row,
        personal_invite=personal_invite,
        device_name=device_name,
        device_port=device_port,
        device_error=device_error,
        bound=bound,
        status=status,
        last_seen_text=_fmt_ts(link_device.get("last_seen_at")),
        tunnel_mode=config.frp_auth_mode(),
        channel=channel,
        channel_label=channels.channel_label_for_device(channel, device_row),
        parallel_limit=_parallel_limit(),
        cf_enabled=cf_enabled,
        active="status",
    )


def _parallel_limit() -> int:
    """Gate 9C：状态页「活动任务」分母默认值（系统设置并行上限，异常回落 20）。"""
    try:
        from .. import system_settings

        value = int(system_settings.get("max_parallel_tasks", 20) or 20)
        return max(1, min(50, value))
    except Exception:  # noqa: BLE001
        return 20


@router.get("/onboarding")
async def onboarding_page(request: Request):
    """连接向导（Gate 10C）：单主区 + 双通道切换；扫码绑定二维码迁入通道 A 步骤 3。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    helper_url = config.get().frp_helper_url
    bound = bool(tunnel.is_bound(user["id"]))
    device = tunnel.device_for(user["id"])
    channel = channels.channel_of(user["id"])
    quota = channels.app_quota()
    qr_svg = ""
    ticket_expires = 0
    if not bound:
        try:
            ticket = tunnel.issue_ticket(user["id"])
            qr_svg = qr.svg(str(ticket.get("payload") or ""))
            ticket_expires = int(ticket.get("expires_at") or 0)
        except Exception:  # noqa: BLE001 - 票据签发异常不阻断向导渲染
            qr_svg = ""
    # Gate 12A：通道 A 按 AGC 配置动态门禁 —— 管理员未配置 AGC（.env 与系统设置都没有）时
    # 通道 A 置为不可用（灰态不可选，标注「未配置 AGC 自动签发，请使用通道 B」），默认选中通道 B；
    # 管理员在系统设置保存 AGC 参数后通道 A 立即激活可用。
    from .. import agc_signing
    from .. import channels as _channels

    agc_configured = agc_signing.configured()
    # Gate 13B：账号被限定仅 FRP 通道时，通道 A 置灰并提示当前账号仅限 FRP 通道
    allowed_channel = _channels.allowed_channel_of(int(user["id"]))
    allowed_message = _channels.allowed_gate_message(allowed_channel)
    app_available = (agc_configured and quota["app_quota_left"] > 0
                     and allowed_channel != "frp")
    # Gate 14B：连接向导按邀请码通道精准裁剪显示
    #   frp  → 仅渲染通道 B；app → 仅渲染通道 A；any（含管理员）→ 双通道均显示
    show_channel_a = allowed_channel != "frp"
    show_channel_b = allowed_channel != "app"
    if allowed_channel == "frp":
        default_channel = "frp"
    elif allowed_channel == "app":
        default_channel = "app" if app_available else "app"
    else:
        default_channel = (
            channel if channel in {"app", "frp"} else "app"
        ) if app_available else "frp"
    # Gate 19A：Windows 单文件安装器元信息（只读；缺失时前端优雅提示改用 .zip）
    from .. import installer_release

    exe_meta = installer_release.exe_info()
    # Gate 11A：通道 A UDID 签发状态机门禁
    ready, udid_state, udid_message = agc_signing.download_ready(int(user["id"]))
    sign_row = db.q1(
        "SELECT udid, status, message FROM sign_requests WHERE user_id = ?"
        " ORDER BY id DESC LIMIT 1", (int(user["id"]),))
    return ui.render(
        request, "onboarding.html", user=user, active="onboarding",
        udid_ready=ready,
        udid_state=udid_state,
        udid_message=udid_message,
        udid_value=str((sign_row or {}).get("udid") or ""),
        agc_configured=agc_configured,
        app_available=app_available,
        installer_exe_available=bool(exe_meta.get("available")),
        installer_exe_size=int(exe_meta.get("size") or 0),
        installer_exe_sha256=str(exe_meta.get("sha256") or ""),
        frp_helper_url=helper_url,
        frp_qr_svg=qr.svg(helper_url) if helper_url else "",
        bound=bound,
        device_name=str((device or {}).get("name") or "我的手机"),
        channel=channel,
        channel_label=channels.channel_label(channel),
        default_channel=default_channel,
        allowed_channel=allowed_channel,
        allowed_message=allowed_message,
        show_channel_a=show_channel_a,
        show_channel_b=show_channel_b,
        qr_svg=qr_svg,
        ticket_expires=ticket_expires,
        app_quota_used=quota["app_quota_used"],
        app_quota_limit=quota["app_quota_limit"],
        app_quota_left=quota["app_quota_left"],
    )


@router.get("/farm")
async def farm_page(request: Request):
    """自动种植控制台。数据全部由 /api/v1/* 异步拉取，页面只负责骨架。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    from .. import avatar as _avatar

    return ui.render(request, "farm.html", user=user, active="farm",
                     me_avatar_seed=_avatar.seed_for(user))


@router.post("/reconnect")
async def reconnect(request: Request):
    deps.browser_guard(request)
    user = deps.require_user(request)
    tunnel.revoke_device(user["id"])
    tunnel.allocate_port(user["id"])
    return RedirectResponse("/app/status", status_code=303)


@router.post("/unbind")
async def unbind_from_onboarding(request: Request):
    """连接向导「解除绑定」：二次确认后吊销设备并回到向导未绑定态（重新展开二维码）。"""
    deps.browser_guard(request)
    user = deps.require_user(request)
    tunnel.revoke_device(user["id"])
    tunnel.allocate_port(user["id"])
    return RedirectResponse("/app/onboarding", status_code=303)


@router.post("/rebind")
async def rebind_from_onboarding(request: Request):
    """Gate 16C：已绑定状态下「重新扫码绑定」——原子吊销旧设备并生成新二维码（防 Web/App 脑裂）。"""
    deps.browser_guard(request)
    user = deps.require_user(request)
    tunnel.revoke_device(user["id"])
    tunnel.allocate_port(user["id"])
    db.audit("device.rebind_start", actor_type="user", actor_id=int(user["id"]),
             ip=security.client_ip(request))
    return RedirectResponse("/app/onboarding", status_code=303)


# ---------------------------------------------------------------- 好友采集 / 添加好友（P2 占位）

@router.get("/collect")
async def collect_page(request: Request):
    """Gate 22A-fix2：好友采集恢复为侧边栏独立页面（不再 302 到自动种植页）。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return ui.render(request, "collect.html", user=user, active="collect")


@router.get("/friends")
async def friends_page(request: Request):
    """添加好友：仅 Web 端适用的 P2 占位页。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    return ui.render(request, "friends.html", user=user, active="friends")


# ---------------------------------------------------------------- 识别与定位管理（自动种植二级入口）

@router.get("/recognition")
async def recognition_page(request: Request):
    """Gate 18A：旧「识别与定位管理」页已重构进设置页「样本与识别」Tab。

    管理员 302/303 跳转至 `/app/settings?tab=samples`；普通用户拦截跳转 `/app/farm`。
    """
    user, redirect = _guard(request)
    if redirect:
        return redirect
    if str(user.get("role") or "") != "admin":
        return RedirectResponse("/app/farm", status_code=303)
    return RedirectResponse("/app/settings?tab=samples", status_code=303)


@router.get("/settings")
async def settings_page(request: Request):
    """设置页：所有用户可见「用户设置」，管理员额外可见「系统设置」分段。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    record = user_settings.get(user["id"])
    # Gate 13B：设置页需要账号允许通道与 AGC 验证标记（邀请码通道 A 门禁）
    from .. import channels, system_settings

    allowed = channels.allowed_channel_of(int(user["id"]))
    return ui.render(
        request, "settings.html", user=user, active="settings",
        is_admin=user["role"] == "admin",
        is_initial_admin=str(user.get("role") or "") == "admin"
        and int(user.get("is_initial_admin") or 0) == 1,
        initial_settings=record["settings"],
        initial_revision=record["revision"],
        allowed_channel=allowed,
        allowed_channel_label=channels.ALLOWED_LABELS.get(allowed, "通用"),
        agc_verified=system_settings.agc_verified(),
    )


@router.get("/invites")
async def invites_page(request: Request):
    """Gate 17A：邀请码管理从设置页移出，升级为左侧导航一级入口（管理员专属）。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    if str(user.get("role") or "") != "admin":
        return ui.render(request, "forbidden.html", user=user, status_code=403,
                         page_title="无权访问")
    from .. import system_settings

    return ui.render(
        request, "invites.html", user=user, active="invites",
        page_title="邀请码管理",
        agc_verified=system_settings.agc_verified(),
    )


@router.get("/users")
async def users_page(request: Request):
    """Gate 14C：管理员专属「用户管理」独立页（普通用户 403，不渲染任何数据）。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    if str(user.get("role") or "") != "admin":
        return ui.render(request, "forbidden.html", user=user, status_code=403,
                         page_title="无权访问")
    return ui.render(request, "users.html", user=user, active="users",
                     page_title="用户管理",
                     viewer_is_initial_admin=str(user.get("role") or "") == "admin"
                     and int(user.get("is_initial_admin") or 0) == 1)


@router.get("/chat")
async def chat_page(request: Request):
    """Gate 14B：聊天交流（微信风双栏实时聊天；封禁由 _guard 统一拦截）。"""
    user, redirect = _guard(request)
    if redirect:
        return redirect
    from .. import avatar as _avatar

    return ui.render(request, "chat.html", user=user, active="chat",
                     me_avatar_seed=_avatar.seed_for(user))


@router.get("/logs")
async def logs_page(request: Request):
    """运行日志：唯一的实时日志流（东八区时间）与诊断图查看页。"""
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
