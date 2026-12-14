import types
import unittest
from unittest.mock import Mock, patch

from webapp.worker import runner as R


def make_runner(**overrides):
    r = object.__new__(R.WebFarmRunner)
    r.auto_orders = False
    r.orders = None
    r.order_retry_at = None
    r.order_failures = 0
    r._last_order_status = None
    r.log = lambda text: None
    r.close_star = False
    r.sleeping = False
    r.stop = types.SimpleNamespace(is_set=lambda: False)
    for key, value in overrides.items():
        setattr(r, key, value)
    return r


class OrderScheduleTest(unittest.TestCase):
    def test_wait_wakes_at_order_deadline_before_crop_deadline(self):
        clock = [0.0]
        r = make_runner(auto_orders=True, orders=types.SimpleNamespace(due=100.0))
        r.live_setting = lambda key, default: True if key == "auto_orders" else default
        calls = []

        def service():
            calls.append(clock[0])
            r.orders.due = 300.0
            return True

        r._service_orders = service
        r.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        with patch.object(R.time, "monotonic", side_effect=lambda: clock[0]):
            r._wait_until(250.0)
        self.assertEqual([100.0], calls)
        self.assertEqual(250.0, clock[0])

    def test_crop_deadline_wins_when_order_is_later(self):
        clock = [0.0]
        r = make_runner(auto_orders=True, orders=types.SimpleNamespace(due=300.0))
        r.live_setting = lambda key, default: True if key == "auto_orders" else default
        r._service_orders = Mock()
        r.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        with patch.object(R.time, "monotonic", side_effect=lambda: clock[0]):
            r._wait_until(250.0)
        r._service_orders.assert_not_called()
        self.assertEqual(250.0, clock[0])

    def test_first_order_scan_runs_immediately_then_crop_waits(self):
        clock = [0.0]
        r = make_runner(auto_orders=True)
        r.live_setting = lambda key, default: True if key == "auto_orders" else default
        calls = []

        def service():
            calls.append(clock[0])
            r.orders = types.SimpleNamespace(due=300.0)
            return True

        r._service_orders = service
        r.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        with patch.object(R.time, "monotonic", side_effect=lambda: clock[0]):
            r._wait_until(250.0)
        self.assertEqual([0.0], calls)
        self.assertEqual(250.0, clock[0])

    def test_switch_off_disables_order_wakeup(self):
        r = make_runner(orders=types.SimpleNamespace(due=100.0))
        r.live_setting = lambda key, default: False
        self.assertIsNone(r._order_wake_at())

    def test_retry_time_wins_over_order_timer(self):
        r = make_runner(auto_orders=True, orders=types.SimpleNamespace(due=100.0),
                        order_retry_at=120.0)
        r.live_setting = lambda key, default: True if key == "auto_orders" else default
        self.assertEqual(120.0, r._order_wake_at())

    def test_order_failure_is_retried_without_escaping(self):
        r = make_runner(auto_orders=True)
        r.live_setting = lambda key, default: True if key == "auto_orders" else default
        r.orders = None
        r._ensure_orders = Mock(side_effect=RuntimeError("订单面板不可用"))
        self.assertFalse(r._service_orders(object(), 1.0))
        self.assertEqual(1, r.order_failures)
        self.assertIsNotNone(r.order_retry_at)
        self.assertGreater(r.order_retry_at, 0)


if __name__ == "__main__":
    unittest.main()
