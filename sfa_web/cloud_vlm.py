"""云端视觉模型（OpenAI 兼容）最小客户端：连通性测试与通用 chat/completions 调用。"""
from __future__ import annotations

import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class CloudVlmError(RuntimeError):
    """云端视觉模型请求失败（网络/超时/HTTP/解析）。"""


def chat_completion(endpoint: dict[str, Any], body: dict[str, Any],
                    *, timeout: float | None = None) -> dict[str, Any]:
    """POST <base_url>/chat/completions，返回解析后的 JSON；统一抛 CloudVlmError。"""
    base = str(endpoint.get("base_url") or "").rstrip("/")
    api_key = str(endpoint.get("api_key") or "")
    if not base.startswith(("http://", "https://")) or not api_key:
        raise CloudVlmError("云端视觉模型配置不完整（Base URL / API Key）")
    url = base + "/chat/completions"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=payload, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": "Bearer " + api_key,
    })
    wait = float(timeout if timeout is not None else endpoint.get("timeout") or 30)
    wait = max(1.0, min(180.0, wait))
    try:
        with urlopen(request, timeout=wait) as response:  # noqa: S310 - 管理员配置的 HTTPS 基址
            raw = response.read(512 * 1024)
            status = int(getattr(response, "status", 200) or 200)
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(4096).decode("utf-8", "replace").strip()[:240]
        except Exception:  # noqa: BLE001 - 读取错误体失败不影响错误类型
            detail = ""
        raise CloudVlmError(f"HTTP {exc.code} {detail}".strip()) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise CloudVlmError(f"网络请求失败：{type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (TypeError, ValueError) as exc:
        raise CloudVlmError("响应不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise CloudVlmError("响应格式不是 JSON 对象")
    data["_http_status"] = status
    return data


def fallback_endpoint(endpoint: dict[str, Any] | None) -> dict[str, Any] | None:
    """Gate 14H：取出首个可用备用端点；未启用或配置不完整返回 None。"""
    if not isinstance(endpoint, dict):
        return None
    candidates = []
    if isinstance(endpoint.get("fallback"), dict):
        candidates.append(endpoint["fallback"])
    if isinstance(endpoint.get("fallbacks"), list):
        candidates.extend(endpoint["fallbacks"])
    for fb in candidates:
        if not isinstance(fb, dict):
            continue
        base = str(fb.get("base_url") or "").strip()
        key = str(fb.get("api_key") or "").strip()
        model = str(fb.get("model") or "").strip()
        if base.startswith(("http://", "https://")) and key and model:
            return fb
    return None


def _endpoint_chain(endpoint: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Gate 14J：主模型 + 顺序备用（fallbacks 列表优先，兼容旧单 fallback 字段）。"""
    if not isinstance(endpoint, dict):
        return []
    chain: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(item: Any) -> None:
        if not isinstance(item, dict):
            return
        base = str(item.get("base_url") or "").strip().rstrip("/")
        key = str(item.get("api_key") or "").strip()
        model = str(item.get("model") or "").strip()
        if not base.startswith(("http://", "https://")) or not key or not model:
            return
        sig = (base, model, key[-6:])
        if sig in seen:
            return
        seen.add(sig)
        chain.append(item)

    add(endpoint)
    raw_fallbacks = endpoint.get("fallbacks")
    if isinstance(raw_fallbacks, list):
        for item in raw_fallbacks:
            add(item)
    add(endpoint.get("fallback"))
    return chain


def _record_status(endpoint: dict[str, Any], *, ok: bool, latency_ms: int, error: str = "") -> None:
    """Gate 14J：把最近一次调用结果写入模型状态灯元数据（失败静默，不影响调用）。"""
    try:
        from . import system_settings

        system_settings.record_vision_result(endpoint, ok=ok, latency_ms=latency_ms, error=error)
    except Exception:  # noqa: BLE001 - 状态记录失败不影响视觉调用
        pass


def complete(endpoint: dict[str, Any], body: dict[str, Any], *, timeout: float | None = None,
             validate: Any = None, log: Any = None) -> dict[str, Any]:
    """Gate 14J：1 主 + N 备顺序兜底。

    依次尝试主模型与已启用的备用模型（按列表顺序）；任一成功即返回并记录切换日志。
    失败原因含超时 / 网络异常 / HTTP 4xx·5xx / 空或不可解析结果。全部失败抛 CloudVlmError。
    """
    chain = _endpoint_chain(endpoint)
    if not chain:
        raise CloudVlmError("云端视觉模型配置不完整（Base URL / API Key / Model）")
    failures: list[str] = []
    for idx, item in enumerate(chain):
        label = "主视觉模型" if idx == 0 else f"备用模型（{item.get('model')}）"
        started = time.monotonic()
        try:
            data = chat_completion(item, body, timeout=timeout)
            if validate is not None and not validate(data):
                raise CloudVlmError("响应为空或不可解析")
        except CloudVlmError as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            reason = str(exc)[:80] or type(exc).__name__
            failures.append(f"{label}：{reason}")
            _record_status(item, ok=False, latency_ms=elapsed, error=reason)
            has_next = idx + 1 < len(chain)
            if has_next and log is not None:
                nxt = chain[idx + 1]
                text = (f"主视觉模型调用失败（{reason}），已切换备用模型兜底：{nxt.get('model')}"
                        if idx == 0 else
                        f"备用模型（{item.get('model')}）调用失败（{reason}），"
                        f"已切换下一个备用模型兜底：{nxt.get('model')}")
                try:
                    log(text)
                except Exception:  # noqa: BLE001 - 日志失败不影响兜底
                    pass
            if not has_next:
                detail = "；".join(failures)
                raise CloudVlmError(f"主备模型均失败：{detail}" if len(chain) > 1 else detail) from exc
            continue
        elapsed = int((time.monotonic() - started) * 1000)
        _record_status(item, ok=True, latency_ms=elapsed)
        if idx > 0 and isinstance(data, dict):
            data["_fallback_used"] = True
        return data
    raise CloudVlmError("；".join(failures) or "云端视觉模型调用失败")


def list_models(base_url: str, api_key: str, *, timeout: float = 12.0) -> list[str]:
    """Gate 14J：代理拉取 OpenAI 兼容 `{base_url}/models` 模型 ID 列表。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise CloudVlmError("Base URL 必须以 http:// 或 https:// 开头")
    request = Request(base + "/models", method="GET", headers={
        "Accept": "application/json",
        "Authorization": "Bearer " + str(api_key or "").strip(),
    })
    wait = max(3.0, min(60.0, float(timeout or 12.0)))
    try:
        with urlopen(request, timeout=wait) as response:  # noqa: S310 - 管理员配置的 HTTPS 基址
            raw = response.read(512 * 1024)
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(4096).decode("utf-8", "replace").strip()[:200]
        except Exception:  # noqa: BLE001
            detail = ""
        raise CloudVlmError(f"HTTP {exc.code} {detail}".strip()) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise CloudVlmError(f"网络请求失败：{type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (TypeError, ValueError) as exc:
        raise CloudVlmError("响应不是合法 JSON") from exc
    items: Any = None
    if isinstance(data, dict):
        for key in ("data", "models", "list"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
    elif isinstance(data, list):
        items = data
    ids: list[str] = []
    for item in items or []:
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or "").strip()
        else:
            mid = ""
        if mid and mid not in ids:
            ids.append(mid)
    ids.sort()
    return ids[:500]


def test_connection(endpoint: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
    """最小测试请求：只验证连通性/鉴权/模型可用，返回连通状态与耗时。"""
    started = time.monotonic()
    body = {
        "model": endpoint.get("model") or "",
        "messages": [{"role": "user", "content": "ping. Reply with OK."}],
        "temperature": 0,
        "max_tokens": 8,
        "stream": False,
    }
    try:
        data = chat_completion(endpoint, body, timeout=timeout)
    except CloudVlmError as exc:
        return {
            "ok": False, "connected": False, "msg": str(exc),
            "latency_ms": int((time.monotonic() - started) * 1000),
            "model": str(endpoint.get("model") or ""),
        }
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return {
            "ok": False, "connected": False, "msg": "响应缺少 choices（模型可能不支持 chat/completions）",
            "latency_ms": int((time.monotonic() - started) * 1000),
            "model": str(endpoint.get("model") or ""),
        }
    return {
        "ok": True, "connected": True, "msg": "连接成功",
        "latency_ms": int((time.monotonic() - started) * 1000),
        "model": str(data.get("model") or endpoint.get("model") or ""),
        "status": int(data.get("_http_status") or 200),
    }
