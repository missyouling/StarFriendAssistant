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
def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None,
                    timeout: float = HTTP_TIMEOUT) -> dict[str, Any]:
    """POST JSON 并解析 JSON 响应；非 2xx 或非 JSON 抛 AgcError。"""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 常量
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001 - 读错误体失败不掩盖主错误
            detail = ""
        raise AgcError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AgcError(f"网络异常：{type(exc).__name__}: {exc}") from exc
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise AgcError(f"响应不是合法 JSON：{body[:120]}") from exc
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _http_get_bytes(url: str, headers: dict[str, str] | None = None,
                    timeout: float = HTTP_TIMEOUT) -> bytes:
    req = urllib.request.Request(url, method="GET")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 常量
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise AgcError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AgcError(f"网络异常：{type(exc).__name__}: {exc}") from exc


def _http_get_json(url: str, headers: dict[str, str] | None = None,
                   timeout: float = HTTP_TIMEOUT) -> dict[str, Any]:
    """GET JSON（Gate 12F：查询 Profile 列表）；非 2xx 或非 JSON 抛 AgcError。"""
    req = urllib.request.Request(url, method="GET")
    req.add_header("Accept", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 常量
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            detail = ""
        raise AgcError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AgcError(f"网络异常：{type(exc).__name__}: {exc}") from exc
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise AgcError(f"响应不是合法 JSON：{body[:120]}") from exc
    return parsed if isinstance(parsed, dict) else {"data": parsed}


# 默认传输函数：测试用 monkeypatch 替换这些即可离线验证全链路
_transport_post: Callable[..., dict[str, Any]] = _http_post_json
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
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:160]
        except Exception:  # noqa: BLE001
            detail = ""
        raise AgcError(f"取 token HTTP {exc.code}" + (f": {detail}" if detail else "")) from exc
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


def register_device(creds: dict[str, str], token: str, udid: str) -> dict[str, Any]:
    """2) 把 UDID 注册进 AGC 调试设备列表（幂等：已存在时 AGC 返回既有记录）。"""
    url = f"{api_base()}/connect/v1/provisioning/devices"
    payload = {
        "appId": creds["app_id"],
        "device": {"udid": udid, "deviceType": "harmony"},
    }
    return _transport_post(url, payload, {"Authorization": f"Bearer {token}"})


def update_debug_profile(creds: dict[str, str], token: str, udid: str) -> dict[str, Any]:
    """3) 把 UDID 追加进 Debug Profile 的调试设备列表。"""
    url = (f"{api_base()}/connect/v1/provisioning/profiles/"
           f"{urllib.parse.quote(creds['profile_id'])}")
    payload = {
        "appId": creds["app_id"],
        "profileId": creds["profile_id"],
        "addDevices": [udid],
    }
    return _transport_post(url, payload, {"Authorization": f"Bearer {token}"})


def download_profile(creds: dict[str, str], token: str) -> bytes:
    """4) 下载更新后的 Debug Profile（.p7b）。"""
    url = (f"{api_base()}/connect/v1/provisioning/profiles/"
           f"{urllib.parse.quote(creds['profile_id'])}/download")
    return _transport_get_bytes(url, {"Authorization": f"Bearer {token}"})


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
        raise AgcError(_sanitize_error(str(exc), secret, token)) from None
    except Exception as exc:  # noqa: BLE001 - 统一脱敏后抛出
        raise AgcError(_sanitize_error(f"{type(exc).__name__}: {exc}", secret, token)) from None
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
    register_device(creds, token, udid)
    update_debug_profile(creds, token, udid)
    profile = download_profile(creds, token)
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
