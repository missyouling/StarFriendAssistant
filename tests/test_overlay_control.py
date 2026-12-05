"""Star lifecycle must use temporary visibility control, never window toggles."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import app
from test_douyin_monitor import FakeHdc, placement_response


class OverlayControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.data_patch = patch.object(app, 'DATA', self.folder)
        self.data_patch.start()
        self.addCleanup(self.data_patch.stop)
        self.device = app.Device('hdc.exe', 'ocr.exe')
        self.device.device = 'device1'
        self.hdc = FakeHdc()
        self.tcp = MagicMock()
        self.requests = []
        self.current = placement_response('restored', active=2)

    def request(self, op, *, placement=None, before_write=None):
        self.requests.append((op, placement))
        if op == 'ping':
            return dict(ok=True, op='ping', protocol=2,
                        capabilities=['setPlacement-v2', 'transparent-hide-v1'])
        if op == 'status':
            return self.current
        if before_write:
            before_write()
        return dict(placement_response(placement, active=2), op='setPlacement')

    def control(self, visible):
        self.tcp.request.side_effect = self.request
        with patch.object(app, 'HdcClient', return_value=self.hdc), \
             patch.object(self.hdc, 'forward', wraps=self.hdc.forward) as forward, \
             patch('wol_notifications._require_loopback') as verify_listener, \
             patch.object(app, 'WolTcp', return_value=self.tcp) as tcp, \
             patch.object(self.device, 'command') as legacy:
            try:
                return self.device.set_overlay_visibility(visible)
            finally:
                forward.assert_called_once_with('device1', timeout=12, local_port=28766)
                verify_listener.assert_called_once_with(28766)
                self.assertEqual(tcp.call_args.kwargs['port'], 28766)
                legacy.assert_not_called()
                self.tcp.close.assert_called_once()
                self.assertTrue(self.hdc.closed)

    def test_hide_then_restore_preserves_only_user_enabled_windows(self):
        self.assertEqual(self.control(False), '已临时隐藏（透明且不可触）')
        self.assertEqual(self.requests, [('ping', None), ('status', None), ('setPlacement', 'offscreen')])
        self.tcp.reset_mock()
        self.requests.clear()
        self.current = placement_response('offscreen', active=2)
        self.assertEqual(self.control(True), '已恢复原位')
        self.assertEqual(self.requests[-1], ('setPlacement', 'restored'))

    def test_unchanged_state_and_no_enabled_windows_do_not_write(self):
        self.assertEqual(self.control(True), '已恢复原位')
        self.assertEqual(self.requests, [('ping', None), ('status', None)])
        self.tcp.reset_mock()
        self.requests.clear()
        self.current = placement_response(active=0, verified=False)
        self.assertIn('未开启窗口', self.control(False))
        self.assertEqual(self.requests, [('ping', None), ('status', None)])

    def test_old_phone_is_refused_without_legacy_fallback(self):
        self.request = lambda op, **kw: dict(ok=True, op=op, protocol=2, capabilities=['setPlacement-v2'])
        with self.assertRaisesRegex(RuntimeError, 'transparent-hide-v1'):
            self.control(False)

    def test_tcp_timeout_never_falls_back_to_switches(self):
        def request(op, **kwargs):
            raise TimeoutError('TCP 超时')
        self.request = request
        with self.assertRaisesRegex(TimeoutError, 'TCP 超时'):
            self.control(False)

    def test_changed_device_after_status_cancels_before_write(self):
        original = self.request
        def request(op, **kwargs):
            response = original(op, **kwargs)
            if op == 'status':
                self.device.device = 'other-phone'
            return response
        self.request = request
        with self.assertRaisesRegex(InterruptedError, '目标设备已变化'):
            self.control(False)

    def test_partial_completion_preserves_evidence_without_retry(self):
        original = self.request
        partial = dict(placement_response('offscreen', active=2, verified=False),
                       ok=False, op='setPlacement', errorCode='PLACEMENT_INCOMPLETE')
        def request(op, **kwargs):
            if op == 'setPlacement':
                self.requests.append((op, kwargs['placement']))
                raise app.WolResponseError(partial)
            return original(op, **kwargs)
        self.request = request
        with self.assertRaises(app.WolResponseError):
            self.control(False)
        self.assertEqual(sum(op == 'setPlacement' for op, _ in self.requests), 1)
        report = json.loads((self.folder / 'logs' / 'wol_control_diagnostics.jsonl').read_text(encoding='utf-8'))
        self.assertEqual(report['response']['errorCode'], 'PLACEMENT_INCOMPLETE')

    def test_shake_or_landscape_suppression_is_not_reported_as_visible(self):
        for extra, expected in [({'shake': True}, '摇动隐藏仍生效'),
                                ({'landscape': True}, '等待竖屏恢复')]:
            with self.subTest(extra=extra):
                self.tcp.reset_mock()
                self.current = placement_response('restored', active=2, **extra)
                self.assertIn(expected, self.control(True))


if __name__ == '__main__':
    unittest.main()
