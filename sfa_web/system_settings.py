"""系统设置（Gate 9A v7）：管理员配置的云端视觉 API / SMTP / 注册策略。

存储：`system_settings(key, value)` 一行一个键；缺省值走 `DEFAULTS`，SMTP 未保存时
兼容回落环境变量（保持既有部署行为）。密钥只写不读：对外只返回掩码与 has_* 标记。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from typing import Any

from . import config, db

# 内置 2 个视觉模型预设（Gate 9C：移除 DeepSeek，仅保留智谱与 OpenAI 兼容）
VLM_PRESETS: list[dict[str, str]] = [
    {
        "key": "zhipu", "label": "智谱（Zhipu）",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "note": "智谱开放平台，默认使用免费视觉模型 glm-4v-flash",
    },
    {
        "key": "openai", "label": "OpenAI 兼容（自定义）",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "note": "自由填写 Base URL、API Key、Model（标准 /chat/completions 接口）",
    },
]

DEFAULTS: dict[str, Any] = {
    # ③ 注册与安全策略
    "registration_enabled": True,
    "invite_required": True,
    # Gate 9B：并行任务上限（1~50，默认 20；实时生效，SFA_MAX_PARALLEL 环境变量优先）
    "max_parallel_tasks": 20,
    # ① 大模型 / 视觉 API
    "vlm_enabled": False,
    "vlm_timeout": 30,
    "vlm_provider": "zhipu",
    "vlm_base_url": "",
    "vlm_model": "",
    "vlm_api_key": "",
    # Gate 14H：视觉模型备用兜底（主模型超时/网络/HTTP 异常/空结果时自动切换；默认关闭）
    "vision_fallback_enabled": False,
    "vision_fallback_provider": "zhipu",
    "vision_fallback_base_url": "",
    "vision_fallback_model": "",
    "vision_fallback_api_key": "",
    "vision_fallback_timeout": 30,
    # Gate 14J：视觉模型多模型列表（1 主 + N 备，JSON 串；首次读取自动从存量主/备字段无损迁移）
    "vision_models_json": "",
    # ② SMTP 邮件
    "smtp_enabled": False,
    "smtp_host": "",
    "smtp_port": 465,
    "smtp_use_tls": True,
    "smtp_username": "",
    "smtp_password": "",
    "smtp_from": "",
    # Gate 10C：纯自愿赞赏入口（赞赏码图片 URL，留空则不展示入口）
    "donate_qr_url": "",
    # Gate 12A：AGC 自动签发配置（管理员在系统设置填写，保存后通道 A 立即生效；
    # 也兼容 .env 的 AGC_* 环境变量回显）
    "agc_client_id": "",
    "agc_client_secret": "",
    "agc_app_id": "",
    "agc_profile_id": "",
    "agc_resign_cmd": "",
    "agc_api_base": "",
    "agc_token_url": "",
    # Gate 13B：AGC 凭据验证通过时间戳（查询调试 Profile 成功 / 凭据测试通过时写入；
    # 修改 AGC 关键凭据时清零，供邀请码通道 A 门控使用）
    "agc_verified_at": 0,
    # Gate 12E：CF-Server-Monitor 监控接入（默认未配置；管理员在系统设置填写保存，
    # 仓库内绝不硬编码任何私有监控域名或节点 UUID）
    "cf_monitor_enabled": False,
    "cf_monitor_base_url": "",
    "cf_monitor_server_id": "",
    "cf_monitor_app_password": "",
    "cf_monitor_user_agent": "",
    "cf_monitor_default_hours": "0.167",
    # Gate 14B：S3 对象存储与聊天清理（未启用或未配置时自动降级本地 /data/chat_media/）
    "s3_enabled": False,
    "s3_provider": "bitiful",
    "s3_endpoint": "",
    "s3_region": "",
    "s3_bucket": "",
    "s3_access_key_id": "",
    "s3_secret_access_key": "",
    "s3_public_base_url": "",
    "s3_path_style": True,
    "chat_retention_days": 3,
    "chat_cleanup_interval_days": 3,
    # Gate 13C：系统维护模式（沿用 system_settings 持久化，不新增数据库迁移）
    "maintenance_enabled": False,
    "maintenance_resume_at": "",
    "maintenance_message": "",
    "maintenance_exempt_admin_device": True,
    # Gate 14H：站点自定义页脚（Gate 14I 升级为多行 HTML + CSS，保存时安全清洗，留空使用默认页脚）
    "custom_footer_text": "",
    # Gate 14I：手机使用中自动任务避让复查间隔（秒，30~1800，默认 180）
    "device_user_busy_defer_seconds": 180,
    # Gate 14I：聊天防刷屏 / 上传校验 / 内容安全（默认值即安全兜底）
    "chat_rate_text_10s": 5,
    "chat_rate_text_min": 20,
    "chat_rate_image_min": 5,
    "chat_image_max_mb": 5,
    "chat_sensitive_enabled": True,
    "chat_sensitive_words": "",
    "chat_image_moderation_enabled": False,
    "chat_image_moderation_mode": "vlm",
    "chat_image_moderation_fail_policy": "block",
    "chat_nsfw_base_url": "",
    "chat_nsfw_api_key": "",
    "chat_nsfw_api_format": "json",
    "chat_nsfw_threshold": "0.60",
}

# Gate 14B：聊天清理保留天数白名单（1 / 3 / 7 / 30 天）
CHAT_RETENTION_CHOICES = (1, 3, 7, 30)
CHAT_CLEANUP_INTERVAL_CHOICES = (1, 3, 7)

# Gate 12E：CF-Server-Monitor 允许的时间窗（小时）与显示标签
CF_HOURS = ("0.167", "0.5", "1", "6", "24")
CF_HOURS_LABELS = {"0.167": "10分钟", "0.5": "30分钟", "1": "1小时", "6": "6小时", "24": "24小时"}
_CF_HOUR_FLOATS = {"0.167": 0.167, "0.5": 0.5, "1": 1.0, "6": 6.0, "24": 24.0}


def normalize_cf_hours(value: Any) -> str:
    """Gate 12E：把时间窗规范化为白名单字符串；非法返回空串。"""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if text in CF_HOURS:
        return text
    try:
        number = float(text)
    except (TypeError, ValueError):
        return ""
    for key, candidate in _CF_HOUR_FLOATS.items():
        if abs(number - candidate) < 1e-9:
            return key
    return ""

BOOL_KEYS = {"registration_enabled", "invite_required", "vlm_enabled", "smtp_enabled", "smtp_use_tls",
             "cf_monitor_enabled", "s3_enabled", "s3_path_style",
             "maintenance_enabled", "maintenance_exempt_admin_device",
             "vision_fallback_enabled",
             "chat_sensitive_enabled", "chat_image_moderation_enabled"}
INT_RANGES: dict[str, tuple[int, int]] = {
    "vlm_timeout": (5, 120),
    "vision_fallback_timeout": (5, 120),
    "device_user_busy_defer_seconds": (30, 1800),
    "chat_rate_text_10s": (1, 60),
    "chat_rate_text_min": (1, 200),
    "chat_rate_image_min": (1, 60),
    "chat_image_max_mb": (1, 10),
    "smtp_port": (1, 65535),
    "max_parallel_tasks": (1, 50),
}
# Gate 13B：由服务端自动写入、不接受外部直接提交的字段
INTERNAL_KEYS = {"agc_verified_at"}
# Gate 14B：S3 供应商预设键（与 s3_storage.PROVIDER_PRESETS 保持一致）
S3_PROVIDERS = ("bitiful", "qiniu", "cos", "oss", "r2", "custom")
# 修改这些 AGC 关键凭据时清零 agc_verified_at（需重新测试/查询 Profile 后才可开通道 A 邀请码）
AGC_CREDENTIAL_KEYS = {"agc_client_id", "agc_client_secret", "agc_app_id", "agc_api_base",
                       "agc_token_url"}
STR_KEYS = {"vlm_provider", "vlm_base_url", "vlm_model", "vlm_api_key",
            "vision_fallback_provider", "vision_fallback_base_url",
            "vision_fallback_model", "vision_fallback_api_key", "custom_footer_text",
            "chat_sensitive_words", "chat_image_moderation_mode",
            "chat_image_moderation_fail_policy", "chat_nsfw_base_url", "chat_nsfw_api_key",
            "chat_nsfw_api_format", "chat_nsfw_threshold",
            "smtp_host", "smtp_username", "smtp_password", "smtp_from", "donate_qr_url",
            "agc_client_id", "agc_client_secret", "agc_app_id", "agc_profile_id",
            "agc_resign_cmd", "agc_api_base", "agc_token_url",
            "cf_monitor_base_url", "cf_monitor_server_id", "cf_monitor_app_password",
            "cf_monitor_user_agent", "cf_monitor_default_hours",
            "s3_provider", "s3_endpoint", "s3_region", "s3_bucket", "s3_access_key_id",
            "s3_public_base_url", "maintenance_resume_at", "maintenance_message"}
SECRET_KEYS = ("vlm_api_key", "vision_fallback_api_key", "chat_nsfw_api_key",
               "smtp_password", "agc_client_secret",
               "cf_monitor_app_password", "cf_monitor_user_agent", "s3_secret_access_key")
# Gate 12E.1：个别密钥字段的独立长度上限（默认 512）
SECRET_MAX_LEN = {"cf_monitor_user_agent": 128}
# 环境变量兜底（历史部署/容器 .env 兼容）
ENV_FALLBACK = {
    "vlm_base_url": "SFA_VLM_BASE_URL",
    "vlm_api_key": "SFA_VLM_API_KEY",
    "vlm_model": "SFA_VLM_MODEL",
    "smtp_host": "SFA_SMTP_HOST",
    "smtp_port": "SFA_SMTP_PORT",
    "smtp_username": "SFA_SMTP_USER",
    "smtp_password": "SFA_SMTP_PASS",
    "smtp_from": "SFA_SMTP_FROM",
    "agc_client_id": "AGC_CLIENT_ID",
    "agc_client_secret": "AGC_CLIENT_SECRET",
    "agc_app_id": "AGC_APP_ID",
    "agc_profile_id": "AGC_PROFILE_ID",
    "agc_resign_cmd": "AGC_RESIGN_CMD",
    "agc_api_base": "AGC_API_BASE",
    "agc_token_url": "AGC_TOKEN_URL",
}


# Gate 13C：维护预计恢复时间格式（接受 datetime-local / 空格分隔 / 带秒，统一为 YYYY-MM-DDTHH:MM）
MAINTENANCE_RESUME_FORMATS = ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S",
                              "%Y-%m-%d %H:%M:%S")


def normalize_resume_at(value: Any) -> str:
    """把预计恢复时间规范化为 `YYYY-MM-DDTHH:MM`；空串表示不设定；非法抛 ValueError。"""
    from datetime import datetime

    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    for fmt in MAINTENANCE_RESUME_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%dT%H:%M")
        except ValueError:
            continue
    raise ValueError("预计恢复时间格式应为 YYYY-MM-DDTHH:MM")


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _decode(key: str, raw: str) -> Any:
    if key in BOOL_KEYS:
        return _to_bool(raw)
    if key in INT_RANGES:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return DEFAULTS.get(key)
    return raw


def _load_raw() -> dict[str, str]:
    """读原始表值；敏感键自动解密（兼容旧明文：非 enc:v1: 前缀原样返回）。"""
    from . import crypto

    try:
        rows = db.q("SELECT key, value FROM system_settings")
    except Exception:  # noqa: BLE001 - 初始化前/表缺失时按默认值处理
        return {}
    out: dict[str, str] = {}
    for row in rows:
        key = str(row["key"])
        if key not in DEFAULTS:
            continue
        value = str(row["value"])
        if key in SECRET_KEYS and crypto.is_encrypted(value):
            value = crypto.decrypt(value)
        out[key] = value
    return out


def effective() -> dict[str, Any]:
    """默认值 + 数据库已保存值。"""
    out = dict(DEFAULTS)
    for key, raw in _load_raw().items():
        out[key] = _decode(key, raw)
    return out


def get(key: str, default: Any = None) -> Any:
    values = effective()
    return values.get(key, default)


def mask_secret(value: str) -> str:
    """密钥掩码：sk-****1234（仅保留前 3 后 4，绝不回显明文）。"""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "****"
    return text[:3] + "****" + text[-4:]


def _env_fallback(key: str) -> str:
    """Gate 12A：DB 未配置时回落环境变量（.env 回显）。"""
    name = ENV_FALLBACK.get(key)
    if not name:
        return ""
    return os.environ.get(name, "").strip()


def resolved(key: str) -> str:
    """Gate 12A：生效值（DB 优先，缺省回落 .env）。"""
    eff = effective()
    value = str(eff.get(key) or "").strip()
    if value:
        return value
    return _env_fallback(key)


def public_safe(values: dict[str, Any] | None = None) -> dict[str, Any]:
    """对外安全视图：移除明文密钥，附带 has_* / *_masked / vlm_ready。

    Gate 12A：视觉模型 API / SMTP / AGC 均支持 .env 配置与回显 ——
    DB 未写过的键用环境变量值填充，密钥只返回掩码与 has_* 标记。
    """
    eff = effective() if values is None else values
    # Gate 14J：vision_models_json 内含加密后的模型密钥，绝不整体外泄（改用 vision_models 掩码视图）
    safe: dict[str, Any] = {k: v for k, v in eff.items()
                            if k not in SECRET_KEYS and k not in {"vision_models_json"}}
    for key in ENV_FALLBACK:
        if key in SECRET_KEYS:
            continue
        if not str(safe.get(key) or "").strip():
            env_value = _env_fallback(key)
            if env_value:
                safe[key] = int(env_value) if key in INT_RANGES and env_value.isdigit() else env_value
    raw = _load_raw()
    vlm_key = str(eff.get("vlm_api_key") or "") or _env_fallback("vlm_api_key")
    smtp_pass = str(eff.get("smtp_password") or "") or _env_fallback("smtp_password")
    agc_secret = str(eff.get("agc_client_secret") or "") or _env_fallback("agc_client_secret")
    safe["vlm_has_api_key"] = bool(vlm_key)
    safe["vlm_api_key_masked"] = mask_secret(vlm_key)
    safe["vlm_env_fallback"] = not bool(raw.get("vlm_base_url") or raw.get("vlm_model")
                                         or raw.get("vlm_api_key"))
    safe["smtp_has_password"] = bool(smtp_pass)
    safe["smtp_password_masked"] = mask_secret(smtp_pass)
    safe["smtp_env_fallback"] = not any(key.startswith("smtp_") for key in raw)
    safe["agc_has_client_secret"] = bool(agc_secret)
    safe["agc_client_secret_masked"] = mask_secret(agc_secret)
    safe["agc_env_fallback"] = not any(key.startswith("agc_") for key in raw)
    safe["vlm_ready"] = cloud_model_endpoint() is not None
    # Gate 14H：备用视觉模型（密钥只返回掩码与 has_* 标记）
    fb_key = str(eff.get("vision_fallback_api_key") or "")
    safe["vision_fallback_has_api_key"] = bool(fb_key)
    safe["vision_fallback_api_key_masked"] = mask_secret(fb_key)
    safe["vision_fallback_ready"] = vision_fallback_endpoint() is not None
    # Gate 14J：视觉模型多模型列表（密钥掩码 + has_* 标记；列表模式下列表为唯一权威来源）
    try:
        models_view = vision_models_public()
        safe["vision_models"] = models_view
        safe["vision_models_ready"] = any(
            m.get("enabled") and m.get("base_url") and m.get("model") and m.get("has_api_key")
            for m in models_view)
        if _vision_models_source() == "multi":
            primary_view = next((m for m in models_view if m.get("is_primary")), None) \
                or next((m for m in models_view if m.get("enabled")), None)
            if primary_view is not None:
                safe["vlm_model"] = primary_view.get("model") or ""
                safe["vlm_base_url"] = primary_view.get("base_url") or ""
                safe["vlm_provider"] = primary_view.get("provider") or ""
                safe["vlm_timeout"] = int(primary_view.get("timeout") or 30)
                safe["vlm_has_api_key"] = bool(primary_view.get("has_api_key"))
                safe["vlm_api_key_masked"] = primary_view.get("api_key_masked") or ""
    except Exception:  # noqa: BLE001 - 视图组装失败不能拖垮设置页
        safe["vision_models"] = []
        safe["vision_models_ready"] = False
    # Gate 12A：AGC 是否已配置（DB 或 .env 五项齐全）
    from . import agc_signing

    safe["agc_configured"] = agc_signing.configured()
    # Gate 13B：AGC 验证标记（时间戳 > 0 表示凭据已验证通过）
    try:
        verified_at = int(eff.get("agc_verified_at") or 0)
    except (TypeError, ValueError):
        verified_at = 0
    safe["agc_verified_at"] = verified_at
    safe["agc_verified"] = bool(verified_at > 0 and agc_signing.configured())
    # Gate 12E：CF-Server-Monitor 配置状态（密码只返回掩码与 has_* 标记）
    cf_password = str(eff.get("cf_monitor_app_password") or "")
    safe["cf_monitor_has_app_password"] = bool(cf_password)
    safe["cf_monitor_app_password_masked"] = mask_secret(cf_password)
    cf_user_agent = str(eff.get("cf_monitor_user_agent") or "")
    safe["cf_monitor_has_user_agent"] = bool(cf_user_agent)
    safe["cf_monitor_user_agent_masked"] = mask_secret(cf_user_agent)
    safe["cf_monitor_default_hours"] = normalize_cf_hours(eff.get("cf_monitor_default_hours")) or "0.167"
    safe["cf_monitor_configured"] = bool(
        eff.get("cf_monitor_enabled")
        and str(eff.get("cf_monitor_base_url") or "").strip()
        and str(eff.get("cf_monitor_server_id") or "").strip())
    # Gate 14B：S3 配置状态（Secret Access Key 只返回掩码与 has_* 标记）
    s3_secret = str(eff.get("s3_secret_access_key") or "")
    safe["s3_has_secret_access_key"] = bool(s3_secret)
    safe["s3_secret_access_key_masked"] = mask_secret(s3_secret)
    safe["s3_configured"] = bool(
        eff.get("s3_enabled")
        and str(eff.get("s3_endpoint") or "").strip()
        and str(eff.get("s3_bucket") or "").strip()
        and str(eff.get("s3_access_key_id") or "").strip()
        and s3_secret)
    safe["s3_provider"] = str(eff.get("s3_provider") or "bitiful")
    safe["chat_retention_days"] = int(eff.get("chat_retention_days") or 3)
    safe["chat_cleanup_interval_days"] = int(eff.get("chat_cleanup_interval_days") or 3)
    # Gate 13C：系统维护模式状态（estimated resume 同时返回 epoch 秒便于前端倒计时）
    safe["maintenance_enabled"] = bool(eff.get("maintenance_enabled"))
    safe["maintenance_resume_at"] = normalize_resume_at(eff.get("maintenance_resume_at") or "")
    from . import maintenance as _maintenance

    safe["maintenance_resume_ts"] = _maintenance.resume_ts(str(eff.get("maintenance_resume_at") or ""))
    safe["maintenance_message"] = str(eff.get("maintenance_message") or "")
    safe["maintenance_exempt_admin_device"] = bool(eff.get("maintenance_exempt_admin_device"))
    # Gate 14I：聊天安全与图片审核状态（外部审核 API Key 只返回掩码与 has_* 标记）
    nsfw_key = str(eff.get("chat_nsfw_api_key") or "")
    safe["chat_nsfw_has_api_key"] = bool(nsfw_key)
    safe["chat_nsfw_api_key_masked"] = mask_secret(nsfw_key)
    safe["chat_image_moderation_mode"] = str(eff.get("chat_image_moderation_mode") or "vlm")
    safe["chat_image_moderation_fail_policy"] = str(
        eff.get("chat_image_moderation_fail_policy") or "block")
    safe["chat_nsfw_api_format"] = str(eff.get("chat_nsfw_api_format") or "json")
    safe["chat_image_max_mb"] = int(eff.get("chat_image_max_mb") or 5)
    safe["chat_image_moderation_ready"] = bool(
        eff.get("chat_image_moderation_enabled")
        and (str(eff.get("chat_image_moderation_mode") or "vlm") == "vlm"
             or bool(str(eff.get("chat_nsfw_base_url") or "").strip())))
    return safe


def update(values: dict[str, Any], *, actor_id: int = 0, source: str = "admin") -> dict[str, Any]:
    """校验并保存系统设置（只覆写请求中出现的键；空密钥不覆盖旧值）。"""
    if not isinstance(values, dict):
        raise ValueError("设置必须是对象")
    cleaned: dict[str, str] = {}
    for key, raw in values.items():
        if key not in DEFAULTS or key in INTERNAL_KEYS:
            continue
        # Gate 14J：多模型列表由专用校验与合并逻辑处理（内部逐条加密 api_key）
        if key == "vision_models_json":
            cleaned[key] = _prepare_vision_models_payload(raw)
            continue
        if key in SECRET_KEYS:
            text = "" if raw is None else str(raw).strip()
            if not text:
                continue  # 留空提交不覆盖原密钥
            max_len = SECRET_MAX_LEN.get(key, 512)
            if len(text) > max_len:
                raise ValueError(f"{key} 过长（最长 {max_len} 位）")
            if key == "cf_monitor_user_agent" and any(ch in text for ch in ("\r", "\n")):
                raise ValueError("自定义 UA 不能包含换行符")
            cleaned[key] = text
            continue
        if key in BOOL_KEYS:
            cleaned[key] = "true" if _to_bool(raw) else "false"
            continue
        if key in INT_RANGES:
            try:
                number = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} 必须是整数") from exc
            low, high = INT_RANGES[key]
            if not low <= number <= high:
                raise ValueError(f"{key} 必须在 {low}~{high} 之间")
            cleaned[key] = str(number)
            continue
        if key == "chat_retention_days":
            try:
                number = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("聊天保留天数必须是整数") from exc
            if number not in CHAT_RETENTION_CHOICES:
                raise ValueError("聊天保留天数仅支持 1 / 3 / 7 / 30 天")
            cleaned[key] = str(number)
            continue
        if key == "chat_cleanup_interval_days":
            try:
                number = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("自动清理周期必须是整数") from exc
            if number not in CHAT_CLEANUP_INTERVAL_CHOICES:
                raise ValueError("自动清理周期仅支持 1 / 3 / 7 天")
            cleaned[key] = str(number)
            continue
        if key in STR_KEYS:
            text = "" if raw is None else str(raw).strip()
            if len(text) > 512:
                raise ValueError(f"{key} 过长")
            if key == "vlm_base_url":
                if text and not text.startswith(("http://", "https://")):
                    raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
                text = text.rstrip("/")
            if key == "vlm_provider" and text and len(text) > 32:
                raise ValueError("vlm_provider 过长")
            if key == "vision_fallback_base_url":
                if text and not text.startswith(("http://", "https://")):
                    raise ValueError("备用模型 Base URL 必须以 http:// 或 https:// 开头")
                text = text.rstrip("/")
            if key == "vision_fallback_provider" and text and len(text) > 32:
                raise ValueError("vision_fallback_provider 过长")
            if key == "custom_footer_text":
                from . import footer_html as _footer_html

                if len(text) > _footer_html.MAX_FOOTER_HTML:
                    raise ValueError("页脚内容过长（最多 8000 字符）")
                text = _footer_html.sanitize_footer_html(raw if raw is not None else "")
            if key == "chat_sensitive_words" and len(text) > 4000:
                raise ValueError("敏感词库过长（最多 4000 字符）")
            if key == "chat_image_moderation_mode":
                text = text or "vlm"
                if text not in {"vlm", "external"}:
                    raise ValueError("图片审核模式仅支持 vlm 或 external")
            if key == "chat_image_moderation_fail_policy":
                text = text or "block"
                if text not in {"block", "allow"}:
                    raise ValueError("审核异常策略仅支持 block 或 allow")
            if key == "chat_nsfw_base_url":
                if text and not text.startswith(("http://", "https://")):
                    raise ValueError("审核接口 Base URL 必须以 http:// 或 https:// 开头")
                text = text.rstrip("/")
            if key == "chat_nsfw_api_format":
                text = text or "json"
                if text not in {"json", "multipart"}:
                    raise ValueError("审核接口请求方式仅支持 json 或 multipart")
            if key == "chat_nsfw_threshold":
                try:
                    value = float(text or 0.60)
                except (TypeError, ValueError) as exc:
                    raise ValueError("审核阈值必须是 0~1 之间的小数") from exc
                if not 0.0 <= value <= 1.0:
                    raise ValueError("审核阈值必须在 0~1 之间")
                text = f"{value:.2f}"
            if key == "smtp_host" and text and any(ch.isspace() for ch in text):
                raise ValueError("SMTP 服务器地址不能包含空格")
            if key == "donate_qr_url" and text and not text.startswith(("http://", "https://", "/static/")):
                raise ValueError("赞赏码地址必须以 http(s):// 或 /static/ 开头")
            if key == "cf_monitor_base_url":
                if text and not text.startswith(("http://", "https://")):
                    raise ValueError("监控站地址必须以 http:// 或 https:// 开头")
                text = text.rstrip("/")
            if key == "cf_monitor_server_id" and text:
                import re as _re

                if not _re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", text):
                    raise ValueError("节点 UUID 仅允许字母、数字与 . _ : -（最长 64 位）")
            if key == "cf_monitor_default_hours":
                normalized = normalize_cf_hours(text)
                if not normalized:
                    raise ValueError("默认时间窗仅支持 0.167 / 0.5 / 1 / 6 / 24")
                text = normalized
            if key == "s3_endpoint":
                if text and not text.startswith(("http://", "https://")):
                    raise ValueError("S3 Endpoint 必须以 http:// 或 https:// 开头")
                text = text.rstrip("/")
            if key == "s3_public_base_url":
                if text and not text.startswith(("http://", "https://")):
                    raise ValueError("自定义访问域名必须以 http:// 或 https:// 开头")
                text = text.rstrip("/")
            if key == "s3_provider" and text and text not in S3_PROVIDERS:
                raise ValueError("S3 供应商预设仅支持内置列表")
            if key == "maintenance_resume_at":
                text = normalize_resume_at(text)
            if key == "maintenance_message" and len(text) > 300:
                raise ValueError("维护说明过长（最多 300 字）")
            cleaned[key] = text
    stamp = db.now()
    from . import crypto

    # Gate 13B：修改 AGC 关键凭据（且值确实变化）时清零验证标记
    invalidate_agc = False
    if AGC_CREDENTIAL_KEYS & set(cleaned):
        current = effective()
        for key in AGC_CREDENTIAL_KEYS & set(cleaned):
            old_value = str(current.get(key) or "").strip()
            if old_value != str(cleaned.get(key) or "").strip():
                invalidate_agc = True
                break
    if invalidate_agc:
        cleaned["agc_verified_at"] = "0"
    with db.tx() as conn:
        for key, value in cleaned.items():
            stored = crypto.encrypt(value) if key in SECRET_KEYS and value else value
            conn.execute(
                "INSERT INTO system_settings(key, value, updated_by, updated_at)"
                " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                " value = excluded.value, updated_by = excluded.updated_by,"
                " updated_at = excluded.updated_at",
                (key, stored, str(source)[:32], stamp),
            )
    return effective()


def mark_agc_verified(*, verified: bool = True) -> int:
    """Gate 13B：写入/清零 agc_verified_at（查询调试 Profile 成功或凭据测试通过时调用）。"""
    stamp = db.now() if verified else 0
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO system_settings(key, value, updated_by, updated_at)"
            " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
            " value = excluded.value, updated_by = excluded.updated_by,"
            " updated_at = excluded.updated_at",
            ("agc_verified_at", str(stamp), "system", db.now()),
        )
    return stamp


def agc_verified() -> bool:
    """Gate 13B：AGC 是否已完整配置且验证通过（通道 A 邀请码门控）。"""
    from . import agc_signing

    try:
        verified_at = int(effective().get("agc_verified_at") or 0)
    except (TypeError, ValueError):
        verified_at = 0
    return bool(verified_at > 0 and agc_signing.configured())


def registration_policy() -> dict[str, bool]:
    eff = effective()
    return {
        "registration_enabled": bool(eff.get("registration_enabled")),
        "invite_required": bool(eff.get("invite_required")),
    }


# ---------------------------------------------------------------- Gate 14J：视觉模型多模型列表
VISION_MODELS_MAX = 20
VISION_MODELS_JSON_MAX = 20000
VISION_STATUS = ("ok", "error", "untested")
_VISION_PROVIDER_NAMES = {"zhipu": "智谱 Zhipu", "openai": "OpenAI 兼容"}


def _env_vlm_ready() -> bool:
    """Gate 12A：.env 三件套齐全即视为已配置（兼容历史部署行为）。"""
    return bool(os.environ.get(ENV_FALLBACK["vlm_base_url"], "").strip()
                and os.environ.get(ENV_FALLBACK["vlm_api_key"], "").strip()
                and os.environ.get(ENV_FALLBACK["vlm_model"], "").strip())


def _vision_provider_name(provider: str) -> str:
    key = str(provider or "").strip().lower()
    return _VISION_PROVIDER_NAMES.get(key, "OpenAI 兼容")


def _normalize_vision_model(item: Any, *, fallback_id: str = "", idx: int = 0) -> dict[str, Any]:
    """规范化单条模型配置（含 id/状态/超时范围）；api_key 保持明文以便内部调用。"""
    raw = item if isinstance(item, dict) else {}
    mid = str(raw.get("id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", mid or ""):
        mid = fallback_id or ("m" + secrets.token_hex(4))
    provider = str(raw.get("provider") or "openai").strip().lower()[:32] or "openai"
    base_url = str(raw.get("base_url") or "").strip().rstrip("/")[:512]
    model = str(raw.get("model") or "").strip()[:120]
    name = str(raw.get("name") or "").strip()[:60]
    if not name:
        name = model if model else _vision_provider_name(provider)
    try:
        timeout = int(raw.get("timeout") or 30)
    except (TypeError, ValueError):
        timeout = 30
    status = str(raw.get("last_status") or "untested").strip().lower()
    if status not in VISION_STATUS:
        status = "untested"
    try:
        latency = int(raw.get("last_latency_ms") or 0)
    except (TypeError, ValueError):
        latency = 0
    try:
        tested_at = int(raw.get("last_tested_at") or 0)
    except (TypeError, ValueError):
        tested_at = 0
    return {
        "id": mid,
        "name": name,
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key": str(raw.get("api_key") or ""),
        "timeout": max(5, min(120, timeout)),
        "enabled": _to_bool(raw.get("enabled", True)),
        "is_primary": _to_bool(raw.get("is_primary", False)),
        "last_status": status,
        "last_latency_ms": max(0, latency),
        "last_error": str(raw.get("last_error") or "")[:200],
        "last_tested_at": max(0, tested_at),
    }


def _model_complete(model: dict[str, Any]) -> bool:
    base = str(model.get("base_url") or "")
    return bool(base.startswith(("http://", "https://"))
                and str(model.get("api_key") or "").strip()
                and str(model.get("model") or "").strip())


def _model_to_endpoint(model: dict[str, Any]) -> dict[str, Any]:
    """运行时端点字典（保持 Gate 14H 之前的 5 字段形状，避免破坏既有调用方断言）。"""
    return {
        "provider": str(model.get("provider") or ""),
        "base_url": str(model.get("base_url") or ""),
        "api_key": str(model.get("api_key") or ""),
        "model": str(model.get("model") or ""),
        "timeout": max(5, min(120, int(model.get("timeout") or 30))),
    }


def _parse_models_blob(raw: Any) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if isinstance(data, list):
        return {"version": 1, "source": "multi", "models": data}
    if isinstance(data, dict) and isinstance(data.get("models"), list):
        source = str(data.get("source") or "multi").strip().lower()
        return {"version": 1, "source": source if source in {"multi", "legacy"} else "multi",
                "models": data["models"]}
    return None


def _decode_models(entries: Any) -> list[dict[str, Any]]:
    from . import crypto

    out: list[dict[str, Any]] = []
    for idx, raw in enumerate(entries if isinstance(entries, list) else []):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        key = str(item.get("api_key") or "")
        if crypto.is_encrypted(key):
            item["api_key"] = crypto.decrypt(key)
        out.append(_normalize_vision_model(item, idx=idx))
    return out


def _vision_blob_text(models: list[dict[str, Any]], *, source: str) -> str:
    from . import crypto

    out: list[dict[str, Any]] = []
    for model in models:
        item = dict(model)
        key = str(item.get("api_key") or "")
        item["api_key"] = crypto.encrypt(key) if key else ""
        out.append(item)
    return json.dumps({"version": 1, "source": source, "models": out}, ensure_ascii=False)


def _vision_models_source() -> str:
    blob = _parse_models_blob(_load_raw().get("vision_models_json"))
    return str((blob or {}).get("source") or "legacy")


def _models_equal(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> bool:
    keys = ("id", "name", "provider", "base_url", "model", "api_key", "timeout", "enabled",
            "is_primary", "last_status", "last_latency_ms", "last_error", "last_tested_at")
    if len(a) != len(b):
        return False
    for left, right in zip(a, b, strict=True):
        for key in keys:
            if left.get(key) != right.get(key):
                return False
    return True


def _write_setting(key: str, value: str, *, source: str = "system") -> None:
    stamp = db.now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO system_settings(key, value, updated_by, updated_at) VALUES (?,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
            " updated_by = excluded.updated_by, updated_at = excluded.updated_at",
            (key, value, str(source)[:32], stamp),
        )


def _models_from_legacy() -> list[dict[str, Any]]:
    """Gate 14H 存量字段（主模型 vlm_* + 备用 vision_fallback_*）无损派生为列表。"""
    eff = effective()
    raw = _load_raw()
    env_ready = _env_vlm_ready()

    def pick(key: str) -> str:
        if raw.get(key, "").strip():
            return str(eff.get(key) or "").strip()
        env_name = ENV_FALLBACK.get(key)
        if env_name:
            return os.environ.get(env_name, "").strip()
        return str(eff.get(key) or "").strip()

    primary_key = pick("vlm_api_key")
    primary = {
        "id": "m-primary",
        "provider": str(eff.get("vlm_provider") or "zhipu"),
        "base_url": pick("vlm_base_url").rstrip("/"),
        "model": pick("vlm_model"),
        "api_key": primary_key,
        "timeout": eff.get("vlm_timeout") or 30,
        "enabled": bool(eff.get("vlm_enabled") or env_ready),
        "is_primary": True,
    }
    fallback = {
        "id": "m-fallback",
        "provider": str(eff.get("vision_fallback_provider") or "zhipu"),
        "base_url": str(eff.get("vision_fallback_base_url") or "").strip().rstrip("/"),
        "model": str(eff.get("vision_fallback_model") or "").strip(),
        "api_key": str(eff.get("vision_fallback_api_key") or "").strip(),
        "timeout": eff.get("vision_fallback_timeout") or 30,
        "enabled": bool(eff.get("vision_fallback_enabled")),
        "is_primary": False,
    }
    models: list[dict[str, Any]] = []
    if primary["base_url"] or primary["model"] or primary["api_key"]:
        primary["name"] = _vision_provider_name(primary["provider"])
        models.append(_normalize_vision_model(primary, fallback_id="m-primary"))
    if fallback["base_url"] or fallback["model"] or fallback["api_key"]:
        fallback["name"] = "备用模型"
        models.append(_normalize_vision_model(fallback, fallback_id="m-fallback"))
    if not models and fallback["enabled"]:
        fallback["is_primary"] = True
        fallback["name"] = _vision_provider_name(fallback["provider"])
        models.append(_normalize_vision_model(fallback, fallback_id="m-fallback"))
    return models


def vision_models(*, persist: bool = True) -> list[dict[str, Any]]:
    """视觉模型列表（内部明文 api_key）。

    - 多模型模式（source=multi）：以 vision_models_json 为唯一权威来源；
    - 存量模式（未写过列表或 source=legacy）：每次由存量主/备字段无损派生（旧字段热更新立即生效），
      首次读取时自动写回为列表（API Key 沿用 enc:v1: 加密存储，不丢失）。
    """
    raw = str(_load_raw().get("vision_models_json") or "").strip()
    blob = _parse_models_blob(raw)
    if blob is not None and blob.get("source") == "multi":
        return _decode_models(blob.get("models"))
    previous = _decode_models((blob or {}).get("models")) if blob is not None else []
    status_by_id = {m["id"]: m for m in previous}
    derived = _models_from_legacy()
    for model in derived:
        prev = status_by_id.get(model["id"])
        if prev is None:
            continue
        model["last_status"] = prev.get("last_status") or "untested"
        model["last_latency_ms"] = int(prev.get("last_latency_ms") or 0)
        model["last_error"] = prev.get("last_error") or ""
        model["last_tested_at"] = int(prev.get("last_tested_at") or 0)
    if persist and derived and not _models_equal(derived, previous):
        _write_setting("vision_models_json", _vision_blob_text(derived, source="legacy"),
                       source="system")
    return derived


def vision_models_public(models: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """对外安全视图：密钥只返回掩码与 placeholder 文案。"""
    items: list[dict[str, Any]] = []
    for model in (models if models is not None else vision_models()):
        key = str(model.get("api_key") or "")
        masked = mask_secret(key)
        items.append({
            "id": model["id"],
            "name": model["name"],
            "provider": model["provider"],
            "provider_name": _vision_provider_name(model["provider"]),
            "base_url": model["base_url"],
            "model": model["model"],
            "timeout": model["timeout"],
            "enabled": bool(model.get("enabled")),
            "is_primary": bool(model.get("is_primary")),
            "last_status": model.get("last_status") or "untested",
            "last_latency_ms": int(model.get("last_latency_ms") or 0),
            "last_error": model.get("last_error") or "",
            "last_tested_at": int(model.get("last_tested_at") or 0),
            "has_api_key": bool(key),
            "api_key_masked": masked,
            "api_key_placeholder": (f"已配置（{masked}，留空保持不变）" if key
                                    else "尚未配置 API Key"),
        })
    return items


def _prepare_vision_models_payload(raw: Any) -> str:
    """校验并编码多模型列表（API Key 留空 / 掩码回传时保留原值，逐条 enc:v1: 加密）。"""
    if isinstance(raw, str):
        text = raw.strip()
        try:
            data = json.loads(text) if text else []
        except (TypeError, ValueError) as exc:
            raise ValueError("视觉模型列表不是合法 JSON") from exc
    else:
        data = raw
    if isinstance(data, dict):
        data = data.get("models") or []
    if not isinstance(data, list):
        raise ValueError("视觉模型列表必须是数组")
    if len(data) > VISION_MODELS_MAX:
        raise ValueError(f"最多配置 {VISION_MODELS_MAX} 个视觉模型")
    existing = {m["id"]: m for m in vision_models(persist=False)}
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(data):
        src = item if isinstance(item, dict) else {}
        entry = _normalize_vision_model(src, idx=idx)
        submitted_key = str(src.get("api_key") or "").strip()
        if not submitted_key or "****" in submitted_key:
            prev = existing.get(entry["id"])
            if prev is not None:
                entry["api_key"] = str(prev.get("api_key") or "")
        else:
            entry["api_key"] = submitted_key
        if len(entry["api_key"]) > 512:
            raise ValueError("API Key 过长（最长 512 位）")
        if entry["base_url"] and not entry["base_url"].startswith(("http://", "https://")):
            raise ValueError("模型 Base URL 必须以 http:// 或 https:// 开头")
        if entry["id"] in seen:
            entry["id"] = "m" + secrets.token_hex(4)
        seen.add(entry["id"])
        models.append(entry)
    primary_assigned = False
    for model in models:
        if model.get("is_primary") and not primary_assigned:
            primary_assigned = True
        else:
            model["is_primary"] = False
    if models and not primary_assigned:
        models[0]["is_primary"] = True
    blob = _vision_blob_text(models, source="multi")
    if len(blob) > VISION_MODELS_JSON_MAX:
        raise ValueError("视觉模型列表过大（请精简模型数量或密钥长度）")
    return blob


def vision_endpoints() -> list[dict[str, Any]]:
    """运行时调用链：主模型优先，其余已启用模型按列表顺序作为备用兜底。"""
    eff = effective()
    if not eff.get("vlm_enabled") and not _env_vlm_ready():
        return []
    models = vision_models()
    enabled = [m for m in models if m.get("enabled") and _model_complete(m)]
    if not enabled:
        return []
    primary = next((m for m in enabled if m.get("is_primary")), enabled[0])
    ordered = [primary] + [m for m in enabled if m is not primary]
    return [_model_to_endpoint(m) for m in ordered]


def vision_model_endpoint(model_id: str) -> dict[str, Any] | None:
    """取指定 id 的模型端点（未启用标记不影响单条测试；配置不完整返回 None）。"""
    target = str(model_id or "").strip()
    for model in vision_models():
        if model["id"] == target:
            return _model_to_endpoint(model) if _model_complete(model) else None
    return None


def record_vision_result(endpoint: dict[str, Any] | None = None, *, model_id: str = "",
                         ok: bool, latency_ms: int = 0, error: str = "") -> None:
    """记录最近一次调用状态（状态灯元数据）：优先按 id，其次按 base_url + model 匹配。"""
    models = vision_models()
    if not models:
        return
    target_id = str(model_id or "").strip()
    base = str((endpoint or {}).get("base_url") or "").strip().rstrip("/")
    model_name = str((endpoint or {}).get("model") or "").strip()
    key = str((endpoint or {}).get("api_key") or "")
    matched = False
    for model in models:
        hit = model["id"] == target_id if target_id else (
            model["base_url"] == base and model["model"] == model_name
            and (not key or not model["api_key"] or model["api_key"] == key))
        if not hit:
            continue
        model["last_status"] = "ok" if ok else "error"
        model["last_latency_ms"] = max(0, int(latency_ms or 0))
        model["last_error"] = "" if ok else str(error or "")[:200]
        model["last_tested_at"] = db.now()
        matched = True
    if not matched:
        return
    try:
        _write_setting("vision_models_json",
                       _vision_blob_text(models, source=_vision_models_source()),
                       source="system")
    except Exception:  # noqa: BLE001 - 状态记录失败不影响视觉调用
        pass


def vision_fallback_endpoint() -> dict[str, Any] | None:
    """备用视觉模型端点（第一条非主模型且已启用完整的模型）；无则返回 None。"""
    models = vision_models()
    enabled = [m for m in models if m.get("enabled") and _model_complete(m)]
    primary = next((m for m in enabled if m.get("is_primary")), None)
    backs = [m for m in enabled if m is not primary]
    if not backs:
        return None
    return _model_to_endpoint(backs[0])


def cloud_model_endpoint() -> dict[str, Any] | None:
    """云端视觉模型端点：主模型 + 顺序备用链（fallback / fallbacks）。

    Gate 12A：.env 三件套齐全时即使未开开关也视为已启用；
    Gate 14J：1 主 + N 备，主模型失败时按列表顺序依次兜底（单模型时字典形状与旧版完全一致）。
    """
    endpoints = vision_endpoints()
    if not endpoints:
        return None
    endpoint = dict(endpoints[0])
    rest = endpoints[1:]
    if rest:
        endpoint["fallback"] = dict(rest[0])
        endpoint["fallbacks"] = [dict(item) for item in rest]
    return endpoint


def smtp_settings() -> dict[str, Any]:
    """生效 SMTP 配置：数据库有 smtp_* 记录时用 DB，否则兼容回落环境变量。

    Gate 12A：.env 已配置 SMTP 时，设置页回显环境变量值并允许在线修改覆盖；
    DB 保存后以 DB 为准（在线修改立即生效）。
    """
    cfg = config.get()
    raw = _load_raw()
    eff = effective()
    has_db_smtp = any(key.startswith("smtp_") for key in raw)
    if has_db_smtp:
        # 逐字段合并：DB 未写的键回落 .env，避免只改一个字段把其余清空
        def pick(key: str, env_value: Any) -> Any:
            value = eff.get(key)
            if key in BOOL_KEYS:
                if key in raw:
                    return bool(value)
                return env_value
            if key in INT_RANGES:
                if key in raw:
                    return int(value or 0)
                return env_value
            text = str(value or "").strip()
            return text or env_value

        env_tls = cfg.smtp_tls if cfg.smtp_tls in {"ssl", "starttls", "none"} else "ssl"
        enabled = pick("smtp_enabled", cfg.mail_mode == "console" or bool(cfg.smtp_host and cfg.smtp_from))
        host = pick("smtp_host", cfg.smtp_host)
        port = int(pick("smtp_port", cfg.smtp_port) or 465)
        use_tls = pick("smtp_use_tls", env_tls == "ssl")
        tls_mode = ("ssl" if use_tls else "none") if "smtp_use_tls" in raw else env_tls
        username = pick("smtp_username", cfg.smtp_user)
        password = str(eff.get("smtp_password") or "") or cfg.smtp_pass
        from_addr = pick("smtp_from", cfg.smtp_from)
        return {
            "enabled": bool(enabled), "host": host, "port": port, "use_tls": bool(use_tls),
            "tls_mode": tls_mode,
            "username": username, "password": password, "from_addr": from_addr,
            "mode": cfg.mail_mode, "source": "db",
        }
    # 环境变量兜底：保持原有 SFA_MAIL_MODE/SFA_SMTP_* 行为（含 starttls / none）
    env_tls = cfg.smtp_tls if cfg.smtp_tls in {"ssl", "starttls", "none"} else "ssl"
    return {
        "enabled": cfg.mail_mode == "console" or bool(cfg.smtp_host and cfg.smtp_from),
        "host": cfg.smtp_host, "port": cfg.smtp_port,
        "use_tls": env_tls == "ssl",
        "tls_mode": env_tls,
        "username": cfg.smtp_user, "password": cfg.smtp_pass,
        "from_addr": cfg.smtp_from, "mode": cfg.mail_mode, "source": "env",
    }


def touch() -> int:
    return int(time.time())
