import json
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import scheduling
from harvest_reminder import (arm_harvest_reminder, arm_lock_pause_test, execute_harvest_reminder,
                              reminder_test_data, next_harvest_at, pairing_id)
from scheduled_run import execute_scheduled
from wol_push import Pairing, PushResult

class SchedulingTests(unittest.TestCase):
    def test_harvest_registration_uses_separate_entry_with_no_catch_up_or_wakeup(self):
        job = {'task_name': 'StarGarden_' + 'a'*24, 'kind': scheduling.HARVEST_REMINDER,
               'next_run_at': time.time() + 60}
        with patch('scheduling.powershell') as powershell:
            scheduling.register_task(job, Path.cwd())
        script = powershell.call_args.args[0]
        self.assertIn('--harvest-reminder', script)
        self.assertIn('EndBoundary', script)
        self.assertNotIn('-StartWhenAvailable', script)
        self.assertNotIn('-WakeToRun', script)

    def test_harvest_repetition_has_no_end_boundary_or_catch_up(self):
        for interval, last_phase, repetition in ((1800, 0, 1800), (45, 1, 90), (6, 9, 60)):
            with self.subTest(interval=interval), patch('scheduling.powershell') as powershell:
                job = {'task_name': 'StarGarden_' + 'a'*24, 'kind': scheduling.HARVEST_REMINDER,
                       'next_run_at': time.time() + 60, 'repeat_seconds': interval}
                scheduling.register_task(job, Path.cwd())
                script = powershell.call_args.args[0]
                self.assertIn(f'0..{last_phase}', script)
                self.assertIn(f'-RepetitionInterval (New-TimeSpan -Seconds {repetition})', script)
                self.assertNotIn('EndBoundary', script)
                self.assertNotIn('-RepetitionDuration', script)
                self.assertNotIn('-StartWhenAvailable', script)
                self.assertNotIn('-WakeToRun', script)

    def test_manual_harvest_test_uses_recurring_trigger_settings_with_one_valid_run(self):
        job = {'task_name': 'StarGarden_' + 'a'*24, 'kind': scheduling.HARVEST_REMINDER,
               'next_run_at': time.time() + 60, 'repeat_seconds': 1800, 'test_once': True}
        with patch('scheduling.powershell') as powershell:
            scheduling.register_task(job, Path.cwd())
        script = powershell.call_args.args[0]
        self.assertIn('--harvest-reminder-test', script)
        self.assertIn('-RepetitionInterval (New-TimeSpan -Seconds 1800)', script)
        self.assertIn('EndBoundary', script)
        self.assertNotIn('-StartWhenAvailable', script)
        self.assertNotIn('-WakeToRun', script)

    def test_manual_test_and_real_reminder_share_sender_without_changing_the_real_job(self):
        pairing = Pairing('phone', 'a' * 32, 'push-token')
        log = Mock()
        with tempfile.TemporaryDirectory() as folder:
            real = {'task_name': 'StarGarden_' + 'a'*24, 'kind': scheduling.HARVEST_REMINDER,
                    'status': 'armed', 'next_run_at': 2012, 'repeat_seconds': 1800,
                    'target': pairing.target, 'pairing_id': pairing_id(pairing), 'event_id': 'real-1'}
            scheduling.write_job(folder, real)
            with patch('harvest_reminder.PairingStore') as store, \
                    patch('harvest_reminder.PushSender.from_environment') as sender, \
                    patch('harvest_reminder.time.time', return_value=2000), \
                    patch('harvest_reminder.windows_uptime', return_value=500), \
                    patch('scheduling.register_task') as register:
                store.return_value.load.return_value = pairing
                manual = arm_harvest_reminder(folder, folder, 'phone', 30, log, test=True)
                self.assertEqual(manual['next_run_at'], real['next_run_at'])
                self.assertNotEqual(manual['task_name'], real['task_name'])
                register.assert_called_once()
                with self.assertRaises(scheduling.ScheduleError):
                    arm_harvest_reminder(folder, folder, 'phone', 30, log, test=True)
                self.assertFalse(execute_harvest_reminder(folder, log, test=True))
                sender.return_value.send.assert_not_called()
                with patch('harvest_reminder.time.time', return_value=2012):
                    sender.return_value.send.side_effect = lambda token, event, ttl, valid: (
                        PushResult('accepted') if valid() else PushResult('cancelled'))
                    self.assertTrue(execute_harvest_reminder(folder, log, test=True))
                    self.assertFalse(execute_harvest_reminder(folder, log, test=True))
                    self.assertEqual(scheduling.read_job(folder), real)
                    self.assertTrue(execute_harvest_reminder(folder, log))
                self.assertEqual(scheduling.read_job(reminder_test_data(folder))['status'], 'sent')
                self.assertEqual(scheduling.read_job(folder)['last_cycle_status'], 'sent')
                self.assertEqual(sender.return_value.send.call_count, 2)
                testing, regular = [call.args for call in sender.return_value.send.call_args_list]
                self.assertNotEqual(testing[1].id, regular[1].id)
                self.assertEqual((testing[0], testing[1].kind, testing[1].revision, testing[2]),
                                 (regular[0], regular[1].kind, regular[1].revision, regular[2]))

    def test_lock_pause_test_sends_its_own_event_once_without_touching_farm_jobs(self):
        pairing = Pairing('phone', 'a' * 32, 'push-token')
        kind = scheduling.LOCK_PAUSE_REMINDER
        with tempfile.TemporaryDirectory() as folder, patch('scheduling.powershell') as shell, \
                patch('harvest_reminder.PairingStore') as store, \
                patch('harvest_reminder.PushSender.from_environment') as sender, \
                patch('harvest_reminder.time.time', return_value=2000), \
                patch('harvest_reminder.windows_uptime', return_value=500):
            store.return_value.load.return_value = pairing
            sender.return_value.send.return_value = PushResult('accepted')
            log = Mock()
            job = arm_lock_pause_test(folder, folder, 'phone', log)
            self.assertEqual(job['next_run_at'], 2012)
            self.assertIn('--lock-pause-push-test', shell.call_args.args[0])
            self.assertNotIn('-RepetitionInterval', shell.call_args.args[0])
            with patch('harvest_reminder.time.time', return_value=2012):
                self.assertTrue(execute_harvest_reminder(folder, log, test=True, kind=kind))
                self.assertFalse(execute_harvest_reminder(folder, log, test=True, kind=kind))
            sender.return_value.send.assert_called_once()
            self.assertEqual(sender.return_value.send.call_args.args[1].kind, kind)
            self.assertEqual(scheduling.read_job(reminder_test_data(folder, kind))['status'], 'sent')
            self.assertIsNone(scheduling.read_job(folder))
            self.assertIsNone(scheduling.read_job(reminder_test_data(folder)))

    def test_harvest_replaces_auto_job_and_sends_once_per_cycle_without_a_device(self):
        pairing = Pairing('phone', 'a' * 32, 'push-token')
        log = Mock()
        with tempfile.TemporaryDirectory() as folder:
            maturity = Path(folder) / 'farm_maturity.json'
            old_job = {'task_name': 'StarGarden_' + 'a'*24, 'status': 'armed',
                       'next_run_at': 2030}
            scheduling.write_job(folder, old_job)
            with patch('harvest_reminder.PairingStore') as store, \
                    patch('harvest_reminder.PushSender.from_environment') as sender, \
                    patch('harvest_reminder.time.time', return_value=2000), \
                    patch('scheduling.register_task'):
                store.return_value.load.return_value = pairing
                with self.assertRaises(scheduling.ScheduleError):
                    arm_harvest_reminder(folder, folder, 'phone', 30, log)
                self.assertEqual(scheduling.read_job(folder), old_job)
                maturity.write_text(json.dumps({'target': 'phone', 'maturity_at': 2030.3}), encoding='utf-8')
                job = arm_harvest_reminder(folder, folder, 'phone', 30, log)
                self.assertEqual(job['task_name'], old_job['task_name'])
                self.assertEqual(job['next_run_at'], 2031)
                self.assertEqual(job['repeat_seconds'], 1800)
                self.assertEqual(next_harvest_at(job, 2000), 2031)
                self.assertEqual(job['pairing_id'], pairing_id(pairing))
                self.assertFalse(execute_harvest_reminder(folder, log))
                sender.return_value.send.assert_not_called()
                factory = Mock()
                self.assertFalse(execute_scheduled(folder, folder, factory, log))
                factory.assert_not_called()
                with patch('harvest_reminder.time.time', return_value=2031), \
                        patch('harvest_reminder.windows_uptime', return_value=500):
                    sender.return_value.send.side_effect = lambda token, event, ttl, valid: (
                        PushResult('accepted', request_id='example-receipt') if valid() else PushResult('cancelled'))
                    self.assertTrue(execute_harvest_reminder(folder, log), log.call_args_list)
                    self.assertFalse(execute_harvest_reminder(folder, log))
                saved = scheduling.read_job(folder)
                self.assertEqual((saved['status'], saved['last_cycle_status']), ('armed', 'sent'))
                self.assertEqual(saved['reminder_logs'], [
                    [1, 2031, '正在发送外出收获提醒。'],
                    [2, 2031, '华为已受理外出收获提醒（requestId=example-receipt）。'],
                ])
                self.assertEqual(next_harvest_at(saved, 2031), 3831)
                sender.return_value.send.assert_called_once()
                token, event, ttl, _ = sender.return_value.send.call_args.args
                self.assertEqual((token, event.kind, ttl), (pairing.token, scheduling.HARVEST_REMINDER, 900))
                with patch('harvest_reminder.time.time', return_value=3851), \
                        patch('harvest_reminder.windows_uptime', return_value=10):
                    self.assertFalse(execute_harvest_reminder(folder, log))
                self.assertEqual(scheduling.read_job(folder)['last_cycle_status'], 'missed')
                sender.return_value.send.assert_called_once()
                with patch('harvest_reminder.time.time', return_value=7431), \
                        patch('harvest_reminder.windows_uptime', return_value=500):
                    self.assertTrue(execute_harvest_reminder(folder, log))
                    self.assertFalse(execute_harvest_reminder(folder, log))
                self.assertEqual(scheduling.read_job(folder)['last_cycle'], 3)
                self.assertEqual(sender.return_value.send.call_count, 2)
                self.assertNotEqual(sender.return_value.send.call_args.args[1].id, event.id)
                with patch('scheduling.powershell'):
                    self.assertTrue(scheduling.cancel_job(folder))
                with patch('harvest_reminder.time.time', return_value=9231), \
                        patch('harvest_reminder.windows_uptime', return_value=500):
                    self.assertFalse(execute_harvest_reminder(folder, log))
                self.assertEqual(sender.return_value.send.call_count, 2)

    def test_harvest_expired_or_booted_after_due_does_not_send(self):
        for age, uptime in ((61, 500), (20, 10)):
            with self.subTest(age=age, uptime=uptime), tempfile.TemporaryDirectory() as folder:
                scheduling.write_job(folder, {'task_name': 'StarGarden_' + 'a'*24, 'status': 'armed',
                                               'kind': scheduling.HARVEST_REMINDER, 'next_run_at': 2000})
                with patch('harvest_reminder.time.time', return_value=2000 + age), \
                        patch('harvest_reminder.windows_uptime', return_value=uptime), \
                        patch('harvest_reminder.PushSender.from_environment') as sender:
                    self.assertFalse(execute_harvest_reminder(folder, Mock()))
                sender.assert_not_called()
                self.assertEqual(scheduling.read_job(folder)['status'], 'missed')

    def test_uncertain_maturity_retries_in_process_before_rearming(self):
        class Runner:
            def __init__(self): self.calls = 0; self.retry_soon = False; self.waits = []
            def run_cycle(self):
                self.calls += 1; self.retry_soon = self.calls == 1
                return (0, 0) if self.retry_soon else (12, 12)
            def log(self, message): pass
            def wait(self, seconds): self.waits.append(seconds)
            def diagnostic(self, reason): pass
        with tempfile.TemporaryDirectory() as folder:
            job = {'task_name': 'StarGarden_' + 'a'*24, 'status': 'armed',
                   'next_run_at': time.time()-2, 'minutes': 15, 'crop': '白色初心蕊'}
            scheduling.write_job(folder, job)
            runner = Runner(); runner.data = folder; runner.crop_name = job['crop']; runner.minutes = job['minutes']
            with patch('scheduling.register_task') as register:
                self.assertTrue(execute_scheduled(folder, folder, lambda j: runner, lambda m: None))
            self.assertEqual(runner.calls, 2)
            self.assertEqual(runner.waits, [2])
            register.assert_called_once()

    def test_arm_records_and_cancel_only_own_valid_name(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch('scheduling.register_task') as register:
                job = scheduling.arm_job(folder, folder, {'crop': '黄色向日葵'}, time.time() + 180)
            register.assert_called_once()
            self.assertEqual(scheduling.read_job(folder)['status'], 'armed')
            self.assertRegex(job['task_name'], scheduling.TASK_RE)
            with patch('scheduling.powershell') as command:
                self.assertTrue(scheduling.cancel_job(folder))
            command.assert_called_once()
            self.assertEqual(scheduling.read_job(folder)['status'], 'cancelled')

    def test_registration_failure_does_not_leave_job_armed(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch('scheduling.register_task', side_effect=RuntimeError('失败')):
                with self.assertRaises(RuntimeError):
                    scheduling.arm_job(folder, folder, {}, time.time() + 60)
            self.assertEqual(scheduling.read_job(folder)['status'], 'needs_attention')

    def test_conflict_automatically_rearms_without_replaying(self):
        from threading import Event
        from farm import FarmBatchConflict
        with tempfile.TemporaryDirectory() as folder:
            job = {'task_name': 'StarGarden_' + 'a'*24, 'status': 'armed',
                   'next_run_at': time.time()-2, 'auto_recover': True, 'close_star_after_planting': True}
            scheduling.write_job(folder, job)
            runner = Mock(stop=Event(), device=Mock(address=''), observed_maturity_at=time.time()+7200,
                          confirmed_countdown_frame=object())
            runner.run_cycle.side_effect = FarmBatchConflict('抽查结果不一致')
            with patch('scheduling.register_task'):
                self.assertTrue(execute_scheduled(folder, folder, lambda j: runner, Mock()))
            saved = scheduling.read_job(folder)
            self.assertEqual(saved['status'], 'armed')
            self.assertAlmostEqual(saved['next_run_at']-time.time(), 300, delta=3)
            runner.run_cycle.assert_called_once()
            runner.device.start_star_service.assert_not_called()
            runner.device.command.assert_not_called()

    def test_scheduled_cycle_runs_once_and_rearms(self):
        class Runner:
            def __init__(self): self.calls = 0
            def run_cycle(self): self.calls += 1; return 10, 10
            def diagnostic(self, reason): pass
        with tempfile.TemporaryDirectory() as folder:
            job = {'task_name': 'StarGarden_' + 'a'*24, 'status': 'armed',
                   'next_run_at': time.time()-2, 'minutes': 30, 'crop': '黄色向日葵'}
            scheduling.write_job(folder, job)
            runner = Runner(); runner.data = folder; runner.crop_name = job['crop']; runner.minutes = job['minutes']; registered = []
            def arm(data, root, job, due):
                registered.append(due); return scheduling.arm_job(data, root, job, due)
            with patch('scheduling.register_task'), patch('scheduled_run.arm_job', side_effect=arm):
                self.assertTrue(execute_scheduled(folder, folder, lambda j: runner, lambda m: None))
            self.assertEqual(runner.calls, 1)
            self.assertAlmostEqual(registered[0]-time.time(), 1800, delta=3)
            self.assertEqual(scheduling.read_job(folder)['status'], 'armed')

    def test_scheduled_close_requires_real_timer_or_planting(self):
        for planted, has_timer, estimated, close in (
                (0, False, False, False), (0, False, True, False),
                (0, True, False, True), (10, False, False, True)):
            with self.subTest(planted=planted, has_timer=has_timer, estimated=estimated), tempfile.TemporaryDirectory() as folder:
                job = {'task_name': 'StarGarden_' + 'e'*24, 'status': 'armed',
                       'next_run_at': time.time()-2, 'minutes': 1, 'crop': '黄色向日葵',
                       'close_star_after_planting': True}
                scheduling.write_job(folder, job)
                runner = unittest.mock.MagicMock()
                runner.run_cycle.return_value = (0, planted)
                runner.retry_soon = False
                runner.observed_maturity_at = time.time()+300 if has_timer or estimated else None
                runner.confirmed_countdown_frame = object() if has_timer else None
                runner.data = folder; runner.crop_name = job['crop']; runner.minutes = 1
                with patch('scheduling.register_task') as register:
                    self.assertTrue(execute_scheduled(folder, folder, lambda j: runner, lambda m: None))
                self.assertEqual(runner.device.command.call_count, int(close))
                runner.device.set_overlay_visibility.assert_not_called()
                register.assert_called_once()

    def test_scheduled_timer_rearms_even_if_game_close_cannot_be_confirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            job = {'task_name': 'StarGarden_' + 'f'*24, 'status': 'armed',
                   'next_run_at': time.time()-2, 'minutes': 3, 'crop': '彩色向日葵',
                   'close_star_after_planting': True}
            scheduling.write_job(folder, job)
            runner = Mock(retry_soon=False, observed_maturity_at=time.time()+150,
                          confirmed_countdown_frame=object())
            runner.run_cycle.return_value = (0, 0)
            runner.device.command.side_effect = RuntimeError('设备刚刚断开')
            log = Mock()
            with patch('scheduling.register_task') as register:
                self.assertTrue(execute_scheduled(folder, folder, lambda j: runner, log))
            runner.device.command.assert_called_once()
            register.assert_called_once()
            self.assertEqual(scheduling.read_job(folder)['status'], 'armed')
            self.assertTrue(any('未确认关闭' in call.args[0] for call in log.call_args_list))

    def test_scheduled_overlay_switches_on_before_next_task_registration(self):
        with tempfile.TemporaryDirectory() as folder:
            job = {'task_name': 'StarGarden_' + 'f'*24, 'status': 'armed',
                   'next_run_at': time.time()-2, 'minutes': 1, 'crop': '黄色向日葵',
                   'close_star_after_planting': True, 'overlay_when_star_closed': True}
            scheduling.write_job(folder, job)
            runner = unittest.mock.MagicMock()
            runner.run_cycle.return_value = (10, 10)
            runner.retry_soon = False; runner.observed_maturity_at = None
            runner.data = folder; runner.crop_name = job['crop']; runner.minutes = 1
            events = []
            runner.device.command.side_effect = lambda *args: events.append('stop')
            runner.device.set_overlay_visibility.side_effect = lambda enabled: events.append(('overlay', enabled))
            with patch('scheduling.register_task', side_effect=lambda *args: events.append('arm')):
                self.assertTrue(execute_scheduled(folder, folder, lambda j: runner, lambda m: None))
            self.assertEqual(events, ['stop', ('overlay', True), 'arm'])

    def test_cancelled_or_early_job_never_touches_device(self):
        with tempfile.TemporaryDirectory() as folder:
            job = {'task_name': 'StarGarden_' + 'b'*24, 'status': 'cancelled',
                   'next_run_at': time.time()-2, 'minutes': 1}
            scheduling.write_job(folder, job)
            factory = unittest.mock.Mock()
            self.assertFalse(execute_scheduled(folder, folder, factory, lambda m: None))
            job.update(status='armed', next_run_at=time.time()+180)
            scheduling.write_job(folder, job)
            self.assertFalse(execute_scheduled(folder, folder, factory, lambda m: None))
            factory.assert_not_called()

    def test_failure_preserves_reason_and_does_not_rearm(self):
        class Runner:
            def run_cycle(self): raise RuntimeError('设备断开')
            def diagnostic(self, reason): self.reason = reason
        with tempfile.TemporaryDirectory() as folder:
            job = {'task_name': 'StarGarden_' + 'c'*24, 'status': 'armed',
                   'next_run_at': time.time()-2, 'minutes': 1}
            scheduling.write_job(folder, job); runner = Runner()
            with patch('scheduled_run.arm_job') as arm:
                self.assertFalse(execute_scheduled(folder, folder, lambda j: runner, lambda m: None))
            arm.assert_not_called()
            self.assertEqual(scheduling.read_job(folder)['status'], 'needs_attention')
            self.assertIn('设备断开', scheduling.read_job(folder)['last_error'])

    def test_device_lock_prevents_overlapping_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            with scheduling.FarmRunLock(folder):
                with self.assertRaises(scheduling.ScheduleError):
                    with scheduling.FarmRunLock(folder): pass

    def test_awake_context_is_closed_on_cycle_failure(self):
        events = []
        @contextmanager
        def awake(runner, job):
            events.append(('start', job['wake_interval_seconds']))
            try: yield
            finally: events.append(('stop',))
        class Runner:
            def run_cycle(self): raise RuntimeError('设备断开')
            def diagnostic(self, reason): pass
        with tempfile.TemporaryDirectory() as folder:
            scheduling.write_job(folder, {'task_name': 'StarGarden_' + 'd'*24,
                                           'status': 'armed', 'next_run_at': time.time()-2,
                                           'minutes': 1, 'wake_interval_seconds': 10})
            self.assertFalse(execute_scheduled(folder, folder, lambda j: Runner(), lambda m: None, awake))
        self.assertEqual(events, [('start', 10), ('stop',)])

if __name__ == '__main__': unittest.main()
