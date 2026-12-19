"""双通道新手向导接口与工具下载（Gate 7C）。

  GET  /api/v1/tools/udid-helper.zip       通道 A：下载获取 UDID 的批处理工具包（公开只读）
  POST /api/v1/onboarding/udid             通道 A：录入 64 位 UDID，触发 AGC 自动签发（幂等）
  GET  /api/v1/onboarding/status           查询本账号最近一次签发状态（?udid= 可精确查）
  GET  /api/v1/link/frp-toml               通道 B：按 local_port 生成该用户专属完整 TOML

鉴权：除 udid-helper.zip 外，其余均要求登录态或设备令牌（actor_user）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .. import agc_signing, db, frp_toml, security, tunnel, udid_helper
from . import deps

router = APIRouter(prefix="/api/v1")


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message}, status_code=status)


@router.get("/tools/udid-helper.zip")
async def udid_helper_zip():
    """下载「获取手机 UDID」工具包（公开只读；含批处理脚本，配置了 hdc 时一并打包 hdc/）。"""
    payload = udid_helper.build_zip()
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="sfa-udid-helper.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/onboarding/install-bat")
async def onboarding_install_bat():
    """Gate 10A：一键侧载安装脚本单独下载（公开只读；脚本内无任何凭据）。"""
    return Response(
        content=udid_helper.install_bat_bytes(),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": (
                'attachment; filename="install-xingkong-assistant.bat"; '
                "filename*=UTF-8''%E4%B8%80%E9%94%AE%E5%AE%89%E8%A3%85%E6%98%9F%E7%A9%BA%E5%8A%A9%E6%89%8B.bat"
            ),
            "Cache-Control": "no-store",
        },
    )


class UdidIn(BaseModel):
    # 长度/字符集由 handler 统一校验并返回 400 + 可读提示（不交给 pydantic 出 422）
    udid: str = Field(default="", max_length=256)


@router.post("/onboarding/udid")
async def onboarding_udid(request: Request, body: UdidIn):
    """录入 64 位 UDID → 触发 AGC 自动签发；未配置凭据时降级 queued_manual 并落库。"""
    user = deps.actor_user(request)
    device = tunnel.device_for(user["id"])
    clean = agc_signing.normalize_udid(body.udid)
    if not agc_signing.valid_udid(clean):
        return fail("UDID 必须是 64 位字母数字", 400)
    try:
        result = agc_signing.submit(
            int(user["id"]), int((device or {}).get("id") or 0), clean,
        )
    except ValueError as exc:
        return fail(str(exc), 429 if "上限" in str(exc) else 400)
    db.audit("onboarding.udid", actor_type="user", actor_id=user["id"],
             detail=f"status={result.get('status')} udid={clean[:8]}…",
             ip=security.client_ip(request))
    return ok(**result)


@router.get("/onboarding/status")
async def onboarding_status(request: Request, udid: str = ""):
    user = deps.actor_user(request)
    record = agc_signing.status_for(int(user["id"]), udid)
    return ok(request=record, agc_configured=agc_signing.configured())


@router.get("/link/frp-toml")
async def link_frp_toml(request: Request, local_port: str = ""):
    """通道 B：生成该用户专属完整 TOML（含 localPort / 独立 tunnel_token / 唯一 remotePort）。

    安全红线：只含每设备独立令牌，绝不含全局主密码；不写审计明细里的 token。
    """
    user = deps.actor_user(request)
    if not frp_toml.valid_local_port(local_port):
        return fail("无线调试端口必须是 1024~65535 的整数", 400)
    try:
        device, token = frp_toml.ensure_token(user["id"])
    except tunnel.TunnelError as exc:
        return fail(str(exc), 409)
    text = frp_toml.render_toml(device, token, int(local_port))
    db.audit("link.frp_toml", actor_type="user", actor_id=user["id"],
             detail=f"port={int(local_port)} remote={device['remote_port']}",
             ip=security.client_ip(request))
    return ok(toml=text, masked=frp_toml.mask_toml(text),
              remote_port=int(device["remote_port"]), user=device["frp_user"])
