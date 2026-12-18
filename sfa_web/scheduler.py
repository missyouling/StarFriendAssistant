"""动态水位并发调度器与唤醒微错峰（Gate 7D）。

设计原则（拒绝臃肿）：只用标准库 `threading.Condition` + `os.cpu_count()`，
不引入 Redis / 信号量服务 / 后台协程。调度的是「正在控制手机的活跃任务」：

  - 低水位（cpu < 55% 且 mem < 70%）→ 放行上限扩容到 `max_parallel`；
  - 高水位（cpu > 75% 或 mem > 80%）→ 收缩放行上限到 `min_parallel`；
  - **绝不中断在途任务**：已持有槽位的任务继续执行，只是新任务/唤醒排队等位。

「先拿槽位，再唤醒手机」：等待期的任务到点后先向本调度器申请槽位，
拿到槽位才允许离开熄屏；排队期间手机保持熄屏省电，状态显示
`排队中（前方 N 位）`（N 为实际排在前面的任务数）。
"""
from __future__ import annotations

import os
import random
import threading
import time
from collections.abc import Callable
from typing import Any

# 水位阈值（百分比）：留出足够余量给 Web 控制台、SSE 与 frps
CPU_SCALE_UP_PCT = 55.0
MEM_SCALE_UP_PCT = 70.0
CPU_SCALE_DOWN_PCT = 75.0
MEM_SCALE_DOWN_PCT = 80.0

DEFAULT_MIN_PARALLEL = 4
AUTO_MAX_FLOOR = 4
AUTO_MAX_CEILING = 20
MAX_WAIT_POLL_SECONDS = 0.25


def auto_max_parallel() -> int:
    """按 CPU 核数计算默认上限：min(max(4, cpu_count * 2), 20)。"""
    try:
        cpus = os.cpu_count() or 2
    except Exception:  # noqa: BLE001
        cpus = 2
    return min(max(AUTO_MAX_FLOOR, int(cpus) * 2), AUTO_MAX_CEILING)


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _monitor_sample() -> tuple[float, float]:
    """读取 monitor 最近一次真实采样（CPU% / 内存%）；未启动或异常时按低水位处理。"""
    try:
        from . import monitor

        snap = monitor.snapshot()
        cpu = float(snap.get("server_cpu_pct") or 0.0)
        mem = float(snap.get("server_mem_pct") or 0.0)
        return cpu, mem
    except Exception:  # noqa: BLE001 - 采样不可用不能阻断调度
        return 0.0, 0.0


class WatermarkScheduler:
    """按 CPU/内存水位动态伸缩放行上限的 FIFO 槽位调度器。"""

    def __init__(
        self,
        *,
        sample_provider: Callable[[], tuple[float, float]] | None = None,
        min_parallel: int | None = None,
        max_parallel: int | None = None,
    ):
        self._sample: Callable[[], tuple[float, float]] = sample_provider or _monitor_sample
        self._fixed_min = min_parallel
        self._fixed_max = max_parallel
        self._cond = threading.Condition()
        self._active: dict[Any, float] = {}
        self._waiters: list[Any] = []

    # ------------------------------------------------------------------ 水位
    def limits(self) -> tuple[int, int]:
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
            cfg_max = 0
            try:
                from . import config

                cfg_max = int(config.get().max_parallel or 0)
            except Exception:  # noqa: BLE001
                pass
            hi = _env_int("SFA_MAX_PARALLEL", cfg_max)
            if hi <= 0:
                hi = auto_max_parallel()
        lo = max(1, int(lo))
        hi = max(lo, int(hi))
        return lo, hi

    def target_parallel(
        self, *, cpu_pct: float | None = None, mem_pct: float | None = None
    ) -> int:
        """当前水位下允许同时活跃的任务数上限。"""
        lo, hi = self.limits()
        if cpu_pct is None or mem_pct is None:
            s_cpu, s_mem = self._sample()
            cpu_pct = s_cpu if cpu_pct is None else cpu_pct
            mem_pct = s_mem if mem_pct is None else mem_pct
        cpu = float(cpu_pct or 0.0)
        mem = float(mem_pct or 0.0)
        if cpu > CPU_SCALE_DOWN_PCT or mem > MEM_SCALE_DOWN_PCT:
            return lo
        if cpu < CPU_SCALE_UP_PCT and mem < MEM_SCALE_UP_PCT:
            return hi
        return max(lo, min(hi, (lo + hi) // 2))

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
        - 水位变化会实时重算上限：高水位时排队等位，低水位时立刻放行；
        - 绝不抢占已持有槽位的任务。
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
                    if on_queue is not None:
                        try:
                            on_queue(pos)
                        except Exception:  # noqa: BLE001 - 回调失败不影响排队
                            pass
                    if pos == 1 and len(self._active) < self.target_parallel():
                        self._waiters.remove(key)
                        self._active[key] = time.monotonic()
                        self._cond.notify_all()
                        return True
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

    def snapshot(self) -> dict[str, Any]:
        lo, hi = self.limits()
        with self._cond:
            active = len(self._active)
            queued = len(self._waiters)
        return {
            "min_parallel": lo,
            "max_parallel": hi,
            "target": self.target_parallel(),
            "active": active,
            "queued": queued,
        }

    def reset(self) -> None:
        """测试用：清空所有槽位与队列。"""
        with self._cond:
            self._active.clear()
            self._waiters.clear()
            self._cond.notify_all()


_default_lock = threading.Lock()
_default: WatermarkScheduler | None = None


def get_scheduler() -> WatermarkScheduler:
    """进程级默认调度器（惰性创建）。"""
    global _default
    if _default is None:
        with _default_lock:
            if _default is None:
                _default = WatermarkScheduler()
    return _default


def set_scheduler(sched: WatermarkScheduler | None) -> None:
    """替换默认调度器（测试注入用；传 None 恢复惰性创建）。"""
    global _default
    with _default_lock:
        _default = sched


def reset() -> None:
    get_scheduler().reset()


# ---------------------------------------------------------------- 唤醒微错峰
def wake_jitter_seconds() -> float:
    """唤醒随机错峰窗口（秒）：环境变量优先，其次配置，默认 45。"""
    raw = os.environ.get("SFA_WAKE_JITTER_SECONDS", "").strip()
    if raw:
        try:
            return max(0.0, min(300.0, float(raw)))
        except ValueError:
            pass
    try:
        from . import config

        return max(0.0, min(300.0, float(config.get().wake_jitter_seconds)))
    except Exception:  # noqa: BLE001
        return 45.0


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
