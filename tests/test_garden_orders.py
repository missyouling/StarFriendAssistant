import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from PIL import Image

from farm import FarmStopped
from garden_control import GardenControl, GardenCoordinator
from garden_orders import GardenOrders, OrderCount, OrderPanelBlocked, OrderVision
from page_positions import REFERENCE_SIZE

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

    def test_scan_starts_at_top_and_counts_overlap_once(self):
        size = (1080, 2504)
        top = self.list_frame('top', size)
        bottom = self.list_frame('bottom', size)
        vision = self.orders.vision
        self.assertIsNotNone(vision.panel(top))
        step = vision.scroll_offset(top, bottom, 1)
        self.assertAlmostEqual(step, 193, delta=3)
        self.assertEqual(vision.scroll_offset(bottom, top, -1), -step)
        self.assertEqual(vision.scroll_offset(bottom, bottom, 1), 0)
        with patch.object(self.orders, 'scroll', side_effect=[
                (top, -step), (top, 0), (bottom, step), (bottom, 0)]):
            count, _ = self.orders.scan_rows(bottom)
        self.assertEqual(count, OrderCount(5, 1))

    def test_saved_daily_count_skips_list_and_fast_group_has_one_recheck(self):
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
            position, 6, interval_ms=100, reference=REFERENCE_SIZE)
        self.assertEqual(orders.due, 170)
        self.assertFalse(orders.uncertain_submission)

    def test_reward_animation_is_rechecked_then_submits_remaining_orders(self):
        covered = Image.new('RGB', REFERENCE_SIZE)
        with Image.open(FIXTURES / 'garden_orders_reward_animation.png') as crop:
            covered.paste(crop, (710, 700))

        def garden_with_bubble(name, position):
            image = Image.new('RGB', REFERENCE_SIZE)
            for part, location in (('entry', (768, 1335)), (name, position)):
                with Image.open(ASSETS / f'{part}.png') as template:
                    image.paste(template, location)
            return image

        ready = garden_with_bubble('ready', (1031, 966))
        timer = garden_with_bubble('timer', (818, 1007))
        self.assertIsNotNone(self.orders.vision.entry(self.orders.vision.frame(covered)))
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
        self.runner.wait.assert_called_once_with(.35)
        self.assertEqual(self.runner.click_batch_on_device.call_args_list, [
            call((925, 1063), 6, interval_ms=100, reference=REFERENCE_SIZE),
            call((925, 1063), 6, interval_ms=600, reference=REFERENCE_SIZE),
        ])
        self.assertFalse(self.orders.uncertain_submission)

    def test_expiring_timer_keeps_pending_and_after_midnight_only_fresh_ready_rows_are_tapped(self):
        self.orders.save(OrderCount(6, 0))
        frame = self.orders.vision.frame(Image.new('RGB', (10, 10)))
        original_point, fresh_point = (925, 1063), (919, 1061)
        with patch.object(self.orders, 'capture', return_value=(frame, 41)), patch.object(
                self.orders, 'read_bubble', return_value=('ready', original_point)), patch.object(
                self.orders, 'verify_submission', side_effect=[
                    ('ready', original_point, 43), ('timer', object(), 48)]), patch.object(
                self.orders, 'read_timer', return_value=0), patch('garden_orders.time.monotonic', return_value=50):
            self.orders.step()
        self.assertEqual(self.orders.due, 55)
        self.assertTrue(self.orders.uncertain_submission)

        with patch('garden_orders.date') as today:
            today.today.return_value = date.today() + timedelta(days=1)
            restarted = GardenOrders(self.runner, ASSETS, self.publish)
            self.assertIsNone(restarted.count)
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
            call(original_point, 6, interval_ms=100, reference=REFERENCE_SIZE),
            call(original_point, 6, interval_ms=600, reference=REFERENCE_SIZE),
            call(fresh_point, 2, interval_ms=600, reference=REFERENCE_SIZE),
        ])

    def test_unreadable_bubble_stops_after_bounded_rechecks_without_extra_taps(self):
        self.orders.save(OrderCount(5, 1))
        with patch.object(self.orders, 'capture', return_value=(None, 50)) as capture, patch.object(
                self.orders, 'read_bubble', side_effect=[('ready', (925, 1063)), *[(None, None)]*3]), patch.object(
                self.orders.vision, 'panel', return_value=None), patch.object(
                self.orders.vision, 'entry', return_value=(768, 1203, 935, 1288)):
            with self.assertRaisesRegex(FarmStopped, '复查后仍未识别到'):
                self.orders.step(Image.new('RGB', (10, 10)), 41)
        self.assertEqual(capture.call_count, 3)
        self.runner.click_batch_on_device.assert_called_once()
        self.assertTrue(self.orders.uncertain_submission)

    def test_fallback_requires_live_green_check_and_runs_at_most_once(self):
        self.orders.save(OrderCount(5, 1))
        points = [(925, 1063), (928, 1064), (919, 1061)]
        with patch.object(self.orders, 'capture', return_value=(None, 50)) as capture, patch.object(
                self.orders, 'read_bubble', side_effect=[('ready', p) for p in points]), patch.object(
                self.orders.vision, 'panel', return_value=None):
            with self.assertRaisesRegex(FarmStopped, '未确认进入刷新'):
                self.orders.step(Image.new('RGB', (10, 10)), 41)
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(self.runner.click_batch_on_device.call_args_list, [
            call(points[0], 6, interval_ms=100, reference=REFERENCE_SIZE),
            call(points[1], 6, interval_ms=600, reference=REFERENCE_SIZE),
        ])
        restarted = GardenOrders(self.runner, ASSETS, self.publish)
        self.assertTrue(restarted.uncertain_submission)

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

    def test_idle_manual_count_does_not_submit_or_read_timer(self):
        with patch.object(self.orders, 'recount', return_value=(None, 41)) as count, patch.object(
                self.orders, 'read_bubble') as bubble:
            self.orders.step(Image.new('RGB', (10, 10)), manual=True, can_submit=lambda: False)
        count.assert_called_once()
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
            restore.assert_called_once_with('种植')
            now.return_value = 430
            worker.service_orders()
        self.assertEqual(orders.step.call_count, 5)
        self.assertEqual(restore.call_args_list, [call('种植'), call('种植')])
        self.assertIsNone(worker.order_retry)
        self.assertTrue(control.farm_enabled.is_set())
