"""Gate 9A 设置接口：用户设置（全员）与系统设置/邀请码（仅管理员）。

  GET   /api/v1/settings/user       读用户设置（默认值 + revision）
  PATCH /api/v1/settings/user       部分字段合并 + LWW；EventBus 广播 user_settings_updated
  GET   /api/v1/admin/settings      管理员：系统设置安全视图（密钥只返回掩码）
  PATCH /api/v1/admin/settings      管理员：保存 VLM / SMTP / 注册策略（空密钥不覆盖）
  POST  /api/v1/admin/settings/vlm/test   最小请求测试云端视觉模型连通性
  POST  /api/v1/admin/settings/smtp/test  发送测试邮件
  POST  /api/v1/admin/settings/agc/discover-profiles  Gate 12F：查询 AGC 调试 Profile 列表
  GET   /api/v1/admin/invites       邀请码列表（状态徽标）
  POST  /api/v1/admin/invites       批量生成邀请码（1~20）
  DELETE /api/v1/admin/invites/{code} 撤销邀请码
  DELETE /api/v1/admin/invites/{code}/purge 单条删除（仅已过期/已撤销/已用完）
  POST  /api/v1/admin/invites/purge 一键清除已过期/已撤销/已用完邀请码
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import (
    admin,
    agc_signing,
    cloud_vlm,
    db,
    events,
    mailer,
    notifier,
    security,
    system_settings,
    user_settings,
)
from . import deps

router = APIRouter(prefix="/api/v1")


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400, **payload: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message, **payload}, status_code=status)


# ---------------------------------------------------------------- 用户设置

class UserSettingsPatch(BaseModel):
    model_config = ConfigDict(extra="allow")

    client_id: str = Field(default="", max_length=64)
    source: str = Field(default="", max_length=16)


@router.get("/settings/user")
async def get_user_settings(request: Request):
    """当前账号的用户设置（Web Cookie / App 设备令牌均可读）。

    Gate 10C：顺带懒签发并返回该账号的专属一次性邀请码（已用完即失效）。
    """
    user = deps.actor_user(request)
    record = user_settings.get(user["id"])
    try:
        personal = admin.personal_invite(user["id"])
    except Exception:  # noqa: BLE001 - 专属邀请码异常不影响设置读取
        personal = {"code": "", "status": "active", "status_label": "未使用"}
    return ok(settings=record["settings"], value=record["settings"],
              revision=record["revision"], updated_at=record["updated_at"],
              updated_by=record["updated_by"], personal_invite=personal,
              # Gate 12B：邮件通知订阅 —— SMTP 是否已配置（前端据此提示「管理员未配置 SMTP」）
              smtp_ready=notifier.smtp_ready())


@router.patch("/settings/user")
async def patch_user_settings(request: Request, body: UserSettingsPatch):
    deps.browser_guard(request)
    user = deps.actor_user(request)
    values = body.model_dump(exclude_unset=True)
    client_id = str(values.pop("client_id", "") or "")
    declared = str(values.pop("source", "") or "").strip().lower()
    source = (declared or ("app" if security.bearer_token(request) else "web"))[:16]
    try:
        record = user_settings.patch(user["id"], values, source=source)
    except ValueError as exc:
        return fail(str(exc), 400)
    payload = {
        "type": "user_settings_updated",
        "settings": record["settings"],
        "value": record["settings"],
        "revision": record["revision"],
        "updated_by": record["updated_by"],
        "source": source,
        "updated_at": record["updated_at"],
        "origin_client_id": client_id[:64],
    }
    events.publish(user["id"], payload)
    db.audit("user_settings.save", actor_type="user", actor_id=user["id"],
             detail=",".join(sorted(k for k in values if k != "client_id")),
             ip=security.client_ip(request))
    return ok(settings=record["settings"], value=record["settings"],
              revision=record["revision"], updated_at=record["updated_at"],
              updated_by=record["updated_by"])


# ---------------------------------------------------------------- 系统设置（管理员）

class AdminSettingsPatch(BaseModel):
    model_config = ConfigDict(extra="allow")


@router.get("/admin/settings")
async def get_admin_settings(request: Request):
    deps.require_admin(request)
    return ok(settings=system_settings.public_safe(), presets=system_settings.VLM_PRESETS)


@router.patch("/admin/settings")
async def patch_admin_settings(request: Request, body: AdminSettingsPatch):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    values = body.model_dump(exclude_unset=True)
    try:
        system_settings.update(values, actor_id=int(admin_user["id"]), source="admin")
    except ValueError as exc:
        return fail(str(exc), 400)
    changed = [key for key in values if key in system_settings.DEFAULTS]
    db.audit("system_settings.save", actor_type="user", actor_id=admin_user["id"],
             detail=",".join(sorted(changed)), ip=security.client_ip(request))
    return ok(settings=system_settings.public_safe(), presets=system_settings.VLM_PRESETS)


@router.post("/admin/settings/vlm/test")
async def test_vlm(request: Request):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    endpoint = system_settings.cloud_model_endpoint()
    if endpoint is None:
        return fail("云端视觉模型未启用或配置不完整（Base URL / API Key / Model）", 400)
    result = await asyncio.to_thread(cloud_vlm.test_connection, endpoint)
    db.audit("system_settings.vlm_test", actor_type="user", actor_id=admin_user["id"],
             detail=f"ok={bool(result.get('ok'))} model={endpoint.get('model', '')}"[:200],
             ip=security.client_ip(request))
    return JSONResponse({"ok": bool(result.get("ok")),
                         "connected": bool(result.get("connected")),
                         "latency_ms": int(result.get("latency_ms") or 0),
                         "model": result.get("model", ""),
                         "msg": result.get("msg", "连接成功" if result.get("ok") else "连接失败")})


class AgcDiscoverIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    client_id: str = Field(default="", max_length=128)
    client_secret: str = Field(default="", max_length=512)
    app_id: str = Field(default="", max_length=64)
    api_base: str = Field(default="", max_length=256)
    token_url: str = Field(default="", max_length=256)
    api_base_url: str = Field(default="", max_length=256)
    tokenUrl: str = Field(default="", max_length=256)
    apiBase: str = Field(default="", max_length=256)


@router.post("/admin/settings/agc/discover-profiles")
async def discover_agc_profiles(request: Request, body: AgcDiscoverIn | None = None):
    """Gate 12F：管理员用已保存（或请求体传入）的 AGC 凭据查询 Profile 列表。

    返回精简列表 [{id, name, cert_name, type, device_count, expire_time}]；
    失败给出可读原因，绝不泄露 Client Secret / Token。
    """
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    overrides = body.model_dump(exclude_unset=True) if body is not None else {}
    try:
        items = await asyncio.to_thread(agc_signing.discover_profiles, overrides)
    except agc_signing.AgcError as exc:
        db.audit("system_settings.agc_discover", actor_type="user", actor_id=admin_user["id"],
                 detail=f"ok=False {str(exc)[:120]}", ip=security.client_ip(request))
        return fail(str(exc), 400)
    except Exception as exc:  # noqa: BLE001 - 未知异常同样脱敏
        return fail(agc_signing._sanitize_error(f"{type(exc).__name__}: {exc}"), 400)
    db.audit("system_settings.agc_discover", actor_type="user", actor_id=admin_user["id"],
             detail=f"ok=True count={len(items)}", ip=security.client_ip(request))
    return ok(profiles=items, total=len(items))


class SmtpTestIn(BaseModel):
    to: str = Field(default="", max_length=254)
    email: str = Field(default="", max_length=254)


@router.post("/admin/settings/smtp/test")
async def test_smtp(request: Request, body: SmtpTestIn):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    recipient = security.normalize_email(body.to or body.email)
    if not security.valid_email(recipient):
        return fail("请输入有效的收件邮箱", 400)
    try:
        await asyncio.to_thread(mailer.send_test, recipient)
    except ValueError as exc:
        return fail(str(exc), 400)
    except Exception as exc:  # noqa: BLE001 - smtplib 认证/网络错误都转成可读消息
        return fail(f"测试邮件发送失败：{type(exc).__name__}: {exc}", 400)
    db.audit("system_settings.smtp_test", actor_type="user", actor_id=admin_user["id"],
             target=security.mask_email(recipient), ip=security.client_ip(request))
    return ok(sent=True, to=recipient, msg=f"测试邮件已发送至 {recipient}")


# ---------------------------------------------------------------- 邀请码管理（管理员）

class InviteCreateIn(BaseModel):
    count: int = Field(default=1, ge=1, le=20)
    max_uses: int = Field(default=1, ge=1, le=1000)
    days: int = Field(default=7, ge=0, le=3650)  # 0 = 永久有效
    note: str = Field(default="", max_length=120)


@router.get("/admin/invites")
async def list_invites(request: Request, status: str = "", source: str = ""):
    deps.require_admin(request)
    items = admin.list_invites(limit=200, status=status, source=source)
    return ok(items=items, total=len(items), summary=admin.invite_summary(),
              tree=admin.invite_tree())


@router.get("/admin/invites/tree")
async def invite_tree(request: Request):
    deps.require_admin(request)
    return ok(tree=admin.invite_tree(), summary=admin.invite_summary())


@router.post("/admin/invites")
async def create_invites(request: Request, body: InviteCreateIn):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    items = admin.create_invites(
        count=body.count, max_uses=body.max_uses, days=body.days,
        note=body.note, created_by=int(admin_user["id"]),
    )
    db.audit("invite.create", actor_type="user", actor_id=admin_user["id"],
             detail=f"count={len(items)} uses={body.max_uses} days={body.days}",
             ip=security.client_ip(request))
    return ok(items=items, created=len(items))


@router.delete("/admin/invites/{code}")
async def revoke_invite(request: Request, code: str):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not admin.revoke_invite(code):
        return fail("邀请码不存在", 404)
    db.audit("invite.revoke", actor_type="user", actor_id=admin_user["id"],
             target=code[:64], ip=security.client_ip(request))
    return ok(revoked=True, code=code)


@router.post("/admin/invites/purge")
async def purge_invites(request: Request):
    """Gate 12C：一键清除已过期 / 已撤销 / 已用完的邀请码（可用邀请码绝不触碰）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    result = admin.purge_invites()
    db.audit("invite.purge", actor_type="user", actor_id=admin_user["id"],
             detail=(f"deleted={result['deleted']} expired={result['expired']} "
                     f"revoked={result['revoked']} used={result['used']}"),
             ip=security.client_ip(request))
    return ok(**result, msg=(f"已清除 {result['deleted']} 个失效邀请码" if result["deleted"]
                             else "没有可清除的失效邀请码"))


@router.delete("/admin/invites/{code}/purge")
async def delete_invite(request: Request, code: str):
    """Gate 12C：单条删除已过期 / 已撤销 / 已用完的邀请码（可用码需先撤销）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    deleted, reason = admin.delete_invite(code)
    if not deleted:
        if reason == "not_found":
            return fail("邀请码不存在", 404)
        return fail("该邀请码仍可用，请先撤销后再删除", 400)
    db.audit("invite.delete", actor_type="user", actor_id=admin_user["id"],
             target=code[:64], detail=f"status={reason}", ip=security.client_ip(request))
    return ok(deleted=True, code=code, status=reason)
