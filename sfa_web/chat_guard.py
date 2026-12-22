"""Gate 14I：聊天防刷屏限频、敏感词过滤与图片内容安全审核。

- 限频：按用户维度的滑动窗口（文本 10 秒 ≤ 5 条、每分钟 ≤ 20 条；图片每分钟 ≤ 5 张；
  短时间连续发送完全相同内容自动拦截）；管理员豁免限频，阈值可由管理员在系统设置调整。
- 敏感词：开关 + 内置精简基础词库 + 管理员自定义词库（每行一词）；命中拦截并写审计日志。
- 图片审核：两种公益友好模式 ——
    A. `vlm`：复用已配置的云端视觉模型（含主备兜底）做极简合规判定；
    B. `external`：通用外部 NSFW / 内容审核 API（Base URL + API Key 加密存储 + 阈值 + json/multipart）；
  审核异常时按管理员策略「保守拦截（block）」或「放行并记录审计（allow）」。
- 违规图片在落盘 / 上传 S3 / 广播之前即被拒绝，并向发送者返回明确提示。
"""
from __future__ import annotations

import base64
import json
import math
import re
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import cloud_vlm, db, system_settings

# 内置精简基础违禁词（与管理员自定义词库合并；管理员可在后台随时补充）
BASE_SENSITIVE_WORDS: tuple[str, ...] = (
    "代开发票", "办假证", "裸聊", "约炮", "赌博网站", "枪支买卖", "刷单返利", "加微信领福利",
)
MAX_SENSITIVE_WORDS_LEN = 4000

_LOCK = threading.RLock()
_WINDOWS: dict[tuple[int, str], list[float]] = {}
_LAST_TEXT: dict[int, dict[str, Any]] = {}

# 相同内容刷屏判定窗口（秒）与触发次数（第 3 次起拦截）
DUP_WINDOW_SECONDS = 10.0
DUP_MAX_REPEATS = 2
TEXT_WINDOW_SHORT = 10.0
TEXT_WINDOW_LONG = 60.0


class ChatRateLimited(RuntimeError):
    """发言 / 上传过快（HTTP 429，附带建议等待秒数）。"""

    def __init__(self, message: str, retry_after: int = 1) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class ChatSensitiveError(ValueError):
    """文本包含不合规敏感词。"""


class ImageRejected(ValueError):
    """图片未通过安全审核（或审核服务不可用被保守拦截）。"""


def reset() -> None:
    """测试用：清空限频滑动窗口与重复内容记录。"""
    with _LOCK:
        _WINDOWS.clear()
        _LAST_TEXT.clear()


# ---------------------------------------------------------------- 阈值读取
def _setting_int(key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(system_settings.get(key, default) or default)
    except Exception:  # noqa: BLE001 - 设置读取失败按默认值
        return default
    return max(low, min(high, value))


def text_limits() -> tuple[int, int]:
    """文本限频阈值：(每 10 秒上限, 每分钟上限)。"""
    return (_setting_int("chat_rate_text_10s", 5, 1, 60),
            _setting_int("chat_rate_text_min", 20, 1, 200))


def image_limit() -> int:
    """图片上传限频阈值：每分钟上限。"""
    return _setting_int("chat_rate_image_min", 5, 1, 60)


def image_max_bytes() -> int:
    """单张图片大小硬上限（字节）：默认 5MB，可在系统设置 1~10MB 调整。"""
    return _setting_int("chat_image_max_mb", 5, 1, 10) * 1024 * 1024


def _is_admin(user: dict[str, Any] | None) -> bool:
    return str((user or {}).get("role") or "") == "admin"


# ---------------------------------------------------------------- 滑动窗口限频
def _hit_window(key: tuple[int, str], *, limit: int, window: float, message: str) -> None:
    now = time.monotonic()
    with _LOCK:
        bucket = [t for t in _WINDOWS.get(key, []) if now - t < window]
        if len(bucket) >= limit:
            oldest = bucket[0]
            retry = max(1, int(math.ceil(window - (now - oldest))))
            _WINDOWS[key] = bucket
            raise ChatRateLimited(message.format(seconds=retry), retry_after=retry)
        bucket.append(now)
        _WINDOWS[key] = bucket


def record_text_window(uid: int) -> None:
    """记录一次文本发送时间戳（调用方需先通过 check_text 校验）。"""
    now = time.monotonic()
    with _LOCK:
        for window in (TEXT_WINDOW_SHORT, TEXT_WINDOW_LONG):
            key = (int(uid), f"text:{int(window)}")
            bucket = [t for t in _WINDOWS.get(key, []) if now - t < window]
            bucket.append(now)
            _WINDOWS[key] = bucket


def record_image_window(uid: int) -> None:
    now = time.monotonic()
    with _LOCK:
        key = (int(uid), "image:60")
        bucket = [t for t in _WINDOWS.get(key, []) if now - t < 60.0]
        bucket.append(now)
        _WINDOWS[key] = bucket


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _duplicate_hit(uid: int, text: str) -> int | None:
    """连续短时间发送完全相同内容判定；返回建议等待秒数，未命中返回 None。"""
    norm = _normalize_text(text)
    if not norm:
        return None
    now = time.monotonic()
    with _LOCK:
        item = _LAST_TEXT.get(int(uid))
        if not item or item.get("text") != norm or now - float(item.get("at") or 0) > DUP_WINDOW_SECONDS:
            return None
        times = [t for t in item.get("times", []) if now - t < DUP_WINDOW_SECONDS]
        if len(times) >= DUP_MAX_REPEATS:
            oldest = min(times) if times else now
            return max(1, int(math.ceil(DUP_WINDOW_SECONDS - (now - oldest))))
        return None


def _remember_text(uid: int, text: str) -> None:
    norm = _normalize_text(text)
    if not norm:
        return
    now = time.monotonic()
    with _LOCK:
        item = _LAST_TEXT.get(int(uid))
        if not item or item.get("text") != norm or now - float(item.get("at") or 0) > DUP_WINDOW_SECONDS:
            _LAST_TEXT[int(uid)] = {"text": norm, "at": now, "times": [now]}
        else:
            times = [t for t in item.get("times", []) if now - t < DUP_WINDOW_SECONDS]
            times.append(now)
            item["times"] = times
            item["at"] = now


def check_text(user: dict[str, Any], text: str) -> None:
    """文本发言校验：敏感词 + 重复内容 + 滑动窗口限频（管理员豁免限频，敏感词仍校验）。

    校验通过后自行记录本次发送的时间戳与内容指纹；被拒绝时不占用额度。
    """
    if not isinstance(text, str):
        return
    _check_sensitive(user, text)
    if _is_admin(user):
        return
    uid = int(user.get("id") or 0)
    short_limit, long_limit = text_limits()
    wait = _duplicate_hit(uid, text)
    if wait is not None:
        raise ChatRateLimited(f"请勿连续发送相同内容，请稍等 {wait} 秒后再试", retry_after=wait)
    # 先看长窗口（每分钟）再短窗口（10 秒），提示更符合直觉
    _hit_short = time.monotonic()
    with _LOCK:
        bucket10 = [t for t in _WINDOWS.get((uid, f"text:{int(TEXT_WINDOW_SHORT)}"), [])
                    if _hit_short - t < TEXT_WINDOW_SHORT]
        bucket60 = [t for t in _WINDOWS.get((uid, f"text:{int(TEXT_WINDOW_LONG)}"), [])
                    if _hit_short - t < TEXT_WINDOW_LONG]
        if len(bucket60) >= long_limit:
            retry = max(1, int(math.ceil(TEXT_WINDOW_LONG - (_hit_short - bucket60[0]))))
            raise ChatRateLimited(f"发言过快，请稍等 {retry} 秒后再试", retry_after=retry)
        if len(bucket10) >= short_limit:
            retry = max(1, int(math.ceil(TEXT_WINDOW_SHORT - (_hit_short - bucket10[0]))))
            raise ChatRateLimited(f"发言过快，请稍等 {retry} 秒后再试", retry_after=retry)
    record_text_window(uid)
    _remember_text(uid, text)


def check_image_rate(user: dict[str, Any]) -> None:
    """图片上传限频：每分钟上限（管理员豁免）。"""
    if _is_admin(user):
        return
    uid = int(user.get("id") or 0)
    limit = image_limit()
    now = time.monotonic()
    with _LOCK:
        bucket = [t for t in _WINDOWS.get((uid, "image:60"), []) if now - t < 60.0]
        if len(bucket) >= limit:
            retry = max(1, int(math.ceil(60.0 - (now - bucket[0]))))
            _WINDOWS[(uid, "image:60")] = bucket
            raise ChatRateLimited(f"上传图片过快，请稍等 {retry} 秒后再试", retry_after=retry)
    record_image_window(uid)


# ---------------------------------------------------------------- 敏感词
def sensitive_words() -> list[str]:
    """生效词库：内置基础词 + 管理员自定义（每行一词，去重，忽略空行与 # 注释）。"""
    custom = str(system_settings.get("chat_sensitive_words", "") or "")
    words: list[str] = list(BASE_SENSITIVE_WORDS)
    seen = {w.lower() for w in words}
    for line in custom.replace("\r", "\n").split("\n"):
        word = line.strip()
        if not word or word.startswith("#"):
            continue
        if word.lower() in seen:
            continue
        seen.add(word.lower())
        words.append(word)
    return words


def find_sensitive(text: str) -> str:
    """返回命中的第一个敏感词；未命中返回空串。"""
    raw = str(text or "")
    if not raw:
        return ""
    lowered = raw.lower()
    compact = re.sub(r"\s+", "", lowered)
    for word in sensitive_words():
        token = word.lower()
        if token and (token in lowered or re.sub(r"\s+", "", token) in compact):
            return word
    return ""


def _check_sensitive(user: dict[str, Any], text: str) -> None:
    try:
        enabled = bool(system_settings.get("chat_sensitive_enabled", True))
    except Exception:  # noqa: BLE001
        enabled = True
    if not enabled:
        return
    hit = find_sensitive(text)
    if not hit:
        return
    try:
        db.audit("chat.sensitive.block", actor_type="user", actor_id=int(user.get("id") or 0),
                 detail=f"word={hit}"[:200])
    except Exception:  # noqa: BLE001 - 审计失败不影响拦截
        pass
    raise ChatSensitiveError("消息包含不合规内容，无法发送")


# ---------------------------------------------------------------- 图片内容审核
def _data_url(data: bytes, mime: str) -> str:
    return "data:" + (mime or "image/jpeg") + ";base64," + base64.b64encode(data).decode("ascii")


def _extract_json(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.I)
    candidates = [fenced.group(1).strip()] if fenced else []
    candidates.append(raw)
    candidates.extend(m.group(0) for m in re.finditer(r"\{[\s\S]*?\}", raw))
    for item in candidates:
        try:
            parsed = json.loads(item)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _verdict_from_payload(payload: Any, threshold: float) -> tuple[bool, str] | None:
    """兼容常见 NSFW API 响应字段：safe / nsfw / score / label / reason。"""
    if not isinstance(payload, dict):
        return None
    for container in (payload, payload.get("data"), payload.get("result")):
        if not isinstance(container, dict):
            continue
        reason = str(container.get("reason") or container.get("label")
                     or container.get("message") or "").strip()[:120]
        if isinstance(container.get("safe"), bool):
            return bool(container["safe"]), reason
        for flag in ("nsfw", "blocked", "is_nsfw", "porn"):
            if isinstance(container.get(flag), bool):
                return (not bool(container[flag])), reason
        for score_key in ("score", "nsfw_score", "probability", "porn_score"):
            if container.get(score_key) is not None:
                try:
                    score = float(container[score_key])
                except (TypeError, ValueError):
                    continue
                if score > 1.0:  # 百分制
                    score = score / 100.0
                return (score < threshold), reason or f"风险分 {score:.2f}"
    return None


def _vlm_verdict(data: bytes, mime: str) -> tuple[bool, str]:
    endpoint = system_settings.cloud_model_endpoint()
    if endpoint is None:
        raise RuntimeError("云端视觉模型未启用或配置不完整")
    prompt = (
        "你是图片内容安全审核员。判断这张图片是否包含色情低俗、血腥暴恐或违法违规内容。"
        "正常的游戏截图（花园、作物、聊天界面）必须判定为安全。"
        "仅输出 JSON：{\"safe\": true 或 false, \"reason\": \"不超过 20 字的简短原因\"}。"
    )
    body = {
        "model": endpoint.get("model") or "",
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": _data_url(data, mime)}},
            {"type": "text", "text": prompt},
        ]}],
        "temperature": 0,
        "max_tokens": 96,
        "stream": False,
    }

    def validate(resp: Any) -> bool:
        if not isinstance(resp, dict):
            return False
        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices:
            return False
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            return False
        return _extract_json(str(message.get("content") or "")) is not None

    resp = cloud_vlm.complete(endpoint, body, validate=validate)
    choices = resp.get("choices") or []
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else {}
    parsed = _extract_json(str((message or {}).get("content") or "")) or {}
    if "safe" not in parsed:
        raise RuntimeError("视觉模型审核结果缺少 safe 字段")
    return bool(parsed.get("safe")), str(parsed.get("reason") or "")[:120]


def _external_verdict(data: bytes, mime: str) -> tuple[bool, str]:
    base = str(system_settings.get("chat_nsfw_base_url", "") or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise RuntimeError("外部审核接口 Base URL 未配置")
    api_key = str(system_settings.get("chat_nsfw_api_key", "") or "").strip()
    api_format = str(system_settings.get("chat_nsfw_api_format", "json") or "json")
    try:
        threshold = float(system_settings.get("chat_nsfw_threshold", "0.60") or 0.6)
    except (TypeError, ValueError):
        threshold = 0.6
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    if api_format == "multipart":
        boundary = "----SfaChatImageBoundary7d1f3a"
        head = (
            f"--{boundary}\r\n"
            "Content-Disposition: form-data; name=\"file\"; filename=\"image.jpg\"\r\n"
            f"Content-Type: {mime or 'image/jpeg'}\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        payload = head + data + tail
        headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
    else:
        payload = json.dumps({"image": _data_url(data, mime), "threshold": threshold}).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(base, data=payload, method="POST", headers=headers)
    try:
        with urlopen(request, timeout=20) as response:  # noqa: S310 - 管理员配置的接口地址
            raw = response.read(128 * 1024)
    except HTTPError as exc:
        raise RuntimeError(f"审核接口 HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"审核接口网络异常：{type(exc).__name__}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("审核接口响应不是合法 JSON") from exc
    verdict = _verdict_from_payload(parsed, threshold)
    if verdict is None:
        raise RuntimeError("审核接口响应缺少 safe / nsfw / score 字段")
    return verdict


def moderation_enabled() -> bool:
    try:
        return bool(system_settings.get("chat_image_moderation_enabled", False))
    except Exception:  # noqa: BLE001
        return False


def moderation_mode() -> str:
    try:
        mode = str(system_settings.get("chat_image_moderation_mode", "vlm") or "vlm")
    except Exception:  # noqa: BLE001
        return "vlm"
    return mode if mode in {"vlm", "external"} else "vlm"


def fail_policy() -> str:
    try:
        policy = str(system_settings.get("chat_image_moderation_fail_policy", "block") or "block")
    except Exception:  # noqa: BLE001
        return "block"
    return policy if policy in {"block", "allow"} else "block"


def probe_image(data: bytes, mime: str = "image/jpeg", *, mode: str | None = None) -> dict[str, Any]:
    """直接调用指定审核模式并返回结果（供管理员「测试审核接口」按钮使用）。"""
    chosen = mode if mode in {"vlm", "external"} else moderation_mode()
    started = time.monotonic()
    try:
        safe, reason = _vlm_verdict(data, mime) if chosen == "vlm" else _external_verdict(data, mime)
    except Exception as exc:  # noqa: BLE001 - 测试接口返回可读错误
        return {"ok": False, "safe": None, "mode": chosen,
                "msg": str(exc)[:200] or type(exc).__name__,
                "latency_ms": int((time.monotonic() - started) * 1000)}
    return {"ok": True, "safe": bool(safe), "mode": chosen, "reason": reason,
            "msg": "图片安全" if safe else f"判定不合规：{reason or '未通过审核'}",
            "latency_ms": int((time.monotonic() - started) * 1000)}


def check_image(user: dict[str, Any], data: bytes, mime: str = "image/jpeg") -> None:
    """图片合规校验：未启用直接放行；不通过抛 ImageRejected 并写审计日志。"""
    if not moderation_enabled():
        return
    mode = moderation_mode()
    uid = int(user.get("id") or 0)
    try:
        safe, reason = _vlm_verdict(data, mime) if mode == "vlm" else _external_verdict(data, mime)
    except Exception as exc:  # noqa: BLE001 - 审核服务异常按管理员策略兜底
        policy = fail_policy()
        try:
            db.audit("chat.image.moderation.error", actor_type="user", actor_id=uid,
                     detail=f"mode={mode} policy={policy} error={type(exc).__name__}: {str(exc)[:120]}"[:200])
        except Exception:  # noqa: BLE001
            pass
        if policy == "allow":
            return
        raise ImageRejected("图片审核服务暂时不可用，已保守拦截，请稍后重试") from exc
    if safe:
        return
    try:
        db.audit("chat.image.blocked", actor_type="user", actor_id=uid,
                 detail=f"mode={mode} reason={reason or '不合规'}"[:200])
    except Exception:  # noqa: BLE001
        pass
    raise ImageRejected("图片未通过安全审核，禁止发布违规内容")
