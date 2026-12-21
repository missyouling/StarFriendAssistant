"""Gate 14A：管理员「系统状态」运维看板聚合层。

数据来源：
  1. CF-Server-Monitor（复用 cf_monitor.fetch_payload，自带 30 秒缓存）；
     快照扩展解析内存 / Swap / 磁盘 / 月流量 / 进程数 / TCP / UDP 连接数；
     未配置或上游失败时降级为本机 / 容器可采集基础指标并提示配置。
  2. 本机数据目录统计（/data 总占用、SQLite 大小含 WAL、日志体积、版本包体积、
     聊天媒体目录预留统计）。
  3. 机型容量与异常体检引擎：磁盘 ≥80%/90%、月流量 ≥80%/95%、
     负载 1 分钟 / CPU 核数 ≥1.0 或 Swap 占比高、丢包 ≥10% 或延迟飙升、
     SQLite WAL 体积 / 并发任务队列拥堵。
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from . import cf_monitor, config, monitor, system_settings

CACHE_TTL_SECONDS = 30.0
_cache: dict[str, Any] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _as_number(value: Any) -> float | None:
    return cf_monitor._as_number(value)  # noqa: SLF001 - 复用同源解析


def _first_number(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key not in row:
            continue
        value = row.get(key)
        if value is None or isinstance(value, bool):
            continue
        number = _as_number(value)
        if number is not None:
            return number
    return None


def _extract_capacity(snapshot: dict[str, Any] | None, raw_extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """从 CF 快照（或其原始扩展字段）提取内存/Swap/磁盘/流量/连接等容量指标。"""
    src = dict(snapshot or {})
    if raw_extra:
        for key, value in raw_extra.items():
            src.setdefault(key, value)
    mem_total = _first_number(src, "mem_total", "mem_total_bytes", "memory_total", "ram_total")
    mem_used = _first_number(src, "mem_used", "mem_used_bytes", "memory_used", "ram_used")
    swap_total = _first_number(src, "swap_total", "swap_total_bytes")
    swap_used = _first_number(src, "swap_used", "swap_used_bytes")
    disk_total = _first_number(src, "disk_total", "disk_total_bytes")
    disk_used = _first_number(src, "disk_used", "disk_used_bytes")
    traffic_limit = _first_number(
        src, "traffic_limit", "traffic_quota", "monthly_traffic", "monthly_traffic_limit",
        "traffic_total", "month_traffic_limit", "transfer_enable",
    )
    traffic_used = _first_number(
        src, "traffic_used", "monthly_traffic_used", "traffic_in", "traffic_out",
        "month_traffic_used", "transfer_used",
    )
    # 某些实现把月流量拆成 in/out 两字段
    if traffic_used is None:
        t_in = _first_number(src, "traffic_in", "traffic_rx", "month_rx")
        t_out = _first_number(src, "traffic_out", "traffic_tx", "month_tx")
        if t_in is not None or t_out is not None:
            traffic_used = float(t_in or 0) + float(t_out or 0)
    traffic_reset = _first_number(
        src, "traffic_reset", "traffic_reset_day", "traffic_reset_at", "reset_day",
    )
    processes = _first_number(src, "processes", "process_count", "procs")
    tcp_conns = _first_number(src, "tcp_conn", "tcp_connections", "tcp")
    udp_conns = _first_number(src, "udp_conn", "udp_connections", "udp")
    return {
        "mem_used": mem_used,
        "mem_total": mem_total,
        "swap_used": swap_used,
        "swap_total": swap_total,
        "disk_used": disk_used,
        "disk_total": disk_total,
        "traffic_used": traffic_used,
        "traffic_limit": traffic_limit,
        "traffic_reset": int(traffic_reset) if traffic_reset else 0,
        "processes": int(processes) if processes is not None else None,
        "tcp_connections": int(tcp_conns) if tcp_conns is not None else None,
        "udp_connections": int(udp_conns) if udp_conns is not None else None,
    }


def _dir_size(path: Path, *, max_files: int = 20000) -> int:
    """递归统计目录体积（带文件数上限保护，避免大目录拖慢看板）。"""
    total = 0
    count = 0
    try:
        if not path.exists():
            return 0
        if path.is_file():
            return path.stat().st_size
        for root, _dirs, files in os.walk(path):
            for name in files:
                file_path = Path(root) / name
                try:
                    total += file_path.stat().st_size
                except OSError:
                    continue
                count += 1
                if count >= max_files:
                    return total
    except OSError:
        return total
    return total


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def local_storage() -> dict[str, Any]:
    """本机 / 容器数据目录统计：/data 总占用、SQLite 大小、日志体积、版本包体积、聊天媒体。"""
    cfg = config.get()
    data_dir = Path(cfg.data_dir)
    db_path = Path(cfg.db_path)
    db_size = _file_size(db_path)
    wal_size = _file_size(Path(str(db_path) + "-wal"))
    shm_size = _file_size(Path(str(db_path) + "-shm"))
    releases_dir = data_dir / "releases"
    release_size = 0
    release_files = 0
    try:
        if releases_dir.is_dir():
            for item in releases_dir.iterdir():
                if item.is_file():
                    release_size += item.stat().st_size
                    release_files += 1
    except OSError:
        pass
    logs_dir = data_dir / "logs"
    log_size = _dir_size(logs_dir)
    log_file = data_dir / "mail.log"
    log_size += _file_size(log_file)
    chat_media = _dir_size(data_dir / "chat_media")
    users_dir = data_dir / "users"
    users_size = _dir_size(users_dir)
    data_total = _dir_size(data_dir)
    disk_usage = None
    try:
        usage = shutil.disk_usage(str(data_dir if data_dir.exists() else data_dir.parent))
        disk_usage = {"total": int(usage.total), "used": int(usage.used), "free": int(usage.free)}
    except OSError:
        disk_usage = None
    # SQLite WAL 状态（> 64MB 视为未检查点堆积）
    wal_bytes = wal_size
    return {
        "data_dir": str(data_dir),
        "data_total_bytes": int(data_total),
        "sqlite_bytes": int(db_size),
        "sqlite_wal_bytes": int(wal_bytes),
        "sqlite_shm_bytes": int(shm_size),
        "logs_bytes": int(log_size),
        "releases_bytes": int(release_size),
        "release_files": int(release_files),
        "users_bytes": int(users_size),
        "chat_media_bytes": int(chat_media),
        "disk": disk_usage,
    }


def _local_basic(now: int) -> dict[str, Any]:
    """未配置 CF-Server-Monitor 时的本机降级快照。"""
    monitor.ensure_started()
    snap = monitor.snapshot()
    cpu_cores = os.cpu_count() or 1
    try:
        load = [round(v, 2) for v in os.getloadavg()]
    except (OSError, AttributeError):
        load = [None, None, None]
    mem_total_mb = float(snap.get("server_mem_total_mb") or 0.0)
    mem_used_mb = float(snap.get("server_mem_used_mb") or 0.0)
    swap_total = 0.0
    swap_used = 0.0
    try:
        info: dict[str, str] = {}
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts:
                    info[key.strip()] = parts[0]
        swap_total = float(info.get("SwapTotal", "0")) / 1024.0
        swap_free = float(info.get("SwapFree", "0")) / 1024.0
        swap_used = max(0.0, swap_total - swap_free)
    except Exception:  # noqa: BLE001 - 非 Linux 降级 0
        pass
    processes = None
    try:
        processes = len([name for name in os.listdir("/proc") if name.isdigit()])
    except OSError:
        processes = None
    return {
        "cpu_pct": float(snap.get("server_cpu_pct") or 0.0),
        "cpu_cores": float(cpu_cores),
        "arch": os.uname().machine if hasattr(os, "uname") else "",
        "load": load,
        "mem_used": mem_used_mb * 1048576 if mem_total_mb > 0 else 0.0,
        "mem_total": mem_total_mb * 1048576,
        "swap_used": swap_used * 1048576,
        "swap_total": swap_total * 1048576,
        "disk_used": None,
        "disk_total": None,
        "traffic_used": None,
        "traffic_limit": None,
        "traffic_reset": 0,
        "processes": processes,
        "tcp_connections": None,
        "udp_connections": None,
        "net_in_speed": 0.0,
        "net_out_speed": 0.0,
        "net_rx": 0.0,
        "net_tx": 0.0,
        "ping": {},
        "loss": {},
        "updated_at": now,
    }


def _task_queue_state() -> dict[str, Any]:
    """并发任务队列与数据库状态（SQLite WAL 体积 + 运行/排队任务数）。"""
    try:
        from . import app as app_module

        tasks = app_module.current_tasks()
        capacity = tasks.capacity() if tasks is not None else {"max": 0, "running": 0, "left": 0}
    except Exception:  # noqa: BLE001
        capacity = {"max": 0, "running": 0, "left": 0}
    running = int(capacity.get("running") or 0)
    maximum = int(capacity.get("max") or 0)
    queued = 0
    try:
        from . import desired_state

        desired_running = len(desired_state.list_running())
        queued = max(0, desired_running - running)
    except Exception:  # noqa: BLE001
        desired_running = 0
    return {
        "max": maximum,
        "running": running,
        "desired_running": int(desired_running),
        "queued": int(queued),
        "utilization_pct": round((running / maximum * 100.0) if maximum > 0 else 0.0, 1),
    }


def evaluate_health(payload: dict[str, Any]) -> dict[str, Any]:
    """机型容量与异常体检引擎：输出健康总览 + 异常告警胶囊列表。

    级别：ok（正常）/ warn（关注）/ danger（告警）；总体取最严重项。
    """
    resources = payload.get("resources") or {}
    storage = payload.get("storage") or {}
    queue = payload.get("queue") or {}
    issues: list[dict[str, Any]] = []

    def add(level: str, key: str, label: str, detail: str) -> None:
        issues.append({"level": level, "key": key, "label": label, "detail": detail})

    # 磁盘占用（优先 CF 磁盘，其次本机数据盘）
    disk_used = resources.get("disk_used")
    disk_total = resources.get("disk_total")
    if (not disk_used or not disk_total) and storage.get("disk"):
        disk_used = storage["disk"].get("used")
        disk_total = storage["disk"].get("total")
    disk_pct = (float(disk_used) / float(disk_total) * 100.0) if disk_used and disk_total else None
    if disk_pct is not None:
        if disk_pct >= 90:
            add("danger", "disk", "磁盘预警", f"磁盘占用 {disk_pct:.1f}%，已超过 90% 严重阈值")
        elif disk_pct >= 80:
            add("warn", "disk", "磁盘预警", f"磁盘占用 {disk_pct:.1f}%，超过 80% 关注阈值")

    # 月流量配额
    traffic_used = resources.get("traffic_used")
    traffic_limit = resources.get("traffic_limit")
    traffic_pct = (float(traffic_used) / float(traffic_limit) * 100.0) if (
        traffic_used is not None and traffic_limit) else None
    if traffic_pct is not None:
        if traffic_pct >= 95:
            add("danger", "traffic", "流量超限预警", f"月流量已用 {traffic_pct:.1f}%，接近配额上限")
        elif traffic_pct >= 80:
            add("warn", "traffic", "流量超限预警", f"月流量已用 {traffic_pct:.1f}%，超过 80% 关注阈值")

    # 负载与 CPU 核数、Swap
    load = resources.get("load") or [None, None, None]
    cpu_cores = float(resources.get("cpu_cores") or 0) or 1.0
    load1 = load[0] if isinstance(load, list) and load else None
    if load1 is not None:
        ratio = float(load1) / cpu_cores
        if ratio >= 1.0:
            add("danger", "load", "服务器阻塞 / 过载预警",
                f"1 分钟负载 {float(load1):.2f}，超过 {int(cpu_cores)} 核上限（比值 {ratio:.2f}）")
        elif ratio >= 0.8:
            add("warn", "load", "服务器高负载提示",
                f"1 分钟负载 {float(load1):.2f}，接近 {int(cpu_cores)} 核上限（比值 {ratio:.2f}）")
    swap_used = resources.get("swap_used") or 0
    swap_total = resources.get("swap_total") or 0
    if swap_total and float(swap_total) > 0:
        swap_pct = float(swap_used) / float(swap_total) * 100.0
        if swap_pct >= 80:
            add("warn", "swap", "Swap 占用偏高", f"Swap 占用 {swap_pct:.1f}%，内存可能吃紧")
    mem_used = resources.get("mem_used")
    mem_total = resources.get("mem_total")
    mem_pct = (float(mem_used) / float(mem_total) * 100.0) if (mem_used and mem_total) else None
    if mem_pct is not None and mem_pct >= 92:
        add("danger", "memory", "内存告警", f"内存占用 {mem_pct:.1f}%，接近耗尽")

    # 网络质量：丢包 ≥10% 或延迟异常飙升（> 400ms）
    loss = resources.get("loss") or {}
    ping = resources.get("ping") or {}
    for key, label in (("ct", "电信"), ("cu", "联通"), ("cm", "移动"), ("bd", "BGP")):
        value = loss.get(key) if isinstance(loss, dict) else None
        if value is not None and float(value) >= 10:
            add("warn" if float(value) < 30 else "danger", f"loss_{key}", "网络质量异常预警",
                f"{label} 丢包率 {float(value):.1f}%，超过 10% 阈值")
        ping_item = ping.get(key) if isinstance(ping, dict) else None
        ping_value = None
        if isinstance(ping_item, dict):
            ping_value = ping_item.get("value")
        elif isinstance(ping_item, int | float) and not isinstance(ping_item, bool):
            ping_value = ping_item
        if ping_value is not None and float(ping_value) > 400:
            add("warn", f"ping_{key}", "网络质量异常预警",
                f"{label} 延迟 {float(ping_value):.0f} ms，异常偏高")

    # SQLite WAL / 并发任务队列
    wal_bytes = int(storage.get("sqlite_wal_bytes") or 0)
    if wal_bytes >= 64 * 1024 * 1024:
        add("warn", "sqlite_wal", "I/O 状态提示",
            f"SQLite WAL 体积 {wal_bytes / 1048576:.1f} MB，建议检查 checkpoint")
    if int(queue.get("queued") or 0) >= 5 or (
            queue.get("max") and int(queue.get("running") or 0) >= int(queue["max"]) > 0
            and int(queue.get("queued") or 0) > 0):
        add("warn", "task_queue", "任务队列拥堵",
            f"运行 {int(queue.get('running') or 0)} / 上限 {int(queue.get('max') or 0)}，"
            f"排队 {int(queue.get('queued') or 0)}")

    order = {"ok": 0, "warn": 1, "danger": 2}
    overall = "ok"
    for item in issues:
        if order.get(item["level"], 0) > order[overall]:
            overall = item["level"]
    summary_text = {
        "ok": "全部指标正常",
        "warn": f"存在 {len(issues)} 项需关注",
        "danger": f"存在 {len([i for i in issues if i['level'] == 'danger'])} 项告警",
    }[overall]
    return {
        "level": overall,
        "summary": summary_text,
        "issues": issues,
        "counts": {
            "danger": sum(1 for i in issues if i["level"] == "danger"),
            "warn": sum(1 for i in issues if i["level"] == "warn"),
        },
        "thresholds": {
            "disk_warn_pct": 80, "disk_danger_pct": 90,
            "traffic_warn_pct": 80, "traffic_danger_pct": 95,
            "load_ratio": 1.0, "swap_warn_pct": 80,
            "loss_warn_pct": 10, "ping_warn_ms": 400,
            "wal_warn_bytes": 64 * 1024 * 1024,
        },
    }


def build_payload(*, now: float | None = None, hours: str = "") -> dict[str, Any]:
    """聚合系统状态看板完整数据（30 秒缓存保护 D1）。"""
    cfg = system_settings.effective()
    cf_configured = bool(
        cfg.get("cf_monitor_enabled")
        and str(cfg.get("cf_monitor_base_url") or "").strip()
        and str(cfg.get("cf_monitor_server_id") or "").strip())
    requested = system_settings.normalize_cf_hours(hours) or \
        system_settings.normalize_cf_hours(cfg.get("cf_monitor_default_hours")) or "0.167"
    clock = time.monotonic() if now is None else float(now)
    key = f"cf:{requested}" if cf_configured else "local"
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and clock - cached["at"] < CACHE_TTL_SECONDS:
            payload = dict(cached["payload"])
            payload["cached"] = True
            return payload

    stamp = int(time.time())
    cf_payload: dict[str, Any] = {"enabled": False}
    if cf_configured:
        # 复用 cf_monitor 的 30 秒 TTL 缓存（同源保护 D1，不再额外抓一次上游）
        cf_payload = cf_monitor.fetch_payload(requested)

    source = "cf"
    error = ""
    snapshot: dict[str, Any] | None = None
    if cf_configured and isinstance(cf_payload, dict) and cf_payload.get("snapshot"):
        snap = cf_payload["snapshot"]
        capacity = _extract_capacity(snap)
        snapshot = {
            "name": str(snap.get("name") or ""),
            "arch": str(snap.get("arch") or ""),
            "os": str(snap.get("os") or ""),
            "cpu_pct": snap.get("cpu_pct"),
            "cpu_cores": snap.get("cpu_cores"),
            "load": snap.get("load") or [None, None, None],
            "net_in_speed": snap.get("net_in_speed") or 0.0,
            "net_out_speed": snap.get("net_out_speed") or 0.0,
            "net_rx": snap.get("net_rx") or 0.0,
            "net_tx": snap.get("net_tx") or 0.0,
            "ping": snap.get("ping") or {},
            "loss": snap.get("loss") or {},
            "updated_at": int(snap.get("updated_at") or stamp),
            **capacity,
        }
        history = cf_payload.get("history") or {"points": [], "ping_legend": []}
        points = []
        for item in history.get("points") or []:
            point = dict(item)
            point.setdefault("cpu", None)
            point.setdefault("mem_pct", None)
            point.setdefault("net_in_speed", None)
            point.setdefault("net_out_speed", None)
            points.append(point)
        history = {"points": points, "ping_legend": history.get("ping_legend") or []}
        error = str(cf_payload.get("error") or "")
    else:
        source = "local"
        snapshot = _local_basic(stamp)
        snapshot["cpu_cores"] = snapshot.get("cpu_cores") or (os.cpu_count() or 1)
        history = {"points": [], "ping_legend": []}
        if cf_configured:
            error = str((cf_payload or {}).get("error") or "CF-Server-Monitor 暂不可用，已降级为本机指标")
    storage = local_storage()
    if snapshot.get("disk_used") is None and storage.get("disk"):
        snapshot["disk_used"] = storage["disk"].get("used")
        snapshot["disk_total"] = storage["disk"].get("total")
    queue = _task_queue_state()
    payload: dict[str, Any] = {
        "enabled": True,
        "source": source,
        "cf_configured": cf_configured,
        "hours": requested,
        "hours_label": system_settings.CF_HOURS_LABELS.get(requested, requested),
        "fetched_at": stamp,
        "cached": False,
        "error": error,
        "snapshot": snapshot,
        "history": history,
        "storage": storage,
        "queue": queue,
        "ping_legend": (history or {}).get("ping_legend") or [],
    }
    payload["resources"] = snapshot
    payload["health"] = evaluate_health(payload)
    with _cache_lock:
        _cache[key] = {"at": clock, "payload": payload}
    return dict(payload)
