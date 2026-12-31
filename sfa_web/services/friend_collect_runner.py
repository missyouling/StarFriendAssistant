"""Gate 22A：好友采集单设备互斥调度 + 等待窗穿插 + 直跑执行器。"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from ..farm_core import friend_harvest
from ..farm_core.page_positions import map_point
from . import friend_collect

NEAR_WAKE_SECONDS = 90.0
WAITING_WINDOW_MIN_SECONDS = 180.0
STAR_BUNDLE = "com.atomicservice.6917586830203553346"
# Gate 22A-fix2：等待窗穿插失败退避冷却（error / entry_not_found / list_not_found /
# no_frame 结束后 ≥10 分钟内不再自动穿插，杜绝熄屏 1 秒后立刻重醒重试）
FAILURE_COOLDOWN_SECONDS = 600.0
FAILURE_STOP_REASONS = frozenset({
    "error", "entry_not_found", "list_not_found", "no_frame", "roster_empty"})

_LOCK = threading.Lock()
_RUNTIME: dict[int, dict[str, Any]] = {}
_LEASES: dict[int, str] = {}
_STOP_EVENTS: dict[int, threading.Event] = {}
_THREADS: dict[int, threading.Thread] = {}
_FAILURE_COOLDOWN: dict[int, float] = {}


def set_failure_cooldown(user_id: int, *, seconds: float = FAILURE_COOLDOWN_SECONDS,
                         now: float | None = None) -> float:
    """Gate 22A-fix2：标记失败退避冷却，返回冷却截止时间戳。"""
    until = float(time.time() if now is None else now) + float(seconds)
    with _LOCK:
        _FAILURE_COOLDOWN[int(user_id)] = until
    return until


def cooldown_remaining(user_id: int, *, now: float | None = None) -> float:
    """读取剩余冷却秒数（<=0 表示无冷却）。"""
    with _LOCK:
        until = _FAILURE_COOLDOWN.get(int(user_id), 0.0)
    return max(0.0, until - float(time.time() if now is None else now))


def clear_failure_cooldown(user_id: int) -> None:
    with _LOCK:
        _FAILURE_COOLDOWN.pop(int(user_id), None)


def classify_result_cooldown(summary: dict[str, Any]) -> bool:
    """Gate 22A-fix2：本轮结果是否应触发失败退避冷却。"""
    if not isinstance(summary, dict):
        return False
    if summary.get("ok") is False:
        return True
    return str(summary.get("stop_reason") or "") in FAILURE_STOP_REASONS


def decide_insertion(*, farm_running: bool, waiting: bool,
                     wake_in: float | None,
                     allow_waiting_window: bool = True,
                     remaining: int = 0,
                     near_wake_seconds: float = NEAR_WAKE_SECONDS,
                     min_window_seconds: float = WAITING_WINDOW_MIN_SECONDS
                     ) -> dict[str, Any]:
    """单设备互斥调度决策（纯函数，便于单测覆盖全部边界）。

    返回 {should_run, mode, reason, budget_seconds, wake_in}：
      · farm_running=False → 空闲直跑（direct）；
      · farm_running=True 且 planting 正在执行（非 waiting）→ farm_busy；
      · waiting 且 wake_in <= 90 → 主动让出（near_wake）；
      · waiting 且 wake_in > 180 且 allow_waiting_window 且 remaining>0 → 等待窗穿插，
        预算 = wake_in - 90 秒（保证在唤醒前 90 秒优雅收尾退园）；
      · waiting 且 90 < wake_in <= 180 → window_too_short（不启动）；
      · remaining <= 0 → daily_limit。
    """
    info: dict[str, Any] = {"farm_running": bool(farm_running), "waiting": bool(waiting),
                            "wake_in": wake_in, "remaining": int(remaining or 0),
                            "budget_seconds": None}
    if int(remaining or 0) <= 0:
        return {**info, "should_run": False, "mode": "none", "reason": "daily_limit"}
    if not farm_running:
        return {**info, "should_run": True, "mode": "direct", "reason": "farm_idle"}
    if not waiting:
        return {**info, "should_run": False, "mode": "none", "reason": "farm_busy"}
    if wake_in is None:
        return {**info, "should_run": False, "mode": "none", "reason": "wake_unknown"}
    try:
        seconds = float(wake_in)
    except (TypeError, ValueError):
        return {**info, "should_run": False, "mode": "none", "reason": "wake_unknown"}
    info["wake_in"] = seconds
    if seconds <= float(near_wake_seconds):
        return {**info, "should_run": False, "mode": "none", "reason": "near_wake"}
    if not allow_waiting_window:
        return {**info, "should_run": False, "mode": "none",
                "reason": "waiting_window_disabled"}
    if seconds <= float(min_window_seconds):
        return {**info, "should_run": False, "mode": "none", "reason": "window_too_short"}
    budget = max(1.0, seconds - float(near_wake_seconds))
    return {**info, "should_run": True, "mode": "waiting_window",
            "reason": "waiting_window", "budget_seconds": budget}


def try_acquire_device(user_id: int, owner: str) -> bool:
    with _LOCK:
        if user_id in _LEASES:
            return False
        _LEASES[user_id] = str(owner)
        return True


def release_device(user_id: int, owner: str | None = None) -> None:
    with _LOCK:
        current = _LEASES.get(user_id)
        if current is None:
            return
        if owner is None or current == str(owner):
            _LEASES.pop(user_id, None)


def device_lease_snapshot(user_id: int) -> dict[str, Any]:
    with _LOCK:
        owner = _LEASES.get(user_id, "")
    return {"busy": bool(owner), "owner": owner}


def reset_runtime(user_id: int | None = None) -> None:
    with _LOCK:
        if user_id is None:
            _RUNTIME.clear()
            _LEASES.clear()
            _STOP_EVENTS.clear()
            _THREADS.clear()
            # Gate 22A-fix2：冷却随运行时一并重置，避免跨会话/跨用例泄漏
            _FAILURE_COOLDOWN.clear()
        else:
            _RUNTIME.pop(int(user_id), None)
            _STOP_EVENTS.pop(int(user_id), None)
            _FAILURE_COOLDOWN.pop(int(user_id), None)


def runtime_snapshot(user_id: int) -> dict[str, Any]:
    with _LOCK:
        state = dict(_RUNTIME.get(int(user_id)) or {})
    if not state:
        return {"state": "idle", "message": "", "running": False,
                "started_at": 0, "ended_at": 0, "visits": 0, "harvested": 0,
                "stop_reason": "", "mode": ""}
    state.setdefault("state", "idle")
    state.setdefault("message", "")
    state["running"] = state["state"] in ("starting", "running")
    state.setdefault("started_at", 0)
    state.setdefault("ended_at", 0)
    state.setdefault("visits", 0)
    state.setdefault("harvested", 0)
    state.setdefault("stop_reason", "")
    state.setdefault("mode", "")
    return state


def _runtime_update(user_id: int, **fields: Any) -> None:
    with _LOCK:
        current = dict(_RUNTIME.get(int(user_id)) or {"visits": 0, "harvested": 0})
        current.update(fields)
        _RUNTIME[int(user_id)] = current


class _ServiceAdapter:
    def __init__(self, user_id: int):
        self.user_id = int(user_id)

    def remaining_for(self, user_id: int) -> int:
        return friend_collect.remaining_for(user_id)

    def record_visit(self, user_id: int, **kwargs: Any) -> dict[str, Any]:
        return friend_collect.record_visit(user_id, **kwargs)

    def record_game_quota(self, user_id: int, raw_value: int, cap: int, *,
                          mode: str = "", now: Any = None) -> dict[str, Any]:
        return friend_collect.set_game_quota(
            user_id, raw_value, cap, mode=mode, now=now)

    def today_crop_counts(self, user_id: int) -> dict[str, int]:
        return friend_collect.today_crop_counts(user_id)


def run_once(user_id: int, engine: Any, runner: Any, *,
             stop_event: threading.Event | None = None,
             should_stop: Any = None,
             time_budget_seconds: float | None = None,
             mode: str = "direct",
             log: Any = None) -> dict[str, Any]:
    """执行一轮好友采集，返回结果摘要并更新运行时状态（异常隔离）。"""
    uid = int(user_id)
    stop = stop_event or threading.Event()
    config = friend_collect.get_config(uid)
    started = time.time()
    _runtime_update(uid, state="running", message="采集中", started_at=int(started),
                    ended_at=0, mode=mode, visits=0, harvested=0, stop_reason="")

    def progress(info: dict[str, Any]) -> None:
        _runtime_update(uid, visits=int(info.get("visits") or 0),
                        harvested=int(info.get("harvested") or 0))

    binary_log = log or (lambda text: None)
    try:
        harvester = friend_harvest.FriendHarvester(
            engine, runner, uid, config=config, service=_ServiceAdapter(uid),
            stop_event=stop, should_stop=should_stop,
            time_budget_seconds=time_budget_seconds, log=binary_log,
            on_progress=progress)
        result = harvester.run()
        summary = {
            "ok": True,
            "visits": int(result.visits),
            "harvested": int(result.harvested),
            "stop_reason": str(result.stop_reason),
            "crops": dict(result.crops or {}),
            "mode": mode,
            "mode_type": str(config.get("mode_type") or "auto"),
            "auto_strategy": str(config.get("auto_strategy") or "high_star"),
            "duration_sec": round(max(0.0, time.time() - started), 2),
        }
    except Exception as exc:  # noqa: BLE001 - 采集异常绝不影响主任务
        binary_log(f"[好友采集] 巡采异常（已隔离）：{type(exc).__name__}: {exc}")
        summary = {"ok": False, "visits": 0, "harvested": 0,
                   "stop_reason": "error", "error": f"{type(exc).__name__}: {exc}",
                   "mode": mode, "duration_sec": round(max(0.0, time.time() - started), 2)}
    remaining = 0
    try:
        remaining = friend_collect.remaining_for(uid)
    except Exception:  # noqa: BLE001
        pass
    # Gate 22A-fix2：error / entry_not_found / list_not_found / no_frame 结束 → 失败退避冷却
    if classify_result_cooldown(summary):
        set_failure_cooldown(uid)
        binary_log(f"[好友采集] 本轮以 {summary.get('stop_reason')} 结束，"
                   f"{int(FAILURE_COOLDOWN_SECONDS // 60)} 分钟内不再自动穿插重试。")
    elif remaining > 0 and str(summary.get("stop_reason") or "") not in ("daily_limit", "quota_full"):
        # 正常完成 / 到达上限之外的成功轮次清除冷却，恢复自动穿插资格
        clear_failure_cooldown(uid)
    final_state = "idle" if remaining > 0 else "done"
    _runtime_update(uid, state=final_state, ended_at=int(time.time()),
                    message=("今日已满额" if remaining <= 0 else "最近一轮已完成"),
                    visits=summary.get("visits", 0), harvested=summary.get("harvested", 0),
                    stop_reason=summary.get("stop_reason", ""), mode=mode)
    return summary


def physical_screen_size(device: Any) -> tuple[int, int]:
    """Gate 22A-fix5：设备物理屏幕尺寸（hdc click/swipe 必须使用物理像素）。

    优先 device.screen_size（截图实测 1280×2832 等）；缺失时回退 Mate 80 默认 1280×2832。
    """
    size = getattr(device, "screen_size", None)
    if isinstance(size, tuple | list) and len(size) == 2:
        try:
            width, height = int(size[0]), int(size[1])
            if width > 0 and height > 0:
                return width, height
        except (TypeError, ValueError):
            pass
    return 1280, 2832


class _DirectEngine:
    """把设备接口适配成 FriendHarvester 需要的 engine 契约（坐标 630×1422 参考系）。

    Gate 22A-fix5：所有进入 hdc 的点击/滑动坐标都必须从 630×1422 帧坐标换算到
    设备物理像素（screen_size）。旧实现只换算到 852×1920 虚拟坐标就交给 device.click，
    实机 1280×2832 下整点按比例缩到屏幕中央（误点 (561,1286) 的根因之一）。
    """

    def __init__(self, device: Any):
        self.device = device

    def _screenshot(self) -> Any:
        return self.device.screenshot("friend_collect")

    def _physical(self, point: tuple[int, int]) -> tuple[int, int]:
        return map_point((int(point[0]), int(point[1])),
                         friend_harvest.FRIEND_SIZE, physical_screen_size(self.device))

    def _click(self, point: tuple[int, int]) -> None:
        physical = self._physical(point)
        self.device.click(physical[0], physical[1])

    def _wait(self, seconds: float) -> None:
        time.sleep(min(max(0.0, float(seconds)), 3.0))

    def _back(self) -> None:
        # Gate 22A-fix2：HDC 白名单只允许 keyEvent Back / Home / Power，
        # 数字键码 "2" 会被安全拦截，统一改为 "Back"
        self.device._input("keyEvent", "Back")

    def _swipe(self, start: tuple[int, int], end: tuple[int, int]) -> None:
        p1 = self._physical(start)
        p2 = self._physical(end)
        # Gate 22A-v3：uitest uiInput swipe 参数为空格分隔的 5 个独立参数，
        # 逗号拼接会被忽略（真机实测列表/底条滑动无位移的根因）
        self.device._input("swipe", str(p1[0]), str(p1[1]), str(p2[0]), str(p2[1]), "600")


def _direct_worker(manager: Any, uid: int, stop_event: threading.Event) -> None:
    data_dir = Path(manager.data_root) / str(uid)
    data_dir.mkdir(parents=True, exist_ok=True)

    def log(text: str) -> None:
        try:
            logger = getattr(manager, "log_collect", None)
            if callable(logger):
                logger(uid, text)
        except Exception:  # noqa: BLE001
            pass

    device = None
    connected = False
    try:
        device_module = manager._device_module()
        address = manager._tunnel_address(uid)
        log(f"[好友采集] 直跑模式启动（隧道地址：{address or '(未配置)'}）")
        device = device_module.Device(
            manager.hdc_bin, manager.ocr_bin, address=address,
            data_dir=data_dir, log=log, user_id=uid,
            env=({} if address else
                 {"OHOS_HDC_SERVER_PORT": str(manager.hdc_port_base + uid)}),
            stop=stop_event)
        device.connect()
        connected = True
        # Gate 22A-fix4：独立直跑（开关即时触发 / 无种植任务）若鸿蒙星空不在前台，
        # 先调用常规拉起流程并等待花园画面稳定（引擎首帧失败会复用 3s×3 启动页等待）
        try:
            device.command("shell", "aa", "start", "-a", "EntryAbility",
                           "-b", STAR_BUNDLE, timeout=20)
            log("[好友采集] 独立直跑：已拉起鸿蒙星空并等待花园画面稳定（3 秒）。")
            time.sleep(3.0)
        except Exception as exc:  # noqa: BLE001 - 拉起失败交由引擎首帧确认兜底
            log(f"[好友采集] 独立直跑拉起星空失败（忽略）：{type(exc).__name__}: {exc}")
        remaining = friend_collect.remaining_for(uid)
        if remaining <= 0:
            _runtime_update(uid, state="done", message="今日已满额",
                            ended_at=int(time.time()), stop_reason="quota_full")
            log("[好友采集] 今日配额已满 200/200，跳过采集。")
            return
        run_once(uid, _DirectEngine(device), device, stop_event=stop_event,
                 mode="direct", log=log)
    except Exception as exc:  # noqa: BLE001 - 直跑失败只更新状态，不影响服务
        log(f"[好友采集] 直跑失败：{type(exc).__name__}: {exc}")
        _runtime_update(uid, state="idle", message="采集失败", ended_at=int(time.time()),
                        stop_reason="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        release_device(uid, "direct")
        with _LOCK:
            _STOP_EVENTS.pop(uid, None)
            _THREADS.pop(uid, None)
        if device is not None:
            # Gate 22A-fix：建连失败或收尾阶段禁止底层自动重连，避免僵尸 tconn
            suppress = getattr(device, "set_reconnect_suppressed", None)
            if callable(suppress):
                try:
                    suppress(True)
                except Exception:  # noqa: BLE001
                    pass
            if connected:
                try:
                    device.command("shell", "aa", "force-stop", STAR_BUNDLE, timeout=15)
                except Exception:  # noqa: BLE001
                    pass
            else:
                log("[好友采集] 连接未建立，跳过关闭星空收尾")
            try:
                device.close()
            except Exception:  # noqa: BLE001
                pass


def request_start(manager: Any, user_id: int, *, auto: bool = False) -> dict[str, Any]:
    """开始采集入口：种植任务运行中→等待窗/排队抢占；空闲→直跑线程。

    Gate 22A-v3：auto=True（开关打开自动调度）时受执行时段门禁约束；
    手动触发（auto=False）不受时段限制（night_window 之外、manual 模式均可手动跑）。
    """
    uid = friend_collect._require_user(user_id)
    config = friend_collect.get_config(uid)
    if not config.get("enabled"):
        return {"started": False, "queued": False, "reason": "disabled",
                "message": "好友采集已在设置中停用"}
    if auto:
        gate = friend_collect.schedule_gate(config)
        if not gate.get("allowed"):
            return {"started": False, "queued": False, "reason": gate.get("reason"),
                    "message": gate.get("message")}
    daily = friend_collect.get_daily(uid)
    remaining = int(daily.get("remaining") or 0)
    if remaining <= 0:
        # Gate 23E：满额即停——调度入口直接拒绝（手动/自动一致），单行提示
        return {"started": False, "queued": False, "reason": "quota_full",
                "message": f"今日配额已满 {int(daily.get('harvested_count') or 0)}"
                           f"/{int(daily.get('daily_cap') or 200)}，跳过采集，"
                           "明日 00:00 自动重置"}
    cooldown = cooldown_remaining(uid)
    if cooldown > 0:
        return {"started": False, "queued": False, "reason": "failure_cooldown",
                "message": f"上一轮采集异常，{int(cooldown // 60) + 1} 分钟内自动重试"}
    session = manager.get(uid) if manager is not None and hasattr(manager, "get") else None
    farm_running = bool(session is not None and session.snapshot().get("running"))
    if farm_running:
        waiting = str(getattr(session, "phase", "")) == "waiting"
        wake_at = int(getattr(session, "wake_at", 0) or 0)
        wake_in = (wake_at - time.time()) if wake_at > 0 else None
        decision = decide_insertion(
            farm_running=True, waiting=waiting, wake_in=wake_in,
            allow_waiting_window=bool(config.get("allow_waiting_window")),
            remaining=remaining)
        if not waiting:
            # 正在执行收种：排入队首，等本轮结束进入等待窗后立即接管（若剩余 >180s）
            session.collect_requested.set()
            _runtime_update(uid, state="waiting_window", message="排队等待本轮收种结束",
                            mode="queued_after_round")
            return {"started": True, "queued": True, "mode": "queued_after_round",
                    "reason": decision.get("reason"), "message": "已排队，本轮收种结束后自动执行"}
        if decision.get("should_run"):
            session.collect_requested.set()
            _runtime_update(uid, state="waiting_window", message="等待种植窗内自动穿插",
                            mode="waiting_window")
            return {"started": True, "queued": True, "mode": "waiting_window",
                    "reason": decision.get("reason"),
                    "budget_seconds": decision.get("budget_seconds"),
                    "message": "已排入自动种植等待窗，将在下次唤醒前 90 秒安全收尾"}
        reason = decision.get("reason")
        messages = {
            "near_wake": "距离自动种植唤醒不足 90 秒，已主动让出本次采集",
            "window_too_short": "距下次种植唤醒仅 90~180 秒，等待窗不足，本次不穿插",
            "waiting_window_disabled": "已关闭「允许在自动种植等待窗自动穿插」",
            "wake_unknown": "无法确定自动种植唤醒时间，请等待本轮结束",
        }
        return {"started": False, "queued": False, "reason": reason,
                "message": messages.get(str(reason), "当前不方便开始好友采集")}
    # 空闲直跑：同一设备严格互斥；真实 TaskManager 下先确认已绑定设备
    if hasattr(manager, "hdc_bin") and hasattr(manager, "data_root"):
        from .. import db as _db

        if _db.q1("SELECT id FROM devices WHERE user_id = ? AND revoked_at = 0",
                  (uid,)) is None:
            return {"started": False, "queued": False, "reason": "device_not_bound",
                    "message": "尚未绑定设备，请先在连接向导完成绑定"}
    if not try_acquire_device(uid, "direct"):
        return {"started": False, "queued": False, "reason": "device_busy",
                "message": "设备正被其它任务占用，请稍后再试"}
    stop_event = threading.Event()
    with _LOCK:
        _STOP_EVENTS[uid] = stop_event
    _runtime_update(uid, state="starting", message="正在启动采集", started_at=int(time.time()),
                    ended_at=0, mode="direct", visits=0, harvested=0, stop_reason="")
    thread = threading.Thread(target=_direct_worker, args=(manager, uid, stop_event),
                              name=f"sfa-collect-{uid}", daemon=True)
    with _LOCK:
        _THREADS[uid] = thread
    thread.start()
    return {"started": True, "queued": False, "mode": "direct", "reason": "farm_idle",
            "message": "已开始好友采集"}


def request_stop(manager: Any, user_id: int) -> dict[str, Any]:
    uid = friend_collect._require_user(user_id)
    session = manager.get(uid) if manager is not None and hasattr(manager, "get") else None
    queued = False
    if session is not None:
        try:
            if getattr(session, "collect_requested", None) is not None:
                if session.collect_requested.is_set():
                    queued = True
                session.collect_requested.clear()
            if getattr(session, "collect_cancel", None) is not None:
                session.collect_cancel.set()
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        stop = _STOP_EVENTS.get(uid)
    if stop is not None:
        stop.set()
    current = runtime_snapshot(uid)
    if current.get("state") in ("running", "starting", "waiting_window"):
        _runtime_update(uid, state="idle", message="已停止", ended_at=int(time.time()))
    return {"stopped": True, "queued_cancelled": queued}
