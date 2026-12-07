from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest import TestCase
from unittest.mock import MagicMock, patch

from app import Device
from garden_capture import CaptureUnavailable, GardenCapture, covered
from garden_control import GardenControl, GardenCoordinator


WINDOW = {'kind': 'handle', 'id': 12, 'touchable': True,
          'rect': dict(left=10, top=20, width=30, height=40)}


class GardenCaptureTests(TestCase):
    def setUp(self):
        self.device = Device('hdc', 'ocr')
        self.device.device, self.device.screen_size = 'phone', (1260, 2844)
        self.session = GardenCapture(self.device, Path('.'), Path('.'), Event(), MagicMock(), 'star')
        self.session.window_ids = (12,)

    def test_swipe_detects_rect_between_endpoints(self):
        self.assertTrue(covered(((0, 25), (60, 25)), WINDOW))
        self.assertFalse(covered(((0, 19), (60, 19)), WINDOW))
        self.assertFalse(covered(((30, 25),), dict(WINDOW, touchable=False)))

    def test_covered_touch_always_restores_after_send_error(self):
        self.device.garden_capture = self.session
        tcp = MagicMock()
        restored = dict(observations=[WINDOW], requestedPlacement='restored')
        hidden = dict(observations=[dict(WINDOW, touchable=False)], requestedPlacement='offscreen')
        tcp.request.side_effect = [hidden, restored]
        with patch.object(self.session, 'wol', return_value=nullcontext(tcp)), patch.object(
                self.session, 'verify_foreground'), patch.object(self.session, 'request', return_value='active'), patch.object(
                self.session, 'verify_windows', return_value=restored), patch.object(
                self.session, 'placement', side_effect=lambda result: result), patch.object(
                self.device, 'command', side_effect=TimeoutError('input result unknown')) as send:
            with self.assertRaises(TimeoutError):
                self.device.click(15, 25)
        send.assert_called_once()
        self.assertEqual([call.kwargs['placement'] for call in tcp.request.call_args_list], ['offscreen', 'restored'])

    def test_unverified_pass_through_blocks_input_and_restores(self):
        self.device.garden_capture = self.session
        tcp = MagicMock()
        restored = dict(observations=[WINDOW], requestedPlacement='restored')
        tcp.request.side_effect = [dict(restored, requestedPlacement='offscreen'), restored]
        with patch.object(self.session, 'wol', return_value=nullcontext(tcp)), patch.object(
                self.session, 'verify_foreground'), patch.object(self.session, 'request', return_value='active'), patch.object(
                self.session, 'verify_windows', return_value=restored), patch.object(
                self.session, 'placement', side_effect=lambda result: result), patch.object(self.device, 'command') as send:
            with self.assertRaises(CaptureUnavailable):
                self.device.click(15, 25)
        send.assert_not_called()
        self.assertEqual(tcp.request.call_args.kwargs['placement'], 'restored')

    def test_window_rebuilt_during_capture_discards_frame(self):
        with patch.object(self.session, 'wol', return_value=nullcontext(MagicMock())), patch.object(
                self.session, 'verify_foreground'), patch.object(self.session, 'request') as receive, patch.object(
                self.session, 'verify_windows', side_effect=[None, CaptureUnavailable('WOL changed')]):
            with self.assertRaisesRegex(CaptureUnavailable, 'WOL changed'):
                self.session.screenshot()
        receive.assert_called_once_with('frame')
        self.assertIsInstance(self.session.failure, CaptureUnavailable)

    def test_session_is_retained_for_next_cycle_and_released_on_pause(self):
        control = GardenControl(Event())
        control.start_farm({'burn_in_capture': True, 'auto_recover': True})
        capture = MagicMock(failure=None)
        factory = MagicMock(return_value=capture)
        farm = MagicMock(retry_soon=True, last_image=None)
        worker = GardenCoordinator(self.device, control, lambda *args: farm, MagicMock(), MagicMock(), make_capture=factory)
        clock = [0]
        control.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)

        def cycle():
            self.assertIs(self.device.garden_capture, capture)
            if farm.run_cycle.call_count == 2:
                raise CaptureUnavailable('session expired')
            return 0, 0

        farm.run_cycle.side_effect = cycle
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            worker.run()
        self.assertEqual(clock[0], 2)
        self.assertEqual(farm.run_cycle.call_count, 2)
        factory.assert_called_once()
        capture.start.assert_called_once()
        capture.close.assert_called_once()
        self.assertFalse(control.farm_enabled.is_set())
        self.assertIsNone(self.device.garden_capture)

    def test_default_leaves_original_capture_path(self):
        control = GardenControl(Event())
        control.start_farm({})
        factory = MagicMock()
        worker = GardenCoordinator(self.device, control, MagicMock(), MagicMock(), MagicMock(), make_capture=factory)
        worker.set_farm()
        worker.start_capture()
        factory.assert_not_called()
        self.assertIsNone(self.device.garden_capture)
