"""等待期必须只留计时器：不连手机、不唤醒、不打开元服务、不占并发。

这些用例锁的是「一轮结束 → 休眠 → 到点再开工」这条链的行为契约，
日志里出现过的反复唤醒/反复开关元服务都由它退化而来。
"""
import types
import unittest

from webapp.worker import runner as R


class FakeDevice:
    def __init__(self):
        self.calls = []

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args[:3]))
        return ""

    def connect(self):
        self.calls.append(("connect",))


class FakeEndpoint:
    def __init__(self):
        self.released = 0
        self.ensured = 0

    def release(self):
        self.released += 1
        return True

    def ensure_server(self):
        self.ensured += 1


class FakeStop:
    def __init__(self):
        self.waited = []

    def is_set(self):
        return False

    def wait(self, seconds):
        self.waited.append(seconds)
        return False


def make_runner(**overrides):
    r = object.__new__(R.WebFarmRunner)
    logs = []
    r.logs = logs
    r.log = logs.append
    r.device = FakeDevice()
    r.stop = FakeStop()
    r.paths = {"endpoint": FakeEndpoint()}
    r.sleeping = False
    r.screen_off = True
    r.blink = False
    r.idle_released = False
    r.session = types.SimpleNamespace(waiting=False)
    for key, value in overrides.items():
        setattr(r, key, value)
    return r


class WaitIsPureTimerTest(unittest.TestCase):
    def test_sleeping_wait_releases_link_and_does_not_touch_phone_before_wakeup(self):
        r = make_runner(sleeping=True)
        r.wait(600)
        ep = r.paths["endpoint"]
        # 断开通道，然后到点才重连：连接之前一条手机指令都不该有
        self.assertEqual(1, ep.released)
        self.assertEqual(1, ep.ensured)
        self.assertEqual(("connect",), r.device.calls[0])
        self.assertEqual([600], r.stop.waited)
        self.assertFalse(r.session.waiting)

    def test_waiting_flag_marks_session_as_not_occupying_capacity(self):
        seen = []
        r = make_runner(sleeping=True)
        r.session = types.SimpleNamespace()
        real_wait = r.stop.wait

        def spy(seconds):
            seen.append(getattr(r.session, "waiting", False))
            return real_wait(seconds)

        r.stop.wait = spy
        r.wait(5)
        self.assertEqual([True], seen)

    def test_awake_wait_keeps_old_behaviour(self):
        r = make_runner(sleeping=False)
        r.wait(30)
        self.assertEqual([30], r.stop.waited)
        self.assertEqual(0, r.paths["endpoint"].released)
        self.assertEqual([], r.device.calls)


class WakeCycleTest(unittest.TestCase):
    def test_wake_cycle_wakes_screen_once_instead_of_raising(self):
        r = make_runner(sleeping=True)
        r._wake_cycle()  # 以前这里 AttributeError: _keep_awake
        self.assertFalse(r.sleeping)
        self.assertEqual(("shell", "power-shell", "wakeup"), r.device.calls[0])

    def test_wake_cycle_is_noop_when_already_awake(self):
        r = make_runner(sleeping=False)
        r._wake_cycle()
        self.assertEqual([], r.device.calls)


class CapacityTest(unittest.TestCase):
    def test_waiting_session_does_not_occupy_slot(self):
        waiting = types.SimpleNamespace(state="running", waiting=True)
        running = types.SimpleNamespace(state="running", waiting=False)
        self.assertFalse(R.TaskManager._active_of(waiting))
        self.assertTrue(R.TaskManager._active_of(running))


class RetryDelayTest(unittest.TestCase):
    def test_content_error_waits_a_minute(self):
        class PlotResponseUnconfirmed(Exception):
            pass

        self.assertEqual(60.0, R.retry_delay_seconds(PlotResponseUnconfirmed("x"), 1))

    def test_connection_error_backs_off_gradually(self):
        self.assertEqual(5.0, R.retry_delay_seconds(RuntimeError("connect"), 1))
        self.assertEqual(15.0, R.retry_delay_seconds(RuntimeError("connect"), 3))


if __name__ == "__main__":
    unittest.main()
