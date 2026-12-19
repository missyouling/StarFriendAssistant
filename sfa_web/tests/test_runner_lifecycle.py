"""P0：任务退出（异常 / 停止 / 正常结束）后不得再有任何唤醒命令。

根因：`adapter/runner.py` 的 `awake.stop()` 只写在 try 块末尾，
一旦 `run_scheduled_cycle` 抛异常（FarmStopped / FarmNeedsReview / 设备错误），
线程直接跳到 except/finally，ScreenAwake 线程泄漏并每 10 秒继续 `power-shell wakeup`，
任务已结束锁屏后手机被反复点亮。

测试用可编排的假设备/假 FarmRunner，配合真实的 ScreenAwake 模块：
  · 缩短唤醒间隔（0.05s）让泄漏在 0.3s 内必现；
  · 断言 `_run` 返回后没有任何新的 hdc / power-shell 命令；
  · 断言唤醒线程已不在运行。
"""
from __future__ import annotations

import importlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from sfa_web.adapter import runner as runner_module


class RecordingDevice:
    instances: list[RecordingDevice] = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.stop = kwargs.get("stop")
        self.target = None
        self.screen_size = (1280, 2832)
        self.device = "127.0.0.1:10002"
        self.calls: list[tuple] = []
        self.closed = False
        RecordingDevice.instances.append(self)

    def connect(self):
        self.target = "127.0.0.1:10002"
        return self.target

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if self.closed:
            raise InterruptedError("设备已关闭")
        if self.stop is not None and self.stop.is_set():
            raise InterruptedError("任务已停止")
        return ""

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None

    def swipe(self, _box):
        return ""

    def screenshot(self, *args, **kwargs):
        raise AssertionError("生命周期测试不应截图")


class FakeRunner:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.data = Path(args[2]) if len(args) > 2 else Path("/tmp")
        self.crop_name = args[3] if len(args) > 3 else "黄色向日葵"
        self.minutes = args[4] if len(args) > 4 else 1
        self.stop = args[6] if len(args) > 6 else threading.Event()
        self.log = args[7] if len(args) > 7 else (lambda *_: None)
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self.vision = SimpleNamespace(seedbar_positions=None)

    def set_phase_hook(self, _hook):
        return None


def _install(monkeypatch, *, cycle):
    """把 core.load 换成假 farm + 真实 screen_awake，并缩短唤醒间隔。"""
    real_awake = importlib.import_module("sfa_web.farm_core.screen_awake")
    recorded: list = []

    class TrackingScreenAwake(real_awake.ScreenAwake):
        def __init__(self, log):
            super().__init__(log)
            recorded.append(self)

        def configure(self, enabled, interval):
            super().configure(enabled, 0.05)

    monkeypatch.setattr(real_awake, "ScreenAwake", TrackingScreenAwake)
    fake_farm = SimpleNamespace(
        FarmRunner=FakeRunner,
        PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=lambda runner, planted: 3600,
    )

    def fake_load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return real_awake
        raise AssertionError(f"未预期模块 {name}")

    monkeypatch.setattr(runner_module.core, "load", fake_load)
    monkeypatch.setattr(runner_module.TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=RecordingDevice))
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options",
                        lambda self, _uid: {"crop_name": "黄色向日葵", "minutes": 1})
    monkeypatch.setattr(runner_module.TaskManager, "_tunnel_address",
                        lambda self, _uid: "127.0.0.1:10002")
    RecordingDevice.instances.clear()
    return real_awake, recorded


def _session(tmp_path: Path):
    return runner_module.TaskSession(user_id=7, data_dir=tmp_path)


def test_exception_exit_stops_screen_awake_and_sends_nothing_more(tmp_path, monkeypatch):
    """FarmStopped / 任意异常退出后，不得再有 wakeup 命令。"""
    from sfa_web.farm_core.farm import FarmStopped

    def cycle(_runner):
        raise FarmStopped("模拟异常结束")

    real_awake, recorded = _install(monkeypatch, cycle=cycle)
    session = _session(tmp_path)
    manager = runner_module.TaskManager(data_root=tmp_path)

    manager._run(session, {"address": "127.0.0.1:10002"})
    assert session.status in {"stopped", "failed"}
    device = RecordingDevice.instances[-1]
    assert device.closed is True
    assert recorded, "ScreenAwake 未被创建"
    assert recorded[-1].thread is None or not recorded[-1].thread.is_alive(), \
        "异常退出后 ScreenAwake 线程仍存活"
    assert real_awake.active_count("127.0.0.1:10002") == 0

    snapshot = len(device.calls)
    time.sleep(0.25)
    assert len(device.calls) == snapshot, \
        f"任务结束后仍有 hdc 命令: {device.calls[snapshot:]}"
    wakeups = [c for c in device.calls[snapshot:] if "wakeup" in c or "suspend" in c]
    assert wakeups == []


def test_device_not_ready_exit_sends_nothing_more(tmp_path, monkeypatch):
    """设备连接阶段异常同样必须回收唤醒线程。"""
    from sfa_web.adapter.device import DeviceNotReady

    def cycle(_runner):
        return 0, 0

    real_awake, recorded = _install(monkeypatch, cycle=cycle)

    def broken_connect(self):
        raise DeviceNotReady("模拟连接失败")

    monkeypatch.setattr(RecordingDevice, "connect", broken_connect)
    session = _session(tmp_path)
    manager = runner_module.TaskManager(data_root=tmp_path)
    manager._run(session, {"address": "127.0.0.1:10002"})
    assert session.status == "failed"
    assert not recorded, "连接失败时不应启动唤醒线程"
    assert real_awake.active_count("127.0.0.1:10002") == 0


def test_stop_during_wait_does_not_wake_phone(tmp_path, monkeypatch):
    """等待期被停止：只退出，不执行 leave_wait 的亮屏/解锁命令。"""
    real_awake, recorded = _install(monkeypatch, cycle=lambda runner: (0, 16))
    session = _session(tmp_path)

    def cycle(runner):
        runner.observed_maturity_at = time.time() + 90
        threading.Timer(0.15, session.stop.set).start()
        return 0, 16

    # 覆盖 fake_farm.run_scheduled_cycle
    import sfa_web.adapter.runner as rm
    original_load = rm.core.load

    def load_with_cycle(name):
        module = original_load(name)
        if name == "farm":
            module = SimpleNamespace(**vars(module))
            module.run_scheduled_cycle = cycle
            # Gate 9D：60 秒内免熄屏原地连做，本用例验证熄屏等待期停止 → 用 90 秒
            module.runner_next_check_seconds = lambda runner, planted: 90
        return module

    monkeypatch.setattr(rm.core, "load", load_with_cycle)
    manager = runner_module.TaskManager(data_root=tmp_path)
    # Gate 9C：本用例验证熄屏等待期停止不唤醒，显式勾选「等待时关闭星空」
    monkeypatch.setattr(runner_module.TaskManager, "_farm_options",
                        lambda self, _uid: {"crop_name": "黄色向日葵", "minutes": 1,
                                            "close_star_after_planting": True})
    manager._run(session, {"address": "127.0.0.1:10002"})

    device = RecordingDevice.instances[-1]
    assert session.status in {"stopped", "failed"}
    assert recorded[-1].thread is None or not recorded[-1].thread.is_alive()
    assert real_awake.active_count("127.0.0.1:10002") == 0
    # 进入等待后先 suspend；停止后绝不能再出现 wakeup
    calls = list(device.calls)
    suspend_at = max(i for i, c in enumerate(calls) if "suspend" in c)
    assert [c for c in calls[suspend_at:] if "wakeup" in c] == [], \
        f"停止后仍发送唤醒: {calls[suspend_at:]}"
    snapshot = len(device.calls)
    time.sleep(0.2)
    assert len(device.calls) == snapshot
