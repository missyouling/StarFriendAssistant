"""系统设置（Gate 9A v7）：管理员配置的云端视觉 API / SMTP / 注册策略。

存储：`system_settings(key, value)` 一行一个键；缺省值走 `DEFAULTS`，SMTP 未保存时
兼容回落环境变量（保持既有部署行为）。密钥只写不读：对外只返回掩码与 has_* 标记。
"""
from __future__ import annotations

import os
import time
from typing import Any

from . import config, db

# Gate 23A：模型配置弹窗供应商目录（仅用于「聊天机器人」与「敏感词/图片审核」，
# 游戏业务 100% 本地 OCR + 不依赖云端 VLM）。默认不预填任何模型；选中供应商只自动填充 Base URL。
MODEL_PROVIDERS: list[dict[str, str]] = [
    {
        "key": "zhipu", "label": "智谱开放平台（BigModel）", "group": "cn",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "docs_url": "https://docs.bigmodel.cn/",
    },
    {
        "key": "deepseek", "label": "深度求索（DeepSeek）", "group": "cn",
        "base_url": "https://api.deepseek.com/v1",
        "docs_url": "https://api-docs.deepseek.com/",
    },
    {
        "key": "moonshot", "label": "Kimi 中国版（Moonshot）", "group": "cn",
        "base_url": "https://api.moonshot.cn/v1",
        "docs_url": "https://platform.moonshot.cn/docs",
    },
    {
        "key": "dashscope", "label": "阿里云百炼（通义千问）", "group": "cn",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "docs_url": "https://help.aliyun.com/zh/model-studio/",
    },
    {
        "key": "volcengine", "label": "火山方舟（豆包）", "group": "cn",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "docs_url": "https://www.volcengine.com/docs/82379",
    },
    {
        "key": "minimax", "label": "MiniMax 中国版", "group": "cn",
        "base_url": "https://api.minimaxi.com/v1",
        "docs_url": "https://platform.minimaxi.com/document",
    },
    {
        "key": "hunyuan", "label": "腾讯云 TokenHub / 混元", "group": "cn",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "docs_url": "https://cloud.tencent.com/document/product/1729",
    },
    {
        "key": "siliconflow", "label": "硅基流动（SiliconFlow）", "group": "cn",
        "base_url": "https://api.siliconflow.cn/v1",
        "docs_url": "https://docs.siliconflow.cn/",
    },
    {
        "key": "custom", "label": "自定义（OpenAI 兼容）", "group": "other",
        "base_url": "",
        "docs_url": "",
    },
]
# 兼容旧引用（GET/PATCH 设置的 presets 字段）
VLM_PRESETS = MODEL_PROVIDERS

DEFAULTS: dict[str, Any] = {
    # ③ 注册与安全策略
    "registration_enabled": True,
    "invite_required": True,
    # Gate 9B：并行任务上限（1~50，默认 20；实时生效，SFA_MAX_PARALLEL 环境变量优先）
    "max_parallel_tasks": 20,
    # ① 大模型 / 视觉 API
    "vlm_enabled": False,
    "vlm_timeout": 30,
    # Gate 23A：默认无任何模型（不预填供应商 / Base URL / 模型名 / API Key）
    "vlm_provider": "",
    "vlm_base_url": "",
    "vlm_model": "",
    "vlm_api_key": "",
    # Gate 14H：视觉模型备用兜底（主模型超时/网络/HTTP 异常/空结果时自动切换；默认关闭）
    "vision_fallback_enabled": False,
    "vision_fallback_provider": "",
    "vision_fallback_base_url": "",
    "vision_fallback_model": "",
    "vision_fallback_api_key": "",
    "vision_fallback_timeout": 30,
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
    # Gate 20G：网络中转节点（可选）—— 四网 Ping 图表与月流量取该节点；留空回退源站
    "cf_monitor_relay_server_id": "",
    "cf_monitor_app_password": "",
    "cf_monitor_user_agent": "",
    "cf_monitor_default_hours": "0.167",
    # Gate 20I：中转流量守护（阿里云 CDT 官方流量 + Cloudflare DNS 自动切回源站 · 方案 A）
    "relay_guard_enabled": False,
    "relay_guard_dry_run": True,
    "relay_guard_aliyun_ak": "",
    "relay_guard_aliyun_sk": "",
    "relay_guard_aliyun_region": "ap-northeast-1",
    "relay_guard_ecs_instance_id": "",
    "relay_guard_threshold_gb": 190.0,
    "relay_guard_recovery_gb": 20.0,
    "relay_guard_poll_minutes": 10,
    "relay_guard_cf_token": "",
    "relay_guard_cf_zone_id": "",
    "relay_guard_web_domain": "sky.mozuiapp.com",
    "relay_guard_origin_cname": "67edc7ad.d52523.alidns.io",
    "relay_guard_relay_ip": "8.211.128.11",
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
    # Gate 16A：手机使用中自动避让总开关（默认开启；关闭后跳过亮屏避让检查直接执行任务）
    "device_user_busy_defer_enabled": True,
    # Gate 16A：视觉模型最近一次连通性测试状态（仅由测试接口内部写入，不接受外部 PATCH）
    "vlm_last_status": "",
    "vlm_last_latency_ms": "",
    "vlm_last_tested_at": "",
    "vision_fallback_last_status": "",
    "vision_fallback_last_latency_ms": "",
    "vision_fallback_last_tested_at": "",
    # Gate 16B：总群本地智能助手「星空小助手」（开关 / 欢迎语 / 自动响应求助问句 / 冷却 / 每日上限）
    "chat_bot_enabled": True,
    "chat_bot_welcome_enabled": True,
    "chat_bot_cooldown_seconds": 30,
    "chat_bot_daily_limit": 200,
    # 内部计数（服务端自动写入，不接受外部 PATCH）
    "chat_bot_daily_date": "",
    "chat_bot_daily_count": 0,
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
             "cf_monitor_enabled", "relay_guard_enabled", "relay_guard_dry_run", "s3_enabled", "s3_path_style",
             "maintenance_enabled", "maintenance_exempt_admin_device",
             "vision_fallback_enabled", "device_user_busy_defer_enabled",
             "chat_sensitive_enabled", "chat_image_moderation_enabled",
             "chat_bot_enabled", "chat_bot_welcome_enabled"}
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
    "chat_bot_cooldown_seconds": (0, 3600),
    "chat_bot_daily_limit": (0, 100000),
    "relay_guard_poll_minutes": (1, 1440),
}
# Gate 20I：浮点范围键（阈值 GB / 恢复阈值 GB）
FLOAT_RANGES: dict[str, tuple[float, float]] = {
    "relay_guard_threshold_gb": (10.0, 10000.0),
    "relay_guard_recovery_gb": (0.0, 10000.0),
}
# Gate 13B：由服务端自动写入、不接受外部直接提交的字段
INTERNAL_KEYS = {"agc_verified_at", "vlm_last_status", "vlm_last_latency_ms",
                 "vlm_last_tested_at", "vision_fallback_last_status",
                 "vision_fallback_last_latency_ms", "vision_fallback_last_tested_at",
                 "chat_bot_daily_date", "chat_bot_daily_count"}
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
            "cf_monitor_base_url", "cf_monitor_server_id", "cf_monitor_relay_server_id",
            "cf_monitor_app_password", "cf_monitor_user_agent", "cf_monitor_default_hours",
            "relay_guard_aliyun_ak", "relay_guard_aliyun_sk", "relay_guard_aliyun_region",
            "relay_guard_ecs_instance_id", "relay_guard_cf_token", "relay_guard_cf_zone_id",
            "relay_guard_web_domain", "relay_guard_origin_cname", "relay_guard_relay_ip",
            "s3_provider", "s3_endpoint", "s3_region", "s3_bucket", "s3_access_key_id",
            "s3_public_base_url", "maintenance_resume_at", "maintenance_message"}
SECRET_KEYS = ("vlm_api_key", "vision_fallback_api_key", "chat_nsfw_api_key",
               "smtp_password", "agc_client_secret",
               "cf_monitor_app_password", "cf_monitor_user_agent", "s3_secret_access_key",
               "relay_guard_aliyun_sk", "relay_guard_cf_token")
# Gate 12E.1：个别密钥字段的独立长度上限（默认 512）
SECRET_MAX_LEN = {"cf_monitor_user_agent": 128, "relay_guard_aliyun_sk": 256,
                  "relay_guard_cf_token": 512}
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
    if key in FLOAT_RANGES:
        try:
            return float(raw)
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


def stored(key: str) -> bool:
    """Gate 17A：该键是否已在数据库被管理员显式保存（用于单源化优先级：DB 优先于 .env）。"""
    try:
        return str(key) in _load_raw()
    except Exception:  # noqa: BLE001 - 读取失败按未保存处理
        return False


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
    safe: dict[str, Any] = {k: v for k, v in eff.items() if k not in SECRET_KEYS}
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
    # Gate 16A：视觉模型最近一次测试状态（整数化便于前端直接展示状态灯）
    for _prefix in ("vlm", "vision_fallback"):
        _status = str(eff.get(_prefix + "_last_status") or "").strip().lower()
        safe[_prefix + "_last_status"] = _status if _status in {"ok", "error"} else ""
        try:
            safe[_prefix + "_last_latency_ms"] = int(eff.get(_prefix + "_last_latency_ms") or 0)
        except (TypeError, ValueError):
            safe[_prefix + "_last_latency_ms"] = 0
        try:
            safe[_prefix + "_last_tested_at"] = int(eff.get(_prefix + "_last_tested_at") or 0)
        except (TypeError, ValueError):
            safe[_prefix + "_last_tested_at"] = 0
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
    # Gate 20I：中转流量守护密钥只返回掩码与 has_* 标记
    rg_sk = str(eff.get("relay_guard_aliyun_sk") or "")
    safe["relay_guard_has_aliyun_sk"] = bool(rg_sk)
    safe["relay_guard_aliyun_sk_masked"] = mask_secret(rg_sk)
    rg_cf = str(eff.get("relay_guard_cf_token") or "")
    safe["relay_guard_has_cf_token"] = bool(rg_cf)
    safe["relay_guard_cf_token_masked"] = mask_secret(rg_cf)
    safe["relay_guard_aliyun_configured"] = bool(
        str(eff.get("relay_guard_aliyun_ak") or "").strip() and rg_sk)
    safe["relay_guard_cloudflare_configured"] = bool(
        rg_cf and str(eff.get("relay_guard_cf_zone_id") or "").strip())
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
    # Gate 16B：总群智能助手状态（复用模型 / 今日已调用次数 / 就绪标记）
    try:
        if str(eff.get("chat_bot_daily_date") or "") == time.strftime("%Y-%m-%d"):
            today_used = max(0, int(eff.get("chat_bot_daily_count") or 0))
        else:
            today_used = 0
    except (TypeError, ValueError):
        today_used = 0
    safe["chat_bot_today_used"] = today_used
    endpoint = cloud_model_endpoint()
    safe["chat_bot_model"] = str(endpoint.get("model") or "") if endpoint else ""
    safe["chat_bot_ready"] = bool(endpoint is not None)
    return safe


def update(values: dict[str, Any], *, actor_id: int = 0, source: str = "admin") -> dict[str, Any]:
    """校验并保存系统设置（只覆写请求中出现的键；空密钥不覆盖旧值）。"""
    if not isinstance(values, dict):
        raise ValueError("设置必须是对象")
    cleaned: dict[str, str] = {}
    for key, raw in values.items():
        if key not in DEFAULTS or key in INTERNAL_KEYS:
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
        if key in FLOAT_RANGES:
            try:
                number = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} 必须是数字") from exc
            low, high = FLOAT_RANGES[key]
            if not low <= number <= high:
                raise ValueError(f"{key} 必须在 {low:g}~{high:g} 之间")
            cleaned[key] = f"{number:g}"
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
            if key in ("cf_monitor_server_id", "cf_monitor_relay_server_id") and text:
                import re as _re

                if not _re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", text):
                    raise ValueError("节点 UUID 仅允许字母、数字与 . _ : -（最长 64 位）")
            if key == "cf_monitor_default_hours":
                normalized = normalize_cf_hours(text)
                if not normalized:
                    raise ValueError("默认时间窗仅支持 0.167 / 0.5 / 1 / 6 / 24")
                text = normalized
            if key == "relay_guard_aliyun_region":
                import re as _re_rg

                text = text or "ap-northeast-1"
                if not _re_rg.fullmatch(r"[a-z0-9-]{2,32}", text):
                    raise ValueError("阿里云地域格式不正确")
            if key == "relay_guard_aliyun_ak" and text:
                import re as _re_rg

                if not _re_rg.fullmatch(r"[A-Za-z0-9_-]{4,64}", text):
                    raise ValueError("阿里云 AccessKey ID 格式不正确")
            if key in ("relay_guard_ecs_instance_id", "relay_guard_cf_zone_id") and text:
                import re as _re_rg

                if not _re_rg.fullmatch(r"[A-Za-z0-9._:-]{1,80}", text):
                    raise ValueError("实例 / Zone 标识格式不正确")
            if key in ("relay_guard_web_domain", "relay_guard_origin_cname",
                       "relay_guard_relay_ip") and text:
                import re as _re_rg

                if not _re_rg.fullmatch(r"[A-Za-z0-9.\-:]{1,253}", text):
                    raise ValueError("域名 / CNAME / IP 格式不正确")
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
    # Gate 23A：模型凭据变更后重置最近一次测试状态灯（避免旧结果误导）
    changed_keys = set(cleaned)
    if changed_keys & {"vlm_provider", "vlm_base_url", "vlm_model", "vlm_api_key"}:
        cleaned.setdefault("vlm_last_status", "")
        cleaned.setdefault("vlm_last_latency_ms", "0")
        cleaned.setdefault("vlm_last_tested_at", "0")
    if changed_keys & {"vision_fallback_provider", "vision_fallback_base_url",
                       "vision_fallback_model", "vision_fallback_api_key"}:
        cleaned.setdefault("vision_fallback_last_status", "")
        cleaned.setdefault("vision_fallback_last_latency_ms", "0")
        cleaned.setdefault("vision_fallback_last_tested_at", "0")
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
    """Gate 22A-fix5：明确「开放注册」口径。

    - registration_enabled=True（开放注册）→ 免邀请码：invite_required 派生为 False；
      通过开放注册创建的用户仅限 FRP 助手渠道，自动归属初始管理员下级；
    - registration_enabled=False（开放注册关闭）→ 邀请注册：invite_required 派生为 True，
      仍严格要求有效邀请码。
    `invite_required` 开关保留存储兼容，但不再由管理员独立控制（由开放注册开关派生）。
    """
    eff = effective()
    open_registration = bool(eff.get("registration_enabled"))
    return {
        "registration_enabled": open_registration,
        "invite_required": not open_registration,
        "open_registration": open_registration,
        "invite_only": not open_registration,
    }


def vision_role_config(role: str) -> dict[str, Any]:
    """Gate 16A：读取指定角色视觉模型的当前配置（primary 兼容 .env 回退，密钥为解密后明文）。"""
    eff = effective()
    if str(role or "").strip().lower() == "fallback":
        return {
            "role": "fallback",
            "provider": str(eff.get("vision_fallback_provider") or ""),
            "base_url": str(eff.get("vision_fallback_base_url") or "").strip(),
            "api_key": str(eff.get("vision_fallback_api_key") or "").strip(),
            "model": str(eff.get("vision_fallback_model") or "").strip(),
            "timeout": int(eff.get("vision_fallback_timeout") or 30),
            "enabled": bool(eff.get("vision_fallback_enabled")),
        }
    return {
        "role": "primary",
        "provider": str(eff.get("vlm_provider") or ""),
        "base_url": resolved("vlm_base_url"),
        "api_key": resolved("vlm_api_key"),
        "model": resolved("vlm_model"),
        "timeout": int(eff.get("vlm_timeout") or 30),
        "enabled": bool(eff.get("vlm_enabled")),
    }


def record_vision_test(role: str, ok: bool, latency_ms: int) -> None:
    """Gate 16A：持久化视觉模型最近一次连通性测试状态与延迟（刷新页面后卡片状态灯可复现）。"""
    fallback = str(role or "").strip().lower() == "fallback"
    prefix = "vision_fallback_" if fallback else "vlm_"
    stamp = db.now()
    pairs = (
        (prefix + "last_status", "ok" if ok else "error"),
        (prefix + "last_latency_ms", str(max(0, int(latency_ms or 0)))),
        (prefix + "last_tested_at", str(stamp)),
    )
    with db.tx() as conn:
        for key, value in pairs:
            if key not in DEFAULTS:
                continue
            conn.execute(
                "INSERT INTO system_settings(key, value, updated_by, updated_at)"
                " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                " value = excluded.value, updated_by = excluded.updated_by,"
                " updated_at = excluded.updated_at",
                (key, value, "system", stamp),
            )


def vision_fallback_endpoint() -> dict[str, Any] | None:
    """Gate 14H：备用视觉模型端点；未开启或配置不完整返回 None。"""
    eff = effective()
    if not eff.get("vision_fallback_enabled"):
        return None
    base = str(eff.get("vision_fallback_base_url") or "").strip().rstrip("/")
    api_key = str(eff.get("vision_fallback_api_key") or "").strip()
    model = str(eff.get("vision_fallback_model") or "").strip()
    if not base or not api_key or not model or not base.startswith(("http://", "https://")):
        return None
    try:
        timeout = int(eff.get("vision_fallback_timeout") or 30)
    except (TypeError, ValueError):
        timeout = 30
    return {
        "provider": str(eff.get("vision_fallback_provider") or ""),
        "base_url": base,
        "api_key": api_key,
        "model": model,
        "timeout": max(5, min(20, timeout)),
    }


def cloud_model_endpoint() -> dict[str, Any] | None:
    """云端视觉模型端点：DB system_settings 优先，未配置项回退环境变量。

    Gate 12A：视觉模型 API 支持 .env 直接配置（SFA_VLM_BASE_URL / KEY / MODEL）：
    即使未在设置页开启开关，只要 .env 三项齐全即视为已启用。
    否则仅当 vlm_enabled=True 且 Base URL / API Key / Model 均有效时返回配置。
    """
    eff = effective()
    raw = _load_raw()

    def resolve(key: str, env_name: str) -> str:
        if raw.get(key, "").strip():
            return str(eff.get(key) or "").strip()
        return os.environ.get(env_name, "").strip()

    # Gate 17A：单源化 —— 开关以数据库 vlm_enabled 为唯一门控；.env 仅补 DB 未配置的字段，
    # 不再因为 .env 三项齐全就绕开管理员的「启用视觉模型」开关。
    if not eff.get("vlm_enabled"):
        return None
    base = resolve("vlm_base_url", ENV_FALLBACK["vlm_base_url"]).rstrip("/")
    api_key = resolve("vlm_api_key", ENV_FALLBACK["vlm_api_key"])
    model = resolve("vlm_model", ENV_FALLBACK["vlm_model"])
    if not base or not api_key or not model or not base.startswith(("http://", "https://")):
        return None
    try:
        timeout = int(eff.get("vlm_timeout") or 30)
    except (TypeError, ValueError):
        timeout = 30
    endpoint = {
        "provider": str(eff.get("vlm_provider") or ""),
        "base_url": base,
        "api_key": api_key,
        "model": model,
        "timeout": max(5, min(20, timeout)),
    }
    # Gate 14H：备用兜底端点（仅启用且配置完整时附加，保持旧调用方字典形状不变）
    fallback = vision_fallback_endpoint()
    if fallback is not None:
        endpoint["fallback"] = fallback
    return endpoint


def _write_setting_values(pairs: dict[str, Any], *, actor: str = "admin") -> None:
    """Gate 23A：底层写入（支持把密钥清空为空串；密钥仍走加密存储）。"""
    from . import crypto

    stamp = db.now()
    with db.tx() as conn:
        for key, raw in pairs.items():
            if key not in DEFAULTS:
                continue
            text = "" if raw is None else str(raw)
            stored = crypto.encrypt(text) if key in SECRET_KEYS and text else text
            conn.execute(
                "INSERT INTO system_settings(key, value, updated_by, updated_at)"
                " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                " value = excluded.value, updated_by = excluded.updated_by,"
                " updated_at = excluded.updated_at",
                (key, stored, str(actor)[:32], stamp),
            )


def clear_vision_role(role: str, *, actor: str = "admin") -> dict[str, Any]:
    """Gate 23A：清空删除主模型 / 备用模型槽位（含密钥、启用状态与测试状态）。"""
    fallback = str(role or "").strip().lower() == "fallback"
    prefix = "vision_fallback_" if fallback else "vlm_"
    _write_setting_values({
        prefix + "enabled": "false",
        prefix + "provider": "",
        prefix + "base_url": "",
        prefix + "model": "",
        prefix + "api_key": "",
        prefix + "timeout": "30",
        prefix + "last_status": "",
        prefix + "last_latency_ms": "0",
        prefix + "last_tested_at": "0",
    }, actor=actor)
    return effective()


def swap_vision_roles(*, actor: str = "admin") -> dict[str, Any]:
    """Gate 23A：一键互换主备模型槽位（配置、密钥、启用状态整组互换，测试状态重置）。"""
    primary = vision_role_config("primary")
    fallback = vision_role_config("fallback")
    _write_setting_values({
        "vlm_enabled": "true" if fallback["enabled"] else "false",
        "vlm_provider": fallback["provider"],
        "vlm_base_url": fallback["base_url"],
        "vlm_model": fallback["model"],
        "vlm_api_key": fallback["api_key"],
        "vlm_timeout": str(fallback["timeout"]),
        "vlm_last_status": "",
        "vlm_last_latency_ms": "0",
        "vlm_last_tested_at": "0",
        "vision_fallback_enabled": "true" if primary["enabled"] else "false",
        "vision_fallback_provider": primary["provider"],
        "vision_fallback_base_url": primary["base_url"],
        "vision_fallback_model": primary["model"],
        "vision_fallback_api_key": primary["api_key"],
        "vision_fallback_timeout": str(primary["timeout"]),
        "vision_fallback_last_status": "",
        "vision_fallback_last_latency_ms": "0",
        "vision_fallback_last_tested_at": "0",
    }, actor=actor)
    return effective()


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
