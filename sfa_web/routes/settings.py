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

Gate 14A 新增（仅管理员）：
  GET   /api/v1/admin/users                用户管理列表 + 4 张汇总 KPI + 裂变树
  GET   /api/v1/admin/users/tree           裂变树视图
  GET   /api/v1/admin/users/{uid}          用户详情抽屉（指标/设备/封禁历史/下游/AI 缓存）
  POST  /api/v1/admin/users/{uid}/ban      封禁（1 天 / 3 天 / 30 天 / 永久）
  POST  /api/v1/admin/users/{uid}/unban    手动启封
  POST  /api/v1/admin/users/{uid}/ai-diagnose  AI 异常诊断（缓存落库）
  DELETE /api/v1/admin/users/{uid}          Gate 14D：彻底删除用户及全部关联数据

Gate 14B 新增（仅管理员）：
  POST  /api/v1/admin/settings/s3/test     S3 探针上传/读取/删除测试
  POST  /api/v1/admin/chat/cleanup         立即清理过期聊天记录与媒体文件
  GET   /api/v1/admin/chat/retention        读取当前聊天保留天数与自动清理周期
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import (
    admin,
    agc_signing,
    anomaly,
    channels,
    chat,
    chat_guard,
    cloud_vlm,
    codes,
    config,
    db,
    events,
    mailer,
    maintenance,
    moderation,
    notifier,
    s3_storage,
    security,
    system_settings,
    user_admin,
    user_settings,
)
from . import deps

router = APIRouter(prefix="/api/v1")


def ok(**payload: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **payload})


def fail(message: str, status: int = 400, **payload: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "msg": message, **payload}, status_code=status)


def _smtp_channel_state() -> dict[str, Any]:
    """Gate 17B：邮件通知卡「发信通道」只读状态（仅主机/端口，绝不含凭据）。"""
    state: dict[str, Any] = {"ready": False, "host": "", "port": 0}
    try:
        if not notifier.smtp_ready():
            return state
        smtp = system_settings.smtp_settings()
        state["ready"] = True
        state["host"] = str(smtp.get("host") or "").strip()
        state["port"] = int(smtp.get("port") or 465)
    except Exception:  # noqa: BLE001 - 状态读取失败按未配置展示，不阻断设置读取
        return {"ready": False, "host": "", "port": 0}
    return state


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
              smtp_ready=notifier.smtp_ready(),
              # Gate 17B：普通用户也能在「邮件通知」卡看到发信通道真实状态（只读摘要）
              smtp=_smtp_channel_state(),
              # Gate 13B：账号与安全（当前邮箱 / 角色 / 允许通道 / 管理员是否有密码）
              account={
                  "email": str(user["email"] or ""),
                  "role": str(user["role"] or "user"),
                  "allowed_channel": channels.allowed_channel_of(int(user["id"])),
                  "is_admin": str(user["role"] or "") == "admin",
                  "is_initial_admin": bool(int(user.get("is_initial_admin") or 0)),
                  "has_password": bool(str(user.get("password_hash") or "")),
              })


@router.get("/invite/personal")
async def personal_invite_info(request: Request):
    """Gate 16B：当前账号专属邀请码（服务状态页「设备信息」胶囊一键复制；懒签发幂等）。"""
    user = deps.actor_user(request)
    try:
        info = admin.personal_invite(int(user["id"]))
    except Exception:  # noqa: BLE001 - 签发异常按空码返回，不阻断状态页
        info = {"code": "", "status": "active", "status_label": "未使用"}
    return ok(personal_invite=info, code=str(info.get("code") or ""),
              used=str(info.get("status") or "") == "used",
              status=str(info.get("status") or "active"),
              status_label=str(info.get("status_label") or ""))


@router.patch("/settings/user")
async def patch_user_settings(request: Request, body: UserSettingsPatch):
    deps.browser_guard(request)
    user = deps.actor_user(request)
    values = body.model_dump(exclude_unset=True)
    client_id = str(values.pop("client_id", "") or "")
    declared = str(values.pop("source", "") or "").strip().lower()
    source = (declared or ("app" if security.bearer_token(request) else "web"))[:16]
    # Gate 17C：「邀请码管理」是管理员专属菜单，普通用户不可写入该偏好（隔离）
    is_admin = str(user.get("role") or "") == "admin"
    if not is_admin:
        values.pop("show_invites_nav", None)
    # Gate 21H：运行日志条数上限（100~5000，默认 500）仅管理员可修改；普通用户保留只读查询
    if "log_lines_limit" in values and not is_admin:
        return fail("仅管理员可修改运行日志条数上限", 403)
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
    return ok(settings=system_settings.public_safe(), presets=system_settings.VLM_PRESETS,
              model_providers=system_settings.MODEL_PROVIDERS,
              s3_presets=s3_storage.PROVIDER_PRESETS,
              chat_retention_choices=list(system_settings.CHAT_RETENTION_CHOICES),
              chat_cleanup_interval_choices=list(system_settings.CHAT_CLEANUP_INTERVAL_CHOICES))


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


async def _disconnect_chat_non_exempt() -> int:
    """维护开启时断开非豁免用户的聊天 WebSocket（静默失败不影响状态切换）。"""
    try:
        from . import chat as chat_routes

        return await chat_routes.hub.disconnect_non_exempt()
    except Exception:  # noqa: BLE001
        return 0


@router.patch("/admin/settings")
async def patch_admin_settings(request: Request, body: AdminSettingsPatch):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    values = body.model_dump(exclude_unset=True)
    # Gate 13C：维护模式开关走状态机（落库 + 断隧道 + 暂停任务 + 通知），不直接裸写字段
    maintenance_keys = {"maintenance_enabled", "maintenance_resume_at", "maintenance_message",
                        "maintenance_exempt_admin_device", "maintenance_notify"}
    maint_patch = {k: values.pop(k) for k in list(values) if k in maintenance_keys}
    try:
        if maint_patch:
            current = maintenance.state()
            resume_at = maint_patch.get("maintenance_resume_at", current["resume_at"])
            message = maint_patch.get("maintenance_message", current["message"])
            exempt = _truthy(maint_patch.get("maintenance_exempt_admin_device", current["exempt_admin_device"]))
            notify = _truthy(maint_patch.get("maintenance_notify", False))
            enabled_now = _truthy(maint_patch.get("maintenance_enabled", current["enabled"]))
            if enabled_now:
                maintenance.enable(int(admin_user["id"]), resume_at=str(
                    resume_at or ""), message=str(message or ""),
                    exempt_admin_device=exempt, notify=notify)
                await _disconnect_chat_non_exempt()
            elif current["enabled"]:
                maintenance.disable(int(admin_user["id"]), notify=notify)
            else:
                # 未开启维护时只保存说明 / 恢复时间 / 豁免开关
                system_settings.update(
                    {"maintenance_resume_at": resume_at, "maintenance_message": message,
                     "maintenance_exempt_admin_device": exempt},
                    actor_id=int(admin_user["id"]), source="admin")
        if values:
            system_settings.update(values, actor_id=int(admin_user["id"]), source="admin")
    except ValueError as exc:
        return fail(str(exc), 400)
    changed = [key for key in (*values, *maint_patch) if key in system_settings.DEFAULTS]
    # Gate 20I-Hotfix：保存守护启用 / 凭据后异步即时拉取一次官方 CDT 流量，无需等下一轮轮询
    if any(key in values for key in ("relay_guard_enabled", "relay_guard_aliyun_ak",
                                     "relay_guard_aliyun_sk")):
        try:
            from .. import relay_guard

            relay_guard.schedule_refresh()
        except Exception:  # noqa: BLE001 - 后台刷新失败不影响保存结果
            pass
    db.audit("system_settings.save", actor_type="user", actor_id=admin_user["id"],
             detail=",".join(sorted(changed)), ip=security.client_ip(request))
    return ok(settings=system_settings.public_safe(), presets=system_settings.VLM_PRESETS,
              model_providers=system_settings.MODEL_PROVIDERS,
              s3_presets=s3_storage.PROVIDER_PRESETS,
              chat_retention_choices=list(system_settings.CHAT_RETENTION_CHOICES),
              chat_cleanup_interval_choices=list(system_settings.CHAT_CLEANUP_INTERVAL_CHOICES))


# ---------------------------------------------------------------- Gate 13C：系统维护模式


class MaintenanceStartIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    resume_at: str = Field(default="", max_length=32)
    message: str = Field(default="", max_length=300)
    exempt_admin_device: bool = True
    notify: bool = True


class MaintenanceStopIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    notify: bool = True


@router.post("/admin/maintenance/start")
async def admin_maintenance_start(request: Request, body: MaintenanceStartIn):
    """开启维护模式（仅管理员）：断隧道 + 暂停任务（保留期望状态）+ 可选异步群发通知。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    try:
        snapshot = await asyncio.to_thread(
            maintenance.enable, int(admin_user["id"]), resume_at=body.resume_at,
            message=body.message, exempt_admin_device=body.exempt_admin_device,
            notify=body.notify)
    except ValueError as exc:
        return fail(str(exc), 400)
    closed = await _disconnect_chat_non_exempt()
    return ok(state=snapshot, chat_closed=closed, settings=system_settings.public_safe())


@router.post("/admin/maintenance/stop")
async def admin_maintenance_stop(request: Request, body: MaintenanceStopIn | None = None):
    """结束维护模式（仅管理员）：恢复隧道接入与任务对账，可选发送恢复通知。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    notify = True if body is None else bool(body.notify)
    snapshot = await asyncio.to_thread(maintenance.disable, int(admin_user["id"]), notify=notify)
    return ok(state=snapshot, settings=system_settings.public_safe())


@router.post("/admin/settings/s3/test")
async def test_s3(request: Request, body: dict[str, Any] | None = None):
    """Gate 14B：S3 连接测试（实际 PUT/GET/DELETE 探针对象）；请求体可覆盖未保存字段。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    cfg = s3_storage.config()
    overrides = body if isinstance(body, dict) else {}
    for key, field in (("endpoint", "s3_endpoint"), ("region", "s3_region"),
                       ("bucket", "s3_bucket"), ("access_key_id", "s3_access_key_id"),
                       ("secret_access_key", "s3_secret_access_key"),
                       ("provider", "s3_provider")):
        value = overrides.get(field, overrides.get(key))
        if isinstance(value, str) and value.strip():
            cfg[key] = value.strip()
    if "s3_path_style" in overrides or "path_style" in overrides:
        cfg["path_style"] = bool(overrides.get("s3_path_style", overrides.get("path_style")))
    result = await asyncio.to_thread(s3_storage.test_connection, cfg)
    db.audit("system_settings.s3_test", actor_type="user", actor_id=int(admin_user["id"]),
             detail=f"ok={bool(result.get('ok'))} provider={cfg.get('provider', '')}"[:200],
             ip=security.client_ip(request))
    if not result.get("ok"):
        return fail(str(result.get("msg") or "S3 连接失败"), 400, **{k: v for k, v in result.items() if k not in {"ok", "msg"}})
    return ok(**{k: v for k, v in result.items() if k != "ok"})


@router.post("/admin/chat/cleanup")
async def admin_chat_cleanup(request: Request):
    """Gate 14B：立即清理过期聊天记录（按保留天数）并同步删除 S3 对象 / 本地图片。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    result = await asyncio.to_thread(chat.cleanup_expired)
    db.audit("chat.cleanup.manual", actor_type="user", actor_id=int(admin_user["id"]),
             detail=f"messages={result['deleted_messages']} media={result['deleted_media']}",
             ip=security.client_ip(request))
    return ok(**result, msg=(f"已清理 {result['deleted_messages']} 条过期消息、"
                             f"{result['deleted_media']} 个媒体文件"
                             if result["deleted_messages"] or result["deleted_media"]
                             else "没有需要清理的过期聊天记录"))


@router.get("/admin/chat/retention")
async def admin_chat_retention(request: Request):
    """Gate 14B：读取聊天清理规则（保留天数 / 自动清理周期 / 上次清理时间）。"""
    deps.require_admin(request)
    eff = system_settings.effective()
    return ok(retention_days=int(eff.get("chat_retention_days") or 3),
              cleanup_interval_days=int(eff.get("chat_cleanup_interval_days") or 3),
              last_cleanup_at=int(db.setting("chat_last_cleanup_at", "0") or 0),
              choices=list(system_settings.CHAT_RETENTION_CHOICES),
              interval_choices=list(system_settings.CHAT_CLEANUP_INTERVAL_CHOICES))


class VisionModelsIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str = Field(default="primary", max_length=16)
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=512)


@router.post("/admin/settings/vision/models")
async def vision_models(request: Request, body: VisionModelsIn | None = None):
    """Gate 16A：管理员代理拉取视觉模型列表（GET {base_url}/models）。

    - api_key 留空时自动复用库中已加密保存的对应角色 Key（primary / fallback）；
    - 支持尚未保存的 base_url + api_key 草稿测试；上游异常返回友好中文提示。
    """
    deps.require_admin(request)
    deps.browser_guard(request)
    payload = body or VisionModelsIn()
    role = "fallback" if str(payload.role or "").strip().lower() == "fallback" else "primary"
    cfg = system_settings.vision_role_config(role)
    base = (str(payload.base_url or "").strip() or str(cfg.get("base_url") or "")).rstrip("/")
    key = str(payload.api_key or "").strip() or str(cfg.get("api_key") or "").strip()
    if not base.startswith(("http://", "https://")):
        return fail("请先填写有效的 Base URL（http:// 或 https:// 开头）", 400, role=role, models=[])
    if not key:
        return fail("请先填写 API Key", 400, role=role, models=[])
    try:
        models = await asyncio.to_thread(cloud_vlm.list_models, base, key)
    except cloud_vlm.CloudVlmError as exc:
        return fail(f"获取模型列表失败：{exc}", 400, role=role, models=[])
    except Exception as exc:  # noqa: BLE001 - 上游异常统一转友好提示
        return fail(f"获取模型列表失败：{type(exc).__name__}: {exc}", 400, role=role, models=[])
    return ok(role=role, base_url=base, models=models)


@router.post("/admin/settings/vlm/test")
async def test_vlm(request: Request, body: dict[str, Any] | None = None):
    """Gate 14H / Gate 16A / Gate 23A：按 target=primary|fallback 探测主/备模型连通性。

    · 请求体带草稿参数（base_url / api_key / model）时按弹窗内未保存的草稿实时探测，
      api_key 留空自动复用已保存密钥，不污染已保存的测试状态灯；
    · 不带草稿参数时保持旧行为：探测已启用的已保存配置并持久化最近一次测试状态与延迟。
    """
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    payload = body or {}
    target = "fallback" if str(payload.get("target") or payload.get("role") or "").strip() == "fallback" else "primary"
    draft_keys = ("base_url", "api_key", "model")
    is_draft = any(str(payload.get(key) or "").strip() for key in draft_keys)
    if is_draft:
        stored = system_settings.vision_role_config(target)
        base = str(payload.get("base_url") or "").strip().rstrip("/") or str(stored.get("base_url") or "")
        key = str(payload.get("api_key") or "").strip() or str(stored.get("api_key") or "")
        model = str(payload.get("model") or "").strip() or str(stored.get("model") or "")
        if not base.startswith(("http://", "https://")):
            return fail("请先填写有效的 Base URL（http:// 或 https:// 开头）", 400, target=target)
        if not key:
            return fail("请先填写 API Key", 400, target=target)
        if not model:
            return fail("请先填写模型名称", 400, target=target)
        try:
            timeout = int(payload.get("timeout") or stored.get("timeout") or 30)
        except (TypeError, ValueError):
            timeout = 30
        endpoint = {"provider": str(payload.get("provider") or stored.get("provider") or ""),
                    "base_url": base, "api_key": key, "model": model,
                    "timeout": max(5, min(120, timeout))}
    else:
        if target == "fallback":
            endpoint = system_settings.vision_fallback_endpoint()
            missing_msg = "备用视觉模型未启用或配置不完整（Base URL / API Key / Model）"
        else:
            endpoint = system_settings.cloud_model_endpoint()
            missing_msg = "云端视觉模型未启用或配置不完整（Base URL / API Key / Model）"
        if endpoint is None:
            return fail(missing_msg, 400, target=target)
    result = await asyncio.to_thread(cloud_vlm.test_connection, endpoint)
    if not is_draft:
        # Gate 16A：持久化最近一次测试结果（状态灯在刷新页面后仍可展示绿/红/灰）
        try:
            system_settings.record_vision_test(target, bool(result.get("ok")),
                                               int(result.get("latency_ms") or 0))
        except Exception:  # noqa: BLE001 - 状态持久化失败不影响测试结果返回
            pass
    db.audit("system_settings.vlm_test", actor_type="user", actor_id=admin_user["id"],
             detail=f"target={target} draft={is_draft} ok={bool(result.get('ok'))} model={endpoint.get('model', '')}"[:200],
             ip=security.client_ip(request))
    return JSONResponse({"ok": bool(result.get("ok")),
                         "target": target,
                         "draft": is_draft,
                         "connected": bool(result.get("connected")),
                         "latency_ms": int(result.get("latency_ms") or 0),
                         "model": result.get("model", ""),
                         "msg": result.get("msg", "连接成功" if result.get("ok") else "连接失败")})


# ---------------------------------------------------------------- Gate 23A：主备模型互换 / 清空
@router.post("/admin/settings/vision/swap")
async def swap_vision_roles(request: Request):
    """一键互换主模型与备用模型槽位（配置、密钥、启用状态整组互换）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    system_settings.swap_vision_roles(actor=str(admin_user["id"]))
    db.audit("system_settings.vision_swap", actor_type="user", actor_id=admin_user["id"],
             detail="swap primary/fallback", ip=security.client_ip(request))
    return ok(settings=system_settings.public_safe(),
              model_providers=system_settings.MODEL_PROVIDERS,
              presets=system_settings.VLM_PRESETS)


class VisionClearIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str = Field(default="primary", max_length=16)


@router.post("/admin/settings/vision/clear")
async def clear_vision_role(request: Request, body: VisionClearIn | None = None):
    """清空删除主模型 / 备用模型槽位（含密钥、启用状态与测试状态）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    role = "fallback" if str((body or VisionClearIn()).role or "").strip().lower() == "fallback" else "primary"
    system_settings.clear_vision_role(role, actor=str(admin_user["id"]))
    db.audit("system_settings.vision_clear", actor_type="user", actor_id=admin_user["id"],
             detail=f"role={role}", ip=security.client_ip(request))
    return ok(role=role, settings=system_settings.public_safe(),
              model_providers=system_settings.MODEL_PROVIDERS,
              presets=system_settings.VLM_PRESETS)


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


class ChangeEmailRequestIn(BaseModel):
    new_email: str = Field(default="", max_length=254)


class ChangeEmailConfirmIn(BaseModel):
    new_email: str = Field(default="", max_length=254)
    code: str = Field(default="", max_length=12)
    new_password: str = Field(default="", max_length=128)


class ChangePasswordIn(BaseModel):
    old_password: str = Field(default="", max_length=128)
    new_password: str = Field(default="", max_length=128)
    # Gate 16C：二次确认密码（与 new_password 不一致返回 400）
    confirm_password: str = Field(default="", max_length=128)


@router.post("/settings/user/email/code")
async def request_email_change_code(request: Request, body: ChangeEmailRequestIn):
    """Gate 13B：向新邮箱发送修改登录邮箱的 6 位验证码（校验格式/未占用/限频）。"""
    deps.browser_guard(request)
    user = deps.actor_user(request)
    new_email = security.normalize_email(body.new_email)
    if not security.valid_email(new_email):
        return fail("新邮箱格式不正确", 400)
    if new_email == security.normalize_email(str(user["email"] or "")):
        return fail("新邮箱与当前登录邮箱相同", 400)
    if db.q1("SELECT 1 FROM users WHERE email = ?", (new_email,)):
        return fail("该邮箱已被占用", 409)
    ip = security.client_ip(request)
    if not security.throttle("change-email-code", ip, str(user["email"]), 10, 3600,
                             actor_id=int(user["id"])):
        return fail("请求过于频繁，请稍后再试", 429)
    try:
        await asyncio.to_thread(codes.issue, new_email, "change_email", ip=ip)
    except codes.CodeError as exc:
        text = str(exc)
        return fail(text, 429 if ("频繁" in text or "上限" in text) else 400)
    db.audit("account.email_code", actor_type="user", actor_id=user["id"],
             target=security.mask_email(new_email), ip=ip)
    return ok(sent=True, ttl=config.get().code_ttl)


@router.post("/settings/user/email/confirm")
async def confirm_email_change(request: Request, body: ChangeEmailConfirmIn):
    """Gate 13B：校验验证码后更新 users.email（保留设备绑定/隧道端口/运行中任务），旧邮箱收提醒。"""
    deps.browser_guard(request)
    user = deps.actor_user(request)
    new_email = security.normalize_email(body.new_email)
    code = str(body.code or "").strip()
    ip = security.client_ip(request)
    if not security.valid_email(new_email):
        return fail("新邮箱格式不正确", 400)
    if new_email == security.normalize_email(str(user["email"] or "")):
        return fail("新邮箱与当前登录邮箱相同", 400)
    if db.q1("SELECT 1 FROM users WHERE email = ?", (new_email,)):
        return fail("该邮箱已被占用", 409)
    if not security.throttle("change-email-confirm", ip, str(user["email"]), 20, 3600,
                             actor_id=int(user["id"])):
        return fail("尝试过于频繁，请稍后再试", 429)
    old_email = str(user["email"] or "")
    try:
        codes.verify(new_email, "change_email", code)
    except codes.CodeError as exc:
        return fail(str(exc), 400)
    # 只更新 users.email；设备绑定、隧道端口、运行中任务完全不动
    db.ex("UPDATE users SET email = ? WHERE id = ?", (new_email, int(user["id"])))
    db.audit("account.email_change", actor_type="user", actor_id=user["id"],
             target=security.mask_email(new_email), detail=f"old={security.mask_email(old_email)}",
             ip=ip)
    # 向旧邮箱发送安全变更提醒（异步，失败不影响结果）
    try:
        subject = f"{config.get().app_name} · 登录邮箱已变更提醒"
        body_text = (
            f"你的账号登录邮箱已由 {old_email} 变更为 {new_email}。\n"
            "设备绑定、隧道端口与正在运行的种植任务均保持不变。\n"
            "如非本人操作，请立即登录并联系管理员。"
        )
        threading.Thread(
            target=lambda: _safe_mail(old_email, subject, body_text),
            name="sfa-email-notice", daemon=True,
        ).start()
    except Exception:  # noqa: BLE001
        pass
    return ok(email=new_email, msg="登录邮箱已更新")


def _safe_mail(to: str, subject: str, body: str) -> None:
    try:
        if to:
            mailer.send(to, subject, body)
    except Exception:  # noqa: BLE001 - 提醒邮件失败绝不向上抛
        pass


@router.post("/settings/user/password")
async def change_admin_password(request: Request, body: ChangePasswordIn):
    """Gate 13B：管理员修改密码（校验旧密码 + 新密码强度，加盐哈希落库）。"""
    deps.browser_guard(request)
    user = deps.actor_user(request)
    if str(user.get("role") or "") != "admin":
        return fail("仅管理员可修改管理员密码", 403)
    # Gate 16C：二次确认密码强校验（空值兼容旧客户端；只要传入就必须一致）
    if body.confirm_password and body.confirm_password != body.new_password:
        return fail("两次输入的新密码不一致", 400)
    ip = security.client_ip(request)
    if not security.throttle("admin-password", ip, str(user["email"]), 10, 3600,
                             actor_id=int(user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    try:
        admin.change_password(int(user["id"]), body.old_password, body.new_password)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("account.password_change", actor_type="user", actor_id=user["id"], ip=ip)
    return ok(changed=True, msg="管理员密码已更新")


@router.post("/admin/password/forgot/code")
async def admin_forgot_password_code(request: Request, body: ChangeEmailRequestIn):
    """Gate 13B：管理员忘记密码 —— 发送 6 位重置验证码（仅管理员邮箱，限频）。"""
    deps.browser_guard(request)
    email = security.normalize_email(body.new_email)
    ip = security.client_ip(request)
    if not security.valid_email(email):
        return fail("邮箱格式不正确", 400)
    if not security.throttle("admin-forgot", ip, email, 5, 3600):
        return fail("请求过于频繁，请稍后再试", 429)
    row = db.q1("SELECT id, role FROM users WHERE email = ?", (email,))
    # 不泄露账号存在性：非管理员邮箱也走同一流程但不真正发码（仍返回 ok）
    if row and str(row.get("role") or "") == "admin":
        try:
            await asyncio.to_thread(codes.issue, email, "admin_reset", ip=ip)
        except codes.CodeError as exc:
            text = str(exc)
            return fail(text, 429 if ("频繁" in text or "上限" in text) else 400)
        db.audit("admin.password_code", actor_type="email", target=security.mask_email(email), ip=ip)
    return ok(sent=True, ttl=config.get().code_ttl,
              msg="若该邮箱为管理员账号，重置验证码已发送")


@router.post("/admin/password/forgot/reset")
async def admin_forgot_password_reset(request: Request, body: ChangeEmailConfirmIn):
    """Gate 13B：管理员忘记密码 —— 验证重置码后设置新密码。"""
    deps.browser_guard(request)
    email = security.normalize_email(body.new_email)
    ip = security.client_ip(request)
    if not security.valid_email(email):
        return fail("邮箱格式不正确", 400)
    if not security.throttle("admin-reset", ip, email, 10, 3600):
        return fail("尝试过于频繁，请稍后再试", 429)
    try:
        uid = admin.reset_password_by_code(email, str(body.code or "").strip(), body.new_password)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("admin.password_reset", actor_type="email", actor_id=uid,
             target=security.mask_email(email), ip=ip)
    return ok(reset=True, msg="密码已重置，请使用新密码登录")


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
    # Gate 13B：指定通道（app / frp / any）
    allowed_channel: str = Field(default="frp", max_length=8)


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
    allowed = str(body.allowed_channel or "any").strip().lower()
    if allowed not in channels.ALLOWED_CHANNELS:
        return fail("指定通道仅支持 app / frp / any", 400)
    # Gate 13B：AGC 未完整配置且验证通过时，禁止生成 app / any 邀请码（前端禁用 + 后端强制）
    if allowed in {"app", "any"} and not system_settings.agc_verified():
        return fail("请先在系统设置配置 AGC 并测试通过，再生成通道 A / 通用邀请码", 400)
    items = admin.create_invites(
        count=body.count, max_uses=body.max_uses, days=body.days,
        note=body.note, created_by=int(admin_user["id"]), allowed_channel=allowed,
    )
    db.audit("invite.create", actor_type="user", actor_id=admin_user["id"],
             detail=f"count={len(items)} uses={body.max_uses} days={body.days} channel={allowed}",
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


# ---------------------------------------------------------------- Gate 14A：用户管理（管理员）

class BanUserIn(BaseModel):
    days: int = Field(default=1)
    reason: str = Field(default="", max_length=200)


@router.get("/admin/users")
async def admin_users(request: Request, q: str = "", status: str = "all",
                      sort_by: str = "created_at", order: str = "desc"):
    """用户管理列表：古诗昵称/邮箱/客户端徽章/在线封禁/异常标签/裂变人数/时长/流量 + 汇总 KPI + 裂变树。

    Gate 14C：支持 status 筛选（含 unbound 未绑定）与 sort_by / order 排序。
    """
    admin_user = deps.require_admin(request)
    listing = await asyncio.to_thread(user_admin.list_users, q=q, status=status,
                                      sort_by=sort_by, order=order)
    tree = await asyncio.to_thread(user_admin.fission_tree)
    return ok(**listing, tree=tree["roots"], tree_total=tree["total"],
              viewer={"id": int(admin_user["id"]),
                      "is_initial_admin": bool(int(admin_user.get("is_initial_admin") or 0))},
              viewer_is_initial_admin=bool(int(admin_user.get("is_initial_admin") or 0)))


@router.delete("/admin/users/{user_id}")
async def admin_delete_user(request: Request, user_id: int):
    """Gate 14D：彻底删除普通用户及其关联数据（禁止删除管理员自身；删除前停任务/断 WS）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if int(user_id) == int(admin_user["id"]):
        return fail("禁止删除管理员自身", 403)
    if not security.throttle("admin-delete-user", security.client_ip(request),
                             str(admin_user["email"]), 20, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    try:
        result = await asyncio.to_thread(moderation.delete_user, user_id,
                                         actor_id=int(admin_user["id"]))
    except PermissionError as exc:
        return fail(str(exc), 403)
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(**result, msg="已彻底删除该用户")


class AdminGrantIn(BaseModel):
    model_config = ConfigDict(extra="ignore")


@router.post("/admin/users/{user_id}/grant-admin")
async def admin_grant_admin(request: Request, user_id: int):
    """Gate 16C：管理员授权其他正常用户成为管理员（拥有全部管理员权限）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-grant", security.client_ip(request),
                             str(admin_user["email"]), 20, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    try:
        result = await asyncio.to_thread(admin.grant_admin, user_id,
                                         actor_id=int(admin_user["id"]))
    except ValueError as exc:
        return fail(str(exc), 400)
    except PermissionError as exc:
        return fail(str(exc), 403)
    payload = {k: v for k, v in result.items() if k != "msg"}
    return ok(**payload, msg=result.get("msg") or "已授权为管理员")


@router.post("/admin/users/{user_id}/revoke-admin")
async def admin_revoke_admin(request: Request, user_id: int):
    """Gate 16C：仅初始管理员可撤销已授权管理员的管理员身份。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-revoke", security.client_ip(request),
                             str(admin_user["email"]), 20, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    try:
        result = await asyncio.to_thread(admin.revoke_admin, user_id,
                                         actor_id=int(admin_user["id"]))
    except ValueError as exc:
        return fail(str(exc), 400)
    except PermissionError as exc:
        return fail(str(exc), 403)
    payload = {k: v for k, v in result.items() if k != "msg"}
    return ok(**payload, msg=result.get("msg") or "已撤销管理员身份")


@router.get("/admin/users/tree")
async def admin_users_tree(request: Request):
    deps.require_admin(request)
    tree = await asyncio.to_thread(user_admin.fission_tree)
    return ok(tree=tree["roots"], total=tree["total"])


@router.get("/admin/users/{user_id}")
async def admin_user_detail(request: Request, user_id: int):
    deps.require_admin(request)
    detail = await asyncio.to_thread(user_admin.user_detail, user_id)
    if detail is None:
        return fail("用户不存在", 404)
    return ok(**detail)


@router.post("/admin/users/{user_id}/ban")
async def admin_ban_user(request: Request, user_id: int, body: BanUserIn):
    """封禁用户：1/3/30 天或永久（days=0），禁止封禁管理员自身；即时停止任务并清期望状态。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if int(user_id) == int(admin_user["id"]):
        return fail("禁止封禁管理员自身", 403)
    if not security.throttle("admin-ban", security.client_ip(request),
                             str(admin_user["email"]), 30, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    reason = str(body.reason or "").strip()
    if reason in moderation.BAN_REASON_TAGS:
        pass
    try:
        result = await asyncio.to_thread(
            moderation.ban_user, user_id, days=body.days, reason=reason,
            actor_id=int(admin_user["id"]))
    except PermissionError as exc:
        return fail(str(exc), 403)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("user.ban.action", actor_type="user", actor_id=int(admin_user["id"]),
             target=str(user_id), detail=f"days={body.days} reason={reason[:80]}",
             ip=security.client_ip(request))
    return ok(**result, msg="已封禁该用户")


@router.post("/admin/users/{user_id}/unban")
async def admin_unban_user(request: Request, user_id: int):
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    try:
        result = await asyncio.to_thread(moderation.unban_user, user_id,
                                         actor_id=int(admin_user["id"]))
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(**result, msg="已启封该用户")


class MuteUserIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    duration: str = Field(default="10m", max_length=16)
    reason: str = Field(default="", max_length=120)


@router.post("/admin/users/{user_id}/mute")
async def admin_mute_user(request: Request, user_id: int, body: MuteUserIn):
    """Gate 14I：聊天禁言（10 分钟 / 1 小时 / 1 天 / 7 天 / 永久），禁止禁言管理员。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-mute", security.client_ip(request),
                             str(admin_user["email"]), 40, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    try:
        result = await asyncio.to_thread(
            moderation.mute_user, user_id, duration=body.duration, reason=body.reason,
            actor_id=int(admin_user["id"]))
    except ValueError as exc:
        return fail(str(exc), 400)
    # 即时通过 WebSocket 向被禁言用户推送提醒（聊天页立即显示提示条并禁用输入区）
    try:
        from . import chat as chat_routes

        await chat_routes.hub.send_user(int(user_id), {
            "type": "muted",
            "mute": result["mute"],
            "mute_text": moderation.mute_text(result["mute"]),
            "msg": result["msg"],
        })
    except Exception:  # noqa: BLE001 - 推送失败不影响禁言落库
        pass
    return ok(**result, mute_text=moderation.mute_text(result["mute"]))


@router.post("/admin/users/{user_id}/unmute")
async def admin_unmute_user(request: Request, user_id: int):
    """Gate 14I：解除禁言（仅管理员）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    try:
        result = await asyncio.to_thread(moderation.unmute_user, user_id,
                                         actor_id=int(admin_user["id"]))
    except ValueError as exc:
        return fail(str(exc), 400)
    try:
        from . import chat as chat_routes

        await chat_routes.hub.send_user(int(user_id), {
            "type": "unmuted", "mute": result["mute"], "msg": result["msg"]})
    except Exception:  # noqa: BLE001
        pass
    return ok(**result, mute_text=moderation.mute_text(result["mute"]))


@router.post("/admin/settings/chat-image-moderation/test")
async def admin_test_image_moderation(request: Request, body: dict[str, Any] | None = None):
    """Gate 14I：测试图片审核接口（使用内置 1×1 合规示例图探测当前配置的审核模式）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    sample = b""
    try:
        import io as _io

        from PIL import Image as _Image

        buf = _io.BytesIO()
        _Image.new("RGB", (16, 16), (245, 245, 247)).save(buf, format="PNG")
        sample = buf.getvalue()
    except Exception:  # noqa: BLE001 - 生成示例图失败时用最小 PNG 兜底
        sample = b"\x89PNG\r\n\x1a\n"
    mode = ""
    if isinstance(body, dict):
        mode = str(body.get("mode") or "").strip().lower()
    result = await asyncio.to_thread(chat_guard.probe_image, sample, "image/png",
                                     mode=mode or None)
    db.audit("system_settings.image_moderation_test", actor_type="user",
             actor_id=int(admin_user["id"]),
             detail=f"mode={result.get('mode')} ok={bool(result.get('ok'))}"[:200],
             ip=security.client_ip(request))
    if not result.get("ok"):
        return fail(str(result.get("msg") or "审核接口测试失败"), 400, **{
            k: v for k, v in result.items() if k != "msg"})
    return ok(**{k: v for k, v in result.items() if k != "ok"})


class TagRemoveIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: str = Field(default="rule", pattern="^(ai|rule)$")
    key: str = Field(default="", max_length=64)
    label: str = Field(default="", max_length=64)


@router.delete("/admin/users/{user_id}/tags")
async def admin_remove_user_tag(request: Request, user_id: int, body: TagRemoveIn):
    """Gate 14G：管理员删除用户异常标签（AI 标签持久移除 / 规则标签按窗口持久忽略）。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-write", security.client_ip(request),
                             str(admin_user["email"]), 60, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    row = db.q1("SELECT id FROM users WHERE id = ?", (int(user_id),))
    if not row:
        return fail("用户不存在", 404)
    if body.kind == "ai":
        removed = await asyncio.to_thread(anomaly.remove_ai_tag, user_id, body.label or body.key)
        if not removed:
            return fail("该 AI 标签不存在或已被移除", 404)
        return ok(kind="ai", label=body.label or body.key, msg="已删除 AI 标签")
    removed_rule = await asyncio.to_thread(anomaly.dismiss_rule_tag, user_id, body.key)
    if not removed_rule:
        return fail("规则标签不存在", 400)
    return ok(kind="rule", key=body.key, msg="已删除异常标签")


@router.post("/admin/users/{user_id}/ai-diagnose")
async def admin_ai_diagnose(request: Request, user_id: int, force: bool = False):
    """二级 AI 异常诊断：复用系统设置的大模型 API，结果缓存落库；未配置时优雅提示。"""
    admin_user = deps.require_admin(request)
    deps.browser_guard(request)
    if not security.throttle("admin-ai", security.client_ip(request),
                             str(admin_user["email"]), 20, 60, actor_id=int(admin_user["id"])):
        return fail("操作过于频繁，请稍后再试", 429)
    row = db.q1("SELECT id FROM users WHERE id = ?", (int(user_id),))
    if not row:
        return fail("用户不存在", 404)
    result = await asyncio.to_thread(anomaly.ai_diagnose, user_id, force=bool(force))
    payload = {k: v for k, v in result.items() if k != "ok"}
    if not result.get("ok") and not result.get("configured"):
        payload.setdefault("msg", "尚未配置大模型 API")
        return ok(**payload)
    if not result.get("ok"):
        return fail(str(result.get("msg") or "AI 诊断失败"), 400,
                    **{k: v for k, v in payload.items() if k != "msg"})
    return ok(**payload)
