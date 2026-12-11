"""手动暂停必须干净收场：不报错、不发邮件、不吃并发名额、不再唤醒手机。"""
import threading
import types
import unittest
from unittest import mock

from worker import runner as runner_mod
from worker.runner import TaskManager, TaskSession


class _FakeSession:
    def __init__(self, state="running", alive=True):
        self.stop = threading.Event()
        self.state = state
        self.error = "FarmStopped：已暂停。"
        self.logs = []
        self.resume_cleared = False
        self._alive = alive
        self.thread = types.SimpleNamespace(is_alive=lambda: self._alive)

    def clear_resume(self):
        self.resume_cleared = True

    def log(self, message):
        self.logs.append(message)


class StopCleanTest(unittest.TestCase):
    def test_dead_but_stopping_session_is_finalised(self):
        manager = TaskManager()
        session = _FakeSession(state="stopping", alive=False)
        manager.sessions[8] = session
        self.assertTrue(manager.stop(8))
        self.assertEqual(session.state, "stopped")
        self.assertEqual(session.error, "")
        self.assertTrue(session.resume_cleared)
        self.assertIn("任务已停止（手动）", session.logs)

    def test_live_session_is_joined_then_stopped(self):
        manager = TaskManager()
        session = _FakeSession(state="running", alive=True)

        def worker_run():
            # 与真实 _run 的停止分支一致：状态落地、错误清空
            session.stop.wait()
            session.state = "stopped"
            session.error = ""

        worker = threading.Thread(target=worker_run)
        worker.start()
        session.thread = worker
        manager.sessions[8] = session
        self.assertTrue(manager.stop(8))
        self.assertFalse(worker.is_alive())
        self.assertEqual(session.state, "stopped")
        self.assertEqual(session.error, "")

    def test_watchdog_does_not_wake_after_stop(self):
        session = TaskSession.__new__(TaskSession)
        session.stop = threading.Event()
        session.state = "running"
        session.sleeping = False
        session.waiting = False
        session.paths = {}
        calls = []

        class Device:
            def ensure_awake(self):
                calls.append(1)
                return True

        def fake_sleep(_seconds):
            session.stop.set()

        with mock.patch.object(runner_mod.time, "sleep", side_effect=fake_sleep):
            session._awake_watchdog(Device())
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
