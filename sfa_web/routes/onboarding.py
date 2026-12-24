"""双通道新手向导接口与工具下载（Gate 7C）。

  GET  /api/v1/tools/udid-helper.zip       通道 A：下载获取 UDID 的批处理工具包（公开只读）
  POST /api/v1/onboarding/udid             通道 A：录入 64 位 UDID，触发 AGC 自动签发（幂等）
  GET  /api/v1/onboarding/status           查询本账号最近一次签发状态（?udid= 可精确查）
  GET  /api/v1/link/frp-toml               通道 B：按 local_port 生成该用户专属完整 TOML

鉴权：除 udid-helper.zip 外，其余均要求登录态或设备令牌（actor_user）。
"""
from __future__ import annotations

import urllib.parse
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from .. import (
    agc_signing,
    channels,
    db,
    frp_toml,
    installer_release,
    security,
    system_settings,
    tunnel,
    udid_helper,
)
from . import deps

router = APIRouter(prefix="/api/v1")


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message}, status_code=status)


def _helper_zip_response(request: Request) -> Response:
    """Gate 18D：下载即用工具包；已登录时动态打入 10 分钟接入码 helper-config.txt。"""
    from .install_helper import helper_zip_payload

    helper_code, api_base = helper_zip_payload(request)
    payload = udid_helper.build_zip(helper_code=helper_code, api_base=api_base)
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="sfa-udid-helper.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/tools/udid-helper.zip")
async def udid_helper_zip(request: Request):
    """下载「一键安装 + 获取 UDID」工具包（公开只读；登录态自动内置 10 分钟接入码）。"""
    return _helper_zip_response(request)


@router.get("/tools/install-helper.zip")
async def install_helper_zip(request: Request):
    """Gate 18D：别名入口，与 udid-helper.zip 同一份最新工具包（no-store）。"""
    return _helper_zip_response(request)


@router.get("/tools/install-helper.exe")
async def install_helper_exe(request: Request):
    """Gate 19A：下载 Windows 单文件绿色安装器（二进制字节零修改，SHA256 恒定）。

    - 固定路径 `<data_dir>/tools/sfa-installer-windows-amd64.exe`（可用 SFA_INSTALLER_EXE 覆盖）；
    - 登录态：动态生成 10 分钟接入码写入文件名（`星空助手一键安装_<CODE>.exe`），
      响应头带 X-File-SHA256 与 Cache-Control: no-store；
    - 未登录：仍可下载原名 `星空助手一键安装.exe`，启动后手动粘贴接入码；
    - 文件尚未放置：返回友好 404 JSON 并指引 .zip 备用包。
    """
    meta = installer_release.exe_info()
    if not meta["available"]:
        return JSONResponse(
            {"ok": False,
             "msg": "Windows 一键安装程序暂未发布，可先下载批处理工具包（.zip）使用",
             "fallback": "/api/v1/tools/install-helper.zip"},
            status_code=404,
        )
    from .install_helper import issue_for_download

    code, _api_base = issue_for_download(request, "install_helper.exe_download")
    if code:
        ascii_name = f"sfa-installer-{code}.exe"
        utf8_name = f"星空助手一键安装_{code}.exe"
    else:
        ascii_name = "sfa-installer.exe"
        utf8_name = "星空助手一键安装.exe"
    disposition = (f'attachment; filename="{ascii_name}"; '
                   f"filename*=UTF-8''{urllib.parse.quote(utf8_name)}")
    return FileResponse(
        path=str(meta["path"]),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "no-store",
            "X-File-SHA256": str(meta["sha256"]),
            "X-File-Size": str(int(meta["size"])),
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
    confirm_switch: bool = False


@router.post("/onboarding/udid")
async def onboarding_udid(request: Request, body: UdidIn):
    """录入 64 位 UDID → 触发 AGC 自动签发；未配置凭据时降级 queued_manual 并落库。

    Gate 10C：
      - 每账号限 1 个 UDID（重复提交同一 UDID 不重复扣额，提交不同 UDID 拒绝）；
      - 全局名额 100，满额拒绝并提示使用通道 B；
      - 已用 frp 通道时需 confirm_switch=true（确认后轮换 tunnel_token 并切到 app 通道）。
    """
    user = deps.actor_user(request)
    ip = security.client_ip(request)
    # Gate 13B：账号被限定仅 FRP 通道时，禁止使用通道 A（UDID 登记/切换）
    allowed = channels.allowed_channel_of(int(user["id"]))
    if allowed == "frp":
        return fail(channels.allowed_gate_message(allowed), 403)
    if not security.throttle("udid", ip, str(user["email"]), 20, 3600,
                             actor_id=int(user["id"])):
        return fail("提交过于频繁，请稍后再试", 429)
    device = tunnel.device_for(user["id"])
    clean = agc_signing.normalize_udid(body.udid)
    if not agc_signing.valid_udid(clean):
        return fail("UDID 必须是 64 位字母数字", 400)
    # 每账号限 1 个 UDID
    existing_any = db.q1(
        "SELECT udid FROM sign_requests WHERE user_id = ? ORDER BY id ASC LIMIT 1",
        (int(user["id"]),))
    if existing_any and str(existing_any["udid"]) != clean:
        return fail("每个账号只能登记 1 个 UDID", 409)
    # 100 名额：新 UDID 才占额
    quota = channels.app_quota()
    existing_udid = db.q1("SELECT 1 FROM sign_requests WHERE udid = ?", (clean,))
    if existing_udid is None and quota["app_quota_used"] >= quota["app_quota_limit"]:
        return fail("通道 A 名额已满，请使用通道 B（frp助手）", 409)
    # Gate 16C：单通道互斥 —— 已绑定其他通道需二次确认，确认后原子解绑旧通道再绑定通道 A
    if channels.switch_required(user["id"], channels.APP_CHANNEL):
        if not body.confirm_switch:
            return JSONResponse(channels.switch_payload(user["id"], channels.APP_CHANNEL),
                                status_code=409)
        channels.atomic_switch(user["id"], channels.APP_CHANNEL)
        device = tunnel.device_for(user["id"])
    else:
        channels.set_channel(user["id"], channels.APP_CHANNEL)
    try:
        result = agc_signing.submit(
            int(user["id"]), int((device or {}).get("id") or 0), clean,
        )
    except ValueError as exc:
        return fail(str(exc), 429 if "上限" in str(exc) else 400)
    db.audit("onboarding.udid", actor_type="user", actor_id=user["id"],
             detail=f"status={result.get('status')} udid={clean[:8]}…", ip=ip)
    return ok(**result, **channels.app_quota())


@router.get("/onboarding/status")
async def onboarding_status(request: Request, udid: str = ""):
    user = deps.actor_user(request)
    record = agc_signing.status_for(int(user["id"]), udid)
    allowed = channels.allowed_channel_of(int(user["id"]))
    described = dict(channels.describe(user["id"]))
    described["allowed_channel"] = allowed
    return ok(request=record, agc_configured=agc_signing.configured(),
              agc_verified=system_settings.agc_verified(),
              allowed_message=channels.allowed_gate_message(allowed),
              **channels.app_quota(), **described)


@router.get("/link/frp-toml")
async def link_frp_toml(request: Request, local_port: str = "", confirm_switch: bool = False):
    """通道 B：生成该用户专属完整 TOML（含 localPort / 独立 tunnel_token / 唯一 remotePort）。

    安全红线：只含每设备独立令牌，绝不含全局主密码；不写审计明细里的 token。
    Gate 10C：已用 App 通道时需 confirm_switch=true，确认后轮换 tunnel_token 并切到 frp 通道。
    """
    user = deps.actor_user(request)
    if not frp_toml.valid_local_port(local_port):
        return fail("无线调试端口必须是 1024~65535 的整数", 400)
    allowed = channels.allowed_channel_of(int(user["id"]))
    if allowed == "app":
        return fail(channels.allowed_gate_message(allowed), 403)
    if channels.switch_required(user["id"], channels.FRP_CHANNEL):
        if not confirm_switch:
            return JSONResponse(channels.switch_payload(user["id"], channels.FRP_CHANNEL),
                                status_code=409)
        channels.atomic_switch(user["id"], channels.FRP_CHANNEL)
    else:
        channels.set_channel(user["id"], channels.FRP_CHANNEL)
    try:
        device, token = frp_toml.ensure_token(user["id"])
    except tunnel.TunnelError as exc:
        return fail(str(exc), 409)
    text = frp_toml.render_toml(device, token, int(local_port))
    db.audit("link.frp_toml", actor_type="user", actor_id=user["id"],
             detail=f"port={int(local_port)} remote={device['remote_port']}",
             ip=security.client_ip(request))
    return ok(toml=text, masked=frp_toml.mask_toml(text),
              remote_port=int(device["remote_port"]), user=device["frp_user"],
              **channels.describe(user["id"]))
