"""服务端任务引擎：每个用户一条线程跑 FarmRunner，日志与状态留给网页轮询。"""
import json
import os
import re
import threading
import time
from collections import deque
from pathlib import Path

from farm import STAR_BUNDLE, FarmRunner, FarmStopped, runner_next_check_seconds

from .device import Device

ROOT = Path(__file__).resolve().parents[2]  # ~/sfa
ASSETS = ROOT / "assets"
WOL_PORT_BASE = int(os.environ.get("SFA_WOL_PORT_BASE", "31000"))


class WebFarmRunner(FarmRunner):
    """FarmRunner + 「等待时关闭星空」的关闭/拉起编排。

    桌面版的这段编排在 app.py 里（调度模式下一轮一进程），网页端是常驻循环，
    所以把同样的动作挂到每轮播种结束、进入等待之前：
    播种成功 → aa force-stop 元服务 →（可选）恢复悬浮窗 → 等成熟 → 下一轮
    prepare_garden 自动把元服务拉回来。
    """

    close_star = False
    harvest_first = False
    blink = False
    sleeping = False
    notify_hook = None

    def _emit_notify(self, event, title, text=""):
        """转发给会话层的推送实现；没有挂载时静默跳过。"""
        hook = self.notify_hook
        if hook is None:
            return
        hook(event, title, text)

    def run(self):
        expected = getattr(self.device, "device", None)
        first = True
        while not self.stop.is_set():
            try:
                self._wake_cycle()
                if getattr(self, "keep_star_short", False) and not getattr(self, "_said_short", False):
                    self._said_short = True
                    self.log("1/3 分钟短周期作物：等待期留在后台常亮，不关闭元服务。")
                elif getattr(self, "close_star", False) and not getattr(self, "_said_sleep", False):
                    self._said_sleep = True
                    self.log("本轮作物成熟时间较长：播完即休眠（关元服务、关屏锁屏、等待期回收连接）。")
                if not first and expected and hasattr(self.device, "reconnect_expected"):
                    self.device.reconnect_expected(expected)
                    self.log("已确认手机连接。")
                first = False
                harvested, planted = self.run_cycle()
                seconds = 2 if self.retry_soon else runner_next_check_seconds(self, planted)
                if not self.retry_soon:
                    if harvested and not planted:
                        self._emit_notify("harvest", f"已收获 {harvested} 个作物",
                                     f"下一轮检查在 {seconds / 60:.0f} 分钟后。")
                    elif planted:
                        self._emit_notify("harvest", f"已播种 {getattr(self, 'crop_name', '') or '作物'}",
                                     f"预计 {seconds / 60:.0f} 分钟后成熟并检查。")
                deadline = time.monotonic() + seconds
                self.log(f"等待 {seconds:g} 秒后再次检查；可随时暂停。")
                # 采集与休眠的顺序：先采集（元服务还在前台），采集完再关星空；
                # 只开休眠时不采集，只开采集时不休眠。
                if self.friend_harvest and not self.retry_soon:
                    from friend_harvest import FriendHarvester

                    if self.harvest_first:
                        # 采集要按页面走十几步，别让很短的等待把它截断
                        deadline = max(deadline, time.monotonic() + 180)
                    try:
                        FriendHarvester(self).run(deadline)
                    except FarmStopped as exc:
                        if self.stop.is_set():
                            raise
                        # 采集自己停住（额度用完、找不到返回按钮等）：不能把任务一起带走
                        self.log(f"好友采集没跑完：{exc}")
                        self._reset_to_garden()
                    except Exception as exc:
                        self.log(f"好友采集异常：{exc}")
                        self._reset_to_garden()
                if self.close_star and not self.retry_soon:
                    if self.harvest_first and self.friend_harvest and deadline - time.monotonic() < 30:
                        # 采集把等待时间吃掉了：补一段休眠，否则关了立刻又拉起
                        deadline = time.monotonic() + 60
                        self.log("采集结束，补 1 分钟休眠缓冲。")
                    self.close_star_while_waiting()
                self.wait(max(0, deadline - time.monotonic()))
                self._blink_if_needed()
            except FarmStopped as exc:
                if not self.stop.is_set():
                    self.diagnostic(str(exc))
                raise
            except Exception as exc:
                self.diagnostic(str(exc))
                raise

    def _reset_to_garden(self) -> None:
        """采集停在好友页/好友花园时，关掉元服务让下一轮重新拉起，回到自己的花园首页。"""
        try:
            self.device.command("shell", "aa", "force-stop", STAR_BUNDLE, check_output=False)
            time.sleep(1)
            self.log("已重置元服务：下一轮会重新拉起并回到自己的花园。")
        except Exception as exc:
            self.log(f"重置元服务失败（不影响下一轮重试）：{exc}")

    def _enter_sleep(self) -> None:
        """元服务已退出、本轮不再需要屏幕：恢复系统息屏并主动关屏。

        之前只设了 2 小时息屏超时，元服务一退出手机就停在锁屏界面上长亮；
        watchdog 还每 45 秒补一次 wakeup。这里把两件事一起停掉。
        """
        self.sleeping = True
        device = self.device
        if device is None:
            return
        try:
            device.auto_wake_on_dark = False
        except Exception:
            pass
        try:
            device.command("shell", "power-shell", "timeout", "-r", timeout=15, check_output=False)
            device.command("shell", "power-shell", "suspend", timeout=15, check_output=False)
            self.log("已恢复系统息屏并关屏，等待期不会再点亮屏幕。")
        except Exception as exc:
            self.log(f"关屏未确认（不影响下一轮）：{exc}")
        # 关屏后立刻断开本账号 hdc：调试连接会让手机保持唤醒，屏幕一直亮着耗电。
        paths = getattr(self, "paths", None)
        endpoint = (paths or {}).get("endpoint")
        if endpoint is not None:
            try:
                if endpoint.release():
                    try:
                        self.idle_released = True
                    except Exception:
                        pass
                    self.log("已断开本账号 hdc 通道，等待期手机不再被连接唤醒。")
            except Exception as exc:
                self.log(f"断开 hdc 通道失败（不影响下一轮）：{exc}")

    def _wake_cycle(self) -> None:
        """新一轮开始：把上一轮休眠时的关屏动作恢复，需要亮屏的策略再保活。"""
        if not getattr(self, "sleeping", False):
            return
        self.sleeping = False
        device = self.device
        if device is None:
            return
        try:
            device.auto_wake_on_dark = bool(getattr(self, "screen_off", False))
        except Exception:
            pass
        if getattr(self, "screen_off", False):
            self.log("新一轮开始，按熄屏策略继续（不常亮）。")
            return
        self._keep_awake(device)

    def _blink_if_needed(self) -> None:
        """每轮短暂点亮：等待期是熄屏的，检查前把屏幕点亮一小会儿再读界面。"""
        if not self.blink or self.device is None or getattr(self, "sleeping", False):
            return
        try:
            self.device.command("shell", "power-shell", "wakeup", check_output=False)
            time.sleep(2)
            self.log("已点亮屏幕，准备本轮检查。")
        except Exception as exc:
            self.log(f"点亮屏幕失败（不影响继续）：{exc}")

    def close_star_while_waiting(self) -> None:
        try:
            self.device.command("shell", "aa", "force-stop", STAR_BUNDLE, check_output=False)
            self.log("已关闭鸿蒙星空（等待期间省电），下次检查前会自动拉起。")
        except Exception as exc:
            self.log(f"关闭鸿蒙星空失败（不影响继续）：{exc}")
            return
        if self.overlay_when_star_closed:
            try:
                state = self.device.set_overlay_visibility(True)
                self.log(f"星空关闭后悬浮窗：{state}。")
            except Exception as exc:
                self.log(f"悬浮窗恢复未确认：{exc}；种植任务仍会继续。")
        # 关屏必须放在最后：恢复悬浮窗还要用一次设备，先关屏再发指令会把它点亮。
        self._enter_sleep()


HDC_ZH = (
    ("need connect-key? please confirm a device by help info", "命令未绑定设备（hdc 连接已断开）"),
    ("target is connected, repeat operation", "设备已在连接状态"),
    ("executecommand need connect-key", "命令未绑定设备（hdc 连接已断开）"),
    ("execute command need connect-key", "命令未绑定设备（hdc 连接已断开）"),
    ("connect failed", "连接失败"),
    ("send isdead", "连接已失效"),
    ("device not found or connected", "设备已断开"),
    ("executecommand", ""),
    ("[fail]", ""),
    ("no error", ""),
)


def _humanize(text: str) -> str:
    """把异常里残留的 hdc 英文回显换成中文。"""
    out = str(text)
    low = out.lower()
    for key, zh in HDC_ZH:
        if key in low:
            out = re.sub(re.escape(key), zh, out, flags=re.I)
    return out


class TaskSession:
    def __init__(self, user_id: int, device_row: dict, settings: dict, paths: dict):
        self.user_id = user_id
        self.device_row = device_row
        self.settings = settings
        self.paths = paths
        self.stop = threading.Event()
        self.logs = deque(maxlen=800)
        self.state = "starting"
        self.idle_released = False
        self.screen_off = False
        self.blink = False
        self.error = ""
        self.started = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True)

    # 给 FarmRunner 的 log 回调
    LOG_MAX_BYTES = 5 * 1024 * 1024
    LOG_KEEP_LINES = 2000

    def log(self, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.logs.append(f"[{ts}] {message}")
        path = self.paths["data"] / "task.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
            self._trim_log(path)

    def _trim_log(self, path) -> None:
        """日志涨到 5MB 就只留最后 2000 行，长时间挂机不会把磁盘写满。"""
        try:
            if path.stat().st_size <= self.LOG_MAX_BYTES:
                return
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = lines[-self.LOG_KEEP_LINES:]
            tmp = path.with_suffix(".log.tmp")
            tmp.write_text("\n".join(tail) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def start(self) -> None:
        self.thread.start()

    def _live_settings(self) -> dict:
        """每轮都重新读一次偏好文件：好友作物/快速模式/间隔改完立刻生效。"""
        data = {}
        path = self.paths.get("prefs")
        if path:
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
            except Exception:
                data = {}
        s = self.settings
        friend_crop = data.get("friend_crop") or "全部作物"
        if friend_crop != "全部作物":
            # 网页端没有录样本的入口：样本缺失就按「全部作物」跑，别整轮停住
            try:
                from friend_harvest import friend_crop_sample_path

                if not friend_crop_sample_path(self.paths["data"], friend_crop).is_file():
                    friend_crop = "全部作物"
            except Exception:
                friend_crop = "全部作物"
        return {
            "click_interval_ms": float(data.get("interval_ms", s.get("interval", 0.6) * 1000)),
            "device_batch": bool(data.get("device_batch", s.get("device_batch", True))),
            "grid_model_beta": bool(data.get("grid_model_beta", s.get("grid_model_beta", False))),
            "slow_mode": bool(data.get("slow", s.get("slow", False))),
            "local_seedbar_model": bool(data.get("local_seedbar_model", s.get("local_seedbar_model", False))),
            "seedbar_scroll_speed": int(data.get("seedbar_scroll_speed", s.get("seedbar_scroll_speed", 600))),
            "friend_interval_ms": int(data.get("friend_interval_ms", s.get("friend_interval_ms", 100))),
            "friend_fast_mode": bool(data.get("friend_fast_mode", False)),
            "friend_crop": friend_crop,
            "friend_refresh_speed": int(data.get("friend_refresh_speed", 500)),
        }

    def _build(self, device):
        s = self.settings
        runner = WebFarmRunner(
            device,
            ASSETS / "farm",
            self.paths["data"],
            s["crop"],
            float(s["minutes"]),
            self.paths["seed_template"],
            self.stop,
            self.log,
            click_interval=float(s.get("interval", 0.6)),
            auto_open=bool(s.get("auto_open", True) or s.get("close_star")),
            device_batch=bool(s.get("device_batch", True)),
            friend_harvest=bool(s.get("friend", False)),
            overlay_when_star_closed=bool(s.get("overlay_when_closed", False)),
            friend_interval_ms=int(s.get("friend_interval_ms", 100)),
            grid_model_beta=bool(s.get("grid_model_beta", False)),
            slow_mode=bool(s.get("slow", False)),
            seedbar_scroll_speed=int(s.get("seedbar_scroll_speed", 600)),
            local_seedbar_model=bool(s.get("local_seedbar_model", False)),
            settings_provider=self._live_settings,
        )
        runner.paths = self.paths  # 休眠时要拿 endpoint 断 hdc 通道
        runner.harvest_first = bool(s.get("harvest_first", False))
        runner.keep_star_short = False
        # 只有 1 / 3 分钟的向日葵值得留在后台常亮；其它作物播完就休眠：
        # 关元服务 → 关屏锁屏 → 等待期回收 hdc 通道，到点自动拉起再种。
        try:
            minutes = float(s.get("minutes", 0) or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        short = 0 < minutes <= 3
        runner.close_star = (not short) or bool(s.get("close_star", False))
        runner.keep_star_short = short
        runner.notify_hook = self._notify
        return runner

    def _keep_awake(self, device) -> None:
        """云端没人守着手机：唤醒屏幕并把息屏时间拉长，否则一轮跑完就锁屏。"""
        try:
            device.command("shell", "power-shell", "wakeup", check_output=False)
            device.command("shell", "power-shell", "timeout", "-o", "1800000", check_output=False)
            self.log("已唤醒屏幕并把息屏时间临时设为 30 分钟（watchdog 每 45 秒续）。")
        except Exception as exc:
            self.log(f"保持亮屏失败（不影响继续）：{exc}")

    def _awake_watchdog(self, device) -> None:
        """每 45 秒补一次唤醒：鸿蒙的 timeout 覆盖会被系统重置，只设一次不够。"""
        endpoint = self.paths.get("endpoint")
        while not self.stop.is_set() and self.state in ("running", "starting"):
            time.sleep(45)
            # 元服务已退出进入休眠：屏幕必须保持关闭，这里一次都不能点亮
            if getattr(self, "sleeping", False):
                continue
            if getattr(self, "screen_off", False) and not getattr(self, "blink", False):
                # 熄屏托管下不要再把屏幕点亮
                try:
                    device.command("shell", "power-shell", "suspend", timeout=15, check_output=False)
                except Exception:
                    pass
                continue
            # 长等待期通道已回收，别让保活线程把它重新拉起来
            if getattr(self, "idle_released", False):
                continue
            try:
                device.command("shell", "power-shell", "wakeup", timeout=15, check_output=False)
                device.command("shell", "power-shell", "timeout", "-o", "1800000", timeout=15,
                               check_output=False)
                if endpoint is not None:
                    endpoint.touch()
            except Exception:
                pass

    def wait(self, seconds):
        """长等待时把本用户的 hdc server 停掉（frp 隧道常连，手机侧不受影响），到点再拉起。"""
        if getattr(self, "screen_off", False) and self.device is not None:
            # 已关屏就不要再发指令：重复的 shell 会让手机端保活，屏幕也可能被点亮。
            # 只把本账号 hdc 通道断掉（调试连接同样会阻止真正黑屏）。
            release_after = float(os.environ.get("SFA_IDLE_RELEASE_SECONDS", "300"))
        else:
            release_after = float(os.environ.get("SFA_IDLE_RELEASE_SECONDS", "300"))
        endpoint = self.paths.get("endpoint")
        if seconds < release_after or endpoint is None or self.device is None:
            return super().wait(seconds)
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        released = False
        try:
            released = endpoint.release()
        except Exception as exc:
            self.log(f"等待期回收 hdc 通道失败（不影响任务）：{exc}")
        if not released:
            return super().wait(seconds)
        self.idle_released = True
        try:
            self.log(f"等待 {seconds:g} 秒，已回收本账号 hdc 通道省内存（隧道保持，到点自动连回）")
            if self.stop.wait(seconds):
                raise FarmStopped('已暂停。')
        finally:
            self.idle_released = False
        endpoint.ensure_server()
        last_error = None
        for attempt in range(3):
            try:
                self.device.connect()
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                self.log(f"等待后重连第 {attempt + 1} 次未成功：{exc}")
                if attempt < 2:
                    time.sleep(2)
                    try:
                        endpoint.ensure_server()
                    except Exception:
                        pass
        if last_error is not None:
            raise last_error
        self.log("等待结束，已重新连接手机")

    EVENT_SWITCH = {
        "blocked": "notify_planting_blocked",
        "disconnect": "notify_disconnect",
        "paused": "notify_paused",
        "harvest": "notify_harvest",
    }

    def _notify(self, event: str, title: str, text: str = "") -> None:
        """按事件推送到用户配置的外部渠道；失败只记日志，不影响任务。"""
        switch = self.EVENT_SWITCH.get(event)
        if switch and not self.settings.get(switch, True):
            return
        try:
            from app.notify_hub import emit

            for item in emit(self.user_id, event, title, text):
                state = "成功" if item["ok"] else item["msg"]
                self.log(f"推送 {item['kind']}：{state}")
        except Exception as exc:
            self.log(f"推送失败（不影响任务）：{exc}")

    def _sleep_screen(self, device) -> None:
        try:
            device.command("shell", "power-shell", "suspend", timeout=15, check_output=False)
        except Exception as exc:
            self.log(f"息屏失败（不影响继续）：{exc}")

    def _restore_awake(self, device) -> None:
        try:
            device.command("shell", "power-shell", "timeout", "-r", check_output=False)
        except Exception:
            pass

    def _run(self) -> None:
        attempt = 0
        auto_recover = bool(self.settings.get("auto_recover"))
        # 云端任务要扛住手机断网：给一个时间窗持续重连，而不是失败 3 次就退出。
        # 白天 30 分钟，凌晨 0-7 点按 2 小时算（夜里手机断网往往更久）。
        night = time.localtime().tm_hour < 7
        default_window = "120" if night else "30"
        recover_window = float(os.environ.get("SFA_RECONNECT_MINUTES", default_window)) * 60
        recover_deadline = None
        device = None
        endpoint = self.paths.get("endpoint")
        try:
            address = f"{self.paths['ip']}:{self.device_row['hdc_port']}"
            if endpoint is not None:
                endpoint.ensure_server()
                self.log(f"已为本账号启动独立 hdc 通道（端口 {endpoint.port}）")
            self.log(f"连接设备 {address}")
            device = Device(self.paths["hdc"], self.paths["ocr"], address, self.paths["data"], self.log,
                            env=endpoint.env if endpoint else None,
                            lock=endpoint.lock if endpoint else None,
                            tag=f"-{self.user_id}",
                            wol_port=WOL_PORT_BASE + self.user_id % 500)
            device.connect()
            self.log(f"连接成功，屏幕 {device.screen_size}")
            mode = str(self.settings.get("screen_mode") or "").lower()
            if mode not in ("awake", "off", "blink"):
                mode = "off" if self.settings.get("screen_off") else "awake"
            self.screen_off = mode in ("off", "blink")
            self.blink = mode == "blink"
            if self.screen_off:
                device.auto_wake_on_dark = True
                self._sleep_screen(device)
                self.log("屏幕策略：等待期熄屏，元服务照常截图与点击。"
                         if mode == "off" else "屏幕策略：等待期熄屏，每轮检查前短暂点亮。")
            else:
                self._keep_awake(device)
            threading.Thread(target=self._awake_watchdog, args=(device,), daemon=True).start()

            while True:
                attempt += 1
                self.log(f"第 {attempt} 轮")
                runner = self._build(device)
                self.state = "running"
                try:
                    runner.run()
                    self.state = "stopped"
                    self.log("任务已停止")
                    return
                except Exception as exc:
                    if self.stop.is_set() or not auto_recover:
                        raise
                    now = time.monotonic()
                    if recover_deadline is None:
                        recover_deadline = now + recover_window
                    left = int(recover_deadline - now)
                    if left <= 0:
                        self.state = "stopped"
                        self.log(f"已连续重连 {recover_window / 60:.0f} 分钟仍未恢复，任务已暂停；"
                                 "手机恢复后在「自动种植」页点一次开始就能续跑")
                        self._notify("paused", "任务已暂停",
                                     f"连续重连 {recover_window / 60:.0f} 分钟仍未恢复，请在网页端重新开始。")
                        return
                    delay = min(60, 3 * attempt)
                    self.log(f"本轮异常：{type(exc).__name__}: {exc}；{delay} 秒后重连（恢复窗口剩 {left} 秒）")
                    time.sleep(delay)
                    try:
                        device.connect()
                        self.log("已重新连接手机，继续本轮任务")
                        recover_deadline = None
                    except Exception as conn_exc:
                        self.log(f"重连失败：{conn_exc}")
        except Exception as exc:
            self.state = "error"
            self.error = _humanize(f"{type(exc).__name__}：{exc}")
            self.log(f"任务异常：{self.error}")
            text = str(exc)
            offline = any(key in text for key in ("连接", "connect", "HDC", "hdc", "超时", "timeout"))
            self._notify("disconnect" if offline else "blocked",
                         "手机连接异常" if offline else "种植受阻", self.error)
        finally:
            try:
                if device is not None:
                    if getattr(self, "screen_off", False):
                        self._sleep_screen(device)
                    else:
                        self._restore_awake(device)
            except Exception:
                pass

    def snapshot(self) -> dict:
        return {
            "user_id": self.user_id,
            "state": self.state,
            "error": self.error,
            "started": self.started,
            "settings": self.settings,
            "logs": list(self.logs)[-300:],
        }


class ServerBusy(RuntimeError):
    """并发任务已满：直接告诉用户排队，而不是全部一起跑拖死机器。"""


class TaskManager:
    ACTIVE = ("starting", "running", "stopping")
    def __init__(self) -> None:
        self.sessions: dict[int, TaskSession] = {}
        self._lock = threading.Lock()

    # ---------- 名额 ----------
    @staticmethod
    def _active_of(session: TaskSession) -> bool:
        return session.state in TaskManager.ACTIVE

    def active_count(self) -> int:
        return sum(1 for s in self.sessions.values() if self._active_of(s))

    def capacity(self) -> dict:
        from . import limits

        running = self.active_count()
        return {"max": limits.MAX_TASKS, "running": running,
                "left": max(0, limits.MAX_TASKS - running)}

    def get(self, user_id: int) -> TaskSession | None:
        return self.sessions.get(user_id)

    def start(self, user_id: int, device_row: dict, settings: dict, paths: dict) -> "TaskSession":
        from . import limits

        with self._lock:
            old = self.sessions.get(user_id)
            if old and self._active_of(old):
                raise RuntimeError("任务已在运行，请先停止")
            # 顺手清理早就结束的会话，避免几十个用户的日志一直挂在内存里
            for uid, s in list(self.sessions.items()):
                if not self._active_of(s) and time.time() - s.started > 3600:
                    self.sessions.pop(uid, None)
            running = sum(1 for s in self.sessions.values() if self._active_of(s))
            if running >= limits.MAX_TASKS:
                raise ServerBusy(
                    f"服务器繁忙：同时最多 {limits.MAX_TASKS} 个任务在跑（当前 {running} 个），"
                    "请过几分钟再启动")
            session = TaskSession(user_id, device_row, settings, paths)
            self.sessions[user_id] = session
            session.start()
            return session

    def stop(self, user_id: int) -> bool:
        session = self.sessions.get(user_id)
        if not session:
            return False
        session.stop.set()
        session.state = "stopping"
        session.log("收到停止指令")
        return True


manager = TaskManager()
