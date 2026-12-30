"""FastAPI 应用装配。

只做四件事：读配置、建表、挂静态与路由、加安全响应头。
所有业务在 `routes/` 与 `tunnel.py` / `codes.py` / `features.py` 里。
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import adapter, config, db, events, log_ring
from .adapter.core import farm_assets
from .adapter.runner import TaskManager
from .routes import (
    app_upgrade,
    auth,
    calibrate,
    console,
    install_helper,
    links,
    onboarding,
    plugin_frps,
    recognition,
    settings,
    v1,
)
from .routes import avatar as avatar_routes
from .routes import cf_monitor as cf_monitor_routes
from .routes import chat as chat_routes
from .routes import (
    collect as collect_routes,
)
from .routes import digital_twin as digital_twin_routes
from .routes import maintenance as maintenance_routes
from .routes import relay_guard as relay_guard_routes
from .routes import (
    runtime_env as runtime_env_routes,
)
from .routes import (
    samples as samples_routes,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

_current_tasks: Any = None


def current_tasks() -> Any:
    """当前进程的 TaskManager（供对账器等后台组件复用同一实例）。"""
    return _current_tasks


def tool_status(configured: str, name: str) -> dict[str, Any]:
    """确认外部可执行文件是否就绪；只做只读探测，不改任何状态。"""
    candidate = configured.strip()
    if candidate and Path(candidate).is_file():
        resolved = candidate
    else:
        resolved = shutil.which(name) or ""
        if candidate and Path(candidate).is_dir():
            return {"ok": False, "path": candidate, "detail": "该路径是目录，通常是卷挂载失败"}
    if not resolved:
        return {"ok": False, "path": "", "detail": f"未找到 {name}，请挂载或配置路径"}
    try:
        done = subprocess.run([resolved, "-v"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "path": resolved, "detail": type(exc).__name__}
    text = "\n".join(part for part in (done.stdout, done.stderr) if part).strip()
    return {"ok": done.returncode == 0, "path": resolved, "detail": text.splitlines()[0][:80] if text else ""}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    # Gate 10E：允许 Cloudflare 边缘自动注入的 Web Analytics beacon，
    # 否则线上每页都会产生 CSP violation（console.error + requestfailed）。
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' https://static.cloudflareinsights.com; "
        "connect-src 'self' https://cloudflareinsights.com; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
}


def create_app(**overrides: Any) -> FastAPI:
    cfg = config.configure(**overrides)
    db.init()
    # Gate 18A：启动幂等同步样本字典（内置样本 + 用户存量样本），失败不阻断启动
    try:
        from .services import sample_registry

        summary = sample_registry.sync_catalog()
        logging.getLogger("sfa.startup").info("sample catalog synced %s", summary)
    except Exception as exc:  # noqa: BLE001 - 样本字典同步失败不影响主服务
        logging.getLogger("sfa.startup").warning("sample catalog sync failed: %s", exc)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("sfa.startup").info(
        "config public_url=%s enforce_origin=%s allowed_origins=%s cookie_secure=%s bind=%s",
        cfg.public_url, cfg.enforce_origin, list(cfg.allowed_origins),
        cfg.cookie_secure, f"{cfg.data_dir}",
    )
    # Gate 18B：启动清理过期未转正的候选样本文件（TTL 14 天，避免 candidates/ 膨胀）
    try:
        from .services import sample_registry as _samples

        purged = _samples.purge_candidates()
        if purged:
            logging.getLogger("sfa.startup").info("samples: purged %s expired candidates", purged)
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响启动
        logging.getLogger("sfa.startup").warning("sample purge failed: %s", exc)
    # Gate 18A-Hotfix：AGC 自动签发配置自检（只提示格式/缺失，绝不回显密钥）
    try:
        from . import agc_signing

        for warning in agc_signing.config_warnings(require_any=True):
            logging.getLogger("sfa.startup").warning("AGC 配置自检：%s", warning)
    except Exception as exc:  # noqa: BLE001 - 自检失败不影响启动
        logging.getLogger("sfa.startup").warning("AGC 配置自检执行失败：%s", exc)

    # Gate 10C：每个应用实例独立限频窗口（测试每次 create_app 重新计数）
    from . import security as _security_reset

    _security_reset.account_limiter.reset()
    app = FastAPI(
        title=cfg.app_name,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.include_router(auth.router)
    app.include_router(console.router)
    app.include_router(v1.router)
    app.include_router(app_upgrade.router)
    app.include_router(onboarding.router)
    app.include_router(install_helper.router)
    app.include_router(calibrate.router)
    app.include_router(recognition.router)
    app.include_router(samples_routes.router)
    app.include_router(digital_twin_routes.router)
    app.include_router(digital_twin_routes.orders_router)
    app.include_router(collect_routes.router)
    app.include_router(settings.router)
    app.include_router(runtime_env_routes.router)
    app.include_router(cf_monitor_routes.router)
    app.include_router(relay_guard_routes.router)
    app.include_router(chat_routes.router)
    app.include_router(avatar_routes.router)
    app.include_router(maintenance_routes.router)
    app.include_router(plugin_frps.router)
    app.include_router(plugin_frps.internal_router)
    app.include_router(links.router)

    # 任务编排器挂在 app.state 上：测试可以整体替换，不必碰全局变量。
    global _current_tasks
    app.state.tasks = TaskManager(
        max_tasks=cfg.max_tasks,
        hdc_bin=cfg.hdc_bin,
        ocr_bin=cfg.ocr_bin,
        data_root=cfg.data_dir / "users",
        # FarmVision 期望 assets 目录下直接是 png（basket.png 等），
        # main 的布局是 assets/farm/*.png，所以要指到 farm 子目录。
        # 优先用镜像内打包的 sfa_web/farm_assets（已扁平化）。
        assets=str(farm_assets()),
        hdc_port_base=cfg.hdc_port_base,
        # Gate 7B：任务启停/结束按账号广播到事件总线（Web SSE / App 长轮询）
        on_event=lambda uid, evt: events.publish(
            uid, {"type": "task", "action": evt, "source": "runner"}),
    )
    _current_tasks = app.state.tasks
    # Gate 14G：为任务管理器挂载每用户 500 条全局循环日志（不改冻结 adapter）
    log_ring.attach_task_manager(app.state.tasks, cfg.data_dir / "users")
    # Gate 13B：首次启动或数据库无管理员密码时，用 .env 的 ADMIN_EMAIL / ADMIN_PASSWORD 初始化
    # （数据库已有管理员密码时绝不被 .env 覆盖）
    try:
        from . import admin as _admin_module

        _admin_module.ensure_default_admin()
    except Exception as exc:  # noqa: BLE001 - 初始化失败不阻断启动
        logging.getLogger("sfa.startup").warning("ensure_default_admin failed: %s", exc)
    # Gate 14A：封禁到期自动解封巡检（后台线程，60 秒一轮；pytest 环境不启动避免跨用例串扰）
    try:
        from . import moderation as _moderation

        if _moderation.maybe_start_expiry_from_env():
            logging.getLogger("sfa.startup").info("unban expiry loop started")
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("sfa.startup").warning("unban loop failed: %s", exc)
    # Gate 14B：聊天过期记录与媒体文件定时清理（默认每 3 天；pytest 环境不启动）
    try:
        from . import chat as _chat

        _chat.maybe_start_cleanup_from_env()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("sfa.startup").warning("chat cleanup loop failed: %s", exc)
    # Gate 10B：期望状态对账器（15 秒定时兜底；pytest 环境默认不启动避免跨用例串扰）
    from . import reconciler

    reconciler.maybe_start_from_env()
    # Gate 13A：任务在线时长后台结算 + 邮件汇总调度（pytest 环境默认不启）
    from . import notifier as _notifier
    from . import task_duration

    task_duration.maybe_start_from_env()
    _notifier.maybe_start_scheduler_from_env()

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith(("/app/", "/api/")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.middleware("http")
    async def global_write_rate_limit(request: Request, call_next):
        """Gate 10C：对高风险写接口做全局 IP+账号滑动窗口限频（超限 429 + 审计）。"""
        path = request.url.path
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and path.startswith("/api/v1/"):
            from . import security as _security

            ip = _security.client_ip(request)
            scope = "api-write"
            if not _security.throttle(scope, ip, "", 300, 60):
                return JSONResponse({"ok": False, "msg": "操作过于频繁，请稍后再试"},
                                    status_code=429)
        return await call_next(request)

    @app.middleware("http")
    async def maintenance_guard(request: Request, call_next):
        """Gate 13C：维护模式拦截（管理员豁免 / 普通用户页面跳维护页 + API 503）。"""
        path = request.url.path
        try:
            from . import maintenance as _maintenance
            if not _maintenance.is_enabled():
                return await call_next(request)
            if _maintenance.path_allowed(path):
                return await call_next(request)
            ident = _maintenance.request_identity(request)
            if not _maintenance.blocked_identity(ident):
                return await call_next(request)
        except Exception:  # noqa: BLE001 - 判定异常绝不阻断正常请求
            return await call_next(request)
        if path.startswith("/app"):
            return RedirectResponse("/maintenance", status_code=303)
        if path.startswith("/api/"):
            snapshot = _maintenance.state()
            return JSONResponse(
                {"ok": False, "error": "maintenance", "message": snapshot["message"],
                 "resume_at": snapshot["resume_at"], "resume_ts": snapshot["resume_ts"]},
                status_code=503)
        return await call_next(request)

    @app.get("/healthz")
    async def healthz(deep: int = 0):
        payload: dict[str, Any] = {
            "ok": True,
            "db_version": db.SCHEMA_VERSION,
            "tunnel_mode": config.frp_auth_mode(),
            "mail_mode": cfg.mail_mode,
        }
        if deep:
            payload["core"] = adapter.probe()
            from .services import ocr_engine

            payload["tools"] = {
                "hdc": tool_status(cfg.hdc_bin, "hdc"),
                "tesseract": tool_status(cfg.ocr_bin, "tesseract"),
                # Gate 23A：本地 OCR 主引擎 RapidOCR（纯 CPU ONNX，进程内推理）
                "rapidocr": ocr_engine.health_info(),
                "ocr": ocr_engine.engine_status(),
            }
            # hdc 缺失不影响注册/配置/网页，只影响起任务，所以不拉低整体 ok；
            # OCR 只要 RapidOCR 或 tesseract 任一可用即可（rapidocr 为默认主引擎）。
            ocr_ready = bool(payload["tools"]["rapidocr"]["ok"]
                             or payload["tools"]["tesseract"]["ok"])
            payload["ready_for_task"] = bool(
                payload["core"]["ok"] and payload["tools"]["hdc"]["ok"] and ocr_ready
            )
        return JSONResponse(payload, status_code=200 if payload["ok"] else 503)

    return app