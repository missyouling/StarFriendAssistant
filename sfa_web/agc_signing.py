"""华为 AGC Connect API（Provisioning）自动签发模块（Gate 7C）。

目标：新手向导里录入 64 位 UDID 后，自动把该设备注册进 AGC 调试设备列表、
更新 Debug Profile 并下载新的 `.p7b`，再串行重签版本库里的 HAP。

设计约束
--------
1. **全凭据仅从环境变量读取**：`AGC_CLIENT_ID`、`AGC_CLIENT_SECRET`、`AGC_APP_ID`、
   `AGC_PROFILE_ID`、`AGC_RESIGN_CMD`，代码里零硬编码、零默认密钥。
2. **优雅降级**：任一凭据缺失或网络/接口失败时，不抛给用户 500，而是返回
   `queued_manual` 并落库记录 UDID（`sign_requests` 表），由管理员手工重签。
3. **幂等**：同一 UDID 重复提交不重复注册、不重复占用每日额度；已有成功记录直接复用。
4. **串行**：重签会改写版本库里的 HAP 与 release.json，必须用全局锁串行执行。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from . import app_release, config, db

# 华为 AGC Connect API 基址（公开接口地址，可用环境变量覆盖便于代理/测试）
DEFAULT_API_BASE = "https://connect-api.cloud.huawei.com/api"
# Gate 13B：华为 Connect API 官方 Token 地址（JSON body）；旧 oauth-login 地址仍兼容表单提交
DEFAULT_TOKEN_URL = "https://connect-api.cloud.huawei.com/api/oauth2/v1/token"
LEGACY_TOKEN_URL_MARK = "oauth-login"
UDID_RE = re.compile(r"^[0-9A-Za-z]{64}$")
HTTP_TIMEOUT = 30.0
RESIGN_TIMEOUT = 900.0

# 同一时刻只允许一个重签任务：版本库 HAP 与 release.json 是全局共享文件
_sign_lock = threading.Lock()
# 每日自动重签上限（防止恶意刷 UDID 占满 AGC 额度）
DAILY_LIMIT = 10


class AgcError(RuntimeError):
    """AGC 交互失败（网络 / 鉴权 / 接口返回错误）。"""


def _env(name: str) -> str:
    """Gate 12A：优先读取系统设置（管理员在设置页保存的 AGC 参数），缺省回落 .env。"""
    key = name.lower()
    try:
        from . import system_settings

        value = str(system_settings.get(key, "") or "").strip()
        if value:
            return value
    except Exception:  # noqa: BLE001 - 设置读取失败时回退环境变量
        pass
    return (getattr(config.get(), key, "") or "").strip()


def credentials() -> dict[str, str]:
    """读取全部凭据：系统设置优先、.env 兜底；绝不带默认值。"""
    return {
        "client_id": _env("AGC_CLIENT_ID"),
        "client_secret": _env("AGC_CLIENT_SECRET"),
        "app_id": _env("AGC_APP_ID"),
        "profile_id": _env("AGC_PROFILE_ID"),
        "resign_cmd": _env("AGC_RESIGN_CMD"),
    }


def configured(creds: dict[str, str] | None = None) -> bool:
    """五项凭据齐全才认为可自动签发。"""
    c = creds if creds is not None else credentials()
    return all(c.get(key) for key in ("client_id", "client_secret", "app_id",
                                      "profile_id", "resign_cmd"))


def valid_udid(udid: str) -> bool:
    return bool(UDID_RE.match((udid or "").strip()))


def normalize_udid(udid: str) -> str:
    return (udid or "").strip()


# ---------------------------------------------------------------- HTTP 传输（可注入）
def _path_of(url: str) -> str:
    """接口摘要：只保留 path，绝不带域名 query（预签名下载地址的签名串不入日志）。"""
    try:
        return urllib.parse.urlsplit(str(url or "")).path or "/"
    except ValueError:
        return "/"


def _snippet(text: str, limit: int = 200) -> str:
    """把响应体压成单行并截断，供错误文案使用。"""
    return " ".join(str(text or "").split())[:limit]


def _read_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - 读错误体失败不掩盖主错误
        return ""


def _describe_http_error(method: str, url: str, code: int, body: str,
                         headers: Any = None) -> str:
    """Gate 18A-Hotfix：统一错误文案 = HTTP 状态码 + 方法 + 接口路径 + 截断响应体。

    此前 `HTTP 404: ` 冒号后空白，运维无法分辨是路径错、参数错还是无权限；
    现在哪怕响应体为空也会给出可读归因（CloudFront 边缘直出 404 = 接口路径不存在），
    且绝不包含 Authorization / 预签名参数。
    """
    detail = _snippet(body)
    cache = ""
    if headers is not None:
        try:
            cache = str(headers.get("X-Cache") or "")
        except Exception:  # noqa: BLE001 - 读取响应头失败不影响主错误
            cache = ""
    if detail:
        reason = detail
    elif "cloudfront" in cache.lower():
        reason = "响应体为空（CloudFront 边缘节点直出，通常表示接口路径不存在或已下线）"
    else:
        reason = "响应体为空（接口不存在、参数缺失或当前 API 客户端无权限）"
    return f"AGC 接口 {method} {_path_of(url)} 返回 HTTP {code}：{reason}"


def _http_json(method: str, url: str, payload: dict[str, Any] | None = None,
               headers: dict[str, str] | None = None,
               timeout: float = HTTP_TIMEOUT) -> dict[str, Any]:
    """通用 JSON 调用（POST/GET/PUT）：非 2xx 或非 JSON 抛带上下文的 AgcError。"""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 常量
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise AgcError(_describe_http_error(method, url, exc.code, _read_error_body(exc),
                                            exc.headers)) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AgcError(
            f"网络异常：{method} {_path_of(url)}：{type(exc).__name__}: {exc}") from exc
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise AgcError(f"AGC 接口 {method} {_path_of(url)} 响应不是合法 JSON："
                       f"{_snippet(body, 120)}") from exc
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None,
                    timeout: float = HTTP_TIMEOUT) -> dict[str, Any]:
    return _http_json("POST", url, payload, headers, timeout)


def _http_put_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None,
                   timeout: float = HTTP_TIMEOUT) -> dict[str, Any]:
    return _http_json("PUT", url, payload, headers, timeout)


def _http_get_json(url: str, headers: dict[str, str] | None = None,
                   timeout: float = HTTP_TIMEOUT) -> dict[str, Any]:
    """GET JSON（Gate 12F：查询 Profile 列表）；非 2xx 或非 JSON 抛 AgcError。"""
    return _http_json("GET", url, None, headers, timeout)


def _http_get_bytes(url: str, headers: dict[str, str] | None = None,
                    timeout: float = HTTP_TIMEOUT) -> bytes:
    req = urllib.request.Request(url, method="GET")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 常量
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise AgcError(_describe_http_error("GET", url, exc.code, _read_error_body(exc),
                                            exc.headers)) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AgcError(
            f"网络异常：GET {_path_of(url)}：{type(exc).__name__}: {exc}") from exc


# 默认传输函数：测试用 monkeypatch 替换这些即可离线验证全链路
_transport_post: Callable[..., dict[str, Any]] = _http_post_json
_transport_put: Callable[..., dict[str, Any]] = _http_put_json
_transport_get_bytes: Callable[..., bytes] = _http_get_bytes
_transport_get_json: Callable[..., dict[str, Any]] = _http_get_json


# ---------------------------------------------------------------- AGC 四步
def token_url_of(creds: dict[str, str]) -> str:
    """Gate 13B：生效的 Token URL（请求体覆盖 > 系统设置/环境变量 > 官方默认）。"""
    return (str(creds.get("token_url") or "").strip()
            or _env("AGC_TOKEN_URL") or DEFAULT_TOKEN_URL)


def fetch_token(creds: dict[str, str]) -> str:
    """1) OAuth2 client_credentials 取 access_token。

    Gate 13B：Connect API 官方 Token 地址（`/api/oauth2/v1/token`）严格以
    `Content-Type: application/json` 发送 `{"grant_type": "client_credentials", ...}`，
    彻底解决此前表单提交导致的 HTTP 502；若显式配置旧 `oauth-login` 地址则兼容表单提交。
    """
    url = token_url_of(creds)
    payload = {
        "grant_type": "client_credentials",
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
    }
    if LEGACY_TOKEN_URL_MARK in url:
        data_bytes = urllib.parse.urlencode(payload).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    else:
        data_bytes = json.dumps(payload).encode("utf-8")
        content_type = "application/json"
    req = urllib.request.Request(url, data=data_bytes, method="POST")
    req.add_header("Content-Type", content_type)
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:  # noqa: S310
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise AgcError("取 token 失败：" + _describe_http_error(
            "POST", url, exc.code, _read_error_body(exc), exc.headers)) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AgcError(f"取 token 网络异常：{type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise AgcError("token 响应不是 JSON") from exc
    if not isinstance(data, dict):
        raise AgcError("token 响应格式异常")
    token = str(data.get("access_token") or "")
    if not token:
        raise AgcError(f"token 响应缺少 access_token：{body[:120]}")
    return token


def api_base(override: str = "") -> str:
    return ((override or "").strip() or _env("AGC_API_BASE") or DEFAULT_API_BASE).rstrip("/")


# Gate 18A-Hotfix：华为 AGC Provisioning API 的真实路径（原先的 /connect/v1/provisioning/*
# 在 connect-api.cloud.huawei.com 上并不存在，CloudFront 直接回 404 且响应体为空）。
DEVICE_ADD_PATH = "/publish/v2/device"
DEVICE_LIST_PATH = "/publish/v2/device/list"
PROVISION_PATH = "/publish/v3/provision"
PROVISION_LIST_PATH = "/publish/v3/provision/list"
# AGC 设备类型：4 = HarmonyOS 手机（AGC 控制台与设备列表接口中的实际取值）
DEFAULT_DEVICE_TYPE = 4
DEVICE_LIST_PAGE_SIZE = 100
DEVICE_LIST_MAX_PAGES = 10


def _auth_headers(creds: dict[str, str], token: str) -> dict[str, str]:
    """Connect API（API 客户端方式）鉴权头：client_id + Bearer access_token。"""
    return {
        "Authorization": f"Bearer {token}",
        "client_id": str(creds.get("client_id") or ""),
        "appId": str(creds.get("app_id") or ""),
    }


def _check_ret(payload: Any, what: str) -> dict[str, Any]:
    """校验 AGC 统一响应体 `ret.code == 0`，否则抛出带 code/msg 的 AgcError。"""
    body = payload if isinstance(payload, dict) else {}
    ret = body.get("ret")
    if isinstance(ret, dict):
        code = ret.get("code")
        if code not in (0, "0", None):
            message = str(ret.get("msg") or ret.get("message") or "AGC 返回错误")
            raise AgcError(f"AGC {what}失败（code={code}）：{message}")
    return body


def _find_device_row(rows: Any, udid: str) -> dict[str, Any] | None:
    target = normalize_udid(udid).lower()
    if not isinstance(rows, list):
        return None
    for item in rows:
        if isinstance(item, dict) and str(item.get("udid") or "").strip().lower() == target:
            return item
    return None


def find_device(creds: dict[str, str], token: str, udid: str) -> dict[str, Any] | None:
    """在 AGC 调试设备列表中按 UDID 精确匹配（分页遍历，最多 DEVICE_LIST_MAX_PAGES 页）。"""
    for page in range(1, DEVICE_LIST_MAX_PAGES + 1):
        url = (f"{api_base()}{DEVICE_LIST_PATH}?fromRecCount={page}"
               f"&maxReqCount={DEVICE_LIST_PAGE_SIZE}")
        payload = _check_ret(_transport_get_json(url, _auth_headers(creds, token)), "查询调试设备")
        rows = payload.get("deviceList")
        hit = _find_device_row(rows, udid)
        if hit is not None:
            return hit
        if not isinstance(rows, list) or len(rows) < DEVICE_LIST_PAGE_SIZE:
            break
    return None


def add_device(creds: dict[str, str], token: str, udid: str) -> dict[str, Any]:
    """把 UDID 批量添加进 AGC 调试设备列表（POST /publish/v2/device）。"""
    url = f"{api_base()}{DEVICE_ADD_PATH}"
    payload = {
        "deviceList": [{
            "deviceName": f"sfa-{udid[:8]}",
            "udid": udid,
            "deviceType": DEFAULT_DEVICE_TYPE,
        }],
    }
    return _check_ret(_transport_post(url, payload, _auth_headers(creds, token)), "登记调试设备")


def register_device(creds: dict[str, str], token: str, udid: str) -> dict[str, Any]:
    """2) 幂等登记调试设备：先查（已存在直接复用）→ 再添加 → 回查拿 deviceId。

    返回设备条目 `{id, deviceName, udid, deviceType, ...}`；`id` 是后续把设备
    绑定到 Debug Profile 时必须传的 deviceIdList 元素。
    """
    existing = find_device(creds, token, udid)
    if existing is not None:
        return existing
    add_device(creds, token, udid)
    created = find_device(creds, token, udid)
    if created is None:
        raise AgcError("已向 AGC 提交调试设备，但设备列表暂未查到该 UDID（请稍后重试）")
    return created


def profile_detail(creds: dict[str, str], token: str) -> dict[str, Any]:
    """读取 Debug Profile 详情（含 deviceList 与 provisionDownloadUrl）。"""
    profile_id = str(creds.get("profile_id") or "").strip()
    if not profile_id:
        raise AgcError("缺少 AGC_PROFILE_ID（Debug Profile ID）")
    url = (f"{api_base()}{PROVISION_LIST_PATH}?fromRecCount=1&maxReqCount=100"
           f"&provisionId={urllib.parse.quote(profile_id)}")
    payload = _check_ret(_transport_get_json(url, _auth_headers(creds, token)), "查询调试 Profile")
    rows = payload.get("provisionList")
    if not isinstance(rows, list):
        rows = []
    for row in rows:
        if isinstance(row, dict) and str(row.get("id") or "") == profile_id:
            return row
    if len(rows) == 1 and isinstance(rows[0], dict) and not rows[0].get("id"):
        return rows[0]
    raise AgcError(f"AGC 未找到 Profile ID={profile_id} 的调试 Profile，请检查 Profile ID 配置")


def update_debug_profile(creds: dict[str, str], token: str, udid: str) -> dict[str, Any]:
    """3) 把新设备追加进 Debug Profile 绑定的设备列表（PUT /publish/v3/provision）。

    注意 AGC 该接口接收的是**设备 ID 列表**（不是 UDID），且会整体覆盖旧列表，
    因此必须先读出当前已绑定设备 ID，再追加新设备 ID 后整体提交。
    返回 `provisionInfo`（含最新 provisionDownloadUrl）。
    """
    device = register_device(creds, token, udid)
    device_id = str(device.get("id") or "")
    if not device_id:
        raise AgcError("AGC 返回的调试设备缺少设备 ID，无法绑定到调试 Profile")
    detail = profile_detail(creds, token)
    ids: list[str] = []
    for row in detail.get("deviceList") or []:
        if isinstance(row, dict) and str(row.get("id") or ""):
            value = str(row["id"])
            if value not in ids:
                ids.append(value)
    if device_id not in ids:
        ids.append(device_id)
    url = f"{api_base()}{PROVISION_PATH}"
    payload = {
        "provisionId": str(creds.get("profile_id") or ""),
        "deviceIdList": ids,
    }
    body = _check_ret(_transport_put(url, payload, _auth_headers(creds, token)),
                      "更新调试 Profile")
    info = body.get("provisionInfo")
    if not isinstance(info, dict):
        info = profile_detail(creds, token)
    return info if isinstance(info, dict) else {}


def download_profile(creds: dict[str, str], token: str,
                     download_url: str = "") -> bytes:
    """4) 下载更新后的 Debug Profile（.p7b）。

    Gate 18A-Hotfix：AGC 不再提供固定的 `/profiles/{id}/download` 路径，而是返回
    带签名的 `provisionDownloadUrl`；预签名地址**不能附带 Authorization 头**，
    否则对象存储会因签名不匹配拒绝请求。
    """
    url = str(download_url or "").strip()
    if not url:
        url = str(profile_detail(creds, token).get("provisionDownloadUrl") or "").strip()
    if not url:
        raise AgcError("AGC 未返回 Profile 下载地址（provisionDownloadUrl 为空），"
                       "请确认该调试 Profile 处于生效状态")
    return _transport_get_bytes(url, {})


# ---------------------------------------------------------------- Gate 12F：查询调试 Profile
PROVISION_TYPE_LABELS = {1: "debug", 2: "release", 3: "debug"}


def _sanitize_error(text: str, *secrets: str) -> str:
    """错误文案脱敏：绝不让 Client Secret / access_token 泄露到响应或日志。"""
    cleaned = str(text or "")
    for secret in secrets:
        value = str(secret or "")
        if len(value) >= 4 and value in cleaned:
            cleaned = cleaned.replace(value, "***")
    return cleaned[:240]


def config_warnings(creds: dict[str, str] | None = None,
                    *, require_any: bool = False) -> list[str]:
    """Gate 18A-Hotfix：AGC 配置自检（启动日志 / 管理后台失败提示共用）。

    只输出可读的格式提示，绝不回显 Client Secret 等敏感值。
    `require_any=True` 时若完全未配置 AGC 则返回空列表（避免未启用场景刷告警）。
    """
    c = creds if creds is not None else credentials()
    if require_any and not any(str(c.get(key) or "").strip() for key in
                               ("client_id", "client_secret", "app_id", "profile_id",
                                "resign_cmd", "api_base", "token_url")):
        return []
    warnings: list[str] = []
    missing = [name for name, key in (
        ("Client ID", "client_id"), ("Client Secret", "client_secret"),
        ("App ID", "app_id"), ("Profile ID", "profile_id"),
        ("重签命令 AGC_RESIGN_CMD", "resign_cmd")) if not str(c.get(key) or "").strip()]
    if missing:
        warnings.append("缺少 AGC 配置项：" + "、".join(missing))
    base = api_base(str(c.get("api_base") or ""))
    if base != DEFAULT_API_BASE:
        parsed = urllib.parse.urlsplit(base)
        if parsed.scheme != "https" or not parsed.netloc:
            warnings.append("AGC_API_BASE 必须是 https:// 开头的根地址"
                            f"（默认 {DEFAULT_API_BASE}）")
        elif parsed.path.rstrip("/") != "/api":
            warnings.append("AGC_API_BASE 只需填 API 根地址"
                            f"（{DEFAULT_API_BASE}），不要带具体接口路径")
    for key, label in (("profile_id", "AGC_PROFILE_ID"), ("app_id", "AGC_APP_ID")):
        value = str(c.get(key) or "").strip()
        if value and not value.isdigit():
            warnings.append(f"{label} 应为 AGC 分配的数字 ID，当前值不是纯数字")
    token_url = (str(c.get("token_url") or "").strip()
                 or _env("AGC_TOKEN_URL") or DEFAULT_TOKEN_URL)
    if DEFAULT_TOKEN_URL not in token_url and LEGACY_TOKEN_URL_MARK not in token_url:
        warnings.append(f"AGC_TOKEN_URL 通常为 {DEFAULT_TOKEN_URL}")
    resign_cmd = str(c.get("resign_cmd") or "").strip()
    if resign_cmd:
        program = resign_cmd.split()[0]
        if program.startswith("/") and not os.path.exists(program):
            warnings.append(f"AGC_RESIGN_CMD 指向的文件不存在：{program}")
    return warnings


def _with_config_hints(message: str, creds: dict[str, str]) -> str:
    """在错误文案后追加配置自检提示（有提示才追加）。"""
    hints = config_warnings(creds)
    if not hints:
        return message
    return f"{message}；配置自检：{'；'.join(hints)}"[:400]


def _provision_item(row: dict[str, Any]) -> dict[str, Any]:
    """把 AGC provisionList 条目精简成前端展示结构（兼容字段命名差异）。"""
    devices = row.get("deviceList") or row.get("devices") or []
    if not isinstance(devices, list):
        devices = []
    expire_raw = row.get("expireTime") or row.get("expire_time") or 0
    try:
        expire_ms = int(expire_raw)
    except (TypeError, ValueError):
        expire_ms = 0
    ptype = row.get("provisionType")
    if ptype is None:
        ptype = row.get("type")
    try:
        type_label = PROVISION_TYPE_LABELS.get(int(ptype), str(ptype))
    except (TypeError, ValueError):
        type_label = str(ptype or "")
    return {
        "id": str(row.get("id") or row.get("provisionId") or ""),
        "name": str(row.get("provisionName") or row.get("name") or ""),
        "cert_name": str(row.get("certName") or row.get("cert_name") or ""),
        "type": type_label,
        "device_count": len(devices),
        "expire_time": expire_ms,
    }


def discover_profiles(overrides: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Gate 12F：用已保存（或请求体传入）的 AGC 凭据查询该 App ID 下的 Profile 列表。

    失败抛 AgcError（文案已脱敏，不含 secret / token）。
    """
    saved = credentials()
    extra = overrides or {}
    creds = dict(saved)
    for key in ("client_id", "client_secret", "app_id", "api_base", "token_url"):
        value = str(extra.get(key) or "").strip()
        if value:
            creds[key] = value
    # 前端可能用 api_base_url / token_url 命名，兼容两种键名
    if extra.get("api_base_url"):
        creds["api_base"] = str(extra["api_base_url"]).strip()
    if extra.get("apiBase"):
        creds["api_base"] = str(extra["apiBase"]).strip()
    if extra.get("tokenUrl"):
        creds["token_url"] = str(extra["tokenUrl"]).strip()
    missing = [name for name, key in (("Client ID", "client_id"),
                                      ("Client Secret", "client_secret"),
                                      ("App ID", "app_id")) if not creds.get(key)]
    if missing:
        raise AgcError("缺少 AGC 凭据：" + "、".join(missing))
    secret = str(creds.get("client_secret") or "")
    token = ""
    try:
        token = fetch_token(creds)
        base = api_base(creds.get("api_base") or "")
        url = f"{base}/publish/v3/provision/list?fromRecCount=1&maxReqCount=100"
        headers = {
            "Authorization": f"Bearer {token}",
            "client_id": str(creds.get("client_id") or ""),
            "appId": str(creds.get("app_id") or ""),
            "Content-Type": "application/json",
        }
        payload = _transport_get_json(url, headers)
    except AgcError as exc:
        raise AgcError(_with_config_hints(_sanitize_error(str(exc), secret, token), creds)) from None
    except Exception as exc:  # noqa: BLE001 - 统一脱敏后抛出
        raise AgcError(_with_config_hints(
            _sanitize_error(f"{type(exc).__name__}: {exc}", secret, token), creds)) from None
    ret = payload.get("ret") if isinstance(payload, dict) else None
    if isinstance(ret, dict):
        code = ret.get("code")
        if code not in (0, "0", None):
            message = str(ret.get("msg") or ret.get("message") or "AGC 返回错误")
            raise AgcError(_sanitize_error(f"AGC 接口错误（code={code}）：{message}", secret, token))
    rows = payload.get("provisionList") if isinstance(payload, dict) else None
    if rows is None and isinstance(payload, dict):
        rows = (payload.get("data") or {}).get("provisionList") if isinstance(payload.get("data"), dict) else None
    if not isinstance(rows, list):
        rows = []
    # Gate 13B：查询调试 Profile 成功即代表 AGC 凭据验证通过 → 写入 agc_verified_at
    try:
        from . import system_settings

        system_settings.mark_agc_verified(verified=True)
    except Exception:  # noqa: BLE001 - 标记写入失败不影响查询结果
        pass
    return [_provision_item(item) for item in rows if isinstance(item, dict)]


def resign_release(creds: dict[str, str]) -> dict[str, Any]:
    """串行重签版本库 HAP：执行 AGC_RESIGN_CMD（由部署方提供的脚本，零硬编码）。"""
    command = creds.get("resign_cmd") or ""
    if not command:
        raise AgcError("未配置 AGC_RESIGN_CMD")
    started = time.monotonic()
    done = subprocess.run(command, shell=True, capture_output=True, text=True,  # noqa: S602 - 运维配置的固定命令
                          timeout=RESIGN_TIMEOUT, check=False)
    elapsed = round(time.monotonic() - started, 1)
    ok, reason = app_release.verify_release_file()
    return {
        "ok": done.returncode == 0 and ok,
        "returncode": done.returncode,
        "elapsed": elapsed,
        "detail": (done.stderr or done.stdout or "").strip()[:200],
        "verify": reason,
    }


# ---------------------------------------------------------------- 落库与主流程
def _row(user_id: int, udid: str) -> dict[str, Any] | None:
    return db.q1("SELECT * FROM sign_requests WHERE udid = ?", (udid,))


def _daily_count(user_id: int) -> int:
    since = db.now() - 86400
    row = db.q1(
        "SELECT COUNT(*) AS n FROM sign_requests WHERE user_id = ? AND created_at >= ?",
        (int(user_id), since),
    )
    return int((row or {}).get("n") or 0)


def _save(user_id: int, device_id: int, udid: str, status: str, message: str) -> dict[str, Any]:
    stamp = db.now()
    existing = _row(user_id, udid)
    if existing:
        db.ex(
            "UPDATE sign_requests SET user_id = ?, device_id = ?, status = ?, message = ?,"
            " updated_at = ? WHERE id = ?",
            (int(user_id), int(device_id), status, message[:500], stamp, int(existing["id"])),
        )
        row = db.q1("SELECT * FROM sign_requests WHERE id = ?", (int(existing["id"]),))
    else:
        new_id = db.ex(
            "INSERT INTO sign_requests(user_id, device_id, udid, status, message,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (int(user_id), int(device_id), udid, status, message[:500], stamp, stamp),
        )
        row = db.q1("SELECT * FROM sign_requests WHERE id = ?", (int(new_id),))
    return {
        "id": int((row or {}).get("id") or 0),
        "udid": udid,
        "status": status,
        "message": message,
        "created_at": int((row or {}).get("created_at") or stamp),
        "updated_at": int((row or {}).get("updated_at") or stamp),
    }


def _sign_sync(user_id: int, device_id: int, udid: str,
               creds: dict[str, str], logger: Callable[[str], None] | None) -> dict[str, Any]:
    """持锁执行完整的 AGC 四步 + 重签。"""
    def note(text: str) -> None:
        if logger is not None:
            try:
                logger(text)
            except Exception:  # noqa: BLE001 - 日志失败不影响签发
                pass

    note(f"AGC 自动签发开始：udid={udid[:8]}…")
    token = fetch_token(creds)
    try:
        device = register_device(creds, token, udid)
        agc_device_id = str((device or {}).get("id") or "")
        note(f"AGC 调试设备已就绪：device_id={agc_device_id or '未知'}")
        info = update_debug_profile(creds, token, udid)
        profile = download_profile(creds, token,
                                   str((info or {}).get("provisionDownloadUrl") or ""))
    except AgcError as exc:
        raise AgcError(_sanitize_error(str(exc), str(creds.get("client_secret") or ""),
                                       token)) from None
    if not profile:
        raise AgcError("下载到的 Debug Profile 为空")
    # Gate 12F：把刚拉取的新 .p7b 落盘给重签脚本（AGC_RESIGN_CMD）使用
    try:
        profile_dir = config.get().data_dir / "signing"
        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_file = profile_dir / "latest-profile.p7b"
        temp_file = profile_file.with_suffix(".tmp")
        temp_file.write_bytes(profile)
        temp_file.replace(profile_file)
    except OSError as exc:  # noqa: BLE001 - 落盘失败交给重签脚本回落静态 p7b
        note(f"新 Profile 落盘失败（重签将回落静态 p7b）：{type(exc).__name__}: {exc}")
    _save(user_id, device_id, udid, "signing", "已更新 Debug Profile，正在重签")
    result = resign_release(creds)
    if not result["ok"]:
        raise AgcError(f"重签失败：{result['detail'] or result['verify']}")
    note(f"AGC 自动签发完成，耗时 {result['elapsed']}s")
    return _save(user_id, device_id, udid, "signed", "设备已加入调试 Profile，安装包已重签")


def submit(user_id: int, device_id: int, udid: str, *,
           logger: Callable[[str], None] | None = None) -> dict[str, Any]:
    """提交 UDID 触发自动签发。

    返回 `{status, message, udid, request_id, idempotent}`：
      - `signed`：已自动重签完成；
      - `queued_manual`：未配置凭据或调用失败，已落库待人工处理（不报错）；
      - 已成功过的 UDID 直接返回 `signed` 且 `idempotent=True`，不重复占额度。
    """
    clean = normalize_udid(udid)
    if not valid_udid(clean):
        raise ValueError("UDID 必须是 64 位字母数字")
    existing = _row(user_id, clean)
    if existing and str(existing["status"]) == "signed":
        return {
            "request_id": int(existing["id"]),
            "udid": clean,
            "status": "signed",
            "message": str(existing["message"] or "该设备已完成自动签发"),
            "idempotent": True,
        }
    if existing is None and _daily_count(user_id) >= DAILY_LIMIT:
        raise ValueError("今日自动签发次数已达上限，请联系管理员手工处理")
    creds = credentials()
    if not configured(creds):
        saved = _save(user_id, device_id, clean, "queued_manual",
                      "服务端未配置 AGC 凭证，已登记 UDID，等待管理员人工重签")
        db.audit("sign.queued_manual", actor_type="user", actor_id=user_id,
                 detail=f"udid={clean[:8]}…")
        return {
            "request_id": saved["id"],
            "udid": clean,
            "status": "queued_manual",
            "message": saved["message"],
            "idempotent": existing is not None,
        }
    if not _sign_lock.acquire(blocking=False):
        saved = _save(user_id, device_id, clean, "queued",
                      "已有签发任务在进行中，已排队等待")
        return {
            "request_id": saved["id"],
            "udid": clean,
            "status": "queued",
            "message": saved["message"],
            "idempotent": False,
        }
    try:
        saved = _save(user_id, device_id, clean, "signing", "正在向 AGC 注册调试设备并重签")
        try:
            done = _sign_sync(user_id, device_id, clean, creds, logger)
            db.audit("sign.signed", actor_type="user", actor_id=user_id,
                     detail=f"udid={clean[:8]}…")
            return {
                "request_id": done["id"],
                "udid": clean,
                "status": "signed",
                "message": done["message"],
                "idempotent": False,
            }
        except Exception as exc:  # noqa: BLE001 - 自动签发失败降级为人工队列，绝不 500
            reason = f"自动签发失败，已转入人工队列：{type(exc).__name__}: {exc}"
            saved = _save(user_id, device_id, clean, "queued_manual", reason)
            db.audit("sign.failed", actor_type="user", actor_id=user_id,
                     detail=reason[:200])
            return {
                "request_id": saved["id"],
                "udid": clean,
                "status": "queued_manual",
                "message": reason,
                "idempotent": False,
            }
    finally:
        _sign_lock.release()


def status_for(user_id: int, udid: str = "") -> dict[str, Any] | None:
    """查某用户最近一次签发记录（可按 UDID 过滤）。"""
    if udid:
        row = db.q1("SELECT * FROM sign_requests WHERE user_id = ? AND udid = ?",
                    (int(user_id), normalize_udid(udid)))
    else:
        row = db.q1("SELECT * FROM sign_requests WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                    (int(user_id),))
    if not row:
        return None
    return {
        "request_id": int(row["id"]),
        "udid": str(row["udid"]),
        "status": str(row["status"]),
        "message": str(row["message"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


# ---------------------------------------------------------------- Gate 11A：下载门禁
def whitelist_udids() -> set[str]:
    """Gate 11A：管理员配置的 UDID 白名单（SFA_UDID_WHITELIST，逗号分隔）。"""
    raw = getattr(config.get(), "udid_whitelist", ()) or ()
    if isinstance(raw, str):
        raw = [item.strip() for item in raw.split(",")]
    return {str(item).strip() for item in raw if str(item).strip()}


def download_ready(user_id: int) -> tuple[bool, str, str]:
    """Gate 11A：通道 A 下载门禁。

    返回 (是否允许, 状态码, 说明)：
      - signed：该用户 UDID 已签发完成；
      - whitelist：该用户 UDID 命中管理员白名单；
      - signing / queued / queued_manual：已登记但尚未签发，不允许下载历史包；
      - none：未提交 UDID，不允许下载。
    """
    row = db.q1(
        "SELECT udid, status FROM sign_requests WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (int(user_id),),
    )
    white = whitelist_udids()
    if row:
        udid = str(row["udid"] or "")
        status = str(row["status"] or "")
        if status == "signed":
            return True, "signed", "UDID 已签发，可下载专属安装包"
        if udid and udid in white:
            return True, "whitelist", "UDID 在白名单内，可下载安装包"
        if status == "signing":
            return False, "signing", "正在签发中，完成后开放下载"
        return False, "queued_manual", "UDID 已登记，等待管理员完成授权签发，完成后此处将开放下载"
    return False, "none", "提交 64 位 UDID 后生成专属安装包"
