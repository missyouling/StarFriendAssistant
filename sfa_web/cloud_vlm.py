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
