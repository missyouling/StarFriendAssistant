"""Gate 20I：阿里云 CDT 官方流量守护 + Cloudflare DNS 自动切回源站（方案 A）。

设计要点
--------
1. 纯轻量客户端：Aliyun RPC 用标准库 HMAC-SHA1 签名 + urllib，Cloudflare 用最小权限
   Bearer API Token 直连 v4 API；不引入重型 SDK、不新增生产依赖。
2. 双源流量：配置阿里云 AK/SK 并通过一次轮询后，状态页「中转月流量」升级为
   `aliyun_cdt` 官方读数；未配置时无缝回退 `CF-Server-Monitor`（`monitor`）。
3. 严格安全顺序（仅 `dry_run=false` 才执行真实动作）：
   - 熔断：Cloudflare CNAME -> 源站 → 等待 65s TTL → 关停东京 ECS；
   - 恢复：连续 2 次轮询 < recovery_gb → 启动 ECS → TCP 443/10001 连续 2 次探活
     （总超时 180s）→ 切回 Cloudflare A -> relay_ip；探活失败绝不切 DNS。
4. 并发互斥：轮询与手动切流共用一把锁；手动动作在守护执行中返回繁忙提示。
5. 状态持久化：`<data_dir>/relay_guard_state.json` 原子写盘（不改 DB schema）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import config, system_settings

LOGGER = logging.getLogger("sfa.relay_guard")

ALIYUN_CDT_ENDPOINT = "https://cdt.aliyuncs.com/"
ALIYUN_ECS_ENDPOINT = "https://ecs.{region}.aliyuncs.com/"
ALIYUN_TIMEOUT = 8.0
CF_API_BASE = "https://api.cloudflare.com/client/v4"
CF_TIMEOUT = 10.0
# 等待 Cloudflare ttl=60 秒传播完成后，才允许关停东京 ECS
DNS_PROPAGATION_WAIT_SECONDS = 65.0
DNS_TTL_SECONDS = 60
# 恢复必须连续命中的轮询次数（迟滞防抖）
RECOVERY_REQUIRED_HITS = 2
# 东京中转 TCP 探活（443 + frps 10001）：连续 2 次双端口成功，总超时 180 秒
PORT_PROBE_PORTS = (443, 10001)
PORT_PROBE_TIMEOUT = 180.0
PORT_PROBE_INTERVAL = 5.0
PORT_PROBE_REQUIRED = 2
PORT_PROBE_CONNECT_TIMEOUT = 3.0
STATE_FILE_NAME = "relay_guard_state.json"
LOG_LIMIT = 10
_REQUIRED_STATES = ("relay_active", "fallback_origin")

_op_lock = threading.Lock()
_thread: threading.Thread | None = None
_started = False


class RelayGuardError(Exception):
    """守护流程中的可读错误（消息不含任何密钥/令牌明文）。"""


# ================================================================ 配置
def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _config() -> dict[str, Any]:
    eff = system_settings.effective()
    return {
        "enabled": bool(eff.get("relay_guard_enabled")),
        "dry_run": bool(eff.get("relay_guard_dry_run", True)),
        "aliyun_ak": str(eff.get("relay_guard_aliyun_ak") or "").strip(),
        "aliyun_sk": str(eff.get("relay_guard_aliyun_sk") or "").strip(),
        "aliyun_region": str(eff.get("relay_guard_aliyun_region") or "ap-northeast-1").strip(),
        "ecs_instance_id": str(eff.get("relay_guard_ecs_instance_id") or "").strip(),
        "threshold_gb": _as_float(eff.get("relay_guard_threshold_gb"), 190.0),
        "recovery_gb": _as_float(eff.get("relay_guard_recovery_gb"), 20.0),
        "poll_minutes": _as_int(eff.get("relay_guard_poll_minutes"), 10),
        "cf_token": str(eff.get("relay_guard_cf_token") or "").strip(),
        "cf_zone_id": str(eff.get("relay_guard_cf_zone_id") or "").strip(),
        "web_domain": str(eff.get("relay_guard_web_domain") or "sky.mozuiapp.com").strip(),
        "origin_cname": str(eff.get("relay_guard_origin_cname") or "67edc7ad.d52523.alidns.io").strip(),
        "relay_ip": str(eff.get("relay_guard_relay_ip") or "8.211.128.11").strip(),
    }


def _cf_configured(cfg: dict[str, Any]) -> bool:
    return bool(cfg["cf_token"] and cfg["cf_zone_id"])


# ================================================================ 阿里云 RPC 客户端
def _aliyun_encode(value: Any) -> str:
    """阿里云 RPC 百分号编码：空格 %20、* %2A、~ 不编码。"""
    return (urllib.parse.quote(str(value), safe="~")
            .replace("+", "%20").replace("*", "%2A").replace("%7E", "~"))


def build_rpc_params(action: str, version: str, extra: dict[str, Any] | None,
                     cfg: dict[str, Any], *, timestamp: str | None = None,
                     nonce: str | None = None) -> dict[str, str]:
    """构造带 HMAC-SHA1 签名的阿里云 RPC 参数（POST 表单）。"""
    params: dict[str, str] = {
        "Action": action,
        "Version": version,
        "Format": "JSON",
        "AccessKeyId": cfg["aliyun_ak"],
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "Timestamp": timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "SignatureNonce": nonce or uuid.uuid4().hex,
    }
    for key, value in (extra or {}).items():
        if value is not None:
            params[str(key)] = str(value)
    canonical = "&".join(f"{_aliyun_encode(k)}={_aliyun_encode(params[k])}"
                         for k in sorted(params))
    string_to_sign = "POST&%2F&" + _aliyun_encode(canonical)
    digest = hmac.new(f"{cfg['aliyun_sk']}&".encode(), string_to_sign.encode(),
                      hashlib.sha1).digest()
    params["Signature"] = base64.b64encode(digest).decode()
    return params


def _http_post_form(url: str, params: dict[str, str],
                    timeout: float = ALIYUN_TIMEOUT) -> dict[str, Any]:
    """POST application/x-www-form-urlencoded，返回 JSON（测试可 monkeypatch）。"""
    body = urllib.parse.urlencode(params).encode()
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
            code = str(payload.get("Code") or "")
            message = str(payload.get("Message") or exc.reason or "")
            detail = f"{code} {message}".strip()
        except (ValueError, OSError):
            detail = str(exc.reason or "")
        raise RelayGuardError(f"阿里云接口错误（HTTP {exc.code}）：{detail[:160]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RelayGuardError(f"阿里云接口连接失败：{type(exc).__name__}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RelayGuardError("阿里云接口返回非 JSON") from exc
    if not isinstance(data, dict):
        raise RelayGuardError("阿里云接口返回格式异常")
    return data


def _aliyun_rpc(action: str, version: str, extra: dict[str, Any] | None,
                cfg: dict[str, Any]) -> dict[str, Any]:
    if not cfg["aliyun_ak"] or not cfg["aliyun_sk"]:
        raise RelayGuardError("未配置阿里云 AccessKey")
    if action == "ListCdtInternetTraffic":
        endpoint = ALIYUN_CDT_ENDPOINT
    else:
        endpoint = ALIYUN_ECS_ENDPOINT.format(region=cfg["aliyun_region"])
    params = build_rpc_params(action, version, extra, cfg)
    return _http_post_form(endpoint, params, timeout=ALIYUN_TIMEOUT)


def _numeric(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def get_cdt_traffic_gb(cfg: dict[str, Any] | None = None) -> float:
    """阿里云官方 CDT 流量：汇总 TrafficDetails[].Traffic（字节）转 GB（1024^3）。"""
    cfg = cfg or _config()
    data = _aliyun_rpc("ListCdtInternetTraffic", "2021-08-13", {}, cfg)
    details = data.get("TrafficDetails")
    if isinstance(details, dict):
        details = details.get("TrafficDetail") or details.get("TrafficDetails") or []
    total_bytes = 0.0
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict):
                total_bytes += _numeric(item.get("Traffic")) or 0.0
    elif details is not None:
        total_bytes += _numeric(details) or 0.0
    if not details:
        # 兼容部分租户返回顶层汇总字段
        total_bytes = _numeric(data.get("TotalTraffic")) or _numeric(data.get("Traffic")) or 0.0
    return total_bytes / (1024 ** 3)


def get_ecs_status(cfg: dict[str, Any] | None = None) -> str:
    """查询东京 ECS 实例状态（Running / Stopped / Starting / Stopping），未找到返回空串。"""
    cfg = cfg or _config()
    if not cfg["ecs_instance_id"]:
        raise RelayGuardError("未配置 ECS 实例 ID")
    extra: dict[str, Any] = {"RegionId": cfg["aliyun_region"],
                             "InstanceIds": json.dumps([cfg["ecs_instance_id"]])}
    data = _aliyun_rpc("DescribeInstances", "2014-05-26", extra, cfg)
    instances = data.get("Instances")
    if isinstance(instances, dict):
        instances = instances.get("Instance") or []
    if not isinstance(instances, list):
        return ""
    for item in instances:
        if isinstance(item, dict) and str(item.get("InstanceId") or "") == cfg["ecs_instance_id"]:
            return str(item.get("Status") or "")
    return ""


def start_ecs(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """启动东京 ECS（幂等：已 Running 不重复启动）。"""
    cfg = cfg or _config()
    if not cfg["ecs_instance_id"]:
        raise RelayGuardError("未配置 ECS 实例 ID")
    status = get_ecs_status(cfg)
    if status == "Running":
        return {"action": "noop", "status": status}
    _aliyun_rpc("StartInstances", "2014-05-26", {
        "RegionId": cfg["aliyun_region"], "InstanceId.1": cfg["ecs_instance_id"]}, cfg)
    LOGGER.info("relay_guard: StartInstances requested instance=%s", cfg["ecs_instance_id"])
    return {"action": "started", "status": status or "Starting"}


def stop_ecs(force: bool = False, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """关停东京 ECS（幂等：已 Stopped 不重复关停）。"""
    cfg = cfg or _config()
    if not cfg["ecs_instance_id"]:
        raise RelayGuardError("未配置 ECS 实例 ID")
    status = get_ecs_status(cfg)
    if status == "Stopped":
        return {"action": "noop", "status": status}
    extra = {"RegionId": cfg["aliyun_region"], "InstanceId.1": cfg["ecs_instance_id"],
             "ForceStop": "true" if force else "false"}
    _aliyun_rpc("StopInstances", "2014-05-26", extra, cfg)
    LOGGER.info("relay_guard: StopInstances requested instance=%s force=%s",
                cfg["ecs_instance_id"], bool(force))
    return {"action": "stopped", "status": status or "Stopping"}


# ================================================================ Cloudflare DNS 客户端
def _cf_request(method: str, path: str, cfg: dict[str, Any], *,
                body: dict[str, Any] | None = None,
                timeout: float = CF_TIMEOUT) -> Any:
    if not cfg["cf_token"]:
        raise RelayGuardError("未配置 Cloudflare API Token")
    url = CF_API_BASE.rstrip("/") + "/" + path.lstrip("/")
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {cfg['cf_token']}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
            errors = payload.get("errors") or []
            if errors and isinstance(errors[0], dict):
                detail = str(errors[0].get("message") or "")
        except (ValueError, OSError):
            detail = str(exc.reason or "")
        raise RelayGuardError(f"Cloudflare 接口错误（HTTP {exc.code}）：{detail[:160]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RelayGuardError(f"Cloudflare 接口连接失败：{type(exc).__name__}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise RelayGuardError("Cloudflare 接口返回非 JSON") from exc
    if not isinstance(payload, dict) or payload.get("success") is False:
        errors = (payload or {}).get("errors") if isinstance(payload, dict) else None
        message = ""
        if errors and isinstance(errors[0], dict):
            message = str(errors[0].get("message") or "")
        raise RelayGuardError(f"Cloudflare 接口返回失败：{message[:160] or '未知错误'}")
    return payload.get("result")


def cf_get_zone(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg or _config()
    if not cfg["cf_zone_id"]:
        raise RelayGuardError("未配置 Cloudflare Zone ID")
    zone_id = urllib.parse.quote(cfg["cf_zone_id"], safe="")
    result = _cf_request("GET", f"zones/{zone_id}", cfg)
    return result if isinstance(result, dict) else {}


def cf_list_records(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cfg = cfg or _config()
    if not cfg["cf_zone_id"]:
        raise RelayGuardError("未配置 Cloudflare Zone ID")
    zone_id = urllib.parse.quote(cfg["cf_zone_id"], safe="")
    domain = cfg["web_domain"]
    result = _cf_request(
        "GET", f"zones/{zone_id}/dns_records?name={urllib.parse.quote(domain, safe='')}&per_page=100",
        cfg)
    if not isinstance(result, list):
        return []
    return [item for item in result if isinstance(item, dict)
            and str(item.get("name") or "").lower() == domain.lower()
            and str(item.get("type") or "").upper() in ("A", "AAAA", "CNAME")]


def _switch_dns(cfg: dict[str, Any], record_type: str, content: str) -> dict[str, Any]:
    """把 web_domain 幂等切换到目标记录（CNAME 或 A，proxied=false，ttl=60）。"""
    if not _cf_configured(cfg):
        raise RelayGuardError("未配置 Cloudflare API Token / Zone ID")
    zone_id = urllib.parse.quote(cfg["cf_zone_id"], safe="")
    domain = cfg["web_domain"]
    records = cf_list_records(cfg)
    desired = [r for r in records if str(r.get("type") or "").upper() == record_type]
    incompatible = [r for r in records
                    if str(r.get("type") or "").upper() != record_type]
    keeper = next((r for r in desired if str(r.get("content") or "") == content), None)
    already = (keeper is not None and not incompatible and len(desired) == 1
               and keeper.get("proxied") is False
               and int(_numeric(keeper.get("ttl")) or 0) == DNS_TTL_SECONDS)
    if already:
        return {"changed": False, "type": record_type, "name": domain, "content": content,
                "record_id": keeper.get("id", "")}
    # 类型不同不能原地改：先删不兼容记录（A/AAAA/CNAME 冲突）
    for item in incompatible:
        _cf_request("DELETE", f"zones/{zone_id}/dns_records/{item.get('id')}", cfg)
    if keeper is None and desired:
        keeper = desired[0]
    for item in desired:
        if keeper is not None and item.get("id") != keeper.get("id"):
            _cf_request("DELETE", f"zones/{zone_id}/dns_records/{item.get('id')}", cfg)
    body = {"type": record_type, "name": domain, "content": content,
            "ttl": DNS_TTL_SECONDS, "proxied": False}
    if keeper is not None:
        _cf_request("PATCH", f"zones/{zone_id}/dns_records/{keeper.get('id')}",
                    cfg, body=body)
        record_id = str(keeper.get("id") or "")
    else:
        created = _cf_request("POST", f"zones/{zone_id}/dns_records", cfg, body=body)
        record_id = str((created or {}).get("id") or "") if isinstance(created, dict) else ""
    return {"changed": True, "type": record_type, "name": domain, "content": content,
            "record_id": record_id, "ttl": DNS_TTL_SECONDS, "proxied": False}


def switch_web_to_origin(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """把 web_domain 切回源站：CNAME -> origin_cname（proxied=false, ttl=60）。"""
    cfg = cfg or _config()
    return _switch_dns(cfg, "CNAME", cfg["origin_cname"])


def switch_web_to_relay(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """把 web_domain 切回中转：A -> relay_ip（proxied=false, ttl=60）。"""
    cfg = cfg or _config()
    return _switch_dns(cfg, "A", cfg["relay_ip"])


# ================================================================ 状态持久化
def _state_path() -> Path:
    return Path(config.get().data_dir) / STATE_FILE_NAME


def _default_state() -> dict[str, Any]:
    return {
        "state": "relay_active",
        "trigger_gb": None,
        "triggered_at": 0,
        "recovered_at": 0,
        "last_check_at": 0,
        "last_traffic_gb": None,
        "ecs_status": "",
        "low_streak": 0,
        "last_error": "",
        "logs": [],
    }


def _load_state() -> dict[str, Any]:
    state = _default_state()
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if not isinstance(raw, dict):
        return state
    for key in state:
        if key in raw:
            state[key] = raw[key]
    if state["state"] not in _REQUIRED_STATES:
        state["state"] = "relay_active"
    if not isinstance(state["logs"], list):
        state["logs"] = []
    state["logs"] = state["logs"][-LOG_LIMIT:]
    return state


def _save_state(state: dict[str, Any]) -> None:
    state["logs"] = list(state.get("logs") or [])[-LOG_LIMIT:]
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _log_event(state: dict[str, Any], event: str, detail: str = "", *,
               at: int | None = None) -> None:
    logs = list(state.get("logs") or [])
    logs.append({"at": int(at if at is not None else time.time()),
                 "event": str(event), "detail": str(detail)[:300]})
    state["logs"] = logs[-LOG_LIMIT:]


def _audit_db(action: str, detail: str, *, actor_id: int = 0,
              actor_type: str = "system") -> None:
    try:
        from . import db

        db.audit(f"relay_guard.{action}", actor_type=actor_type, actor_id=actor_id,
                 detail=detail[:200])
    except Exception:  # noqa: BLE001 - 审计失败不影响守护流程
        pass


def clear_runtime_cache() -> None:
    """测试/配置切换时清空进程内运行时缓存（状态文件由 _load_state 每次读取）。"""
    return None


# ================================================================ 动作执行
def _wait(seconds: float) -> None:
    time.sleep(float(seconds))


def _execute_fallback(cfg: dict[str, Any], state: dict[str, Any], *,
                      traffic: float | None, at: int, manual: bool = False) -> None:
    """方案 A 熔断：先切 DNS CNAME → 等 TTL → 再关停东京 ECS。"""
    dns_switched = False
    if _cf_configured(cfg):
        result = switch_web_to_origin(cfg)
        dns_switched = True
        _log_event(state, "dns_origin",
                   f"Cloudflare DNS 已切回源站：{cfg['web_domain']} → CNAME {cfg['origin_cname']}"
                   + ("" if (result or {}).get("changed", True) else "（已处于目标状态）"), at=at)
    else:
        _log_event(state, "dns_skip", "未配置 Cloudflare Token / Zone，跳过 DNS 切换", at=at)
    if dns_switched:
        _log_event(state, "ttl_wait", f"等待 {int(DNS_PROPAGATION_WAIT_SECONDS)} 秒 TTL 传播后再关停 ECS",
                   at=at)
        _wait(DNS_PROPAGATION_WAIT_SECONDS)
    stop_result = stop_ecs(cfg=cfg)
    _log_event(state, "ecs_stop",
               f"东京 ECS {cfg['ecs_instance_id']} 已关停（{stop_result.get('action')}）", at=at)
    state["state"] = "fallback_origin"
    state["triggered_at"] = int(at)
    state["low_streak"] = 0
    if traffic is not None:
        state["trigger_gb"] = round(float(traffic), 3)
    detail = (f"官方 CDT 流量 {traffic:.2f} GB ≥ 阈值 {cfg['threshold_gb']:g} GB："
              "已切 DNS 到源站并等待 TTL 后关停东京 ECS" if traffic is not None
              else "管理员手动切回源站：已切 DNS 到源站并等待 TTL 后关停东京 ECS")
    _log_event(state, "fallback_origin", detail, at=at)
    LOGGER.warning("relay_guard: %s", detail)
    _audit_db("fallback_origin", detail, actor_id=0, actor_type="system" if not manual else "user")


def probe_relay(relay_ip: str, *, ports: tuple[int, ...] = PORT_PROBE_PORTS,
                timeout: float = PORT_PROBE_TIMEOUT, interval: float = PORT_PROBE_INTERVAL,
                required: int = PORT_PROBE_REQUIRED,
                checker: Callable[[str, int, float], bool] | None = None,
                wait: Callable[[float], None] | None = None,
                clock: Callable[[], float] | None = None) -> bool:
    """TCP 探活：`relay_ip:443` 与 `:10001` 连续 `required` 次双端口成功，总超时 180 秒。"""
    check = checker or _tcp_reachable
    sleep = wait or _wait
    now = clock or time.monotonic
    started = now()
    streak = 0
    while True:
        ok = True
        for port in ports:
            try:
                if not check(relay_ip, int(port), PORT_PROBE_CONNECT_TIMEOUT):
                    ok = False
                    break
            except Exception:  # noqa: BLE001 - 探活异常按失败处理
                ok = False
                break
        if ok:
            streak += 1
            if streak >= int(required):
                return True
        else:
            streak = 0
        elapsed = now() - started
        if elapsed >= timeout:
            return False
        sleep(min(interval, max(0.0, timeout - elapsed)))


def _tcp_reachable(host: str, port: int, timeout: float = PORT_PROBE_CONNECT_TIMEOUT) -> bool:
    try:
        with socket.create_connection((str(host), int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _execute_restore(cfg: dict[str, Any], state: dict[str, Any], *,
                     traffic: float | None, at: int, manual: bool = False) -> None:
    """自动恢复：启动 ECS → TCP 443/10001 探活 → 切回 A -> relay_ip。"""
    start_result = start_ecs(cfg=cfg)
    _log_event(state, "ecs_start",
               f"东京 ECS {cfg['ecs_instance_id']} 已启动（{start_result.get('action')}）", at=at)
    ok = probe_relay(cfg["relay_ip"])
    if not ok:
        raise RelayGuardError(
            f"东京中转 {cfg['relay_ip']} TCP 443/10001 探活未通过（总超时 180 秒），保持源站不回切")
    _log_event(state, "probe_ok", f"东京中转 {cfg['relay_ip']} TCP 443/10001 连续探活通过", at=at)
    if _cf_configured(cfg):
        result = switch_web_to_relay(cfg)
        _log_event(state, "dns_relay",
                   f"Cloudflare DNS 已切回中转：{cfg['web_domain']} → A {cfg['relay_ip']}"
                   + ("" if (result or {}).get("changed", True) else "（已处于目标状态）"), at=at)
    else:
        _log_event(state, "dns_relay_skip", "未配置 Cloudflare Token / Zone，跳过 DNS 切回", at=at)
    state["state"] = "relay_active"
    state["recovered_at"] = int(at)
    state["low_streak"] = 0
    state["trigger_gb"] = None
    state["triggered_at"] = 0
    detail = (f"官方 CDT 流量 {traffic:.2f} GB < 恢复阈值 {cfg['recovery_gb']:g} GB："
              "东京 ECS 已启动、443/10001 探活通过、DNS 已切回中转 A 记录"
              if traffic is not None else
              "管理员手动恢复东京中转：ECS 已启动、443/10001 探活通过、DNS 已切回中转 A 记录")
    _log_event(state, "relay_active", detail, at=at)
    LOGGER.warning("relay_guard: %s", detail)
    _audit_db("restore_relay", detail, actor_id=0, actor_type="system" if not manual else "user")


# ================================================================ 双源上下文 / 轮询
def traffic_context() -> dict[str, Any]:
    """供 cf_monitor / 状态页读取：官方 CDT 有效则升级数据源，否则回退 Monitor。"""
    cfg = _config()
    state = _load_state()
    official_ok = bool(cfg["enabled"] and cfg["aliyun_ak"] and cfg["aliyun_sk"]
                       and state.get("last_traffic_gb") is not None)
    if not cfg["enabled"]:
        guard_state = "disabled"
    elif cfg["dry_run"]:
        guard_state = "dry_run"
    else:
        guard_state = state["state"] if state.get("state") in _REQUIRED_STATES else "relay_active"
    return {
        "traffic_source": "aliyun_cdt" if official_ok else "monitor",
        "official_traffic_gb": float(state["last_traffic_gb"]) if official_ok else None,
        "guard_state": guard_state,
        "ecs_status": str(state.get("ecs_status") or ""),
        "threshold_gb": float(cfg["threshold_gb"]),
        "dry_run": bool(cfg["dry_run"]),
        "enabled": bool(cfg["enabled"]),
    }


def status_snapshot() -> dict[str, Any]:
    cfg = _config()
    state = _load_state()
    ctx = traffic_context()
    return {
        "enabled": cfg["enabled"],
        "dry_run": cfg["dry_run"],
        "guard_state": ctx["guard_state"],
        "state": state["state"],
        "traffic_source": ctx["traffic_source"],
        "aliyun_traffic_gb": ctx["official_traffic_gb"],
        "threshold_gb": cfg["threshold_gb"],
        "recovery_gb": cfg["recovery_gb"],
        "poll_minutes": cfg["poll_minutes"],
        "ecs_status": str(state.get("ecs_status") or ""),
        "ecs_instance_id": cfg["ecs_instance_id"],
        "aliyun_region": cfg["aliyun_region"],
        "web_domain": cfg["web_domain"],
        "origin_cname": cfg["origin_cname"],
        "relay_ip": cfg["relay_ip"],
        "aliyun_configured": bool(cfg["aliyun_ak"] and cfg["aliyun_sk"]),
        "cloudflare_configured": _cf_configured(cfg),
        "last_check_at": int(state.get("last_check_at") or 0),
        "trigger_gb": state.get("trigger_gb"),
        "triggered_at": int(state.get("triggered_at") or 0),
        "recovered_at": int(state.get("recovered_at") or 0),
        "low_streak": int(state.get("low_streak") or 0),
        "recovery_required_hits": RECOVERY_REQUIRED_HITS,
        "last_error": str(state.get("last_error") or ""),
        "logs": list(state.get("logs") or [])[-LOG_LIMIT:],
    }


def _poll_locked(now: float | None = None) -> dict[str, Any]:
    cfg = _config()
    state = _load_state()
    stamp = int(now if now is not None else time.time())
    state["last_check_at"] = stamp
    if not cfg["enabled"] or not cfg["aliyun_ak"] or not cfg["aliyun_sk"]:
        state["last_error"] = ""
        _save_state(state)
        return state
    try:
        traffic = float(get_cdt_traffic_gb(cfg))
        state["last_traffic_gb"] = round(traffic, 3)
        if cfg["ecs_instance_id"]:
            state["ecs_status"] = str(get_ecs_status(cfg) or "")
        state["last_error"] = ""
    except Exception as exc:  # noqa: BLE001 - 读取失败记录后等下一轮
        state["last_error"] = str(exc)[:200]
        _log_event(state, "read_error", str(exc), at=stamp)
        _save_state(state)
        return state
    threshold = float(cfg["threshold_gb"])
    recovery = float(cfg["recovery_gb"])
    if cfg["dry_run"]:
        if traffic >= threshold:
            _log_event(state, "threshold_alert",
                       f"演练模式：官方 CDT 流量 {traffic:.2f} GB ≥ 阈值 {threshold:g} GB，"
                       "仅记录预警，不执行关机与切 DNS", at=stamp)
        _save_state(state)
        return state
    if state["state"] == "relay_active":
        if traffic >= threshold:
            try:
                _log_event(state, "fallback_start",
                           f"官方 CDT 流量 {traffic:.2f} GB ≥ 阈值 {threshold:g} GB，开始熔断", at=stamp)
                _execute_fallback(cfg, state, traffic=traffic, at=stamp)
            except Exception as exc:  # noqa: BLE001 - 熔断异常记录后重试
                state["last_error"] = str(exc)[:200]
                _log_event(state, "fallback_error", str(exc), at=stamp)
    else:
        if traffic < recovery:
            streak = int(state.get("low_streak") or 0) + 1
            state["low_streak"] = streak
            if streak < RECOVERY_REQUIRED_HITS:
                _log_event(state, "recovery_pending",
                           f"官方 CDT 流量 {traffic:.2f} GB < 恢复阈值 {recovery:g} GB"
                           f"（连续 {streak}/{RECOVERY_REQUIRED_HITS} 次）", at=stamp)
            else:
                try:
                    _execute_restore(cfg, state, traffic=traffic, at=stamp)
                except Exception as exc:  # noqa: BLE001 - 恢复异常记录后等待下一轮
                    state["last_error"] = str(exc)[:200]
                    state["low_streak"] = 0
                    _log_event(state, "restore_failed", str(exc), at=stamp)
        elif state.get("low_streak"):
            state["low_streak"] = 0
    _save_state(state)
    return state


def poll_once(*, now: float | None = None) -> dict[str, Any]:
    """执行一次流量检查 + 状态机判定（并发互斥，供后台线程与测试直接调用）。"""
    with _op_lock:
        return _poll_locked(now=now)


def _store_live_snapshot(cfg: dict[str, Any], traffic: float, ecs_status: str = "", *,
                         event: str = "", detail: str = "") -> dict[str, Any] | None:
    """Gate 20I-Hotfix：把一次成功读取即时写入状态快照（仅守护启用且凭据齐全时）。

    用途：管理员「测试连接」或保存启用后，状态页立刻切换为「阿里云 CDT 官方」并显示
    最新 GB 数，无需等待下一个 poll_minutes（默认 10 分钟）轮询周期。
    """
    if not (cfg["enabled"] and cfg["aliyun_ak"] and cfg["aliyun_sk"]):
        return None
    with _op_lock:
        state = _load_state()
        stamp = int(time.time())
        state["last_traffic_gb"] = round(float(traffic), 3)
        if ecs_status:
            state["ecs_status"] = str(ecs_status)
        state["last_check_at"] = stamp
        state["last_error"] = ""
        if event:
            _log_event(state, event, detail or f"即时读取官方 CDT 流量 {float(traffic):.2f} GB",
                       at=stamp)
        _save_state(state)
        return state


def refresh_snapshot() -> dict[str, Any]:
    """Gate 20I-Hotfix：一次性轻量拉取（CDT 流量 + ECS 状态）并即时刷新快照。"""
    cfg = _config()
    if not (cfg["aliyun_ak"] and cfg["aliyun_sk"]):
        return {"ok": False, "msg": "未配置阿里云 AccessKey"}
    try:
        traffic = float(get_cdt_traffic_gb(cfg))
        ecs_status = str(get_ecs_status(cfg) or "") if cfg["ecs_instance_id"] else ""
    except Exception as exc:  # noqa: BLE001 - 失败保留旧快照，等下一轮轮询
        LOGGER.warning("relay_guard refresh_snapshot failed: %s", str(exc)[:160])
        return {"ok": False, "msg": str(exc)[:160]}
    state = _store_live_snapshot(
        cfg, traffic, ecs_status, event="manual_refresh",
        detail=f"管理员保存配置后即时刷新：官方 CDT 流量 {traffic:.2f} GB")
    return {"ok": bool(state is not None), "traffic_gb": round(traffic, 3),
            "ecs_status": ecs_status, "applied": state is not None}


def schedule_refresh() -> bool:
    """Gate 20I-Hotfix：管理员保存启用 / 凭据后异步触发一次即时轻量拉取（不阻塞请求）。"""
    cfg = _config()
    if not (cfg["enabled"] and cfg["aliyun_ak"] and cfg["aliyun_sk"]):
        return False

    def _worker() -> None:
        try:
            refresh_snapshot()
        except Exception:  # noqa: BLE001 - 后台刷新失败不影响保存结果
            LOGGER.warning("relay_guard schedule_refresh failed", exc_info=False)

    thread = threading.Thread(target=_worker, name="sfa-relay-refresh", daemon=True)
    thread.start()
    return True


def manual_action(action: str, *, actor_id: int = 0) -> dict[str, Any]:
    """管理员手动切回源站 / 手动恢复中转（同一安全顺序；演练模式拒绝执行）。"""
    if action not in ("fallback_origin", "restore_relay"):
        raise ValueError("不支持的动作，仅支持 fallback_origin / restore_relay")
    cfg = _config()
    if cfg["dry_run"]:
        return {"ok": False, "msg": "演练模式开启中，请先关闭演练模式后再执行手动切流"}
    if not _op_lock.acquire(blocking=False):
        return {"ok": False, "msg": "守护任务正在执行，请稍后重试"}
    try:
        state = _load_state()
        stamp = int(time.time())
        if action == "fallback_origin":
            try:
                _log_event(state, "manual_fallback_start", "管理员手动切回源站", at=stamp)
                traffic = (float(state["last_traffic_gb"])
                           if state.get("last_traffic_gb") is not None else None)
                _execute_fallback(cfg, state, traffic=traffic, at=stamp, manual=True)
                _save_state(state)
            except Exception as exc:  # noqa: BLE001
                state["last_error"] = str(exc)[:200]
                _log_event(state, "fallback_error", str(exc), at=stamp)
                _save_state(state)
                return {"ok": False, "msg": str(exc)[:200]}
            return {"ok": True, "msg": "已切回源站并关停东京 ECS",
                    "state": state["state"], "guard_state": traffic_context()["guard_state"],
                    "logs": state["logs"]}
        try:
            _log_event(state, "manual_restore_start", "管理员手动恢复东京中转", at=stamp)
            traffic = (float(state["last_traffic_gb"])
                       if state.get("last_traffic_gb") is not None else None)
            _execute_restore(cfg, state, traffic=traffic, at=stamp, manual=True)
            _save_state(state)
        except Exception as exc:  # noqa: BLE001
            state["last_error"] = str(exc)[:200]
            _log_event(state, "restore_failed", str(exc), at=stamp)
            _save_state(state)
            return {"ok": False, "msg": str(exc)[:200]}
        return {"ok": True, "msg": "已恢复东京中转（ECS 已启动、探活通过、DNS 已切回 A 记录）",
                "state": state["state"], "guard_state": traffic_context()["guard_state"],
                "logs": state["logs"]}
    finally:
        _op_lock.release()


def test_connection() -> dict[str, Any]:
    """管理员测试连接：分别检测阿里云 CDT/ECS 与 Cloudflare Zone/DNS（只读，不执行动作）。"""
    cfg = _config()
    result: dict[str, Any] = {
        "ok": False,
        "enabled": cfg["enabled"],
        "dry_run": cfg["dry_run"],
        "aliyun": {"configured": bool(cfg["aliyun_ak"] and cfg["aliyun_sk"]),
                   "ok": False, "traffic_gb": None, "ecs_status": "", "msg": ""},
        "cloudflare": {"configured": _cf_configured(cfg), "ok": False,
                       "zone": "", "records": [], "msg": ""},
    }
    if result["aliyun"]["configured"]:
        try:
            traffic = float(get_cdt_traffic_gb(cfg))
            result["aliyun"]["traffic_gb"] = round(traffic, 3)
            if cfg["ecs_instance_id"]:
                result["aliyun"]["ecs_status"] = str(get_ecs_status(cfg) or "")
            else:
                result["aliyun"]["msg"] = "未填写 ECS 实例 ID（仅验证 CDT 流量读取）"
            result["aliyun"]["ok"] = True
            # Gate 20I-Hotfix：测试连接成功即刻写入快照（守护启用时状态页立即切阿里云 CDT 口径）
            _store_live_snapshot(
                cfg, traffic, result["aliyun"]["ecs_status"], event="test_connection",
                detail=f"测试连接成功：官方 CDT 流量 {traffic:.2f} GB"
                       + (f"，ECS {result['aliyun']['ecs_status']}" if result["aliyun"]["ecs_status"] else ""))
        except Exception as exc:  # noqa: BLE001 - 测试连接返回可读错误
            result["aliyun"]["msg"] = str(exc)[:160]
    else:
        result["aliyun"]["msg"] = "未配置阿里云 AccessKey"
    if result["cloudflare"]["configured"]:
        try:
            zone = cf_get_zone(cfg) or {}
            records = cf_list_records(cfg)
            result["cloudflare"]["zone"] = str(zone.get("name") or zone.get("id") or "")[:64]
            result["cloudflare"]["records"] = [
                {"id": str(item.get("id") or ""), "type": str(item.get("type") or ""),
                 "name": str(item.get("name") or ""), "content": str(item.get("content") or ""),
                 "ttl": int(_numeric(item.get("ttl")) or 0),
                 "proxied": bool(item.get("proxied"))}
                for item in records[:5]
            ]
            result["cloudflare"]["ok"] = True
        except Exception as exc:  # noqa: BLE001
            result["cloudflare"]["msg"] = str(exc)[:160]
    else:
        result["cloudflare"]["msg"] = "未配置 Cloudflare API Token / Zone ID"
    flags = [result["aliyun"]["configured"], result["cloudflare"]["configured"]]
    if any(flags):
        aliyun_ok = (not result["aliyun"]["configured"]) or result["aliyun"]["ok"]
        cf_ok = (not result["cloudflare"]["configured"]) or result["cloudflare"]["ok"]
        result["ok"] = bool(aliyun_ok and cf_ok)
        if result["ok"]:
            result["msg"] = "连接测试通过"
        else:
            result["msg"] = "部分连接测试失败"
    else:
        result["msg"] = "未配置阿里云或 Cloudflare 凭据"
    return result


# ================================================================ 后台轮询线程（生产入口启动）
def _loop() -> None:
    next_at = 0.0
    while True:
        try:
            cfg = _config()
            interval = max(60.0, float(cfg.get("poll_minutes") or 10) * 60.0)
            now = time.monotonic()
            if (cfg["enabled"] and cfg["aliyun_ak"] and cfg["aliyun_sk"]
                    and now >= next_at):
                poll_once()
                next_at = time.monotonic() + interval
        except Exception:  # noqa: BLE001 - 后台线程永不因单次失败退出
            LOGGER.warning("relay_guard poll loop failed", exc_info=True)
        try:
            cfg = _config()
            interval = max(60.0, float(cfg.get("poll_minutes") or 10) * 60.0)
        except Exception:  # noqa: BLE001
            interval = 600.0
        time.sleep(min(30.0, max(1.0, interval)))


def ensure_started() -> None:
    """幂等启动守护轮询线程（生产入口 `sfa_web.run.main` 调用）。"""
    global _thread, _started
    if _started:
        return
    _started = True
    _thread = threading.Thread(target=_loop, name="sfa-relay-guard", daemon=True)
    _thread.start()
