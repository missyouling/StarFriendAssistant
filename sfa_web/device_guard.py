"""Gate 14I：手机操作三层优先级调度（用户操作 > HDC 主动调试 > 定时自动任务）。

为什么需要：
  自动任务到期唤醒手机时会点亮屏幕、上滑解锁、拉起鸿蒙星空并点击；
  若此刻用户正在刷微信 / 浏览器，或管理员正在做设备体检 / 标定 / 截图，
  就会抢屏打扰用户，或与并发的 hdc 命令撞车（ExecuteCommand need connect-key / 截图失败）。

三层优先级：
  1. 用户正在使用手机（屏幕亮起且前台不是「鸿蒙星空」也不是锁屏 / 熄屏）—— 最高；
  2. 主动 HDC 调试（体检 / 页面基准识别 / 标定 / 采集图标 / 模板读取）—— 次之（租约锁）；
  3. 定时自动种植 / 订单任务 —— 最低（仅在前两者空闲时唤醒接管手机）。

公开接口：
  - `debug_lease(user_id, owner)`：主动 HDC 操作上下文管理器（按设备 / 用户维度租约，支持并发计数与 TTL 兜底）；
  - `probe_device(device, star_bundle)`：非侵入式前台探测（只读 dumpLayout，不点按 / 不亮屏）；
  - `wake_defer(device, user_id, star_bundle)`：返回应避让的 (秒数, 运行日志, 状态文案)，无需避让返回 None；
  - `wait_for_turn(...)`：在唤醒 / 接管手机前等待避让条件解除（可配合释放 / 重新申请并发槽位）；
  - `defer_seconds()`：避让复查间隔（默认 180 秒，可由管理员配置 / 环境变量覆盖）。
"""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

DEFAULT_DEFER_SECONDS = 180
MIN_DEFER_SECONDS = 30
MAX_DEFER_SECONDS = 1800
# HDC 主动调试租约的单次等待间隔（租约一般几秒内结束，循环复查即可）
LEASE_RECHECK_SECONDS = 8
# 租约最长期限（兜底：调用方异常退出时租约自动过期，避免自动任务永久避让）
DEFAULT_LEASE_TTL = 300.0

_LOCK = threading.RLock()
_LEASES: dict[int, dict[str, Any]] = {}


# ---------------------------------------------------------------- 避让间隔
def defer_seconds() -> int:
    """避让复查间隔（秒）：环境变量 > 管理员系统设置 > 默认 180。"""
    raw = os.environ.get("SFA_USER_BUSY_DEFER_SECONDS", "").strip()
    if raw:
        try:
            return max(MIN_DEFER_SECONDS, min(MAX_DEFER_SECONDS, int(float(raw))))
        except (TypeError, ValueError):
            pass
    try:
        from . import system_settings

        value = int(system_settings.get("device_user_busy_defer_seconds",
                                        DEFAULT_DEFER_SECONDS) or 0)
        if value > 0:
            return max(MIN_DEFER_SECONDS, min(MAX_DEFER_SECONDS, value))
    except Exception:  # noqa: BLE001 - 设置读取失败按默认
        pass
    return DEFAULT_DEFER_SECONDS


# ---------------------------------------------------------------- HDC 主动调试租约
def _purge_expired(now: float | None = None) -> None:
    stamp = time.monotonic() if now is None else now
    for uid in list(_LEASES.keys()):
        item = _LEASES.get(uid)
        if item is None:
            continue
        if item["count"] <= 0 or stamp >= float(item.get("expires_at") or 0):
            _LEASES.pop(uid, None)


@contextmanager
def debug_lease(user_id: int, owner: str = "HDC 主动调试",
                *, ttl: float = DEFAULT_LEASE_TTL) -> Iterator[None]:
    """声明高优先级 HDC 调试租约（按用户 / 设备维度）。

    定时自动任务在唤醒前检测到租约活跃会自动避让等待；租约带 TTL，调用方异常中断也会自动过期。
    """
    uid = int(user_id or 0)
    label = str(owner or "HDC 主动调试")[:40]
    now = time.monotonic()
    with _LOCK:
        _purge_expired(now)
        item = _LEASES.get(uid)
        if item is None:
            _LEASES[uid] = {"owner": label, "count": 1, "since": now,
                            "expires_at": now + max(1.0, float(ttl))}
        else:
            item["owner"] = label
            item["count"] = int(item.get("count") or 0) + 1
            # 并发租约续期：按最新一次调用重新计算过期时间
            item["expires_at"] = max(float(item.get("expires_at") or now), now + max(1.0, float(ttl)))
    try:
        yield
    finally:
        with _LOCK:
            item = _LEASES.get(uid)
            if item is not None:
                item["count"] = max(0, int(item.get("count") or 0) - 1)
                if item["count"] <= 0:
                    _LEASES.pop(uid, None)


def lease_active(user_id: int) -> dict[str, Any] | None:
    """当前活跃的 HDC 调试租约（过期自动清理）；无租约返回 None。"""
    uid = int(user_id or 0)
    with _LOCK:
        _purge_expired()
        item = _LEASES.get(uid)
        return dict(item) if item else None


def lease_owner(user_id: int) -> str:
    item = lease_active(user_id)
    return str(item.get("owner") or "HDC 主动调试") if item else ""


def reset_leases() -> None:
    """测试用：清空全部租约。"""
    with _LOCK:
        _LEASES.clear()


# ---------------------------------------------------------------- 用户使用中探测
def probe_device(device: Any, star_bundle: str = "") -> tuple[str, str]:
    """非侵入式探测手机当前状态（只读 dumpLayout，绝不 wake / 点击 / 熄屏）。

    返回 (state, detail)：
      - 'star'    鸿蒙星空独占前台（可继续自动任务）
      - 'locked'  锁屏或熄屏（可安全唤醒 / 解锁）
      - 'user'    屏幕亮起且前台是其他应用（用户在刷微信 / 浏览器 / 桌面等，需避让）
      - 'unknown' 探测失败（保守处理：不避让，避免任务永久卡死）
    """
    if device is None:
        return "unknown", ""
    try:
        bundles = device.foreground_bundles()
    except Exception as exc:  # noqa: BLE001 - 锁屏 / 熄屏 / hdc 抖动统一归为探测结果
        text = f"{type(exc).__name__}: {exc}"
        lowered = text.lower()
        if "锁屏" in text or "screenlock" in lowered or "lockscreen" in lowered \
                or "keyguard" in lowered:
            return "locked", "锁屏或熄屏"
        return "unknown", text[:160]
    names = {str(item).strip() for item in (bundles or set()) if str(item).strip()}
    if not names:
        return "unknown", "未识别到前台应用"
    if star_bundle and names == {star_bundle}:
        return "star", star_bundle
    return "user", "、".join(sorted(names))


def wake_defer(device: Any, user_id: int, star_bundle: str = "") -> tuple[int, str, str] | None:
    """自动任务唤醒 / 接管手机前的避让判定。

    返回 (延后秒数, 运行日志文案, 任务状态文案)；无需避让返回 None。
    """
    lease = lease_active(user_id)
    if lease is not None:
        owner = str(lease.get("owner") or "HDC 主动调试")
        wait_s = LEASE_RECHECK_SECONDS
        return (
            wait_s,
            f"检测到主动 HDC 调试操作（{owner}）进行中，自动任务主动避让，延后 {wait_s} 秒后复查",
            "等待主动 HDC 调试结束…",
        )
    state, detail = probe_device(device, star_bundle)
    if state != "user":
        return None
    wait_s = defer_seconds()
    return (
        wait_s,
        f"检测到手机正在使用中（当前前台：{detail}），自动任务主动避让，延后 {wait_s} 秒后复查",
        f"检测到手机正在使用中，自动任务已避让，约 {wait_s} 秒后复查",
    )


def wait_for_turn(
    device: Any,
    user_id: int,
    star_bundle: str,
    session: Any,
    *,
    release: Callable[[], None] | None = None,
    acquire: Callable[[], bool] | None = None,
    logger: Callable[[str], None] | None = None,
) -> bool:
    """若需要避让则等待直到条件解除；返回 False 表示任务已被停止（或槽位申请失败）。

    - `release` / `acquire`：避让等待期间释放并发槽位、条件解除后重新申请（避免占着名额空等）；
    - 每次避让都会写入清晰中文日志，并把 `session.phase / message / wake_at` 置为等待态；
    - 不计入任务异常、不发告警邮件。
    """
    log = logger or getattr(session, "log", None) or (lambda _text: None)
    stop = getattr(session, "stop", None)
    while True:
        if stop is not None and stop.is_set():
            return False
        info = wake_defer(device, user_id, star_bundle)
        if info is None:
            return True
        wait_s, log_line, message = info
        if release is not None:
            try:
                release()
            except Exception:  # noqa: BLE001
                pass
        try:
            log(log_line)
        except Exception:  # noqa: BLE001 - 日志失败不影响避让
            pass
        try:
            session.phase = "waiting"
            session.message = message
            session.wake_at = int(time.time() + wait_s)
        except Exception:  # noqa: BLE001
            pass
        wait_fn = getattr(stop, "wait", None) if stop is not None else None
        if callable(wait_fn):
            if wait_fn(max(0.0, float(wait_s))):
                return False
        else:
            time.sleep(max(0.0, float(wait_s)))
        try:
            session.wake_at = 0
        except Exception:  # noqa: BLE001
            pass
        if acquire is not None:
            try:
                ok = bool(acquire())
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                return False
