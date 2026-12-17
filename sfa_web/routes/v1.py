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

from .. import (codes, config, config_store, db, farm_config, features, mailer,
                security, store, tunnel)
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


class ModuleConfigPut(BaseModel):
    """模块配置写入体。expected_revision 为 None 时强制覆盖（仅内部用）。"""
    value: dict[str, Any] = Field(default_factory=dict)
    expected_revision: int | None = None
    # 客户端来源：app / web。留空时按鉴权方式自动识别（Bearer 设备令牌 = App）。
    source: str = ""


def _active_device(user_id: int) -> dict[str, Any] | None:
    """取该用户当前未撤销的设备；没有则返回 None。"""
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0"
            " ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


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


# ---------------------------------------------------------------- 自动种植

@router.get("/farm/schema")
async def farm_schema(request: Request):
    """作物清单与默认值：全部来自 main 分支 crops.PRESETS，不自己编。"""
    return ok(crops=farm_config.CROP_CHOICES, custom=farm_config.CUSTOM_CROP,
              defaults=farm_config.DEFAULTS)


@router.post("/farm/detect")
async def farm_detect(request: Request):
    """重新检测地块：真机截图 + 真实 FarmVision 识别。

    这是「零假实现」的验证点：返回的是 OpenCV 模板匹配的真实结果。
    """
    user = deps.actor_user(request)
    device = _active_device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    runner = _tasks(request).get(user["id"])
    if runner is None:
        return fail("请先启动种植任务，或等待任务就绪", 409)
    try:
        report = runner.detect_garden()
    except Exception as exc:
        return fail(str(exc), 500)
    return ok(report=report)


# ---------------------------------------------------------------- 模块配置（唯一真相源）

@router.get("/config/{module}")
async def get_module_config(request: Request, module: str):
    """读某模块配置。device 由当前用户的活动设备决定。"""
    user = deps.actor_user(request)
    device = _active_device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    default = farm_config.DEFAULTS if module == "farm" else None
    record = config_store.get(device["id"], module, default)
    return ok(config=record.as_dict())


@router.put("/config/{module}")
async def put_module_config(request: Request, module: str, body: ModuleConfigPut):
    """写某模块配置。

    expected_revision 必须与当前一致，否则 409 并带回服务端当前值，
    调用方据此提示"已被其它端修改"。
    """
    user = deps.actor_user(request)
    device = _active_device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    # 双端配置同步冲突规则：以 App 为准。
    # 1) 显式 source=app / web 优先；
    # 2) 留空时按鉴权方式自动识别：带设备令牌即 App 端（鸿蒙 App 一律 Bearer 鉴权）。
    declared = (body.source or "").strip().lower()
    if declared == "app":
        is_app = True
    elif declared == "web":
        is_app = False
    else:
        is_app = deps.current_device(request) is not None
    source = ("app" if is_app else (declared or "web"))[:16]
    default = farm_config.DEFAULTS if module == "farm" else None
    before = config_store.get(device["id"], module, default)
    conflict = (body.expected_revision is not None
                and body.expected_revision != before.revision)
    try:
        record = config_store.put(
            device["id"], module, body.value,
            expected_revision=body.expected_revision, source=source,
            win_on_conflict=is_app,
        )
    except config_store.ConfigConflict as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc),
             "current_revision": exc.current_revision, "current": exc.current},
            status_code=409,
        )
    # overrode=True 表示 App 端在 revision 冲突时按「以 App 为准」强制覆盖成功
    overrode = bool(is_app and conflict)
    db.audit("config.module.save", actor_type="user", actor_id=user["id"],
             detail=f"{module}@r{record.revision}@{source}", ip=security.client_ip(request))
    return ok(config=record.as_dict(), overrode=overrode)


@router.get("/config/{module}/events")
async def config_events(request: Request, module: str, after: int = 0):
    """按游标取变更事件：鸿蒙 App 用这个做按需同步，不维持 SSE。"""
    user = deps.actor_user(request)
    device = _active_device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    events = [e for e in config_store.events_since(device["id"], after) if e["module"] == module]
    return ok(events=events, latest=config_store.latest_event_id(device["id"]))


@router.get("/config/{module}/stream")
async def config_stream(request: Request, module: str, after: int = 0):
    """SSE 实时推送：仅 Web 端使用。App 端改用 /events 按需拉取（省电）。"""
    user = deps.actor_user(request)
    device = _active_device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    device_id = device["id"]

    async def gen():
        cursor = after
        idle = 0
        while True:
            if await request.is_disconnected():
                break
            events = [e for e in config_store.events_since(device_id, cursor)
                      if e["module"] == module]
            if events:
                cursor = events[-1]["id"]
                idle = 0
                for event in events:
                    payload = json.dumps(event, ensure_ascii=False)
                    yield f"id: {event['id']}\ndata: {payload}\n\n"
            else:
                idle += 1
                if idle % 15 == 0:
                    yield ": keepalive\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------- 实时指标

@router.get("/metrics")
async def metrics(request: Request):
    """顶部看板数据：隧道 / 在线 / 并行 / 当前操作 / 总开关。"""
    user = deps.actor_user(request)
    device = _active_device(user["id"])
    manager = _tasks(request)
    capacity = manager.capacity()
    task = manager.status(user["id"])
    farm = config_store.get(device["id"], "farm", farm_config.DEFAULTS) if device else None
    # 与 /app/connect 共用同一个真相源：tunnel.link_status 内部的 online(remote_port)。
    # 不能自己再判断一遍 device 是否存在，否则会出现"connect 在线、farm 离线"的分裂。
    link = tunnel.link_status(user["id"])
    return ok(
        tunnel_online=bool(link.get("online")),
        online_devices=1 if link.get("online") else 0,
        tunnel_state=link.get("state", "unbound"),
        remote_port=(link.get("device") or {}).get("remote_port", 0),
        last_seen_at=(link.get("device") or {}).get("last_seen_at", 0),
        parallel=capacity.get("running", 0),
        parallel_max=capacity.get("max", 0),
        current_action=(task or {}).get("message", "") or "空闲",
        farm_enabled=bool((farm.value if farm else {}).get("running", False)),
        farm_revision=(farm.revision if farm else 0),
        task=task,
        # 实时阶段：来自真实 runner 的 session.message（main 分支 run_scheduled_cycle 输出）
        phase=(task or {}).get("phase", ""),
    )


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


@router.post("/orders/count")
async def orders_count(request: Request):
    """手动清点花园订单：运行中的任务会在等待期临时唤醒执行，不提交订单。"""
    user = deps.actor_user(request)
    manager = _tasks(request)
    if not manager.request_order_count(user["id"]):
        return fail("请先启动种植任务，再清点花园订单", 409)
    db.audit("order.count", actor_type="user", actor_id=user["id"], ip=security.client_ip(request))
    return ok(queued=True, msg="已请求清点花园订单，结果会显示在运行日志中")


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

# ---------------------------------------------------------------- 诊断图

@router.get("/diagnostics")
async def diagnostics_list(request: Request):
    """列出该用户最近保存的诊断截图（farm_diagnostics 目录）。"""
    user = deps.actor_user(request)
    folder = config.get().data_dir / "users" / str(user["id"]) / "farm_diagnostics"
    items: list[dict[str, Any]] = []
    if folder.is_dir():
        files = sorted((p for p in folder.glob("*.jpg") if p.is_file()),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:60]
        for path in files:
            items.append({
                "name": path.name,
                "size": path.stat().st_size,
                "at": int(path.stat().st_mtime),
                "url": f"/api/v1/diagnostics/{path.name}",
            })
    return ok(items=items)


@router.get("/diagnostics/{name}")
async def diagnostics_file(request: Request, name: str):
    """读取单张诊断图（只允许访问本用户目录下的 .jpg，防目录穿越）。"""
    from fastapi.responses import FileResponse
    user = deps.actor_user(request)
    if "/" in name or "\\" in name or not name.endswith(".jpg"):
        return fail("文件名不合法", 400)
    path = config.get().data_dir / "users" / str(user["id"]) / "farm_diagnostics" / name
    if not path.is_file():
        return fail("诊断图不存在", 404)
    return FileResponse(str(path), media_type="image/jpeg")


@router.post("/unbind")
async def unbind(request: Request):
    """解绑当前设备：吊销凭据并释放端口，App 侧同时清空本地加密存储。"""
    user = deps.actor_user(request)
    removed = tunnel.revoke_device(user["id"])
    db.audit("device.unbind", actor_type="user", actor_id=user["id"],
             ip=security.client_ip(request), detail="ok" if removed else "noop")
    return ok(revoked=removed)
