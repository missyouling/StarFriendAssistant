"""并发排队调度器与三色负载指示（Gate 10B，废除旧「水位限流」）。

设计原则：
  - 正常情况严格按管理员配置的 `max_parallel_tasks`（默认 20）并行放行；
  - **单机或低并发（当前活跃任务 ≤ 2）永不因 CPU 瞬时抖动被降容或排队**；
  - 仅当（a）活跃任务 ≥ max_parallel_tasks，或（b）宿主机 CPU 30 秒滑动均值持续
    > 90% / 可用内存 < 512 MB 且当前活跃任务 ≥ 2 时，新任务才进入有序 FIFO 队列；
  - 绝不抢占/中断已持有槽位的在途任务；
  - 统一输出三色负载字段（供 Web 与后续 App v0.2.11 共同消费）：
      active_tasks / max_parallel_tasks / queued_tasks / queue_state /
      eta_seconds / queue_label。
"""
from __future__ import annotations

import math
import os
import random
import threading
import time
from collections.abc import Callable
from typing import Any

# 资源保护阈值（仅在高并发 active >= 2 时才生效）
CPU_PRESSURE_PCT = 90.0
MEM_AVAILABLE_FLOOR_MB = 512.0
RESOURCE_PRESSURE_MIN_ACTIVE = 2
# 三色负载：占比 >= 70% 且无排队 → busy（橙）
BUSY_RATIO = 0.70
# 近期单轮平均耗时默认值（秒），runner 每轮结束会通过 record_round() 更新
DEFAULT_ROUND_SECONDS = 120.0

DEFAULT_MIN_PARALLEL = 4
# Gate 9B：默认最大并发上限从 4 提升到 20（管理员可在系统设置 1~50 动态调整）
DEFAULT_MAX_PARALLEL = 20
MAX_PARALLEL_CEILING = 50
AUTO_MAX_FLOOR = 4
AUTO_MAX_CEILING = 20
# 单机空闲（在线/并发设备 <= 2）时唤醒错峰收敛窗口（秒）
LOW_LOAD_JITTER_CAP = 3.0
LOW_LOAD_DEVICE_LIMIT = 2
MAX_WAIT_POLL_SECONDS = 0.25


def auto_max_parallel() -> int:
    """按 CPU 核数计算默认上限：min(max(4, cpu_count * 2), 20)。"""
    try:
        cpus = os.cpu_count() or 2
    except Exception:  # noqa: BLE001
        cpus = 2
    return min(max(AUTO_MAX_FLOOR, int(cpus) * 2), AUTO_MAX_CEILING)


def _online_device_count() -> int:
    """当前在线（最近有心跳）的设备数，用于单机低负载判断；异常时按 0 处理。"""
    try:
        from . import db

        cutoff = db.now() - 90
        rows = db.q("SELECT last_seen_at FROM devices WHERE revoked_at = 0")
        return sum(1 for row in rows if int(row.get("last_seen_at") or 0) >= cutoff)
    except Exception:  # noqa: BLE001 - 统计不可用按单机处理
        return 0


def _configured_max_parallel() -> int:
    """管理员系统设置中的最大并发任务数（1~50，默认 20）。"""
    try:
        from . import system_settings

        value = int(system_settings.get("max_parallel_tasks", DEFAULT_MAX_PARALLEL) or 0)
        if value > 0:
            return max(1, min(MAX_PARALLEL_CEILING, value))
    except Exception:  # noqa: BLE001 - 设置不可用按默认 20
        pass
    return DEFAULT_MAX_PARALLEL


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _monitor_sample() -> tuple[float, float]:
    """读取 monitor 最近一次真实采样（CPU% / 内存%）；未启动或异常时按低负载处理。"""
    try:
        from . import monitor

        snap = monitor.snapshot()
        cpu = float(snap.get("server_cpu_pct") or 0.0)
        mem = float(snap.get("server_mem_pct") or 0.0)
        return cpu, mem
    except Exception:  # noqa: BLE001 - 采样不可用不能阻断调度
        return 0.0, 0.0


def _monitor_pressure() -> bool:
    """宿主机资源压力：CPU 30 秒滑动均值 > 90% 或可用内存 < 512 MB。"""
    try:
        from . import monitor

        snap = monitor.snapshot()
        cpu_avg = float(snap.get("server_cpu_avg30_pct") or snap.get("server_cpu_pct") or 0.0)
        avail_mb = snap.get("server_mem_avail_mb")
        if avail_mb is None:
            total = float(snap.get("server_mem_total_mb") or 0.0)
            used = float(snap.get("server_mem_used_mb") or 0.0)
            avail_mb = max(0.0, total - used)
        return cpu_avg > CPU_PRESSURE_PCT or float(avail_mb) < MEM_AVAILABLE_FLOOR_MB
    except Exception:  # noqa: BLE001 - 采样不可用按无压力处理
        return False


class ConcurrencyScheduler:
    """并发排队调度器：固定上限并行放行 + 高并发资源保护 + 三色负载指标。"""

    def __init__(
        self,
        *,
        sample_provider: Callable[[], tuple[float, float]] | None = None,
        pressure_provider: Callable[[], bool] | None = None,
        min_parallel: int | None = None,
        max_parallel: int | None = None,
        round_provider: Callable[[], float] | None = None,
    ):
        self._sample: Callable[[], tuple[float, float]] | None = sample_provider
        self._pressure = pressure_provider
        self._round_provider = round_provider
        self._fixed_min = min_parallel
        self._fixed_max = max_parallel
        self._cond = threading.Condition()
        self._active: dict[Any, float] = {}
        self._waiters: list[Any] = []
        self._round_samples: list[float] = []

    # ------------------------------------------------------------------ 上限
    def limits(self) -> tuple[int, int]:
        """返回 (min_parallel, max_parallel)；min 仅作兼容展示，不参与降容。"""
        lo = self._fixed_min
        if lo is None:
            cfg_min = DEFAULT_MIN_PARALLEL
            try:
                from . import config

                cfg_min = int(config.get().min_parallel or DEFAULT_MIN_PARALLEL)
            except Exception:  # noqa: BLE001
                pass
            lo = _env_int("SFA_MIN_PARALLEL", cfg_min)
        hi = self._fixed_max
        if hi is None:
            # Gate 17A：单源化 —— 管理员系统设置（DB 已显式保存）优先；.env 仅在 DB 未配置时兜底。
            hi = 0
            try:
                from . import system_settings

                if system_settings.stored("max_parallel_tasks"):
                    hi = _configured_max_parallel()
            except Exception:  # noqa: BLE001 - 设置读取失败继续走兜底
                hi = 0
            if hi <= 0:
                hi = _env_int("SFA_MAX_PARALLEL", 0)
            if hi <= 0:
                hi = _configured_max_parallel()
            if hi <= 0:
                cfg_max = 0
                try:
                    from . import config

                    cfg_max = int(config.get().max_parallel or 0)
                except Exception:  # noqa: BLE001
                    pass
                hi = cfg_max if cfg_max > 0 else auto_max_parallel()
        lo = max(1, int(lo))
        hi = max(1, min(MAX_PARALLEL_CEILING, int(hi)))
        hi = max(lo, hi)
        return lo, hi

    def max_parallel(self) -> int:
        return self.limits()[1]

    def target_parallel(
        self, *, cpu_pct: float | None = None, mem_pct: float | None = None
    ) -> int:
        """当前允许并行放行的上限：恒为 max_parallel（不再按水位动态降容）。"""
        return self.max_parallel()

    def resource_pressure(self) -> bool:
        """宿主机是否处于高负载：CPU 30s 均值 > 90% 或可用内存 < 512 MB。"""
        if self._pressure is not None:
            try:
                return bool(self._pressure())
            except Exception:  # noqa: BLE001
                return False
        if self._sample is not None:
            try:
                cpu, _mem = self._sample()
                return float(cpu) > CPU_PRESSURE_PCT
            except Exception:  # noqa: BLE001
                return False
        return _monitor_pressure()

    def _can_admit(self) -> bool:
        """是否允许新任务进场：上限内放行；高并发（active >= 2）且资源压力大时排队。"""
        active = len(self._active)
        return not (
            active >= self.max_parallel()
            or (active >= RESOURCE_PRESSURE_MIN_ACTIVE and self.resource_pressure())
        )

    # ------------------------------------------------------------------ 槽位
    def occupancy(self) -> int:
        with self._cond:
            return len(self._active)

    def is_holding(self, key: Any) -> bool:
        with self._cond:
            return key in self._active

    def queue_len(self) -> int:
        with self._cond:
            return len(self._waiters)

    def queue_position(self, key: Any) -> int:
        """1-based 排队名次；不在队列中返回 0（含正在运行/未提交任务）。"""
        with self._cond:
            try:
                return self._waiters.index(key) + 1
            except ValueError:
                return 0

    def acquire(
        self,
        key: Any,
        *,
        stop_event: threading.Event | None = None,
        on_queue: Callable[[int], None] | None = None,
        timeout: float | None = None,
    ) -> bool:
        """申请槽位（阻塞直到拿到 / 被停止 / 超时）。

        - 已在持有则幂等返回 True；
        - 队列 FIFO，`on_queue(pos)` 收到 1-based 名次（前方人数 = pos - 1）；
        - 只有队首且 `_can_admit()` 为真时放行；绝不抢占已持有槽位的任务。
        """
        with self._cond:
            if key in self._active:
                return True
            if key not in self._waiters:
                self._waiters.append(key)
            deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
            try:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        return False
                    try:
                        pos = self._waiters.index(key) + 1
                    except ValueError:
                        pos = 1
                    # Gate 9B：能直接拿到槽位时静默放行，不调用 on_queue，
                    # 避免误报「排队中（前方 0 位）」。
                    if pos == 1 and self._can_admit():
                        self._waiters.remove(key)
                        self._active[key] = time.monotonic()
                        self._cond.notify_all()
                        return True
                    if on_queue is not None:
                        try:
                            on_queue(pos)
                        except Exception:  # noqa: BLE001 - 回调失败不影响排队
                            pass
                    wait_for = MAX_WAIT_POLL_SECONDS
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return False
                        wait_for = min(wait_for, remaining)
                    self._cond.wait(wait_for)
            finally:
                if key in self._waiters:
                    self._waiters.remove(key)
                    self._cond.notify_all()

    def release(self, key: Any) -> bool:
        with self._cond:
            existed = self._active.pop(key, None) is not None
            if existed:
                self._cond.notify_all()
            return existed

    # ------------------------------------------------------------------ 单轮耗时
    def record_round(self, seconds: float) -> None:
        """记录一轮种植耗时（秒），用于动态估算排队延迟 eta_seconds。"""
        try:
            value = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value) or value <= 0:
            return
        with self._cond:
            self._round_samples.append(min(value, 3600.0))
            if len(self._round_samples) > 30:
                del self._round_samples[:-30]

    def avg_round_seconds(self) -> float:
        if self._round_provider is not None:
            try:
                value = float(self._round_provider())
                if math.isfinite(value) and value > 0:
                    return value
            except Exception:  # noqa: BLE001
                pass
        with self._cond:
            samples = list(self._round_samples)
        if not samples:
            return DEFAULT_ROUND_SECONDS
        return sum(samples) / len(samples)

    # ------------------------------------------------------------------ 三色负载
    def queue_metrics(self) -> dict[str, Any]:
        """Gate 10B 统一负载字段（Web 与后续 App v0.2.11 共用）。"""
        max_parallel = self.max_parallel()
        with self._cond:
            active = len(self._active)
            queued = len(self._waiters)
        pressure = self.resource_pressure()
        ratio = (active / max_parallel) if max_parallel > 0 else 0.0
        if queued > 0:
            state = "congested"
        elif ratio >= BUSY_RATIO or (pressure and active >= RESOURCE_PRESSURE_MIN_ACTIVE):
            state = "busy"
        else:
            state = "ok"
        eta = 0
        if queued > 0:
            slots = max(1, max_parallel - active)
            avg = self.avg_round_seconds()
            eta = max(1, int(math.ceil(queued * avg / slots)))
        if state == "congested":
            label = f"排队中 · {queued} 人等待 · 预计延迟约 {eta} 秒"
        elif state == "busy":
            label = "较繁忙"
        else:
            label = "运行顺畅"
        return {
            "active_tasks": active,
            "max_parallel_tasks": max_parallel,
            "queued_tasks": queued,
            "queue_state": state,
            "eta_seconds": eta,
            "queue_label": label,
            "resource_pressure": bool(pressure),
        }

    def snapshot(self) -> dict[str, Any]:
        lo, hi = self.limits()
        with self._cond:
            active = len(self._active)
            queued = len(self._waiters)
        metrics = self.queue_metrics()
        return {
            "min_parallel": lo,
            "max_parallel": hi,
            "target": self.max_parallel(),
            "active": active,
            "queued": queued,
            **metrics,
        }

    def reset(self) -> None:
        """测试用：清空所有槽位与队列。"""
        with self._cond:
            self._active.clear()
            self._waiters.clear()
            self._round_samples.clear()
            self._cond.notify_all()


# 向后兼容别名（旧代码/旧测试仍可能 import WatermarkScheduler）
WatermarkScheduler = ConcurrencyScheduler

_default_lock = threading.Lock()
_default: ConcurrencyScheduler | None = None


def get_scheduler() -> ConcurrencyScheduler:
    """进程级默认调度器（惰性创建）。"""
    global _default
    if _default is None:
        with _default_lock:
            if _default is None:
                _default = ConcurrencyScheduler()
    return _default


def set_scheduler(sched: ConcurrencyScheduler | None) -> None:
    """替换默认调度器（测试注入用；传 None 恢复惰性创建）。"""
    global _default
    with _default_lock:
        _default = sched


def reset() -> None:
    get_scheduler().reset()


# ---------------------------------------------------------------- 唤醒微错峰
def wake_jitter_seconds() -> float:
    """唤醒随机错峰窗口（秒）：环境变量优先，其次配置，默认 45。

    Gate 9B：在线/并发设备 <= 2（单机空闲）时收敛为 0~3 秒，
    避免单机白等 45 秒；高并发多设备时才启用完整错峰窗口。
    """
    window = 45.0
    raw = os.environ.get("SFA_WAKE_JITTER_SECONDS", "").strip()
    if raw:
        try:
            window = max(0.0, min(300.0, float(raw)))
        except ValueError:
            window = 45.0
    else:
        try:
            from . import config

            window = max(0.0, min(300.0, float(config.get().wake_jitter_seconds)))
        except Exception:  # noqa: BLE001
            window = 45.0
    if window > 0 and _online_device_count() <= LOW_LOAD_DEVICE_LIMIT:
        window = min(window, LOW_LOAD_JITTER_CAP)
    return window


def wake_jitter_delay(*, rng: Any = None) -> float:
    """取 0~jitter 秒的随机偏移量（jitter=0 时恒为 0）。"""
    window = wake_jitter_seconds()
    if window <= 0:
        return 0.0
    source = rng or random
    try:
        return float(source.uniform(0.0, window))
    except Exception:  # noqa: BLE001
        return 0.0
