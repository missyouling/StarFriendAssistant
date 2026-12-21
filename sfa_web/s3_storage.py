"""Gate 14B：S3 兼容对象存储（标准库 hmac/hashlib 实现最小 AWS Signature V4）。

仅实现聊天图片需要的三个操作：PUT / GET / DELETE，支持 Path-Style 与 Virtual-Hosted 两种寻址。
不新增第三方依赖；密钥由 system_settings 以 `.master.key` 的 `enc:v1:` 加密存储。
未启用或未配置完整时，聊天模块自动降级到本地 `/data/chat_media/`。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from . import system_settings

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
ALGORITHM = "AWS4-HMAC-SHA256"
SERVICE = "s3"
TIMEOUT = 8.0

# Gate 14B：内置国内常见 S3 供应商预设（Endpoint 仅为示例占位，可按需修改）
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "bitiful": {
        "label": "缤纷云（Bitiful）",
        "endpoint": "https://s3.bitiful.net",
        "region": "cn-east-1",
        "path_style": True,
        "note": "缤纷云对象存储 S3 兼容接口，建议开启 Path-Style 寻址",
    },
    "qiniu": {
        "label": "七牛云（Kodo）",
        "endpoint": "https://s3.cn-east-1.qiniucs.com",
        "region": "cn-east-1",
        "path_style": True,
        "note": "七牛云 Kodo 的 S3 兼容域名，Region 需与存储区域一致",
    },
    "cos": {
        "label": "腾讯云（COS）",
        "endpoint": "https://cos.ap-guangzhou.myqcloud.com",
        "region": "ap-guangzhou",
        "path_style": False,
        "note": "腾讯云 COS 默认使用 Virtual-Hosted 风格（Bucket 作为子域名）",
    },
    "oss": {
        "label": "阿里云（OSS）",
        "endpoint": "https://oss-cn-hangzhou.aliyuncs.com",
        "region": "cn-hangzhou",
        "path_style": False,
        "note": "阿里云 OSS 默认使用 Virtual-Hosted 风格（Bucket 作为子域名）",
    },
    "r2": {
        "label": "Cloudflare R2",
        "endpoint": "https://<account_id>.r2.cloudflarestorage.com",
        "region": "auto",
        "path_style": True,
        "note": "把 <account_id> 替换为 Cloudflare 账号 ID，Region 固定 auto",
    },
    "custom": {
        "label": "自定义兼容 S3",
        "endpoint": "https://s3.example.com",
        "region": "us-east-1",
        "path_style": True,
        "note": "任意兼容 S3 协议的对象存储服务，按服务商文档填写 Endpoint 与 Region",
    },
}


def config() -> dict[str, Any]:
    """从系统设置读取生效的 S3 配置（密钥已解密）。"""
    eff = system_settings.effective()
    provider = str(eff.get("s3_provider") or "custom").strip().lower()
    if provider not in PROVIDER_PRESETS:
        provider = "custom"
    return {
        "enabled": bool(eff.get("s3_enabled")),
        "provider": provider,
        "endpoint": str(eff.get("s3_endpoint") or "").strip().rstrip("/"),
        "region": str(eff.get("s3_region") or "").strip() or "us-east-1",
        "bucket": str(eff.get("s3_bucket") or "").strip(),
        "access_key_id": str(eff.get("s3_access_key_id") or ""),
        "secret_access_key": str(eff.get("s3_secret_access_key") or ""),
        "public_base_url": str(eff.get("s3_public_base_url") or "").strip().rstrip("/"),
        "path_style": bool(eff.get("s3_path_style", True)),
        "retention_days": int(eff.get("chat_retention_days") or 3),
        "cleanup_interval_days": int(eff.get("chat_cleanup_interval_days") or 3),
    }


def ready(cfg: dict[str, Any] | None = None) -> bool:
    """是否已启用且配置完整（Endpoint / Bucket / AK / SK）。"""
    c = cfg or config()
    return bool(c["enabled"] and c["endpoint"] and c["bucket"]
                and c["access_key_id"] and c["secret_access_key"])


# ---------------------------------------------------------------- AWS Signature V4

def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret: str, date_stamp: str, region: str) -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, SERVICE)
    return _hmac_sha256(k_service, "aws4_request")


def _canonical_query(params: dict[str, str] | None) -> str:
    if not params:
        return ""
    pairs = sorted((urllib.parse.quote(str(k), safe="-_.~"),
                    urllib.parse.quote(str(v), safe="-_.~")) for k, v in params.items())
    return "&".join(f"{k}={v}" for k, v in pairs)


def build_target(cfg: dict[str, Any], key: str) -> tuple[str, str, str]:
    """返回 (scheme, host, canonical_uri)。支持 Path-Style 与 Virtual-Hosted。"""
    parsed = urllib.parse.urlsplit(cfg["endpoint"])
    scheme = parsed.scheme or "https"
    host = parsed.hostname or ""
    port = parsed.port
    host_header = f"{host}:{port}" if port else host
    encoded_key = urllib.parse.quote(key.lstrip("/"), safe="/-_.~")
    if cfg.get("path_style", True):
        base_path = parsed.path.rstrip("/")
        bucket = str(cfg.get("bucket") or "").strip()
        prefix = f"/{bucket}" if bucket else ""
        canonical_uri = f"{base_path}{prefix}/{encoded_key}"
    else:
        bucket = str(cfg.get("bucket") or "").strip()
        host_header = f"{bucket}.{host_header}" if bucket else host_header
        canonical_uri = f"/{encoded_key}"
    return scheme, host_header, canonical_uri


def sign_headers(cfg: dict[str, Any], method: str, key: str, payload: bytes = b"",
                 *, now: _dt.datetime | None = None,
                 content_type: str = "") -> tuple[str, dict[str, str]]:
    """计算 SigV4 请求头与完整 URL。"""
    moment = now or _dt.datetime.now(_dt.UTC)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = moment.strftime("%Y%m%d")
    scheme, host, canonical_uri = build_target(cfg, key)
    payload_hash = hashlib.sha256(payload).hexdigest() if payload else EMPTY_SHA256
    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        headers["content-type"] = content_type
    signed_headers = ";".join(sorted(headers.keys()))
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers.keys()))
    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        "",
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    scope = f"{date_stamp}/{cfg['region']}/{SERVICE}/aws4_request"
    string_to_sign = "\n".join([
        ALGORITHM,
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signature = hmac.new(
        _signing_key(cfg["secret_access_key"], date_stamp, cfg["region"]),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    authorization = (
        f"{ALGORITHM} Credential={cfg['access_key_id']}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    auth_header = authorization
    request_headers = {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": auth_header,
    }
    if content_type:
        request_headers["Content-Type"] = content_type
    url = f"{scheme}://{host}{canonical_uri}"
    return url, request_headers


def _send(cfg: dict[str, Any], method: str, key: str, payload: bytes = b"",
          *, content_type: str = "", timeout: float = TIMEOUT) -> tuple[int, bytes]:
    url, headers = sign_headers(cfg, method, key, payload, content_type=content_type)
    data = payload if method.upper() in {"PUT", "POST"} else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 管理员配置的地址
            body = response.read()
            status = int(getattr(response, "status", 200) or 200)
            return status, body
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(2048).decode("utf-8", "replace").strip()[:200]
        except Exception:  # noqa: BLE001
            detail = ""
        raise RuntimeError(f"HTTP {exc.code} {detail}".strip()) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"网络请求失败：{type(exc).__name__}: {exc}") from exc


def put_object(cfg: dict[str, Any], key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
    _send(cfg, "PUT", key, data, content_type=content_type)


def get_object(cfg: dict[str, Any], key: str) -> bytes:
    _status, body = _send(cfg, "GET", key)
    return body


def delete_object(cfg: dict[str, Any], key: str) -> None:
    _send(cfg, "DELETE", key)


def test_connection(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """实际上传 / 读取 / 删除一个微小探针对象，验证读写删权限。"""
    c = cfg or config()
    if not (c.get("endpoint") and c.get("bucket") and c.get("access_key_id")
            and c.get("secret_access_key")):
        return {"ok": False, "msg": "请先填写 Endpoint / Bucket / Access Key ID / Secret Access Key"}
    probe_key = f"sfa-probe/{uuid.uuid4().hex}.txt"
    payload = f"sfa s3 probe {int(time.time())}".encode()
    started = time.monotonic()
    try:
        put_object(c, probe_key, payload, "text/plain; charset=utf-8")
        fetched = get_object(c, probe_key)
        if fetched != payload:
            return {"ok": False, "msg": "探针对象读取内容与上传不一致"}
        delete_object(c, probe_key)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "msg": f"连接失败：{exc}"}
    latency = int((time.monotonic() - started) * 1000)
    return {"ok": True, "msg": "连接成功（上传 / 读取 / 删除均通过）", "latency_ms": latency,
            "bucket": c.get("bucket", ""), "provider": c.get("provider", "custom")}
