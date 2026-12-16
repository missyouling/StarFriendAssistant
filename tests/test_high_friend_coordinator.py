import threading
import time
from unittest.mock import Mock, patch

import pytest

from garden_control import GardenControl, GardenCoordinator


def test_friend_modes_are_exclusive_and_record_switch_defaults_off():
    control = GardenControl(threading.Event())
    control.start_friends()
    assert control.runtime_settings()['friend_mode'] == 'normal'
    assert control.runtime_settings()['friend_high_record'] is False
    with pytest.raises(RuntimeError, match='暂停'):
        control.start_friends(mode='high')
    control.pause_friends()
    with pytest.raises(RuntimeError, match='暂停'):
        control.start_friends(mode='high')
    control.acknowledge_pauses()
    control.start_friends(mode='high', record_high=True)
    assert control.runtime_settings()['friend_mode'] == 'high'
    assert control.runtime_settings()['friend_high_record'] is True


def test_high_round_state_survives_recreated_harvester_and_preemption():
    stop = threading.Event()
    control = GardenControl(stop)
    control.start_friends(mode='high')
    log = Mock()
    make = Mock(side_effect=[object(), object()])
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), make, log)
    states = []

    def high(_deadline, _should_stop, state):
        states.append(state)
        if len(states) == 2:
            stop.set()
            return False
        return None

    first, second = (Mock(run_high=Mock(side_effect=high)) for _ in range(2))
    with patch('friend_harvest.FriendHarvester', side_effect=[first, second]):
        coordinator._run_tasks()
    assert len(states) == 2 and states[0] is states[1]
    assert not first.run.called and not second.run.called
    assert any('重新搜索名单' in call.args[0] for call in log.call_args_list)


def test_explicit_high_restart_resets_old_queue_and_skips_old_wait():
    from friend_harvest import HighFriendRound
    stop = threading.Event()
    control = GardenControl(stop)
    control.start_farm({})
    control.start_friends(mode='high')
    log = Mock()
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(return_value=object()), log)
    coordinator.set_farm = Mock()
    coordinator.order_deadline = Mock(return_value=None)
    coordinator.farm_due = time.monotonic() + 180
    coordinator.refresh_friend_round()
    old_round = HighFriendRound()
    old_round.ids = ('0000000001','0000000002')
    old_round.cursor = 1
    coordinator.high_friend_round = old_round
    coordinator.friend_due = time.monotonic() + 120

    control.pause_friends()
    control.acknowledge_pauses()
    control.start_friends(mode='high')
    def run_high(_deadline, _preempt, state):
        assert state.ids is None and state.cursor == 0
        stop.set()
        return False
    helper = Mock(run_high=Mock(side_effect=run_high))
    with patch('friend_harvest.FriendHarvester', return_value=helper):
        coordinator._run_tasks()
    assert control.farm_enabled.is_set()
    helper.run_high.assert_called_once()
    assert any('当前名单和优先复访设置' in call.args[0] for call in log.call_args_list)


def test_active_settings_change_does_not_reset_high_round():
    from friend_harvest import HighFriendRound
    control = GardenControl(threading.Event())
    control.start_friends(mode='high')
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(), Mock())
    coordinator.refresh_friend_round()
    round_state = HighFriendRound()
    round_state.ids = ('0000000001','0000000002')
    round_state.cursor = 1
    coordinator.high_friend_round = round_state
    coordinator.friend_due = time.monotonic() + 120
    due = coordinator.friend_due
    control.configure_runtime({'friend_interval_ms':80})
    coordinator.refresh_friend_round()
    assert round_state.cursor == 1 and round_state.ids is not None
    assert coordinator.friend_due == due


def test_high_restart_does_not_clear_same_day_game_quota():
    stop = threading.Event()
    control = GardenControl(stop)
    control.start_friends(mode='high')
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(return_value=object()), Mock())
    helper = Mock(run_high=Mock(return_value=True))
    def wait(_seconds):
        if not getattr(wait, 'restarted', False):
            wait.restarted = True
            control.pause_friends()
            control.acknowledge_pauses()
            control.start_friends(mode='high')
        else:
            stop.set()
    control.wait = wait
    with patch('friend_harvest.FriendHarvester', return_value=helper):
        coordinator._run_tasks()
    assert control.friend_limit_reached
    helper.run_high.assert_called_once()


def test_high_friend_runtime_shows_real_queue_and_never_reuses_a_stale_restart_preview():
    from friend_harvest import HighFriendRound

    control = GardenControl(threading.Event())
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(), Mock())
    assert control.high_friend_runtime_snapshot()['state'] == 'stopped'
    control.start_friends(mode='high')
    assert control.high_friend_runtime_snapshot()['state'] == 'waiting'

    def read_running_and_yielded():
        coordinator.refresh_friend_round()
        state = coordinator.high_friend_round = HighFriendRound()
        state.ids = ('0000000003', '0000000002', '0000000001')
        state.cursor = 1
        state.current_id = '0000000002'
        coordinator._high_friend_worker_active = True
        snapshot = control.high_friend_runtime_snapshot()
        assert snapshot['state'] == 'running'
        assert snapshot['current_id'] == '0000000002'
        assert snapshot['ordered_pending_ids'] == ('0000000001',)
        coordinator._high_friend_worker_active = False
        snapshot = control.high_friend_runtime_snapshot()
        assert snapshot['state'] == 'yielded' and snapshot['round_active']
        assert snapshot['current_id'] == ''
        assert snapshot['ordered_pending_ids'] == ('0000000002', '0000000001')
        assert state.cursor == 1

        control.friend_limit_reached = True
        assert control.high_friend_runtime_snapshot()['ordered_pending_ids'] == ()
        control.friend_limit_reached = False
        control.pause_friends()
        assert control.high_friend_runtime_snapshot()['state'] == 'stopped'
        control.acknowledge_pauses()
        control.start_friends(mode='high')
        snapshot = control.high_friend_runtime_snapshot()
        assert snapshot['state'] == 'waiting' and not snapshot['round_active']
        assert snapshot['ordered_pending_ids'] == ()
        coordinator.refresh_friend_round()
        coordinator.friend_due = time.monotonic() + 120
        snapshot = control.high_friend_runtime_snapshot()
        assert snapshot['state'] == 'waiting' and not snapshot['round_active']
        assert 119 < snapshot['next_run_at'] - time.time() <= 120

    coordinator._run_tasks = read_running_and_yielded
    coordinator.run()
    assert control._high_friend_coordinator is None


def test_planting_wait_uses_high_search_and_the_same_task_lifecycle():
    stop = threading.Event()
    control = GardenControl(stop)
    control.start_farm({'friend_harvest_high':True,'friend_refresh_interval_seconds':75})
    assert control.farm_enabled.is_set() and control.friend_enabled.is_set()
    assert control.runtime_settings()['friend_mode']=='high'
    helper=Mock()
    helper.run_high.side_effect=lambda *_: (stop.set() or False)
    coordinator=GardenCoordinator(Mock(device='phone'),control,Mock(),Mock(return_value=object()),Mock())
    coordinator.set_farm=Mock()
    coordinator.order_deadline=Mock(return_value=None)
    coordinator.farm_due=time.monotonic()+90
    control.wait=lambda *_: stop.set()
    with patch('friend_harvest.FriendHarvester', return_value=helper):
        coordinator._run_tasks()
    helper.run_high.assert_called_once()
    helper.run.assert_not_called()
    assert helper.run_high.call_args.args[0] == coordinator.farm_due
    assert 74 <= coordinator.friend_due-time.monotonic() <= 75
    stop.clear()
    control.pause_friends()
    assert control.farm_enabled.is_set() and not control.friend_enabled.is_set()


def test_planting_wait_does_not_take_over_an_active_normal_friend_task():
    control=GardenControl(threading.Event())
    control.start_friends()
    with pytest.raises(RuntimeError,match='暂停普通好友'):
        control.start_farm({'friend_harvest_high':True})
    assert not control.farm_enabled.is_set()
    assert control.friend_enabled.is_set() and control.runtime_settings()['friend_mode']=='normal'
    control.pause_friends()
    control.acknowledge_pauses()
    control.start_farm({'friend_harvest_high':True})
    control.start_farm({'friend_harvest_high':True})
    assert control.runtime_settings()['friend_mode']=='high'
    control.pause_farm()
    assert not control.farm_enabled.is_set() and control.friend_enabled.is_set()


def test_bounded_search_cleanup_is_not_repeated_when_coordinator_pauses():
    from friend_harvest import FriendHarvestNeedsReview
    stop=threading.Event()
    control=GardenControl(stop)
    control.start_friends(mode='high')
    helper=Mock()
    helper.run_high.side_effect=FriendHarvestNeedsReview('已尝试返回两次',cleanup_attempted=True)
    coordinator=GardenCoordinator(Mock(device='phone'),control,Mock(),Mock(return_value=object()),Mock())
    coordinator.ensure_friend_home=Mock()
    control.wait=lambda *_: stop.set()
    with patch('friend_harvest.FriendHarvester',return_value=helper):
        coordinator._run_tasks()
    coordinator.ensure_friend_home.assert_not_called()
    assert not control.friend_enabled.is_set()
    assert coordinator.friend_needs_home


def test_high_navigation_backs_off_without_pausing_and_keeps_cursor():
    from friend_search import HighFriendNavigationError
    from garden_control import high_wait_text
    stop = threading.Event()
    control = GardenControl(stop)
    control.start_friends(mode='high', auto_recover=False)
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(), Mock())
    coordinator.ensure_friend_home = Mock()
    delays = iter([60, 120, 240, 300, 300])
    def visit(deadline, preempt, state):
        if state.ids is None:
            state.ids = ('0000000001', '0000000002')
            state.cursor = 1
        assert state.cursor == 1
        if coordinator.ensure_friend_home.call_count < 5:
            raise HighFriendNavigationError('未唯一识别添加好友入口')
        stop.set()
        return False
    def wait(seconds):
        assert control.friend_enabled.is_set()
        snapshot = control.high_friend_runtime_snapshot()
        assert snapshot['ordered_pending_ids'] == ('0000000002',)
        assert '下次重试' in high_wait_text(snapshot)
        assert snapshot['next_run_at'] - time.time() == pytest.approx(next(delays), abs=1)
        coordinator.friend_due = 0
    control.wait = wait
    with patch('friend_harvest.FriendHarvester', return_value=Mock(run_high=visit)):
        coordinator.run()
    assert coordinator.navigation_failures == 0
    assert coordinator.ensure_friend_home.call_count == 5
    assert control.friend_enabled.is_set()


def test_high_daily_gate_waits_until_beijing_start_then_launches():
    from garden_control import high_start_wait, high_wait_text
    stop = threading.Event()
    control = GardenControl(stop)
    control.start_farm({'friend_harvest_high': True, 'high_start_time': '03:00'})
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(), Mock())
    coordinator.set_farm = Mock()
    coordinator.order_deadline = Mock(return_value=None)
    coordinator.farm_due = time.monotonic() + 300
    helper = Mock()
    def visit(*args):
        stop.set()
        return False
    helper.run_high.side_effect = visit
    with patch('garden_control.time.time', return_value=19*3600 - 5) as now:
        def wait(seconds):
            helper.run_high.assert_not_called()
            assert '距离开始 00:00:05' in high_wait_text(control.high_friend_runtime_snapshot())
            now.return_value += 5
        control.wait = wait
        with patch('friend_harvest.FriendHarvester', return_value=helper):
            coordinator.run()
        helper.run_high.assert_called_once()
        now.return_value = 86400 + 16*3600
        assert high_start_wait(control.high_start) == 3*3600
        control.pause_friends()
        control.acknowledge_pauses()
        control.start_friends(mode='high')
        assert high_start_wait(control.high_start) == 0


@pytest.mark.parametrize('mode, cleanup, expected_checks', [
    ('high', 'confirmed', 0),
    ('high', 'uncertain', 1),
    ('normal', 'uncertain', 1),
])
def test_daily_limit_handoff_only_releases_confirmed_home(mode, cleanup, expected_checks):
    from friend_search import HighFriendCleanupUnconfirmed

    stop = threading.Event()
    control = GardenControl(stop)
    control.start_farm({})
    control.start_friends(mode=mode)
    coordinator = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(), Mock())
    coordinator.set_farm = Mock()
    coordinator.order_deadline = Mock(return_value=None)
    coordinator.ensure_friend_home = Mock()
    coordinator.finish_farm_cycle = Mock()
    coordinator.farm_due = time.monotonic() + 90
    coordinator.farm = Mock()

    def plant():
        stop.set()
        return 0, 0

    coordinator.farm.run_cycle.side_effect = plant
    helper = Mock()

    def collect(*args, **kwargs):
        helper.on_game_limit()
        coordinator.farm_due = 0
        if mode == 'high' and cleanup == 'uncertain':
            raise HighFriendCleanupUnconfirmed('好友页面未确认')
        return True

    helper.run.side_effect = helper.run_high.side_effect = collect
    with patch('friend_harvest.FriendHarvester', return_value=helper):
        coordinator._run_tasks()

    assert control.friend_limit_reached
    assert coordinator.ensure_friend_home.call_count == expected_checks
    coordinator.farm.run_cycle.assert_called_once_with()
    (helper.run_high if mode == 'high' else helper.run).assert_called_once()
