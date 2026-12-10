"""通知开关必须看用户偏好，而不是启动任务时的种植参数。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from worker.runner import TaskSession


class _Session(TaskSession):
    def __init__(self, prefs_path=None, settings=None):
        self.paths = {"prefs": str(prefs_path) if prefs_path else ""}
        self.settings = settings or {}
        self.user_id = 8
        self.logs = []

    def log(self, message):
        self.logs.append(str(message))


class NotifySwitchTest(unittest.TestCase):
    def _prefs(self, data):
        folder = tempfile.mkdtemp()
        path = Path(folder) / "farm_settings.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_harvest_defaults_off(self):
        self.assertFalse(_Session()._notify_enabled("notify_harvest"))

    def test_exception_events_default_on(self):
        session = _Session()
        for switch in ("notify_planting_blocked", "notify_disconnect", "notify_paused"):
            self.assertTrue(session._notify_enabled(switch), switch)

    def test_prefs_win_over_task_settings(self):
        # 用户只勾了异常：播种/收获必须闭嘴，哪怕任务启动参数里是开着的。
        session = _Session(self._prefs({"notify_harvest": False, "notify_paused": True}),
                           settings={"notify_harvest": True})
        self.assertFalse(session._notify_enabled("notify_harvest"))
        self.assertTrue(session._notify_enabled("notify_paused"))

    def test_disabled_event_sends_nothing(self):
        session = _Session(self._prefs({"notify_harvest": False}))
        with mock.patch("app.notify_hub.emit", return_value=[]) as emit:
            session._notify("harvest", kind="sow", crop="蓝听海", minutes=30)
        emit.assert_not_called()

    def test_enabled_event_uses_friendly_copy(self):
        session = _Session(self._prefs({"notify_planting_blocked": True}))
        sent = []

        def fake_emit(user_id, event, title, text):
            sent.append((event, title, text))
            return []

        with mock.patch("app.notify_hub.emit", side_effect=fake_emit):
            session._notify("blocked", reason="地块定位失败")
        self.assertEqual(len(sent), 1)
        event, title, text = sent[0]
        self.assertEqual(event, "blocked")
        self.assertTrue(title.strip())
        self.assertIn("地块定位失败", text)


if __name__ == "__main__":
    unittest.main()
