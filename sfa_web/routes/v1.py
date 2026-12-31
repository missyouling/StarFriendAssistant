"""机器接口 `/api/v1/*`：浏览器与安卓 App 共用，响应统一 `{ok, msg, ...}`。

鉴权二选一：浏览器带签名 Cookie，App 带 `Authorization: Bearer <device_token>`。
配置读写、任务启停、日志流三条链路两端完全一致，避免出现「App 能做、Web 做不了」。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .. import (
    codes,
    config,
    config_store,
    db,
    desired_state,
    events,
    farm_config,
    features,
    heartbeat,
    mailer,
    notifier,
    phases,
    reconciler,
    security,
    store,
    system_settings,
    tunnel,
    upgrade,
    user_settings,
)
from ..services import presence
from . import deps

logger = logging.getLogger(__name__)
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
    """模块配置写入体（Gate 7B：字段级合并 + LWW，不再因旧 revision 409）。"""
    value: dict[str, Any] = Field(default_factory=dict)
    expected_revision: int | None = None
    # 客户端来源：app / web。留空时按鉴权方式自动识别（Bearer 设备令牌 = App）。
    source: str = ""
    # 会话级随机客户端 ID：广播事件回带，发送端据此静默忽略自己的回声。
    client_id: str = ""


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
    if not security.throttle("email-code", ip, body.email, 10, 600):
        return fail("请求过于频繁，请稍后再试", 429)
    # Gate 14B：管理员账号不允许走普通用户验证码登录渠道，统一引导至 /admin
    if body.purpose == "login":
        email = security.normalize_email(body.email)
        existing = db.q1("SELECT role FROM users WHERE email = ?", (email,))
        if existing and str(existing.get("role") or "") == "admin":
            return fail("管理员账号请通过 /admin 入口登录", 403)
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


@router.get("/bind/tunnel")
async def bind_tunnel(request: Request):
    """Gate 10H：已绑定 App 无有效隧道参数时的自愈拉取接口。

    以设备令牌（Bearer）鉴权，返回与 claim 相同结构的明文隧道参数；
    若服务端缺少活动设备则幂等补建，缺少隧道令牌则补发（不消耗 24h 重绑次数）。
    """
    device = deps.require_device(request)
    token = tunnel.ensure_tunnel_token(device)
    fresh = db.q1("SELECT * FROM devices WHERE id = ?", (device["id"],)) or device
    # secret 仅兼容旧 frps legacy 模式；plugin 模式下 Login/NewProxy 以 tunnel_token 鉴权
    secret = tunnel.reset_legacy_secret(fresh) if config.frp_auth_mode() != "plugin" else ""
    db.audit("device.tunnel_refresh", actor_type="device", actor_id=int(fresh["user_id"]),
             target=str(fresh["id"]), ip=security.client_ip(request))
    return ok(
        device_id=fresh["id"],
        device_name=fresh["name"],
        api_base=config.get().public_url,
        tunnel=tunnel.frp_params(fresh, secret, token),
    )


class LinkResetIn(BaseModel):
    """重置隧道凭证请求体（Gate 7B）：可带 client_id 便于广播。"""
    client_id: str = ""


@router.post("/link/reset-token")
async def link_reset_token(request: Request, body: LinkResetIn | None = None):
    """一键作废旧隧道凭证并签发新的高熵 tunnel_token（每账号 24h 最多 5 次）。"""
    user = deps.actor_user(request)
    try:
        token = tunnel.reset_tunnel_token(user["id"])
    except tunnel.TunnelError as exc:
        text = str(exc)
        return fail(text, 429 if "次数过多" in text else 409)
    device = tunnel.device_for(user["id"])
    payload = body or LinkResetIn()
    db.audit("link.reset_token", actor_type="user", actor_id=user["id"],
             detail="reset", ip=security.client_ip(request))
    events.publish(user["id"], {"type": "tunnel", "action": "reset_token",
                                "source": "web", "origin_client_id": payload.client_id})
    return ok(tunnel_token=token, device_id=device["id"] if device else 0)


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


class LinkPingIn(BaseModel):
    """设备心跳可选上报：增量统计、客户端版本与往返延迟（旧客户端不传即兼容）。"""
    online_seconds: int = Field(default=0, ge=0, le=86400)
    down_bytes: int = Field(default=0, ge=0, le=(1 << 40))
    app_version_code: int = Field(default=0, ge=0, le=10**9)
    app_version_name: str = Field(default="", max_length=32)
    # Gate 7C：客户端测得的上一次心跳真实往返耗时（毫秒），用于 Uptime Kuma 风格延迟条
    rtt_ms: int = Field(default=0, ge=0, le=60000)


@router.post("/link/ping")
async def link_ping(request: Request, body: LinkPingIn | None = None):
    device = deps.require_device(request)
    payload = body or LinkPingIn()
    tunnel.touch(device["id"], online_seconds=payload.online_seconds,
                 down_bytes=payload.down_bytes)
    # Gate 11A：设备令牌心跳是权威在线存活信号（link/status 探测不计入，避免看门狗自锁）
    tunnel.mark_heartbeat(device["id"], "api")
    if payload.app_version_code or payload.app_version_name:
        just_done = upgrade.record_device_version(
            device["id"], payload.app_version_code, payload.app_version_name)
        # Gate 10B：远程升级完成重连（状态刚由安装中变 done）→ 事件触发期望状态对账
        if just_done:
            try:
                reconciler.schedule_event_reconcile(
                    int(device["user_id"]), reason="upgrade-reconnected")
            except Exception:  # noqa: BLE001
                pass
    # Gate 7C：每次心跳落一条延迟采样（Uptime Kuma 风格竖条数据源）
    heartbeat.record(device["id"], ok=True, rtt_ms=payload.rtt_ms)
    return ok(server_time=db.now(), mail_ready=mailer.ready())


@router.get("/meta")
async def meta():
    """App 启动时核对服务端能力，避免把已停用的桌面端能力误发给用户。"""
    cfg = config.get()
    policy = system_settings.registration_policy()
    return ok(
        app_name=cfg.app_name,
        disclaimer_version=cfg.disclaimer_version,
        tunnel_mode=config.frp_auth_mode(),
        notify_channels=list(features.NOTIFY_CHANNELS),
        mail_ready=mailer.ready(),
        session_max_age=cfg.session_max_age,
        registration_enabled=policy["registration_enabled"],
        invite_required=policy["invite_required"],
        # Gate 9C：运行选项「云端视觉模型辅助定位」据此提示是否已配置云端 API（不含任何密钥）
        cloud_vlm_ready=system_settings.cloud_model_endpoint() is not None,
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
    """Gate 19B：循环作物清单 = 样本字典全部生效的 crop_seed（内置 + 全局），不再有「自定义作物」。"""
    response = ok(crops=farm_config.all_crop_choices(), defaults=farm_config.DEFAULTS)
    response.headers["Cache-Control"] = "no-store"
    return response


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
    payload: dict[str, Any] = {"config": record.as_dict()}
    if module == "farm":
        # Gate 19B：作物清单与成熟时间统一来自样本字典（含管理员上传的全局作物）
        choices = farm_config.all_crop_choices()
        payload["crops"] = choices
        payload["crop_minutes"] = {item["name"]: int(item["minutes"]) for item in choices}
    response = ok(**payload)
    if module == "farm":
        # 新增/修改作物样本后切回自动种植页必须立即生效（禁用浏览器缓存）
        response.headers["Cache-Control"] = "no-store"
    return response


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
    # Gate 7B：Web 与 App 平等 —— 字段级局部合并 + 最后写入生效，不再 409。
    record = config_store.put(
        device["id"], module, body.value,
        expected_revision=body.expected_revision, source=source,
        origin_client_id=body.client_id,
        win_on_conflict=True,
    )
    events.publish(user["id"], {
        "type": "config",
        "module": module,
        "revision": record.revision,
        "value": record.value,
        "source": source,
        "origin_client_id": body.client_id,
    })
    # Gate 10B：运行中热切换作物 / 保存配置 → 同步更新期望配置快照
    if module == "farm":
        try:
            desired_state.update_config(user["id"], reconciler.snapshot_config(user["id"]))
        except Exception:  # noqa: BLE001
            pass
    db.audit("config.module.save", actor_type="user", actor_id=user["id"],
             detail=f"{module}@r{record.revision}@{source}", ip=security.client_ip(request))
    return ok(config=record.as_dict(), overrode=False)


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


# ---------------------------------------------------------------- 统一事件总线（Gate 7B）

@router.get("/events/stream")
async def events_stream(request: Request, after: int = 0):
    """Web 端 SSE：任何配置/任务/隧道变更按账号毫秒级推送。"""
    user = deps.require_user(request)
    queue = await events.subscribe(user["id"])

    async def gen():
        idle = 0
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=1.0)
                except TimeoutError:
                    idle += 1
                    if idle % 15 == 0:
                        yield ": keepalive\n\n"
                    continue
                idle = 0
                if int(item.get("seq") or 0) <= int(after or 0):
                    continue
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            events.unsubscribe(user["id"], queue)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/events/poll")
async def events_poll(request: Request, since_rev: int = 0, timeout: float = 25.0,
                      settings_rev: int = -1):
    """鸿蒙 App 前台长轮询：有变更立即返回，否则挂起至多 timeout 秒。

    Gate 9A：可选 settings_rev 查询参数用于接收用户设置变更（LWW revision）；
    旧客户端不传该参数时响应结构与既有行为完全一致。
    """
    device = deps.require_device(request)
    user_id = int(device["user_id"])
    timeout = max(1.0, min(30.0, float(timeout or 25.0)))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    watch_settings = settings_rev >= 0

    def settings_payload(record: dict[str, Any]) -> dict[str, Any]:
        return {"settings": record["settings"], "settings_revision": record["revision"],
                "settings_updated_by": record["updated_by"],
                "settings_updated_at": record["updated_at"]}

    while True:
        record = config_store.get(device["id"], "farm", farm_config.DEFAULTS)
        if record.revision > int(since_rev or 0):
            return ok(changed=True, revision=record.revision,
                      value=record.value, updated_by=record.updated_by,
                      updated_at=record.updated_at)
        if watch_settings:
            current_settings = user_settings.get(user_id)
            if current_settings["revision"] > int(settings_rev):
                return ok(changed=True, revision=record.revision,
                          value=record.value, updated_by=record.updated_by,
                          updated_at=record.updated_at, **settings_payload(current_settings),
                          settings_changed=True)
        remaining = deadline - loop.time()
        if remaining <= 0:
            payload = {"changed": False, "revision": record.revision}
            if watch_settings:
                payload.update(settings_changed=False,
                               **settings_payload(user_settings.get(user_id)))
            return ok(**payload)
        if await request.is_disconnected():
            return ok(changed=False, revision=record.revision)
        await events.wait_for_event(user_id, min(remaining, 1.0))
        if loop.time() >= deadline:
            return ok(changed=False, revision=record.revision)


# ---------------------------------------------------------------- 实时指标

@router.get("/metrics")
async def metrics(request: Request):
    """顶部看板与连接页监测数据。

    口径（Gate 6A 起）：
      - parallel（展示为「活动任务」）：只统计当前正在由服务端下发 HDC 指令控制手机
        元服务的连接数；任务处于熄屏/等待期（phase=waiting）或空闲时返回 0。
      - farm_enabled：自动种植业务开关（配置中心 running）；business_active：业务是否在跑。
      - server_cpu_pct / server_mem_* / server_metrics_history：服务端真实系统采样。
      - session_online_seconds / total_online_seconds / total_down_bytes：累计统计。
    """
    from .. import monitor

    user = deps.actor_user(request)
    device = _active_device(user["id"])
    manager = _tasks(request)
    capacity = manager.capacity()
    # Gate 7D：当前用户任务在动态并发队列中的排位（0=未排队）
    queue_position = 0
    sched = getattr(manager, "sched", None)
    if sched is not None:
        try:
            queue_position = int(sched.queue_position(user["id"]))
        except Exception:  # noqa: BLE001
            queue_position = 0
    # Gate 10B：废除「水位限流」，统一输出并发排队 + 三色负载标准字段
    # （active_tasks / max_parallel_tasks / queued_tasks / queue_state / eta_seconds / queue_label）。
    queue_metrics: dict[str, Any] = {}
    if sched is not None and hasattr(sched, "queue_metrics"):
        try:
            queue_metrics = dict(sched.queue_metrics())
        except Exception:  # noqa: BLE001
            queue_metrics = {}
    parallel_limit = int(queue_metrics.get("max_parallel_tasks") or 0)
    if parallel_limit <= 0:
        try:
            parallel_limit = int(system_settings.get("max_parallel_tasks", 0) or 0)
        except Exception:  # noqa: BLE001
            parallel_limit = 0
    parallel_limit = max(1, min(50, int(parallel_limit or 20)))
    active_tasks = int(queue_metrics.get("active_tasks", capacity.get("max", 0)) or 0)
    queued_tasks = int(queue_metrics.get("queued_tasks", queue_position) or 0)
    queue_state = str(queue_metrics.get("queue_state") or ("congested" if queued_tasks > 0 else "ok"))
    eta_seconds = int(queue_metrics.get("eta_seconds", 0) or 0)
    queue_label = str(queue_metrics.get("queue_label") or "")
    parallel_max = parallel_limit
    parallel_capped = False
    task = manager.status(user["id"])
    farm = config_store.get(device["id"], "farm", farm_config.DEFAULTS) if device else None
    link = tunnel.link_status(user["id"])
    resume = reconciler.resume_semantics(user["id"], task, device)
    phase = (task or {}).get("phase", "")
    running = bool((task or {}).get("running", False))
    # Gate 11A：阶段统一中文化（前端绝不露出 waiting/idle 等英文枚举）
    phase_zh = phases.phase_label(phase, "空闲" if not running else "处理中")
    # 只有真正在控制手机的执行阶段才计为「活动任务」；等待/空闲不计。
    # 注意：FarmRunner 执行期间的 phase 是中文阶段标签（如「检查本批状态」「收获」），
    # 不是英文代码，所以这里按「非等待/非空闲」判定，而不是枚举英文阶段名。
    idle_phases = {"waiting", "idle", ""}
    # 排队中（等待并发槽位，手机仍在熄屏）不算「活动任务」，不虚报并发
    queued_waiting = "排队中" in str(phase or "")
    active = 1 if (running and phase not in idle_phases and not queued_waiting) else 0
    farm_enabled = bool((farm.value if farm else {}).get("running", False))
    monitor.ensure_started()
    sysinfo = monitor.snapshot()
    last_seen = (link.get("device") or {}).get("last_seen_at", 0) or 0
    # Gate 11A：本次在线时长 = now - 会话起点（不再是 now - last_seen 心跳间隔），
    # 与 App 端共享 tunnel.session_online_seconds 同一计算逻辑。
    online_flag = bool(link.get("online"))
    if online_flag and device is not None:
        tunnel.ensure_session_start(device)
    session_online = tunnel.session_online_seconds(device, online_flag)
    # Gate 12B：隧道在线态边沿观测 → 离线 ≥2 分钟告警 / 恢复上线通知（异步 + 冷却）
    try:
        if link.get("bound"):
            notifier.observe_tunnel_state(int(user["id"]), online_flag)
    except Exception:  # noqa: BLE001 - 通知观测失败绝不影响 metrics
        pass
    upgrade_info = upgrade.upgrade_snapshot(user["id"], device, task)
    hb_info = heartbeat.snapshot(int((device or {}).get("id") or 0))
    # Gate 24：App 种植 Tab 轻量概览的只读兼容字段（增量字段，严格兜底不阻断 metrics）
    app_today: dict[str, int] = {"harvested": 0, "planted": 0}
    try:
        app_today = notifier.today_totals(int(user["id"]))
    except Exception:  # noqa: BLE001
        app_today = {"harvested": 0, "planted": 0}
    app_strategy = ""
    app_policy_mode = ""
    try:
        from ..services import planting_policy as _planting_policy

        _policy_view = _planting_policy.get_policy(int(user["id"])) or {}
        app_strategy = str(_policy_view.get("mode_label") or "")
        app_policy_mode = str(_policy_view.get("mode") or "")
    except Exception:  # noqa: BLE001
        app_strategy = ""
        app_policy_mode = ""
    # Gate 24B：App 种植 Tab 简化控制区只读状态（订单自动提交 / 好友采集开关与摘要）
    app_order_auto_submit = False
    app_collect_enabled = False
    app_collect_schedule_label = ""
    app_collect_window = ""
    app_collect_quota_used = 0
    app_collect_quota_cap = 200
    try:
        if device is not None:
            _farm_cfg = config_store.get(
                int(device["id"]), "farm", farm_config.DEFAULTS).value
            app_order_auto_submit = bool(_farm_cfg.get("order_auto_submit", True))
    except Exception:  # noqa: BLE001
        app_order_auto_submit = False
    try:
        from ..services import friend_collect as _friend_collect

        _collect_cfg = _friend_collect.get_config(int(user["id"]), ensure=False) or {}
        app_collect_enabled = bool(_collect_cfg.get("enabled"))
        app_collect_schedule_label = str(_collect_cfg.get("schedule_mode_label") or "")
        app_collect_window = str(_collect_cfg.get("schedule_window_text") or "")
        _collect_daily = _friend_collect.get_daily(int(user["id"])) or {}
        app_collect_quota_used = int(_collect_daily.get("harvested_count") or 0)
        app_collect_quota_cap = int(_collect_daily.get("daily_cap") or 200)
    except Exception:  # noqa: BLE001
        app_collect_enabled = False
    app_orders_ready = 0
    app_orders_total = 0
    try:
        from ..services import digital_twin as _digital_twin

        _expected_slots = _digital_twin.unlocked_order_slot_count(
            _digital_twin.unlocked_crop_count())
        _slot_rows = [row for row in _digital_twin.list_order_slots(int(user["id"]))
                      if int(row.get("slot_no") or 0) <= _expected_slots]
        app_orders_total = len(_slot_rows)
        app_orders_ready = sum(
            1 for row in _slot_rows if str(row.get("status") or "") == "ready")
    except Exception:  # noqa: BLE001
        app_orders_ready = 0
        app_orders_total = 0
    # Gate 13A：任务在线时长唯一真相源（Web 与 App 共用同源字段，不再各自计时）
    try:
        from .. import task_duration

        duration_info = task_duration.observe(int(user["id"]), running)
    except Exception:  # noqa: BLE001 - 时长统计失败不影响 metrics
        duration_info = {"task_session_seconds": 0, "task_total_seconds": 0,
                         "task_session_started_at": 0}
    presence_counts = presence.counts()
    return ok(
        tunnel_online=bool(link.get("online")),
        # Gate 11B：绑定状态与通道（前端据此隐藏解绑按钮、判断通道 B 升级/保活不适用）
        tunnel_bound=bool(link.get("bound")),
        tunnel_channel=str(link.get("channel") or ""),
        # Gate 17A / 20I-Hotfix：在线人数统一为全站真实在线用户去重总数（隧道在线 ∪ 网页/聊天在线），
        # 与用户管理「当前在线」、聊天绿点同源；并单独保留隧道在线人数供副标题展示。
        online_devices=presence_counts["online_count"],
        tunnel_online_count=presence_counts["tunnel_online_count"],
        tunnel_state=link.get("state", "unbound"),
        remote_port=(link.get("device") or {}).get("remote_port", 0),
        last_seen_at=last_seen,
        parallel=active,
        parallel_max=parallel_max,
        parallel_limit=parallel_limit,
        parallel_capped=parallel_capped,
        queue_position=queue_position,
        # Gate 10B：三色负载统一字段（Web 与 App v0.2.11 共用）
        active_tasks=active_tasks,
        max_parallel_tasks=parallel_limit,
        queued_tasks=queued_tasks,
        queue_state=queue_state,
        eta_seconds=eta_seconds,
        queue_label=queue_label,
        # Gate 10B：期望状态语义（用户希望持续种植但隧道离线/等待恢复）
        desired_running=resume["desired_running"],
        resume_waiting=resume["resume_waiting"],
        current_action=(task or {}).get("message", "") or "空闲",
        farm_enabled=farm_enabled,
        business_active=bool(farm_enabled or running),
        farm_revision=(farm.revision if farm else 0),
        task=task,
        phase=phase,
        phase_label=phase_zh,
        session_online_seconds=session_online,
        # Gate 10A：本次会话下行流量（累计下行 - 会话起点基线），前端不再显示「—」
        session_down_bytes=tunnel.session_down_bytes(device),
        # Gate 10A：顶部状态条实时倒计时的绝对唤醒时间戳（epoch 秒，0=无等待）
        wake_at=int((task or {}).get("wake_at") or 0),
        total_online_seconds=int((device or {}).get("total_online_seconds", 0) or 0),
        total_down_bytes=int((device or {}).get("total_down_bytes", 0) or 0),
        # Gate 13A：任务在线时长（本次 / 累计 / 会话起点，任务未运行时本次为 0）
        task_session_seconds=int(duration_info.get("task_session_seconds", 0) or 0),
        task_total_seconds=int(duration_info.get("task_total_seconds", 0) or 0),
        task_session_started_at=int(duration_info.get("task_session_started_at", 0) or 0),
        # Gate 24：App 种植 Tab 轻量概览只读字段（旧客户端忽略）
        farm_strategy=app_strategy,
        farm_policy_mode=app_policy_mode,
        farm_crop=_farm_crop_name(device),
        today_harvested=int(app_today.get("harvested") or 0),
        today_planted=int(app_today.get("planted") or 0),
        order_ready=app_orders_ready,
        order_slots=app_orders_total,
        order_auto_submit=app_order_auto_submit,
        collect_enabled=app_collect_enabled,
        collect_schedule_label=app_collect_schedule_label,
        collect_window=app_collect_window,
        collect_quota_used=app_collect_quota_used,
        collect_quota_cap=app_collect_quota_cap,
        **sysinfo,
        **upgrade_info,
        **hb_info,
    )


# ---------------------------------------------------------------- 任务

@router.get("/task")
async def task_state(request: Request):
    user = deps.actor_user(request)
    manager = _tasks(request)
    task = manager.status(user["id"])
    task["phase_label"] = phases.phase_label(task.get("phase"), "空闲" if not task.get("running") else "处理中")
    return ok(task=task, capacity=manager.capacity())


def _farm_crop_name(device: dict[str, Any] | None) -> str:
    """当前设备 farm 配置中的循环作物名称（custom_name 优先，其次内置 crop）。"""
    if not device:
        return ""
    try:
        cfg = config_store.get(int(device["id"]), "farm", farm_config.DEFAULTS).value
        # Gate 18D-Hotfix：与页面徽章、runner 共用同一「实际循环作物」算法
        return farm_config.effective_crop_name(cfg)
    except Exception:  # noqa: BLE001 - 配置读取失败按空作物拦截
        return ""


@router.post("/task/start")
async def task_start(request: Request):
    user = deps.actor_user(request)
    device = tunnel.device_for(user["id"])
    if device is None:
        return fail("该账号还没有绑定设备，请先在连接页扫码绑定", 409)
    # Gate 16C：空作物防呆 —— 未选择循环作物直接 400，绝不唤醒手机进游戏后再报错
    crop_name = _farm_crop_name(device)
    if not crop_name:
        return fail("请先选择循环作物后再启动", 400)
    if not tunnel.device_online(device):
        return fail("手机隧道未在线，请先在客户端点「连接」", 409)
    manager = _tasks(request)
    try:
        session = manager.start(user["id"], store.run_options(user["id"]))
    except Exception as exc:  # ServerBusy / TaskRejected 统一转 4xx
        return fail(str(exc), 429 if type(exc).__name__ == "ServerBusy" else 400)
    # Gate 10B：用户手动「开始种植」→ 持久化期望运行状态与最新配置
    try:
        desired_state.set_desired(user["id"], True, reconciler.snapshot_config(user["id"]))
        reconciler.record_success(user["id"])
    except Exception:  # noqa: BLE001 - 期望状态写入失败不阻断启动
        pass
    db.audit("task.start", actor_type="user", actor_id=user["id"], ip=security.client_ip(request))
    events.publish(user["id"], {"type": "task", "action": "start", "source": "web"})
    return ok(task=session.snapshot(), capacity=manager.capacity())


@router.post("/task/stop")
async def task_stop(request: Request):
    user = deps.actor_user(request)
    manager = _tasks(request)
    result = manager.stop(user["id"])
    # Gate 10B：用户手动「停止种植」→ 期望状态置 0（不再自动恢复）
    try:
        desired_state.clear(user["id"])
    except Exception:  # noqa: BLE001
        pass
    db.audit("task.stop", actor_type="user", actor_id=user["id"],
             detail=json.dumps(result, ensure_ascii=False), ip=security.client_ip(request))
    events.publish(user["id"], {"type": "task", "action": "stop", "source": "web"})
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
    if device is None or not tunnel.device_online(device):
        return fail("手机隧道未在线，无法重启任务", 409)
    if not _farm_crop_name(device):
        return fail("请先选择循环作物后再启动", 400)
    session = manager.start(user["id"], store.run_options(user["id"]))
    try:
        desired_state.set_desired(user["id"], True, reconciler.snapshot_config(user["id"]))
        reconciler.record_success(user["id"])
    except Exception:  # noqa: BLE001
        pass
    db.audit("task.restart", actor_type="user", actor_id=user["id"],
             ip=security.client_ip(request))
    return ok(task=session.snapshot(), capacity=manager.capacity())


# ---------------------------------------------------------------- 日志

@router.get("/logs")
async def logs(request: Request, cursor: int = 0, limit: int | None = None):
    """Gate 21G：日志查询上限跟随用户设置的日志条数上限（默认 500，范围 100~5000）。"""
    from .. import log_ring

    user = deps.actor_user(request)
    cap = log_ring.log_lines_limit_for(user["id"])
    try:
        wanted = int(limit) if limit is not None else cap
    except (TypeError, ValueError):
        wanted = cap
    payload = _tasks(request).logs(user["id"], cursor, max(1, min(wanted, cap)))
    payload["limit"] = cap
    return ok(**payload)


@router.post("/logs/clear")
async def logs_clear(request: Request):
    """Gate 14G：真正清空当前用户的全局运行日志（Web 与 App 共用）。"""
    deps.browser_guard(request)
    user = deps.actor_user(request)
    payload = _tasks(request).clear_logs(user["id"])
    db.audit("logs.clear", actor_type="user", actor_id=user["id"],
             ip=security.client_ip(request))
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
    # Gate 10H：吊销后立刻补建占位设备（与 Web /app/reconnect、/app/unbind 一致），
    # 否则重新扫码时 claim() 找不到活动设备会 400「该账号没有可用设备」。
    try:
        tunnel.allocate_port(user["id"])
    except tunnel.TunnelError as exc:
        # 端口池暂满不阻断解绑本身，重新扫码时 claim 仍会尝试补建
        logger.warning("allocate after unbind failed user=%s: %s", user["id"], exc)
    # Gate 10B：主动解绑设备 → 期望状态置 0
    try:
        desired_state.clear(user["id"])
    except Exception:  # noqa: BLE001
        pass
    db.audit("device.unbind", actor_type="user", actor_id=user["id"],
             ip=security.client_ip(request), detail="ok" if removed else "noop")
    return ok(revoked=removed)
