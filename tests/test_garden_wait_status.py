from datetime import datetime
from threading import Event
from unittest.mock import Mock, patch

import pytest

from friend_harvest import FriendLimitState, FriendListLimit, game_day
from garden_control import GardenControl, GardenCoordinator

PHONE = 'a' * 64


def worker(data, mode):
    c = GardenControl(Event())
    c.start_friends(mode=mode)
    device = Mock(device='phone', verified_fingerprint=PHONE)
    return GardenCoordinator(device, c, Mock(), Mock(), Mock(), limit_data=data)


@pytest.mark.parametrize('mode', ['normal', 'high'])
@pytest.mark.parametrize('source', ['friend_list', 'game_quota'])
def test_restart_skips_navigation_until_manual_recheck(tmp_path, mode, source):
    first = worker(tmp_path, mode)
    first.control.wait = lambda _: first.control.stop_all.set()
    with patch('friend_harvest.FriendHarvester') as factory:
        helper = factory.return_value
        def visit(*args, **kwargs):
            if source == 'friend_list':
                raise FriendListLimit()
            helper.on_game_limit()
            assert FriendLimitState(tmp_path, PHONE).load(game_day())['source'] == source
            raise RuntimeError('回家失败')
        helper.run.side_effect = helper.run_high.side_effect = visit
        first.run()
    state = FriendLimitState(tmp_path, PHONE)
    assert state.load(game_day())['source'] == source
    second = worker(tmp_path, mode)
    c = second.control
    def recheck(_):
        second.make_friend.assert_not_called()
        assert c.friend_limit_reached and c.friend_limit_from_list == (source == 'friend_list')
        c.request_limit_recheck()
    c.wait = recheck
    with patch('friend_harvest.FriendHarvester') as factory:
        def finish(*args, **kwargs):
            assert not c.friend_limit_reached and not state.path.exists()
            c.stop_all.set()
            return False
        factory.return_value.run.side_effect = factory.return_value.run_high.side_effect = finish
        second.run()
    second.make_friend.assert_called_once()


def test_scoped_and_invalid_limit_records(tmp_path):
    state = FriendLimitState(tmp_path, PHONE)
    state.save('2026-12-15', False)
    assert state.load('2026-12-16') is None
    assert FriendLimitState(tmp_path, 'b' * 64).load('2026-12-15') is None
    for bad in ('{', '[]', '{"day":"2026-12-15","source":"game_quota","time":"25:00:00"}'):
        state.path.write_text(bad)
        assert state.load('2026-12-15') is None


def test_schedule_uses_live_deadlines_and_hides_paused_tasks(tmp_path):
    w = worker(tmp_path, 'normal')
    c = w.control
    c.start_farm({})
    w.set_farm()
    c._high_friend_coordinator = w
    w.farm_due = 150
    w.orders = Mock(due=300)
    with patch('garden_control.time.monotonic', return_value=100), patch(
            'garden_control.time.time', return_value=datetime(2026, 12, 15, 13).timestamp()):
        assert c.schedule_text() == '下次种植 13:00:50  ｜  下次订单 13:03:20'
        w.retries['种植'] = (115, Exception())
        c.runtime['orders_enabled'] = False
        assert c.schedule_text() == '种植复查 13:00:15'
        c.pause_farm()
        assert not c.schedule_text()
