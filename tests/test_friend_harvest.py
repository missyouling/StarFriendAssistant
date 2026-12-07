import threading
import time
import unittest
import tempfile
import shutil
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import cv2
import numpy as np
from PIL import Image

from crops import CUSTOM_FRIEND_CROP
from farm import FarmRunner, FarmStopped
from friend_harvest import (BOARD_RIMS, FAST_SCISSORS_REGION, FriendHarvester, FriendHarvestNeedsReview,
                            FriendQuota, SIZE, friend_crop_sample_path, shift_friend_region)
from page_positions import PagePositions

ROOT = Path(__file__).resolve().parents[1]

class FriendHarvestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runner = FarmRunner(MagicMock(), ROOT / 'assets/farm', Path(folder.name),
            'test', 1, ROOT / 'assets/farm/yellow.png', threading.Event(), lambda _: None)
        self.harvester = FriendHarvester(self.runner)

    def test_list_refresh_speed_applies_to_the_downward_swipe(self):
        self.runner.device.screen_size = (1316, 2832)
        self.harvester.list_offset = (10, 60)
        with patch.object(self.runner, 'wait'), patch.object(self.harvester, 'await_screen') as await_screen:
            self.harvester.swipe_list(down=True)
            self.runner.settings_provider = lambda: {'friend_refresh_speed': 850}
            self.harvester.swipe_list(down=True)
            self.harvester.swipe_list(down=False)
        self.assertEqual(await_screen.call_args_list, [call('list_title', attempts=5)] * 3)
        p = lambda y: tuple(map(str, self.runner.phone_point((320, y), reference=SIZE)))
        self.assertEqual(self.runner.device.command.call_args_list, [
            call('shell', 'uitest', 'uiInput', 'swipe', *p(760), *p(1140), '500'),
            call('shell', 'uitest', 'uiInput', 'swipe', *p(760), *p(1140), '850'),
            call('shell', 'uitest', 'uiInput', 'swipe', *p(1160), *p(760), '500'),
        ])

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

    def test_markers_count_decreases_after_removal(self):
        image = np.zeros((1422, 630, 3), dtype=np.uint8)
        marker = self.harvester.templates['small_scissors']
        h, w = marker.shape[:2]
        image[700:700+h, 300:300+w] = marker
        image[800:800+h, 450:450+w] = marker
        before = self.harvester.markers(image)
        self.assertEqual(len(before), 2)
        image[700:700+h, 300:300+w] = 0
        self.assertEqual(len(self.harvester.markers(image)), 1)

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
        f.markers = MagicMock(return_value=[(300 + i*25, 700) for i in range(12)])
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        with patch('friend_harvest.save_diagnostic', return_value='before.jpg'):
            with self.assertRaisesRegex(FarmStopped, '未确认任何标记变化'):
                f.run(time.monotonic() + 90)
        self.assertEqual([call.args[1] for call in self.runner.click_batch_on_device.call_args_list],
                         [1, 11])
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
        self.runner.click_batch_on_device.assert_called_once_with((315, 1281), 1, interval_ms=100, reference=SIZE)

    def test_popup_hidden_header_does_not_report_false_friend_switch(self):
        f = self.harvester
        reference = np.random.default_rng(21).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        overlay = reference.copy()
        overlay[145:220, 25:290] = 0
        following_overlay = overlay.copy()
        following_overlay[145:220, 25:290] = 10
        finished = reference.copy()
        f.frame = MagicMock(side_effect=[following_overlay, finished, finished])
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if (frame is overlay or frame is following_overlay) and name == 'large_scissors'
                            else (0., (0, 0)) if name in ('large_scissors', 'small_scissors')
                            else (1., (560, 1092)))
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        frame, sent = f.harvest_current_friend(overlay, [(300 + i*25, 700) for i in range(5)], time.monotonic() + 90,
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
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        result, count = f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90)
        self.assertIs(result, after)
        self.assertEqual(count, 1)
        self.runner.click_batch_on_device.assert_called_once_with((315, 1281), 1, interval_ms=100, reference=SIZE)

    def test_overlay_without_progress_stops_without_reopening_or_replay(self):
        f = self.harvester
        original = np.random.default_rng(7).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        after = original.copy()
        f.frame = MagicMock(return_value=after)
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if frame is original and name == 'large_scissors'
                            else (0., (0, 0)) if name == 'large_scissors'
                            else (1., (560, 1092)))
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        f.markers = MagicMock(return_value=[(300, 700)])
        with patch('friend_harvest.save_diagnostic', return_value='before.jpg'), self.assertRaisesRegex(FarmStopped, '未确认任何标记变化'):
            f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90)
        self.runner.click_batch_on_device.assert_called_once()

    def test_overlay_reopened_only_for_verified_remaining_marker(self):
        f = self.harvester
        original = np.random.default_rng(8).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        after_one = original.copy()
        after_two = original.copy()
        f.frame = MagicMock(side_effect=[after_one, after_two, after_two])
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if frame is original and name == 'large_scissors'
                            else (0., (0, 0)) if name == 'large_scissors'
                            else (1., (300, 700)) if name == 'small_scissors' and frame is after_one
                            else (0., (0, 0)) if name == 'small_scissors'
                            else (1., (560, 1092)))
        f.tap = MagicMock()
        f.await_screen = MagicMock(return_value=original)
        f.markers = MagicMock(side_effect=lambda frame: [(325, 700), (350, 700)] if frame is after_one else [])
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        result, count = f.harvest_current_friend(original, [(300 + i*25, 700) for i in range(5)], time.monotonic() + 90)
        self.assertIs(result, after_two)
        self.assertEqual(count, 2)
        f.tap.assert_called_once_with(339, 766)
        self.assertEqual(self.runner.click_batch_on_device.call_count, 2)
        self.assertEqual([call.args[1] for call in self.runner.click_batch_on_device.call_args_list], [1, 1])

    def test_detected_count_over_eight_and_live_interval(self):
        interval = [80]
        self.runner.settings_provider = lambda: {'friend_interval_ms': interval[0]}
        f = FriendHarvester(self.runner)
        original = np.zeros((1422, 630, 3), dtype=np.uint8)
        after = np.ones_like(original)
        def next_frame():
            interval[0] = 120
            return original if self.runner.click_batch_on_device.call_count == 1 else after
        f.frame = MagicMock(side_effect=next_frame)
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if name == 'large_scissors' and frame is original
                            else (0., (0, 0)) if name in ('large_scissors', 'small_scissors')
                            else (1., (560, 1092)))
        f.tap = MagicMock()
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        _, count = f.harvest_current_friend(original, [(150 + i*25, 700) for i in range(15)], time.monotonic() + 90)
        self.assertEqual(count, 15)
        self.assertEqual([call.args[1] for call in self.runner.click_batch_on_device.call_args_list],
                         [1, 14])
        self.assertEqual([call.kwargs['interval_ms'] for call in self.runner.click_batch_on_device.call_args_list], [80, 120])

    def test_actual_diagnostic_recognizes_all_nine_markers_including_three_over_flowers(self):
        area = np.asarray(Image.open(ROOT / 'tests/fixtures/friend_scissors_over_flowers.png').convert('RGB'))
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        frame[620:975, 100:630] = cv2.cvtColor(area, cv2.COLOR_RGB2BGR)
        points = self.harvester.markers(frame)
        self.assertEqual(len(points), 9)
        expected = [(317, 722), (517, 754), (451, 723), (384, 691),
                    (249, 752), (587, 784), (384, 754), (450, 785), (519, 814)]
        for x, y in expected:
            self.assertTrue(any(abs(px + 14 - x) <= 3 and abs(py + 14 - y) <= 3
                                for px, py in points), (x, y, points))

    def test_residual_markers_are_collected_before_switching_friend(self):
        f = self.harvester
        reference = np.zeros((1422, 630, 3), dtype=np.uint8)
        overlay = reference.copy()
        residual = reference.copy()
        finished = reference.copy()
        f.refresh_for_target = MagicMock(side_effect=[reference, None])
        f.frame = MagicMock(side_effect=[overlay, residual, overlay, finished, finished])
        f.match = MagicMock(side_effect=lambda frame, name, region=None:
                            (1., (315, 1281)) if frame is overlay and name == 'large_scissors'
                            else (0., (0, 0)) if name == 'large_scissors'
                            else (1., (560, 1092)))
        f.friend_similarity = MagicMock(return_value=1.)
        f.markers = MagicMock(side_effect=lambda frame:
                              [(150 + i*30, 700) for i in range(7)] if frame is reference
                              else [(150 + i*30, 700) for i in range(3)] if frame is residual
                              else [])
        f.open_scissors = MagicMock(return_value=overlay)
        f.next_friend = MagicMock(return_value=None)
        f.go_home = MagicMock()
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        f.run(time.monotonic() + 90)
        self.assertEqual([call.args[1] for call in self.runner.click_batch_on_device.call_args_list],
                         [1, 6, 1, 2])
        self.assertEqual(f.open_scissors.call_count, 2)
        self.assertIs(f.next_friend.call_args.args[0], finished)
        f.next_friend.assert_called_once()

    def test_interrupted_with_residual_markers_does_not_switch_friend(self):
        f = self.harvester
        reference = np.zeros((1422, 630, 3), dtype=np.uint8)
        residual = reference.copy()
        f.refresh_for_target = MagicMock(return_value=reference)
        f.markers = MagicMock(return_value=[(150, 700)])
        f.open_scissors = MagicMock(return_value=reference)
        f.harvest_current_friend = MagicMock(return_value=(residual, 0))
        f.next_friend = MagicMock()
        f.go_home = MagicMock()
        f.run(time.monotonic() + 90)
        f.next_friend.assert_not_called()
        f.go_home.assert_called_once()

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

    def board_frame(self, marks, dx=0, dy=0, hide_rim=False):
        frame = np.zeros((SIZE[1], SIZE[0], 3), dtype=np.uint8)
        for i, (left, top, right, bottom) in enumerate(BOARD_RIMS, 1):
            if hide_rim and i == 1:
                continue
            with Image.open(ROOT / 'assets/friend' / f'board_rim_{i}.png') as rim:
                frame[top+dy:bottom+dy, left+dx:right+dx] = np.asarray(rim)[:, :, None]
        small = self.harvester.templates['small_scissors']
        height, width = small.shape[:2]
        for x, y in marks:
            frame[y+dy:y+dy+height, x+dx:x+dx+width] = small
        return frame

    def test_fast_region_rechecks_shifted_board_and_finds_left_edge(self):
        f = self.harvester
        frame = self.board_frame([(35, 720), (250, 836)], dx=12, dy=-20)
        normalized = f.image_frame(Image.fromarray(frame[:, :, ::-1]).resize((1080, 2400)))
        self.assertEqual(f.board_offset(normalized), (12, -20))
        self.assertEqual(f.markers(normalized), [(262, 816)])
        f.fast_mode = True
        with patch.object(f, 'scan_markers', wraps=f.scan_markers) as scan:
            self.assertCountEqual(f.markers(normalized), [(47, 700), (262, 816)])
        self.assertEqual(scan.call_args.args[1], shift_friend_region(FAST_SCISSORS_REGION, 12, -20))
        scan.assert_called_once()

    def test_fast_region_uses_wider_scan_when_rim_is_hidden_or_badge_near_edge(self):
        f = self.harvester
        f.fast_mode = True
        for badges, hide_rim in (([(12, 820), (245, 755)], True), ([(20, 780), (290, 600)], False)):
            with self.subTest(badges=badges, hide_rim=hide_rim):
                self.assertCountEqual(f.markers(self.board_frame(badges, hide_rim=hide_rim)), badges)
        self.assertEqual(len(list((self.runner.data / 'farm_diagnostics').glob('*friend_region_marked*'))), 2)

    def test_saved_region_follows_board_translation_and_is_size_specific(self):
        f = self.harvester
        frame = self.board_frame([(180, 725)])
        device = self.runner.device
        device.screen_size = (1260, 2844)
        device.page_positions.side_effect = lambda page: PagePositions(self.runner.data, 'device-a', device.screen_size, page)
        custom = (20, 650, 598, 998)
        f.save_region(f.region_positions(), frame, custom, (560, 1088))
        self.assertEqual(f.region_selection(self.board_frame([(180, 725)], dx=8, dy=19))[0],
                         shift_friend_region(custom, 8, 19))
        device.screen_size = (1080, 2400)
        self.assertEqual(f.region_selection(frame)[0], FAST_SCISSORS_REGION)
        device.screen_size = (1260, 2844)
        f.region_positions().save(replace=True)
        self.assertEqual(f.region_selection(frame)[0], FAST_SCISSORS_REGION)

    def test_three_unknown_friends_refresh_independently_of_confirmed_empty(self):
        f = self.harvester
        frame = self.board_frame([])
        self.runner.settings_provider = lambda: {'friend_crop': CUSTOM_FRIEND_CROP}
        self.runner.log = MagicMock()
        f.crop_samples = MagicMock(return_value={'sample': object()})
        f.refresh_for_target = MagicMock(side_effect=[frame, None])
        f.markers = MagicMock(side_effect=[[(150, 700)], [], [(150, 700)], [(150, 700)], [(150, 700)]])
        f.target_crop_markers = MagicMock(return_value=([], True))
        f.next_friend = MagicMock(return_value=frame)
        f.go_home = MagicMock()
        self.assertFalse(f.run(time.monotonic() + 90))
        self.assertEqual(f.next_friend.call_count, 4)
        self.assertEqual(f.refresh_for_target.call_count, 2)
        self.runner.log.assert_any_call('连续三位好友的作物无法确认，返回好友列表刷新。')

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

    def test_friend_list_ignores_badge_changes_but_detects_row_displacement(self):
        f = self.harvester
        frame = np.random.default_rng(56).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        updated = frame.copy()
        updated[580:1250, 110:190] = 0
        updated[580:1250, 400:590] = 0
        self.assertTrue(f.same_list_rows(f.list_row_strips(frame), f.list_row_strips(updated)))
        moved = np.roll(updated, -160, axis=0)
        self.assertFalse(f.same_list_rows(f.list_row_strips(frame), f.list_row_strips(moved)))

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

    def friend_cards(self, entries, selected, *, dy=0, pitch=148):
        """Recreate card backgrounds and independent avatar/name patches."""
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        top, height = 1196+dy, 179
        for left, ident in entries:
            width = pitch-10
            color = (202, 230, 245) if ident == selected else (252, 239, 218)
            frame[top:top+height, left:left+width] = color
            rng = np.random.default_rng(ident)
            avatar = rng.integers(0, 180, (58, 58, 1), dtype=np.uint8)
            frame[top+24:top+82, left+width//2-29:left+width//2+29] = avatar
            for offset in rng.choice(range(18, width-21), 7, replace=False):
                frame[top+96:top+111, left+offset:left+offset+3] = 40
        frame[145:220, 25:290] = np.random.default_rng(selected).integers(20, 220, (75, 265, 3), dtype=np.uint8)
        return frame

    @staticmethod
    def resize_phone(frame, size):
        image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).resize(size)
        return FriendHarvester.image_frame(image)

    def test_first_switch_selects_second_card_at_live_position_on_two_devices(self):
        f = self.harvester
        f.match = MagicMock(return_value=(1., (0, 0)))
        self.runner.wait = MagicMock()
        for size, dy in [((1260, 2844), 0), ((1080, 2504), -52)]:
            with self.subTest(size=size):
                before = self.resize_phone(self.friend_cards([(23, 1), (171, 2), (319, 3)], 1, dy=dy), size)
                after = self.resize_phone(self.friend_cards([(61, 1), (209, 2), (357, 3)], 2, dy=dy), size)
                f.frame = MagicMock(side_effect=[before, after])
                f.tap = MagicMock()
                self.assertIs(f.next_friend(before), after)
                x, y = f.tap.call_args.args
                self.assertAlmostEqual(x, 240, delta=3)
                self.assertAlmostEqual(y, 1253+dy, delta=4)
                f.tap.assert_called_once()

    def test_left_swipe_at_page_end_uses_one_live_pitch_and_waits_for_new_neighbor(self):
        f = self.harvester
        frame = self.friend_cards([(171, 8), (319, 9), (467, 10)], 10, dy=-35)
        loaded = self.friend_cards([(23, 8), (171, 9), (319, 10), (467, 11)], 10, dy=-35)
        after = self.friend_cards([(23, 8), (171, 9), (319, 10), (467, 11)], 11, dy=-35)
        self.runner.swipe = MagicMock()
        self.runner.wait = MagicMock()
        f.match = MagicMock(return_value=(1., (0, 0)))
        f.tap = MagicMock()
        f.frame = MagicMock(side_effect=[frame, loaded, loaded, after])
        self.assertIs(f.next_friend(frame), after)
        start, end, speed = self.runner.swipe.call_args.args
        self.assertAlmostEqual(start[0] - end[0], 148, delta=3)
        self.assertEqual(start[1], end[1])
        self.assertEqual(speed, 500)
        self.runner.swipe.assert_called_once()
        f.tap.assert_called_once()

    def test_switch_to_third_instead_of_second_stops_without_repeat_tap(self):
        f = self.harvester
        cards = [(23, 1), (171, 2), (319, 3)]
        frame = self.friend_cards(cards, 1)
        wrong = self.friend_cards(cards, 3)
        f.tap = MagicMock()
        f.frame = MagicMock(return_value=wrong)
        f.match = MagicMock(return_value=(1., (0, 0)))
        self.runner.wait = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '未重复点击'):
            f.next_friend(frame)
        f.tap.assert_called_once()
        self.assertEqual(f.frame.call_count, 8)

    def test_remaining_daily_touch_survives_restart_and_resets_next_day(self):
        f = self.harvester
        quota = FriendQuota(self.runner.data)
        day = '2026-12-06'
        quota.save(day, 199)
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        after = frame.copy()
        f.frame = MagicMock(return_value=after)
        f.match = MagicMock(side_effect=lambda frame_seen, name:
                            (1., (300, 1200)) if frame_seen is frame or name == 'return_home' else (0., (0, 0)))
        f.friend_similarity = MagicMock(return_value=1.)
        f.markers = MagicMock(return_value=[(140, 700)])
        self.runner.click_batch_on_device = MagicMock()
        self.runner.wait = MagicMock()
        with patch('friend_harvest.game_day', return_value=day):
            _, sent = f.harvest_current_friend(frame, [(140, 700), (270, 700)], time.monotonic()+90,
                                               identity_reference=after, quota=quota)
            self.assertEqual(sent, 1)
            self.runner.click_batch_on_device.assert_called_once_with((300, 1200), 1, interval_ms=100, reference=SIZE)
            fresh = FriendHarvester(self.runner)
            fresh.refresh_for_target = MagicMock()
            self.assertTrue(fresh.run(time.monotonic()+90))
            fresh.refresh_for_target.assert_not_called()
        with patch('friend_harvest.game_day', return_value='2026-12-07'):
            self.assertEqual(quota.remaining(), 200)

    def test_advanced_crop_uses_a_mature_sample_from_friend_garden(self):
        crop = '草莓毛绒绒'
        self.runner.settings_provider = lambda: {'friend_crop': crop}
        sample_path = friend_crop_sample_path(self.runner.data, crop)
        with patch.object(self.harvester, 'refresh_for_target', return_value=None) as refresh:
            with self.assertRaisesRegex(FriendHarvestNeedsReview, '草莓毛绒绒.*成熟作物样本'):
                self.harvester.run(time.monotonic() + 90)
            refresh.assert_not_called()
            sample_path.parent.mkdir()
            rng = np.random.default_rng(64)
            Image.fromarray(rng.integers(20, 230, (28, 36, 3), dtype=np.uint8)).save(sample_path)
            self.assertIn(crop, self.harvester.crop_samples(crop))
            self.assertFalse(self.harvester.run(time.monotonic() + 90))
            refresh.assert_called_once()

    def test_custom_friend_sample_matches_a_crop_outside_the_catalog(self):
        sample_path = friend_crop_sample_path(self.runner.data, CUSTOM_FRIEND_CROP)
        sample_path.parent.mkdir()
        rng = np.random.default_rng(64)
        sample = rng.integers(20, 230, (28, 36, 3), dtype=np.uint8)
        Image.fromarray(sample[:, :, ::-1]).save(sample_path)
        marker = (150, 700)
        x, y = self.harvester.crop_point(marker, 36)
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        frame[y-14:y+14, x-18:x+18] = sample
        self.runner.settings_provider = lambda: {'friend_crop': CUSTOM_FRIEND_CROP}
        with patch.object(self.harvester, 'refresh_for_target', return_value=frame), \
             patch.object(self.harvester, 'markers', return_value=[marker]), \
             patch.object(self.harvester, 'harvest_target', return_value=(frame, False)) as harvest, \
             patch.object(self.harvester, 'go_home'):
            self.assertFalse(self.harvester.run(time.monotonic() + 90, should_stop=lambda: harvest.called))
        harvest.assert_called_once()
        self.assertEqual(harvest.call_args.args[2], marker)

    def test_crop_matches_only_selected_flower_in_mixed_garden(self):
        f = self.harvester
        markers = [(150, 700), (250, 740)]
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        rng = np.random.default_rng(64)
        samples = {'黄色向日葵': rng.integers(20, 230, (28, 36, 3), dtype=np.uint8),
                   '彩色向日葵': rng.integers(20, 230, (28, 36, 3), dtype=np.uint8)}
        for marker, sample in zip(markers, samples.values()):
            x, y = f.crop_point(marker, 36)
            frame[y-14:y+14, x-18:x+18] = sample
        target, uncertain = f.target_crop_markers(frame, markers, '黄色向日葵', samples)
        self.assertEqual(target, [markers[0]])
        self.assertFalse(uncertain)

    def test_target_touch_verifies_other_marker_remains(self):
        f = self.harvester
        target, other = (150, 700), (250, 740)
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        overlay, after = frame.copy(), frame.copy()
        f.open_scissors = MagicMock(return_value=overlay)
        f.match = MagicMock(return_value=(1., (315, 1280)))
        f.frame = MagicMock(return_value=after)
        f.close_target_overlay = MagicMock(return_value=after)
        f.tap = MagicMock()
        f.markers = MagicMock(return_value=[other])
        quota = FriendQuota(self.runner.data)
        self.assertEqual(f.harvest_target(frame, [target, other], target, quota, time.monotonic()+90, None)[1], True)
        f.open_scissors.assert_called_once_with([target])
        f.tap.assert_called_once_with(315, 1280)
        self.assertEqual(quota.remaining(), 199)
        f.markers.return_value = [target]
        self.runner.wait = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '未确认只有指定作物'):
            f.harvest_target(frame, [target, other], target, quota, time.monotonic()+90, None)
        self.assertEqual(f.tap.call_count, 2)

    def test_friend_templates_load_from_unicode_path(self):
        with tempfile.TemporaryDirectory() as folder:
            assets = Path(folder) / '中文路径😀' / 'assets'
            shutil.copytree(ROOT / 'assets' / 'friend', assets / 'friend')
            self.runner.vision.assets = assets / 'farm'
            f = FriendHarvester(self.runner)
            self.assertIn('friends_button', f.templates)
            (assets / 'friend' / 'friends_button.png').unlink()
            with self.assertRaisesRegex(FarmStopped, 'friends_button.png'):
                FriendHarvester(self.runner)

if __name__ == '__main__': unittest.main()
