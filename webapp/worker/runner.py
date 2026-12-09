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

    def _run(self) -> None:
        attempt = 0
        max_attempts = 3 if self.settings.get("auto_recover") else 1
        try:
            address = f"{self.paths['ip']}:{self.device_row['hdc_port']}"
            self.log(f"连接设备 {address}")
            device = Device(self.paths["hdc"], self.paths["ocr"], address, self.paths["data"], self.log)
            device.connect()
            self.log(f"连接成功，屏幕 {device.screen_size}")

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

    def snapshot(self) -> dict:
        return {
            "user_id": self.user_id,
            "state": self.state,
            "error": self.error,
            "started": self.started,
            "settings": self.settings,
            "logs": list(self.logs)[-300:],
        }


class TaskManager:
    def __init__(self) -> None:
        self.sessions: dict[int, TaskSession] = {}
        self._lock = threading.Lock()

    def get(self, user_id: int) -> TaskSession | None:
        return self.sessions.get(user_id)

    def start(self, user_id: int, device_row: dict, settings: dict, paths: dict) -> TaskSession:
        with self._lock:
            old = self.sessions.get(user_id)
            if old and old.state in ("running", "starting"):
                raise RuntimeError("任务已在运行，请先停止")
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
