"""Gate 12E：CF-Server-Monitor 监控只读代理与管理员测试接口。

  GET  /api/monitor/cf                 所有已登录用户：实时快照 + 历史序列（30 秒缓存）
  POST /api/v1/admin/settings/cf/test  管理员：测试连接并返回节点名称
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import cf_monitor, db, security
from . import deps

router = APIRouter()


def _ok(**payload) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def _fail(message: str, status: int = 400, **payload) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message, **payload}, status_code=status)


@router.get("/api/monitor/cf")
async def monitor_cf(request: Request, hours: str = ""):
    """所有已登录用户可读；未启用或未配置时直接返回 {"enabled": false}。"""
    deps.actor_user(request)
    payload = await asyncio.to_thread(cf_monitor.fetch_payload, hours)
    return JSONResponse(payload)


@router.post("/api/v1/admin/settings/cf/test")
async def test_cf_monitor(request: Request):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    result = await asyncio.to_thread(cf_monitor.test_connection)
    db.audit("system_settings.cf_test", actor_type="user", actor_id=admin_user["id"],
             detail=f"ok={bool(result.get('ok'))}"[:200], ip=security.client_ip(request))
    relay_fields = {
        "relay_configured": bool(result.get("relay_configured")),
        "relay_online": bool(result.get("relay_online")),
        "relay_name": str(result.get("relay_name") or ""),
        "relay_msg": str(result.get("relay_msg") or ""),
    }
    if not result.get("ok"):
        return _fail(str(result.get("msg") or "连接失败"), 400,
                     server_name=result.get("server_name", ""),
                     latency_ms=int(result.get("latency_ms") or 0),
                     **relay_fields)
    return _ok(server_name=result.get("server_name", ""),
               latency_ms=int(result.get("latency_ms") or 0),
               history_points=int(result.get("history_points") or 0),
               msg=str(result.get("msg") or "连接成功"),
               **relay_fields)
