"""敏感字段静态加密（Gate 10C）：仅依赖标准库，兼容旧明文。

- 主密钥：环境变量 `SFA_MASTER_KEY` 优先；未设置时自动生成 `<data_dir>/.master.key`
  并设置权限 0600（容器内 `/srv/sfa/data/.master.key`）。
- 密文格式：`enc:v1:<nonce_hex>:<cipher_hex>:<tag_hex>`；
  解密时若值不是 `enc:v1:` 开头则原样返回（平滑兼容旧明文数据），
  下次写入自动升级为密文。
- 算法：HMAC-SHA256 计数器模式流加密 + Encrypt-then-MAC 完整性校验。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

from . import config

PREFIX = "enc:v1:"
_KEY_CACHE: dict[str, bytes] = {}


def _key_file() -> Path:
    return Path(config.get().data_dir) / ".master.key"


def _read_or_create_key_file() -> bytes:
    path = _key_file()
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            return hashlib.sha256(raw.encode("utf-8")).digest()
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    material = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    path.write_text(material + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return hashlib.sha256(material.encode("utf-8")).digest()


def master_key() -> bytes:
    """取 32 字节主密钥：环境变量 > 密钥文件 > 自动生成 0600 文件。"""
    env = os.environ.get("SFA_MASTER_KEY", "").strip()
    cache_key = f"env:{hashlib.sha256(env.encode()).hexdigest()}" if env else f"file:{_key_file()}"
    if cache_key in _KEY_CACHE:
        return _KEY_CACHE[cache_key]
    key = hashlib.sha256(env.encode("utf-8")).digest() if env else _read_or_create_key_file()
    _KEY_CACHE[cache_key] = key
    return key


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, b"stream" + nonce + counter.to_bytes(8, "big"),
                         hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(plain: str) -> str:
    """加密明文；空串原样返回（不加密空值）。"""
    text = str(plain or "")
    if not text:
        return ""
    if is_encrypted(text):
        return text
    key = master_key()
    nonce = secrets.token_bytes(16)
    data = text.encode("utf-8")
    cipher = bytes(a ^ b for a, b in zip(data, _keystream(key, nonce, len(data)), strict=True))
    tag = hmac.new(key, b"tag" + nonce + cipher, hashlib.sha256).digest()[:16]
    return PREFIX + nonce.hex() + ":" + cipher.hex() + ":" + tag.hex()


def decrypt(value: str) -> str:
    """解密；非密文（旧明文）原样返回；损坏密文按空串处理避免泄露异常细节。"""
    text = str(value or "")
    if not is_encrypted(text):
        return text
    try:
        body = text[len(PREFIX):]
        nonce_hex, cipher_hex, tag_hex = body.split(":")
        nonce = bytes.fromhex(nonce_hex)
        cipher = bytes.fromhex(cipher_hex)
        tag = bytes.fromhex(tag_hex)
    except (ValueError, TypeError):
        return ""
    key = master_key()
    expected = hmac.new(key, b"tag" + nonce + cipher, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(expected, tag):
        return ""
    plain = bytes(a ^ b for a, b in zip(cipher, _keystream(key, nonce, len(cipher)), strict=True))
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def reset_cache() -> None:
    """测试用：清空主密钥缓存。"""
    _KEY_CACHE.clear()
