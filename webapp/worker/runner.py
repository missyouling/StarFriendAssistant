"""服务端任务引擎：每个用户一条线程跑 FarmRunner，日志与状态留给网页轮询。"""
import threading
import time
from collections import deque
from pathlib import Path

from farm import FarmRunner

from .device import Device

ROOT = Path(__file__).resolve().parents[2]  # ~/sfa
ASSETS = ROOT / "assets"


class TaskSession:
    def __init__(self, user_id: int, device_row: dict, settings: dict, paths: dict):
        self.user_id = user_id
        self.device_row = device_row
        self.settings = settings
        self.paths = paths
        self.stop = threading.Event()
        self.logs = deque(maxlen=800)
        self.state = "starting"
        self.error = ""
        self.started = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True)

    # 给 FarmRunner 的 log 回调
    def log(self, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.logs.append(f"[{ts}] {message}")
        with (self.paths["data"] / "task.log").open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")

    def start(self) -> None:
        self.thread.start()

    def _build(self, device):
        s = self.settings
        return FarmRunner(
            device,
            ASSETS / "farm",
            self.paths["data"],
            s["crop"],
            float(s["minutes"]),
            self.paths["seed_template"],
            self.stop,
            self.log,
            click_interval=float(s.get("interval", 0.6)),
            auto_open=bool(s.get("auto_open", True)),
            device_batch=bool(s.get("device_batch", True)),
            friend_harvest=bool(s.get("friend", False)),
            overlay_when_star_closed=bool(s.get("overlay_when_closed", False)),
            friend_interval_ms=int(s.get("friend_interval_ms", 100)),
            grid_model_beta=bool(s.get("grid_model_beta", False)),
            slow_mode=bool(s.get("slow", False)),
            seedbar_scroll_speed=int(s.get("seedbar_scroll_speed", 600)),
            local_seedbar_model=bool(s.get("local_seedbar_model", False)),
        )

    def _keep_awake(self, device) -> None:
        """云端没人守着手机：唤醒屏幕并把息屏时间拉长，否则一轮跑完就锁屏。"""
        try:
            device.command("shell", "power-shell", "wakeup", check_output=False)
            device.command("shell", "power-shell", "timeout", "-o", "7200000", check_output=False)
            self.log("已唤醒屏幕并把息屏时间临时设为 2 小时。")
        except Exception as exc:
            self.log(f"保持亮屏失败（不影响继续）：{exc}")

    def _awake_watchdog(self, device) -> None:
        """每 45 秒补一次唤醒：鸿蒙的 timeout 覆盖会被系统重置，只设一次不够。"""
        endpoint = self.paths.get("endpoint")
        while not self.stop.is_set() and self.state in ("running", "starting"):
            time.sleep(45)
            try:
                device.command("shell", "power-shell", "wakeup", timeout=15, check_output=False)
                device.command("shell", "power-shell", "timeout", "-o", "7200000", timeout=15,
                               check_output=False)
                if endpoint is not None:
                    endpoint.touch()
            except Exception:
                pass

    def _restore_awake(self, device) -> None:
        try:
            device.command("shell", "power-shell", "timeout", "-r", check_output=False)
        except Exception:
            pass

    def _run(self) -> None:
        attempt = 0
        max_attempts = 3 if self.settings.get("auto_recover") else 1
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
                            tag=f"-{self.user_id}")
            device.connect()
            self.log(f"连接成功，屏幕 {device.screen_size}")
            self._keep_awake(device)
            threading.Thread(target=self._awake_watchdog, args=(device,), daemon=True).start()

            while True:
                attempt += 1
                if max_attempts > 1:
                    self.log(f"第 {attempt}/{max_attempts} 轮")
                runner = self._build(device)
                self.state = "running"
                try:
                    runner.run()
                    self.state = "stopped"
                    self.log("任务已停止")
                    return
                except Exception as exc:
                    if self.stop.is_set() or attempt >= max_attempts:
                        raise
                    self.log(f"本轮异常：{type(exc).__name__}: {exc}；{3} 秒后按「异常后自动恢复」重试")
                    time.sleep(3)
                    try:
                        device.connect()
                    except Exception as conn_exc:
                        self.log(f"重连失败：{conn_exc}")
        except Exception as exc:
            self.state = "error"
            self.error = f"{type(exc).__name__}: {exc}"
            self.log(f"任务异常：{self.error}")
        finally:
            try:
                if device is not None:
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
