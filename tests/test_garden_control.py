import threading
import time
import unittest
from datetime import datetime
from unittest.mock import MagicMock, Mock, call, patch

from garden_control import (GardenControl, GardenCoordinator, ManualPhoneRequest, close_star_after_planting,
                            farm_check_message, run_scheduled_with_recovery)
from farm import (FarmBatchConflict, FarmDeviceLocked, FarmForegroundUnavailable, FarmNeedsReview, FarmRunner,
                  PostBatchGardenUnavailable, parse_crop_countdown, runner_next_check_seconds)
from garden_alerts import GardenAlerts, is_connection_failure


class GardenControlTests(unittest.TestCase):
    def test_startup_rechecks_until_usb_phone_is_connected(self):
        from app import App, NoAuthorizedUsbPhone

        stop = threading.Event()
        control = GardenControl(stop)
        control.start_farm({})
        clock = [0]
        control.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        device = MagicMock(address='')
        device.connect.side_effect = [NoAuthorizedUsbPhone()] * 4 + ['phone']
        app = MagicMock(stop=stop)
        app.launch.side_effect = lambda work: work(device)
        with patch('app.time.monotonic', side_effect=lambda: clock[0]), patch('app.FarmRunLock'), patch(
                'app.GardenCoordinator') as coordinator:
            App.launch_garden(app, control)
        self.assertEqual(clock[0], 480)
        self.assertEqual(device.connect.call_count, 5)
        app.start_screen_awake.assert_called_once_with(device, 'phone')
        coordinator.return_value.run.assert_called_once()

    def test_live_loop_recovers_after_three_failed_reconnects_and_keeps_friend_checks_running(self):
        stop = MagicMock()
        stop.is_set.return_value = stop.wait.return_value = False
        control = GardenControl(stop)
        control.start_farm({'auto_recover': True})
        control.start_friends()
        clock = [0]
        control.wait = lambda seconds: clock.__setitem__(0, clock[0] + min(seconds, 1))
        farm = MagicMock(retry_soon=False, observed_maturity_at=None, data='.', crop_name='test', minutes=1)
        device = MagicMock(device='phone')
        device.reconnect_expected.side_effect = [ConnectionError('offline')] * 3 + ['phone']

        def crop_cycle():
            if farm.run_cycle.call_count == 1:
                raise ConnectionError('offline')
            stop.is_set.return_value = True
            return 0, 0

        farm.run_cycle.side_effect = crop_cycle
        friend = MagicMock()
        friend.run.return_value = False
        worker = GardenCoordinator(device, control, lambda *args: farm, MagicMock(), MagicMock())
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]), patch(
                'friend_harvest.FriendHarvester', return_value=friend):
            worker.run()
        self.assertEqual(clock[0], 480)
        self.assertEqual(device.reconnect_expected.call_args_list, [call('phone')] * 4)
        device.command.assert_called_once_with('shell', 'aa', 'force-stop', 'com.atomicservice.6917586830203553346')
        device.start_star_service.assert_called_once()
        farm.prepare_garden.assert_called_once()
        self.assertEqual(farm.run_cycle.call_count, 2)
        self.assertTrue(control.farm_enabled.is_set())
        self.assertTrue(control.friend_enabled.is_set())
        self.assertGreater(friend.run.call_count, 0)

    def test_failed_reconnect_keeps_device_commands_pinned_to_original_phone(self):
        from app import Device

        device = Device('hdc', 'ocr')
        with patch.object(device, 'connect', return_value='other'):
            with self.assertRaisesRegex(ConnectionError, '正在等待原设备'):
                device.reconnect_expected('original')
        self.assertEqual(device.device, 'original')

    def test_unknown_foreground_and_reconnect_failures_update_one_notification(self):
        control = GardenControl(threading.Event())
        control.start_farm({'auto_recover': True})
        clock = [0.0]
        control.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        device = MagicMock(device='phone', address='192.168.1.5:15555')
        device.reconnect_expected.side_effect = RuntimeError('[Fail]Connect failed')
        messages = []
        alerts = GardenAlerts('assistant.log', messages.append)
        coordinator = GardenCoordinator(device, control, MagicMock(), MagicMock(), messages.append, alerts)
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]), patch.object(alerts, '_run') as show:
            coordinator.recover('种植', FarmForegroundUnavailable('无法确认前台'))
        notices = [message for message in messages if message.startswith('种植提醒')]
        self.assertEqual(len(notices), 3)
        self.assertIn('请解锁手机', notices[0])
        self.assertIn('192.168.1.5:15555', notices[1])
        self.assertIn('种植已暂停', notices[2])
        self.assertEqual(show.call_count, 3)
        self.assertEqual(device.reconnect_expected.call_count, 3)
        device.start_star_service.assert_not_called()
        self.assertFalse(control.farm_enabled.is_set())

    def test_countdown_alert_requires_consecutive_failed_probes_and_clears_on_recovery(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        device = MagicMock(device='phone', address='192.168.1.5:15555')
        device.check_connection.side_effect = [TimeoutError(), None, TimeoutError(), TimeoutError(), TimeoutError(), None]
        alerts = MagicMock()
        coordinator = GardenCoordinator(device, control, MagicMock(), MagicMock(), MagicMock(), alerts)
        coordinator.farm_due = 200
        coordinator.connection_check_due = 30
        for now in (20, 30, 60, 90):
            with patch('garden_control.time.monotonic', return_value=now):
                coordinator.check_waiting_connection()
            alerts.warn.assert_not_called()
        for now in (120, 150, 180, 197):
            with patch('garden_control.time.monotonic', return_value=now):
                coordinator.check_waiting_connection()
        alerts.warn.assert_called_once()
        alerts.clear.assert_called_once()
        self.assertEqual(coordinator.farm_due, 200)
        self.assertEqual(device.check_connection.call_count, 6)
        device.check_connection.assert_called_with('phone', timeout=5)
        device.reconnect_expected.assert_not_called()

    def test_scheduled_cycle_restarts_to_recheck_ambiguous_interaction(self):
        runner = MagicMock()
        runner.stop.is_set.return_value = runner.stop.wait.return_value = False
        clock = [0]
        with patch('garden_control.run_scheduled_cycle', side_effect=[
                FarmNeedsReview('点击响应无法确认'), (0, 0)]) as cycle, patch(
                'garden_control.time.monotonic', side_effect=lambda: clock[0]), patch.object(
                GardenControl, 'wait', side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            self.assertEqual(run_scheduled_with_recovery(runner, True), (0, 0))
        self.assertEqual(clock[0], 60)
        self.assertEqual(cycle.call_count, 2)
        runner.device.command.assert_called_once_with(
            'shell', 'aa', 'force-stop', 'com.atomicservice.6917586830203553346')
        runner.device.start_star_service.assert_called_once()
        runner.prepare_garden.assert_called_once()
        runner.diagnostic.assert_called_once()

    def test_five_minute_friend_retry_restarts_even_if_home_is_visible(self):
        stop = MagicMock()
        stop.is_set.return_value = stop.wait.return_value = False
        control = GardenControl(stop)
        control.start_friends()
        device = MagicMock(device='phone')
        worker = GardenCoordinator(device, control, MagicMock(), MagicMock(), MagicMock())
        worker.friend = MagicMock()
        worker.recovery_attempts['好友采集'] = 3
        helper = MagicMock()
        helper.match.return_value = (.99, (0, 0))
        with patch('garden_control.time.monotonic', return_value=10) as now, patch(
                'friend_harvest.FriendHarvester', return_value=helper):
            worker.defer_recovery('好友采集', RuntimeError('画面未确认'))
            now.return_value = 309
            self.assertFalse(worker.retry_ready('好友采集', control.friend_enabled))
            device.command.assert_not_called()
            now.return_value = 310
            self.assertTrue(worker.retry_ready('好友采集', control.friend_enabled))
        helper.match.assert_not_called()
        device.command.assert_called_once_with('shell', 'aa', 'force-stop', 'com.atomicservice.6917586830203553346')
        device.start_star_service.assert_called_once()

    def test_first_seedbar_failure_is_saved_even_during_recovery_backoff(self):
        from farm import SeedBarUnavailable
        control = GardenControl(threading.Event())
        control.start_farm({})
        worker = GardenCoordinator(Mock(), control, None, None, Mock())
        worker.farm = Mock()
        worker.recovery_attempts['种植'] = 3
        error = SeedBarUnavailable('作物栏无法确认')
        worker.defer_recovery('种植', error)
        worker.defer_recovery('种植', error)
        worker.farm.diagnostic.assert_called_once_with(str(error))

    def test_post_batch_diagnostics_include_new_sow_failure_after_harvest_recovery(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        device = MagicMock(device='phone')
        worker = GardenCoordinator(device, control, MagicMock(), MagicMock(), MagicMock())
        worker.farm = MagicMock()
        harvest = PostBatchGardenUnavailable('收获', '无法可靠定位地块边界')
        sow = PostBatchGardenUnavailable('播种', '部分地块中心过于靠近屏幕边缘')
        with patch('garden_control.time.monotonic', return_value=10) as now:
            worker.defer_recovery('种植', harvest)
            self.assertEqual(worker.retries['种植'], (13, harvest))
            now.return_value = 12
            self.assertFalse(worker.retry_ready('种植', control.farm_enabled))
            device.command.assert_not_called()
            now.return_value = 13
            with patch.object(control.stop_all, 'wait', return_value=False):
                self.assertTrue(worker.retry_ready('种植', control.farm_enabled))
            device.start_star_service.assert_called_once_with()
            worker.defer_recovery('种植', sow)
            self.assertEqual(worker.retries['种植'], (16, sow))
        self.assertEqual(worker.farm.diagnostic.call_args_list, [call(str(harvest)), call(str(sow))])

    def test_five_minute_retry_detects_locked_phone_before_stopping_star(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        device = MagicMock(device='phone')
        device.foreground_bundles.side_effect = FarmDeviceLocked()
        worker = GardenCoordinator(device, control, MagicMock(), MagicMock(), MagicMock())
        worker.recovery_attempts['种植'] = 3
        with patch('garden_control.time.monotonic', return_value=10) as now:
            worker.defer_recovery('种植', FarmNeedsReview('点击响应无法确认'))
            now.return_value = 310
            self.assertFalse(worker.retry_ready('种植', control.farm_enabled))
            self.assertGreater(worker.retries['种植'][0], 310)
        device.reconnect_expected.assert_called_once_with('phone')
        device.command.assert_not_called()
        device.start_star_service.assert_not_called()
        self.assertTrue(control.farm_enabled.is_set())

    def test_locked_ability_start_bypasses_desktop_fallback_and_recovery(self):
        from app import Device

        control = GardenControl(threading.Event())
        control.start_farm({'auto_recover': True})
        device = Device('hdc', 'ocr')
        device.foreground_bundles = MagicMock(return_value={'com.ohos.sceneboard.desktop'})
        device.command = MagicMock(side_effect=RuntimeError(
            'error: failed to start ability.\nError Code:10106102  Error Message:The device screen is locked'))
        runner = FarmRunner.__new__(FarmRunner)
        runner.device, runner.log, runner.screenshot = device, MagicMock(), MagicMock()
        runner.stop = threading.Event()
        runner.diagnostic = MagicMock()
        runner.auto_open, runner.overlay_when_star_closed = True, False
        with self.assertRaises(FarmDeviceLocked) as raised:
            runner.prepare_garden()
        device.foreground_bundles.assert_called_once()
        self.assertFalse(is_connection_failure(raised.exception))

        alerts = MagicMock()
        coordinator = GardenCoordinator(device, control, MagicMock(), MagicMock(), MagicMock(), alerts)
        coordinator.farm = runner
        coordinator.recover('种植', raised.exception)
        self.assertFalse(control.farm_enabled.is_set())
        device.command.assert_called_once()
        title, body = alerts.warn.call_args.args
        self.assertEqual(title, '种植已暂停')
        self.assertIn('请手动解锁手机', body)

    def test_lock_reported_during_foreground_check_never_attempts_to_start_star(self):
        runner = FarmRunner.__new__(FarmRunner)
        runner.device, runner.log, runner.screenshot = MagicMock(), MagicMock(), MagicMock()
        runner.stop = threading.Event()
        runner.auto_open, runner.overlay_when_star_closed = True, False
        runner.device.foreground_bundles.side_effect = FarmDeviceLocked()
        with self.assertRaises(FarmDeviceLocked):
            runner.prepare_garden()
        runner.device.start_star_service.assert_not_called()

    def test_locked_during_recovery_does_not_consume_remaining_attempts(self):
        stop = MagicMock()
        stop.is_set.return_value = stop.wait.return_value = False
        control = GardenControl(stop)
        control.start_farm({'auto_recover': True})
        clock = [0.0]
        control.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        device = MagicMock()
        device.start_star_service.side_effect = FarmDeviceLocked()
        messages = []
        coordinator = GardenCoordinator(device, control, MagicMock(), MagicMock(), messages.append, MagicMock())
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            coordinator.recover('种植', FarmForegroundUnavailable('无法确认前台'))
        device.start_star_service.assert_called_once()
        self.assertEqual(coordinator.recovery_attempts['种植'], 1)
        self.assertFalse(control.farm_enabled.is_set())
        self.assertNotIn('2/3', '\n'.join(messages))

    def test_batch_conflict_keeps_farm_enabled_without_scheduling_a_restart(self):
        control = GardenControl(threading.Event())
        control.start_farm({'auto_recover': True})
        control.start_friends()
        device = Mock(address='')
        alerts = Mock()
        coordinator = GardenCoordinator(device, control, Mock(), Mock(), Mock(), alerts)
        coordinator.defer_recovery('种植', FarmBatchConflict('旧收获与当前地块不一致。'))
        self.assertTrue(control.farm_enabled.is_set())
        self.assertTrue(control.friend_enabled.is_set())
        self.assertLess(coordinator.retries['种植'][0], float('inf'))
        device.start_star_service.assert_not_called()
        self.assertIn('自动复查', alerts.warn.call_args.args[1])

    def test_scheduled_batch_conflict_rearms_without_restarting(self):
        runner = Mock(stop=threading.Event(), device=Mock(address=''))
        error = FarmBatchConflict('旧收获与当前地块不一致。')
        with patch('garden_control.run_scheduled_cycle', side_effect=error) as cycle:
            self.assertEqual(run_scheduled_with_recovery(runner, True, Mock()), (0, 0))
            self.assertEqual(runner_next_check_seconds(runner, 0), 300)
        cycle.assert_called_once()
        runner.device.start_star_service.assert_not_called()

    def test_locked_scheduled_cycle_stops_after_one_cycle(self):
        runner = MagicMock()
        runner.stop = threading.Event()
        runner.device.address = ''
        alerts = MagicMock()
        with patch('garden_control.run_scheduled_cycle', side_effect=FarmDeviceLocked()) as cycle:
            with self.assertRaises(FarmDeviceLocked):
                run_scheduled_with_recovery(runner, True, alerts)
        cycle.assert_called_once()
        runner.device.start_star_service.assert_not_called()
        self.assertIn('请手动解锁手机', alerts.warn.call_args.args[1])

    def test_scheduled_cycle_reports_lock_found_during_recovery(self):
        runner = MagicMock()
        runner.stop.is_set.return_value = runner.stop.wait.return_value = False
        runner.device.start_star_service.side_effect = FarmDeviceLocked()
        clock = [0.0]
        with patch('garden_control.run_scheduled_cycle', side_effect=FarmForegroundUnavailable('无法确认前台')), \
             patch('garden_control.time.monotonic', side_effect=lambda: clock[0]), \
             patch.object(GardenControl, 'wait', side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            with self.assertRaises(FarmDeviceLocked):
                run_scheduled_with_recovery(runner, True)
        runner.device.start_star_service.assert_called_once()

    def test_close_star_turns_on_overlay_after_stopping_service(self):
        events, messages = [], []
        device = MagicMock()
        device.command.side_effect = lambda *args: events.append(('stop', args))
        device.set_overlay_visibility.side_effect = lambda enabled: events.append(('overlay', enabled))
        close_star_after_planting(device, messages.append, True)
        self.assertEqual(events[0][0], 'stop')
        self.assertEqual(events[1], ('overlay', True))
        device.set_overlay_visibility.side_effect = RuntimeError('权限不足')
        close_star_after_planting(device, messages.append, True)
        self.assertTrue(any('权限不足' in item for item in messages))

    def test_recovery_disables_overlay_before_reopening_star(self):
        stop = MagicMock(); stop.is_set.return_value = False; stop.wait.return_value = False
        control = GardenControl(stop)
        control.start_farm({'auto_recover': True, 'overlay_when_star_closed': True})
        clock = [0.0]; control.wait = lambda sec: clock.__setitem__(0, clock[0] + min(sec, 1))
        device = MagicMock(); device.device = 'phone'
        events = []
        device.command.side_effect = lambda *args: events.append('stop')
        device.set_overlay_visibility.side_effect = lambda enabled: events.append(('overlay', enabled))
        device.start_star_service.side_effect = lambda: events.append('open')
        checker = MagicMock(); checker.auto_open = False
        coordinator = GardenCoordinator(device, control, lambda *a: checker, lambda: checker,
                                        lambda msg: None)
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            coordinator.recover('种植', RuntimeError('故障'))
        self.assertEqual(events[:3], ['stop', ('overlay', False), 'open'])
        checker.prepare_garden.assert_called_once()

    def test_close_option_allows_concurrent_friend_work_in_either_start_order(self):
        for friends_first in (False, True):
            with self.subTest(friends_first=friends_first):
                control = GardenControl(threading.Event())
                if friends_first:
                    control.start_friends()
                control.start_farm({'close_star_after_planting': True})
                if not friends_first:
                    control.start_friends()
                self.assertTrue(control.farm_enabled.is_set())
                self.assertTrue(control.friend_enabled.is_set())

    def test_close_only_after_confirmed_planting(self):
        for planted, retry, expected in [(3, False, 1), (0, False, 0), (3, True, 0)]:
            with self.subTest(planted=planted, retry=retry):
                control = GardenControl(threading.Event())
                control.start_farm({'close_star_after_planting': True})
                runner = MagicMock(); runner.retry_soon = retry
                runner.observed_maturity_at = None; runner.data = '.'
                runner.crop_name = 'test'; runner.minutes = 1
                runner.run_cycle.return_value = (0, planted)
                device = MagicMock()
                coordinator = GardenCoordinator(device, control, lambda *args: runner,
                                                lambda: None, lambda msg: None)
                control.wait = lambda seconds: control.stop_all.set()
                coordinator.run()
                self.assertEqual(device.command.call_count, expected)
                if expected:
                    device.command.assert_called_once_with('shell', 'aa', 'force-stop',
                                                           'com.atomicservice.6917586830203553346')

    def test_next_crop_check_includes_the_date_only_when_it_crosses_midnight(self):
        wall_now = datetime(2026, 12, 4, 23, 59, 30).timestamp()
        self.assertEqual(farm_check_message(20.5, wall_now, elapsed=1.2),
                         '下次种植检查 23:59:50（21秒后），本次耗时 1.2 秒，订单独立计时。')
        self.assertEqual(farm_check_message(40.5, wall_now, elapsed=1.2),
                         '下次种植检查 2026-12-05 00:00:10（41秒后），本次耗时 1.2 秒，订单独立计时。')

    def test_order_deadline_reopens_garden_and_completion_closes_it_again(self):
        control = GardenControl(threading.Event())
        control.start_farm({'close_star_after_planting': True})
        runner = MagicMock(retry_soon=False, last_image=object(), last_capture_started=99)
        runner.run_cycle.return_value = (0, 1)
        device = MagicMock()
        orders = MagicMock(due=0)
        coordinator = GardenCoordinator(device, control, lambda *args: runner, None, MagicMock(),
                                        make_orders=lambda: orders)
        order_deadlines = iter((200, 800))

        def read_order_timer(*args, **kwargs):
            orders.due = next(order_deadlines)
            return True

        orders.step.side_effect = read_order_timer
        wall_now = datetime(2026, 12, 4, 9, 0, 0).timestamp()
        with patch('garden_control.time.monotonic', return_value=100) as now, patch(
                'garden_control.time.time', return_value=wall_now), patch(
                'garden_control.runner_next_check_seconds', return_value=400):
            def wait(seconds):
                if now.return_value == 100:
                    now.return_value = 200
                else:
                    control.stop_all.set()

            control.wait = wait
            coordinator.run()

        runner.run_cycle.assert_called_once()
        runner.prepare_garden.assert_not_called()
        runner.prepare_order_garden.assert_called_once()
        self.assertEqual(orders.step.call_args.args, (runner.prepare_order_garden.return_value, 99))
        self.assertEqual(coordinator.farm_due, 500)
        summaries = [call.args[0] for call in coordinator.log.call_args_list if '本次耗时' in call.args[0]]
        self.assertEqual(len(summaries), 1)
        self.assertIn('下次种植检查 09:06:40（6分40秒后），本次耗时', summaries[0])
        self.assertEqual([entry.args for entry in device.command.call_args_list],
                         [('shell', 'aa', 'force-stop', 'com.atomicservice.6917586830203553346')] * 2)

    def test_close_uses_earliest_deadline_and_respects_one_minute_threshold(self):
        wall_now = datetime(2026, 12, 2, 20, 26, 20).timestamp()
        for farm_due, order_due, expect_close in [(161, 200, True), (200, 161, True),
                                                 (160, 400, False), (400, 160, False)]:
            with self.subTest(farm_due=farm_due, order_due=order_due):
                control = GardenControl(threading.Event())
                control.start_farm({'close_star_after_planting': True})
                device = MagicMock()
                orders = MagicMock(due=order_due)
                coordinator = GardenCoordinator(device, control, MagicMock(), None, MagicMock(),
                                                make_orders=lambda: orders)
                coordinator.set_farm()
                coordinator.farm_due, coordinator.orders = farm_due, orders
                with patch('garden_control.time.monotonic', return_value=100), patch(
                        'garden_control.time.time', return_value=wall_now):
                    coordinator.close_star_if_idle()
                self.assertEqual(device.command.called, expect_close)
                self.assertEqual(coordinator.orders_need_open, expect_close)
                if expect_close:
                    self.assertEqual(coordinator.log.call_args_list[0],
                                     call('下次花园检查 20:27:21（还有 61 秒），准备关闭鸿蒙星空。'))

    def test_friend_refresh_can_reopen_before_orders_or_crops(self):
        control = GardenControl(threading.Event())
        control.start_farm({'close_star_after_planting': True, 'friend_harvest': True,
                            'friend_refresh_interval_seconds': 75})
        farm = MagicMock(retry_soon=False, last_image=object(), last_capture_started=99)
        farm.run_cycle.return_value = (0, 1)
        orders = MagicMock(due=0)
        friend = MagicMock()
        device = MagicMock()
        events = []
        device.command.side_effect = lambda *args: events.append('close')
        friend.prepare_garden.side_effect = lambda: events.append('open')
        helper = MagicMock()
        clock = [100]

        def read_orders(*args, **kwargs):
            orders.due = 300
            return True

        def run_friends(*args, **kwargs):
            events.append(('friends', clock[0]))
            if clock[0] == 175:
                control.stop_all.set()
            return False

        def wait(_seconds):
            clock[0] = 175 if clock[0] == 100 else 999
            if clock[0] == 999:
                control.stop_all.set()

        orders.step.side_effect = read_orders
        helper.run.side_effect = run_friends
        control.wait = wait
        coordinator = GardenCoordinator(device, control, lambda *a: farm, lambda: friend, MagicMock(),
                                        make_orders=lambda: orders)
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]), \
             patch('garden_control.runner_next_check_seconds', return_value=400), \
             patch('friend_harvest.FriendHarvester', return_value=helper):
            coordinator.run()
        self.assertEqual(events, [('friends', 100), 'close', 'open', ('friends', 175)])
        self.assertEqual(coordinator.friend_due, 250)
        self.assertEqual(coordinator.farm_due, 500)
        self.assertEqual(orders.due, 300)

    def test_first_countdown_finishes_original_orders_and_high_quota_before_close(self):
        control = GardenControl(threading.Event())
        control.start_farm({'close_star_after_planting': True, 'friend_harvest_high': True})
        farm = MagicMock(retry_soon=False, last_image=object(), last_capture_started=99)
        farm.run_cycle.return_value = (0, 0)
        orders, device = MagicMock(due=None), MagicMock()
        events = []

        def read_orders(*args, **kwargs):
            events.append('orders')
            orders.due = 350
            return True

        def check_friends(*args, **kwargs):
            events.append('high quota confirmed and home')
            return True

        orders.step.side_effect = read_orders
        device.command.side_effect = lambda *args: events.append('close')
        control.wait = lambda _: control.stop_all.set()
        coordinator = GardenCoordinator(device, control, lambda *a: farm, MagicMock(),
                                        MagicMock(), make_orders=lambda: orders)
        with patch('garden_control.time.monotonic', return_value=100), \
             patch('garden_control.runner_next_check_seconds', return_value=400), \
             patch('friend_harvest.FriendHarvester', return_value=MagicMock(run_high=check_friends)):
            coordinator.run()

        self.assertEqual(events, ['orders', 'high quota confirmed and home', 'close'])
        self.assertTrue(control.friend_limit_reached)

    def test_close_waits_if_friends_are_due_within_a_minute(self):
        control = GardenControl(threading.Event())
        control.start_farm({'close_star_after_planting': True, 'friend_harvest': True})
        device = MagicMock()
        coordinator = GardenCoordinator(device, control, MagicMock(), None, MagicMock())
        coordinator.set_farm()
        coordinator.farm_due = 500
        with patch('garden_control.time.monotonic', return_value=100):
            coordinator.friend_due = 160
            coordinator.close_star_if_idle(explain=True)
            device.command.assert_not_called()
            coordinator.log.assert_any_call('下次好友采集检查还有 60 秒，不超过 1 分钟，暂不关闭鸿蒙星空。')
            coordinator.friend_due = 161
            coordinator.close_star_if_idle()
            device.command.assert_called_once()

    def manual_phone_fixture(self, *, farm_due=400, order_due=200):
        control = GardenControl(threading.Event())
        control.start_farm({'close_star_after_planting': True, 'friend_harvest': True})
        phone = MagicMock(device='phone', screen_size=(1260, 2844))
        coordinator = GardenCoordinator(phone, control, MagicMock(), None, MagicMock())
        coordinator.set_farm()
        coordinator.farm_due = farm_due
        coordinator.orders = MagicMock(due=order_due)
        return control, coordinator, phone

    def test_manual_phone_runs_in_wait_and_refreshes_locations_without_resetting_timers(self):
        control, coordinator, phone = self.manual_phone_fixture()
        calls = []
        phone.reload_page_positions.side_effect = lambda: calls.append('refresh') or set()

        def prepare(request, deadline):
            self.assertEqual(deadline, 125)
            coordinator.close_star_if_idle()
            phone.command.assert_not_called()
            calls.append('prepare')
            request.answer(True)

        def work(device, deadline):
            self.assertIs(device, phone)
            self.assertEqual(deadline, 112)
            calls.append('work')
            control.position_refresh_requested.set()

        def friend_run(*args, **kwargs):
            calls.append('friends')
            control.stop_all.set()
            return False

        report = MagicMock()
        with patch('garden_control.time.monotonic', return_value=100), patch(
                'friend_harvest.FriendHarvester') as harvester:
            request = ManualPhoneRequest(work, report, 12, prepare)
            harvester.return_value.run.side_effect = friend_run
            coordinator.make_friend = MagicMock()
            with patch.object(coordinator, 'service_orders', side_effect=[None, None]):
                original_finish = control.finish_if_idle

                def enqueue_on_first_iteration():
                    if not calls:
                        self.assertTrue(control.request_manual_phone(request))
                        self.assertFalse(control.request_manual_phone(request))
                    return original_finish()

                control.finish_if_idle = enqueue_on_first_iteration
                coordinator.run()
        self.assertEqual(calls, ['prepare', 'work', 'refresh', 'friends'])
        self.assertEqual((coordinator.farm_due, coordinator.orders.due), (400, 200))
        report.assert_not_called()

    def test_manual_phone_reports_upcoming_order_without_asking_user_to_navigate(self):
        control, coordinator, phone = self.manual_phone_fixture(order_due=116)
        control.manual_phone_device = phone
        with patch('garden_control.time.monotonic', return_value=100):
            request = ManualPhoneRequest(MagicMock(), MagicMock(), 12, MagicMock())
            self.assertTrue(control.request_manual_phone(request))
            self.assertTrue(coordinator.service_manual_phone())
        request.prepare.assert_not_called()
        request.work.assert_not_called()
        request.report.assert_called_once_with('订单将在 16 秒内检查，请在检查结束后重试。')
        self.assertIsNone(control.manual_phone_request)

    def test_manual_phone_preparation_timeout_releases_the_slot(self):
        control, coordinator, phone = self.manual_phone_fixture()
        control.manual_phone_device = phone
        clock = [100]
        control.wait = lambda _: clock.__setitem__(0, 126)
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            request = ManualPhoneRequest(MagicMock(), MagicMock(), 12, MagicMock(), MagicMock())
            self.assertTrue(control.request_manual_phone(request))
            self.assertTrue(coordinator.service_manual_phone())
        request.work.assert_not_called()
        request.restore.assert_called_once_with(phone, 134)
        request.report.assert_called_once()
        self.assertTrue(request.ready.is_set())
        self.assertFalse(request.confirmed)
        self.assertIsNone(control.manual_phone_request)

    def test_manual_phone_pumps_order_request_before_started_work(self):
        control, coordinator, phone = self.manual_phone_fixture()
        control.manual_phone_device = phone

        def prepare(request, deadline):
            self.assertTrue(control.request_order_count())
            request.answer(True)

        with patch('garden_control.time.monotonic', return_value=100):
            request = ManualPhoneRequest(MagicMock(), MagicMock(), 12, prepare)
            self.assertTrue(control.request_manual_phone(request))
            self.assertTrue(coordinator.service_manual_phone())
        request.work.assert_not_called()
        self.assertTrue(control.take_order_count_request())

    def test_app_uses_the_active_phone_for_queued_operations(self):
        from app import App
        from queue import Queue
        from types import SimpleNamespace

        control, coordinator, phone = self.manual_phone_fixture()
        control.manual_phone_device = phone
        phone.hdc, phone.ocr = 'selected-hdc', 'selected-ocr'
        work = MagicMock()
        app = SimpleNamespace(garden_control=control, stop=control.stop_all, events=Queue(),
                              launch=MagicMock(), log=MagicMock())
        with patch('garden_control.time.monotonic', return_value=100):
            self.assertTrue(App.launch_garden_tool(app, '检查连接', work, seconds=5))
            self.assertTrue(coordinator.service_manual_phone())
        pinned = work.call_args.args[0]
        self.assertEqual((pinned.hdc, pinned.device, pinned.screen_size), (phone.hdc, phone.device, phone.screen_size))
        self.assertEqual(pinned.manual_window.deadline, 105)
        app.launch.assert_not_called()
        phone.connect.assert_not_called()

    def test_app_snapshot_save_does_not_reacquire_the_phone_lock(self):
        from app import App, FarmStopped
        from types import SimpleNamespace

        control, _, phone = self.manual_phone_fixture()
        control.manual_phone_device = phone
        app = SimpleNamespace(garden_control=control)
        with patch('app.FarmRunLock') as lock:
            source = (phone.device, phone.screen_size)
            with App.save_garden_selection(app, source):
                self.assertFalse(control.position_refresh_requested.is_set())
            self.assertTrue(control.position_refresh_requested.is_set())
            with self.assertRaisesRegex(FarmStopped, '设备或画面尺寸已变化'):
                with App.save_garden_selection(app, ('other-phone', phone.screen_size)):
                    self.fail('must not write a mismatched capture')
            lock.assert_not_called()

    def test_wol_pairing_runs_while_waiting_without_resetting_garden_deadlines(self):
        control = GardenControl(threading.Event())
        control.start_farm({})
        phone = MagicMock(device='target')
        runner = MagicMock()
        coordinator = GardenCoordinator(phone, control, lambda *args: runner, None, MagicMock())
        coordinator.set_farm()
        coordinator.farm_due = 3600
        coordinator.orders = MagicMock(due=1600)
        paired = MagicMock()
        cancelled = MagicMock()

        def wait_until_paired(seconds):
            if paired.called:
                control.stop_all.set()
            else:
                self.assertTrue(control.request_wol_pairing(paired, cancelled))

        control.wait = wait_until_paired
        with patch('garden_control.time.monotonic', return_value=20):
            coordinator.run()
        paired.assert_called_once_with(phone)
        cancelled.assert_not_called()
        runner.run_cycle.assert_not_called()
        self.assertEqual(coordinator.farm_due, 3600)
        self.assertEqual(coordinator.orders.due, 1600)

    def test_crop_is_prioritized_and_friend_pause_keeps_deadline(self):
        control = GardenControl(threading.Event())
        control.start_farm({'auto_recover': True})
        control.start_friends()
        calls = []
        farm = MagicMock()
        farm.retry_soon = False
        farm.observed_maturity_at = None
        farm.data = '.'; farm.crop_name = 'test'; farm.minutes = 1
        coordinator = GardenCoordinator(MagicMock(), control, lambda config, stop: farm,
                                        lambda: MagicMock(), lambda msg: None)
        def crop_cycle():
            calls.append('farm')
            if calls.count('farm') == 2: control.stop_all.set()
            return (0, 1)
        farm.run_cycle.side_effect = crop_cycle
        helper = MagicMock()
        def friend_run(deadline, should_stop):
            calls.append('friend')
            original = coordinator.farm_due
            control.pause_friends()
            self.assertTrue(should_stop())
            self.assertTrue(control.farm_enabled.is_set())
            self.assertEqual(original, coordinator.farm_due)
            coordinator.farm_due = time.monotonic() - 1
        helper.run.side_effect = friend_run
        with patch('friend_harvest.FriendHarvester', return_value=helper):
            coordinator.run()
        self.assertEqual(calls, ['farm', 'friend', 'farm'])
        helper.ensure_home.assert_called_once()

    def test_farm_start_interrupts_standalone_friend_work(self):
        control = GardenControl(threading.Event()); control.start_friends()
        calls = []
        farm = MagicMock(); farm.retry_soon = False; farm.observed_maturity_at = None
        farm.data = '.'; farm.crop_name = 'test'; farm.minutes = 1
        coordinator = GardenCoordinator(MagicMock(), control, lambda config, stop: farm,
                                        lambda: MagicMock(), lambda msg: None)
        helper = MagicMock()
        def friend_run(deadline, should_stop):
            calls.append('friend')
            control.start_farm({'auto_recover': True})
            self.assertTrue(should_stop())
        def crop_cycle():
            calls.append('farm'); control.stop_all.set(); return (0, 1)
        helper.run.side_effect = friend_run; farm.run_cycle.side_effect = crop_cycle
        with patch('friend_harvest.FriendHarvester', return_value=helper): coordinator.run()
        self.assertEqual(calls, ['friend', 'farm'])

    def test_restarting_paused_farm_preempts_friend_even_with_old_deadline(self):
        control = GardenControl(threading.Event())
        control.start_farm({'auto_recover': True}); control.start_friends()
        calls = []
        farm = MagicMock(); farm.retry_soon = False; farm.observed_maturity_at = None
        farm.data = '.'; farm.crop_name = 'test'; farm.minutes = 1
        coordinator = GardenCoordinator(MagicMock(), control, lambda config, stop: farm,
                                        lambda: MagicMock(), lambda msg: None)
        helper = MagicMock()
        def crop_cycle():
            calls.append('farm')
            if calls.count('farm') == 2: control.stop_all.set()
            return (0, 1)
        def friend_run(deadline, should_stop):
            calls.append('friend')
            control.pause_farm(); control.start_farm({'auto_recover': True})
            self.assertTrue(should_stop())
        farm.run_cycle.side_effect = crop_cycle; helper.run.side_effect = friend_run
        with patch('friend_harvest.FriendHarvester', return_value=helper): coordinator.run()
        self.assertEqual(calls, ['farm', 'friend', 'farm'])

    def test_stop_and_restart_handshake_does_not_lose_new_requests(self):
        control = GardenControl(threading.Event())
        self.assertTrue(control.finish_if_idle())
        with self.assertRaisesRegex(RuntimeError, '正在停止'):
            control.start_friends()

    def test_recovery_waits_60_seconds_and_restarts_phone_service(self):
        stop = MagicMock(); stop.is_set.return_value = False; stop.wait.return_value = False
        control = GardenControl(stop); control.start_friends()
        clock = [100.0]
        control.wait = lambda seconds: clock.__setitem__(0, clock[0] + min(seconds, 1))
        device = MagicMock(); device.device = 'phone'
        checker = MagicMock(); checker.auto_open = False
        coordinator = GardenCoordinator(device, control, lambda *a: None, lambda: checker, lambda msg: None)
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            coordinator.recover('好友采集', RuntimeError('故障'))
        self.assertGreaterEqual(clock[0], 160)
        device.reconnect_expected.assert_called_once_with('phone')
        device.command.assert_called_once_with('shell', 'aa', 'force-stop', 'com.atomicservice.6917586830203553346')
        device.start_star_service.assert_called_once()
        checker.prepare_garden.assert_called_once()
        self.assertFalse(checker.auto_open)

    def test_crop_deadline_advances_friend_error_recovery(self):
        stop = MagicMock(); stop.is_set.return_value = False; stop.wait.return_value = False
        control = GardenControl(stop); control.start_farm({'auto_recover': True}); control.start_friends()
        clock = [100.0]; control.wait = lambda seconds: clock.__setitem__(0, clock[0] + min(seconds, 1))
        device = MagicMock(); device.device = 'phone'; checker = MagicMock(); checker.auto_open = False
        coordinator = GardenCoordinator(device, control, lambda *a: checker, lambda: checker, lambda msg: None)
        coordinator.farm = checker; coordinator.farm_due = 110
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            coordinator.recover('好友采集', RuntimeError('故障'))
        self.assertEqual(clock[0], 100)
        device.start_star_service.assert_called_once()

    def test_pause_cancels_automatic_recovery(self):
        stop = MagicMock(); stop.is_set.return_value = False
        control = GardenControl(stop); control.start_friends(); control.pause_friends()
        device = MagicMock()
        coordinator = GardenCoordinator(device, control, lambda *a: None, lambda: None, lambda msg: None)
        coordinator.recover('好友采集', RuntimeError('故障'))
        device.command.assert_not_called()

    def test_no_targets_waits_two_minutes_without_stopping_crop(self):
        control = GardenControl(threading.Event()); control.start_friends()
        helper = MagicMock()
        helper.run.return_value = False
        coordinator = GardenCoordinator(MagicMock(), control, lambda *a: None, lambda: MagicMock(), lambda msg: None)
        coordinator.log = lambda msg: control.stop_all.set() if '120 秒后刷新' in msg else None
        before = time.monotonic()
        with patch('friend_harvest.FriendHarvester', return_value=helper): coordinator.run()
        self.assertGreaterEqual(coordinator.friend_due, before + 119)

    def test_friend_limit_waits_without_revisiting_until_the_next_game_day(self):
        control = GardenControl(threading.Event())
        control.start_friends()
        day = ['2026-12-06']
        helper = MagicMock()
        helper.run.side_effect = [True, False]
        waiting = []
        def wait(_seconds):
            waiting.append((day[0], control.friend_limit_reached, helper.run.call_count))
            day[0] = '2026-12-07'
        control.wait = wait
        coordinator = GardenCoordinator(MagicMock(), control, lambda *a: None, lambda: MagicMock(),
                                        lambda message: control.stop_all.set() if '120 秒后刷新' in message else None)
        with patch('friend_harvest.FriendHarvester', return_value=helper), \
             patch('friend_harvest.game_day', side_effect=lambda: day[0]):
            coordinator.run()
        self.assertEqual(waiting, [('2026-12-06', True, 1)])
        self.assertEqual(helper.run.call_count, 2)
        self.assertFalse(control.friend_limit_reached)

    def test_scheduled_cycle_uses_recovery_before_rechecking(self):
        runner = MagicMock(); runner.stop = threading.Event()
        with patch('garden_control.run_scheduled_cycle', side_effect=[RuntimeError('故障'), (12, 12)]) as cycle, \
             patch.object(GardenCoordinator, 'recover') as recover:
            self.assertEqual(run_scheduled_with_recovery(runner, True), (12, 12))
        self.assertEqual(cycle.call_count, 2)
        recover.assert_called_once()

    def test_repeated_failures_do_not_restart_forever(self):
        stop = MagicMock(); stop.is_set.return_value = False; stop.wait.return_value = False
        control = GardenControl(stop); control.start_friends()
        clock = [0.0]; control.wait = lambda seconds: clock.__setitem__(0, clock[0] + min(seconds, 1))
        device = MagicMock(); device.device = 'phone'; checker = MagicMock(); checker.auto_open = False
        messages = []
        coordinator = GardenCoordinator(device, control, lambda *a: checker, lambda: checker, messages.append)
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            for _ in range(4): coordinator.recover('好友采集', RuntimeError('重复故障'))
        self.assertEqual(device.start_star_service.call_count, 3)
        self.assertFalse(control.friend_enabled.is_set())
        self.assertEqual([next(label for label in ('1/3', '2/3', '3/3') if label in message)
                          for message in messages if '异常恢复将在' in message], ['1/3', '2/3', '3/3'])

    def test_friend_recovery_failure_does_not_pause_crop_timer(self):
        stop = MagicMock(); stop.is_set.return_value = False; stop.wait.return_value = False
        control = GardenControl(stop); control.start_farm({'auto_recover': True}); control.start_friends()
        clock = [0.0]; control.wait = lambda seconds: clock.__setitem__(0, clock[0] + min(seconds, 1))
        device = MagicMock(); device.device = 'phone'; device.command.side_effect = RuntimeError('连接失败')
        checker = MagicMock(); checker.auto_open = False
        coordinator = GardenCoordinator(device, control, lambda *a: checker, lambda: checker, lambda msg: None)
        coordinator.farm = checker; coordinator.farm_due = 10000
        with patch('garden_control.time.monotonic', side_effect=lambda: clock[0]):
            coordinator.recover('好友采集', RuntimeError('故障'))
        self.assertTrue(control.farm_enabled.is_set())
        self.assertFalse(control.friend_enabled.is_set())
        self.assertEqual(coordinator.farm_due, 10000)

    def test_countdown_accepts_time_without_crop_or_growth_label(self):
        self.assertEqual(parse_crop_countdown('白色初心蕊 成长期 00:06:08', '白色初心蕊', 15), 368)
        self.assertEqual(parse_crop_countdown('其他作物 00:06:08', '白色初心蕊', 15), 368)
        self.assertIsNone(parse_crop_countdown('白色初心蕊 00:66:08', '白色初心蕊', 15))
        self.assertEqual(parse_crop_countdown('成长期 00:06:08', '白色初心蕊', 15, allow_growth_label=True), 368)
        self.assertEqual(parse_crop_countdown('幼苗期 00:14:23', '白色初心蕊', 15, allow_growth_label=True), 863)
        self.assertEqual(parse_crop_countdown('幼苗期 00:14:23', '白色初心蕊', 15), 863)
        self.assertEqual(parse_crop_countdown('00:16:00', '白色初心蕊', 15), 960)
        self.assertIsNone(parse_crop_countdown('幼苗期 00:06:08 00:07:08', '白色初心蕊', 15, allow_growth_label=True))
        self.assertEqual(parse_crop_countdown('其他时间 00:06:08', '白色初心蕊', 15), 368)
        runner = MagicMock(); runner.observed_maturity_at = 1006
        with patch('farm.time.time', return_value=1000):
            self.assertEqual(runner_next_check_seconds(runner, 0), 6)

if __name__ == '__main__': unittest.main()
