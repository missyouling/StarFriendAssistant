"""断点续跑：resume.json 的写入、清理与开机扫描。"""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from worker.runner import TaskManager, TaskSession, WebFarmRunner, pending_resumes


def make_session(data: Path) -> TaskSession:
    """只构造会话对象，不启动线程，专门验落盘逻辑。"""
    return TaskSession(7, {"hdc_port": 1}, {"crop": "x"}, {"data": data})


class ResumeFileTest(unittest.TestCase):
    def test_save_then_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = make_session(Path(tmp))
            session.save_resume(1234.5)
            saved = json.loads((Path(tmp) / "resume.json").read_text(encoding="utf-8"))
            self.assertEqual(1234.5, saved["next_ts"])
            session.clear_resume()
            self.assertFalse((Path(tmp) / "resume.json").exists())

    def test_stop_clears_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = make_session(Path(tmp))
            session.save_resume(0)
            manager = TaskManager()
            manager.sessions[7] = session
            self.assertTrue(manager.stop(7))
            self.assertFalse((Path(tmp) / "resume.json").exists())
            self.assertTrue(session.stop.is_set())


class PendingResumeScanTest(unittest.TestCase):
    def test_reads_records_and_drops_broken_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "7").mkdir()
            (root / "7" / "resume.json").write_text(
                json.dumps({"next_ts": 99}), encoding="utf-8")
            (root / "8").mkdir()
            (root / "8" / "resume.json").write_text("{not json", encoding="utf-8")
            (root / "9").mkdir()  # 没有记录的用户直接跳过

            self.assertEqual([(7, 99.0)], pending_resumes(root))
            self.assertFalse((root / "8" / "resume.json").exists())


class _Device:
    def command(self, *args, **kwargs):
        return ""

    def connect(self):
        return None


class _Session:
    def __init__(self):
        self.waiting = False
        self.saved = []

    def save_resume(self, ts):
        self.saved.append(ts)


class WaitPersistsTest(unittest.TestCase):
    def test_wait_saves_deadline_then_resets(self):
        runner = object.__new__(WebFarmRunner)
        runner.stop = threading.Event()
        runner.sleeping = True
        runner.idle_released = True
        runner.device = _Device()
        runner.paths = {}
        runner.session = _Session()
        runner.log = lambda message: None

        runner.wait(0.05)

        self.assertGreater(runner.session.saved[0], time.time() - 1)  # 先写「几点开工」
        self.assertEqual(0, runner.session.saved[-1])                 # 醒来后回到「随时可跑」
        self.assertFalse(runner.session.waiting)


class HoldUntilResumeTest(unittest.TestCase):
    def test_future_deadline_waits_then_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = make_session(Path(tmp))
            session.resume_at = time.time() + 0.3
            self.assertFalse(session._hold_until_resume())
            self.assertEqual("starting", session.state)
            self.assertFalse(session.waiting)

    def test_stop_while_holding_cancels(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = make_session(Path(tmp))
            session.resume_at = time.time() + 30
            session.stop.set()
            self.assertTrue(session._hold_until_resume())


if __name__ == "__main__":
    unittest.main()
