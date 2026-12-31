"""任务编排：每用户一条线程跑上游 `FarmRunner`，日志进环形缓冲供网页/App 拉取。

三条硬约束
----------
1. **进程隔离**：每个用户一个独立 hdc server（`OHOS_HDC_SERVER_PORT` = 基数 + user_id），
   一个用户的 hdc 挂死不会阻塞其他用户。
2. **可回收**：停止时先置 `stop` 事件，再 `device.close()` 杀掉仍在跑的子进程，
   最后 join 线程；线程内部任何异常都会被捕获并落到状态与日志里，不会泄漏。
3. **不阻塞请求线程**：所有耗时动作都在工作线程里，HTTP 侧只读写内存快照。

线程安全：`TaskManager` 用一把大锁保护 `_sessions` 的增删，`TaskSession` 内部用细锁保护日志。
"""
from __future__ import annotations

import base64
import io
import json
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import db, device_guard, storage
from .. import scheduler as scheduler_mod
from . import core
from .device import DeviceNotReady

LOG_LINES = 5000  # Gate 21G：会话本地缓冲上限放到最大可配置值，实际条数由 log_ring 按用户设置裁剪
DEFAULT_HDC_PORT_BASE = 20000
DEFAULT_ASSETS = "assets"
IDLE_TIMEOUT = 60.0
# 订单轮询间隔（等待期也会按此节拍检查订单倒计时/手动清点请求）
ORDER_POLL_SECONDS = 5.0
# 异常后自动恢复的等待时间（秒）
RECOVERY_DELAY_SECONDS = 60.0
RECOVERY_MAX_ATTEMPTS = 3
# Gate 9D：连续 3 次快速重启仍失败但隧道在线时的退避续跑秒数（随时响应手动停止）
RECOVERY_BACKOFF_SECONDS = 180.0
# Gate 9D：仅订单到期唤醒且作物剩余 > 60 秒时，跳过种地全盘巡检
ORDER_ONLY_SKIP_CROP_SECONDS = 60.0
# Gate 9D：剩余 ≤ 60 秒免关星空免熄屏，原地亮屏连做
STAY_AWAKE_SECONDS = 60.0
# Gate 17D-Hotfix：订单视图连续不可读（OrderViewUnavailable）时的短重试与强制退避
ORDER_VIEW_FIRST_RETRY_SECONDS = 20.0
ORDER_VIEW_BACKOFF_SECONDS = 300.0
# Gate 20G：蓝图引擎在本任务内连续可恢复异常达到该次数 → 临时降级经典引擎兜底（不写全局配置）
BLUEPRINT_DEGRADE_FAILURES = 3


def wake_lead_seconds(runner: Any) -> float:
    """Gate 20E：按执行引擎返回唤醒提前量（蓝图 12 秒，老引擎保持原 25 秒）。"""
    try:
        from .power import BLUEPRINT_WAKE_LEAD_SECONDS, WAKE_LEAD_SECONDS
    except Exception:  # noqa: BLE001
        BLUEPRINT_WAKE_LEAD_SECONDS, WAKE_LEAD_SECONDS = 12.0, 25.0
    try:
        mode_fn = getattr(runner, "_blueprint_engine_mode", None)
        if callable(mode_fn) and mode_fn():
            return float(BLUEPRINT_WAKE_LEAD_SECONDS)
    except Exception:  # noqa: BLE001 - 判定失败按老引擎提前量
        pass
    return float(WAKE_LEAD_SECONDS)


def build_wake_sender(device: Any, stop_event: Any, log: Callable[[str], None]):
    """Gate 20A：构造周期唤醒发送器（ScreenAwake 的 send 回调）。

    三条约束（对应现场「每 5~10 秒硬抢 hdc 把主命令拖死」）：
      1. 任务停止中绝不再发唤醒命令（含设备已 close 的窗口期）；
      2. 主命令在途（会话锁被占）或设备刚活跃（2.5 秒内成功通信）→ 直接让路，
         不阻塞、不排队、不报超时；
      3. 连续失败按 10 → 20 → 30 秒退避（最多 30 秒），成功后重置。
    返回值：None 表示本轮正常结束；正数表示下一次等待沿用该秒数。
    """
    state = {"failures": 0}

    def _wake() -> float | None:
        if stop_event.is_set():
            return None
        try:
            try_send = getattr(device, "try_wakeup_command", None)
            if callable(try_send):
                status = try_send(timeout=5)
                if status in ("busy", "recent", "stopped"):
                    return None
                state["failures"] = 0
                return None
            device.command("shell", "power-shell", "wakeup", timeout=5)
            state["failures"] = 0
            return None
        except Exception as exc:  # noqa: BLE001 - 唤醒失败退避重试，不阻断主流程
            failures = state["failures"] + 1
            state["failures"] = failures
            delay = min(30.0, 10.0 * failures)
            log(f"屏幕唤醒失败（连续第 {failures} 次），{delay:.0f} 秒后重试："
                f"{type(exc).__name__}: {str(exc)[:160]}")
            return delay

    return _wake


def canonical_cells(*groups: Any) -> list[tuple[int, int]]:
    """Gate 18A：把多组格子按 (row, col) 规范化排序去重（不改变集合语义）。"""
    merged: set[tuple[int, int]] = set()
    for group in groups:
        for item in group or ():
            try:
                merged.add((int(item[0]), int(item[1])))
            except (TypeError, ValueError, IndexError):
                continue
    return sorted(merged)


def equal_grid_clean(vision: Any, image: Any) -> bool:
    """Gate 18A：相等网格恢复仅检查遮挡面板（不依赖 go_space 单模板置信度）。"""
    try:
        frame = vision.bgr(image)
        return bool(vision.clear_garden_frame(image, frame, anchor_confirmed=True))
    except Exception:  # noqa: BLE001 - 判定失败按不干净处理，保持保守中止
        return False


def order_view_backoff_seconds(streak, crop_left=None):
    """Gate 17D-Hotfix：订单视图连续不可读时的下次检查间隔。

    · 第 1 次失败：短重试（>=15~30 秒，先尝试清理残留面板）；
    · 连续 >=2 次失败：强制退避到订单/作物成熟（绝不 <= STAY_AWAKE_SECONDS=60 秒），
      避免 4~10 秒反复重试导致「保持亮屏原地等待」永久亮屏死循环。
    """
    streak = int(streak or 0)
    if streak <= 1:
        return max(ORDER_VIEW_FIRST_RETRY_SECONDS, ORDER_POLL_SECONDS)
    # Gate 21M：连续 >=3 次且地块未到期时拉长退避阶梯 300 → 600 → 900 秒（不超过作物成熟唤醒）
    if streak <= 2:
        delay = ORDER_VIEW_BACKOFF_SECONDS
    elif streak == 3:
        delay = min(900.0, ORDER_VIEW_BACKOFF_SECONDS * 2.0)
    else:
        delay = min(900.0, ORDER_VIEW_BACKOFF_SECONDS * 3.0)
    if crop_left is not None:
        try:
            crop_left = float(crop_left)
        except (TypeError, ValueError):
            crop_left = None
    if crop_left is not None and crop_left > STAY_AWAKE_SECONDS:
        # 与下次作物成熟唤醒对齐取较小值，但绝不落入 <=60 秒免熄屏区间
        delay = max(STAY_AWAKE_SECONDS + 1.0, min(delay, crop_left))
    return delay


def recompute_unified_wait(runner, orders, fallback_delay, *, now=None,
                           use_observed=True):
    """Gate 21M：订单巡检更新台账后立即重算统一唤醒（地块孪生 + 订单孪生取最早）。

    · 忽略过期/占位的 observed_maturity_at（<= now），修复巡检刚结束却因旧值 <=0
      立刻多跑一轮无效进园/视角复位；
    · `use_observed=False` 用于常规轮末（以 farm.runner_next_check_seconds 给出的
      fallback_delay 作为地块侧唤醒，避免与测试/占位注入冲突；若 observed 已过期
      且 fallback_delay 仅剩 <=5 秒，视为占位旧值忽略，交给订单唤醒）；
    · 订单侧优先读取刷新后的 `_twin_wake_wall`，否则读 `next_deadline_in`/未来 due；
    · 两者都没有有效未来时刻时回落到 fallback_delay（crop）。
    返回 (等待秒数, 原因 crop|order)。
    """
    from ..farm_core import twin_scheduler

    now_ts = float(time.time() if now is None else now)
    plot_wake = None
    observed = getattr(runner, "observed_maturity_at", None)
    if use_observed:
        if observed is not None:
            try:
                value = float(observed)
                if value > now_ts + 0.5:
                    plot_wake = value
            except (TypeError, ValueError):
                plot_wake = None
    else:
        stale = False
        if observed is not None:
            try:
                stale = float(observed) <= now_ts + 0.5
            except (TypeError, ValueError):
                stale = False
        fallback = max(0.0, float(fallback_delay or 0.0))
        if not (stale and fallback <= 5.0):
            plot_wake = now_ts + fallback
    order_wake = None
    if orders is not None:
        twin = getattr(orders, "_twin_wake_wall", None)
        if twin is not None:
            try:
                value = float(twin)
                if value > now_ts + 0.5:
                    order_wake = value
            except (TypeError, ValueError):
                order_wake = None
        else:
            reader = getattr(orders, "next_deadline_in", None)
            left = None
            if callable(reader):
                try:
                    left = reader()
                except Exception:  # noqa: BLE001
                    left = None
            if left is None:
                due = getattr(orders, "due", 0.0) or 0.0
                try:
                    # 仅采用仍位于未来的 due；已被消费的过去 due（旧占位）直接忽略
                    if float(due) > time.monotonic():
                        left = max(0.0, float(due) - time.monotonic())
                except (TypeError, ValueError):
                    left = None
            if left is not None:
                order_wake = now_ts + max(0.0, float(left))
    wake, reason = twin_scheduler.unified_wakeup_at(plot_wake, order_wake, now=now_ts)
    if wake is None:
        return max(0.0, float(fallback_delay or 0.0)), "crop"
    # unified_wakeup_at 返回整数秒时间戳；这里用选中的原始候选保留亚秒级等待精度
    if reason == "order" and order_wake is not None:
        chosen = max(now_ts, float(order_wake))
    elif plot_wake is not None:
        chosen = max(now_ts, float(plot_wake))
    else:
        chosen = max(now_ts, float(wake))
    wait = max(0.0, chosen - now_ts)
    return wait, ("order" if reason == "order" else "crop")


def order_only_skip_decision(user_id, observed_maturity_at=None, *, now=None,
                             threshold=None):
    """Gate 21N：仅订单到期快路径是否允许跳过地块巡检（返回 allowed, 剩余/唤醒秒, 来源）。

    · observed_maturity_at 明确且剩余 >60 秒 → 允许跳过（旧行为）；
    · observed_maturity_at 为空/异常（异常重启星空后常见）→ 严禁当作 >60 秒跳过：
      回读 digital_twin 地块台账，若存在到期 / 空地 / unknown / 待同步 / 无成熟时间格，
      或台账最近唤醒 ≤60 秒 → 不允许跳过，正常执行地块巡检与两级自愈；
    · 台账不可读或无记录 → 保守按不允许跳过处理（宁可巡检一轮，绝不误睡）。
    """
    limit = float(ORDER_ONLY_SKIP_CROP_SECONDS if threshold is None else threshold)
    now_ts = float(time.time() if now is None else now)
    left = None
    if observed_maturity_at is not None:
        try:
            left = max(0.0, float(observed_maturity_at) - now_ts)
        except (TypeError, ValueError):
            left = None
    if left is not None:
        if left > limit:
            return True, left, "observed"
        return False, left, "observed_within"
    try:
        from ..services import digital_twin
        ledger = digital_twin.plot_ledger_wake_state(user_id, now=now_ts)
    except Exception as exc:  # noqa: BLE001 - 台账不可读按必须巡检处理
        return False, None, f"ledger_error:{type(exc).__name__}"
    reason = str(ledger.get("reason") or "")
    if ledger.get("needs_patrol"):
        return False, None, f"ledger_{reason or 'patrol'}"
    next_wake = ledger.get("next_wake_at")
    if next_wake is None:
        return False, None, "ledger_unknown"
    try:
        remain = max(0.0, float(next_wake) - now_ts)
    except (TypeError, ValueError):
        return False, None, "ledger_invalid"
    if remain > limit:
        return True, remain, "ledger_growing"
    return False, remain, f"ledger_within_{reason or 'growing'}"


def postpone_orders_due(orders, delay, *, now=None):
    """Gate 17D-Hotfix：把订单下一次检查推后 delay 秒，并同步推移已有 deadlines。"""
    if orders is None:
        return None
    current = time.monotonic() if now is None else float(now)
    target = current + max(0.0, float(delay or 0.0))
    try:
        orders.due = target
        # Gate 21B：显式延后后清除孪生时钟绝对唤醒点，避免 next_deadline_in 仍读旧值
        orders._twin_wake_wall = None
        deadlines = [float(item) for item in (getattr(orders, "order_deadlines", None) or [])
                     if float(item) > current]
        if deadlines:
            orders.order_deadlines = sorted({max(item, target) for item in deadlines})
    except Exception:  # noqa: BLE001 - 订单对象异常不影响主流程
        pass
    return target
# 星空元服务默认包名：异常退出清理在早期失败（尚未加载 farm）时兜底使用
DEFAULT_STAR_BUNDLE = "com.atomicservice.6917586830203553346"
# 动态配置读取的 TTL（秒）：live_setting / 关星空开关 每次重读配置中心，避免高频查库
SETTINGS_TTL_SECONDS = 2.0
# 日志展示用东八区：容器默认 UTC，直接 strftime 会慢 8 小时
SHANGHAI_OFFSET_SECONDS = 8 * 3600

# Gate 8F：待确认批次记录（上游 farm_pending.json）与「任务已结束」伴随标记。
# 任务线程退出时若仍有 pending，写伴随标记；下一次用户主动启动新任务时据此清理，
# 避免已停止历史任务的残留记录永久锁死新任务（FarmBatchConflict）。
PENDING_FILE_NAME = "farm_pending.json"
PENDING_ENDED_MARKER = "farm_pending_ended.json"


def _pending_window_seconds(minutes: Any) -> float:
    """pending 安全窗口：至少 10 分钟，且不超过 2 个作物周期。"""
    try:
        cycle = float(minutes) * 60.0
    except (TypeError, ValueError):
        cycle = 0.0
    return max(600.0, cycle * 2.0)


def resume_equal_daily_grid(runner: Any, vision: Any, image: Any,
                            old_set: set[tuple[int, int]],
                            log: Callable[[str], None]) -> Any:
    """Gate 17B（P0-3）：本次检出集合与今日记录**完全一致**时直接沿用今日记录。

    上游 detect_daily_grid 只比较列表顺序，集合相同但顺序不同时会误判「不一致」；
    旧实现为此落盘后 `force=True` 再跑一遍全量检测（多帧截图 + 土面证据复核），
    纯属重复劳动。这里直接按今日记录落盘并同步执行网格 `vision.grid`，
    与 main「落盘后 vision.grid = detected」的语义保持一致，不再触发二次全量检测。
    子集（被作物遮挡）分支仍保留原 force 重检路径，行为不变。
    """
    log(f"本次检出与今日记录集合一致（{len(old_set)} 格），仅顺序不同，按今日记录继续。")
    plots = sorted(old_set)
    saved = runner.save_detected_grid(image, plots)
    if isinstance(saved, list | tuple) and saved:
        vision.grid = [tuple(p) for p in saved]
    else:
        vision.grid = [tuple(p) for p in plots]
    return image


def seed_search_message(crop_name: str, source: str) -> str:
    """Gate 18D-Hotfix：进入作物栏查找前的明确日志（杜绝暗箱错找）。"""
    return (f"正在作物栏查找目标作物：{str(crop_name or '').strip() or '(未设置)'}"
            f"（来源：{str(source or '').strip() or 'none'}）")


def cleanup_stale_pending(data_dir: str | Path, crop_name: str, minutes: Any,
                          log: Callable[[str], None]) -> bool:
    """新任务启动阶段清理过期/跨会话/作物不一致的残留 pending。

    保留同设备同作物、安全窗口内且无「已结束」标记的 pending，
    继续交给上游 resume_pending 做保守核对（不重放旧批次）。
    """
    root = Path(data_dir)
    pending_path = root / PENDING_FILE_NAME
    marker_path = root / PENDING_ENDED_MARKER
    if not pending_path.exists():
        if marker_path.exists():
            try:
                marker_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False
    reason = ""
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        if not isinstance(pending, dict):
            reason = "记录格式异常"
        elif marker_path.exists():
            reason = "来自已停止的历史任务"
        else:
            recorded_crop = str(pending.get("crop") or "")
            if crop_name and recorded_crop and recorded_crop != crop_name:
                reason = f"作物名称不一致（记录 {recorded_crop}，本次 {crop_name}）"
            else:
                try:
                    started = float(pending.get("started_at"))
                except (TypeError, ValueError):
                    started = 0.0
                window = _pending_window_seconds(minutes)
                if started <= 0 or time.time() - started > window:
                    reason = f"记录已超过安全窗口（{int(window)} 秒）"
    except (OSError, ValueError, TypeError) as exc:
        reason = f"记录无法解析（{type(exc).__name__}）"
    if not reason:
        return False
    for path in (pending_path, marker_path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    log(f"已清理上次中断遗留的待确认批次记录（{reason}），按当前画面重新开始。")
    return True


def _shanghai_hms(stamp: int) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(int(stamp) + SHANGHAI_OFFSET_SECONDS))


class ServerBusy(RuntimeError):
    """并发任务数已达上限。"""


class TaskRejected(RuntimeError):
    """参数不合法或前置条件不满足。"""


@dataclass
class TaskSession:
    user_id: int
    data_dir: Path
    status: str = "starting"
    message: str = "正在连接设备"
    # 真实执行阶段（来自 main 分支 PHASE_LABELS），供双端实时展示
    phase: str = "idle"
    error: str = ""
    started_at: float = field(default_factory=time.time)
    ended_at: float = 0.0
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    device: Any = None
    runner: Any = None            # 真实 FarmRunner，detect 接口直接调用它
    order_state: str = ""         # 花园订单最近一次状态文案
    # Gate 10A：绝对唤醒时间戳（epoch 秒，0=当前无等待），供前端每秒倒计时
    wake_at: int = 0
    order_count_requested: threading.Event = field(default_factory=threading.Event)
    # Gate 22A：好友采集等待窗穿插请求 / 取消（复用单设备互斥，同一线程执行不并发）
    collect_requested: threading.Event = field(default_factory=threading.Event)
    collect_cancel: threading.Event = field(default_factory=threading.Event)
    _logs: deque = field(default_factory=lambda: deque(maxlen=LOG_LINES))
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _seq: int = 0

    def log(self, text: str) -> None:
        with self._lock:
            self._seq += 1
            self._logs.append((self._seq, int(time.time()), str(text)[:2000]))

    def snapshot(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "status": self.status,
            "message": self.message,
            "phase": self.phase,
            "error": self.error,
            "order_state": self.order_state,
            "started_at": int(self.started_at),
            "ended_at": int(self.ended_at),
            "wake_at": int(self.wake_at or 0),
            "running": self.status in {"starting", "running", "stopping"},
        }

    def tail(self, cursor: int = 0, limit: int = 200) -> dict[str, Any]:
        with self._lock:
            # 同时给 at 与 ts：App 端模型字段是 ts，Web 端用 at。
            # 之前只给 at，App 读 item.ts 恒为 0 → new Date(0) → 全部显示 08:00:00。
            # time 为东八区 HH:MM:SS，供旧客户端/日志排查直接展示。
            lines = [{"seq": seq, "at": at, "ts": at, "time": _shanghai_hms(at),
                      "text": text}
                     for seq, at, text in self._logs if seq > cursor][-limit:]
            return {"lines": lines, "cursor": self._seq}


def _cloud_vlm_ready() -> bool:
    """Gate 9A：系统设置中云端视觉模型是否已启用且配置完整（异常一律视为未启用）。"""
    try:
        from .. import system_settings
        return system_settings.cloud_model_endpoint() is not None
    except Exception:  # noqa: BLE001 - 读取系统设置失败不影响任务
        return False


def _cloud_vlm_assist_enabled(options: dict[str, Any] | None) -> bool:
    """Gate 23A-fix：游戏业务运行时强制关闭云端视觉模型辅助。

    兼容老库 ``cloud_vlm_assist=True``：无论 options 历史值为何，游戏业务链路
    100% 不调用任何云端 VLM；系统设置中的主/备模型仅服务聊天机器人与敏感词审核。
    """
    return False


# Gate 18B：云端 VLM 底板自愈（新装扮 / 改版触发 GardenCalibrationRequired 时的自动兜底）
BOARD_HEAL_COOLDOWN_SECONDS = 1800.0
BOARD_HEAL_LIMIT = 2


def auto_heal_board(session: Any, runner: Any, device: Any, options: dict[str, Any]) -> bool:
    """尝试用云端视觉模型自动完成底板校准（单一候选 + 双帧复核 + 冷却上限）。

    返回 True 表示已落盘新的地块位置，调用方应直接继续本轮；任何不确定一律 False，
    仍按原路径把 GardenCalibrationRequired 交给用户处理（不降低安全性）。
    """
    if not (_cloud_vlm_ready() and _cloud_vlm_assist_enabled(options)):
        session.log("已触发布局校准，但云端视觉模型未就绪，跳过自动底板自愈，等待人工「重新检测地块」。")
        return False
    state = getattr(session, "_board_heal", None) or {}
    now = time.monotonic()
    last_at = float(state.get("at") or 0.0)
    count = int(state.get("count") or 0)
    # last_at=0 表示尚未尝试过：不能把「新主机的 uptime」误当冷却剩余时间
    if last_at > 0.0 and now - last_at < BOARD_HEAL_COOLDOWN_SECONDS:
        session.log(f"自动底板自愈冷却中（{int(BOARD_HEAL_COOLDOWN_SECONDS - (now - last_at))} 秒后可再试），"
                    "本次不重复调用云端视觉模型。")
        return False
    if count >= BOARD_HEAL_LIMIT:
        session.log(f"自动底板自愈本轮已达 {BOARD_HEAL_LIMIT} 次上限，停止自动尝试，等待人工处理。")
        return False
    session._board_heal = {"at": now, "count": count + 1}
    try:
        image = device.screenshot("board_heal")
    except Exception as exc:  # noqa: BLE001 - 截图失败直接放弃自愈
        session.log(f"自动底板自愈截图失败：{type(exc).__name__}: {exc}")
        return False
    captured: dict[str, Any] = {}

    def confirm(previews: Any) -> int | None:
        items = list(previews or [])
        if len(items) != 1:
            session.log(f"自动底板自愈：模型给出 {len(items)} 组候选网格，无法无歧义确认，交回人工。")
            return None
        captured["preview"] = items[0]
        return 0

    try:
        healed = runner.calibrate_decorated_board(image, True, confirm)
    except Exception as exc:  # noqa: BLE001 - 自愈失败不影响原有报错路径
        session.log(f"自动底板自愈未成功（已交回人工）：{type(exc).__name__}: {exc}")
        return False
    if not healed:
        session.log("自动底板自愈未获得确认结果，已交回人工处理。")
        return False
    session.log("云端视觉模型底板提案已通过几何与双帧复核，已自动落盘新的地块位置。")
    preview = captured.get("preview")
    if preview is not None:
        try:
            from ..services import sample_registry

            if not sample_registry.get_policy().get("sample_auto_collect_enabled", True):
                session.log("自动采集策略已关闭（sample_auto_collect_enabled=false），跳过底板候选登记。")
            else:
                buffer = io.BytesIO()
                preview.save(buffer, format="PNG")
                payload = base64.b64encode(buffer.getvalue()).decode("ascii")
                record = sample_registry.register_auto_candidate(
                    category="board", name="garden_board", image_base64=payload, source="vlm",
                    user_id=session.user_id,
                    device_fingerprint=str(getattr(device, "verified_fingerprint", "") or ""),
                    screen_size=f"{image.width}x{image.height}", threshold=None, roi=[0, 0, 1, 1],
                    params={"path": "board_auto_heal"}, ref_width=image.width,
                    ref_height=image.height,
                    note="云端 VLM 底板自愈（新装扮 / 改版触发），已通过双帧复核")
                session.log(f"底板样本已登记为待审候选（id={record['id']}），可在「样本与识别」中转正或驳回。")
        except Exception as exc:  # noqa: BLE001 - 样本登记失败不影响已完成的校准
            session.log(f"底板候选样本登记失败（忽略）：{type(exc).__name__}: {exc}")
    return True



class TaskManager:
    def __init__(self, *, max_tasks: int = 0, hdc_bin: str = "", ocr_bin: str = "",
                 data_root: Path, assets: str = DEFAULT_ASSETS,
                 hdc_port_base: int = DEFAULT_HDC_PORT_BASE,
                 on_event: Callable[[int, str], None] | None = None,
                 scheduler: Any = None):
        # Gate 7D：0 = 自动（并发上限由动态水位调度器按 CPU/内存实时决定）
        self.max_tasks = max(0, int(max_tasks or 0))
        self._scheduler = scheduler
        self.hdc_bin = hdc_bin
        self.ocr_bin = ocr_bin
        self.data_root = Path(data_root)
        self.assets = assets
        self.hdc_port_base = hdc_port_base
        self.on_event = on_event
        self._sessions: dict[int, TaskSession] = {}
        # 无任务会话时的系统日志通道（远程升级等）：保证 /app/logs 始终能看到
        # 升级全过程，而不是只在有种植任务时才落日志。
        self._aux: dict[int, TaskSession] = {}
        self._lock = threading.RLock()

    @property
    def sched(self) -> Any:
        """动态水位并发调度器（测试可注入自定义实例）。"""
        return self._scheduler if self._scheduler is not None else scheduler_mod.get_scheduler()

    # ------------------------------------------------------------------ 查询
    def get(self, user_id: int) -> TaskSession | None:
        with self._lock:
            return self._sessions.get(user_id)

    def status(self, user_id: int) -> dict[str, Any]:
        session = self.get(user_id)
        if session is None:
            return {"status": "idle", "message": "", "error": "", "running": False,
                    "started_at": 0, "ended_at": 0, "wake_at": 0, "user_id": user_id}
        return session.snapshot()

    def logs(self, user_id: int, cursor: int = 0, limit: int = 200) -> dict[str, Any]:
        session = self.get(user_id)
        if session is not None:
            return session.tail(cursor, limit)
        with self._lock:
            aux = self._aux.get(user_id)
        if aux is not None:
            return aux.tail(cursor, limit)
        return {"lines": [], "cursor": 0}

    def aux_logger(self, user_id: int) -> TaskSession:
        """无任务会话时也能落日志的通道（远程升级等系统动作共用）。"""
        with self._lock:
            aux = self._aux.get(user_id)
            if aux is None:
                aux = TaskSession(user_id=user_id, data_dir=self.data_root / str(user_id),
                                  status="idle", message="")
                self._aux[user_id] = aux
            return aux

    def detect_garden(self, user_id: int) -> dict[str, Any]:
        """真机截图 + 真实 FarmVision 识别，返回可核对的结构。

        这是「零假实现」的验证点：数字来自 OpenCV 模板匹配，
        不是任何编造的占位值。
        """
        session = self.get(user_id)
        if session is None or session.runner is None:
            raise TaskRejected("请先启动种植任务，识别需要活动会话")
        runner = session.runner
        image = runner.device.screenshot("farm_detect")
        report: dict[str, Any] = {
            "image_size": list(image.size),
            "device": getattr(runner.device, "device", ""),
            "screen_size": list(getattr(runner.device, "screen_size", ()) or ()),
        }
        try:
            layout = runner.device.window_layout()
            roots = [
                node for node in runner.device.layout_nodes(layout)
                if str((node.get("attributes") or {}).get("focused", "")).lower() == "true"
                and (node.get("attributes") or {}).get("bundleName")
            ]
            report["foreground"] = sorted({
                str((n.get("attributes") or {})["bundleName"]) for n in roots
            })
        except Exception as exc:  # noqa: BLE001 - 识别失败要如实回报
            report["foreground_error"] = f"{type(exc).__name__}: {exc}"
        # 真实识别：调用 main 分支 FarmVision.ground_match（不是自造方法）
        try:
            import cv2
            import numpy as np
            frame = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
            match = runner.vision.ground_match(frame, force=True)
            report["garden"] = self._describe_match(match)
        except Exception as exc:  # noqa: BLE001
            report["garden"] = {"found": False, "error": f"{type(exc).__name__}: {exc}"}
        return report

    @staticmethod
    def _describe_match(match: Any) -> dict[str, Any]:
        """把 ground_match 的返回值转成可 JSON 化的结构。"""
        if match is None:
            return {"found": False}
        if isinstance(match, dict):
            return {"found": True, **{k: v for k, v in match.items()
                                      if isinstance(v, int | float | str | bool)}}
        if isinstance(match, list | tuple):
            return {"found": True, "value": [str(x)[:60] for x in match[:8]]}
        return {"found": True, "value": str(match)[:120]}

    def capacity(self) -> dict[str, int]:
        """动态并发容量：max 反映当前水位下的目标并发上限（Gate 7D）。"""
        sched = self.sched
        try:
            target = int(sched.target_parallel())
        except Exception:  # noqa: BLE001
            target = 4
        if self.max_tasks > 0:
            target = min(target, self.max_tasks)
        target = max(1, target)
        with self._lock:
            running = sum(1 for s in self._sessions.values() if s.snapshot()["running"])
        try:
            active = int(sched.occupancy())
        except Exception:  # noqa: BLE001
            active = 0
        return {"max": target, "running": running, "left": max(0, target - active)}

    # ------------------------------------------------------------------ 控制
    def start(self, user_id: int, options: dict[str, Any]) -> TaskSession:
        with self._lock:
            current = self._sessions.get(user_id)
            if current is not None and current.snapshot()["running"]:
                return current
            running = sum(1 for s in self._sessions.values() if s.snapshot()["running"])
            # Gate 7D：总任务数硬上限（默认 512 仅作安全阀）；真正控制手机并发的
            # 动态槽位在任务线程里通过 scheduler.acquire 排队获取，不在此处拒绝。
            hard_cap = self.max_tasks if self.max_tasks > 0 else 512
            if running >= hard_cap:
                raise ServerBusy(f"同时最多 {hard_cap} 个任务在跑（当前 {running} 个），请稍后再试")

            data_dir = self.data_root / str(user_id)
            data_dir.mkdir(parents=True, exist_ok=True)
            session = TaskSession(user_id=user_id, data_dir=data_dir)
            self._sessions[user_id] = session
            session.thread = threading.Thread(
                target=self._run, args=(session, dict(options)),
                name=f"sfa-task-{user_id}", daemon=True,
            )
            session.thread.start()
        # Gate 13A：任务在线时长持久化 —— 任务启动记会话起点（累计时长跨容器重启不丢失）
        try:
            from .. import task_duration

            task_duration.observe(user_id, True)
        except Exception:  # noqa: BLE001 - 时长统计失败绝不影响任务启动
            pass
        self._emit(user_id, "task.started")
        return session

    def request_order_count(self, user_id: int) -> bool:
        """请求在正在运行的任务里手动清点一次花园订单（不提交）。"""
        session = self.get(user_id)
        if session is None or not session.snapshot()["running"]:
            return False
        session.order_count_requested.set()
        return True

    def request_friend_collect(self, user_id: int) -> dict[str, Any]:
        """Gate 22A：开始好友采集（自动判定空闲直跑 / 种植等待窗排队穿插）。"""
        from ..services import friend_collect_runner

        return friend_collect_runner.request_start(self, user_id)

    def stop_friend_collect(self, user_id: int) -> dict[str, Any]:
        """Gate 22A：优雅停止好友采集（取消排队请求并置取消事件）。"""
        from ..services import friend_collect_runner

        return friend_collect_runner.request_stop(self, user_id)

    def log_collect(self, user_id: int, text: str) -> None:
        session = self.get(user_id)
        if session is not None:
            session.log(text)
        else:
            self.aux_logger(user_id).log(text)

    def stop(self, user_id: int, *, wait: float = 15.0) -> dict[str, Any]:
        session = self.get(user_id)
        if session is None or not session.snapshot()["running"]:
            return {"stopped": False, "reason": "没有正在运行的任务"}
        session.status = "stopping"
        session.message = "正在停止"
        session.stop.set()
        if session.device is not None:
            try:
                session.device.close()
            except Exception:  # noqa: BLE001 - 清理阶段不允许再抛
                pass
        thread = session.thread
        if thread is not None:
            thread.join(timeout=wait)
        if thread is not None and thread.is_alive():
            session.log("工作线程在超时后仍未退出，已标记为 stopping，请稍后重试")
            return {"stopped": False, "reason": "停止超时，稍后再试"}
        # Gate 13A：任务停止做最终结算（累计时长入库）
        try:
            from .. import task_duration

            task_duration.observe(user_id, False)
        except Exception:  # noqa: BLE001
            pass
        self._emit(user_id, "task.stopped")
        return {"stopped": True}

    # ------------------------------------------------------------------ 工作线程
    def _run(self, session: TaskSession, options: dict[str, Any]) -> None:
        started = time.time()
        # Gate 7D 轻量清理：任务启动时低频清扫过期诊断图 / 残留临时目录 / 长期离线帧
        try:
            storage.cleanup_all(self.data_root)
        except Exception:  # noqa: BLE001 - 清理失败不影响任务
            pass
        # 关键：以配置中心为唯一真相源。
        # options 里只透传运行期指令（address / seed_template），其余键全部由
        # _farm_options() 从配置中心读出来；旧 store.run_options 不再携带任何业务参数，
        # 避免 600ms / 旧作物名之类的历史默认值覆盖用户刚保存的配置。
        runtime_only = {k: v for k, v in options.items()
                        if k in ("address", "seed_template")}
        config_options = self._farm_options(session.user_id)
        options = {**config_options, **runtime_only}
        # Gate 23A-fix：任务启动参数强制 cloud_vlm_assist=False（兼容老库历史 True）
        options["cloud_vlm_assist"] = False
        session.log(f"任务启动，参数：{options}")
        if options.get("seed_template_warning"):
            session.log(str(options["seed_template_warning"]))
        # Gate 18D-Hotfix：打开作物栏前明确打一条「查什么作物 + 模板来源」，与页面徽章同一真相源
        session.log(seed_search_message(
            str(options.get("crop_name", "") or ""),
            str(options.get("seed_template_source", "") or ""),
        ))
        # Gate 8F：清理上次中断/已结束历史任务遗留的过期 pending，避免 FarmBatchConflict 永久锁死。
        try:
            cleanup_stale_pending(
                session.data_dir,
                str(options.get("crop_name", "") or ""),
                options.get("minutes", 0),
                session.log,
            )
        except Exception as exc:  # noqa: BLE001 - 清理失败不阻断启动
            session.log(f"清理过期待确认批次记录失败（忽略）：{type(exc).__name__}: {exc}")
        awake = None
        awake_key = None
        star_bundle: str = ""
        power: Any = None
        close_star_enabled: Callable[[], bool] | None = None
        # Gate 22A-fix：仅在 device.connect() 真正成功后才置 True；建连失败后的
        # finally 清理必须跳过关星/熄屏，杜绝底层命令触发「检测到连接失效，自动重连」。
        connected = False
        try:
            farm = core.load("farm")
            device_module = self._device_module()
            # address 必须指向该设备隧道的本地端口（frp 映射），
            # 否则 Device 会用独立 hdc server 去 list targets，必然 Connect failed。
            address = options.get("address") or self._tunnel_address(session.user_id)
            session.log(f"隧道地址：{address or '(未配置)'}")
            device = device_module.Device(
                self.hdc_bin, self.ocr_bin,
                address=address,
                data_dir=session.data_dir,
                log=session.log,
                user_id=session.user_id,
                # 走隧道时不能隔离 hdc server：隧道端口由外部 hdc server 建立，
                # 若这里再起独立 server（OHOS_HDC_SERVER_PORT），两边不共享连接表，
                # 必然报 "Connect server failed"。
                env=({} if address else
                     {"OHOS_HDC_SERVER_PORT": str(self.hdc_port_base + session.user_id)}),
                stop=session.stop,
            )
            session.device = device
            session.message = "正在连接设备"
            device.connect()
            connected = True
            # Gate 22A-fix：真实建连成功 → 立即清零该用户对账器异步失败退避
            try:
                from .. import reconciler

                reconciler.record_connect_success(session.user_id)
            except Exception:  # noqa: BLE001 - 退避回写失败不影响任务
                pass

            from .farm_bridge import make_runner_class
            RunnerClass = make_runner_class()
            # 动态设置源：live_setting() 与「等待时关闭星空」都走这里，
            # 每次从配置中心重读（2 秒 TTL 缓存），改配置后下一轮/下一次等待即生效，
            # 不再被启动时的 options 快照钉死。
            settings_cache: dict[str, Any] = {"at": time.monotonic(), "value": options}

            def dynamic_settings() -> dict[str, Any]:
                now = time.monotonic()
                if now - settings_cache["at"] < SETTINGS_TTL_SECONDS:
                    return settings_cache["value"]
                settings_cache["at"] = now
                try:
                    fresh = self._farm_options(session.user_id)
                except Exception:  # noqa: BLE001 - 读取失败沿用上次快照
                    return settings_cache["value"]
                if isinstance(fresh, dict) and "_config_error" not in fresh:
                    merged = dict(options)
                    merged.update(fresh)
                    settings_cache["value"] = merged
                return settings_cache["value"]

            # Gate 9A：管理员启用云端视觉 API 后，自动开启作物栏模型补定位（每轮至多一次，
            # 仍完整保留结构复核 + 新帧复核 +「未采纳不得增加补救」护栏）。
            # Gate 9C：再受运行选项「云端视觉模型辅助定位」（cloud_vlm_assist）门控。
            vlm_ready = _cloud_vlm_ready() and _cloud_vlm_assist_enabled(options)
            runner = RunnerClass(
                device,
                Path(self.assets),
                session.data_dir,
                options.get("crop_name", ""),
                int(options.get("minutes", 0)),
                options.get("seed_template", ""),
                session.stop,
                session.log,
                click_interval=max(.05, min(3, int(options.get("click_interval_ms", 600)) / 1000)),
                auto_open=bool(options.get("auto_open", True)),
                device_batch=bool(options.get("device_batch", True)),
                # 好友采集（P2）不在本轮保留范围，固定关闭
                friend_harvest=False,
                friend_interval_ms=100,
                settings_provider=dynamic_settings,
                slow_mode=bool(options.get("slow_mode", False)),
                # Gate 8F：4.3 KB 线性网格分类器默认开启（满作物遮挡补识别）
                grid_model_beta=bool(options.get("grid_model_beta", True)),
                # Gate 9A：云端 VLM 启用且已配置有效 Key 时自动开启作物栏补定位
                local_seedbar_model=bool(options.get("local_seedbar_model", False)) or vlm_ready,
                # v0.2.55 的 FarmRunner 已移除 resume_current_garden 参数；
                # 「按当前花园状态继续」改由上游的 pending 记录机制自动完成。
                seedbar_scroll_speed=int(options.get("seedbar_scroll_speed", 600)),
                # Gate 18B：L3 自动采集的候选样本归属到当前用户（影子目录 candidates/）
                owner_user_id=session.user_id,
            )
            session.runner = runner          # 供 /api/v1/farm/detect 复用真实识别

            # Gate 9B：运行中途热切换作物 —— 每轮开始/空地播种前读最新配置并挂起切换
            def _crop_refresh_hook(*, before_sow: bool = False) -> None:
                fresh = self._farm_options(session.user_id)
                if not isinstance(fresh, dict) or "_config_error" in fresh:
                    return
                warning = str(fresh.get("seed_template_warning") or "")
                if warning and warning != getattr(runner, "_sample_warning_logged", ""):
                    runner._sample_warning_logged = warning
                    session.log(warning)
                crop_name = str(fresh.get("crop_name") or "").strip()
                if not crop_name:
                    return
                farm_cfg = fresh.get("_farm_config") or {}
                minutes = int(fresh.get("minutes") or 0)
                if minutes <= 0:
                    # 未填成熟时间时沿用当前值，避免把倒计时解析的周期清零
                    minutes = int(getattr(runner, "minutes", 0) or 0)
                args = {
                    "crop_name": crop_name,
                    "minutes": minutes,
                    "seed_template": str(fresh.get("seed_template") or ""),
                    "custom_name": str(farm_cfg.get("custom_name") or ""),
                }
                # Gate 20H：有热加载应用器时立即刷新（不再等空地播种）；旧假对象回退 stage
                applier = getattr(runner, "apply_live_crop_config", None)
                if callable(applier):
                    applier(**args)
                else:
                    runner.stage_crop_switch(**args)

            runner._crop_refresh_hook = _crop_refresh_hook

            # 接入上游 v0.2.54 的作物栏位置缓存（tray_has_icon_row 要用）。
            # 注意：**不能**注入 outfit_positions_provider —— 上游
            # confirmed_outfit_layout 在 provider 非 None 且没有
            # farm_outfit_profiles 档案时会直接返回 None，
            # 反而让我们已有的 confirmed_board 兼容路径失效（实测确认）。
            try:
                runner.vision.seedbar_positions = device.page_positions("farm_seedbar")
            except Exception as exc:  # noqa: BLE001 - 注入失败不阻断主链路
                session.log(f"作物栏位置注入跳过：{type(exc).__name__}: {exc}")

            # 网格定位护栏：已校准设备跳过模板匹配，解除满作物遮挡死锁。
            # 未校准设备完全走 main 原逻辑。
            try:
                from . import grid_guard
                if grid_guard.apply(runner, getattr(device, "page_positions", lambda _p: None)("farm"),
                                    session.log):
                    # detect_grid 在已校准设备上带 allow_uncertain=True，
                    # 让土面被盖的地块进入 uncertain 而非抛异常。
                    vision = runner.vision
                    raw_detect = vision.detect_grid

                    # 地块锚点：独立于单次检测的「已解锁格子」基准。
                    # Gate 17D：每轮严格检测（allow_uncertain=False，进园首帧权威检测）允许
                    # 按「紧邻锚点 + 严格土壤证据」动态扩增（16 → 20 → 24），不再固化旧数量；
                    # 宽松检测（allow_uncertain=True）仍只收窄、绝不借助 uncertain 扩增。
                    from . import grid_anchor
                    anchor_tracker = grid_anchor.AnchorTracker(session.data_dir, session.log)

                    def soil_probe_for(image):
                        """Gate 18C-Hotfix：锚点扩增/收缩的严格土面复核（拒绝绿色草皮与非土区）。"""
                        try:
                            import cv2 as _cv2
                            frame = vision.bgr(image)
                            layout = vision.board_layout(image)
                        except Exception:  # noqa: BLE001 - 取图/定位失败时不做土壤判定
                            return None
                        cache: dict[tuple[int, int], bool] = {}

                        def check(cell):
                            key = (int(cell[0]), int(cell[1]))
                            if key in cache:
                                return cache[key]
                            ok = False
                            try:
                                x, y = layout.point(*key)
                                x, y = int(round(x)), int(round(y))
                                patch = frame[max(0, y - 18):y + 18, max(0, x - 25):x + 25]
                                if patch.size and patch.shape[2] >= 3:
                                    hsv = _cv2.cvtColor(patch, _cv2.COLOR_BGR2HSV)
                                    hue, sat, val = _cv2.split(hsv)
                                    green = ((hue >= 35) & (hue <= 95)
                                             & (sat > 60) & (val > 40)).mean()
                                    soil = ((hue >= 5) & (hue <= 32)
                                            & (sat >= 50) & (val >= 30)).mean()
                                    ok = bool(green < 0.20 and soil >= 0.35)
                            except Exception:  # noqa: BLE001
                                ok = False
                            cache[key] = ok
                            return ok

                        return check

                    def detect_with_uncertain(image, allow_uncertain=False, **kw):
                        # 先让 main 原生 detect_grid 在完整 6×4=24 候选格上做检测，
                        # 再由锚点跟踪器对齐：锚点内保留 strict + uncertain，
                        # 新解锁格只接受严格土壤证据（明确为空土/已种土）且紧邻已有锚点。
                        result = raw_detect(image, allow_uncertain=True, **kw)
                        positions, uncertain = result
                        native_out = bool(getattr(vision, "_native_position_out", False))
                        try:
                            vision._native_position_out = False
                        except Exception:  # noqa: BLE001
                            pass
                        if (not allow_uncertain and grid_guard.needs_cold_start_resettle(
                                len(positions), len(uncertain), native_out=native_out)):
                            try:
                                vision._cold_start_retake = True
                            except Exception:  # noqa: BLE001
                                pass
                        positions, uncertain, new_cells = anchor_tracker.update_from_detection(
                            positions, uncertain, allow_expand=not allow_uncertain,
                            soil_check=soil_probe_for(image), frame=image)
                        if new_cells and not allow_uncertain:
                            # 通知 farm_core.detect_daily_grid：本轮已由严格检测批准解锁扩展，
                            # 允许刷新今日批次记录而不是误报「地块变化」中断任务。
                            try:
                                vision._grid_expansion_approved = True
                            except Exception:  # noqa: BLE001 - 只读可见性标记失败不影响主链路
                                pass
                            # Gate 17D-Hotfix：记录本次新增解锁格位（如 17~20 格），
                            # 供 farm_core 补种时优先从新格位选点，避免误点旧批次的第 11 格。
                            for target in (runner, vision):
                                try:
                                    target.newly_expanded_cells = list(new_cells)
                                except Exception:  # noqa: BLE001 - 属性写入失败不影响主链路
                                    pass
                        # 关键：必须排序输出。
                        # main 用 old != current 做顺序敏感比较（farm.py:1794），
                        # 而 allow_uncertain 会把 uncertain 追加在 positions 之后，
                        # 导致 [..., (1,3), (0,2)] 这类乱序与 farm_grid.json 的字典序不等，
                        # 被误判成"当前地块与今日检测结果不一致"。
                        positions = sorted(set(positions))
                        uncertain = sorted(set(uncertain))
                        session.log(f"检测结果：确认 {len(positions)} 格，待补证 {len(uncertain)} 格")
                        if allow_uncertain:
                            return positions, uncertain
                        # Gate 18A：合并后必须按 (row, col) 规范排序。
                        # 旧实现直接 positions + uncertain，待补证格被追加到末尾，
                        # 与今日记录的有序列表比较时会误报「地块不一致」（08:21 19+1 误中止）。
                        return canonical_cells(positions, uncertain)

                    # main 的 evidence 基准是固定 24 格（range(6)×range(4)），
                    # hidden 因此会包含未解锁草地，combined 恒为 24 格，
                    # 与 farm_grid.json 的 16 格不等，触发 farm.py:1794 的
                    # "当前地块与今日检测结果不一致"。
                    # 一致性护栏：main 的 evidence 基准是固定 24 格，而本机只有
                    # 16 块解锁（其余 8 格是草地，detect_grid 本就不返回）。
                    # 于是 hidden 恒含那 8 格、combined 恒 24 格，
                    # 与 farm_grid.json 的 16 格不等，触发 farm.py:1794。
                    #
                    # 让 save_detected_grid 只写「真正检出」的格子，
                    # 并在 detect_daily_grid 之前把 farm_grid.json 对齐到同一口径，
                    # 两边口径统一后 main 的顺序敏感比较自然通过。
                    raw_detect_daily = runner.detect_daily_grid

                    def detect_daily_aligned(image, force=False):
                        try:
                            result = raw_detect_daily(image, force=force)
                            # Gate 20E-Hotfix：冷启动首帧未稳定（确认 0 格 / 原生定位出屏）
                            # → 等待 1.7 秒重截 1 帧重新定位网格，避免在加载动画上瞎点落空。
                            if getattr(vision, "_cold_start_retake", False):
                                try:
                                    vision._cold_start_retake = False
                                except Exception:  # noqa: BLE001
                                    pass

                                def _soil_support_count(img):
                                    """Gate 22A-v3：未加载完的启动页土壤支持为 0（不依赖 OCR 文案）。"""
                                    try:
                                        check = soil_probe_for(img)
                                    except Exception:  # noqa: BLE001
                                        return 0
                                    if not callable(check):
                                        return 0
                                    return sum(1 for row in range(6) for col in range(4)
                                               if check((row, col)))

                                # Gate 22A-v3：冷启动无条件等稳——首帧土壤支持为 0 时，
                                # 每隔 3 秒重截复检、最多 3 次（≤9 秒），露土后再进入地块检测，
                                # 绝不对未加载完的启动页调用 VLM 或触发重启。
                                _boot_retries = 0
                                while _boot_retries < 3 and _soil_support_count(image) == 0:
                                    _boot_retries += 1
                                    session.log(
                                        f"冷启动首帧土壤支持为 0（启动页未加载完），"
                                        f"等待 3 秒重截复检（{_boot_retries}/3）…")
                                    fresh0 = None
                                    try:
                                        runner.wait(3.0)
                                        fresh0 = runner.screenshot()
                                    except Exception as exc:  # noqa: BLE001
                                        session.log(
                                            f"冷启动土壤等待重截失败（忽略）：{type(exc).__name__}: {exc}")
                                    if fresh0 is None:
                                        break
                                    image = fresh0
                                if _boot_retries:
                                    try:
                                        result = raw_detect_daily(image, force=True)
                                        retry_grid = getattr(vision, "grid", None) or []
                                        session.log(
                                            f"冷启动等稳复检完成：等待 {_boot_retries} 次后确认 "
                                            f"{len(retry_grid)} 格。")
                                    except Exception as exc:  # noqa: BLE001
                                        session.log(
                                            f"冷启动等稳复检失败（忽略）：{type(exc).__name__}: {exc}")
                            # 满作物遮挡会让 vision.grid 少于锚点（实测 9 vs 16）。
                            # 收成/播种循环用的是 vision.grid，不补全就会漏掉地块。
                            # Gate 18C-Hotfix：若缺失的锚点格经严格土面复核全部不成立（幽灵锚点/
                            # 未解锁草皮），绝不按锚点补全，避免 22 格幽灵锚点污染执行网格。
                            anchor_now = grid_anchor.read(session.data_dir)
                            grid_now = getattr(vision, "grid", None) or []
                            missing = [cell for cell in (anchor_now or []) if tuple(cell) not in set(map(tuple, grid_now))]
                            check = soil_probe_for(image) if missing else None
                            if missing and callable(check) and all(not check(cell) for cell in missing):
                                session.log(f"锚点缺失格 {len(missing)} 个经土面复核均不成立（疑似幽灵锚点），"
                                            "不按锚点补全，按本次严格检出继续。")
                                return result
                            merged = grid_anchor.complete_missing(grid_now, anchor_now)
                            if merged is not None:
                                session.log(f"本次检出 {len(grid_now)} 块少于锚点 "
                                            f"{len(anchor_now)} 块，按锚点补全 vision.grid")
                                vision.grid = [tuple(p) for p in merged]
                                session.log(f"执行网格已同步为 {len(merged)} 块（本轮按 {len(merged)} 块收种）")
                            return result
                        except Exception as exc:  # noqa: BLE001
                            if "不一致" not in str(exc):
                                raise
                            # 满作物遮挡时 detect_grid 会把个别已解锁格判成草地，
                            # 导致 detected 少于今日记录（实测 15 vs 16）。
                            # 若本次检出是今日记录的真子集、且画面确认为无遮挡花园，
                            # 就沿用今日记录继续，不误报「地块变化」中断任务。
                            # 收成空地后 main 会重新严格复核 16 格。
                            old, _legacy = runner.read_daily_grid(
                                runner.daily_grid_identity())
                            try:
                                visible, unclear = vision.detect_grid(
                                    image, allow_uncertain=True)
                            except Exception:  # noqa: BLE001
                                raise
                            current = sorted(set(visible) | set(unclear))
                            old_set = {tuple(p) for p in (old or [])}
                            cur_set = set(current)
                            session.log(
                                f"[诊断] old={len(old_set)} current={len(cur_set)} "
                                f"是子集={cur_set < old_set} 多出={sorted(cur_set - old_set)}")
                            # cur_set == old_set 也要处理：集合完全相同但顺序不同
                            # （evidence 字典序 vs farm_grid.json 字典序），
                            # 上游用列表比较 old != current 会误判「不一致」。
                            if cur_set and cur_set <= old_set:
                                if cur_set == old_set:
                                    # Gate 18A：集合完全一致且同帧 detect_grid 已成功完成网格检测，
                                    # 不得因 is_garden_frame 的单模板 go_space 置信度瞬时波动（<.88）
                                    # 否决恢复；仅保留遮挡面板清理保护（仍有篮子/作物栏/倒计时面板时不沿用）。
                                    clean = equal_grid_clean(vision, image)
                                    if clean:
                                        # Gate 17B（P0-3）：集合完全一致时直接沿用今日记录，
                                        # 不再无谓调用 raw_detect_daily(force=True) 二次全量检测。
                                        return resume_equal_daily_grid(
                                            runner, vision, image, old_set, session.log)
                                    session.log("今日网格集合一致，但画面仍存在遮挡面板，"
                                                "未沿用今日记录，按原逻辑中止以便清理面板。")
                                else:
                                    try:
                                        frame = vision.bgr(image)
                                        clean = (vision.is_garden_frame(frame)
                                                 and vision.clear_garden_frame(
                                                     image, frame, anchor_confirmed=True))
                                    except Exception:  # noqa: BLE001
                                        clean = False
                                    if clean:
                                        session.log(
                                            f"本次检出 {len(cur_set)} 格是今日 {len(old_set)} 格的子集"
                                            f"（{sorted(old_set - cur_set)} 被作物遮挡），"
                                            f"沿用今日记录继续；收成空地后会重新复核。")
                                        # 以今日记录为准重跑：先写入记录，再 force 走一遍
                                        runner.save_detected_grid(
                                            image, sorted(old_set))
                                        return raw_detect_daily(image, force=True)
                            session.log(f"今日记录 {len(old_set)} 格，本次检出 {len(cur_set)} 格，"
                                        f"确实不一致，按 main 原逻辑中止")
                            raise exc

                    runner.detect_daily_grid = detect_daily_aligned

                    # 锚点更新：只有 main 判定为「权威检测」时才允许改写。
                    # main 的判据是 save_grid = force or old is None or (legacy and ...)
                    # 即用户点「重新检测地块」(force) 或当日首次检测。
                    #
                    # 注意语义分工：
                    #   farm_grid.json  → main 的当日记录，保存 detected+hidden（可能是 24 格）
                    #   grid_anchor.json → 我们的「真正已解锁」锚点（本机 16 格）
                    # 两者不互相覆盖：锚点只记录 unlocked，farm_grid 保持 main 的完整语义。
                    original_save_grid = runner.save_detected_grid

                    def save_grid_and_anchor(image, plots, layout=None):
                        cells = grid_anchor._normalize(plots) or []
                        current = grid_anchor.read(session.data_dir)
                        # 关键：本次检出少于锚点时，不能把 farm_grid.json 写小。
                        # 满作物会让个别已解锁格被误判成草地（实测 16 → 14），
                        # 一旦记录变小，后续收获/播种就只处理这 14 格，漏掉 2 块地。
                        # 所以以锚点为准补全后再落盘。
                        merged = grid_anchor.complete_missing(cells, current)
                        if merged is not None:
                            session.log(f"本次检出 {len(cells)} 块少于锚点 {len(current)} 块，"
                                        f"按锚点补全后保存（避免漏收）")
                            original_save_grid(image, [list(p) for p in merged], layout)
                            # Gate 12C：补全后的 16 块必须同步回写执行流程的内存变量 vision.grid，
                            # 否则本轮收获/播种仍按补全前的 14 块计数（实测漏种 2 块）。
                            vision.grid = [tuple(p) for p in merged]
                            session.log(f"已同步执行网格为锚点补全后的 {len(merged)} 块（本轮按 {len(merged)} 块收种）")
                            return [list(p) for p in merged]
                        saved = original_save_grid(image, plots, layout)
                        try:
                            if not cells:
                                return saved
                            # Gate 18C-Hotfix：锚点写入统一收口到 AnchorTracker（连续 ≥2 帧严格
                            # 土面 + 网格对齐确认），此处的保存路径绝不把锚点写大（根治 22 格幽灵）。
                            if current is not None:
                                session.log(f"锚点保持 {len(current)} 块（本次检出 {len(cells)} 块）")
                                return saved
                            if grid_anchor.write(session.data_dir, cells,
                                                 source="authoritative-detection"):
                                session.log(f"已建立地块锚点：{len(cells)} 块")
                        except Exception as exc:  # noqa: BLE001
                            session.log(f"锚点更新跳过：{type(exc).__name__}: {exc}")
                        return saved

                    runner.save_detected_grid = save_grid_and_anchor

                    vision.detect_grid = detect_with_uncertain
                    session.log("已启用宽松地块检测（结果仍由点击回执确认）")

                    # 抽查落点分级放行：优先换到土面可验的格子，
                    # 满作物时在严格前置条件下兜底，点击响应仍由 main 判定。
                    grid_guard.guard_probe(
                        runner, device.page_positions("farm"), session.log,
                        data_dir=session.data_dir)
            except Exception as exc:  # noqa: BLE001 - 护栏失败降级
                session.log(f"网格护栏启用失败（继续用原生逻辑）：{type(exc).__name__}: {exc}")

            # 息屏保活：main 分支靠桌面端定时发 power-shell wakeup，
            # Web 版由 ScreenAwake 线程按配置间隔补上，否则息屏后
            # 截图全黑、引擎会一直等到超时（页面及遮挡 21008ms）。
            # 同一设备只允许一个唤醒线程：旧实例（若上次任务异常残留）会先被停掉。
            awake_key = str(getattr(device, "device", "") or session.user_id)
            try:
                awake_module = core.load("screen_awake")
                # Gate 20A：主命令在途/设备刚活跃直接让路，连续失败 10→20→30 秒退避；
                # 唤醒线程不再与主线程/hdc 重连互踩（详见 build_wake_sender）。
                awake = awake_module.acquire(
                    awake_key, session.log,
                    enabled=True, interval=10,
                    send=build_wake_sender(device, session.stop, session.log))
                session.log("已启动屏幕唤醒线程（每 10 秒）")
            except Exception as exc:  # noqa: BLE001 - 唤醒失败不阻断主流程
                session.log(f"屏幕唤醒线程启动失败：{type(exc).__name__}: {exc}")
            session.status = "running"
            session.message = "运行中"
            # 把 main 分支的真实阶段标签接进来：runner 每次切换阶段都会写
            # session.phase，双端据此显示"当前正在执行的操作"。
            def phase_hook(label: str) -> None:
                session.phase = label
                session.message = label

            if hasattr(runner, "set_phase_hook"):
                runner.set_phase_hook(phase_hook)

            # 按需亮熄屏：执行期常亮，等待期真实熄屏省电，到点前自动唤醒
            from .power import PowerManager
            wake_lead_sec = wake_lead_seconds(runner)
            power = PowerManager(device, session.log, awake=awake)
            star_bundle = getattr(farm, "STAR_BUNDLE",
                                  "com.atomicservice.6917586830203553346")

            # ---------------------------------------------------------- 动态水位槽位（Gate 7D）
            sched = self.sched
            slot_key = session.user_id
            slot_held = False
            queue_log_state: dict[str, Any] = {"pos": 0, "at": 0.0}

            def acquire_slot(*, sleeping: bool = False) -> bool:
                """先拿槽位再唤醒/执行；排队期间手机保持熄屏，状态显示排位。"""
                nonlocal slot_held
                if slot_held:
                    return True

                def on_queue(pos: int) -> None:
                    ahead = max(0, int(pos) - 1)
                    text = f"排队中（前方 {ahead} 位）"
                    session.phase = text
                    session.message = text
                    now = time.monotonic()
                    # Gate 10B：只有真实排队（前方 >= 1 位）才提示并发排队；
                    # 排到第 1 位等待放行时不刷误导日志。
                    ahead_now = max(0, int(pos) - 1)
                    if ahead_now > 0 and (queue_log_state["pos"] != pos
                                          or now - queue_log_state["at"] > 30):
                        queue_log_state["pos"] = pos
                        queue_log_state["at"] = now
                        suffix = "，手机保持熄屏省电" if sleeping else ""
                        session.log(f"并发已满，{text}{suffix}")

                ok = sched.acquire(slot_key, stop_event=session.stop, on_queue=on_queue)
                if ok:
                    slot_held = True
                    queue_log_state["pos"] = 0
                return bool(ok)

            def release_slot() -> None:
                nonlocal slot_held
                if slot_held:
                    slot_held = False
                    try:
                        sched.release(slot_key)
                    except Exception:  # noqa: BLE001
                        pass

            def close_star_enabled() -> bool:
                """严格遵守「等待时关闭星空」开关：每次进入等待前实时读配置中心。"""
                try:
                    source = dynamic_settings()
                except Exception:  # noqa: BLE001
                    source = options
                return bool((source or {}).get("close_star_after_planting",
                                               options.get("close_star_after_planting", False)))

            auto_recover = bool(options.get("auto_recover", True))
            order_auto_submit = bool(options.get("order_auto_submit", True))
            order_scroll = int(options.get("order_scroll_speed", 500))
            recovery_attempts = 0

            # 花园订单服务：手动清点立即执行；自动检查按 due 节拍在等待期运行。
            # 订单提交开关 order_auto_submit=False 时只清点/读倒计时，绝不提交。
            orders = None
            orders_error_logged = False
            # Gate 17D-Hotfix：连续 OrderViewUnavailable 次数（成功巡检一次即清零）
            order_view_fail_streak = 0

            def refresh_live_config() -> None:
                """Gate 20H：每轮唤醒进入新一轮巡检前，热加载最新持久化种植配置。

                覆盖：crop_name / minutes / custom_name / seed_template（含按最新作物重解析
                内置与自定义样本模板）、order_auto_submit、order_scroll_speed、
                close_star_after_planting 以及运行期标量设置。配置未变化时零日志零缓存清理。
                """
                nonlocal order_auto_submit, order_scroll
                try:
                    fresh = self._farm_options(session.user_id)
                except Exception as exc:  # noqa: BLE001 - 配置读取失败不阻断本轮
                    session.log(f"读取最新种植配置失败（忽略）：{type(exc).__name__}: {exc}")
                    return
                if not isinstance(fresh, dict) or "_config_error" in fresh:
                    return
                # 同步运行期参数缓存（options 与 dynamic_settings 的 2 秒 TTL 快照）
                for key, value in fresh.items():
                    if key != "_farm_config":
                        options[key] = value
                try:
                    merged = dict(settings_cache.get("value") or options)
                    merged.update(fresh)
                    settings_cache["value"] = merged
                    settings_cache["at"] = time.monotonic()
                except Exception:  # noqa: BLE001 - 缓存同步失败不影响主流程
                    pass
                order_auto_submit = bool(fresh.get("order_auto_submit", order_auto_submit))
                try:
                    new_scroll = int(fresh.get("order_scroll_speed", order_scroll) or order_scroll)
                except (TypeError, ValueError):
                    new_scroll = order_scroll
                if new_scroll != order_scroll:
                    order_scroll = new_scroll
                    if orders is not None:
                        try:
                            orders.scroll_speed = order_scroll
                        except Exception:  # noqa: BLE001 - 订单对象不支持热改速度时忽略
                            pass
                # 运行期标量设置同步（下一轮生效）
                try:
                    interval_ms = int(fresh.get("click_interval_ms", 600) or 600)
                    runner.click_interval = max(.05, min(3, interval_ms / 1000))
                    runner.device_batch = bool(fresh.get("device_batch", getattr(runner, "device_batch", True)))
                    runner.auto_open = bool(fresh.get("auto_open", getattr(runner, "auto_open", True)))
                    runner.slow_mode = bool(fresh.get("slow_mode", getattr(runner, "slow_mode", False)))
                    runner.seedbar_scroll_speed = int(
                        fresh.get("seedbar_scroll_speed", getattr(runner, "seedbar_scroll_speed", 600)) or 600)
                    runner.grid_model_beta = bool(
                        fresh.get("grid_model_beta", getattr(runner, "grid_model_beta", True)))
                except Exception:  # noqa: BLE001 - 标量同步失败不影响主流程
                    pass
                crop_name = str(fresh.get("crop_name") or "").strip()
                if not crop_name:
                    return
                farm_cfg = fresh.get("_farm_config") or {}
                try:
                    minutes = int(fresh.get("minutes") or 0)
                except (TypeError, ValueError):
                    minutes = 0
                if minutes <= 0:
                    minutes = int(getattr(runner, "minutes", 0) or 0)
                new_template = str(fresh.get("seed_template") or "")
                old_template = str(getattr(runner, "seed_template_path", "") or "")
                unchanged = (crop_name == str(getattr(runner, "crop_name", "") or "")
                             and minutes == int(getattr(runner, "minutes", 0) or 0)
                             and new_template == old_template)
                if unchanged:
                    return
                warning = str(fresh.get("seed_template_warning") or "")
                if warning and warning != getattr(runner, "_sample_warning_logged", ""):
                    runner._sample_warning_logged = warning
                    session.log(warning)
                args = {"crop_name": crop_name, "minutes": minutes,
                        "seed_template": new_template,
                        "custom_name": str(farm_cfg.get("custom_name") or "")}
                applier = getattr(runner, "apply_live_crop_config", None)
                if callable(applier):
                    applier(**args)
                else:
                    stage = getattr(runner, "stage_crop_switch", None)
                    if callable(stage):
                        stage(**args)


            def make_orders() -> Any:
                orders_module = core.load("garden_orders")
                assets_root = Path(self.assets).parent
                return orders_module.GardenOrders(
                    runner, assets_root / "orders",
                    lambda status: _publish_order(status),
                    scroll_speed=order_scroll)

            def _publish_order(status: str) -> None:
                session.order_state = status
                session.log(status)

            def _is_order_view_unavailable(exc: BaseException) -> bool:
                """Gate 12D：订单视图不可读（含未确认花园/气泡/入口）判定。"""
                return any(base.__name__ in ("OrderViewUnavailable", "OrderEntryUnavailable")
                           for base in type(exc).__mro__)

            def ensure_star_foreground_for_orders() -> Any:
                """Gate 12D：仅订单快路径 —— 复用常规进园方法确认/拉起鸿蒙星空前台。

                与常规路径调用同一方法（prepare_order_garden → prepare_garden），
                元服务已在前台时不会重复拉起；返回可用于订单识别的帧，失败返回 None。
                """
                prepare = getattr(runner, "prepare_order_garden", None)
                if not callable(prepare):
                    return None
                session.log("仅订单快路径：复用常规进园流程确认鸿蒙星空前台（不在前台则拉起元服务）。")
                try:
                    return prepare()
                except Exception as exc:  # noqa: BLE001 - 拉起失败交给后续按节拍重试
                    session.log(f"仅订单快路径拉起鸿蒙星空失败：{type(exc).__name__}: {exc}")
                    return None

            def heal_order_view_block() -> None:
                """Gate 17D-Hotfix：订单视图不可读时先主动关闭残留面板一次（不原地干等）。"""
                dismiss = getattr(runner, "dismiss_garden_overlay", None)
                if not callable(dismiss):
                    return
                session.log("花园订单：检测到未确认花园/残留面板，先尝试关闭残留面板"
                            "（发送系统返回键并复查）。")
                try:
                    frame = dismiss(page_only=True)
                    if frame is not None:
                        try:
                            runner.last_image = frame
                        except Exception:  # noqa: BLE001
                            pass
                    session.log("花园订单：已尝试关闭残留面板。")
                except Exception as exc:  # noqa: BLE001 - 清理失败继续退避
                    session.log(f"花园订单：关闭残留面板未成功（{type(exc).__name__}: {exc}），"
                                "继续退避。")

            def service_orders(*, prepare: bool = False, image: Any = None,
                               started: Any = None, recover_foreground: bool = False) -> None:
                nonlocal orders, orders_error_logged, round_submitted, order_view_fail_streak
                nonlocal order_bubble_cooldown_until, order_bubble_cooldown_logged
                manual = session.order_count_requested.is_set()
                if manual:
                    session.order_count_requested.clear()
                if orders is None:
                    try:
                        orders = make_orders()
                        # Gate 21C：暴露给蓝图引擎，统一取 min(地块唤醒, 订单孪生唤醒)
                        try:
                            runner.orders = orders
                        except Exception:  # noqa: BLE001
                            pass
                    except Exception as exc:  # noqa: BLE001 - 订单不可用不拖垮种植
                        if not orders_error_logged:
                            session.log(f"花园订单服务不可用：{type(exc).__name__}: {exc}")
                            orders_error_logged = True
                        return
                due = getattr(orders, "due", 0.0) or 0.0
                if not manual and time.monotonic() < due:
                    # Gate 21H：台账认为全在冷却但主页气泡显示绿勾可提交 → 立即触发订单巡检与提交
                    forced = False
                    if image is not None:
                        checker = getattr(orders, "twin_bubble_ready", None)
                        if callable(checker):
                            try:
                                forced = bool(checker(image))
                            except Exception:  # noqa: BLE001 - 气泡兜底检测失败不影响按时巡检
                                forced = False
                    if not forced:
                        return
                    # Gate 22A-v3：上一轮订单巡检提交 0 条 → 主页绿勾触发冷却 5 分钟，杜绝 25 秒原地开窗
                    _now_mono = time.monotonic()
                    if _now_mono < order_bubble_cooldown_until:
                        if _now_mono - order_bubble_cooldown_logged >= 60.0:
                            order_bubble_cooldown_logged = _now_mono
                            session.log(
                                "花园订单：主页绿勾触发处于 5 分钟冷却内"
                                f"（约 {int(order_bubble_cooldown_until - _now_mono)} 秒后解除），暂不重复开窗。")
                        return
                    session.log("花园订单：台账记录全部槽位冷却中，但主页气泡显示绿勾可提交，"
                                "立即触发一次订单巡检与提交。")
                    try:
                        orders.due = time.monotonic()
                        orders._twin_wake_wall = None
                    except Exception:  # noqa: BLE001
                        pass
                order_started = time.monotonic()
                attempts = 2 if recover_foreground else 1
                for attempt in range(attempts):
                    reentered = manual or prepare
                    try:
                        if reentered and hasattr(runner, "prepare_order_garden"):
                            # 手动清点或等待期临时唤醒后：先重新进园确认，再用该帧做订单识别
                            image = runner.prepare_order_garden()
                            started = getattr(runner, "last_capture_started", None)
                        # 否则复用调用方传入的上一帧（对照 origin/main finish_farm_cycle：
                        # 收种刚截过的图直接喂给订单识别，不再额外花一次 5G 截图 ~7.5 秒）。
                        before_ready = 0
                        if getattr(orders, "count", None) is not None:
                            before_ready = int(getattr(orders.count, "ready", 0) or 0)
                        orders.step(
                            image, started, manual=manual,
                            can_submit=lambda: order_auto_submit and not session.stop.is_set())
                        # Gate 13A：本轮提交订单数 = 提交前可提交数 - 提交后剩余可提交数（至少 0）
                        try:
                            after_ready = 0
                            if getattr(orders, "count", None) is not None:
                                after_ready = int(getattr(orders.count, "ready", 0) or 0)
                            if not manual and before_ready > after_ready:
                                round_submitted += (before_ready - after_ready)
                            # Gate 21B：多槽位数字孪生链路直接回报本轮成功提交数
                            submitted_delta = int(getattr(orders, "last_submitted", 0) or 0)
                            if submitted_delta:
                                round_submitted += submitted_delta
                                try:
                                    orders.last_submitted = 0
                                except Exception:  # noqa: BLE001
                                    pass
                        except Exception:  # noqa: BLE001
                            pass
                        if order_view_fail_streak:
                            session.log(f"花园订单巡检恢复正常，连续未确认计数清零"
                                        f"（此前 {order_view_fail_streak} 次）。")
                            order_view_fail_streak = 0
                        if round_submitted <= 0:
                            # Gate 22A-v3：本轮订单巡检提交数为 0 → 主页绿勾触发进入 5 分钟冷却
                            order_bubble_cooldown_until = time.monotonic() + 300.0
                        session.log(f"花园订单巡检耗时 {time.monotonic() - order_started:.1f} 秒"
                                    f"（{'重新进园' if reentered else '复用当前帧' if image is not None else '新截图'}）。")
                        return
                    except Exception as exc:  # noqa: BLE001 - 订单失败按节拍重试
                        unavailable = _is_order_view_unavailable(exc)
                        # Gate 17D-Hotfix：遇到未确认花园/残留面板遮挡时，先主动关闭残留面板一次。
                        if unavailable:
                            heal_order_view_block()
                        # Gate 12D：仅订单快路径下首次遇到 OrderViewUnavailable（星空不在前台/被遮挡），
                        # 复用常规进园方法拉起元服务后立即重试一次，避免 10 秒复查死循环。
                        if (recover_foreground and attempt + 1 < attempts and unavailable):
                            session.log(f"花园订单：{type(exc).__name__}: {exc}；"
                                        f"鸿蒙星空可能不在前台，拉起元服务后重试一次。")
                            recovered = ensure_star_foreground_for_orders()
                            if recovered is not None:
                                image = recovered
                                started = getattr(runner, "last_capture_started", None)
                                continue
                            # 拉起失败：不再二次重试同一帧，按节拍等待下次复查
                            session.log("仅订单快路径拉起鸿蒙星空未确认成功，按节拍等待下次复查。")
                        elif unavailable:
                            # Gate 17D-Hotfix：连续未确认花园 → 指数退避 + 熔断，绝不 4~10 秒死循环
                            order_view_fail_streak += 1
                            crop_left = crop_remaining()
                            delay = order_view_backoff_seconds(order_view_fail_streak, crop_left)
                            if order_view_fail_streak >= 2:
                                session.log(
                                    f"花园订单：{type(exc).__name__}: {exc}；"
                                    f"连续 {order_view_fail_streak} 次未确认花园画面，"
                                    f"订单检查退避 {delay:.0f} 秒，避免持续亮屏。")
                            else:
                                session.log(
                                    f"花园订单：{type(exc).__name__}: {exc}；"
                                    f"首次未确认花园画面，已尝试清理遮挡，{delay:.0f} 秒后复查。")
                            postpone_orders_due(orders, delay)
                            return
                        else:
                            session.log(f"花园订单：{type(exc).__name__}: {exc}")
                        postpone_orders_due(orders, max(10.0, ORDER_POLL_SECONDS))
                        return

            # Gate 9D 第二层：仅「用户手动停止 / 隧道彻底断联 / 致命配置错误」不可自愈；
            # 其余页面/识别/批次/操作异常在 auto_recover=True 时统一重启元服务 + 清 pending 兜底。
            # Gate 9B：瞬态连接失效（DeviceNotReady / Device not founded or connected /
            # need connect-key）在 auto_recover 开启时纳入有限自愈，5G 闪断不再直接判死整晚任务。
            transient_connection = (
                "DeviceNotReady", "Device not founded", "need connect-key",
                "HdcServerUnavailable", "E000004",
            )

            def _is_transient_connection(exc: BaseException) -> bool:
                text = f"{type(exc).__name__}: {exc}"
                return any(token.lower() in text.lower() for token in transient_connection)

            def ensure_channel_ready_for_recovery() -> None:
                """自愈前先做通道就绪探针/重连检查，避免瞬态断连直接判死任务。"""
                dev = session.device
                if dev is None:
                    session.log("自愈前通道检查跳过：设备尚未建立")
                    return
                try:
                    probe = getattr(dev, "_wait_channel_ready", None)
                    if callable(probe):
                        probe(5.0)
                    else:
                        output = dev.command("shell", "echo", "ok", timeout=5)
                        if "E000004" in str(output or ""):
                            raise RuntimeError(str(output))
                    session.log("自愈前通道检查：通信通道就绪")
                    return
                except Exception as exc:  # noqa: BLE001 - 探针失败继续尝试重连
                    session.log(f"自愈前通道检查失败：{type(exc).__name__}: {exc}；尝试重连设备通道")
                connect = getattr(dev, "connect", None)
                if not callable(connect):
                    session.log("自愈前通道重连跳过：设备不支持重连接口")
                    return
                try:
                    connect(verify_screenshot=False)
                    session.log("自愈前通道重连成功")
                except Exception as exc:  # noqa: BLE001 - 重连失败仍交给星穹恢复
                    session.log(f"自愈前通道重连失败：{type(exc).__name__}: {exc}；继续执行星穹恢复")

            def restart_star_after_plot_unconfirmed() -> None:
                """安全恢复：强制关闭并重新拉起鸿蒙星空，不重放任何旧批次点击。"""
                try:
                    device.command("shell", "aa", "force-stop", star_bundle, timeout=15)
                except Exception as exc:  # noqa: BLE001
                    session.log(f"重启星空：关闭未确认（{type(exc).__name__}: {exc}），继续尝试拉起。")
                if session.stop.wait(1.0):
                    return
                try:
                    starter = getattr(device, "start_star_service", None)
                    if callable(starter):
                        starter()
                    else:
                        device.command("shell", "aa", "start", "-a", "EntryAbility",
                                       "-b", star_bundle, timeout=20)
                    session.log("已重新拉起鸿蒙星空，冷却后将重新检查花园。")
                except Exception as exc:  # noqa: BLE001
                    session.log(f"重启星空：拉起失败（{type(exc).__name__}: {exc}）。")

            # ---------------------------------------------------------- Gate 9D 双倒计时 + 不死鸟三层自愈
            def crop_remaining():
                """作物成熟倒计时剩余秒数（wall clock → 相对）；未知返回 None。"""
                observed = getattr(runner, "observed_maturity_at", None)
                if observed is None:
                    return None
                try:
                    return max(0.0, float(observed) - time.time())
                except (TypeError, ValueError):
                    return None

            def order_remaining():
                """最近一条订单到期剩余秒数；多订单列表优先，兼容仅 due 的旧接口。"""
                if orders is None:
                    return None
                try:
                    reader = getattr(orders, "next_deadline_in", None)
                    if callable(reader):
                        value = reader()
                        if value is not None:
                            return max(0.0, float(value))
                    due = float(getattr(orders, "due", 0.0) or 0.0)
                    if due > 0:
                        return max(0.0, due - time.monotonic())
                except Exception:  # noqa: BLE001
                    return None
                return None

            def probe_channel_alive() -> bool:
                """第三层：通道探针（echo ok）；命令成功返回即视为隧道仍在线。"""
                dev = session.device
                if dev is None:
                    return False
                try:
                    probe = getattr(dev, "_wait_channel_ready", None)
                    if callable(probe):
                        probe(5.0)
                        return True
                    dev.command("shell", "echo", "ok", timeout=5)
                    return True
                except Exception:  # noqa: BLE001
                    return False

            def clear_pending_for_recovery() -> None:
                """自愈重启前清理卡死的 farm_pending.json，绝不重放旧批次。"""
                try:
                    pending_path = session.data_dir / PENDING_FILE_NAME
                    if pending_path.exists():
                        pending_path.unlink(missing_ok=True)
                        session.log("自愈：已清理卡死的待确认批次记录（绝不重放旧批次）。")
                except OSError as exc:
                    session.log(f"自愈：清理待确认批次记录失败（忽略）：{exc}")
                try:
                    runner.pending_phase = None
                    runner.verify_pending_after_reconnect = False
                except Exception:  # noqa: BLE001
                    pass

            def _recovery_reason(exc: BaseException, mro_names: list[str]) -> str:
                if "PlotResponseUnconfirmed" in mro_names:
                    return "点击回执未确认"
                if "ProbeLandingUnconfirmed" in mro_names:
                    return "抽查落点未确认"
                if "PostBatchGardenUnavailable" in mro_names:
                    return "批量后花园不可用"
                if "FarmBatchConflict" in mro_names:
                    return "批次结果冲突"
                if "FarmForegroundUnavailable" in mro_names:
                    return "无法确认鸿蒙星空独占前台"
                if _is_transient_connection(exc):
                    return "瞬态连接失效"
                return "页面/识别/操作异常"

            consecutive_recoveries = 0
            blueprint_failures = 0        # Gate 20G：蓝图引擎连续可恢复异常计数
            # Gate 22A-v3：订单巡检提交 0 条后，对主页气泡绿勾触发施加 5 分钟冷却
            order_bubble_cooldown_until = 0.0
            order_bubble_cooldown_logged = 0.0
            wake_reason = "crop"          # crop | order
            woke_star_closed = False

            while not session.stop.is_set():
                # 先拿槽位（并发满时排队并展示「排队中（前方 N 位）」），再进入本轮
                if not acquire_slot():
                    break
                # Gate 20H：每轮唤醒进入新一轮巡检前热加载最新种植配置（未变化零开销）
                refresh_live_config()
                cycle_started = time.monotonic()
                cycle_wall_started = time.time()
                round_submitted = 0
                skip_crop_cycle = False
                try:
                    session.waiting_star_closed = False
                    session.waiting_star_dirty_noted = False
                except Exception:  # noqa: BLE001
                    pass
                crop_left_now = crop_remaining()
                # Gate 21N：仅订单到期唤醒时不得把「作物剩余 未知」误判为 >60 秒跳过地块巡检；
                # 未知时回读数字孪生地块台账最新唤醒与到期/待同步状态再决定是否走快路径
                if wake_reason == "order":
                    skip_crop_cycle, crop_left_now, skip_source = order_only_skip_decision(
                        session.user_id, getattr(runner, "observed_maturity_at", None))
                    if skip_crop_cycle and skip_source == "ledger_growing":
                        session.log(
                            "作物剩余未知，已回读数字孪生地块台账：最近唤醒约 "
                            f"{float(crop_left_now or 0):.0f} 秒后（> "
                            f"{ORDER_ONLY_SKIP_CROP_SECONDS:.0f} 秒），允许仅订单快路径。")
                    elif not skip_crop_cycle and skip_source != "observed_within":
                        session.log(
                            f"作物剩余未知不再误走仅订单快路径（判定来源：{skip_source}），"
                            "正常执行地块巡检与两级自愈。")
                if skip_crop_cycle:
                    session.phase = "orders"
                    session.wake_at = 0
                    session.message = "订单到期：仅提交/刷新订单，跳过种地巡检"
                    left_text = "未知" if crop_left_now is None else f"{crop_left_now:.0f} 秒"
                    session.log(f"本次仅订单到期（作物剩余 {left_text} > {ORDER_ONLY_SKIP_CROP_SECONDS:.0f} 秒），"
                                "跳过地块检测/抽查/倒计时全盘巡检，只执行订单提交与倒计时刷新。")
                    # Gate 12D：仅订单快路径进入订单巡检前确认鸿蒙星空在前台；
                    # 不在前台才复用常规进园方法拉起元服务（已在前台保持零额外操作）。
                    order_prepare = woke_star_closed
                    order_image = None
                    order_started = None
                    star_ready = True
                    foreground_query = getattr(device, "foreground_bundles", None)
                    if callable(foreground_query):
                        try:
                            star_ready = star_bundle in foreground_query()
                        except Exception as exc:  # noqa: BLE001 - 前台确认失败按不在前台处理
                            session.log(f"仅订单快路径前台确认未成功：{type(exc).__name__}: {exc}；"
                                        "将复用常规进园流程确认并拉起鸿蒙星空。")
                            star_ready = False
                    if not star_ready:
                        session.log("仅订单快路径：鸿蒙星空不在前台，自动拉起元服务后再执行订单巡检。")
                        order_image = ensure_star_foreground_for_orders()
                        if order_image is not None:
                            order_started = getattr(runner, "last_capture_started", None)
                            order_prepare = False
                    try:
                        service_orders(prepare=order_prepare, image=order_image,
                                       started=order_started, recover_foreground=True)
                    except Exception as exc:  # noqa: BLE001
                        session.log(f"本轮订单检查异常：{type(exc).__name__}: {exc}")
                    harvested, planted = 0, 0
                    recovery_attempts = 0
                    consecutive_recoveries = 0
                    # 订单到期但本轮未刷新出新倒计时（识别失败/被遮挡）：10 秒后再查，避免热循环
                    still_due = order_remaining()
                    if still_due is not None and still_due <= 0:
                        session.log("订单到期但本轮未读出新倒计时，10 秒后复查。")
                        if session.stop.wait(10.0):
                            break
                        continue
                else:
                    session.phase = "inspect"
                    session.wake_at = 0
                    session.message = "检查本批状态"
                    try:
                        harvested, planted = farm.run_scheduled_cycle(runner)
                        recovery_attempts = 0
                        consecutive_recoveries = 0
                        blueprint_failures = 0
                    except InterruptedError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        mro_names = [base.__name__ for base in type(exc).__mro__]
                        # 用户手动停止（stop 置位 / 显式 FarmStopped 停止信号）永远直接退出；
                        # 其子类（FarmNeedsReview / PostBatchGardenUnavailable / FarmBatchConflict /
                        # PlotResponseUnconfirmed / ProbeLandingUnconfirmed 等）属于页面/识别/批次异常，
                        # 统一进入 auto_recover 兜底。
                        manual_stop = session.stop.is_set() or type(exc).__name__ == "FarmStopped"
                        if manual_stop:
                            raise
                        # Gate 18B：新装扮/改版触发地块校准时，先用云端视觉模型自动做一次
                        # 底板提案 + 几何与双帧复核（带冷却上限），成功则继续本轮，不惊动用户。
                        if (type(exc).__name__ == "GardenCalibrationRequired"
                                and not session.stop.is_set()
                                and auto_heal_board(session, runner, device, options)):
                            if session.stop.wait(1.0):
                                break
                            continue
                        # 致命配置错误不参与自愈（缺种子模板 / 设备锁屏 / 需重新校准）
                        fatal = type(exc).__name__ in (
                            "FarmDeviceLocked", "SeedBarUnavailable", "GardenCalibrationRequired")
                        # Gate 9D 第二层：除手动停止 / 致命配置外，所有页面/识别/批次异常统一纳入 auto_recover
                        if not auto_recover or fatal:
                            if fatal:
                                # Gate 10B：致命配置缺失才把期望状态置 0（避免对账器反复拉起）
                                try:
                                    from .. import desired_state

                                    desired_state.clear(session.user_id)
                                except Exception:  # noqa: BLE001
                                    pass
                            raise
                        recovery_attempts += 1
                        consecutive_recoveries += 1
                        reason = _recovery_reason(exc, mro_names)
                        connection_lost = _is_transient_connection(exc)
                        only_connection = connection_lost and not any(
                            name in mro_names for name in (
                                "PlotResponseUnconfirmed", "ProbeLandingUnconfirmed",
                                "FarmForegroundUnavailable", "PostBatchGardenUnavailable"))
                        # Gate 20G：蓝图引擎连续异常自动降级经典兜底（仅本任务会话内生效）
                        blueprint_active = False
                        try:
                            mode_fn = getattr(runner, "_blueprint_engine_mode", None)
                            blueprint_active = bool(mode_fn()) if callable(mode_fn) else False
                        except Exception:  # noqa: BLE001 - 模式判定失败按非蓝图处理
                            blueprint_active = False
                        if blueprint_active and not only_connection:
                            blueprint_failures += 1
                            if blueprint_failures >= BLUEPRINT_DEGRADE_FAILURES:
                                runner._engine_mode_override = "legacy"
                                # 经典兜底纯单批：强制台账 off，避免旧 shadow/active 配置暗中点击
                                runner._force_ledger_off = True
                                clear_pending_for_recovery()
                                blueprint_failures = 0
                                session.log(
                                    "蓝图引擎连续异常 3 次，本任务已临时降级经典引擎兜底"
                                    "（纯单批模式，不覆写全局配置；下次任务启动恢复按全局配置运行）。")
                        if consecutive_recoveries <= RECOVERY_MAX_ATTEMPTS:
                            ensure_channel_ready_for_recovery()
                            if only_connection:
                                # 纯连接瞬断：通道探针/重连成功即可直接重试本轮，不重启星空
                                session.log(
                                    f"本轮异常：{type(exc).__name__}: {exc}；"
                                    f"判定为可恢复的{reason}，已尝试通道重连，"
                                    f"冷却后重试本轮（第 {consecutive_recoveries}/{RECOVERY_MAX_ATTEMPTS} 次）。")
                            else:
                                session.log(
                                    f"本轮异常：{type(exc).__name__}: {exc}；"
                                    f"判定为可恢复的{reason}，执行安全恢复：重启鸿蒙星空并冷却，"
                                    f"不重放旧批次（已先清理待确认批次记录，"
                                    f"第 {consecutive_recoveries}/{RECOVERY_MAX_ATTEMPTS} 次）。")
                                clear_pending_for_recovery()
                                restart_star_after_plot_unconfirmed()
                            if session.stop.wait(RECOVERY_DELAY_SECONDS):
                                break
                            continue
                        # 第三层：连续 3 次快速重启仍失败 → 通道探针区分「隧道在线」与「彻底断联」
                        if probe_channel_alive():
                            session.log(
                                f"连续 {RECOVERY_MAX_ATTEMPTS} 次自愈仍失败，但通道探针正常（隧道在线）；"
                                f"进入 {RECOVERY_BACKOFF_SECONDS:.0f} 秒退避等待，醒来重置计数继续兜底。")
                            backoff_star_closed = close_star_enabled()
                            if backoff_star_closed:
                                try:
                                    device.command("shell", "aa", "force-stop", star_bundle, timeout=15)
                                except Exception:  # noqa: BLE001
                                    pass
                                try:
                                    power.suspend()
                                except Exception:  # noqa: BLE001
                                    pass
                            release_slot()
                            session.phase = "waiting"
                            session.message = f"自愈退避中，{RECOVERY_BACKOFF_SECONDS:.0f} 秒后继续兜底"
                            # Gate 12B：自愈连续失败进入退避 → 邮件告警（异步 + 冷却防刷屏）
                            try:
                                from .. import notifier

                                notifier.notify_task_error(
                                    session.user_id,
                                    error=str(exc),
                                    backoff_seconds=int(RECOVERY_BACKOFF_SECONDS),
                                    consecutive_failures=int(consecutive_recoveries),
                                    image=getattr(runner, "last_image", None),
                                )
                            except Exception:  # noqa: BLE001
                                pass
                            if session.stop.wait(RECOVERY_BACKOFF_SECONDS):
                                break
                            recovery_attempts = 0
                            consecutive_recoveries = 0
                            if not acquire_slot(sleeping=backoff_star_closed):
                                break
                            if backoff_star_closed:
                                power.leave_wait(star_bundle=star_bundle)
                            session.log("退避结束，重置连续自愈计数，继续检查。")
                            session.phase = "waking"
                            session.message = "退避结束，继续检查"
                            wake_reason = "crop"
                            continue
                        session.log("通道探针失败（隧道已彻底断联），停止自愈并退出任务。")
                        raise
                session.log(f"本轮结束：收获 {harvested}，播种 {planted}")
                try:
                    self.sched.record_round(time.monotonic() - cycle_started)
                except Exception:  # noqa: BLE001 - 统计失败不影响主循环
                    pass
                delay = farm.runner_next_check_seconds(runner, planted)
                # Gate 12B/13A：邮件通知 —— 每轮任务完成后的 HTML 执行报告（异步发送，绝不阻塞主循环）
                try:
                    from .. import notifier

                    # Gate 13A：本轮实际提交的订单数（由服务订单时的前后计数差判定，不是历史总数）
                    order_total = int(round_submitted or 0)
                    order_ready = 0
                    order_refreshing = 0
                    next_order_at = 0
                    try:
                        if orders is not None and getattr(orders, "count", None) is not None:
                            order_ready = int(getattr(orders.count, "ready", 0) or 0)
                            order_refreshing = int(getattr(orders.count, "refreshing", 0) or 0)
                        remaining_order = order_remaining()
                        if remaining_order is not None:
                            next_order_at = int(time.time() + max(0.0, float(remaining_order)))
                    except Exception:  # noqa: BLE001
                        pass
                    today = notifier.record_round_stats(
                        session.user_id, int(harvested or 0), int(planted or 0))
                    notifier.notify_task_report(
                        session.user_id,
                        crop=str(options.get("crop_name", "") or options.get("crop", "") or ""),
                        harvested=int(harvested or 0),
                        planted=int(planted or 0),
                        orders_submitted=order_total,
                        duration_seconds=int(max(0.0, time.monotonic() - cycle_started)),
                        next_wake_at=int(time.time() + max(0.0, float(delay or 0))),
                        started_at=int(cycle_wall_started),
                        ended_at=int(time.time()),
                        today_harvested=today["harvested"],
                        today_planted=today["planted"],
                        order_ready=order_ready,
                        order_refreshing=order_refreshing,
                        next_order_at=next_order_at,
                    )
                except Exception:  # noqa: BLE001 - 通知失败绝不影响种植
                    pass
                session.phase = "idle"
                session.message = f"等待 {max(1, int(delay))} 秒后检查成熟状态"

                observed = getattr(runner, "observed_maturity_at", None)
                left = f"{observed - time.time():.0f} 秒后" if observed else "未设置"
                session.log(f"本轮播种 {planted} 块，下次检查在 {delay:.0f} 秒后"
                            f"（observed_maturity_at={left}）")
                # 每轮收种结束后服务一次花园订单（订单唤醒跳过种地的轮次已在上方服务过）
                if not skip_crop_cycle:
                    try:
                        # 复用本轮收种刚截的最后一帧，避免订单识别再花一次 5G 截图（对照 origin/main）
                        service_orders(image=getattr(runner, "last_image", None),
                                       started=getattr(runner, "last_capture_started", None))
                    except Exception as exc:  # noqa: BLE001 - 订单失败不拖垮种植
                        session.log(f"本轮订单检查异常：{type(exc).__name__}: {exc}")

                if session.stop.is_set():
                    break
                # ---- Gate 9D：作物/订单双倒计时独立跟踪，取最早者作为下次唤醒 ----
                # 作物唤醒时间 = 调度给出的下次检查间隔（已按成熟时间/占位值/作物周期计算），
                # 与订单到期时间完全解耦；两者取最早者作为下次唤醒原因。
                # Gate 21M：订单巡检刚更新台账 → 立即重算 unified_wakeup_at，忽略过期 <=0 旧值
                next_wait, next_reason = recompute_unified_wait(
                    runner, orders, delay, use_observed=False)
                wake_reason = next_reason

                # ---- Gate 9D：剩余 ≤ 60 秒 → 严禁关星空、严禁熄屏，亮屏原地连做 ----
                if next_wait <= STAY_AWAKE_SECONDS:
                    # Gate 10A：delay 是在 service_orders 之前算出来的相对秒数，订单巡检可能耗时数十秒；
                    # 进入 ≤60 秒免熄屏等待前必须按绝对时间戳重算剩余（扣掉订单巡检耗时），
                    # 绝不多等旧的相对秒数；若已到点（remaining ≤ 0）立即进入收割。
                    remaining_abs = next_wait
                    if next_reason == "crop":
                        observed_abs = getattr(runner, "observed_maturity_at", None)
                        if observed_abs is not None:
                            try:
                                remaining_abs = max(0.0, float(observed_abs) - time.time())
                            except (TypeError, ValueError):
                                remaining_abs = next_wait
                    else:
                        recomputed_order = order_remaining()
                        if recomputed_order is not None:
                            remaining_abs = max(0.0, float(recomputed_order))
                    if remaining_abs <= 0.0:
                        session.log("倒计时已到点（按绝对时间戳重算剩余 ≤ 0 秒），立即进入收割，不再等待。")
                        session.wake_at = 0
                        continue
                    wait_seconds = max(1.0, float(remaining_abs))
                    kind = "订单" if next_reason == "order" else "作物"
                    session.log(f"距离下次{kind}仅剩 {wait_seconds:.0f} 秒（≤{STAY_AWAKE_SECONDS:.0f} 秒），"
                                "保持亮屏原地等待，不关星空不熄屏。")
                    session.phase = "idle"
                    session.message = f"保持亮屏，约 {int(wait_seconds)} 秒后原地继续"
                    session.wake_at = int(time.time() + wait_seconds)
                    end_at = time.monotonic() + wait_seconds
                    while not session.stop.is_set():
                        service_orders(image=getattr(runner, "last_image", None),
                                       started=getattr(runner, "last_capture_started", None))
                        if session.stop.is_set():
                            break
                        remaining = end_at - time.monotonic()
                        if remaining <= 0:
                            break
                        if session.stop.wait(min(remaining, max(0.05, ORDER_POLL_SECONDS))):
                            break
                    session.wake_at = 0
                    continue

                # ---- 等待 > 60 秒：按「等待时关闭星空」开关进入等待（熄屏或亮屏） ----
                if delay >= 30:
                    # Gate 22A-fix4：先执行好友采集再关星空熄屏（核心修复）。
                    # 一轮收种+订单完成后、执行 close_star_after_planting 和熄屏之前，
                    # 只要距下次唤醒 > 180s 且好友采集开启、配额未满、不在冷却中，
                    # 直接复用当前前台花园执行好友采集（此时鸿蒙星空在自己花园前台）；
                    # 采集结束点「回家」回到自己花园后，再统一关星空熄屏。
                    # 杜绝「关星空熄屏 2 秒后又解锁唤醒」的无效折腾。
                    pre_fc_checked = False
                    try:
                        from ..services import friend_collect, friend_collect_runner

                        pre_fc_checked = True
                        fc_cooldown = friend_collect_runner.cooldown_remaining(session.user_id)
                        fc_cfg = friend_collect.get_config(session.user_id)
                        fc_remaining = friend_collect.remaining_for(session.user_id)
                        pre_decision = friend_collect_runner.decide_insertion(
                            farm_running=True, waiting=True,
                            wake_in=float(next_wait),
                            allow_waiting_window=bool(fc_cfg.get("allow_waiting_window")),
                            remaining=fc_remaining)
                        _fc_sched = friend_collect.schedule_gate(fc_cfg)
                        if fc_cooldown > 0:
                            session.log(
                                f"[好友采集] 熄屏前跳过：失败退避冷却中，"
                                f"剩余 {int(fc_cooldown // 60) + 1} 分钟。")
                        elif not fc_cfg.get("enabled"):
                            session.log("[好友采集] 熄屏前跳过：自动好友采集开关已关闭。")
                        elif not _fc_sched.get("allowed"):
                            # Gate 22A-v3：非允许时段直接关星空熄屏，0 秒额外耗时，仅 1 行日志
                            session.log(f"[好友采集] 熄屏前跳过：{_fc_sched.get('message')}")
                        elif pre_decision.get("should_run"):
                            pre_fc_started = time.monotonic()
                            budget = float(pre_decision.get("budget_seconds") or 0.0)
                            session.log(
                                f"好友采集：熄屏前穿插开始（复用当前花园，距下次唤醒 "
                                f"{int(next_wait)} 秒，预算 {int(budget)} 秒，"
                                f"今日剩余 {fc_remaining} 朵）。")
                            pre_fc_lost = False
                            if (not device_guard.wait_for_turn(
                                    device, session.user_id, star_bundle,
                                    session, logger=session.log)
                                    or not acquire_slot()):
                                pre_fc_lost = True
                            else:
                                fc_engine = friend_collect_runner._DirectEngine(device)
                                fc_result = friend_collect_runner.run_once(
                                    session.user_id, fc_engine, device,
                                    stop_event=session.stop,
                                    should_stop=session.stop.is_set,
                                    time_budget_seconds=budget,
                                    mode="waiting_window", log=session.log)
                                if friend_collect_runner.classify_result_cooldown(fc_result):
                                    friend_collect_runner.set_failure_cooldown(session.user_id)
                                    session.log(
                                        "[好友采集] 熄屏前穿插失败（"
                                        f"{fc_result.get('stop_reason')}），"
                                        "已进入 10 分钟退避冷却，冷却结束前不再唤醒重试。")
                                session.log(
                                    f"好友采集：熄屏前穿插结束（拜访 "
                                    f"{int(fc_result.get('visits') or 0)} 位，采集 "
                                    f"{int(fc_result.get('harvested') or 0)} 朵，原因 "
                                    f"{fc_result.get('stop_reason')}）。")
                                spent = time.monotonic() - pre_fc_started
                                next_wait = max(0.0, float(next_wait) - spent)
                            if pre_fc_lost:
                                break
                        else:
                            _skip_reason = pre_decision.get("reason", "unknown")
                            _skip_msgs = {
                                "near_wake": f"距唤醒 {int(next_wait)} 秒 < 90 秒，主动让出",
                                "window_too_short": f"等待窗 {int(next_wait)} 秒 < 180 秒，不启动",
                                "waiting_window_disabled": "高级设置中「等待窗穿插」已关闭",
                                "wake_unknown": "无法确定唤醒时间",
                            }
                            if _skip_reason == "daily_limit":
                                # Gate 23E：满额即停——单行提示今日已满 X/cap，跳过采集
                                _fc_daily = friend_collect.get_daily(session.user_id)
                                session.log(
                                    "[好友采集] 熄屏前跳过：今日配额已满 "
                                    f"{int(_fc_daily.get('harvested_count') or 0)}/"
                                    f"{int(_fc_daily.get('daily_cap') or 200)}，跳过采集"
                                    f"（today_remaining={fc_remaining}，"
                                    f"wake_in={int(next_wait)}s）。")
                            else:
                                session.log(
                                    f"[好友采集] 熄屏前跳过："
                                    f"{_skip_msgs.get(_skip_reason, _skip_reason)}"
                                    f"（today_remaining={fc_remaining}，"
                                    f"wake_in={int(next_wait)}s）。")
                        if session.stop.is_set():
                            break
                        if pre_fc_checked and float(next_wait) <= STAY_AWAKE_SECONDS:
                            # 穿插耗时后已临近唤醒：不熄屏，回到主循环立即收割
                            session.wake_at = 0
                            continue
                    except Exception as exc:  # noqa: BLE001 - 穿插失败绝不影响主种植
                        session.log(f"好友采集：熄屏前穿插失败（已忽略）："
                                    f"{type(exc).__name__}: {exc}")
                    star_closed = close_star_enabled()
                    woke_star_closed = star_closed
                    next_wait = float(next_wait)
                    try:
                        session.waiting_star_closed = bool(star_closed)
                        session.waiting_star_dirty_noted = False
                    except Exception:  # noqa: BLE001
                        pass
                    # Gate 7D：唤醒微错峰（0~SFA_WAKE_JITTER_SECONDS 秒随机偏移，默认 45）
                    jitter = scheduler_mod.wake_jitter_delay()
                    planned_wait = float(next_wait) + jitter
                    # Gate 9B：统一唤醒时间戳 —— wake_delay 即「从现在起真正唤醒/检查」的秒数，
                    # 熄屏日志、错峰日志与状态文案共用它，不再出现 893 与 823+45 自相矛盾。
                    wake_lead = max(2.0, float(next_wait) - wake_lead_sec)
                    wake_delay = wake_lead + jitter
                    wake_at = time.monotonic() + wake_delay
                    wake_clock = time.strftime("%H:%M:%S", time.localtime(time.time() + wake_delay))
                    # Gate 9C：「等待时关闭星空」严格语义 ——
                    #   勾选：PowerManager 关闭星空 + suspend 熄屏等待，到点前自动唤醒；
                    #   未勾选：PowerManager 不关星空、不 suspend，唤醒线程持续工作（一直亮屏）。
                    power.enter_wait(planned_wait, close_star=star_closed, star_bundle=star_bundle,
                                     wake_seconds=wake_delay)
                    # 等待期间不占活跃槽位：让其他水位允许的任务进场控制手机
                    release_slot()
                    session.phase = "waiting"
                    session.wake_at = int(time.time() + wake_delay)
                    if star_closed:
                        session.message = f"已熄屏，约 {int(wake_delay)} 秒后自动唤醒收获"
                    else:
                        session.message = f"保持亮屏，约 {int(wake_delay)} 秒后自动检查收获"
                    # Gate 9C：唯一最终唤醒时间已由 PowerManager.enter_wait 打印，
                    # 不再重复打印「计划约 X 秒后唤醒」；仅启用错峰时补充一行错峰明细。
                    if jitter > 0.5:
                        session.log(
                            f"唤醒错峰：基础等待 {wake_lead:.0f} 秒 + 随机延后 {jitter:.0f} 秒 = "
                            f"{wake_delay:.0f} 秒后唤醒（约 {wake_clock}，"
                            f"窗口 0~{scheduler_mod.wake_jitter_seconds():.0f} 秒）。")
                    # Gate 22A-fix3：进入等待窗时若 enabled+allow_waiting_window+配额充足+无冷却，
                    # 主动请求一次好友采集穿插（不依赖外部 HTTP 触发 collect_requested.set()）。
                    # 旧机制仅在外部 set() 后才执行，导致种植后直接进入等待时永远不触发。
                    # Gate 22A-fix4：熄屏前已执行过穿插（pre_fc_checked）则不再重复自动触发，
                    # 仅保留用户手动 collect_requested 触发路径。
                    _fc_enter_wait_checked = bool(pre_fc_checked)
                    while not session.stop.is_set():
                        manual_order = session.order_count_requested.is_set()
                        collect_event = getattr(session, "collect_requested", None)
                        # Gate 22A-fix3：自动穿插触发：每次进入等待窗首迭代，若未检查过且距唤醒充足，
                        # 自动触发决策（等效于 set + clear 一步完成，不改变后续手动触发路径）。
                        _do_collect_check = False
                        if not _fc_enter_wait_checked:
                            _fc_enter_wait_checked = True
                            _do_collect_check = True
                        elif collect_event is not None and collect_event.is_set():
                            collect_event.clear()
                            _do_collect_check = True
                        if _do_collect_check:
                            cancel_event = getattr(session, "collect_cancel", None)
                            if cancel_event is not None:
                                cancel_event.clear()
                            try:
                                from ..services import friend_collect, friend_collect_runner

                                # Gate 22A-fix3：无论因何跳过均打印 1 行可见决策日志
                                fc_cooldown = friend_collect_runner.cooldown_remaining(
                                    session.user_id)
                                if fc_cooldown > 0:
                                    session.log(
                                        f"[好友采集] 跳过本次穿插：失败退避冷却中，"
                                        f"剩余 {int(fc_cooldown // 60) + 1} 分钟。")
                                    # 跳过后重置标志，等下次手动 set() 再触发
                                    # (冷却期间不再自动重试，避免循环浪费日志)
                                else:
                                    fc_cfg = friend_collect.get_config(session.user_id)
                                    _fc_sched = friend_collect.schedule_gate(fc_cfg)
                                    if not _fc_sched.get("allowed"):
                                        session.log(
                                            f"[好友采集] 等待窗跳过：{_fc_sched.get('message')}")
                                        continue
                                    fc_remaining = friend_collect.remaining_for(session.user_id)
                                    remaining_wake = max(0.0, wake_at - time.monotonic())
                                    decision = friend_collect_runner.decide_insertion(
                                        farm_running=True, waiting=True,
                                        wake_in=remaining_wake,
                                        allow_waiting_window=bool(
                                            fc_cfg.get("allow_waiting_window")),
                                        remaining=fc_remaining)
                                    if decision.get("should_run"):
                                        if not device_guard.wait_for_turn(
                                                device, session.user_id, star_bundle,
                                                session, logger=session.log):
                                            break
                                        if not acquire_slot(sleeping=star_closed):
                                            break
                                        if star_closed:
                                            power.leave_wait(star_bundle=star_bundle)
                                        session.log(
                                            f"好友采集：种植等待窗穿插开始（距下次唤醒 "
                                            f"{int(remaining_wake)} 秒，预算 "
                                            f"{int(decision.get('budget_seconds') or 0)} 秒，"
                                            f"今日剩余 {fc_remaining} 朵）。")
                                        fc_engine = friend_collect_runner._DirectEngine(device)
                                        fc_result = friend_collect_runner.run_once(
                                            session.user_id, fc_engine, device,
                                            stop_event=session.stop,
                                            should_stop=(None if cancel_event is None else
                                                         cancel_event.is_set),
                                            time_budget_seconds=decision.get("budget_seconds"),
                                            mode="waiting_window", log=session.log)
                                        # Gate 22A-fix2：失败结果立即标记本等待窗已尝试并进入退避冷却
                                        if friend_collect_runner.classify_result_cooldown(fc_result):
                                            friend_collect_runner.set_failure_cooldown(
                                                session.user_id)
                                            session.log(
                                                "[好友采集] 等待窗穿插失败（"
                                                f"{fc_result.get('stop_reason')}），已标记本次等待窗"
                                                "并进入 10 分钟退避冷却，冷却结束前不再唤醒重试。")
                                        session.log(
                                            f"好友采集：等待窗穿插结束（拜访 "
                                            f"{int(fc_result.get('visits') or 0)} 位，采集 "
                                            f"{int(fc_result.get('harvested') or 0)} 朵，原因 "
                                            f"{fc_result.get('stop_reason')}）。")
                                        release_slot()
                                        remaining_wake = max(0.0, wake_at - time.monotonic())
                                        session.phase = "waiting"
                                        session.wake_at = int(time.time() + remaining_wake)
                                        session.message = (
                                            f"好友采集完成，恢复等待，约 {int(remaining_wake)} 秒后唤醒"
                                            if remaining_wake > 0 else "好友采集完成，准备唤醒")
                                        power.enter_wait(remaining_wake + wake_lead_sec,
                                                         close_star=star_closed,
                                                         star_bundle=star_bundle,
                                                         wake_seconds=remaining_wake)
                                        # 穿插完成后重置，下次等待窗重入时再次自动触发
                                        _fc_enter_wait_checked = False
                                        continue
                                    # Gate 22A-fix3：任何跳过原因均打印决策日志（禁止静默跳过）
                                    _skip_reason = decision.get("reason", "unknown")
                                    _skip_msgs = {
                                        "near_wake": f"距唤醒 {int(remaining_wake)} 秒 < 90 秒，主动让出",
                                        "window_too_short": f"等待窗 {int(remaining_wake)} 秒 < 180 秒，不启动",
                                        "waiting_window_disabled": "高级设置中「等待窗穿插」已关闭",
                                        "wake_unknown": "无法确定唤醒时间",
                                        "farm_busy": "种植任务正在执行（非等待状态）",
                                    }
                                    if not fc_cfg.get("enabled"):
                                        session.log("[好友采集] 跳过本次穿插：自动好友采集开关已关闭。")
                                    elif _skip_reason == "daily_limit":
                                        # Gate 23E：满额即停——单行提示今日已满 X/cap，跳过采集
                                        _fc_daily = friend_collect.get_daily(session.user_id)
                                        session.log(
                                            "[好友采集] 跳过本次穿插：今日配额已满 "
                                            f"{int(_fc_daily.get('harvested_count') or 0)}/"
                                            f"{int(_fc_daily.get('daily_cap') or 200)}，"
                                            "跳过采集，明日 00:00 自动重置。")
                                    else:
                                        session.log(
                                            f"[好友采集] 跳过本次穿插：{_skip_msgs.get(_skip_reason, _skip_reason)}"
                                            f"（today_remaining={fc_remaining}，wake_in={int(remaining_wake)}s）。")
                            except Exception as exc:  # noqa: BLE001 - 穿插失败绝不影响主种植
                                session.log(f"好友采集：等待窗穿插失败（已忽略）："
                                            f"{type(exc).__name__}: {exc}")
                        orders_due = False
                        if not manual_order and orders is not None:
                            try:
                                # Gate 9D：多订单 deadline 列表优先（next_deadline_in 已含 due 语义）
                                remaining_order = order_remaining()
                                if remaining_order is not None:
                                    orders_due = remaining_order <= 0.0
                                else:
                                    due_now = float(getattr(orders, "due", 0.0) or 0.0)
                                    orders_due = 0 < due_now <= time.monotonic()
                            except Exception:  # noqa: BLE001
                                orders_due = False
                        if manual_order or orders_due:
                            # Gate 14I：用户正在使用手机 / HDC 主动调试租约活跃 → 订单唤醒同样避让等待
                            if not device_guard.wait_for_turn(device, session.user_id, star_bundle,
                                                              session, logger=session.log):
                                break
                            if manual_order:
                                session.order_count_requested.clear()
                                session.log("收到手动清点订单请求，临时唤醒处理。")
                            else:
                                session.log("花园订单倒计时到期，临时唤醒检查并提交。")
                            # Gate 7D：先拿槽位，再处理订单；排队期间保持熄屏省电
                            if not acquire_slot(sleeping=star_closed):
                                break
                            if star_closed:
                                power.leave_wait(star_bundle=star_bundle)
                            # 只有等待前真的关了星空才需要重新进园确认；没关星空时
                            # 直接让订单 step 用一帧新截图识别，省掉 prepare 的整轮定位（Gate 8A）。
                            service_orders(prepare=star_closed)
                            if session.stop.is_set():
                                break
                            # 订单处理结束：释放槽位，进入下一段等待
                            release_slot()
                            # 订单巡检可能耗时数十秒：若作物成熟时间仍在未来，直接回到等待剩余时间，
                            # 绝不因旧 wake_at 已过就立刻重扫 16 格（修复 14:27:34 重复扫盘）。
                            observed_now = getattr(runner, "observed_maturity_at", None)
                            maturity_left = (observed_now - time.time()) if observed_now else 0.0
                            unified_wait, unified_reason = recompute_unified_wait(
                                runner, orders, max(2.0, maturity_left))
                            next_gap = max(2.0, unified_wait - wake_lead_sec)
                            wake_at = (time.monotonic() + next_gap
                                       + scheduler_mod.wake_jitter_delay())
                            if unified_wait > 2:
                                reason_label = "订单" if unified_reason == "order" else "作物"
                                session.log(f"订单处理结束，统一重算下次{reason_label}唤醒约 "
                                            f"{int(unified_wait)} 秒，继续"
                                            f"{'熄屏' if star_closed else '亮屏'}等待剩余 "
                                            f"{int(unified_wait)} 秒。")
                            else:
                                session.log("订单处理结束，恢复"
                                            f"{'熄屏' if star_closed else '亮屏'}等待。")
                            session.phase = "waiting"
                            session.message = ("已熄屏，等待下次自动唤醒" if star_closed
                                               else "保持亮屏，等待下次自动检查")
                            remaining_wake = max(0.0, wake_at - time.monotonic())
                            session.wake_at = int(time.time() + remaining_wake)
                            power.enter_wait(remaining_wake + wake_lead_sec,
                                             close_star=star_closed, star_bundle=star_bundle,
                                             wake_seconds=remaining_wake)
                            continue
                        remaining = wake_at - time.monotonic()
                        if remaining <= 0:
                            # Gate 14I：三层优先级（用户操作 > HDC 主动调试 > 自动任务）
                            # 自动任务唤醒 / 接管手机前先做非侵入式探测；需避让时延后复查（不计异常、不发告警）
                            if not device_guard.wait_for_turn(device, session.user_id, star_bundle,
                                                              session, logger=session.log):
                                break
                            break
                        step = min(remaining, max(0.05, ORDER_POLL_SECONDS))
                        if session.stop.wait(step):
                            break
                    if session.stop.is_set():
                        break
                    # Gate 7D：到点先申请槽位（已满则保持熄屏排队），拿到后再唤醒手机
                    if not acquire_slot(sleeping=star_closed):
                        break
                    # Gate 14I：排队期间用户可能开始使用手机 / 出现主动调试租约 → 释放槽位等待后再接管
                    if not device_guard.wait_for_turn(device, session.user_id, star_bundle, session,
                                                      release=release_slot,
                                                      acquire=lambda sc=star_closed: acquire_slot(sleeping=sc),
                                                      logger=session.log):
                        break
                    if star_closed:
                        power.leave_wait(star_bundle=star_bundle)
                    session.phase = "waking"
                    session.message = "已唤醒，准备收获" if star_closed else "开始检查收获"
                    session.wake_at = 0
                    continue
                # 短等待（< 30 秒）：保持亮屏，期间同样响应订单请求
                end_at = time.monotonic() + max(2, delay)
                while not session.stop.is_set():
                    service_orders()
                    if session.stop.is_set():
                        break
                    remaining = end_at - time.monotonic()
                    if remaining <= 0:
                        break
                    if session.stop.wait(min(remaining, max(0.05, ORDER_POLL_SECONDS))):
                        break
        except InterruptedError:
            session.message = "已停止"
        except DeviceNotReady as exc:
            # 预期内的业务异常：只给用户一句可读原因，不刷 Traceback
            session.status = "failed"
            session.error = str(exc)
            session.message = "设备未就绪"
            session.log("设备未就绪：" + str(exc))
            # Gate 10B：致命配置缺失（未绑定 / 目标设备未授权）才清期望状态；
            # 隧道离线 / HDC 异常绝不清（交给对账器退避续跑）。
            text = str(exc)
            if "未绑定" in text or "尚未绑定" in text or "未发现已授权" in text:
                try:
                    from .. import desired_state

                    desired_state.clear(session.user_id)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001 - 任何异常都要落到状态里
            session.status = "failed"
            session.error = f"{type(exc).__name__}: {exc}"
            session.message = "任务异常结束"
            session.log("任务异常：" + session.error)
            for line in traceback.format_exc().splitlines()[-6:]:
                session.log(line)
            # Gate 12B/13A：任务异常结束 → 邮件告警（异步 + 冷却 + 可选内联最近一帧截图）
            try:
                from .. import notifier

                last_frame = None
                try:
                    last_frame = getattr(session.runner, "last_image", None) if session.runner is not None else None
                except Exception:  # noqa: BLE001
                    last_frame = None
                notifier.notify_task_error(
                    session.user_id,
                    error=session.error,
                    backoff_seconds=0,
                    consecutive_failures=1,
                    image=last_frame,
                )
            except Exception:  # noqa: BLE001
                pass
        finally:
            # Gate 22A-fix：工作线程异步建连/运行快速失败 → 回写对账器指数退避，
            # 避免同步 start 返回后对账器每 15 秒重拉新线程并发重叠打 tconn。
            if session.status == "failed" and not session.stop.is_set():
                try:
                    from .. import reconciler

                    reconciler.record_async_failure(
                        session.user_id,
                        reason=session.error or session.message or "任务异常结束",
                    )
                except Exception:  # noqa: BLE001 - 退避回写失败不影响收尾
                    pass
            # Gate 13A：任何退出路径（正常停止/异常/自然结束）都做任务时长最终结算
            try:
                from .. import task_duration

                task_duration.observe(session.user_id, False)
            except Exception:  # noqa: BLE001
                pass
            # Gate 10A：任务结束清空倒计时时间戳，避免前端继续显示旧的唤醒时间
            session.wake_at = 0
            try:
                self.sched.release(session.user_id)
            except Exception:  # noqa: BLE001
                pass
            try:
                storage.cleanup_user_data(session.data_dir)
            except Exception:  # noqa: BLE001
                pass
            # P0：唤醒线程必须在所有退出路径（停止/异常/正常结束）回收，
            # 且要在关闭设备之前停止，避免线程在 close 窗口期再发一次 wakeup。
            if awake is not None:
                try:
                    awake_module = core.load("screen_awake")
                    release = getattr(awake_module, "release", None)
                    if callable(release):
                        release(awake_key, awake)
                    else:
                        awake.stop()
                except Exception:  # noqa: BLE001
                    try:
                        awake.stop()
                    except Exception:  # noqa: BLE001
                        pass
            device = session.device
            # Gate 8E：异常提前退出（任何 failed 状态）兜底清理：
            # 唤醒线程已停 → 若配置允许则 best-effort 关闭元服务 → 尽力 suspend 熄屏。
            # 清理自身全部有超时与异常保护，绝不掩盖 session.error 中的原始报错。
            if session.status == "failed" and device is not None:
                if not connected:
                    # Gate 22A-fix：建连阶段失败时设备本就不可达，任何 hdc 命令都会命中
                    # 断线特征触发自动重连风暴 → 直接跳过关星 / 熄屏收尾，只记一条日志。
                    session.log("连接未建立，跳过关星与熄屏收尾")
                else:
                    try:
                        close_star = False
                        try:
                            if callable(close_star_enabled):
                                close_star = bool(close_star_enabled())
                            else:
                                close_star = bool(options.get("close_star_after_planting", False))
                        except Exception:  # noqa: BLE001 - 读取配置失败按关闭处理
                            close_star = False
                        bundle = star_bundle
                        if not bundle:
                            try:
                                bundle = str(getattr(core.load("farm"), "STAR_BUNDLE",
                                                     DEFAULT_STAR_BUNDLE))
                            except Exception:  # noqa: BLE001
                                bundle = DEFAULT_STAR_BUNDLE
                        # Gate 22A-fix：收尾清理路径禁止底层命令失败后再次自动重连
                        suppress = getattr(device, "set_reconnect_suppressed", None)
                        if callable(suppress):
                            try:
                                suppress(True)
                            except Exception:  # noqa: BLE001
                                pass
                        # Gate 8E 异常退出兜底：仅当勾选「等待时关闭星空」时才关闭元服务；
                        # 无论是否勾选都 best-effort 熄屏（与等待期的「亮屏保持」不同路径）。
                        if power is not None and hasattr(power, "emergency_sleep"):
                            power.emergency_sleep(close_star=close_star, star_bundle=bundle)
                        else:
                            from .power import PowerManager
                            PowerManager(device, session.log).emergency_sleep(
                                close_star=close_star, star_bundle=bundle)
                    except Exception as exc:  # noqa: BLE001 - 清理失败只记日志
                        session.log(f"异常退出清理失败：{type(exc).__name__}: {exc}")
            if device is not None:
                try:
                    device.close()
                except Exception:  # noqa: BLE001
                    pass
            if session.status not in {"failed"}:
                session.status = "stopped"
                if not session.message or session.message == "正在停止":
                    session.message = "已停止"
            session.ended_at = time.time()
            # Gate 8F：任务线程退出且磁盘仍留有 pending → 写「已结束」伴随标记，
            # 下次用户主动启动新任务时清理，不再把历史批次当成当前待确认批次。
            try:
                pending_path = session.data_dir / PENDING_FILE_NAME
                if pending_path.exists():
                    marker = session.data_dir / PENDING_ENDED_MARKER
                    marker.write_text(
                        json.dumps({"ended_at": session.ended_at, "status": session.status},
                                   ensure_ascii=False),
                        encoding="utf-8",
                    )
            except Exception:  # noqa: BLE001 - 标记失败不影响任务收尾
                pass
            session.log(f"任务结束，耗时 {session.ended_at - started:.0f} 秒")

    def _tunnel_address(self, user_id: int) -> str:
        """该用户设备的隧道本地端口 → 127.0.0.1:<port>。"""
        try:
            row = db.q1(
                "SELECT remote_port, local_ip FROM devices"
                " WHERE user_id = ? AND revoked_at = 0 ORDER BY id DESC LIMIT 1",
                (user_id,))
            if not row:
                return ""
            host = row["local_ip"] or "127.0.0.1"
            return f"{host}:{int(row['remote_port'])}"
        except Exception:  # noqa: BLE001
            return ""

    def _farm_options(self, user_id: int, *, device_fp: str = "",
                      screen_size: str = "") -> dict[str, Any]:
        """把配置中心的 farm 模块转成 FarmRunner 参数。

        这是「App/Web 改了配置，执行就用改后的值」的唯一通道。
        """
        try:
            from .. import config_store, farm_config
            device = db.q1(
                "SELECT id FROM devices WHERE user_id = ? AND revoked_at = 0"
                " ORDER BY id DESC LIMIT 1", (user_id,))
            if not device:
                return dict(farm_config.DEFAULTS)
            record = config_store.get(device["id"], "farm", farm_config.DEFAULTS)
            cfg = farm_config.normalize(record.value)
            out = farm_config.runner_kwargs(cfg)
            # Gate 23A-fix：游戏业务运行时强制关闭 cloud_vlm_assist（兼容老库 True）
            out["cloud_vlm_assist"] = False
            # Gate 18A：种子模板统一经 sample_registry 按优先级解析
            info = self._seed_template_info(record, cfg, user_id=user_id,
                                            device_fp=device_fp, screen_size=screen_size)
            out["seed_template"] = info["path"]
            out["seed_template_source"] = info["source"]
            out["seed_template_warning"] = info["warning"]
            out["_farm_config"] = cfg
            return out
        except Exception as exc:  # noqa: BLE001 - 配置读失败不能拦住启动
            return {"crop_name": "", "minutes": 0,
                    "_config_error": f"{type(exc).__name__}: {exc}"}

    def _seed_template_info(self, record: Any, cfg: dict[str, Any], *,
                            user_id: int | None = None, device_fp: str = "",
                            screen_size: str = "") -> dict[str, Any]:
        """解析作物种子模板（设备级 → 全局共享 → 用户存量 → 内置预设 → 预设兜底）。"""
        empty = {"path": "", "source": "none", "warning": "", "sample_id": None}
        try:
            from ..farm_core import crops as crops_mod
            from ..services import sample_registry

            preset_crop = str(cfg.get("crop") or "").strip()
            crop_name = str(cfg.get("custom_name") or preset_crop or "").strip()
            if not crop_name:
                return empty
            info = sample_registry.resolve_seed_template_info(
                int(user_id) if user_id is not None else None,
                crop_name, preset_crop, device_fp=device_fp, screen_size=screen_size)
            if info.get("path"):
                return info
            # 极端兜底：样本字典/存量目录均未命中时，保留 main 的 template_path 旧路径
            if preset_crop:
                data_dir = Path(self.data_root) / str(user_id) if user_id is not None \
                    else Path(self.data_root)
                root = Path(self.assets).parent.parent
                legacy = crops_mod.template_path(root, data_dir, preset_crop)
                if Path(legacy).is_file():
                    info = dict(info)
                    info.update(path=str(legacy), source="legacy_template_path")
            return info
        except Exception as exc:  # noqa: BLE001
            return {"path": "", "source": "error", "warning": f"种子模板解析异常：{exc}",
                    "sample_id": None}

    def _seed_template(self, record: Any, cfg: dict[str, Any],
                       *, user_id: int | None = None, device_fp: str = "",
                       screen_size: str = "") -> str:
        """解析作物种子模板路径；没有就返回空串（FarmRunner 会走视觉识别）。"""
        info = self._seed_template_info(record, cfg, user_id=user_id,
                                        device_fp=device_fp, screen_size=screen_size)
        return str(info.get("path") or "")

    def _device_module(self):
        from . import device as device_module

        return device_module

    def _emit(self, user_id: int, event: str) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(user_id, event)
        except Exception:  # noqa: BLE001 - 通知失败不影响任务
            pass