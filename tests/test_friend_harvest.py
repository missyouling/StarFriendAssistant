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

    def compact_return_home_frame(self):
        frame = self.friend_cards([(23, 1), (171, 2), (319, 3)], 2, dy=12)
        area = cv2.imread(str(ROOT / 'tests/fixtures/friend_return_home_compact.png'))
        frame[1018:1147, 515:610] = area
        return frame, area

    def return_home_matcher(self, size):
        device = self.runner.device
        device.screen_size = size
        device.page_positions.side_effect = lambda page: PagePositions(self.runner.data, 'test', size, page)
        return FriendHarvester(self.runner)

    def test_redetect_return_home_rescans_between_scales_on_compact_device(self):
        frame, _ = self.compact_return_home_frame()
        helper = self.return_home_matcher((1316, 2832))
        image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).resize((1316, 2832), Image.Resampling.LANCZOS)
        with patch.object(helper, 'rescan_return_home', return_value=None):
            self.assertLess(helper.match(helper.image_frame(image), 'return_home', force=True)[0], .84)
        helper.redetect(image, 'return_home')
        score, (x, y) = helper.match(helper.image_frame(image), 'return_home')
        self.assertGreaterEqual(score, .84)
        self.assertAlmostEqual(x, 560, delta=3)
        self.assertAlmostEqual(y, 1084, delta=3)
        self.assertIsNotNone(helper.positions['return_home'].box('return_home'))
        other = self.return_home_matcher((1260, 2844))
        self.assertIsNone(other.positions['return_home'].box('return_home'))
        baseline = self.screenshot_with_return_area('friend_garden_return_home.png')
        with patch.object(other, 'rescan_return_home') as rescan:
            self.assertGreaterEqual(other.match(baseline, 'return_home')[0], .84)
        rescan.assert_not_called()

    def test_search_visit_can_return_without_selecting_a_blue_card(self):
        # Only the button area is from the 2026-12-15 capture.
        area = cv2.imread(str(ROOT / 'tests/fixtures/friend_return_home_wide.png'))
        for size, dy in [((1260, 2844), 0), ((1316, 2832), -18)]:
            with self.subTest(size=size):
                helper = self.return_home_matcher(size)
                frame = self.friend_cards([(11, 1), (159, 2), (307, 3), (455, 4)], 0, dy=dy)
                frame[1018+dy:1147+dy, 515:610] = area
                frame = self.resize_phone(frame, size)
                self.assertIsNone(helper.card_layout(frame))
                score, (x, y) = helper.require_return_home(frame, force=True)
                self.assertGreaterEqual(score, .84)
                self.assertAlmostEqual(x, 560, delta=3)
                self.assertAlmostEqual(y, 1092+dy, delta=3)
                saved = helper.positions['return_home'].box('return_home')
                self.assertIsNotNone(saved)
                for bad in ('two_cards', 'covered', 'duplicate'):
                    sample = frame.copy()
                    if bad == 'two_cards':
                        sample[1196+dy:, 300:] = 0
                    elif bad == 'covered':
                        sample[1018+dy:1147+dy, 515:610] = 0
                    else:
                        sample[1018+dy:1147+dy, 480:547] = frame[1018+dy:1147+dy, 527:594]
                        sample[1018+dy:1147+dy, 556:623] = frame[1018+dy:1147+dy, 527:594]
                    self.assertLess(helper.match(sample, 'return_home')[0], .84, bad)
                    self.assertEqual(helper.positions['return_home'].box('return_home'), saved)

    def test_scrolled_blue_row_ignores_clipped_ends_but_requires_three_full_cards(self):
        helper = self.return_home_matcher((1260, 2844))
        frame = self.friend_cards([(104, 1), (249, 2), (393, 3)], 0, pitch=144)
        frame[1196:1375, :93] = (252, 239, 218)
        frame[1196:1375, 539:617] = (252, 239, 218)
        frame[1018:1147, 515:610] = cv2.imread(str(ROOT / 'tests/fixtures/friend_return_home_wide.png'))
        self.assertGreaterEqual(helper.match(frame, 'return_home')[0], .84)
        frame[1196:1375, 104:238] = 0
        self.assertLess(helper.match(frame, 'return_home')[0], .84)

    def test_return_home_failure_does_not_replace_cache_and_preserves_diagnostic(self):
        frame, area = self.compact_return_home_frame()
        helper = self.return_home_matcher((1316, 2832))
        positions = helper.positions['return_home']
        saved = (529, 1031, 592, 1137)
        positions.save(return_home=saved)
        frame[1018:1147, 515:610] = 0
        with patch.object(self.runner, 'log') as log:
            with self.assertRaisesRegex(FarmStopped, '回家按钮'):
                helper.require_return_home(frame, force=True)
            self.assertTrue(any('最高分' in args.args[0] for args in log.call_args_list))
        self.assertEqual(positions.box('return_home'), saved)
        self.assertEqual(len(list((self.runner.data / 'farm_diagnostics').glob('*friend_return_home*.jpg'))), 1)
        # Put two equally plausible intermediate-scale buttons inside the fallback area.
        button = area[13:119, 14:77]
        frame[1005:1111, 480:543] = button
        frame[1055:1161, 565:628] = button
        with patch.object(self.runner, 'log') as log:
            with self.assertRaisesRegex(FarmStopped, '回家按钮'):
                helper.require_return_home(frame, force=True)
            self.assertTrue(any('歧义' in args.args[0] for args in log.call_args_list))
        self.assertEqual(positions.box('return_home'), saved)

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

    def test_persistent_overlay_and_unchanged_legacy_markers_are_checked_without_replay(self):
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
        reference = f.frame()
        markers = f.markers(reference)
        quota = FriendQuota(self.runner.data)
        with patch('friend_harvest.save_diagnostic', return_value='diagnostic.jpg'):
            current, sent = f.harvest_current_friend(
                reference, markers, time.monotonic() + 90, quota=quota)
        self.assertIs(current, reference)
        self.assertEqual(sent, 12)
        self.assertFalse(overlay[0])
        self.assertEqual(f.markers.call_count, 4)  # Initial scan and three rechecks.
        self.assertEqual(FriendQuota(self.runner.data).remaining(), 188)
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

    def test_unstable_count_skips_without_reopening_or_replay(self):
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
        f.markers = MagicMock(side_effect=[[(300, 700)], [], [(300, 700)]])
        f.tap = MagicMock()
        with patch('friend_harvest.save_diagnostic', return_value='before.jpg'):
            frame, sent = f.harvest_current_friend(original, [(300, 700)], time.monotonic() + 90)
        self.assertIs(frame, after)
        self.assertEqual(sent, 1)
        self.assertEqual(f.markers.call_count, 3)
        f.tap.assert_not_called()
        self.runner.click_batch_on_device.assert_called_once()

    def test_overlay_reopened_only_for_verified_remaining_marker(self):
        f = self.harvester
        original = np.random.default_rng(8).integers(0, 256, (1422, 630, 3), dtype=np.uint8)
        after_one = original.copy()
        after_two = original.copy()
        f.frame = MagicMock(side_effect=[after_one, after_one, after_two, after_two])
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
        f.frame = MagicMock(side_effect=[residual, finished])
        f.read_game_quota = MagicMock(side_effect=[(0, 200), (4, 200), (7, 200)])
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
                         [7, 3])
        self.assertEqual(f.open_scissors.call_count, 2)
        self.assertIs(f.next_friend.call_args.args[0], finished)
        f.next_friend.assert_called_once()

    def test_interrupted_with_residual_markers_does_not_switch_friend(self):
        f = self.harvester
        reference = np.zeros((1422, 630, 3), dtype=np.uint8)
        f.refresh_for_target = MagicMock(return_value=reference)
        f.markers = MagicMock(return_value=[(150, 700)])
        f.open_scissors = MagicMock(return_value=reference)
        f.harvest_game_budget = MagicMock(return_value=(None, False))
        f.next_friend = MagicMock()
        f.ensure_home = MagicMock()
        f.run(time.monotonic() + 90)
        f.next_friend.assert_not_called()
        f.ensure_home.assert_called_once()

    def test_short_wait_does_not_open_friends(self):
        self.harvester.frame = MagicMock()
        self.harvester.run(time.monotonic() + 10)
        self.harvester.frame.assert_not_called()

    def test_empty_friends_are_checked_until_carousel_end(self):
        f = self.harvester
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        f.refresh_for_target = MagicMock(return_value=frame)
        f.markers = MagicMock(return_value=[])
        f.next_friend = MagicMock(side_effect=[frame] * 4 + [None])
        f.go_home = MagicMock()
        self.assertIs(f.run(time.monotonic() + 90), False)
        self.assertEqual(f.next_friend.call_count, 5)
        f.go_home.assert_called_once()
        f.refresh_for_target.assert_called_once()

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

    def test_custom_crop_without_matches_scans_up_to_500_friends(self):
        f = self.harvester
        frame = self.board_frame([])
        self.runner.settings_provider = lambda: {'friend_crop': CUSTOM_FRIEND_CROP}
        self.runner.log = MagicMock()
        f.crop_samples = MagicMock(return_value={'sample': object()})
        f.refresh_for_target = MagicMock(return_value=frame)
        f.markers = MagicMock(return_value=[(150, 700)])
        f.target_crop_markers = MagicMock(return_value=([], True))
        f.next_friend = MagicMock(return_value=frame)
        f.go_home = MagicMock()
        self.assertIs(f.run(time.monotonic() + 90), False)
        self.assertEqual(f.markers.call_count, 500)
        self.assertEqual(f.next_friend.call_count, 499)
        f.refresh_for_target.assert_called_once()
        f.go_home.assert_called_once()
        self.assertTrue(any('未确认匹配' in c.args[0] for c in self.runner.log.call_args_list))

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

    def test_no_targets_refreshes_once_per_round(self):
        f = self.harvester
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        f.open_list = MagicMock(return_value=frame)
        f.visit_marked_from_list = MagicMock(return_value=None)
        self.assertIsNone(f.refresh_for_target(time.monotonic() + 90, []))
        f.open_list.assert_called_once_with(refresh=True)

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

    def test_thin_avatar_review_requires_two_frames_and_excludes_competing_card(self):
        f = self.harvester
        cards = [(23, 1), (171, 2), (319, 3)]
        before = self.friend_cards(cards, 1)
        after = self.friend_cards(cards, 2)
        avatar = np.full((48, 48), 240, dtype=np.uint8)
        cv2.circle(avatar, (24, 24), 16, 40, 1)
        cv2.line(avatar, (15, 32), (31, 19), 30, 1)
        cv2.circle(avatar, (20, 18), 2, 55, -1)
        shifted = cv2.warpAffine(avatar, np.float32([[1, 0, .5], [0, 1, .25]]), (48, 48),
                                 borderMode=cv2.BORDER_REPLICATE)
        name = np.zeros((28, 80), dtype=np.float32)
        name[10:18, 10:30] = 80
        name[5:17, 40:50] = 120
        scores = f.card_scores((avatar, name), (shifted, name))
        self.assertLess(scores[1], .78)
        self.assertGreaterEqual(f.review_card_avatar((avatar, name), (shifted, name), scores), .88)
        base_identity = f.card_identity
        for case in ('matched', 'intermittent', 'competing'):
            with self.subTest(case=case):
                def identify(frame, card):
                    if frame is before and card[0] == 171:
                        return avatar, name
                    if case == 'competing' and frame is before and card[0] == 319:
                        return shifted, name
                    if frame is after and card[4]:
                        return shifted, name
                    return base_identity(frame, card)

                frames = [before, after, after] if case == 'matched' else (
                    [after, before] * 4 if case == 'intermittent' else [after] * 8)
                f.card_identity = identify
                f.match = MagicMock(return_value=(1., (0, 0)))
                f.frame = MagicMock(side_effect=frames)
                f.tap = MagicMock()
                self.runner.wait = MagicMock()
                if case == 'matched':
                    self.assertIs(f.next_friend(before), after)
                    self.assertEqual(f.frame.call_count, 3)
                else:
                    with self.assertRaisesRegex(FarmStopped, '未重复点击'):
                        f.next_friend(before)
                f.tap.assert_called_once()

    def nameless_cards(self, entries, selected, *, nameless=(2,), dy=0):
        frame = self.friend_cards(entries, selected, dy=dy)
        top = 1196 + dy
        for left, ident in entries:
            if ident in nameless:
                frame[top+96:top+111, left+16:left+120] = frame[top+95, left+16:left+120]
        layout = self.harvester.card_layout(frame)
        avatar, _ = self.harvester.card_identity(frame, layout[0])
        portrait = cv2.resize(avatar[12:36, 12:36], (39, 35))
        frame[165:200, 51:90] = portrait[:, :, None]
        return frame

    def test_nameless_right_neighbor_requires_two_frames_across_sizes(self):
        f = self.harvester
        f.match = MagicMock(return_value=(1., (0, 0)))
        self.runner.wait = MagicMock()
        for size, dy, after_nameless in [((1260, 2844), 0, (2,)), ((1080, 2504), -48, ())]:
            with self.subTest(size=size):
                before = self.resize_phone(self.nameless_cards([(23, 1), (171, 2), (319, 3)], 1, dy=dy), size)
                after = self.resize_phone(self.nameless_cards([(60, 1), (208, 2), (356, 3)], 2,
                                                              nameless=after_nameless, dy=dy), size)
                f.frame = MagicMock(side_effect=[after, after])
                f.tap = MagicMock()
                self.assertIs(f.next_friend(before), after)
                self.assertEqual(f.frame.call_count, 2)
                f.tap.assert_called_once()

    def test_right_neighbor_with_blank_name_stops_if_identity_evidence_is_incomplete(self):
        f = self.harvester
        self.runner.wait = MagicMock()
        self.runner.log = MagicMock()
        f.match = MagicMock(return_value=(1., (0, 0)))
        entries = [(23, 1), (171, 2), (319, 3)]
        for case in ('duplicate avatar', 'occluded header', 'intermittent', 'conflicting names', 'no avatar'):
            with self.subTest(case=case):
                named = () if case == 'conflicting names' else (2,)
                before = self.nameless_cards(entries, 1, nameless=named)
                after = self.nameless_cards(entries, 2, nameless=named)
                if case == 'duplicate avatar':
                    # A differently named companion uses exactly the target portrait.
                    before[1220:1278, 359:417] = before[1220:1278, 211:269]
                elif case == 'occluded header':
                    after[145:220, 25:155] = 0
                elif case == 'conflicting names':
                    after[1292:1307, 187:291] = after[1292:1307, 335:439]
                elif case == 'no avatar':
                    for frame in (before, after):
                        frame[1220:1278, 211:269] = 200
                f.frame = MagicMock(side_effect=[after, before] * 4 if case == 'intermittent' else [after] * 8)
                f.tap = MagicMock()
                self.runner.log.reset_mock()
                with self.assertRaisesRegex(FarmStopped, '未重复点击'):
                    f.next_friend(before)
                f.tap.assert_called_once()
                trace = ' '.join(args[0] for args, _ in self.runner.log.call_args_list)
                if case == 'duplicate avatar':
                    self.assertIn('存在其他候选头像或身份相近', trace)
                    self.assertIn('目标 0.000/1.000', trace)
                    self.assertIn('姓名区域空白', trace)

    def test_nameless_current_and_right_neighbor_can_cross_carousel_edge(self):
        f = self.harvester
        self.runner.wait = MagicMock()
        self.runner.swipe = MagicMock()
        f.match = MagicMock(return_value=(1., (0, 0)))
        f.tap = MagicMock()
        edge = self.nameless_cards([(171, 1), (319, 3), (467, 2)], 2, nameless=(2, 4))
        entries = [(23, 1), (171, 3), (319, 2), (467, 4)]
        loaded = self.nameless_cards(entries, 2, nameless=(2, 4))
        after = self.nameless_cards([(23, 3), (171, 2), (319, 4)], 4, nameless=(2, 4))
        f.frame = MagicMock(side_effect=[loaded, loaded, after, after])
        self.assertIs(f.next_friend(edge), after)
        self.runner.swipe.assert_called_once()
        f.tap.assert_called_once_with(536, 1253)

    def test_failed_switch_saves_boxed_and_unmodified_screenshots(self):
        f = self.harvester
        entries = [(23, 1), (171, 2), (319, 3)]
        before = self.nameless_cards(entries, 1)
        after = before.copy()
        self.runner.wait = MagicMock()
        f.match = MagicMock(return_value=(1., (0, 0)))
        f.frame = MagicMock(return_value=after)
        f.tap = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '未重复点击'):
            f.next_friend(before)
        f.tap.assert_called_once()
        folder = self.runner.data / 'farm_diagnostics'
        with Image.open(next(folder.glob('*friend_switch_before*.jpg'))) as image:
            r, g, b = image.getpixel((240, 1246))
            self.assertGreater(r - g, 100)  # Red mark at the top of the tap circle.
            r, g, b = image.getpixel((172, 1260))
            self.assertGreater(r - b, 50)  # Yellow left edge of the intended card.
        with Image.open(next(folder.glob('*friend_switch_after*.jpg'))) as marked:
            r, g, b = marked.getpixel((24, 1260))
            self.assertGreater(r - b, 50)  # Yellow left edge of the final highlighted card.
        with Image.open(next(folder.glob('*friend_position*.jpg'))) as raw:
            r, g, b = raw.getpixel((24, 1260))
            self.assertLess(r - b, 50)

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

    def test_edge_highlight_joined_to_border_allows_page_swipe(self):
        f = self.harvester
        selected = 3
        entries = [(23, 0), (171, 1), (319, 2), (467, selected)]
        loaded_entries = [(23, 1), (171, 2), (319, selected), (467, 4)]
        f.match = MagicMock(return_value=(1., (0, 0)))
        self.runner.wait = MagicMock()
        for dy, size in [(0, (1260, 2844)), (-24, (1080, 2400))]:
            with self.subTest(dy=dy, size=size):
                edge = self.friend_cards(entries, selected, dy=dy)
                bottom = 1196 + dy + 179
                edge[bottom:bottom+16, 95:, :] = (202, 230, 245)
                edge = self.resize_phone(edge, size)
                # The full-height yellow mask has joined the card to the border.
                hsv = cv2.cvtColor(edge[1000:], cv2.COLOR_BGR2HSV)
                yellow = cv2.inRange(hsv, (5, 12, 210), (40, 110, 255))
                self.assertEqual(f.card_components(yellow, 1000, True), [])
                self.assertEqual(f.card_layout(edge)[0][0], 467)
                loaded = self.resize_phone(self.friend_cards(loaded_entries, selected, dy=dy), size)
                after = self.resize_phone(self.friend_cards(loaded_entries, 4, dy=dy), size)
                f.frame = MagicMock(side_effect=[loaded, loaded, after])
                f.tap = MagicMock()
                self.runner.swipe = MagicMock()
                self.assertIs(f.next_friend(edge), after)
                self.runner.swipe.assert_called_once()
                f.tap.assert_called_once()

    def test_adjacent_card_uses_visible_row_when_blue_ornament_extends_above_it(self):
        f = self.harvester
        cards = [(23, 1), (171, 2), (319, 3)]
        before = self.friend_cards(cards, 1)
        before[1178:1196, 197:281] = (252, 239, 218)
        after = self.friend_cards(cards, 2)
        current, row = f.card_layout(before)
        self.assertEqual(f.adjacent_card(current, row)[1:4], (1196, 138, 179))
        f.match = MagicMock(return_value=(1., (0, 0)))
        f.frame = MagicMock(return_value=after)
        f.tap = MagicMock()
        self.assertIs(f.next_friend(before), after)
        f.tap.assert_called_once()

    def test_still_on_original_with_stable_neighbor_retries_at_most_once(self):
        f = self.harvester
        frame = self.friend_cards([(23, 1), (171, 2), (319, 3)], 1)
        f.tap = MagicMock()
        f.frame = MagicMock(return_value=frame)
        f.match = MagicMock(return_value=(1., (0, 0)))
        self.runner.wait = MagicMock()
        self.runner.log = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '已复点一次'):
            f.next_friend(frame)
        self.assertEqual(f.tap.call_args_list, [call(240, 1253)] * 2)
        self.assertEqual(len(list((self.runner.data / 'farm_diagnostics').glob('*friend_switch_*.jpg'))), 2)
        self.assertIn('姓名/头像', ' '.join(args[0] for args, _ in self.runner.log.call_args_list))

    def test_switch_to_third_instead_of_second_stops_without_repeat_tap(self):
        f = self.harvester
        cards = [(23, 1), (171, 2), (319, 3)]
        frame = self.friend_cards(cards, 1)
        wrong = self.friend_cards(cards, 3)
        f.tap = MagicMock()
        f.frame = MagicMock(side_effect=[wrong] + [frame] * 7)
        f.match = MagicMock(return_value=(1., (0, 0)))
        self.runner.wait = MagicMock()
        with self.assertRaisesRegex(FarmStopped, '未重复点击'):
            f.next_friend(frame)
        f.tap.assert_called_once()
        self.assertEqual(f.frame.call_count, 8)

    def test_legacy_remaining_daily_touch_resets_next_day(self):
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
            self.assertEqual(quota.remaining(), 0)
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
             patch.object(self.harvester, 'harvest_game_budget', return_value=(frame, False)) as harvest, \
             patch.object(self.harvester, 'go_home'):
            self.assertFalse(self.harvester.run(time.monotonic() + 90, should_stop=lambda: harvest.called))
        harvest.assert_called_once()
        self.assertEqual(harvest.call_args.args[1][0], marker)

    def test_named_samples_are_independent_and_used_as_matching_candidates(self):
        from crops import friend_crop_choices
        from seedbar_calibration import save_device_seed

        names = ('雨后铃兰', '橙色雏菊')
        rng = np.random.default_rng(19)
        samples = [rng.integers(20, 230, (28, 36, 3), dtype=np.uint8) for _ in names]
        for name, sample in zip(names, samples):
            save_device_seed(Image.fromarray(sample[:, :, ::-1]), friend_crop_sample_path(self.runner.data, name))
        self.assertTrue(set(names).issubset(friend_crop_choices(self.runner.data)))
        marker = (150, 700)
        frame = self.board_frame([])
        x, y = self.harvester.crop_point(marker, 36)
        frame[y-14:y+14, x-18:x+18] = samples[0]
        loaded = self.harvester.crop_samples(names[0])
        self.assertEqual(set(loaded), set(names))
        self.assertEqual(self.harvester.target_crop_markers(frame, [marker], names[0], loaded), ([marker], False))
        self.assertEqual(self.harvester.target_crop_markers(frame, [marker], names[1], loaded), ([], False))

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

    def test_fixed_crop_prioritizes_position_without_vetoing_other_candidates(self):
        f = self.harvester
        crop = CUSTOM_FRIEND_CROP
        rng = np.random.default_rng(23)
        flower = rng.integers(20, 230, (28, 36, 3), dtype=np.uint8)
        other = rng.integers(20, 230, (28, 36, 3), dtype=np.uint8)
        chosen, second, third = (150, 760), (36, 740), (360, 800)
        center = f.crop_point(chosen, 36)
        f.probe_record = MagicMock(return_value=(*center, 0))
        f.crop_samples = MagicMock(return_value={crop: flower})
        self.runner.settings_provider = lambda: {'friend_crop_probe': True, 'friend_crop': crop}

        def garden(flowers, *, dx=0, dy=0, hide_rim=False):
            frame = self.board_frame(flowers, dx=dx, dy=dy, hide_rim=hide_rim)
            for marker, sample in flowers.items():
                x, y = f.crop_point(marker, 36)
                frame[y+dy-14:y+dy+14, x+dx-18:x+dx+18] = sample
            return frame

        mismatch = garden({chosen: other, second: flower}, dx=7, dy=13)
        hit = garden({chosen: flower, second: flower, third: other})
        once = garden({second: flower, third: other})
        twice = garden({third: other})
        unknown = garden({second: other}, hide_rim=True)
        f.refresh_for_target = MagicMock(return_value=mismatch)
        f.next_friend = MagicMock(side_effect=[hit, unknown, None])
        f.go_home = MagicMock()
        f.harvest_game_budget = MagicMock(side_effect=[(once, False), (twice, False)])
        self.runner.log = MagicMock()
        with patch.object(f, 'markers', wraps=f.markers) as scan:
            self.assertIs(f.run(time.monotonic() + 120), False)
        self.assertEqual(len(scan.call_args_list), 3)
        for args, frame in zip(scan.call_args_list, [mismatch, hit, unknown]):
            self.assertIs(args.args[0], frame)
        self.assertEqual([len(c.args[1]) for c in f.harvest_game_budget.call_args_list], [2, 3])
        self.assertIs(f.next_friend.call_args_list[0].args[0], once)
        log = ' '.join(c.args[0] for c in self.runner.log.call_args_list)
        for label in ('已确认一株', '按整园同品种处理', '切换和复查', '其中取图及归一化'):
            self.assertIn(label, log)

    def test_fixed_crop_falls_back_when_scissors_missing_or_flower_covered(self):
        f = self.harvester
        marker = (150, 700)
        x, y = f.crop_point(marker, 36)
        samples = {'目标': np.zeros((28, 36, 3), dtype=np.uint8)}
        record = (x, y, 0)
        missing = self.board_frame([])
        self.assertEqual(f.probe_crop(missing, record, '目标', samples), ('复查', '预筛位置未确认唯一小剪刀'))
        overlap = self.board_frame([marker, (marker[0]+20, marker[1]+38)])
        self.assertEqual(f.probe_crop(overlap, record, '目标', samples), ('复查', '花朵被遮挡'))

    def test_near_match_on_first_frame_only_allows_recapture(self):
        f = self.harvester
        marker = (166, 899)
        initial, fresh, after = (self.board_frame([marker]) for _ in range(3))
        self.runner.settings_provider = lambda: {'friend_crop': CUSTOM_FRIEND_CROP}
        self.runner.wait = MagicMock()
        f.crop_samples = MagicMock(return_value={CUSTOM_FRIEND_CROP: object()})
        f.refresh_for_target = MagicMock(return_value=initial)
        f.close_target_overlay = MagicMock(return_value=fresh)
        f.frame = MagicMock(return_value=fresh)
        f.markers = MagicMock(side_effect=[[marker], [marker], []])
        f.crop_scores = MagicMock(side_effect=[[(.81, CUSTOM_FRIEND_CROP)], [(.92, CUSTOM_FRIEND_CROP)]])
        f.confirm_friend_identity = MagicMock(return_value=fresh)
        f.harvest_game_budget = MagicMock(return_value=(after, False))
        f.next_friend = MagicMock(return_value=None)
        f.go_home = MagicMock()
        self.assertIs(f.run(time.monotonic() + 90), False)
        f.frame.assert_called_once()
        f.harvest_game_budget.assert_called_once()
        self.assertIs(f.harvest_game_budget.call_args.args[0], fresh)
        self.assertEqual(f.harvest_game_budget.call_args.args[1], [marker])

    def test_legacy_target_crop_helper_resumes_after_temporary_zero_matches(self):
        f = self.harvester
        initial = np.zeros((1422, 630, 3), dtype=np.uint8)
        after_first = initial.copy()
        refreshed = initial.copy()
        after_second = initial.copy()
        selected, prior_other, current_other = (150, 770), (250, 740), (252, 741)
        self.runner.settings_provider = lambda: {'friend_crop': CUSTOM_FRIEND_CROP}
        self.runner.wait = MagicMock()
        f.crop_samples = MagicMock(return_value={CUSTOM_FRIEND_CROP: object()})
        f.refresh_for_target = MagicMock(return_value=initial)
        f.harvest_target = MagicMock(side_effect=[(after_first, True), (after_second, True)])
        f.frame = MagicMock(return_value=refreshed)
        f.close_target_overlay = MagicMock(return_value=refreshed)
        f.markers = MagicMock(side_effect=[[prior_other], [current_other], []])
        f.target_crop_markers = MagicMock(side_effect=[([], True),
                                                        ([current_other], False), ([], False)])
        f.next_friend = MagicMock(return_value=None)
        f.go_home = MagicMock()
        result = f.harvest_matching_crops(
            initial, [selected, prior_other], [selected, prior_other], CUSTOM_FRIEND_CROP,
            {}, FriendQuota(self.runner.data), time.monotonic()+90, None)
        self.assertIs(result, after_second)
        f.frame.assert_called_once()
        self.assertIs(f.close_target_overlay.call_args.args[0], after_first)
        self.assertIs(f.harvest_target.call_args.args[0], refreshed)
        self.assertEqual(f.harvest_target.call_args.args[2], [current_other])
        f.next_friend.assert_not_called()

    def test_legacy_target_helper_waits_for_animation_before_returning(self):
        f = self.harvester
        initial = self.screenshot_with_return_area('friend_garden_return_home.png')
        animation, recovered, rechecked, neighbor = (initial.copy() for _ in range(4))
        animation[950:1210, 475:630] = 0
        target = (166, 899)
        self.runner.settings_provider = lambda: {'friend_crop': CUSTOM_FRIEND_CROP}
        self.runner.wait = MagicMock()
        f.crop_samples = MagicMock(return_value={CUSTOM_FRIEND_CROP: object()})
        f.refresh_for_target = MagicMock(return_value=initial)
        overlay = initial.copy()
        self.mark_selected_plot(overlay, target)
        f.open_target_scissors = MagicMock(return_value=overlay)
        match = f.match
        f.match = MagicMock(side_effect=lambda frame, name: (1., (315, 1280))
                            if frame is overlay and name == 'large_scissors' else match(frame, name))
        f.frame = MagicMock(side_effect=[animation, animation, recovered, rechecked])
        f.markers = MagicMock(side_effect=lambda frame: [target] if frame is initial else [])
        f.target_crop_markers = MagicMock(return_value=([], False))
        f.next_friend = MagicMock(side_effect=[neighbor, None])
        f.go_home = MagicMock()
        f.tap = MagicMock()
        quota = FriendQuota(self.runner.data)
        quota.reserve(193)

        result = f.harvest_matching_crops(
            initial, [target], [target], CUSTOM_FRIEND_CROP, {},
            quota, time.monotonic()+90, None)
        self.assertIs(result, rechecked)

        f.tap.assert_called_once_with(315, 1280)
        self.assertEqual(quota.remaining(), 6)
        self.assertEqual(f.frame.call_count, 4)
        scans = [args[0] for args, _ in f.markers.call_args_list]
        expected_scans = [recovered, rechecked, rechecked]
        self.assertEqual(len(scans), len(expected_scans))
        self.assertTrue(all(scan is expected for scan, expected in zip(scans, expected_scans)))
        f.next_friend.assert_not_called()

    def test_target_animation_recovery_still_requires_same_friend(self):
        f = self.harvester
        original = self.screenshot_with_return_area('friend_garden_return_home.png')
        animation, other_friend = original.copy(), original.copy()
        animation[950:1210, 475:630] = 0
        self.runner.wait = MagicMock()
        f.frame = MagicMock(return_value=other_friend)
        f.friend_similarity = MagicMock(return_value=.68)
        f.tap = MagicMock()

        with self.assertRaisesRegex(FarmStopped, '头像姓名持续不匹配'):
            f.close_target_overlay(original, animation)

        self.assertEqual(f.frame.call_count, 3)
        f.tap.assert_not_called()

    def test_target_animation_wait_is_bounded(self):
        f = self.harvester
        original = self.screenshot_with_return_area('friend_garden_return_home.png')
        animation = np.zeros_like(original)
        self.runner.wait = MagicMock()
        f.frame = MagicMock(return_value=animation)
        f.tap = MagicMock()

        with self.assertRaisesRegex(FarmStopped, '未能确认 return_home'):
            f.close_target_overlay(original, animation)

        self.assertEqual(f.frame.call_count, 5)
        f.tap.assert_not_called()

    def mark_selected_plot(self, frame, marker, height=94):
        x, y = self.harvester.crop_point(marker, 0)
        vertices = np.array([(x - 49, y + height - 23), (x, y + height),
                             (x + 49, y + height - 23)], dtype=np.int32)
        cv2.polylines(frame, [vertices], False, (130, 223, 255), 5)

    def test_selected_plot_requires_new_unique_gold_edges(self):
        f = self.harvester
        frame = self.board_frame([])
        target, neighbor, other = (166, 899), (166, 833), (232, 866)
        self.mark_selected_plot(frame, other)
        self.assertIsNone(f.selected_plot(frame, frame, [target, neighbor, other]))
        for marker, height in ((target, 94), (neighbor, 116), (other, 94)):
            base = self.board_frame([]) if marker == other else frame
            overlay = base.copy()
            self.mark_selected_plot(overlay, marker, height)
            self.assertEqual(f.selected_plot(base, overlay, [target, neighbor, other]), marker)
        overlay = frame.copy()
        self.mark_selected_plot(overlay, target)
        self.mark_selected_plot(overlay, neighbor)
        self.assertIsNone(f.selected_plot(frame, overlay, [target, neighbor, other]))

    def test_wrong_selection_skips_without_using_quota_and_continues_same_friend(self):
        f = self.harvester
        initial = self.board_frame([])
        target, other, neighbor = (166, 899), (234, 868), (166, 833)
        wrong, correct, refreshed = initial.copy(), initial.copy(), initial.copy()
        after = initial.copy()
        self.mark_selected_plot(wrong, neighbor)
        self.mark_selected_plot(correct, other)
        f.open_target_scissors = MagicMock(side_effect=[wrong, correct])
        f.match = MagicMock(return_value=(1., (315, 1280)))
        f.frame = MagicMock(return_value=after)
        f.close_target_overlay = MagicMock(side_effect=[refreshed, after])
        f.markers = MagicMock(side_effect=[[target, other, neighbor], [target, neighbor], [target, neighbor]])
        f.target_crop_markers = MagicMock(side_effect=[([target, other], True), ([], False)])
        f.recheck_crop_targets = MagicMock(return_value=(after, [target, neighbor], []))
        f.harvest_diagnostic = MagicMock()
        f.tap = MagicMock()
        quota = FriendQuota(self.runner.data)
        current = f.harvest_matching_crops(initial, [target, other, neighbor], [target, other],
                                           CUSTOM_FRIEND_CROP, {}, quota, time.monotonic()+90, None)
        self.assertIs(current, after)
        self.assertEqual([args.args[0] for args in f.open_target_scissors.call_args_list], [target, other])
        f.tap.assert_called_once_with(315, 1280)
        self.assertEqual(quota.remaining(), 199)

    def test_unconfirmed_selection_is_not_retried_when_marker_shifts(self):
        f = self.harvester
        frame = self.board_frame([])
        target, shifted = (166, 899), (167, 898)
        f.harvest_target = MagicMock(return_value=(frame, None))
        f.markers = MagicMock(return_value=[shifted])
        f.target_crop_markers = MagicMock(return_value=([shifted], False))
        f.harvest_diagnostic = MagicMock()
        quota = FriendQuota(self.runner.data)
        self.assertIs(f.harvest_matching_crops(frame, [target], [target], CUSTOM_FRIEND_CROP, {},
                                               quota, time.monotonic()+90, None), frame)
        f.harvest_target.assert_called_once()
        self.assertEqual(quota.remaining(), 200)

    def test_target_touch_accepts_disappearance_of_preconfirmed_neighbor(self):
        f = self.harvester
        target, neighbor, other = (166, 899), (166, 833), (250, 740)
        frame = np.zeros((1422, 630, 3), dtype=np.uint8)
        overlay, after = frame.copy(), frame.copy()
        f.open_target_scissors = MagicMock(return_value=overlay)
        f.selected_plot = MagicMock(return_value=target)
        f.match = MagicMock(return_value=(1., (315, 1280)))
        f.frame = MagicMock(return_value=after)
        f.close_target_overlay = MagicMock(return_value=after)
        f.tap = MagicMock()
        f.markers = MagicMock(return_value=[target, other])
        quota = FriendQuota(self.runner.data)
        self.assertTrue(f.harvest_target(frame, [target, neighbor, other], [target, neighbor],
                                         quota, time.monotonic()+90, None)[1])
        f.open_target_scissors.assert_called_once_with(target)
        f.tap.assert_called_once_with(315, 1280)
        self.assertEqual(quota.remaining(), 199)

    def test_legacy_unconfirmed_disappearance_rechecks_without_clicking(self):
        f = self.harvester
        target, other = (166, 899), (166, 833)
        initial = np.zeros((1422, 630, 3), dtype=np.uint8)
        overlay, after = initial.copy(), initial.copy()
        self.runner.settings_provider = lambda: {'friend_crop': CUSTOM_FRIEND_CROP}
        f.crop_samples = MagicMock(return_value={CUSTOM_FRIEND_CROP: object()})
        f.refresh_for_target = MagicMock(return_value=initial)
        f.open_target_scissors = MagicMock(return_value=overlay)
        f.selected_plot = MagicMock(return_value=target)
        f.match = MagicMock(return_value=(1., (315, 1280)))
        f.frame = MagicMock(return_value=after)
        f.close_target_overlay = MagicMock(return_value=after)
        f.markers = MagicMock(side_effect=lambda frame: [target, other] if frame is initial else [target])
        f.target_crop_markers = MagicMock(return_value=([target], True))
        f.next_friend = MagicMock(return_value=None)
        f.go_home = MagicMock()
        f.tap = MagicMock()
        self.runner.wait = MagicMock()
        with patch('friend_harvest.save_diagnostic', return_value='diagnostic.jpg') as save:
            result = f.harvest_matching_crops(
                initial, [target, other], [target], CUSTOM_FRIEND_CROP, {},
                FriendQuota(self.runner.data), time.monotonic()+90, None)
            self.assertIs(result, after)
        f.tap.assert_called_once_with(315, 1280)
        self.assertEqual(f.frame.call_count, 3)
        self.assertEqual(save.call_count, 2)
        f.next_friend.assert_not_called()
        self.assertEqual(FriendQuota(self.runner.data).remaining(), 199)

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
