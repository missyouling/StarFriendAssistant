"""Gate 22A：好友采集 REST API（/api/v1/collect/*，严格登录鉴权）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from .. import db, security
from ..services import friend_collect, friend_collect_runner
from . import deps
from .v1 import fail, ok

router = APIRouter(prefix="/api/v1/collect")


class CollectConfigPatch(BaseModel):
    model_config = ConfigDict(extra="allow")

    enabled: Any = None
    daily_cap: Any = None
    allow_waiting_window: Any = None
    priority_mode: Any = None
    max_visits_per_run: Any = None
    scroll_speed: Any = None
    click_interval_ms: Any = None
    # Gate 22A-v2：手动/自动互斥模式、自动策略单选、手动目标清单、好友资料采集与广场分享
    mode_type: Any = None
    auto_strategy: Any = None
    manual_targets: Any = None
    record_friend_profile: Any = None
    share_friend_to_plaza: Any = None


def _tasks(request: Request):
    return getattr(request.app.state, "tasks", None)


@router.get("/status")
async def collect_status(request: Request) -> JSONResponse:
    user = deps.require_user(request)
    try:
        state = friend_collect.status(int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    device = friend_collect_runner.device_lease_snapshot(int(user["id"]))
    state["device_busy"] = bool(device.get("busy"))
    state["device"] = device
    return ok(**state)


@router.patch("/config")
async def collect_config(request: Request, body: CollectConfigPatch) -> JSONResponse:
    user = deps.require_user(request)
    deps.browser_guard(request)
    fields = body.model_dump(exclude_unset=True)
    try:
        config = friend_collect.update_config(int(user["id"]), fields)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("friend_collect.config.update", actor_type="user",
             actor_id=int(user["id"]), target=str(user["id"]),
             detail=",".join(sorted(fields)), ip=security.client_ip(request))
    return ok(config=config)


@router.post("/start")
async def collect_start(request: Request) -> JSONResponse:
    user = deps.require_user(request)
    deps.browser_guard(request)
    manager = _tasks(request)
    try:
        result = friend_collect_runner.request_start(manager, int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("friend_collect.start", actor_type="user", actor_id=int(user["id"]),
             target=str(user["id"]),
             detail=f"started={int(bool(result.get('started')))}:{result.get('mode', '')}",
             ip=security.client_ip(request))
    return ok(result=result, **result)


@router.post("/stop")
async def collect_stop(request: Request) -> JSONResponse:
    user = deps.require_user(request)
    deps.browser_guard(request)
    manager = _tasks(request)
    try:
        result = friend_collect_runner.request_stop(manager, int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("friend_collect.stop", actor_type="user", actor_id=int(user["id"]),
             target=str(user["id"]), detail=f"stopped={int(bool(result.get('stopped')))}",
             ip=security.client_ip(request))
    return ok(result=result, **result)


@router.get("/logs")
async def collect_logs(request: Request, page: int = 1, page_size: int = 24,
                       date: str = "") -> JSONResponse:
    user = deps.require_user(request)
    try:
        data = friend_collect.list_logs(int(user["id"]), page=page,
                                        page_size=page_size, date=date)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(**data)
