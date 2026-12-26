"""Gate 12E：CF-Server-Monitor 只读代理 + 归一化 + 30 秒进程内 TTL 缓存。

数据源（真实字段，已与 CF-Server-Monitor 官方 API 文档核对）：
  GET <base_url>/api/server?id=<server_id>
      → 扁平 Server 对象：cpu(%), cpu_cores, arch, load_avg("0.10 0.20 0.30"),
        net_in_speed/net_out_speed(B/s), net_rx/net_tx(字节), ping_ct/cu/cm/bd(ms),
        loss_ct/cu/cm/bd(%), name, last_updated(ms) …
  GET <base_url>/api/history/all?id=<server_id>&hours=<hours>
      → HistoryRow[] 数组（每行 timestamp(ms) + cpu / ping_* / load_avg 等子集字段）

Ping 三态语义（严格遵循 CF-Server-Monitor 约定）：
  false / 字段缺失 → 未开启 / 隐藏（返回 None 并标记 enabled=False，前端不画）
  null             → 超时断线（返回 None，前端断线不连）
  0 或正数         → 有效 0 ms / 有效延迟（正常绘制）
"""
from __future__ import annotations

import concurrent.futures
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import system_settings

# 30 秒进程内 TTL 缓存：防止多用户/多标签页把 Cloudflare D1 免费读额度打爆
CACHE_TTL_SECONDS = 30.0
# 上游请求超时（<= 6 秒）
UPSTREAM_TIMEOUT = 5.5
# Gate 20G：Cloudflare 偶发 403 / 临时超时的轻量退避重试（最多 2 次）
RETRY_DELAYS: tuple[float, ...] = (0.4, 0.8)
# 常规 User-Agent（避免被上游当成脚本流量）
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 四条线路：key → 默认显示名 → 候选字段（Gate 12E.1：BGP 兼容 ping_bd 与 ping_bgp）
PING_CHANNELS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ct", "电信", ("ping_ct",)),
    ("cu", "联通", ("ping_cu",)),
    ("cm", "移动", ("ping_cm",)),
    ("bd", "BGP", ("ping_bd", "ping_bgp")),
)
# 丢包字段别名（与 Ping 对齐：BGP 兼容 loss_bd / loss_bgp）
LOSS_CHANNELS: dict[str, tuple[str, ...]] = {
    "ct": ("loss_ct",),
    "cu": ("loss_cu",),
    "cm": ("loss_cm",),
    "bd": ("loss_bd", "loss_bgp"),
}

_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    """测试/配置变更时清空缓存。"""
    with _cache_lock:
        _cache.clear()


def _config() -> dict[str, Any]:
    eff = system_settings.effective()
    base = str(eff.get("cf_monitor_base_url") or "").strip().rstrip("/")
    server_id = str(eff.get("cf_monitor_server_id") or "").strip()
    relay_server_id = str(eff.get("cf_monitor_relay_server_id") or "").strip()
    password = str(eff.get("cf_monitor_app_password") or "")
    user_agent = str(eff.get("cf_monitor_user_agent") or "").strip()
    enabled = bool(eff.get("cf_monitor_enabled"))
    default_hours = system_settings.normalize_cf_hours(eff.get("cf_monitor_default_hours")) or "0.167"
    return {
        "enabled": enabled,
        "base_url": base,
        "server_id": server_id,
        "relay_server_id": relay_server_id,
        "password": password,
        "user_agent": user_agent,
        "default_hours": default_hours,
    }


def configured() -> bool:
    """当前是否已启用且配置完整（本地判断，不访问上游；供状态页首屏决定骨架/降级视图）。"""
    cfg = _config()
    return bool(cfg["enabled"] and cfg["base_url"] and cfg["server_id"])


def _urlopen_json(request: urllib.request.Request, *, timeout: float = UPSTREAM_TIMEOUT) -> Any:
    """单次上游请求 + JSON 解析（测试可 monkeypatch 本函数模拟 403 / 超时）。"""
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 管理员配置的地址
        body = response.read()
    text = body.decode("utf-8", "replace")
    if text.lstrip().startswith("<"):
        # Cloudflare 挑战页 / HTML 错误页：不是合法 JSON
        raise ValueError("上游返回了 HTML 页面（可能被 Cloudflare 挑战拦截或需要 App 访问密码）")
    return json.loads(text)


def _fetch_json(url: str, *, password: str = "", user_agent: str = "",
                timeout: float = UPSTREAM_TIMEOUT) -> Any:
    """Gate 20G：403 / 临时超时最多重试 2 次（0.4s / 0.8s），双节点请求不再被偶发 403 放大。"""
    headers = {
        "Accept": "application/json",
        "User-Agent": (user_agent or "").strip() or USER_AGENT,
    }
    if password:
        headers["X-App-Password"] = password
    request = urllib.request.Request(url, headers=headers, method="GET")
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            return _urlopen_json(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if int(getattr(exc, "code", 0) or 0) == 403 and attempt + 1 < attempts:
                time.sleep(RETRY_DELAYS[attempt])
                continue
            raise
        except (TimeoutError, urllib.error.URLError):
            if attempt + 1 < attempts:
                time.sleep(RETRY_DELAYS[attempt])
                continue
            raise


def _friendly_error(exc: BaseException) -> str:
    """Gate 12E.1：统一错误文案（单一「连接失败：」前缀，403 给出 Cloudflare 安全规则提示）。"""
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        if code == 403:
            return "连接失败：HTTP 403（若上游开启了 Cloudflare 安全规则，请填写后台的「自定义 UA」）"
        reason = str(getattr(exc, "reason", "") or "").strip()
        detail = f" {reason}" if reason else ""
        return f"连接失败：HTTP {code}{detail}"[:200]
    text = str(exc)
    if text.startswith("连接失败："):
        return text[:200]
    return f"连接失败：{type(exc).__name__}: {text[:160]}"


def _as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_load(value: Any) -> list[float | None]:
    """解析 load_avg（"0.10 0.20 0.30"）或 1/5/15 独立字段。"""
    if isinstance(value, str):
        parts = value.replace(",", " ").split()
        out = [_as_number(part) for part in parts[:3]]
        while len(out) < 3:
            out.append(None)
        return out
    if isinstance(value, list | tuple):
        out = [_as_number(part) for part in list(value)[:3]]
        while len(out) < 3:
            out.append(None)
        return out
    return [None, None, None]


def _pick_field(row: dict[str, Any], fields: tuple[str, ...]) -> tuple[bool, Any]:
    """Gate 12E.1：从候选字段中优先取非缺失项（数字 / 0 / null）；false 与缺失视为未开启。

    返回 (found, raw)：found=False 表示该通道未开启/无字段。
    优先顺序：有效数字（含 0）> null（超时）> false/缺失。
    """
    timeout_seen = False
    for field in fields:
        if field not in row:
            continue
        raw = row.get(field)
        if raw is False:
            continue
        if raw is None:
            timeout_seen = True
            continue
        if isinstance(raw, str) and raw.strip().lower() in ("false", ""):
            continue
        if isinstance(raw, str) and raw.strip().lower() == "null":
            timeout_seen = True
            continue
        if _as_number(raw) is not None:
            return True, raw
    if timeout_seen:
        return True, None
    return False, None


def _parse_ping(row: dict[str, Any], fields: tuple[str, ...] | str) -> dict[str, Any]:
    """三态解析：false/缺失 → enabled=False；null → value=None,enabled=True；数字（含 0）→ value=float。"""
    names = (fields,) if isinstance(fields, str) else tuple(fields)
    found, raw = _pick_field(row, names)
    if not found:
        return {"enabled": False, "value": None}
    if raw is None:
        return {"enabled": True, "value": None}
    number = _as_number(raw)
    if number is None:
        return {"enabled": True, "value": None}
    return {"enabled": True, "value": number}


def _normalize_ping_fields(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, label, fields in PING_CHANNELS:
        parsed = _parse_ping(row, fields)
        out[key] = {"label": label, "enabled": parsed["enabled"], "value": parsed["value"]}
    return out


def _normalize_loss_fields(row: dict[str, Any]) -> dict[str, float | None]:
    """Gate 12E.1：丢包字段（BGP 兼容 loss_bd / loss_bgp），未开启返回 None。"""
    out: dict[str, float | None] = {}
    for key, fields in LOSS_CHANNELS.items():
        parsed = _parse_ping(row, fields)
        out[key] = parsed["value"] if parsed["enabled"] else None
    return out


def _first_number(row: dict[str, Any], *keys: str) -> float | None:
    """Gate 14A：取第一个存在且为数字（非 bool）的字段值。"""
    for key in keys:
        if key not in row:
            continue
        raw = row.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        number = _as_number(raw)
        if number is not None:
            return number
    return None


def _normalize_capacity(server: dict[str, Any]) -> dict[str, Any]:
    """Gate 14A/20G：解析扩展容量字段（内存/Swap/磁盘/月流量/进程/连接数）。

    Gate 20G：补齐上游月流量字段 `net_rx_monthly` / `net_tx_monthly`（字节）、
    `traffic_limit`、`traffic_calc_type`（dl / ul / total）与 `reset_day`，
    按口径换算已用 GB（十进制 1e9）与占比 `traffic_pct`；缺失返回 None。
    """
    mem_total = _first_number(server, "mem_total", "mem_total_bytes", "memory_total", "ram_total")
    mem_used = _first_number(server, "mem_used", "mem_used_bytes", "memory_used", "ram_used")
    swap_total = _first_number(server, "swap_total", "swap_total_bytes")
    swap_used = _first_number(server, "swap_used", "swap_used_bytes")
    disk_total = _first_number(server, "disk_total", "disk_total_bytes")
    disk_used = _first_number(server, "disk_used", "disk_used_bytes")
    traffic_rx_monthly = _first_number(
        server, "net_rx_monthly", "traffic_rx_monthly", "month_rx_bytes")
    traffic_tx_monthly = _first_number(
        server, "net_tx_monthly", "traffic_tx_monthly", "month_tx_bytes")
    traffic_limit = _first_number(
        server, "traffic_limit", "traffic_quota", "monthly_traffic", "monthly_traffic_limit",
        "traffic_total", "month_traffic_limit", "transfer_enable",
    )
    calc = str(server.get("traffic_calc_type") or "").strip().lower()
    if calc not in ("dl", "ul", "total"):
        calc = ""
    traffic_used = _first_number(
        server, "traffic_used", "monthly_traffic_used", "month_traffic_used", "transfer_used",
    )
    if traffic_used is None and (traffic_rx_monthly is not None
                                 or traffic_tx_monthly is not None):
        if calc == "dl":
            used_bytes = float(traffic_rx_monthly or 0.0)
        elif calc == "ul":
            used_bytes = float(traffic_tx_monthly or 0.0)
        else:
            used_bytes = float(traffic_rx_monthly or 0.0) + float(traffic_tx_monthly or 0.0)
        traffic_used = used_bytes / 1e9
    elif traffic_used is None:
        t_in = _first_number(server, "traffic_in", "traffic_rx", "month_rx")
        t_out = _first_number(server, "traffic_out", "traffic_tx", "month_tx")
        if t_in is not None or t_out is not None:
            traffic_used = float(t_in or 0) + float(t_out or 0)
    traffic_pct = None
    if traffic_used is not None and traffic_limit is not None and traffic_limit > 0:
        traffic_pct = round(float(traffic_used) / float(traffic_limit) * 100.0, 1)
    reset_day = _first_number(server, "reset_day", "traffic_reset_day")
    traffic_reset = _first_number(
        server, "traffic_reset", "traffic_reset_day", "traffic_reset_at", "reset_day",
    )
    processes = _first_number(server, "processes", "process_count", "procs")
    tcp_conns = _first_number(server, "tcp_conn", "tcp_connections", "tcp")
    udp_conns = _first_number(server, "udp_conn", "udp_connections", "udp")
    return {
        "mem_used": mem_used,
        "mem_total": mem_total,
        "swap_used": swap_used,
        "swap_total": swap_total,
        "disk_used": disk_used,
        "disk_total": disk_total,
        "net_rx_monthly": traffic_rx_monthly,
        "net_tx_monthly": traffic_tx_monthly,
        "traffic_used": round(float(traffic_used), 2) if traffic_used is not None else None,
        "traffic_limit": traffic_limit,
        "traffic_pct": traffic_pct,
        "traffic_calc_type": calc,
        "reset_day": int(reset_day) if reset_day is not None else 0,
        "traffic_reset": int(traffic_reset) if traffic_reset else 0,
        "processes": int(processes) if processes is not None else None,
        "tcp_connections": int(tcp_conns) if tcp_conns is not None else None,
        "udp_connections": int(udp_conns) if udp_conns is not None else None,
    }


def _normalize_snapshot(server: dict[str, Any]) -> dict[str, Any]:
    load = _parse_load(server.get("load_avg"))
    last_updated = server.get("last_updated") or server.get("timestamp") or 0
    updated_ms = int(_as_number(last_updated) or 0)
    ping = _normalize_ping_fields(server)
    loss = _normalize_loss_fields(server)
    return {
        "name": str(server.get("name") or ""),
        "cpu_pct": _as_number(server.get("cpu")),
        "cpu_cores": _as_number(server.get("cpu_cores")),
        "arch": str(server.get("arch") or ""),
        "os": str(server.get("os") or ""),
        "load": load,
        "net_in_speed": _as_number(server.get("net_in_speed")) or 0.0,
        "net_out_speed": _as_number(server.get("net_out_speed")) or 0.0,
        "net_rx": _as_number(server.get("net_rx")) or 0.0,
        "net_tx": _as_number(server.get("net_tx")) or 0.0,
        "ping": ping,
        "loss": loss,
        # Gate 14A：容量扩展字段（未上报时全为 None，不影响既有调用方）
        **_normalize_capacity(server),
        "updated_at": updated_ms // 1000 if updated_ms > 10**12 else updated_ms,
        "updated_ms": updated_ms,
    }


def _normalize_history(rows: Any) -> dict[str, Any]:
    """历史序列归一化：时间戳 + 负载 1/5/15 + 四网 Ping（三态）。"""
    items: list[dict[str, Any]] = []
    ping_enabled = {key: False for key, _, _fields in PING_CHANNELS}
    if isinstance(rows, dict):
        # 兼容旧文档 {columns, rows} 包装
        raw_rows = rows.get("rows") or []
    elif isinstance(rows, list):
        raw_rows = rows
    else:
        raw_rows = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        ts = int(_as_number(row.get("timestamp")) or 0)
        load = _parse_load(row.get("load_avg") if "load_avg" in row else [
            row.get("load1"), row.get("load5"), row.get("load15")])
        ping = _normalize_ping_fields(row)
        for key in ping_enabled:
            if ping[key]["enabled"]:
                ping_enabled[key] = True
        items.append({
            "ts": ts,
            "load": load,
            "ping": {key: ping[key]["value"] for key in ping_enabled},
            "loss": _normalize_loss_fields(row),
            # Gate 14A：历史序列附带 CPU / 内存 / 网络速率（上游有则带回，无则为 None）
            "cpu": _as_number(row.get("cpu") if "cpu" in row else row.get("cpu_pct")),
            "mem_pct": _as_number(row.get("mem_pct") if "mem_pct" in row else row.get("mem")),
            "net_in_speed": _as_number(
                row.get("net_in_speed") if "net_in_speed" in row else row.get("net_rx_speed")),
            "net_out_speed": _as_number(
                row.get("net_out_speed") if "net_out_speed" in row else row.get("net_tx_speed")),
        })
    items.sort(key=lambda item: item["ts"])
    legend = [
        {"key": key, "label": label, "enabled": ping_enabled[key]}
        for key, label, _fields in PING_CHANNELS
    ]
    return {"points": items, "ping_legend": legend}


def _upstream_urls(cfg: dict[str, Any], hours: str,
                   server_id: str | None = None) -> tuple[str, str]:
    base = cfg["base_url"]
    sid_raw = server_id if server_id is not None else cfg["server_id"]
    sid = urllib.parse.quote(sid_raw, safe="")
    server_url = f"{base}/api/server?id={sid}"
    history_url = f"{base}/api/history/all?id={sid}&hours={urllib.parse.quote(hours, safe='')}"
    return server_url, history_url


def _cache_key(cfg: dict[str, Any], requested: str) -> tuple[str, str, str]:
    """缓存键：未配置中转时保持 (base, origin_id, hours) 三段兼容；配置后合并两节点标识。"""
    relay_id = str(cfg.get("relay_server_id") or "")
    node = cfg["server_id"] if not relay_id or relay_id == cfg["server_id"] \
        else f"{cfg['server_id']}|{relay_id}"
    return (cfg["base_url"], node, requested)


def _relay_enabled(cfg: dict[str, Any]) -> bool:
    relay_id = str(cfg.get("relay_server_id") or "")
    return bool(relay_id and relay_id != cfg["server_id"])


def _fetch_node(cfg: dict[str, Any], server_id: str,
                hours: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """抓取单个节点的实时快照 + 历史序列并归一化。"""
    server_url, history_url = _upstream_urls(cfg, hours, server_id)
    server_raw = _fetch_json(server_url, password=cfg["password"],
                             user_agent=cfg["user_agent"])
    history_raw = _fetch_json(history_url, password=cfg["password"],
                              user_agent=cfg["user_agent"])
    if not isinstance(server_raw, dict):
        raise ValueError("上游 /api/server 返回格式异常")
    return _normalize_snapshot(server_raw), _normalize_history(history_raw)


def _relay_ping_summary(snapshot: dict[str, Any] | None) -> dict[str, float | None] | None:
    if not snapshot:
        return None
    ping = snapshot.get("ping") or {}
    out: dict[str, float | None] = {}
    for key in ("ct", "cu", "cm", "bd"):
        item = ping.get(key) or {}
        value = item.get("value") if isinstance(item, dict) else None
        out[key] = float(value) if isinstance(value, int | float) else None
    return out


def _relay_summary(snapshot: dict[str, Any] | None, *, online: bool,
                   error: str = "") -> dict[str, Any]:
    """Gate 20G：中转节点摘要（在线状态 / 月流量配额 / 四网最新延迟）。"""
    limit_gb = None
    if snapshot:
        raw_limit = snapshot.get("traffic_limit")
        limit_gb = float(raw_limit) if isinstance(raw_limit, int | float) else None
    return {
        "online": bool(online and snapshot is not None),
        "name": str((snapshot or {}).get("name") or ""),
        "traffic_used_gb": (snapshot or {}).get("traffic_used"),
        "traffic_limit_gb": limit_gb,
        "traffic_pct": (snapshot or {}).get("traffic_pct"),
        "traffic_calc_type": str((snapshot or {}).get("traffic_calc_type") or ""),
        "reset_day": int((snapshot or {}).get("reset_day") or 0),
        "ping_latest": _relay_ping_summary(snapshot),
        "error": str(error or ""),
    }


def _nearest_relay_point(points: list[dict[str, Any]], timestamps: list[int],
                         ts: Any) -> dict[str, Any] | None:
    """在时间轴上找最近的中转历史点（±120 秒内），用于把中转 Ping 对齐到源站时间轴。"""
    try:
        target = int(float(ts))
    except (TypeError, ValueError):
        return None
    if not timestamps:
        return None
    import bisect

    pos = bisect.bisect_left(timestamps, target)
    best = None
    best_gap = None
    for idx in (pos - 1, pos):
        if 0 <= idx < len(timestamps):
            gap = abs(timestamps[idx] - target)
            if best_gap is None or gap < best_gap:
                best_gap = gap
                best = points[idx]
    if best is None or best_gap is None or best_gap > 120_000:
        return None
    return best


def _merge_relay_history(origin_history: dict[str, Any],
                         relay_history: dict[str, Any]) -> dict[str, Any]:
    """保留源站时间轴上的负载/CPU/网络字段，仅把 ping/loss 序列替换为对齐后的中转值。"""
    relay_points = [p for p in (relay_history.get("points") or []) if isinstance(p, dict)]
    if not relay_points:
        return origin_history
    relay_points.sort(key=lambda item: int(item.get("ts") or 0))
    timestamps = [int(item.get("ts") or 0) for item in relay_points]
    merged: list[dict[str, Any]] = []
    for point in origin_history.get("points") or []:
        item = dict(point)
        match = _nearest_relay_point(relay_points, timestamps, point.get("ts"))
        if match is not None:
            item["ping"] = dict(match.get("ping") or {})
            item["loss"] = dict(match.get("loss") or {})
        else:
            item["ping"] = {key: None for key in ("ct", "cu", "cm", "bd")}
            item["loss"] = {key: None for key in ("ct", "cu", "cm", "bd")}
        merged.append(item)
    return {
        "points": merged,
        "ping_legend": list(relay_history.get("ping_legend") or []),
    }


def _apply_relay_guard(relay_summary: dict[str, Any] | None) -> dict[str, Any] | None:
    """Gate 20I：用阿里云 CDT 官方流量升级 relay 摘要；未配置时保持 Monitor 估算口径。"""
    try:
        from . import relay_guard

        ctx = relay_guard.traffic_context()
    except Exception:  # noqa: BLE001 - 守护模块异常不影响基础监控
        return relay_summary
    official = ctx.get("official_traffic_gb")
    enabled = bool(ctx.get("enabled"))
    if relay_summary is None and not (enabled and official is not None):
        return relay_summary
    summary = dict(relay_summary) if isinstance(relay_summary, dict) else {
        "online": False, "name": "", "traffic_used_gb": None, "traffic_limit_gb": None,
        "traffic_pct": None, "traffic_calc_type": "", "reset_day": 0,
        "ping_latest": None, "error": "",
    }
    source = str(ctx.get("traffic_source") or "monitor")
    summary["traffic_source"] = source
    summary["guard_state"] = str(ctx.get("guard_state") or "disabled")
    summary["ecs_status"] = str(ctx.get("ecs_status") or "")
    summary["threshold_gb"] = ctx.get("threshold_gb")
    if source == "aliyun_cdt" and official is not None:
        used = round(float(official), 2)
        summary["traffic_used_gb"] = used
        limit = summary.get("traffic_limit_gb")
        try:
            if limit is not None and float(limit) > 0:
                summary["traffic_pct"] = round(used / float(limit) * 100.0, 1)
        except (TypeError, ValueError):
            pass
    return summary


def _apply_relay_ping(snapshot: dict[str, Any],
                      relay_snapshot: dict[str, Any]) -> dict[str, Any]:
    """Gate 20G：源站快照保留算力/内存/负载，ping 与 loss 替换为中转节点实测。"""
    merged = dict(snapshot)
    merged["ping"] = relay_snapshot.get("ping") or snapshot.get("ping")
    merged["loss"] = relay_snapshot.get("loss") or snapshot.get("loss")
    return merged


def fetch_payload(hours: str = "", *, now: float | None = None) -> dict[str, Any]:
    """聚合实时快照 + 历史序列；带 30 秒 TTL 缓存与 stale 降级。

    Gate 20G：配置 `cf_monitor_relay_server_id` 时并发拉取「源站（算力/负载）」与
    「中转（四网 Ping/月流量）」，顶层结构保持 100% 兼容，仅追加 `ping_source` 与 `relay` 摘要。
    """
    cfg = _config()
    if not cfg["enabled"] or not cfg["base_url"] or not cfg["server_id"]:
        return {"enabled": False}
    requested = system_settings.normalize_cf_hours(hours) or cfg["default_hours"]
    key = _cache_key(cfg, requested)
    clock = time.monotonic() if now is None else float(now)

    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and clock - cached["at"] < CACHE_TTL_SECONDS:
            payload = dict(cached["payload"])
            payload["stale"] = False
            payload["cached"] = True
            # Gate 20I-Hotfix：即使命中 30 秒监控缓存，也按最新守护快照重算流量口径，
            # 保证「测试连接 / 保存启用」后状态页立刻显示阿里云 CDT 官方读数。
            if payload.get("relay") is not None:
                payload["relay"] = _apply_relay_guard(payload.get("relay"))
            return payload

    try:
        relay_summary = None
        ping_source = "origin"
        if _relay_enabled(cfg):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                origin_future = pool.submit(_fetch_node, cfg, cfg["server_id"], requested)
                relay_future = pool.submit(_fetch_node, cfg, cfg["relay_server_id"], requested)
                snapshot, history = origin_future.result()
                relay_snapshot = None
                relay_history = None
                relay_error = ""
                try:
                    relay_snapshot, relay_history = relay_future.result()
                except Exception as exc:  # noqa: BLE001 - 中转失败回退源站，不影响源站算力数据
                    relay_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            if relay_snapshot is not None and relay_history is not None:
                snapshot = _apply_relay_ping(snapshot, relay_snapshot)
                history = _merge_relay_history(history, relay_history)
                ping_source = "relay"
                relay_summary = _relay_summary(relay_snapshot, online=True)
            else:
                relay_summary = _relay_summary(None, online=False, error=relay_error)
        else:
            snapshot, history = _fetch_node(cfg, cfg["server_id"], requested)
        relay_summary = _apply_relay_guard(relay_summary)
        payload = {
            "enabled": True,
            "hours": requested,
            "hours_label": system_settings.CF_HOURS_LABELS.get(requested, requested),
            "stale": False,
            "cached": False,
            "snapshot": snapshot,
            "history": history,
            "ping_source": ping_source,
            "relay": relay_summary,
            "fetched_at": int(time.time()),
        }
    except Exception as exc:  # noqa: BLE001 - 上游超时/挑战页统一降级
        with _cache_lock:
            stale_entry = _cache.get(key)
        if stale_entry is not None:
            payload = dict(stale_entry["payload"])
            payload["stale"] = True
            payload["cached"] = True
            payload["stale_reason"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            if payload.get("relay") is not None:
                payload["relay"] = _apply_relay_guard(payload.get("relay"))
            return payload
        return {
            "enabled": True,
            "hours": requested,
            "hours_label": system_settings.CF_HOURS_LABELS.get(requested, requested),
            "stale": False,
            "error": _friendly_error(exc),
            "snapshot": None,
            "history": {"points": [], "ping_legend": []},
            "ping_source": "origin",
            "relay": None,
        }
    with _cache_lock:
        _cache[key] = {"at": clock, "payload": payload}
    return dict(payload)


def _probe_node(cfg: dict[str, Any], server_id: str, hours: str) -> dict[str, Any]:
    server_url, history_url = _upstream_urls(cfg, hours, server_id)
    started = time.monotonic()
    server_raw = _fetch_json(server_url, password=cfg["password"],
                             user_agent=cfg["user_agent"])
    if not isinstance(server_raw, dict):
        raise ValueError("/api/server 返回格式异常")
    history_raw = _fetch_json(history_url, password=cfg["password"],
                              user_agent=cfg["user_agent"])
    if not isinstance(history_raw, list | dict):
        raise ValueError("/api/history/all 返回格式异常")
    points = history_raw.get("rows") if isinstance(history_raw, dict) else history_raw
    return {
        "server_name": str(server_raw.get("name") or ""),
        "latency_ms": int((time.monotonic() - started) * 1000),
        "history_points": len(points or []),
    }


def test_connection(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """管理员「测试连接」：校验源站与（已填写的）中转节点，分别返回两节点在线状态。"""
    cfg = cfg or _config()
    if not cfg["base_url"] or not cfg["server_id"]:
        return {"ok": False, "msg": "请先填写监控站地址与节点 UUID"}
    relay_configured = _relay_enabled(cfg)
    started = time.monotonic()
    try:
        origin = _probe_node(cfg, cfg["server_id"], cfg["default_hours"])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "msg": _friendly_error(exc), "relay_configured": relay_configured,
                "relay_online": False, "relay_name": "", "relay_msg": ""}
    result: dict[str, Any] = {
        "ok": True,
        "msg": "连接成功",
        "server_name": origin["server_name"],
        "latency_ms": int((time.monotonic() - started) * 1000),
        "history_points": origin["history_points"],
        "relay_configured": relay_configured,
        "relay_online": False,
        "relay_name": "",
        "relay_msg": "",
    }
    if not relay_configured:
        return result
    try:
        relay = _probe_node(cfg, cfg["relay_server_id"], cfg["default_hours"])
    except Exception as exc:  # noqa: BLE001
        result["ok"] = False
        result["msg"] = "中转节点" + _friendly_error(exc)
        result["relay_msg"] = _friendly_error(exc)
        return result
    result["relay_online"] = True
    result["relay_name"] = relay["server_name"]
    result["relay_history_points"] = relay["history_points"]
    result["msg"] = "连接成功（源站 + 中转均在线）"
    return result
