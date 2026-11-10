import threading
import time
import unittest
import tempfile
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import cv2
import numpy as np
from PIL import Image

from farm import FarmRunner, FarmStopped
from friend_harvest import FriendHarvester

ROOT = Path(__file__).resolve().parents[1]

class FriendHarvestTests(unittest.TestCase):
    def setUp(self):
        self.runner = FarmRunner(MagicMock(), ROOT / 'assets/farm', ROOT / 'data',
            'test', 1, ROOT / 'assets/farm/yellow.png', threading.Event(), lambda _: None)
        self.harvester = FriendHarvester(self.runner, 16)

    @staticmethod
    def screenshot_with_return_area(filename):
        """Rebuild a full-size frame from a privacy-trimmed 2026-11-10 capture."""
        area = np.asarray(Image.open(ROOT / 'tests' / 'fixtures' / filename).convert('RGB'))
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        frame[950:1210, 475:630] = cv2.cvtColor(area, cv2.COLOR_RGB2BGR)
        return frame

    def test_updated_friend_garden_recognizes_return_button_and_position(self):
        frame = self.screenshot_with_return_area('friend_garden_return_home.png')
        score, pos = self.harvester.match(frame, 'return_home')
        self.assertGreaterEqual(score, .84)
        self.assertLess(abs(pos[0] - 560), 5)
        self.assertLess(abs(pos[1] - 1092), 5)
        # Image compression during device capture must not drop the score below threshold.
        cropped = frame[950:1210, 475:630]
        _, encoded = cv2.imencode('.jpg', cropped, [cv2.IMWRITE_JPEG_QUALITY, 70])
        frame[950:1210, 475:630] = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        self.assertGreaterEqual(self.harvester.match(frame, 'return_home')[0], .84)

    def test_own_garden_does_not_look_like_return_home(self):
        frame = self.screenshot_with_return_area('own_garden_no_return_home.png')
        self.assertLess(self.harvester.match(frame, 'return_home')[0], .84)
        self.harvester.frame = MagicMock(return_value=frame)
        self.runner.wait = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '最高相似度.*要求 0.84'):
            self.harvester.await_screen('return_home', attempts=2)

    def test_older_return_home_template_still_supported(self):
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        template = self.harvester.templates['return_home']
        h, w = template.shape[:2]
        frame[1035:1035+h, 520:520+w] = template
        score, pos = self.harvester.match(frame, 'return_home')
        self.assertGreaterEqual(score, .84)
        self.assertEqual(pos, (520+w//2, 1035+h//2))

    def test_markers_detect_progress_without_requiring_plot_count(self):
        image = np.zeros((1422, 630, 3), dtype=np.uint8)
        marker = self.harvester.templates['small_scissors']
        h, w = marker.shape[:2]
        image[700:700+h, 300:300+w] = marker
        image[800:800+h, 450:450+w] = marker
        before = self.harvester.markers(image)
        self.assertTrue(before)
        self.assertFalse(self.harvester.made_progress(image, before))
        image[700:700+h, 300:300+w] = 0
        self.assertTrue(self.harvester.made_progress(image, before))

    def test_unchanged_scissors_stops_after_requested_touches_without_replay(self):
        f = self.harvester
        f.frame = MagicMock(return_value=np.zeros((1422, 630, 3), dtype=np.uint8))
        overlay = [True]
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1. if overlay[0] else 0., (300, 700)) if name == 'large_scissors'
                            else (1., (300, 700)))
        f.await_screen = MagicMock(return_value=f.frame())
        f.open_list = MagicMock(return_value=f.frame())
        f.visit_marked_from_list = MagicMock(return_value=f.frame())
        f.tap = MagicMock(side_effect=lambda x, y: overlay.__setitem__(0, (x, y) != (550, 250)))
        f.markers = MagicMock(return_value=[(300,700)])
        f.made_progress = MagicMock(return_value=False)
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        with patch('friend_harvest.save_diagnostic', return_value='before.jpg'):
            with self.assertRaisesRegex(FarmStopped, '未确认任何标记变化'):
                f.run(time.monotonic() + 90)
        self.assertEqual([call.args[1] for call in self.runner.click_batch_on_device.call_args_list],
                         [1, 4, 4, 4, 3])
        self.assertTrue(all(call.kwargs['interval_ms'] == 100
                            for call in self.runner.click_batch_on_device.call_args_list))

    def test_changed_friend_stops_immediately_after_one_touch(self):
        f = self.harvester
        reference = np.random.default_rng(4).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        original = reference.copy()
        original[145:220, 25:290] = 0
        changed = reference.copy()
        changed[145:220, 25:290] = np.random.default_rng(5).integers(0, 256, (75, 265, 3), dtype=np.uint8)
        self.assertLess(f.friend_similarity(reference, changed), .90)
        f.frame = MagicMock(return_value=changed)
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if frame is original and name == 'large_scissors'
                            else (0., (0, 0)) if name == 'large_scissors'
                            else (1., (560, 1092)))
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '持续不匹配'):
            f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90,
                                     identity_reference=reference)
        self.runner.click_batch_on_device.assert_called_once_with((426, 1730), 1, interval_ms=100)

    def test_popup_hidden_header_does_not_report_false_friend_switch(self):
        f = self.harvester
        reference = np.random.default_rng(21).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        overlay = reference.copy()
        overlay[145:220, 25:290] = 0
        following_overlay = overlay.copy()
        following_overlay[145:220, 25:290] = 10
        finished = reference.copy()
        f.frame = MagicMock(side_effect=[following_overlay, finished])
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if (frame is overlay or frame is following_overlay) and name == 'large_scissors'
                            else (0., (0, 0)) if name in ('large_scissors', 'small_scissors')
                            else (1., (560, 1092)))
        f.made_progress = MagicMock(return_value=True)
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        frame, sent = f.harvest_current_friend(overlay, [(300, 700)], time.monotonic() + 90,
                                               identity_reference=reference)
        self.assertIs(frame, finished)
        self.assertEqual(sent, 5)
        self.assertEqual(self.runner.click_batch_on_device.call_count, 2)
        self.assertEqual([call.args[1] for call in self.runner.click_batch_on_device.call_args_list], [1, 4])

    def test_overlay_disappears_after_one_touch_stops_before_friend_cards(self):
        f = self.harvester
        original = np.random.default_rng(6).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        after = original.copy()
        f.frame = MagicMock(return_value=after)
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if frame is original and name == 'large_scissors'
                            else (0., (0, 0)) if name in ('large_scissors', 'small_scissors')
                            else (1., (560, 1092)))
        f.made_progress = MagicMock(return_value=True)
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        result, count = f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90)
        self.assertIs(result, after)
        self.assertEqual(count, 1)
        self.runner.click_batch_on_device.assert_called_once_with((426, 1730), 1, interval_ms=100)

    def test_overlay_without_progress_stops_without_reopening_or_replay(self):
        f = self.harvester
        original = np.random.default_rng(7).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        after = original.copy()
        f.frame = MagicMock(return_value=after)
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if frame is original and name == 'large_scissors'
                            else (0., (0, 0)) if name == 'large_scissors'
                            else (1., (560, 1092)))
        f.made_progress = MagicMock(return_value=False)
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '大剪刀已消失，但未确认采集标记变化'):
            f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90)
        self.runner.click_batch_on_device.assert_called_once()

    def test_overlay_reopened_only_for_verified_remaining_marker(self):
        f = self.harvester
        original = np.random.default_rng(8).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        after_one = original.copy()
        after_two = original.copy()
        f.frame = MagicMock(side_effect=[after_one, after_two])
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if frame is original and name == 'large_scissors'
                            else (0., (0, 0)) if name == 'large_scissors'
                            else (1., (300, 700)) if name == 'small_scissors' and frame is after_one
                            else (0., (0, 0)) if name == 'small_scissors'
                            else (1., (560, 1092)))
        f.made_progress = MagicMock(return_value=True)
        f.tap = MagicMock()
        f.await_screen = MagicMock(return_value=original)
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        result, count = f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90)
        self.assertIs(result, after_two)
        self.assertEqual(count, 5)
        f.tap.assert_called_once_with(300, 752)
        self.assertEqual(self.runner.click_batch_on_device.call_count, 2)

    def test_short_batch_setting_and_one_touch_count(self):
        self.runner.friend_batch_size = 2
        self.runner.friend_interval_ms = 80
        f = FriendHarvester(self.runner, 6)
        original = np.zeros((1422, 630, 3), dtype=np.uint8)
        after = np.ones_like(original)
        f.frame = MagicMock(side_effect=[original] * 3 + [after])
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if name == 'large_scissors' and frame is original
                            else (0., (0, 0)) if name in ('large_scissors', 'small_scissors')
                            else (1., (560, 1092)))
        f.made_progress = MagicMock(return_value=True)
        f.tap = MagicMock()
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        _, count = f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90)
        self.assertEqual(count, 6)
        self.assertEqual([call.args[1] for call in self.runner.click_batch_on_device.call_args_list],
                         [1, 2, 2, 1])
        self.assertTrue(all(call.kwargs['interval_ms'] == 80
                            for call in self.runner.click_batch_on_device.call_args_list))

    def test_short_wait_does_not_open_friends(self):
        self.harvester.frame = MagicMock()
        self.harvester.run(time.monotonic() + 10)
        self.harvester.frame.assert_not_called()

    def test_three_empty_friends_refresh_list_before_next_visit(self):
        f = self.harvester
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        f.frame = MagicMock(return_value=frame)
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (0., (0, 0)) if name == 'small_scissors' else (1., (300, 700)))
        f.open_list = MagicMock(return_value=frame)
        f.visit_marked_from_list = MagicMock(side_effect=[frame, None, None, None])
        f.next_friend = MagicMock(return_value=frame)
        f.go_home = MagicMock()
        f.run(time.monotonic() + 90)
        self.assertEqual(f.go_home.call_count, 1)
        self.assertEqual(f.next_friend.call_count, 2)
        self.assertEqual([call.kwargs.get('refresh', False) for call in f.open_list.call_args_list],
                         [True, True, True, True])

    def test_only_marked_rows_are_visited(self):
        f = self.harvester
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        marker = f.templates['list_scissors']
        h, w = marker.shape[:2]
        frame[638:638+h, 130:130+w] = marker
        self.assertEqual(f.list_candidates(frame), [654])
        f.tap = MagicMock()
        f.await_screen = MagicMock(return_value=frame)
        result = f.visit_marked_from_list(frame, time.monotonic() + 90, [])
        self.assertIs(result, frame)
        f.tap.assert_called_once_with(520, 654)

    def test_unmarked_list_never_visits_a_friend(self):
        f = self.harvester
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        f.swipe_list = MagicMock(return_value=frame)
        f.tap = MagicMock()
        f.await_screen = MagicMock(return_value=frame)
        self.assertIsNone(f.visit_marked_from_list(frame, time.monotonic() + 90, []))
        f.tap.assert_called_once_with(565, 430)

    def test_no_targets_requires_three_refreshed_lists(self):
        f = self.harvester
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        f.open_list = MagicMock(return_value=frame)
        f.visit_marked_from_list = MagicMock(return_value=None)
        self.assertIsNone(f.refresh_for_target(time.monotonic() + 90, []))
        self.assertEqual(f.open_list.call_count, 3)
        self.assertTrue(all(call.kwargs == {'refresh': True} for call in f.open_list.call_args_list))

    def test_visit_retries_once_only_if_same_marked_list_row_is_visible(self):
        f = self.harvester
        frame = np.random.default_rng(3).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        f.list_candidates = MagicMock(return_value=[654])
        f.tap = MagicMock()
        f.frame = MagicMock(return_value=frame)
        f.match = MagicMock(return_value=(1., (0, 0)))
        f.await_screen = MagicMock(side_effect=[FarmStopped('not loaded'), frame])
        result = f.visit_marked_from_list(frame, time.monotonic() + 90, [])
        self.assertIs(result, frame)
        self.assertEqual(f.tap.call_count, 2)

    def test_visit_never_retries_if_list_is_no_longer_visible(self):
        f = self.harvester
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        f.list_candidates = MagicMock(return_value=[654])
        f.tap = MagicMock()
        f.frame = MagicMock(return_value=frame)
        f.match = MagicMock(return_value=(0., (0, 0)))
        f.await_screen = MagicMock(side_effect=FarmStopped('uncertain'))
        with self.assertRaisesRegex(FarmStopped, 'uncertain'):
            f.visit_marked_from_list(frame, time.monotonic() + 90, [])
        f.tap.assert_called_once()

    def test_invalid_count_rejected(self):
        for value in (0, 25):
            with self.assertRaises(ValueError): FriendHarvester(self.runner, value)

    def test_switch_waits_for_changed_header_without_repeat_tap(self):
        f = self.harvester
        previous = np.random.default_rng(1).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        changed = previous.copy()
        changed[145:220, 25:290] = np.random.default_rng(2).integers(0, 256, (75, 265, 3), dtype=np.uint8)
        f.selected_center = MagicMock(return_value=255)
        f.card_present = MagicMock(return_value=True)
        f.tap = MagicMock()
        f.frame = MagicMock(side_effect=[previous, changed])
        f.match = MagicMock(return_value=(1.0, (0, 0)))
        self.runner.wait = MagicMock()
        result = f.next_friend(previous)
        self.assertIs(result, changed)
        f.tap.assert_called_once()
        self.runner.wait.assert_called_once_with(.5)

    def test_switch_stops_after_bounded_wait_without_repeat_tap(self):
        f = self.harvester
        frame = np.random.default_rng(1).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        f.selected_center = MagicMock(return_value=255)
        f.card_present = MagicMock(return_value=True)
        f.tap = MagicMock()
        f.frame = MagicMock(return_value=frame)
        f.match = MagicMock(return_value=(1.0, (0, 0)))
        self.runner.wait = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '未重复点击'):
            f.next_friend(frame)
        f.tap.assert_called_once()
        self.assertEqual(f.frame.call_count, 8)

    def test_friend_templates_load_from_unicode_path(self):
        with tempfile.TemporaryDirectory() as folder:
            assets = Path(folder) / '中文路径😀' / 'assets'
            shutil.copytree(ROOT / 'assets' / 'friend', assets / 'friend')
            self.runner.vision.assets = assets / 'farm'
            f = FriendHarvester(self.runner, 16)
            self.assertIn('friends_button', f.templates)
            (assets / 'friend' / 'friends_button.png').unlink()
            with self.assertRaisesRegex(FarmStopped, 'friends_button.png'):
                FriendHarvester(self.runner, 16)

if __name__ == '__main__': unittest.main()
