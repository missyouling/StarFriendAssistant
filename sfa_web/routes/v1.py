"""机器接口 `/api/v1/*`：浏览器与安卓 App 共用，响应统一 `{ok, msg, ...}`。

鉴权二选一：浏览器带签名 Cookie，App 带 `Authorization: Bearer <device_token>`。
配置读写、任务启停、日志流三条链路两端完全一致，避免出现「App 能做、Web 做不了」。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .. import codes, config, db, features, mailer, security, store, tunnel
from . import deps

router = APIRouter(prefix="/api/v1")

STREAM_SECONDS = 1800
HEARTBEAT_SECONDS = 25
SSE_HEADERS = {
    "Cache-Control": "no-cache, no-store",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message}, status_code=status)


def _tasks(request: Request):
    return request.app.state.tasks


class EmailCodeIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    purpose: str = Field(default="register", pattern="^(register|login)$")


class ClaimIn(BaseModel):
    ticket: str = Field(min_length=8, max_length=128)


class ConfigPatch(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


@router.post("/email-code")
async def email_code(request: Request, body: EmailCodeIn):
    ip = security.client_ip(request)
    try:
        codes.issue(body.email, body.purpose, ip=ip)
    except codes.CodeError as exc:
        text = str(exc)
        return fail(text, 429 if ("频繁" in text or "上限" in text) else 400)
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
        notify_channels=list(features.NOTIFY_CHANNELS),
        mail_ready=mailer.ready(),
        session_max_age=cfg.session_max_age,
    )


# ---------------------------------------------------------------- 配置

@router.get("/config")
async def get_config(request: Request):
    user = deps.actor_user(request)
    return ok(config=store.load(user["id"]), schema=features.schema())


@router.patch("/config")
async def patch_config(request: Request, body: ConfigPatch):
    user = deps.actor_user(request)
    try:
        merged = store.save(user["id"], body.values)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("config.save", actor_type="user", actor_id=user["id"],
             detail=",".join(sorted(body.values)), ip=security.client_ip(request))
    return ok(config=merged, note="已保存，下一轮生效")


# ---------------------------------------------------------------- 任务

@router.get("/task")
async def task_state(request: Request):
    user = deps.actor_user(request)
    manager = _tasks(request)
    return ok(task=manager.status(user["id"]), capacity=manager.capacity())


@router.post("/task/start")
async def task_start(request: Request):
    user = deps.actor_user(request)
    device = tunnel.device_for(user["id"])
    if device is None:
        return fail("该账号还没有绑定设备，请先在连接页扫码绑定", 409)
    if not tunnel.online(device["remote_port"]):
        return fail("手机隧道未在线，请先在客户端点「连接」", 409)
    manager = _tasks(request)
    try:
        session = manager.start(user["id"], store.run_options(user["id"]))
    except Exception as exc:  # ServerBusy / TaskRejected 统一转 4xx
        return fail(str(exc), 429 if type(exc).__name__ == "ServerBusy" else 400)
    db.audit("task.start", actor_type="user", actor_id=user["id"], ip=security.client_ip(request))
    return ok(task=session.snapshot(), capacity=manager.capacity())


@router.post("/task/stop")
async def task_stop(request: Request):
    user = deps.actor_user(request)
    manager = _tasks(request)
    result = manager.stop(user["id"])
    db.audit("task.stop", actor_type="user", actor_id=user["id"],
             detail=json.dumps(result, ensure_ascii=False), ip=security.client_ip(request))
    return ok(task=manager.status(user["id"]), **result)


@router.post("/task/restart")
async def task_restart(request: Request):
    """一键重启：先干净停止，确认退出后再启动。

    端侧也能做 stop→start，但网络中断时端侧无法确认"是否真的停干净"；
    放在服务端才能保证顺序与幂等。
    """
    user = deps.actor_user(request)
    manager = _tasks(request)
    manager.stop(user["id"])
    stopped = manager.status(user["id"])
    if stopped["running"]:
        return fail("上一轮任务未能在超时内退出，请稍后重试", 409)
    device = tunnel.device_for(user["id"])
    if device is None or not tunnel.online(device["remote_port"]):
        return fail("手机隧道未在线，无法重启任务", 409)
    session = manager.start(user["id"], store.run_options(user["id"]))
    db.audit("task.restart", actor_type="user", actor_id=user["id"],
             ip=security.client_ip(request))
    return ok(task=session.snapshot(), capacity=manager.capacity())


# ---------------------------------------------------------------- 日志

@router.get("/logs")
async def logs(request: Request, cursor: int = 0, limit: int = 200):
    user = deps.actor_user(request)
    payload = _tasks(request).logs(user["id"], cursor, max(1, min(limit, 500)))
    return ok(**payload)


@router.get("/logs/stream")
async def logs_stream(request: Request, cursor: int = 0):
    """SSE 日志流。

    两个约束都来自线上反代：Cloudflare 对空闲连接约 100 秒断流，所以每 25 秒发一个
    注释心跳；单连接 30 分钟封顶，由客户端重连续传，避免长连接被中间设备掐断后静默失联。
    """
    user = deps.actor_user(request)
    manager = _tasks(request)

    async def events():
        position = max(0, cursor)
        for tick in range(STREAM_SECONDS):
            chunk = manager.logs(user["id"], position, 100)
            if chunk["lines"]:
                position = chunk["cursor"]
                yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
            elif tick and tick % HEARTBEAT_SECONDS == 0:
                yield ": ping\n\n"
            if await request.is_disconnected():
                break
            await asyncio.sleep(1)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )

@router.post("/unbind")
async def unbind(request: Request):
    """解绑当前设备：吊销凭据并释放端口，App 侧同时清空本地加密存储。"""
    user = deps.actor_user(request)
    removed = tunnel.revoke_device(user["id"])
    db.audit("device.unbind", actor_type="user", actor_id=user["id"],
             ip=security.client_ip(request), detail="ok" if removed else "noop")
    return ok(revoked=removed)
