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
    # 彻底消除「/app/status 说在线、/app/farm 说离线」的分裂。
    payload.setdefault("tunnel_online", _tunnel_online(request))
    payload.setdefault("user_theme", _user_theme(request))
    payload.setdefault("theme_pref", _theme_pref(request))
    payload.setdefault("user_channel", _user_channel(request))
    # Gate 14D：侧边栏「连接向导」显示开关（个人偏好，默认显示）
    payload.setdefault("show_onboarding_nav", _show_onboarding_nav(request))
    # 静态资源版本号：按文件内容 hash，改了就换 URL，
    # 彻底绕开浏览器强缓存（否则用户会一直看到旧 CSS）。
    payload.setdefault("asset_ver", _asset_version())
    payload.setdefault("donate_qr_url", _donate_qr_url())
    # Gate 14H：站点自定义页脚（Gate 14I 升级为 HTML/CSS：保存与渲染双端清洗后以 safe 注入）
    payload.setdefault("custom_footer_text", _custom_footer_text())
    payload.setdefault("custom_footer_html", _custom_footer_html())
    # Gate 14I：侧边栏「使用手册」显示开关（个人偏好，默认显示）
    payload.setdefault("show_manual_nav", _show_manual_nav(request))
    # Gate 17C：侧边栏「邀请码管理」显示开关（仅管理员菜单，个人偏好默认显示）
    payload.setdefault("show_invites_nav", _show_invites_nav(request))
    # Gate 13C：维护模式状态（管理员顶部琥珀色横幅 / 设置页系统维护抽屉使用）
    payload.setdefault("maintenance", _maintenance_state())
    # Gate 14A：封禁页倒计时校准用服务端当前时间
    import time as _time

    payload.setdefault("server_now", int(_time.time()))
    payload.update(context)
    return templates.TemplateResponse(request, name, payload, status_code=status_code)


_ASSET_CACHE: dict[str, str] = {}


def _asset_version() -> str:
    """所有静态文件的合并 hash，进程内缓存一次。"""
    if _ASSET_CACHE.get("ver"):
        return _ASSET_CACHE["ver"]
    import hashlib
    from pathlib import Path as _Path
    base = _Path(__file__).resolve().parent / "static"
    digest = hashlib.sha1()
    try:
        for path in sorted(base.glob("*")):
            if path.is_file():
                digest.update(path.name.encode())
                digest.update(path.read_bytes())
    except OSError:
        return "0"
    _ASSET_CACHE["ver"] = digest.hexdigest()[:10]
    return _ASSET_CACHE["ver"]


def _user_theme(request: Request) -> str:
    """登录后首屏主题以服务端用户设置为准（跨设备同步）；游客默认 orbital。"""
    try:
        from . import user_settings
        from .routes import deps
        user = deps.current_user(request)
        if not user:
            return "orbital"
        return user_settings.theme_for(int(user["id"]))
    except Exception:  # noqa: BLE001 - 渲染不能因设置读取失败而崩
        return "orbital"


def _theme_pref(request: Request) -> str:
    """Gate 11B：主题偏好原值（orbital / daylight / auto），供 data-theme-pref 注入。"""
    try:
        from . import user_settings
        from .routes import deps
        user = deps.current_user(request)
        if not user:
            return "orbital"
        return user_settings.theme_pref(int(user["id"]))
    except Exception:  # noqa: BLE001
        return "orbital"


def _user_channel(request: Request) -> str:
    """Gate 11B：当前账号生效通道（app / frp / ''），供设置页 frp 适配使用。"""
    try:
        from . import channels
        from .routes import deps
        user = deps.current_user(request)
        if not user:
            return ""
        return channels.channel_of(int(user["id"]))
    except Exception:  # noqa: BLE001
        return ""


def _show_onboarding_nav(request: Request) -> bool:
    try:
        from . import user_settings
        from .routes import deps
        user = deps.current_user(request)
        if not user:
            return True
        return user_settings.show_onboarding_nav(int(user["id"]))
    except Exception:  # noqa: BLE001
        return True


def _custom_footer_text() -> str:
    """Gate 14H/14I：自定义页脚 HTML（已清洗；模板侧以 safe 注入）。"""
    return _custom_footer_html()


def _custom_footer_html() -> str:
    """Gate 14I：自定义页脚 HTML/CSS（保存时清洗 + 渲染前再次清洗，双保险防 XSS）。"""
    try:
        from . import system_settings

        raw = str(system_settings.get("custom_footer_text", "") or "").strip()
        if not raw:
            return ""
        from . import footer_html

        return footer_html.sanitize_footer_html(raw)
    except Exception:  # noqa: BLE001 - 渲染不能因设置读取失败而崩
        return ""


def _show_invites_nav(request: Request) -> bool:
    """Gate 17C：管理员侧边栏「邀请码管理」开关（普通用户无该菜单，固定返回 True）。"""
    try:
        from . import user_settings
        from .routes import deps
        user = deps.current_user(request)
        if not user or str(user.get("role") or "") != "admin":
            return True
        return user_settings.show_invites_nav(int(user["id"]))
    except Exception:  # noqa: BLE001
        return True


def _show_manual_nav(request: Request) -> bool:
    try:
        from . import user_settings
        from .routes import deps
        user = deps.current_user(request)
        if not user:
            return True
        return user_settings.show_manual_nav(int(user["id"]))
    except Exception:  # noqa: BLE001
        return True


def _donate_qr_url() -> str:
    """Gate 10C：赞赏码图片 URL（管理员可选配置；未配置时页脚不展示入口）。"""
    try:
        from . import system_settings

        return str(system_settings.get("donate_qr_url", "") or "").strip()
    except Exception:  # noqa: BLE001 - 渲染不能因设置读取失败而崩
        return ""


def _maintenance_state() -> dict[str, Any]:
    """当前维护状态摘要；读取失败按未开启处理，绝不阻断页面渲染。"""
    try:
        from . import maintenance

        return maintenance.state()
    except Exception:  # noqa: BLE001
        return {"enabled": False, "message": "", "resume_at": "", "resume_ts": 0,
                "resume_text": "", "exempt_admin_device": True}


def _tunnel_online(request: Request) -> bool:
    """唯一真相源：tunnel.link_status() 内部的 online(remote_port) 探测。"""
    try:
        from . import tunnel
        from .routes import deps
        user = deps.current_user(request)
        if not user:
            return False
        return bool(tunnel.link_status(user["id"]).get("online"))
    except Exception:  # noqa: BLE001 - 渲染不能因探测失败而崩
        return False