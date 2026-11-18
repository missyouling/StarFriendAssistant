import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import scheduling
from scheduled_run import execute_scheduled

class SchedulingTests(unittest.TestCase):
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

    def test_scheduled_close_happens_only_after_planting_and_before_rearm(self):
        for planted in (0, 10):
            with self.subTest(planted=planted), tempfile.TemporaryDirectory() as folder:
                job = {'task_name': 'StarGarden_' + 'e'*24, 'status': 'armed',
                       'next_run_at': time.time()-2, 'minutes': 1, 'crop': '黄色向日葵',
                       'close_star_after_planting': True}
                scheduling.write_job(folder, job)
                runner = unittest.mock.MagicMock()
                runner.run_cycle.return_value = (0, planted)
                runner.retry_soon = False; runner.observed_maturity_at = None
                runner.data = folder; runner.crop_name = job['crop']; runner.minutes = 1
                with patch('scheduling.register_task') as register:
                    self.assertTrue(execute_scheduled(folder, folder, lambda j: runner, lambda m: None))
                self.assertEqual(runner.device.command.call_count, int(bool(planted)))
                runner.device.set_overlay_visibility.assert_not_called()
                register.assert_called_once()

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
