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
  - `screen_power_state(device)`：只读电源状态（AWAKE / INACTIVE / SLEEP / DOZE / AOD…）；
  - `probe_device(device, star_bundle)`：非侵入式状态探测（只读电源状态 + dumpLayout，不点按 / 不亮屏）；
  - `wake_defer(device, user_id, star_bundle)`：返回应避让的 (秒数, 运行日志, 状态文案)，无需避让返回 None；
  - `wait_for_turn(...)`：在唤醒 / 接管手机前等待避让条件解除（可配合释放 / 重新申请并发槽位）；
  - `defer_seconds()`：避让复查间隔（默认 180 秒，可由管理员配置 / 环境变量覆盖）。

Gate 14I.1（热修）：真机实测（Mate 80 / API 26）熄屏时 `uitest dumpLayout` 仍返回
`com.ohos.sceneboard`（focused=true），旧逻辑把它当成「用户正在使用手机」而误避让 180 秒。
现在改为双条件判定——**只有「屏幕真实点亮（PowerManagerService Current State = AWAKE）
且前台存在非白名单应用」才避让**：
  - 熄屏 / 休眠（INACTIVE / SLEEP / DOZE / AOD…）→ 直接视为空闲，不避让；
  - 亮屏但前台是桌面、系统 UI、锁屏、星空助手、星空元服务等白名单界面 → 不避让；
  - 电源状态或前台探测失败 → 不避让（fail-open，绝不让任务永久卡在避让里）。
"""
from __future__ import annotations

import os
import re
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

# 只读电源状态查询（PowerManagerService；`-s 3301` 是同一 SystemAbility 的数字别名）。
# 真机实测该查询不会点亮屏幕，可安全用于避让判定。
POWER_DUMP_ARGS = ("shell", "hidumper", "-s", "PowerManagerService", "-a", "-s")
POWER_DUMP_TIMEOUT = 15.0
POWER_STATE_RE = re.compile(r"Current State:\s*([A-Za-z0-9_]+)")
# 只有 AWAKE 才算「屏幕真实点亮」；INACTIVE / SLEEP / DOZE / AOD 等一律视为未点亮。
AWAKE_STATES = frozenset({"AWAKE"})
# 前台白名单：这些界面出现在前台时不算用户占用手机（桌面 / 系统 UI / 锁屏 / 星空系应用）。
FOREGROUND_WHITELIST = frozenset({
    "com.ohos.sceneboard",              # 熄屏时 dumpLayout 返回的桌面 WindowScene
    "com.ohos.sceneboard.desktop",      # 桌面卡片根节点（foreground_bundles 合成别名）
    "com.ohos.systemui",                # 状态栏 / 通知面板 / 音量条
    "com.huawei.hmos.screenlock",       # 锁屏
    "com.ohos.launcher",                # 部分版本的桌面包名
    "com.mozuiapp.sfa",                 # 星空助手（鸿蒙客户端）
    "com.atomicservice.6917586830203553346",  # 鸿蒙星空（元服务）
})

_LOCK = threading.RLock()
_LEASES: dict[int, dict[str, Any]] = {}


# ---------------------------------------------------------------- 避让间隔
def defer_seconds() -> int:
    """避让复查间隔（秒）：Gate 17A 单源化 —— 管理员系统设置（DB 已保存）优先，
    环境变量 SFA_USER_BUSY_DEFER_SECONDS 仅在 DB 未配置时兜底，最后回落默认 180。"""
    try:
        from . import system_settings

        if system_settings.stored("device_user_busy_defer_seconds"):
            value = int(system_settings.get("device_user_busy_defer_seconds",
                                            DEFAULT_DEFER_SECONDS) or 0)
            if value > 0:
                return max(MIN_DEFER_SECONDS, min(MAX_DEFER_SECONDS, value))
    except Exception:  # noqa: BLE001 - 设置读取失败继续按环境变量兜底
        pass
    raw = os.environ.get("SFA_USER_BUSY_DEFER_SECONDS", "").strip()
    if raw:
        try:
            return max(MIN_DEFER_SECONDS, min(MAX_DEFER_SECONDS, int(float(raw))))
        except (TypeError, ValueError):
            pass
    return DEFAULT_DEFER_SECONDS


def user_busy_defer_enabled() -> bool:
    """Gate 16A：手机使用中自动避让总开关（默认开启；读取失败按开启处理）。"""
    try:
        from . import system_settings

        return bool(system_settings.get("device_user_busy_defer_enabled", True))
    except Exception:  # noqa: BLE001 - 设置读取失败保持默认行为
        return True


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
def screen_power_state(device: Any) -> str:
    """只读屏幕电源状态（AWAKE / INACTIVE / SLEEP / DOZE / AOD…）；失败或无法解析返回 ''。

    优先用设备对象注入的 `screen_power_state()`（测试夹具），否则走 hdc 只读查询
    `hidumper -s PowerManagerService -a -s`，从 `Current State: XXX` 行解析。
    任何异常都吞掉返回 ''（调用方按 fail-open 处理，绝不让探测失败卡住任务）。
    """
    if device is None:
        return ""
    getter = getattr(device, "screen_power_state", None)
    if callable(getter):
        try:
            return str(getter() or "").strip().upper()
        except Exception:  # noqa: BLE001 - 探测失败按未知
            return ""
    command = getattr(device, "command", None)
    if not callable(command):
        return ""
    try:
        # check_output=False：电源 dump 里的 Failure: 等字段不代表命令失败，
        # 只有硬失败（rc != 0 / [Fail] / 连接断开）才由 command() 抛出。
        output = command(*POWER_DUMP_ARGS, timeout=POWER_DUMP_TIMEOUT, check_output=False)
    except Exception:  # noqa: BLE001 - hdc 抖动 / 超时 / 未实现命令都按未知
        return ""
    matched = POWER_STATE_RE.search(str(output or ""))
    return matched.group(1).upper() if matched else ""


def probe_device(device: Any, star_bundle: str = "") -> tuple[str, str]:
    """非侵入式探测手机当前状态（只读电源状态 + dumpLayout，绝不点击 / 熄屏）。

    双条件判定（Gate 14I.1）：只有「真实亮屏 + 前台是非白名单应用」才判为 'user'。

    返回 (state, detail)：
      - 'star'    鸿蒙星空独占前台（可继续自动任务）
      - 'locked'  锁屏、熄屏或休眠（可安全唤醒 / 解锁）
      - 'idle'    屏幕点亮，但前台是桌面 / 系统 UI / 锁屏 / 星空助手等白名单界面（不占用）
      - 'user'    屏幕真实点亮且前台存在非白名单应用（用户在刷微信 / 浏览器等，需避让）
      - 'unknown' 探测失败或无法确认屏幕状态（fail-open：不避让，避免任务永久卡死）
    """
    if device is None:
        return "unknown", ""
    # 条件一：必须确认屏幕真实点亮；熄屏 / 休眠直接放行
    power = screen_power_state(device)
    if not power:
        return "unknown", "无法确认屏幕状态"
    if power not in AWAKE_STATES:
        return "locked", f"屏幕未点亮（{power}）"
    # 条件二：屏幕亮着时再看前台是否是非白名单应用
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
    if names <= FOREGROUND_WHITELIST:
        return "idle", "、".join(sorted(names))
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
    # Gate 16A：管理员关闭「手机使用中自动避让」后直接跳过亮屏避让检查，照常执行任务
    if not user_busy_defer_enabled():
        return None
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
    # Gate 21M：等待窗（已关星空）若前台避让探测到用户亲自打开过鸿蒙星空 → 标记库存待校准
    if (bool(getattr(session, "waiting_star_closed", False))
            and not bool(getattr(session, "waiting_star_dirty_noted", False))):
        try:
            state, _detail = probe_device(device, star_bundle)
        except Exception:  # noqa: BLE001 - 探测失败按无介入处理
            state = "unknown"
        if state == "star":
            try:
                from .services import digital_twin

                digital_twin.mark_stock_dirty(int(user_id), reason="wait_user_star")
                log("等待窗检测到用户亲自打开过鸿蒙星空，已标记库存待校准。")
            except Exception:  # noqa: BLE001 - 标记失败不影响避让逻辑
                pass
            try:
                session.waiting_star_dirty_noted = True
            except Exception:  # noqa: BLE001
                pass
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
