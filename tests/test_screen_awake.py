import threading
import unittest
from unittest.mock import patch

import app
from screen_awake import ScreenAwake


class ScreenAwakeTests(unittest.TestCase):
    def test_enable_change_and_disable_while_running(self):
        sent = threading.Event()
        calls = []
        awake = ScreenAwake(lambda msg: None)
        def send():
            calls.append(1)
            sent.set()
        awake.start(send)
        try:
            self.assertFalse(sent.wait(.05))
            awake.configure(True, 10)
            self.assertTrue(sent.wait(1))
            sent.clear()
            awake.configure(True, 20)
            self.assertTrue(sent.wait(1))
            awake.configure(False, 20)
            sent.clear()
            self.assertFalse(sent.wait(.05))
            self.assertEqual(len(calls), 2)
        finally:
            awake.stop()

    def test_wake_uses_explicit_target(self):
        device = app.Device('hdc', 'ocr')
        with patch.object(app.Device, 'command', return_value='') as command:
            app.wake_selected_device(device, '192.168.1.2:1234')
        self.assertEqual(command.call_args.args, ('shell', 'power-shell', 'wakeup'))
        with patch('app.subprocess.run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = ''
            run.return_value.stderr = ''
            app.wake_selected_device(device, '192.168.1.2:1234')
        self.assertEqual(run.call_args.args[0][:3], ['hdc', '-t', '192.168.1.2:1234'])

    def test_failed_wakeup_is_logged_and_retried(self):
        logs, retried = [], threading.Event()
        awake = ScreenAwake(logs.append)
        def send():
            if not logs: raise RuntimeError('断线')
            retried.set()
        awake.configure(True, 1)
        awake.start(send)
        try:
            self.assertTrue(retried.wait(2))
        finally:
            awake.stop()
        self.assertTrue(any('失败' in entry for entry in logs))
        self.assertTrue(any('恢复' in entry for entry in logs))

    def test_countdown_probe_uses_the_original_device_even_after_connection_changes(self):
        device = app.Device('hdc', 'ocr')
        device.device = 'new-device'
        with patch('app.subprocess.run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = 'star-friend-online\n'
            run.return_value.stderr = ''
            device.check_connection('original-device', timeout=5)
            self.assertEqual(run.call_args.args[0], ['hdc', '-t', 'original-device', 'shell', 'echo', 'star-friend-online'])
            run.reset_mock()
            with self.assertRaises(ValueError):
                device.check_connection(None, timeout=5)
            run.assert_not_called()
