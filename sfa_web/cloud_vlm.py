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
    """Gate 14H：取出可用备用端点；未启用或配置不完整返回 None。"""
    if not isinstance(endpoint, dict):
        return None
    fb = endpoint.get("fallback")
    if not isinstance(fb, dict):
        return None
    base = str(fb.get("base_url") or "").strip()
    key = str(fb.get("api_key") or "").strip()
    model = str(fb.get("model") or "").strip()
    if not base.startswith(("http://", "https://")) or not key or not model:
        return None
    return fb


def complete(endpoint: dict[str, Any], body: dict[str, Any], *, timeout: float | None = None,
             validate: Any = None, log: Any = None) -> dict[str, Any]:
    """Gate 14H：主模型优先，失败（超时/网络/HTTP 4xx/5xx/空结果）自动切换备用模型兜底。

    validate(data) 返回 False 时视为主模型结果为空/不可解析，同样触发切换。
    返回解析后的 JSON（切换成功时带 `_fallback_used = True`）。
    """
    fb = fallback_endpoint(endpoint)
    try:
        data = chat_completion(endpoint, body, timeout=timeout)
        if validate is not None and not validate(data):
            raise CloudVlmError("响应为空或不可解析")
        return data
    except CloudVlmError as exc:
        if fb is None:
            raise
        reason = str(exc)[:80] or type(exc).__name__
        if log is not None:
            try:
                log(f"主视觉模型调用失败（{reason}），已切换备用模型兜底：{fb.get('model')}")
            except Exception:  # noqa: BLE001 - 日志失败不影响兜底
                pass
        try:
            data = chat_completion(fb, body, timeout=timeout)
        except CloudVlmError as exc2:
            raise CloudVlmError(f"主备模型均失败：主（{reason}）；备（{str(exc2)[:80]}）") from exc2
        if validate is not None and not validate(data):
            raise CloudVlmError("备用模型响应为空或不可解析") from None
        if isinstance(data, dict):
            data["_fallback_used"] = True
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

def list_models(base_url: str, api_key: str, *, timeout: float = 12.0) -> list[str]:
    """Gate 16A：向 OpenAI 兼容站点的 GET <base_url>/models 拉取可用模型 ID 列表。

    统一抛 CloudVlmError（网络 / 超时 / 鉴权 / 解析失败），由设置路由转成友好中文提示。
    """
    base = str(base_url or "").strip().rstrip("/")
    key = str(api_key or "").strip()
    if not base.startswith(("http://", "https://")):
        raise CloudVlmError("Base URL 必须以 http:// 或 https:// 开头")
    if not key:
        raise CloudVlmError("缺少 API Key（请填写或先保存已配置的 Key）")
    request = Request(base + "/models", method="GET", headers={
        "Accept": "application/json",
        "Authorization": "Bearer " + key,
    })
    wait = max(1.0, min(30.0, float(timeout or 12.0)))
    try:
        with urlopen(request, timeout=wait) as response:  # noqa: S310 - 管理员配置的 HTTPS 基址
            raw = response.read(512 * 1024)
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(4096).decode("utf-8", "replace").strip()[:160]
        except Exception:  # noqa: BLE001 - 读取错误体失败不影响错误类型
            detail = ""
        raise CloudVlmError(f"HTTP {exc.code} {detail}".strip()) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise CloudVlmError(f"网络请求失败：{type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (TypeError, ValueError) as exc:
        raise CloudVlmError("模型列表响应不是合法 JSON") from exc
    if isinstance(data, dict):
        items = data.get("data")
        if not isinstance(items, list):
            items = data.get("models") if isinstance(data.get("models"), list) else []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict):
            name = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
        else:
            name = ""
        if name and name not in out:
            out.append(name)
    if not out:
        raise CloudVlmError("接口未返回可用模型列表（可手动输入模型名）")
    return out
