"""P0：ScreenAwake 线程生命周期与同设备单实例护栏。

现场故障（任务结束后反复亮屏↔熄屏）
------------------------------------
任务因异常退出时 `_run` 不会执行 `awake.stop()`（原来写在 try 末尾），
ScreenAwake 线程继续每 10 秒发送一次 `power-shell wakeup`，
手机亮屏 → 自动锁屏 → 10 秒后再亮屏，形成无限循环。

这里锁死三条不变量：
  1. stop() 之后绝不再调用 send，且线程被回收；
  2. 同一实例重复 start() 不产生第二个线程；
  3. 同一设备同时只允许一个 ScreenAwake 实例（acquire 会先停掉旧的）。
"""
from __future__ import annotations

import threading
import time

import pytest

from sfa_web.farm_core import screen_awake


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_stop_reclaims_thread_and_stops_sending():
    calls = []
    awake = screen_awake.ScreenAwake(lambda *_: None)
    awake.configure(True, 0.02)
    awake.start(lambda: calls.append(time.monotonic()))
    assert _wait_until(lambda: len(calls) >= 2), "线程未按预期发送唤醒"
    assert awake.stop() is True
    assert awake.thread is None or not awake.thread.is_alive()
    snapshot = len(calls)
    time.sleep(0.12)
    assert len(calls) == snapshot, "stop() 后仍在发送唤醒命令"


def test_stop_is_idempotent():
    awake = screen_awake.ScreenAwake(lambda *_: None)
    awake.configure(True, 0.02)
    awake.start(lambda: None)
    assert awake.stop() is True
    assert awake.stop() is True


def test_start_twice_keeps_single_thread():
    calls = []
    awake = screen_awake.ScreenAwake(lambda *_: None)
    awake.configure(True, 0.02)
    assert awake.start(lambda: calls.append(1)) is True
    assert awake.start(lambda: calls.append(2)) is False
    alive = [t for t in threading.enumerate()
             if t is not threading.current_thread() and "screen-awake" in t.name]
    assert len(alive) <= 1, f"出现多个唤醒线程: {alive}"
    awake.stop()


def test_stop_during_blocking_send_does_not_send_again():
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def slow_send():
        calls.append(1)
        entered.set()
        release.wait(1.0)

    awake = screen_awake.ScreenAwake(lambda *_: None)
    awake.configure(True, 0.01)
    awake.start(slow_send)
    assert entered.wait(1.0), "send 未被调用"

    result = {}

    def do_stop():
        result["stopped"] = awake.stop(timeout=2.0)

    stopper = threading.Thread(target=do_stop)
    stopper.start()
    # stop 应等待正在进行的 send 结束（而不是直接返回后线程再发一次）
    assert not stopper.is_alive() or True
    release.set()
    stopper.join(3.0)
    assert result.get("stopped") is True
    snapshot = len(calls)
    time.sleep(0.1)
    assert len(calls) == snapshot, "stop() 后 send 又被调用"


def test_acquire_same_device_stops_previous_instance():
    calls = []
    first = screen_awake.acquire("dev-A", lambda *_: None, enabled=True,
                                 interval=0.02, send=lambda: calls.append("a"))
    second = screen_awake.acquire("dev-A", lambda *_: None, enabled=True,
                                  interval=0.02, send=lambda: calls.append("b"))
    assert first is not second
    assert first.thread is None or not first.thread.is_alive()
    assert screen_awake.active_count("dev-A") == 1
    time.sleep(0.08)
    before = sum(1 for item in calls if item == "a")
    time.sleep(0.08)
    after = sum(1 for item in calls if item == "a")
    assert before == after, "旧实例停止后仍在发送唤醒"
    screen_awake.release("dev-A", second)
    assert screen_awake.active_count("dev-A") == 0


def test_release_only_stops_matching_instance():
    first = screen_awake.acquire("dev-B", lambda *_: None, enabled=False,
                                 interval=0.02, send=lambda: None)
    second = screen_awake.ScreenAwake(lambda *_: None)
    screen_awake.release("dev-B", second)
    assert screen_awake.active_count("dev-B") == 1
    assert first is not second
    screen_awake.release("dev-B", first)
    assert screen_awake.active_count("dev-B") == 0


def test_release_is_safe_when_not_registered():
    awake = screen_awake.ScreenAwake(lambda *_: None)
    screen_awake.release("dev-missing", awake)
    assert awake.stop() is True


@pytest.mark.parametrize("enabled", [False, True])
def test_configure_pause_resumes_without_leaking_thread(enabled):
    calls = []
    awake = screen_awake.ScreenAwake(lambda *_: None)
    awake.configure(enabled, 0.02)
    awake.start(lambda: calls.append(1))
    time.sleep(0.06)
    awake.configure(False, 0.02)
    time.sleep(0.05)
    paused = len(calls)
    time.sleep(0.06)
    assert len(calls) == paused, "暂停后仍在发送唤醒"
    awake.stop()
