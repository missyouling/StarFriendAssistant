"""按需亮熄屏：无人值守种植的省电与准时唤醒。

main 分支靠桌面端手动控制（Windows 定时任务 + 用户自己保持亮屏）。
Web/App 无人值守必须做到：

  执行期（检测/收获/播种/清点）  → 屏幕常亮，ScreenAwake 每 10 秒补一次 wakeup
  等待期（成熟倒计时）          → 暂停 ScreenAwake，主动 suspend 熄屏
  到点前 8 秒                   → 恢复 ScreenAwake → wakeup → 上滑解锁 → 拉起星空

上滑解锁用 `uitest uiInput swipe`，与 Device.swipe 同一套手势。
"""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

# 熄屏后到亮屏的最短间隔，避免频繁开关
MIN_SLEEP_SECONDS = 20
# 到点前多久开始唤醒（要留足解锁 + 拉起星空 + 定位花园的时间）
WAKE_LEAD_SECONDS = 25
# Gate 20E：蓝图引擎已校准单帧感知/东京中转传图 0.8-1.0s，唤醒提前量收窄到 12 秒，
# 使「唤醒 ~10s + 检查前台 ~2s + 首帧截图 ~1.6s」后首帧稳稳落在末株成熟 + 缓冲之后。
BLUEPRINT_WAKE_LEAD_SECONDS = 12.0


class PowerManager:
    """把亮屏/熄屏/解锁封装成可幂等调用的操作。"""

    def __init__(self, device: Any, log: Callable[[str], None],
                 *, awake: Any = None) -> None:
        self.device = device
        self.log = log
        self.awake = awake
        self.asleep = False
        self.last_wake = 0.0
        # Gate 12D：最近一次唤醒的元服务拉起结果（None=未尝试，True=成功，False=失败）
        self.star_launch_ok: bool | None = None

    # ------------------------------------------------------------------ 基础动作
    def wake(self) -> bool:
        """亮屏。返回是否成功发出命令。

        Gate 20A：显式唤醒不套用「刚活跃就跳过」窗口（熄屏后 tconn 探针也会刷新活跃
        时间，若照搬周期唤醒的静默窗口会漏发 wakeup），但会先走会话锁的非阻塞尝试：
        能在锁内直接发出就发，锁被其它命令占用则等待锁后再发，避免并发 hdc。
        """
        try:
            try_send = getattr(self.device, "try_wakeup_command", None)
            if callable(try_send):
                status = try_send(timeout=6, quiet_seconds=0.0)
                if status == "stopped":
                    return False
                if status == "sent":
                    self.asleep = False
                    self.last_wake = time.time()
                    return True
            self.device.command("shell", "power-shell", "wakeup", timeout=6)
            self.asleep = False
            self.last_wake = time.time()
            return True
        except Exception as exc:  # noqa: BLE001 - 唤醒失败要能降级
            self.log(f"亮屏命令失败：{type(exc).__name__}: {exc}")
            return False

    def suspend(self) -> bool:
        """熄屏。手机不支持时会报错，按失败处理但不中断任务。"""
        try:
            self.device.command("shell", "power-shell", "suspend", timeout=6)
            self.asleep = True
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(f"熄屏命令失败（不影响种植）：{type(exc).__name__}: {exc}")
            return False

    def unlock(self) -> bool:
        """上滑解锁。假定手机无锁屏密码。"""
        try:
            size = getattr(self.device, "screen_size", None) or (1280, 2832)
            width, height = int(size[0]), int(size[1])
            # Device.swipe 内部按 box 的 78%→27% 高度上滑，传整屏下半部即可
            self.device.swipe((0, round(height * .22), width, height))
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(f"上滑解锁失败：{type(exc).__name__}: {exc}")
            return False

    def is_locked(self) -> bool:
        """判断是否仍在锁屏：用 uitest dumpLayout 找锁屏特征。"""
        try:
            out = self.device.command("shell", "uitest", "dumpLayout", timeout=20)
            lowered = out.lower()
            return any(marker in lowered for marker in ("lockscreen", "keyguard", "screenlock"))
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 组合动作
    def _ensure_connection(self) -> bool:
        """Gate 12D：唤醒前确保 tconn 会话就绪，避免首条命令撞上 Device not founded。"""
        ensure = getattr(self.device, "ensure_connected", None)
        if not callable(ensure):
            return True
        try:
            ok = bool(ensure())
        except Exception as exc:  # noqa: BLE001 - 连接确认失败仍继续尝试唤醒并告警
            self.log(f"唤醒前 tconn 连接确认异常：{type(exc).__name__}: {exc}")
            return False
        if not ok:
            self.log("唤醒前 tconn 连接确认未成功，将继续尝试唤醒并逐条记录结果。")
        return ok

    def wake_and_unlock(self, *, star_bundle: str = "") -> bool:
        """亮屏 → 等一会 → 上滑 → 确认离开锁屏 → 可选拉起星空。"""
        self.star_launch_ok = None
        self._ensure_connection()
        woke = self.wake()
        if not woke:
            # Gate 12D：首条 wakeup 遇到断连错误时先确保 tconn 再重跑一次唤醒
            self._ensure_connection()
            woke = self.wake()
        time.sleep(1.2)
        if self.is_locked():
            self.log("检测到锁屏，执行上滑解锁")
            self.unlock()
            time.sleep(1.5)
            if self.is_locked():
                self.log("首次上滑未离开锁屏，再试一次")
                self.unlock()
                time.sleep(1.5)
        else:
            # 已经亮屏且未锁屏：仍补一次上滑，避免停在锁屏壁纸上
            self.unlock()
            time.sleep(1.0)
        if star_bundle:
            try:
                output = self.device.command("shell", "aa", "start", "-b", star_bundle,
                                             "-a", "EntryAbility", timeout=20)
                text = str(output or "")
                if "[fail]" in text.lower():
                    self.star_launch_ok = False
                    self.log(f"拉起星空未确认成功（输出含 [Fail]）：{text[:200]}")
                else:
                    self.star_launch_ok = True
            except Exception as exc:  # noqa: BLE001
                self.star_launch_ok = False
                self.log(f"拉起星空失败：{type(exc).__name__}: {exc}")
        return (not self.is_locked()) and woke

    def emergency_sleep(self, *, close_star: bool = False, star_bundle: str = "",
                        timeout: float = 5.0) -> None:
        """异常提前退出时的 best-effort 清理：关闭元服务（若允许）+ 熄屏。

        每步独立 try/except + 超时：隧道已断时只记录一条简明日志，
        绝不向上抛异常，也不改写 session.error 里的原始报错。
        """
        if close_star and star_bundle:
            try:
                self.device.command("shell", "aa", "force-stop", star_bundle, timeout=timeout)
                self.log("异常退出清理：已关闭鸿蒙星空")
            except Exception as exc:  # noqa: BLE001 - 清理失败不得掩盖原始异常
                self.log(f"异常退出清理：关闭鸿蒙星空失败（{type(exc).__name__}: {exc}）")
        try:
            self.device.command("shell", "power-shell", "suspend", timeout=timeout)
            self.asleep = True
            self.log("异常退出清理：已执行熄屏")
        except Exception as exc:  # noqa: BLE001 - 清理失败不得掩盖原始异常
            self.log(f"异常退出清理：熄屏失败（{type(exc).__name__}: {exc}）")

    def enter_wait(self, seconds: float, *, close_star: bool = False,
                   star_bundle: str = "", wake_seconds: float | None = None) -> None:
        """进入等待期：暂停保活 → 可选关闭星空 → 熄屏。

        Gate 9B：`wake_seconds` 为「从现在起真正唤醒手机」的秒数（不含唤醒提前量），
        与 runner 的错峰日志共用同一个最终唤醒时间，避免两行数字自相矛盾。
        Gate 9C：`close_star=False` 时严禁关闭星空、严禁 suspend 熄屏，保持屏幕常亮
        （唤醒线程继续工作），只打印一条等待日志。
        """
        if seconds < MIN_SLEEP_SECONDS:
            self.log(f"等待仅 {seconds:.0f} 秒，保持亮屏不熄")
            return
        if not close_star:
            display = seconds if wake_seconds is None else max(0.0, float(wake_seconds))
            clock = time.strftime("%H:%M:%S", time.localtime(time.time() + display))
            self.log(f"保持亮屏等待，计划 {display:.0f} 秒后检查（约 {clock}），不关闭星空也不熄屏")
            return
        self._pause_awake()
        if close_star and star_bundle:
            try:
                self.device.command("shell", "aa", "force-stop", star_bundle, timeout=15)
                self.log("已关闭鸿蒙星空（等待期省电）")
            except Exception:  # noqa: BLE001
                pass
        if self.suspend():
            display = seconds if wake_seconds is None else max(0.0, float(wake_seconds))
            clock = time.strftime("%H:%M:%S", time.localtime(time.time() + display))
            self.log(f"已熄屏等待，计划 {display:.0f} 秒后唤醒（约 {clock}）")

    def leave_wait(self, *, star_bundle: str = "") -> None:
        """等待结束：恢复保活 → 亮屏解锁 → 拉起星空。"""
        self._resume_awake()
        self.log("等待结束，开始唤醒手机")
        ok = self.wake_and_unlock(star_bundle=star_bundle)
        if not ok:
            self.log("唤醒未完成：仍疑似锁屏或亮屏命令未成功，后续流程将复核界面。")
        elif star_bundle and self.star_launch_ok is False:
            # Gate 12D：aa start 非 0 / 输出含 [Fail] 时绝不静默打「唤醒完成」
            self.log("唤醒完成，但鸿蒙星空元服务未确认拉起（aa start 失败或输出含 [Fail]），"
                     "后续进园将再次尝试拉起。")
        else:
            self.log("唤醒完成")

    # ------------------------------------------------------------------ 保活开关
    def _pause_awake(self) -> None:
        if self.awake is not None:
            try:
                self.awake.configure(False, 10)
            except Exception:  # noqa: BLE001
                pass

    def _resume_awake(self) -> None:
        if self.awake is not None:
            try:
                self.awake.configure(True, 10)
            except Exception:  # noqa: BLE001
                pass
