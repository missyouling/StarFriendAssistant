"""断线重连的边界：不要把「读不到界面」当成锁屏，也不要丢 target 后继续点。"""
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from worker import runner as runner_mod
from worker.device import Device, DeviceNotReady
from worker.runner import TaskManager


class DeviceTransportTest(unittest.TestCase):
    def test_transport_error_clears_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = Device("hdc", "ocr", "127.0.0.1:10010", Path(tmp))
            dev.device = "127.0.0.1:10010"
            fake = types.SimpleNamespace(
                stdout="[Fail]ExecuteCommand need connect-key? please confirm a device by help info",
                stderr="",
            )
            with mock.patch("worker.device.subprocess.run", return_value=fake):
                with self.assertRaises(RuntimeError):
                    dev.command("shell", "echo", "ok")
            self.assertIsNone(dev.device)

    def test_layout_failure_is_not_locked(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = Device("hdc", "ocr", "127.0.0.1:10010", Path(tmp))
            with mock.patch.object(dev, "window_layout", side_effect=RuntimeError("断线")):
                with self.assertRaises(DeviceNotReady):
                    dev.is_locked()
                self.assertFalse(dev.ensure_awake())


class _OldSession:
    def __init__(self):
        self.state = "stopping"
        self.stop = threading.Event()
        self.error = ""
        self.logs = []
        self.started = 0
        self.thread = threading.Thread(target=self.stop.wait, daemon=True)
        self.resume_cleared = False

    def log(self, message):
        self.logs.append(message)

    def clear_resume(self):
        self.resume_cleared = True


class StartAfterStopTest(unittest.TestCase):
    def test_start_waits_for_stopping_thread(self):
        manager = TaskManager()
        old = _OldSession()
        old.thread.start()
        old.stop.set()
        manager.sessions[8] = old
        with mock.patch.object(runner_mod.TaskSession, "start", lambda self: None):
            session = manager.start(8, {"hdc_port": 10010, "node_name": "frp"},
                                    {"crop": "x"}, {"data": Path(tempfile.gettempdir())})
        self.assertIsNot(session, old)
        self.assertEqual("starting", session.state)


class TunnelHintTest(unittest.TestCase):
    def test_tunnel_online_uses_device_port(self):
        runner = object.__new__(runner_mod.WebFarmRunner)
        runner.device_row = {"node_name": "frp", "hdc_port": 10010}
        with mock.patch("worker.runner.socket.create_connection") as connect:
            connect.return_value.__enter__.return_value = object()
            self.assertTrue(runner._tunnel_online())
        connect.assert_called_once_with(("127.0.0.1", 10010), timeout=0.8)

    def test_non_frp_device_skips_tunnel_probe(self):
        runner = object.__new__(runner_mod.WebFarmRunner)
        runner.device_row = {"node_name": "wireguard", "hdc_port": 10010}
        self.assertTrue(runner._tunnel_online())


if __name__ == "__main__":
    unittest.main()
