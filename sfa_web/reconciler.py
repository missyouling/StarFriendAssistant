"""期望状态对账器（Gate 10B）：双触发把「用户希望持续种植」恢复为真实运行。

触发：
  1. 事件触发：frps 收到 NewProxy（隧道刚上线）或远程升级完成重连后，异步延迟 4 秒检查；
  2. 定时兜底：后台每 15 秒扫描所有 desired_running == 1 且未在跑的用户。

规则：
  - 仅当隧道在线、无运行中任务、不在退避冷却期时自动拉起；
  - Gate 21J：单飞互斥（in-flight guard）—— 同一用户已有启动/重连尝试进行中时，
    忽略重复的 timer / tunnel-online 触发，杜绝并发重叠打 tconn；
  - 启动前加 0~3 秒随机抖动并服从并发排队槽位（由 scheduler 负责）；
  - Gate 22A-fix：拉起前额外检查上一条工作线程是否仍存活，旧线程未完全退出绝不拉起新线程；
  - 失败退避 15s → 30s → 60s → 120s → 300s 封顶；异步建连失败由工作线程回调
    record_async_failure 回写同一退避状态；仅 device.connect 成功 / tunnel-online /
    手动启动（record_success）才立即清零；
  - 绝不改写 `desired_running`（只有用户手动停止/解绑/致命配置才置 0）。
"""
from __future__ import annotations

import os
import random
import threading
import time
from typing import Any

from . import config_store, desired_state, farm_config, tunnel

RECONCILE_INTERVAL_SECONDS = 15.0
EVENT_TRIGGER_DELAY_SECONDS = 4.0
BACKOFF_STEPS = (15.0, 30.0, 60.0, 120.0, 300.0)
JITTER_MAX_SECONDS = 3.0

_lock = threading.Lock()
_state: dict[int, dict[str, Any]] = {}
# Gate 21J：单飞互斥集合（同一用户同一时刻仅允许一个恢复尝试在飞）
_inflight: set[int] = set()
_timer_thread: threading.Thread | None = None
_timer_started = False
_stop = threading.Event()


def _now() -> float:
    return time.monotonic()


def _entry(user_id: int) -> dict[str, Any]:
    with _lock:
        return _state.setdefault(int(user_id), {"failures": 0, "next_at": 0.0})


def _log_for_user(user_id: int, text: str) -> None:
    """把对账器关键节点写入该用户日志通道（无会话时走 aux_logger；失败静默）。"""
    try:
        tasks = _manager(None)
        if tasks is None:
            return
        session = tasks.get(user_id) if hasattr(tasks, "get") else None
        if session is not None and hasattr(session, "log"):
            session.log(text)
        elif hasattr(tasks, "aux_logger"):
            tasks.aux_logger(user_id).log(text)
    except Exception:  # noqa: BLE001 - 日志失败绝不影响对账
        pass


def _record_failure(user_id: int, *, reason: str = "", label: str = "启动失败") -> float:
    uid = int(user_id)
    with _lock:
        entry = _state.setdefault(uid, {"failures": 0, "next_at": 0.0})
        idx = min(int(entry["failures"]), len(BACKOFF_STEPS) - 1)
        delay = BACKOFF_STEPS[idx]
        entry["failures"] = int(entry["failures"]) + 1
        entry["next_at"] = _now() + delay
        entry["reason"] = str(reason or entry.get("reason") or "")
        prev_delay = float(entry.get("logged_delay", 0.0) or 0.0)
        log_needed = delay != prev_delay
        entry["logged_delay"] = delay
    if log_needed:
        clock = time.strftime("%H:%M:%S", time.localtime(time.time() + delay))
        suffix = f"（{str(reason)[:160]}）" if reason else ""
        _log_for_user(
            uid,
            f"期望状态对账器：{label}{suffix}，进入退避 {delay:.0f} 秒，"
            f"下次重试时间约 {clock}",
        )
    return delay


def backoff_remaining(user_id: int) -> float:
    entry = _entry(user_id)
    return max(0.0, float(entry["next_at"]) - _now())


def in_backoff(user_id: int) -> bool:
    return backoff_remaining(user_id) > 0


def record_success(user_id: int) -> None:
    """清零退避计数与冷却（建连成功 / tunnel-online / 手动启动）。"""
    with _lock:
        _state[int(user_id)] = {"failures": 0, "next_at": 0.0}


def record_connect_success(user_id: int) -> None:
    """Gate 22A-fix：device.connect() 真正建连成功 → 立即清零异步失败退避。"""
    record_success(user_id)


def record_failure(user_id: int, reason: str = "") -> float:
    """同步拉起失败：按 15→30→60→120→300 退避，返回等待秒数。"""
    return _record_failure(user_id, reason=reason, label="启动失败")


def record_async_failure(user_id: int, reason: str = "") -> float:
    """Gate 22A-fix：工作线程异步建连/运行失败 → 回写同一指数退避状态。"""
    return _record_failure(user_id, reason=reason, label="异步建连失败")


def reset_state() -> None:
    """测试用：清空退避状态与在飞集合。"""
    with _lock:
        _state.clear()
        _inflight.clear()


def inflight(user_id: int) -> bool:
    """该用户当前是否有恢复尝试正在进行（供观测与测试）。"""
    with _lock:
        return int(user_id) in _inflight


def _claim_inflight(user_id: int) -> bool:
    with _lock:
        uid = int(user_id)
        if uid in _inflight:
            return False
        _inflight.add(uid)
        return True


def _release_inflight(user_id: int) -> None:
    with _lock:
        _inflight.discard(int(user_id))


def current_config(user_id: int) -> dict[str, Any]:
    """取该用户当前 farm 配置（配置中心为唯一真相源）。"""
    device = tunnel.device_for(user_id)
    if not device:
        return dict(farm_config.DEFAULTS)
    record = config_store.get(device["id"], "farm", farm_config.DEFAULTS)
    return dict(record.value)


def snapshot_config(user_id: int) -> dict[str, Any]:
    """生成期望配置快照：完整 farm 配置 + 当前运行选项。"""
    from . import store

    merged = dict(current_config(user_id))
    try:
        merged.update(store.run_options(user_id) or {})
    except Exception:  # noqa: BLE001
        pass
    return merged


def _manager(tasks: Any = None) -> Any:
    if tasks is not None:
        return tasks
    from . import app as app_module

    return app_module.current_tasks()


def _try_resume(user_id: int, tasks: Any = None, *, reason: str = "timer") -> bool:
    """对单个用户尝试恢复种植；返回是否成功拉起。

    Gate 21J：单飞互斥 —— 若该用户已有启动/重连尝试在飞（timer 与 tunnel-online
    并发触发等），直接忽略本次触发，避免重复打 tconn。
    """
    uid = int(user_id)
    if not _claim_inflight(uid):
        return False
    try:
        return _try_resume_once(uid, tasks, reason=reason)
    finally:
        _release_inflight(uid)


def _try_resume_once(user_id: int, tasks: Any = None, *, reason: str = "timer") -> bool:
    manager = _manager(tasks)
    if manager is None:
        return False
    # Gate 13C：维护模式期间不对被拦截的账号自动拉起任务（保留 farm_desired_state，结束后自动恢复）
    try:
        from . import maintenance

        if maintenance.blocked_user_id(int(user_id)):
            return False
    except Exception:  # noqa: BLE001
        pass
    status = manager.status(user_id)
    if status.get("running"):
        # Gate 22A-fix：运行中不再直接清零失败计数；必须等 device.connect 成功
        # 回调 record_connect_success 或 tunnel-online / 手动启动才清零，
        # 否则建连失败前会被 15 秒定时拍误清零成为「永远只退避 15 秒」。
        return True
    # Gate 22A-fix：旧工作线程未完全退出（可能正处于 finally 收尾）时本拍直接跳过，
    # 杜绝新旧线程并发重叠打 tconn。
    try:
        current_session = manager.get(user_id) if hasattr(manager, "get") else None
        old_thread = getattr(current_session, "thread", None) if current_session is not None else None
        if old_thread is not None and old_thread.is_alive():
            return False
    except Exception:  # noqa: BLE001 - 会话查询异常按无存活线程处理
        pass
    if in_backoff(user_id):
        # 冷却期内静默跳过，避免每 15 秒定时拍刷屏
        return False
    device = tunnel.device_for(user_id)
    if not device or not tunnel.is_bound(user_id):
        return False
    if not tunnel.device_online(device):
        return False
    # 0~3 秒随机抖动：避免多设备同时唤醒打爆 frps/CPU
    jitter = random.uniform(0.0, JITTER_MAX_SECONDS)
    if jitter > 0.05:
        time.sleep(jitter)
    try:
        options = snapshot_config(user_id)
        crop_name = str(options.get("custom_name") or options.get("crop") or "").strip()
        if not crop_name:
            # Gate 16C：空作物防呆 —— 不自动唤醒手机进游戏
            return False
        if int(_entry(user_id).get("failures") or 0) > 0:
            _log_for_user(
                user_id,
                f"期望状态对账器：退避冷却到期，重新发起恢复尝试（{reason}）。",
            )
        manager.start(user_id, options)
        # Gate 22A-fix：start 同步返回只代表线程已创建；成败以 connect 成功回调或
        # 异步失败回调为准，此处绝不清零退避计数。
        try:
            session = manager.get(user_id)
            if session is not None:
                session.log(f"期望状态对账器（{reason}）：已自动恢复种植任务。")
        except Exception:  # noqa: BLE001
            pass
        return True
    except Exception:  # noqa: BLE001 - 拉起失败进入退避，不抛
        delay = record_failure(user_id)
        try:
            from . import db

            db.audit("farm.reconcile.failed", actor_type="system", actor_id=user_id,
                     detail=f"{reason}: next={delay:.0f}s")
        except Exception:  # noqa: BLE001
            pass
        return False


def reconcile_once(tasks: Any = None, *, reason: str = "timer") -> list[int]:
    """扫描所有期望运行的用户并尝试恢复；返回本次成功拉起的用户列表。"""
    started: list[int] = []
    for user_id in desired_state.list_running():
        if _try_resume(user_id, tasks, reason=reason):
            started.append(user_id)
    return started


def schedule_event_reconcile(user_id: int, tasks: Any = None, *,
                             delay: float = EVENT_TRIGGER_DELAY_SECONDS,
                             reason: str = "event") -> threading.Timer:
    """事件触发：异步延迟 delay 秒后检查单个用户（隧道上线 / 升级完成重连）。"""
    def _fire() -> None:
        try:
            if desired_state.get(user_id)["desired_running"]:
                # Gate 21J：tunnel-online / 升级重连是真实恢复信号 → 清零退避计数，
                # 立刻给一次新的尝试机会（单飞互斥仍保护并发不重叠）。
                if reason in ("tunnel-online", "upgrade-reconnected"):
                    record_success(user_id)
                _try_resume(user_id, tasks, reason=reason)
        except Exception:  # noqa: BLE001
            pass

    timer = threading.Timer(max(0.0, float(delay)), _fire)
    timer.daemon = True
    timer.start()
    return timer


def _loop() -> None:
    while not _stop.wait(RECONCILE_INTERVAL_SECONDS):
        try:
            reconcile_once(None, reason="timer")
        except Exception:  # noqa: BLE001
            pass


def start_timer() -> None:
    """启动后台 15 秒定时兜底线程（幂等）。"""
    global _timer_thread, _timer_started
    if _timer_started:
        return
    _timer_started = True
    _timer_thread = threading.Thread(target=_loop, name="sfa-reconciler", daemon=True)
    _timer_thread.start()


def stop_timer() -> None:
    global _timer_started
    _stop.set()
    _timer_started = False


def maybe_start_from_env() -> bool:
    """生产环境自动启动定时兜底；pytest 环境默认不启，避免跨用例串扰。"""
    if os.environ.get("SFA_RECONCILER", "1") == "0":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    start_timer()
    return True


def resume_semantics(user_id: int, task: dict[str, Any] | None,
                     device: dict[str, Any] | None) -> dict[str, bool]:
    """前端状态语义：desired_running / resume_waiting。"""
    try:
        desired = bool(desired_state.get(user_id)["desired_running"])
    except Exception:  # noqa: BLE001
        desired = False
    running = bool((task or {}).get("running"))
    online = bool(device) and tunnel.device_online(device)
    return {
        "desired_running": desired,
        "resume_waiting": bool(desired and not running and not online),
    }
