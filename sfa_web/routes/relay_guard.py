"""Gate 20I：管理员「中转流量守护与自动切回」API（仅管理员可调）。

  GET  /api/admin/relay-guard/status  当前数据源 / 官方流量 / ECS 状态 / 守护状态 / 最近日志
  POST /api/admin/relay-guard/test    测试阿里云 CDT + ECS 与 Cloudflare Zone/DNS（只读，不执行动作）
  POST /api/admin/relay-guard/action  手动 fallback_origin / restore_relay（同一安全顺序）
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from .. import db, relay_guard, security
from . import deps

router = APIRouter()


class RelayGuardActionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: str = ""


@router.get("/api/admin/relay-guard/status")
async def relay_guard_status(request: Request):
    deps.require_admin(request)
    return JSONResponse({"ok": True, **relay_guard.status_snapshot()})


@router.post("/api/admin/relay-guard/test")
async def relay_guard_test(request: Request):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    result = await asyncio.to_thread(relay_guard.test_connection)
    db.audit("relay_guard.test", actor_type="user", actor_id=admin_user["id"],
             detail=f"ok={bool(result.get('ok'))}"[:200], ip=security.client_ip(request))
    return JSONResponse(result)


@router.post("/api/admin/relay-guard/action")
async def relay_guard_action(request: Request, body: RelayGuardActionIn):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    try:
        result = await asyncio.to_thread(relay_guard.manual_action, body.action,
                                         actor_id=int(admin_user["id"]))
    except ValueError as exc:
        return JSONResponse({"ok": False, "msg": str(exc)[:200]}, status_code=400)
    except Exception as exc:  # noqa: BLE001 - 返回可读错误，绝不泄露密钥
        return JSONResponse({"ok": False, "msg": f"{type(exc).__name__}: {str(exc)[:160]}"},
                            status_code=500)
    db.audit("relay_guard.action", actor_type="user", actor_id=admin_user["id"],
             detail=f"action={body.action} ok={bool(result.get('ok'))}"[:200],
             ip=security.client_ip(request))
    return JSONResponse(result)
