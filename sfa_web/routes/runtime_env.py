"""Gate 17A：`.env` 运行配置可视化接口（仅管理员）。

  GET   /api/v1/admin/runtime-env         三张卡片数据（可热改 / 只读基线 / 生效来源）
  POST  /api/v1/admin/runtime-env/check   干跑预检（不落盘，返回错误与 frps 待同步片段）
  PATCH /api/v1/admin/runtime-env         校验并写入 `.env`（原子替换 + 快照 + 审计，不重启容器）
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import db, security
from ..services import runtime_env
from . import deps

router = APIRouter()


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400, **payload: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message, **payload}, status_code=status)


class RuntimeEnvIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    values: dict[str, Any] = Field(default_factory=dict)


@router.get("/api/v1/admin/runtime-env")
async def get_runtime_env(request: Request):
    deps.require_admin(request)
    data = await asyncio.to_thread(runtime_env.snapshot)
    return ok(**data)


@router.post("/api/v1/admin/runtime-env/check")
async def check_runtime_env(request: Request, body: RuntimeEnvIn):
    deps.require_admin(request)
    deps.browser_guard(request)
    try:
        result = await asyncio.to_thread(runtime_env.precheck, dict(body.values))
    except runtime_env.RuntimeEnvError as exc:
        return fail(str(exc), exc.status, errors=exc.errors, conflicts=exc.conflicts)
    return ok(**result)


@router.patch("/api/v1/admin/runtime-env")
async def patch_runtime_env(request: Request, body: RuntimeEnvIn):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("runtime-env-write", security.client_ip(request),
                             str(admin_user["email"]), 30, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    try:
        result = await asyncio.to_thread(runtime_env.apply, dict(body.values),
                                         actor_id=int(admin_user["id"]))
    except runtime_env.RuntimeEnvError as exc:
        return fail(str(exc), exc.status, errors=exc.errors, conflicts=exc.conflicts)
    db.audit("runtime_env.patch", actor_type="user", actor_id=int(admin_user["id"]),
             detail=f"keys={','.join(result.get('applied') or [])[:180]}")
    msg = "已写入并生效" if result.get("applied") else "没有需要保存的修改"
    if result.get("reload_required"):
        msg = "已写入 .env；端口池变更还需同步宿主机 frps.toml 并重启 frps"
    return ok(**result, msg=msg)
