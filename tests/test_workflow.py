import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app import AccountProblem, ConfirmationUncertain, load_history, process_batch, should_skip


class FakeDevice:
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = []

    def add_one(self, account):
        self.calls.append(account)
        result = self.outcomes[account]
        if isinstance(result, Exception):
            raise result
        return result


class WorkflowTests(unittest.TestCase):
    def test_error_skipped_history_preserved_and_uncertain_not_retried(self):
        ids = ['1111111111', '2222222222', '3333333333', '4444444444']
        device = FakeDevice({ids[1]: AccountProblem('无结果'), ids[2]: ConfirmationUncertain('点击后掉线'), ids[3]: '已发出申请'})
        with tempfile.TemporaryDirectory() as folder, patch('app.time.sleep'):
            path = Path(folder) / 'results.csv'
            history = {ids[0]: '已发出申请'}
            process_batch(device, ids, history, False, threading.Event(), lambda _: None, path)
            saved = load_history(path)
            self.assertEqual(device.calls, ids[1:])
            self.assertTrue(saved[ids[1]].startswith('异常跳过：'))
            self.assertTrue(saved[ids[2]].startswith('结果待确认：'))
            self.assertEqual(saved[ids[3]], '已发出申请')
            self.assertTrue(should_skip(saved[ids[1]], False))
            self.assertFalse(should_skip(saved[ids[1]], True))
            self.assertTrue(should_skip(saved[ids[2]], True))
            self.assertTrue(should_skip(saved[ids[3]], True))

    def test_global_failure_stops_without_treating_as_account_error(self):
        ids = ['1111111111', '2222222222']
        device = FakeDevice({ids[0]: RuntimeError('手机断连'), ids[1]: '已发出申请'})
        with tempfile.TemporaryDirectory() as folder, patch('app.time.sleep'):
            path = Path(folder) / 'results.csv'
            with self.assertRaisesRegex(RuntimeError, '断连'):
                process_batch(device, ids, {}, False, threading.Event(), lambda _: None, path)
            self.assertEqual(device.calls, ids[:1])
            self.assertFalse(path.exists())

if __name__ == '__main__':
    unittest.main()
