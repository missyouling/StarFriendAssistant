"""服务端轻量系统资源采样：读 Linux /proc/stat 与 cgroup//proc/meminfo，保留最近 60 点。

不引入 psutil 等第三方依赖；采样线程为 daemon，由 /api/v1/metrics 首次访问时惰性启动。
历史窗口 60 点 × 约 2.5 秒 ≈ 2.5 分钟，供鸿蒙连接页绘制服务端 CPU/内存曲线。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

HISTORY_POINTS = 60
SAMPLE_INTERVAL = 2.5

_lock = threading.Lock()
_history: deque[dict[str, Any]] = deque(maxlen=HISTORY_POINTS)
_last_cpu: tuple[int, int] | None = None
_thread: threading.Thread | None = None
_started = False


def _read_cpu() -> tuple[int, int] | None:
    try:
        with open("/proc/stat", encoding="utf-8") as handle:
            parts = handle.readline().split()
        values = [int(v) for v in parts[1:9]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        return idle, total
    except Exception:  # noqa: BLE001 - 非 Linux 或无权限时降级为 0
        return None


def _read_mem() -> tuple[float, float]:
    # 容器 cgroup v2 优先（只统计本容器用量）
    try:
        with open("/sys/fs/cgroup/memory.current", encoding="utf-8") as handle:
            current = int(handle.read().strip())
        with open("/sys/fs/cgroup/memory.max", encoding="utf-8") as handle:
            raw_max = handle.read().strip()
        if raw_max.isdigit():
            limit = int(raw_max)
            if limit > 0 and limit < (1 << 60):
                return current / 1048576.0, limit / 1048576.0
    except Exception:  # noqa: BLE001 - 非容器或 cgroup v1 时回落 /proc/meminfo
        pass
    try:
        info: dict[str, str] = {}
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts:
                    info[key.strip()] = parts[0]
        total_kb = int(info.get("MemTotal", "0"))
        avail_kb = int(info.get("MemAvailable", info.get("MemFree", "0")))
        used_kb = max(0, total_kb - avail_kb)
        return used_kb / 1024.0, total_kb / 1024.0
    except Exception:  # noqa: BLE001
        return 0.0, 0.0


def sample() -> dict[str, Any]:
    """采一次样并追加到历史；返回该采样点。"""
    global _last_cpu
    cpu = 0.0
    current = _read_cpu()
    if current is not None:
        if _last_cpu is not None:
            delta_idle = current[0] - _last_cpu[0]
            delta_total = current[1] - _last_cpu[1]
            if delta_total > 0:
                cpu = max(0.0, min(100.0, (1.0 - delta_idle / delta_total) * 100.0))
        _last_cpu = current
    used_mb, total_mb = _read_mem()
    mem_pct = (used_mb / total_mb * 100.0) if total_mb > 0 else 0.0
    point: dict[str, Any] = {
        "at": int(time.time()),
        "cpu_pct": round(cpu, 1),
        "mem_used_mb": round(used_mb, 1),
        "mem_total_mb": round(total_mb, 1),
        "mem_pct": round(mem_pct, 1),
    }
    with _lock:
        _history.append(point)
    return point


def _loop() -> None:
    while True:
        time.sleep(SAMPLE_INTERVAL)
        try:
            sample()
        except Exception:  # noqa: BLE001 - 采样失败不影响主服务
            pass


def ensure_started() -> None:
    """幂等启动采样线程，并立即采一个首点，保证首次请求就有数据。"""
    global _thread, _started
    if _started:
        return
    _started = True
    try:
        sample()
    except Exception:  # noqa: BLE001
        pass
    _thread = threading.Thread(target=_loop, name="sfa-sysmon", daemon=True)
    _thread.start()


def snapshot() -> dict[str, Any]:
    """当前值 + 历史序列（供 /api/v1/metrics 合并返回）。

    Gate 10B：补充 30 秒滑动均值 CPU（server_cpu_avg30_pct）与可用内存
    （server_mem_avail_mb），供并发排队调度器做高并发资源保护判定。
    """
    with _lock:
        history = [dict(item) for item in _history]
    latest = history[-1] if history else {
        "at": 0, "cpu_pct": 0.0, "mem_used_mb": 0.0, "mem_total_mb": 0.0, "mem_pct": 0.0,
    }
    now_ts = int(time.time())
    window = [float(p.get("cpu_pct") or 0.0) for p in history
              if int(p.get("at") or 0) >= now_ts - 30]
    if not window:
        window = [float(latest.get("cpu_pct") or 0.0)]
    cpu_avg30 = round(sum(window) / len(window), 1)
    avail_mb = max(0.0, float(latest["mem_total_mb"]) - float(latest["mem_used_mb"]))
    return {
        "server_cpu_pct": latest["cpu_pct"],
        "server_cpu_avg30_pct": cpu_avg30,
        "server_mem_used_mb": latest["mem_used_mb"],
        "server_mem_total_mb": latest["mem_total_mb"],
        "server_mem_avail_mb": round(avail_mb, 1),
        "server_mem_pct": latest["mem_pct"],
        "server_metrics_history": history,
    }


def reset() -> None:
    """测试用：清空历史与上次 CPU 基线（不停止 daemon 线程）。"""
    global _last_cpu
    with _lock:
        _history.clear()
    _last_cpu = None
