"""令牌、会话、限流与请求校验。

三条硬规则
----------
1. 数据库只存摘要（SHA-256），明文令牌只在签发的那一次响应里出现。
2. 比较一律用 `hmac.compare_digest`，不做字符串短路比较。
3. 任何 handler 都不信任请求体里的 user_id，用户身份只能从会话或 Bearer 令牌解出。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import config

DEVICE_PREFIX = "sfad_"
TICKET_BYTES = 16
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,188})[A-Za-z0-9]\.[A-Za-z]{2,12}$")


def new_secret(nbytes: int = 32, prefix: str = "") -> str:
    return prefix + secrets.token_hex(nbytes)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# Gate 13B：管理员密码哈希（PBKDF2-HMAC-SHA256，加盐，绝不存明文）
PASSWORD_ITERATIONS = 120_000
PASSWORD_MIN_LEN = 8


def hash_password(password: str) -> str:
    """生成 `pbkdf2_sha256$<iter>$<salt_hex>$<hash_hex>` 形式的密码哈希。"""
    text = str(password or "")
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", text.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${derived.hex()}"


def verify_password(stored: str, password: str) -> bool:
    """校验密码与存储哈希是否匹配（常量时间比较）。"""
    raw = str(stored or "")
    parts = raw.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = parts[3]
    except (TypeError, ValueError):
        return False
    derived = hashlib.pbkdf2_hmac("sha256", str(password or "").encode("utf-8"), salt, iterations)
    return hmac.compare_digest(expected, derived.hex())


def password_strong(password: str) -> tuple[bool, str]:
    """Gate 13B：管理员密码强度校验（≥8 位，且至少包含字母与数字）。"""
    text = str(password or "")
    if len(text) < PASSWORD_MIN_LEN:
        return False, f"密码至少需要 {PASSWORD_MIN_LEN} 位"
    if len(text) > 128:
        return False, "密码最长 128 位"
    has_alpha = any(ch.isalpha() for ch in text)
    has_digit = any(ch.isdigit() for ch in text)
    if not (has_alpha and has_digit):
        return False, "密码需同时包含字母与数字"
    return True, ""


def matches(stored_hash: str, plain: str) -> bool:
    if not stored_hash or not plain:
        return False
    return hmac.compare_digest(stored_hash, digest(plain))


def valid_email(email: str) -> bool:
    return bool(EMAIL_RE.match((email or "").strip()))


def mask_email(email: str) -> str:
    name, _, domain = (email or "").partition("@")
    if not domain:
        return "***"
    keep = name[:2] if len(name) > 2 else name[:1]
    return f"{keep}***@{domain}"


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


# ---------------------------------------------------------------- 会话

def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(config.get().secret_key, salt="sfa-session")


def issue_session(user_id: int, session_ver: int) -> str:
    return _serializer().dumps({"uid": int(user_id), "ver": int(session_ver)})


def read_session(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = _serializer().loads(raw, max_age=config.get().session_max_age)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or "uid" not in data:
        return None
    return data


# ---------------------------------------------------------------- 限流

class RateLimiter:
    """进程内滑动窗口。单实例部署够用；多实例需换 Redis，接口保持不变。"""

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, scope: str, key: str, limit: int, window: int) -> bool:
        if limit <= 0:
            return True
        moment = time.time()
        full_key = (scope, key)
        with self._lock:
            hits = [t for t in self._hits.get(full_key, ()) if moment - t < window]
            if len(hits) >= limit:
                self._hits[full_key] = hits
                return False
            hits.append(moment)
            self._hits[full_key] = hits
            if len(self._hits) > 4096:
                self._prune(moment)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def _prune(self, moment: float) -> None:
        for key in [k for k, v in self._hits.items() if not v or moment - v[-1] > 3600]:
            self._hits.pop(key, None)


limiter = RateLimiter()


class AccountRateLimiter:
    """Gate 10C：按 IP + 账号双维度限频的轻量内存滑动窗口。

    - 覆盖登录、注册、发验证码、UDID 提交与管理员写接口；
    - 超限返回 False 并写入 `rate_limited` 审计日志（由调用方决定是否记）；
    - 进程内实现，单实例部署足够。
    """

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, scope: str, ip: str, account: str, limit: int, window: int) -> bool:
        if limit <= 0:
            return True
        moment = time.time()
        keys = [(scope, f"ip:{ip or '-'}"), (scope, f"acct:{(account or '').lower() or '-'}")]
        with self._lock:
            # 先全部检查，任一维度超限即拒绝（不消费另一维度额度）
            for full_key in keys:
                hits = [t for t in self._hits.get(full_key, ()) if moment - t < window]
                self._hits[full_key] = hits
                if len(hits) >= limit:
                    return False
            for full_key in keys:
                self._hits.setdefault(full_key, []).append(moment)
            if len(self._hits) > 8192:
                self._prune(moment)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def _prune(self, moment: float) -> None:
        for key in [k for k, v in self._hits.items() if not v or moment - v[-1] > 3600]:
            self._hits.pop(key, None)


account_limiter = AccountRateLimiter()


def throttle(scope: str, ip: str, account: str, limit: int, window: int, *,
             actor_id: int = 0) -> bool:
    """统一入口：允许返回 True；超限记审计并返回 False。"""
    if account_limiter.allow(scope, ip, account, limit, window):
        return True
    try:
        from . import db

        db.audit("rate_limited", actor_type="user", actor_id=int(actor_id or 0),
                 target=scope, ip=ip or "", detail=f"limit={limit}/{window}s acct={account[:64]}")
    except Exception:  # noqa: BLE001 - 审计失败不影响拒绝
        pass
    return False


# ---------------------------------------------------------------- 请求信息

def client_ip(request: Request) -> str:
    """取真实客户端 IP。

    只信任来自本机反代/隧道的转发头：生产入口是 Cloudflare Tunnel，
    cloudflared 与 sfa-web 同机，peer 恒为 127.0.0.1，此时以 CF-Connecting-IP 为准，
    否则所有用户会共用 127.0.0.1 而被限流误伤。
    """
    peer = (request.client.host if request.client else "")[:64]
    if peer.startswith("127.") or peer in {"::1", "localhost"}:
        forwarded = request.headers.get("cf-connecting-ip", "").strip()
        if forwarded:
            return forwarded[:64]
        chain = request.headers.get("x-forwarded-for", "")
        if chain:
            return chain.split(",")[0].strip()[:64]
    return peer


def _host_of(value: str) -> str:
    try:
        return (urlsplit(value).hostname or "").lower()
    except ValueError:
        return ""


def origin_ok(request: Request) -> bool:
    """写操作的同源校验：只比主机名，不比协议与路径。

    为什么不再比 scheme：生产入口是 Cloudflare Tunnel + TLS 终止，
    uvicorn 能否看到 `X-Forwarded-Proto: https` 取决于 cloudflared 走的是
    127.0.0.1 还是 ::1；用 scheme 参与比较会让“隧道连接方式”影响业务可用性。
    这里改为「Origin 的主机名 ∈ 本站已知主机名」，攻击面等价（跨站请求的 Origin 仍是外部域名），
    但不依赖代理是否正确传协议头。
    """
    if not config.get().enforce_origin:
        return True
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    origin_host = _host_of(origin)
    if not origin_host:
        # Chrome 在某些上下文会发 `Origin: null`（不透明源），此时拿不到主机名。
        # 退一步信任浏览器自己声明的 Sec-Fetch-Site；它由浏览器写入，脚本无法伪造。
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        allowed_by_fetch = fetch_site in {"same-origin", "same-site", "none"}
        logging.getLogger("sfa.security").warning(
            "origin_opaque origin=%r fetch_site=%r peer=%r host=%r referer=%r "
            "xfh=%r xfp=%r allowed=%s",
            origin, fetch_site,
            (request.client.host if request.client else ""),
            request.headers.get("host"), request.headers.get("referer"),
            request.headers.get("x-forwarded-host"), request.headers.get("x-forwarded-proto"),
            allowed_by_fetch,
        )
        return allowed_by_fetch

    candidates = {_host_of(config.get().public_url), _host_of(str(request.base_url))}
    candidates.update(_host_of(item) for item in config.get().allowed_origins)
    forwarded_host = (request.headers.get("host") or "").split(":")[0]
    if forwarded_host:
        candidates.add(forwarded_host.lower())
    candidates.discard("")
    allowed = origin_host in candidates
    if not allowed:
        logging.getLogger("sfa.security").warning(
            "origin_rejected origin=%r origin_host=%r allowed_hosts=%s host=%r "
            "referer=%r xfh=%r xfp=%r sec_fetch_site=%r peer=%r base_url=%r public_url=%r",
            origin, origin_host, sorted(candidates),
            request.headers.get("host"), request.headers.get("referer"),
            request.headers.get("x-forwarded-host"), request.headers.get("x-forwarded-proto"),
            request.headers.get("sec-fetch-site"),
            (request.client.host if request.client else ""),
            str(request.base_url), config.get().public_url,
        )
    return allowed


def bearer_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


def ticket_payload(base_url: str, ticket: str) -> str:
    """二维码内容：只有短票据，没有任何密钥、地址或端口。"""
    return f"sfa://bind/{ticket}"