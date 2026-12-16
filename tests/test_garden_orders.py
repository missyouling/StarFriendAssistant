import json
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call, patch

import numpy as np
from PIL import Image, ImageDraw

from farm import FarmStopped, GardenPositionUnavailable
from garden_control import GardenControl, GardenCoordinator
from garden_orders import (GardenOrders, OrderCount, OrderPanelBlocked, OrderScrollUnconfirmed,
                           OrderViewUnavailable, OrderVision)
from page_positions import PagePositions, REFERENCE_SIZE

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'assets' / 'orders'
FIXTURES = Path(__file__).parent / 'fixtures'


class GardenOrderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runner = Mock()
        self.runner.device.device = 'test-device'
        self.runner.data = Path(folder.name)
        self.publish = Mock()
        self.orders = GardenOrders(self.runner, ASSETS, self.publish)

    @staticmethod
    def list_frame(name, size=REFERENCE_SIZE):
        image = Image.new('RGB', REFERENCE_SIZE)
        with Image.open(FIXTURES / f'garden_orders_{name}.jpg') as crop:
            image.paste(crop, (130, 484))
        return OrderVision.frame(image.resize(size, Image.Resampling.LANCZOS))

    @staticmethod
    def scroll_offset(vision, before, after, direction):
        match = vision.measure_scroll(vision.scroll_strip(before), vision.rows(before), after,
                                      vision.scroll_strip(after), direction)
        assert match['result'] == 'matched', match
        return match['shift']

    def test_scan_starts_at_top_and_counts_overlap_once(self):
        size = (1080, 2504)
        top = self.list_frame('top', size)
        bottom = self.list_frame('bottom', size)
        vision = self.orders.vision
        self.assertIsNotNone(vision.panel(top))
        step = self.scroll_offset(vision, top, bottom, 1)
        self.assertAlmostEqual(step, 193, delta=3)
        self.assertEqual(self.scroll_offset(vision, bottom, top, -1), -step)
        self.assertEqual(self.scroll_offset(vision, bottom, bottom, 1), 0)
        with patch.object(self.orders, 'scroll', side_effect=[
                (top, -step), (top, 0), (bottom, step), (bottom, 0)]):
            count, _ = self.orders.scan_rows(bottom)
        self.assertEqual(count, OrderCount(5, 1))

    def test_real_refreshing_panel_and_shifted_layout_verify_anchors_and_rows(self):
        vision = self.orders.vision
        vision.positions = PagePositions(self.runner.data, 'test-phone', (1316, 2832), 'garden_orders')
        with Image.open(FIXTURES / 'garden_orders_scaled_refreshing.jpg') as panel:
            for scale, origin in ((1, (135, 451)), (.86, (210, 620)), (1.07, (90, 350))):
                with self.subTest(scale=scale, origin=origin):
                    image = Image.new('RGB', (1316, 2832))
                    scaled = panel.resize((round(panel.width*scale), round(panel.height*scale)), Image.Resampling.LANCZOS)
                    image.paste(scaled, origin)
                    frame = vision.frame(image)
                    if scale == 1:
                        self.assertIsNone(vision.match(frame, 'panel', (360, 400, 900, 690), .89))
                    layout = vision.panel_layout(frame)
                    self.assertIsNotNone(layout)
                    self.assertEqual(vision.positions.box('close'), layout.close)
                    found = vision.rows(frame)
                    self.assertEqual([kind for _, kind in found], ['refreshing'] * 5)
                    self.assertTrue(all(285 < b[0]-a[0] < 350 for a,b in zip(found, found[1:])))
                    self.assertEqual(self.scroll_offset(vision, frame, frame.copy(), 1), 0)
                    with patch.object(self.orders, 'capture', return_value=(frame, 34)):
                        self.orders.scroll(frame, 1)
                    self.runner.swipe.assert_called_with(layout.point(627, 1720), layout.point(627, 1546),
                                                         500, reference=REFERENCE_SIZE)

    def test_large_scroll_reuses_one_gesture_and_waits_for_the_list_to_settle(self):
        top = self.list_frame('top')
        vision = self.orders.vision
        base = vision.scroll_strip(top)
        moving = top.copy()
        settled = top.copy()
        later = top.copy()
        strips = {id(top): base, id(moving): np.roll(base, -95, axis=0),
                  id(settled): np.roll(base, -241, axis=0), id(later): np.roll(base, -241, axis=0)}
        with patch.object(vision, 'rows', return_value=[]), patch.object(
                vision, 'scroll_strip', side_effect=lambda frame: strips[id(frame)]), patch.object(
                self.orders, 'capture', side_effect=[(moving, 1), (settled, 2), (later, 3)]) as capture:
            frame, shift = self.orders.scroll(top, 1)
        self.assertEqual(shift, 241)
        self.assertIs(frame, later)
        self.assertEqual(capture.call_args_list, [call(stabilize=False)] * 3)
        self.runner.swipe.assert_called_once()
        self.runner.click.assert_not_called()

    def test_repeated_refresh_rows_follow_gesture_when_reverse_peak_is_one_row_away(self):
        before = self.list_frame('repeated_before')
        after = self.list_frame('repeated_after')
        vision = self.orders.vision
        before_rows = vision.rows(before)
        after_rows = vision.rows(after)
        self.assertEqual(len(before_rows), 5)
        self.assertEqual(len(after_rows), 5)
        self.assertTrue(all(row[1] == 'refreshing' for row in before_rows + after_rows))
        match = vision.measure_scroll(vision.scroll_strip(before), before_rows, after, vision.scroll_strip(after), 1)
        self.assertEqual(match['result'], 'matched')
        self.assertTrue(match['reverse_is_row_alias'])
        self.assertEqual(match['reverse_shift'], -116)
        self.assertEqual(match['shift'], 193)
        self.assertGreater(match['reverse_score'], match['score'])
        self.orders.scroll_speed = 700
        with patch.object(self.orders, 'capture', side_effect=[(after, 1), (after.copy(), 2)]) as capture:
            self.assertEqual(self.orders.scroll(before, 1)[1], 193)
        self.assertEqual(capture.call_count, 2)
        self.runner.swipe.assert_called_once_with((627, 1720), (627, 1546), 700, reference=REFERENCE_SIZE)
        self.runner.click_batch_on_device.assert_not_called()

    def test_a_reverse_peak_that_is_not_one_row_away_is_rejected(self):
        vision = self.orders.vision
        # A forward-direction candidate exists, but a stronger opposite motion
        # 244 pixels away cannot be explained by repeating 309-pixel rows.
        fake_response = np.zeros((589, 1), dtype=np.float32)
        fake_response[294+156, 0] = .91
        fake_response[294-88, 0] = .98
        old = np.random.default_rng(1).integers(0, 256, (1562, 94, 3), dtype=np.uint8)
        with patch('garden_orders.cv2.matchTemplate', return_value=fake_response):
            match = vision.scroll_match(old, old, 1, 309)
        self.assertEqual(match['result'], 'reverse')
        self.assertFalse(match['reverse_is_row_alias'])

    def test_list_endpoint_requires_two_frames_with_no_movement(self):
        top = self.list_frame('top')
        first, second = top.copy(), top.copy()
        with patch.object(self.orders, 'capture', side_effect=[(first, 0), (second, 1)]) as capture:
            frame, shift = self.orders.scroll(top, -1)
        self.assertIs(frame, second)
        self.assertEqual(shift, 0)
        self.assertEqual(capture.call_count, 2)
        self.runner.swipe.assert_called_once()

    def test_scroll_failure_keeps_panel_frames_after_close_and_records_scores(self):
        top = self.list_frame('top')
        orders = self.orders
        orders.last_image = Image.fromarray(top)
        orders.last_frame = top
        panel = top.copy()
        home = Image.new('RGB', REFERENCE_SIZE, 'orange')

        def close(_):
            orders.last_image = home
            orders.last_frame = orders.vision.frame(home)

        failed_match = dict(shift=12, score=.51, runner_up=.42, limit=293, threshold=.89, result='low_score')
        with patch.object(orders, 'capture', return_value=(panel, 0)), patch.object(
                orders, 'close_panel', side_effect=close), patch.object(
                orders.vision, 'scroll_match', side_effect=lambda *args: failed_match.copy()):
            with self.assertRaises(OrderScrollUnconfirmed) as error:
                orders.recount(top, pending=True)
        orders.diagnostic(str(error.exception))
        report_path, = (self.runner.data / 'farm_diagnostics').glob('*.json')
        report = json.loads(report_path.read_text(encoding='utf-8'))
        scroll = report['scroll']
        self.assertEqual(scroll['direction'], -1)
        self.assertEqual(scroll['attempts'][-1]['score'], .51)
        self.assertEqual(scroll['attempts'][-1]['shift'], 12)
        self.assertEqual(len(scroll['after_regions']), 3)
        with Image.open(report_path.parent / scroll['before_image']) as before, Image.open(
                report_path.parent / scroll['after_image']) as after:
            self.assertEqual(before.getpixel((0, 0)), after.getpixel((0, 0)))
            self.assertNotEqual(home.getpixel((0, 0)), after.getpixel((0, 0)))
        self.runner.swipe.assert_called_once()
        self.runner.click_batch_on_device.assert_not_called()

    def test_new_scroll_failure_stage_saves_diagnostic_after_submission_failure(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        orders = Mock(due=0)
        orders.step.side_effect = [FarmStopped('绿勾仍在'), OrderScrollUnconfirmed('滚动未确认'),
                                   OrderScrollUnconfirmed('再次滚动未确认')]
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(), make_orders=lambda: orders)
        with patch('garden_control.time.monotonic') as now:
            for timestamp in (0, 10, 70):
                now.return_value = timestamp
                worker.service_orders()
        self.assertEqual(orders.diagnostic.call_args_list, [call('绿勾仍在'), call('滚动未确认')])

    @staticmethod
    def garden_with_ready():
        with Image.open(FIXTURES / 'garden_caravan.jpg') as source:
            image = source.convert('RGB')
        with Image.open(FIXTURES / 'garden_orders_ready_drone.jpg') as crop:
            image.paste(crop, (727, 950))
        return image

    def test_ready_bubble_uses_icon_with_different_stock_numbers(self):
        image = self.garden_with_ready()
        draw = ImageDraw.Draw(image)
        draw.rectangle((800, 1087, 1051, 1123), fill='#536d91')
        draw.text((880, 1090), '10000/3', fill='white')
        frame = self.orders.vision.frame(image)
        state, point = self.orders.read_bubble(frame)
        self.assertEqual(state, 'ready')
        self.assertAlmostEqual(point[0], 924, delta=3)
        self.assertAlmostEqual(point[1], 1061, delta=3)
        self.runner.device.recognize.assert_not_called()

    def test_visible_title_without_verified_close_never_taps_cached_position(self):
        vision = self.orders.vision
        vision.positions = PagePositions(self.runner.data, 'test-phone', (1316, 2832), 'garden_orders')
        frame = self.list_frame('top')
        self.assertIsNotNone(vision.panel_layout(frame))
        changed = frame.copy()
        changed[535:690, 1015:1160] = 0
        with self.assertRaisesRegex(OrderPanelBlocked, '关闭按钮'):
            self.orders.recount(changed)
        self.runner.click.assert_not_called()

    def test_order_timer_log_includes_date_when_it_crosses_midnight(self):
        self.orders.read_timer = Mock(return_value=10170)
        wall_now = datetime(2026, 12, 3, 21, 10, 35).timestamp()
        with patch('garden_orders.time.monotonic', return_value=55), patch('garden_orders.time.time', return_value=wall_now):
            self.assertTrue(self.orders.set_timer(50, None))
        self.assertEqual(self.orders.due, 10220)
        self.runner.log.assert_any_call('花园订单倒计时读数 10170 秒，下次检查 2026-12-04 00:00:00。')

    def test_real_order_bubble_reads_timer_without_sending_touches(self):
        orders = self.orders
        orders.save(OrderCount(0, 5))
        with Image.open(FIXTURES / 'garden_caravan.jpg') as source:
            image = source.convert('RGB')
        self.runner.device.recognize.return_value = '03:36:49\n'
        with patch('garden_orders.time.monotonic', return_value=50):
            self.assertTrue(orders.step(image, 46))
        self.assertEqual(orders.due, 46 + 3*3600 + 36*60 + 49)
        messages = [c.args[0] for c in self.runner.log.call_args_list]
        self.assertTrue(any('沿用传入截图' in m and '订单面板检查' in m and '主页与气泡识别' in m for m in messages))
        self.assertTrue(any('订单倒计时 OCR' in m for m in messages))
        self.runner.screenshot.assert_not_called()
        self.runner.transition_screenshot.assert_not_called()
        matches = orders.vision.recognition_details(orders.last_frame)
        for name in ('timer', 'bubble_outline', 'timer_digits'):
            self.assertTrue(matches[name]['accepted'], matches)
        self.runner.click_batch_on_device.assert_not_called()
        self.runner.click.assert_not_called()

    def test_order_failure_saves_marked_image_and_rejected_matches(self):
        image = self.garden_without_entry()
        ImageDraw.Draw(image).rectangle((872, 1006, 1034, 1058), fill='#536d91')
        self.orders.save(OrderCount(0, 5))
        with self.assertRaises(OrderViewUnavailable) as failure:
            self.orders.step(image, 46)
        self.orders.diagnostic(str(failure.exception))
        folder = self.runner.data / 'farm_diagnostics'
        report_path, = folder.glob('*.json')
        report = json.loads(report_path.read_text(encoding='utf-8'))
        self.assertTrue(report['matches']['friends_button']['accepted'])
        self.assertFalse(report['matches']['timer']['accepted'])
        self.assertLess(report['matches']['timer']['score'], report['matches']['timer']['threshold'])
        self.assertEqual(len(report['matches']['timer']['roi']), 4)
        self.assertTrue(report_path.with_suffix('.jpg').is_file())
        self.assertTrue(report_path.with_name(report_path.stem + '_marked.jpg').is_file())
        self.runner.click_batch_on_device.assert_not_called()

    def test_resized_order_entry_and_bubble_keep_their_relative_position(self):
        image = Image.new('RGB', REFERENCE_SIZE)
        image.paste(self.garden_with_ready().resize((1150, 2664), Image.Resampling.LANCZOS), (-12, 71))
        vision = self.orders.vision
        frame = vision.frame(image.resize((1080, 2504), Image.Resampling.LANCZOS))
        state, point = self.orders.read_bubble(frame)
        self.assertEqual(state, 'ready')
        self.assertAlmostEqual(point[0], -12 + 924 * 1150/1260, delta=5)
        self.assertAlmostEqual(point[1], 71 + 1061 * 2664/2844, delta=5)
        self.assertIsNotNone(vision.entry(frame))

    @staticmethod
    def garden_without_entry():
        with Image.open(FIXTURES / 'garden_caravan.jpg') as source:
            image = source.convert('RGB')
        ImageDraw.Draw(image).rectangle((750, 1315, 953, 1438), fill='#547740')
        return image

    def test_home_timer_without_entry_in_shifted_device_view_and_without_count(self):
        image = Image.new('RGB', REFERENCE_SIZE)
        resized = self.garden_without_entry().resize((1150, 2664), Image.Resampling.LANCZOS)
        image.paste(resized, (-12, 71))
        image = image.resize((1080, 2504), Image.Resampling.LANCZOS)
        self.runner.device.recognize.return_value = '03:36:49'
        with patch('garden_orders.time.monotonic', return_value=50):
            self.assertTrue(self.orders.step(image, 46))
        self.assertEqual(self.orders.due, 46 + 3*3600 + 36*60 + 49)
        matches = self.orders.vision.recognition_details(self.orders.last_frame)
        for name in ('go_space', 'friends_button', 'timer', 'timer_digits'):
            self.assertTrue(matches[name]['accepted'], matches)
        self.assertFalse(matches['entry']['accepted'])
        self.assertIsNone(self.orders.count)
        self.assertFalse(self.orders.cache.exists())
        self.runner.click.assert_not_called()
        self.runner.click_batch_on_device.assert_not_called()

    def test_close_panel_saves_count_with_changed_entry_after_transition(self):
        orders = self.orders
        panel = self.list_frame('top')
        home = orders.vision.frame(self.garden_without_entry())
        with patch.object(orders, 'scan_rows', return_value=(OrderCount(0, 6), panel)), patch.object(
                orders, 'capture', side_effect=[(panel.copy(), 50), (home, 51)]) as capture:
            self.assertEqual(orders.recount(panel)[1], 51)
        self.assertEqual(capture.call_count, 2)
        self.runner.click.assert_called_once()
        self.runner.wait.assert_called_once_with(.2)
        self.assertEqual(GardenOrders(self.runner, ASSETS, self.publish).count, OrderCount(0, 6))
        self.runner.click_batch_on_device.assert_not_called()

    def test_home_timer_rejects_ambiguous_bubble(self):
        image = self.garden_without_entry()
        image.paste(image.crop((818, 1007, 1034, 1055)), (641, 1080))
        self.orders.save(OrderCount(0, 6))
        with self.assertRaises(OrderViewUnavailable):
            self.orders.step(image)
        match = self.orders.vision.recognition_details(self.orders.last_frame)['timer']
        self.assertTrue(match['ambiguous'], match)
        self.runner.device.recognize.assert_not_called()
        self.runner.click.assert_not_called()
        self.runner.click_batch_on_device.assert_not_called()

    def test_ready_survives_unknown_vehicle_and_hidden_entrance(self):
        image = self.garden_with_ready()
        draw = ImageDraw.Draw(image)
        draw.rectangle((733, 1151, 1125, 1490), fill='#587543')
        draw.polygon(((801, 1280), (1030, 1160), (1102, 1360), (927, 1430)), fill='#9852b4')
        vision = self.orders.vision
        frame = vision.frame(image)
        state, point = self.orders.read_bubble(frame)
        self.assertEqual(state, 'ready')
        self.assertTrue(920 <= point[0] <= 928 and 1058 <= point[1] <= 1065)
        self.assertIsNone(vision.entry(frame))
        with self.assertRaises(OrderViewUnavailable):
            self.orders.recount(frame)
        self.runner.click.assert_not_called()
        self.orders.save(OrderCount(0, 6))
        with patch.object(self.orders, 'verify_submission', return_value=('timer', object(), 52)), patch.object(
                self.orders, 'set_timer', return_value=True):
            self.assertTrue(self.orders.step(image, 46))
        self.runner.click_batch_on_device.assert_called_once_with(point, 6, interval_ms=600, reference=REFERENCE_SIZE)

    def test_recount_opens_at_verified_label_with_changed_vehicle_shape(self):
        orders = self.orders
        vision = orders.vision
        image = self.garden_with_ready()
        label = image.crop((766, 1332, 905, 1423))
        draw = ImageDraw.Draw(image)
        draw.rectangle((733, 1151, 1125, 1490), fill='#587543')
        draw.ellipse((768, 1190, 1036, 1360), fill='#584eb5')
        image.paste(label, (790, 1355))
        frame = vision.frame(image)
        panel = object()
        with patch.object(orders, 'panel_after_open', return_value=panel), patch.object(
                orders, 'scan_rows', return_value=(OrderCount(2, 4), panel)), patch.object(
                orders, 'close_panel', return_value=(frame, 50)):
            orders.recount(frame)
        self.runner.click.assert_called_once()
        x, y = self.runner.click.call_args.args[0]
        self.assertTrue(825 < x < 885 and 1370 < y < 1420, (x, y))
        self.assertEqual(orders.count, OrderCount(2, 4))

    def test_conflicting_bubble_states_request_no_touch(self):
        vision = self.orders.vision
        image = self.garden_with_ready()
        image.paste(Image.fromarray(vision.templates['timer']), (650, 939))
        self.orders.save(OrderCount(0, 6))
        with self.assertRaises(OrderViewUnavailable):
            self.orders.step(image)
        self.runner.click_batch_on_device.assert_not_called()
        self.runner.device.recognize.assert_not_called()

    def test_obstructed_bubble_stops_before_touch_even_with_green_check(self):
        image = self.garden_with_ready()
        ImageDraw.Draw(image).rectangle((765, 1010, 1015, 1152), fill='#413b7c')
        self.orders.save(OrderCount(0, 6))
        with self.assertRaises(OrderViewUnavailable):
            self.orders.step(image)
        details = self.orders.vision.recognition_details(self.orders.last_frame)
        self.assertTrue(details['ready']['accepted'])
        self.assertFalse(details['bubble_outline']['accepted'])
        self.runner.click_batch_on_device.assert_not_called()

    def test_obstructed_navigation_uses_two_bottom_anchors(self):
        image = self.garden_with_ready()
        draw = ImageDraw.Draw(image)
        draw.rectangle((490, 840, 760, 930), fill='#323658')
        frame = self.orders.vision.frame(image)
        self.assertEqual(self.orders.read_bubble(frame)[0], 'ready')
        details = self.orders.vision.recognition_details(frame)
        self.assertFalse(details['go_space']['accepted'])
        self.assertTrue(details['backpack']['accepted'])
        draw.rectangle((865, 2490, 1030, 2680), fill='#323658')
        self.assertEqual(self.orders.read_bubble(self.orders.vision.frame(image)), (None, None))

    def test_close_panel_requires_home_controls_before_saving(self):
        orders = self.orders
        panel = self.list_frame('top')
        obscured = self.garden_without_entry()
        ImageDraw.Draw(obscured).rectangle((1000, 2380, 1260, 2844), fill='#343434')
        home = orders.vision.frame(obscured)
        with patch.object(orders, 'scan_rows', return_value=(OrderCount(0, 6), panel)), patch.object(
                orders, 'capture', return_value=(home, 50)) as capture:
            with self.assertRaisesRegex(OrderPanelBlocked, '自己的花园尚未确认'):
                orders.recount(panel)
        self.assertEqual(capture.call_count, 3)
        self.assertFalse(orders.cache.exists())
        self.runner.click.assert_called_once()

    def test_saved_count_from_yesterday_skips_list_and_paced_group_has_one_recheck(self):
        with patch('garden_orders.date') as clock:
            clock.today.return_value = date.today() - timedelta(days=1)
            self.orders.save(OrderCount(5, 1))
        orders = GardenOrders(self.runner, ASSETS, self.publish)
        active = Image.new('RGB', (10, 10))
        followup = object()
        position = (925, 1063)
        with patch.object(orders, 'recount') as recount, patch.object(
                orders, 'capture', return_value=(followup, 50)) as capture, patch.object(
                orders, 'read_bubble', side_effect=[('ready', position), ('timer', object())]), patch.object(
                orders.vision, 'panel', return_value=None), patch.object(
                orders, 'read_timer', return_value=120), patch('garden_orders.time.monotonic', return_value=51):
            orders.step(active, 41)
        recount.assert_not_called()
        capture.assert_called_once_with()
        self.runner.click_batch_on_device.assert_called_once_with(
            position, 6, interval_ms=600, reference=REFERENCE_SIZE)
        self.assertEqual(orders.due, 170)
        self.assertFalse(orders.uncertain_submission)

    def test_cross_midnight_timer_checks_without_scanning_saved_orders(self):
        self.orders.save(OrderCount(0, 6))
        tomorrow = date.today() + timedelta(days=1)
        with patch('garden_orders.date') as clock, patch.object(self.orders, 'recount') as recount, patch.object(
                self.orders, 'read_bubble', return_value=('timer', object())), patch.object(
                self.orders.vision, 'panel', return_value=None), patch.object(
                self.orders, 'read_timer', return_value=120), patch('garden_orders.time.monotonic', return_value=50):
            clock.today.return_value = tomorrow
            self.assertTrue(self.orders.step(Image.new('RGB', (10, 10)), 46))
        recount.assert_not_called()
        self.runner.click_batch_on_device.assert_not_called()
        self.assertEqual(self.orders.count, OrderCount(0, 6))
        self.assertEqual(self.orders.due, 166)

    def test_reward_animation_is_rechecked_without_sending_another_batch(self):
        covered = Image.new('RGB', REFERENCE_SIZE)
        with Image.open(FIXTURES / 'garden_orders_reward_animation.png') as crop:
            covered.paste(crop, (710, 700))

        ready = self.garden_with_ready()
        with Image.open(FIXTURES / 'garden_caravan.jpg') as source:
            timer = source.convert('RGB')
        self.assertEqual(self.orders.read_bubble(self.orders.vision.frame(covered)), (None, None))
        self.orders.save(OrderCount(5, 1))
        with patch.object(self.orders, 'capture', side_effect=[
                (self.orders.vision.frame(covered), 42),
                (self.orders.vision.frame(ready), 43),
                (self.orders.vision.frame(timer), 48)]) as capture, patch.object(
                self.orders, 'read_timer', return_value=120), patch(
                'garden_orders.time.monotonic', return_value=50):
            self.orders.step(ready, 41)
        self.assertEqual(capture.call_count, 3)
        self.assertEqual(self.runner.wait.call_args_list, [call(.35), call(.35)])
        self.runner.click_batch_on_device.assert_called_once_with(
            (924, 1061), 6, interval_ms=600, reference=REFERENCE_SIZE)
        self.assertFalse(self.orders.uncertain_submission)

    def test_expiring_timer_keeps_pending_and_after_midnight_only_fresh_ready_rows_are_tapped(self):
        self.orders.save(OrderCount(6, 0))
        frame = self.orders.vision.frame(Image.new('RGB', (10, 10)))
        original_point, fresh_point = (925, 1063), (919, 1061)
        with patch.object(self.orders, 'capture', return_value=(frame, 41)), patch.object(
                self.orders, 'read_bubble', return_value=('ready', original_point)), patch.object(
                self.orders, 'verify_submission', return_value=('timer', object(), 48)), patch.object(
                self.orders, 'read_timer', return_value=0), patch('garden_orders.time.monotonic', return_value=50):
            self.orders.step()
        self.assertEqual(self.orders.due, 55)
        self.assertTrue(self.orders.uncertain_submission)

        with patch('garden_orders.date') as today:
            today.today.return_value = date.today() + timedelta(days=1)
            restarted = GardenOrders(self.runner, ASSETS, self.publish)
            self.assertEqual(restarted.count, OrderCount(6, 0))
            self.assertTrue(restarted.uncertain_submission)
            with patch.object(restarted, 'capture', return_value=(frame, 55)), patch.object(
                    restarted, 'scan_rows', return_value=(OrderCount(2, 4), frame)) as scan, patch.object(
                    restarted.vision, 'panel', return_value=(1, 1, 3, 3)), patch.object(
                    restarted, 'close_panel', return_value=(frame, 56)), patch.object(
                    restarted, 'read_bubble', return_value=('ready', fresh_point)), patch.object(
                    restarted, 'verify_submission', return_value=('timer', object(), 60)), patch.object(
                    restarted, 'read_timer', return_value=120), patch('garden_orders.time.monotonic', return_value=61):
                restarted.step()
            scan.assert_called_once()
            self.assertFalse(restarted.uncertain_submission)
            self.assertEqual(restarted.due, 180)
        self.assertEqual(self.runner.click_batch_on_device.call_args_list, [
            call(original_point, 6, interval_ms=600, reference=REFERENCE_SIZE),
            call(fresh_point, 2, interval_ms=600, reference=REFERENCE_SIZE),
        ])

    def test_unreadable_bubble_stops_after_bounded_rechecks_without_extra_taps(self):
        self.orders.save(OrderCount(5, 1))
        with patch.object(self.orders, 'capture', return_value=(None, 50)) as capture, patch.object(
                self.orders, 'read_bubble', side_effect=[('ready', (925, 1063)), *[(None, None)]*3]), patch.object(
                self.orders.vision, 'panel', return_value=None), patch.object(
                self.orders.vision, 'home_layout', return_value=((520, 864, 740, 920), (1078, 2506, 1172, 2646))):
            with self.assertRaisesRegex(FarmStopped, '复查后仍未识别到'):
                self.orders.step(Image.new('RGB', (10, 10)), 41)
        self.assertEqual(capture.call_count, 3)
        self.runner.click_batch_on_device.assert_called_once()
        self.assertTrue(self.orders.uncertain_submission)

    def test_persistent_green_check_after_six_recounts_and_keeps_the_larger_total(self):
        self.orders.save(OrderCount(5, 1))
        points = [(925, 1063), (928, 1064), (919, 1061)]
        with patch.object(self.orders, 'capture', return_value=(None, 50)) as capture, patch.object(
                self.orders, 'read_bubble', side_effect=[('ready', p) for p in points]), patch.object(
                self.orders.vision, 'panel', return_value=None):
            with self.assertRaisesRegex(FarmStopped, '未确认进入刷新'):
                self.orders.step(Image.new('RGB', (10, 10)), 41)
        self.assertEqual(capture.call_count, 2)
        self.runner.click_batch_on_device.assert_called_once_with(
            points[0], 6, interval_ms=600, reference=REFERENCE_SIZE)
        restarted = GardenOrders(self.runner, ASSETS, self.publish)
        self.assertTrue(restarted.uncertain_submission)

        def recount(frame, *, pending):
            restarted.save(OrderCount(1, 6), pending=pending)
            return frame, 62

        with patch.object(restarted, 'read_bubble', return_value=('ready', points[2])), patch.object(
                restarted, 'recount', side_effect=recount) as count, patch.object(
                restarted, 'verify_submission', return_value=('timer', object(), 66)), patch.object(
                restarted, 'read_timer', return_value=120), patch('garden_orders.time.monotonic', return_value=68):
            restarted.step(Image.new('RGB', (10, 10)), 61)
        count.assert_called_once()
        self.assertEqual(self.runner.click_batch_on_device.call_args_list[-1],
                         call(points[2], 1, interval_ms=600, reference=REFERENCE_SIZE))
        self.assertFalse(restarted.uncertain_submission)
        self.assertEqual(GardenOrders(self.runner, ASSETS, self.publish).count.total, 7)

    def test_unconfirmed_device_command_does_not_retry(self):
        self.orders.save(OrderCount(5, 1))
        self.runner.click_batch_on_device.side_effect = FarmStopped('test timeout')
        with patch.object(self.orders, 'read_bubble', return_value=('ready', (925, 1063))), patch.object(
                self.orders, 'capture') as capture:
            with self.assertRaises(OrderPanelBlocked):
                self.orders.step(Image.new('RGB', (10, 10)), 41)
        capture.assert_not_called()
        self.runner.click_batch_on_device.assert_called_once()
        self.assertTrue(self.orders.uncertain_submission)

    def test_disabled_orders_do_not_schedule_or_retry_but_manual_count_is_available(self):
        control = GardenControl(threading.Event())
        control.start_farm({'orders_enabled': False, 'friend_harvest': True})
        orders = Mock(due=0)
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(), make_orders=Mock(return_value=orders))
        worker.order_retry = (0, OrderPanelBlocked('旧订单'))
        worker.farm_due, worker.friend_due = 500, 200
        self.assertIsNone(worker.order_deadline())
        worker.service_orders()
        worker.make_orders.assert_not_called()
        self.assertIsNone(worker.order_retry)
        self.assertTrue(control.request_order_count())
        worker.service_orders()
        self.assertTrue(orders.step.call_args.kwargs['manual'])
        self.assertFalse(orders.step.call_args.kwargs['can_submit']())
        worker.service_orders()
        orders.step.assert_called_once()
        control.configure_runtime({'orders_enabled': True})
        worker.service_orders()
        self.assertEqual(orders.step.call_count, 2)
        self.assertFalse(orders.step.call_args.kwargs['manual'])
        self.assertTrue(orders.step.call_args.kwargs['can_submit']())
        control.configure_runtime({'orders_enabled': False})
        self.assertFalse(orders.step.call_args.kwargs['can_submit']())
        self.assertEqual((worker.farm_due, worker.friend_due), (500, 200))

    def test_disabled_order_deadline_does_not_block_idle_close(self):
        control = GardenControl(threading.Event())
        control.start_farm({'close_star_after_planting': True, 'orders_enabled': False})
        worker = GardenCoordinator(self.runner.device, control, Mock(), None, Mock(), make_orders=Mock())
        worker.set_farm()
        worker.farm_due = 500
        worker.order_retry = (101, OrderPanelBlocked('旧订单'))
        with patch('garden_control.time.monotonic', return_value=100):
            self.assertTrue(worker.close_star_if_idle())
        worker.make_orders.assert_not_called()

    def test_order_batch_uses_current_order_interval_only(self):
        from farm import FarmRunner
        control = GardenControl(threading.Event())
        control.start_farm({'click_interval_ms': 500, 'friend_interval_ms': 150, 'order_interval_ms': 750})
        self.runner.__class__ = FarmRunner
        self.runner.live_setting.side_effect = lambda key, default: control.runtime_settings().get(key, default)
        self.orders.save(OrderCount(2, 0))
        image = self.garden_with_ready()
        with patch.object(self.orders, 'verify_submission', return_value=('timer', object(), 52)), patch.object(
                self.orders, 'read_timer', return_value=120), patch('garden_orders.time.monotonic', return_value=55):
            self.orders.step(image, 46)
            self.assertFalse(self.orders.uncertain_submission)
            control.configure_runtime({'order_interval_ms': 250})
            self.orders.step(image, 49)
        self.assertEqual([c.kwargs['interval_ms'] for c in self.runner.click_batch_on_device.call_args_list],
                         [750, 250])

    def test_idle_manual_count_does_not_submit_or_read_timer(self):
        self.orders.save(OrderCount(5, 1), pending=True)
        with patch.object(self.orders, 'recount', return_value=(None, 41)) as count, patch.object(
                self.orders, 'read_bubble') as bubble:
            self.orders.step(Image.new('RGB', (10, 10)), manual=True, can_submit=lambda: False)
        count.assert_called_once()
        self.assertTrue(count.call_args.kwargs['pending'])
        bubble.assert_not_called()
        self.runner.click_batch_on_device.assert_not_called()

    def test_manual_request_runs_in_coordinator_without_enabling_submission(self):
        control = GardenControl(threading.Event())
        orders = Mock()
        orders.due = float('inf')
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(),
                                   make_orders=lambda: orders)
        self.assertTrue(control.request_order_count())
        self.assertFalse(control.finish_if_idle())
        worker.service_orders()
        orders.step.assert_called_once()
        self.assertTrue(orders.step.call_args.kwargs['manual'])
        self.assertFalse(orders.step.call_args.kwargs['can_submit']())
        self.assertTrue(control.finish_if_idle())

    def test_order_panel_failure_rechecks_on_its_own_deadline_without_stopping_other_tasks(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        control.start_friends()
        orders = Mock(due=0)
        orders.step.side_effect = [OrderPanelBlocked('气泡被遮挡'), None]
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(),
                                   make_orders=lambda: orders)
        worker.farm_due = 900
        worker.friend_due = 200
        with patch('garden_control.time.monotonic', return_value=50) as now:
            worker.service_orders(object(), 41)
            now.return_value = 59
            worker.service_orders()
            orders.step.assert_called_once()
            self.assertTrue(control.farm_enabled.is_set())
            self.assertTrue(control.friend_enabled.is_set())
            self.assertEqual(worker.farm_due, 900)
            self.assertEqual(worker.friend_due, 200)
            now.return_value = 60
            worker.service_orders()
        self.assertEqual(orders.step.call_count, 2)
        self.assertEqual(orders.step.call_args.args, (None, None))
        self.assertIsNone(worker.order_retry)

    def test_auto_orders_require_home_but_not_crop_grid(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        orders = Mock(due=0)
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(),
                                   make_orders=lambda: orders)
        worker.orders = orders
        worker.farm = Mock(last_capture_started=42)
        worker.retries['种植'] = (60, GardenPositionUnavailable('地块边界未确认'))
        worker.farm.prepare_order_garden.side_effect = [FarmStopped('未确认自己的花园'), 'fresh-home-frame']
        self.assertEqual(worker.order_deadline(), 0)
        worker.service_orders()
        orders.step.assert_not_called()
        self.assertTrue(worker.orders_need_open)
        with patch('garden_control.time.monotonic', return_value=worker.order_deadline()):
            worker.service_orders()
        orders.step.assert_called_once()
        self.assertEqual(orders.step.call_args.args, ('fresh-home-frame', 42))
        worker.farm.prepare_garden.assert_not_called()
        self.assertIn('种植', worker.retries)

    def test_unconfirmed_home_for_order_does_not_restart_or_submit(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        orders = Mock(due=0)
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(),
                                   make_orders=lambda: orders)
        worker.orders_need_open = True
        worker.farm = Mock()
        worker.farm.prepare_order_garden.side_effect = GardenPositionUnavailable('未确认自己的花园')
        with patch('garden_control.time.monotonic') as now, patch.object(worker, 'restore_garden') as restore:
            for current in (0, 10, 70, 130, 430):
                now.return_value = current
                worker.service_orders()
        restore.assert_not_called()
        orders.step.assert_not_called()
        self.assertTrue(worker.orders_need_open)

    def test_manual_grid_repair_can_fit_during_order_retry_but_not_real_order_deadline(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock())
        worker.generation = control.farm_generation
        worker.orders = Mock(due=160)
        worker.farm_due = 900
        control.manual_phone_request = Mock(repair_garden=True)
        self.assertEqual(worker.manual_phone_deadline(), (160, '订单'))
        worker.order_retry = (154, OrderViewUnavailable('等待复查'))
        with patch('garden_control.time.monotonic', return_value=100):
            self.assertEqual(worker.manual_phone_deadline(), (160, '订单'))
        worker.orders.due = 0
        self.assertEqual(worker.manual_phone_deadline(), (900, '种植'))
        control.manual_phone_request.repair_garden = False
        self.assertEqual(worker.manual_phone_deadline(), (154, '订单'))

    def test_persistent_unreadable_order_view_backs_off_without_restarting_star(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        self.orders.due = 0
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(),
                                   make_orders=lambda: self.orders)
        worker.farm_due = 900
        empty = Image.new('RGB', REFERENCE_SIZE)
        frame = self.orders.vision.frame(empty)
        with patch('garden_control.time.monotonic') as now, patch.object(
                self.orders, 'capture', return_value=(frame, 0)) as capture, patch.object(
                worker, 'restore_garden') as restore:
            for current in (0, 10, 70, 130, 429, 430):
                now.return_value = current
                worker.service_orders()
            self.assertEqual(worker.order_retry[0], 730)
            self.assertIsInstance(worker.order_retry[1], OrderViewUnavailable)
            self.assertEqual(capture.call_count, 5)
            restore.assert_not_called()
            self.runner.click_batch_on_device.assert_not_called()
            self.runner.click.assert_not_called()
            self.assertEqual(worker.farm_due, 900)

    def test_persistent_order_panel_failure_reopens_garden_and_keeps_retrying(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        orders = Mock(due=0)
        orders.step.side_effect = [OrderPanelBlocked('入口被遮挡')] * 3 + [
            FarmStopped('倒计时未能读清'), None,
        ]
        worker = GardenCoordinator(self.runner.device, control, None, None, Mock(),
                                   make_orders=lambda: orders)
        with patch('garden_control.time.monotonic') as now, patch.object(
                worker, 'restore_garden', return_value=True) as restore:
            for current in (0, 10, 70, 130, 429):
                now.return_value = current
                worker.service_orders()
            self.assertEqual(orders.step.call_count, 4)
            self.assertEqual(worker.order_retry[0], 430)
            restore.assert_called_once_with('订单')
            now.return_value = 430
            worker.service_orders()
        self.assertEqual(orders.step.call_count, 5)
        self.assertEqual(restore.call_args_list, [call('订单'), call('订单')])
        self.assertIsNone(worker.order_retry)
        self.assertTrue(control.farm_enabled.is_set())
