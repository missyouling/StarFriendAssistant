"""First-page quota inference uses synthetic list rows, never real friend data."""
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import cv2
import numpy as np
import pytest
from PIL import Image

from friend_harvest import FriendHarvester, FriendListLimit
from friend_search import HighFriendNavigator, HighFriendNavigationError
from garden_control import GardenControl, GardenCoordinator, high_wait_text


@pytest.fixture
def helper():
    runner = Mock()
    runner.vision.assets = Path(__file__).resolve().parents[1] / 'assets' / 'farm'
    return FriendHarvester(runner)


def page(h, badge=None):
    screen = np.full((1422, 630, 3), (175, 110, 70), np.uint8)
    title = h.templates['list_title']
    height, width = title.shape[:2]
    y, x = 393-height//2, 314-width//2
    screen[y:y+height, x:x+width] = title
    for index in range(6):
        y = 581 + index*122
        screen[y:y+109, 34:600] = (232, 246, 254)
        screen[y+18:y+46, 130:202] = (40, 110, 210)
        screen[y+54:y+92, 465:576] = (95, 165, 245)
        if badge == index:
            icon = h.templates['list_scissors']
            screen[y+57:y+57+len(icon), 130:130+icon.shape[1]] = icon
    screen[1274:] = (160, 95, 20)
    return screen


@pytest.mark.parametrize('size,offset', [((1260, 2844), (0, 0)), ((1080, 2504), (9, -40)), ((630, 1422), (-8, 30))])
def test_first_page_requires_loaded_unobstructed_rows(helper, size, offset):
    helper.list_offset = offset
    def normalized(frame):
        shifted = np.roll(frame, offset[::-1], axis=(0, 1))
        raw = Image.fromarray(cv2.cvtColor(shifted, cv2.COLOR_BGR2RGB)).resize(size)
        return helper.image_frame(raw)
    assert helper.unmarked_first_page(normalized(page(helper)))
    for row in (0, 3, 5):
        assert not helper.unmarked_first_page(normalized(page(helper, row)))
    covered = page(helper)
    covered[635:678, 124:188] = 0
    assert not helper.unmarked_first_page(normalized(covered))
    assert not helper.unmarked_first_page(np.zeros_like(covered))


def test_normal_list_no_scroll_and_delayed_badge_not_limited(helper):
    frame = page(helper)
    helper.open_list = Mock(return_value=frame)
    helper.visit_marked_from_list = Mock()
    helper.await_screen = Mock(side_effect=[frame.copy(), page(helper, 3)])
    with pytest.raises(FriendListLimit):
        helper.refresh_for_target(float('inf'), [])
    helper.visit_marked_from_list.assert_not_called()
    helper.refresh_for_target(float('inf'), [])
    helper.visit_marked_from_list.assert_called_once()


def test_changing_rows_are_not_a_stable_first_page(helper):
    first = page(helper)
    changed = first.copy()
    changed[600:662, 50:105] = (50, 30, 20)
    assert helper.unmarked_first_page(changed)
    helper.confirm_list_limit(helper.list_row_strips(first), changed)


def test_high_first_page_precedes_add_friend_ocr(helper):
    raw = Image.fromarray(page(helper)[:, :, ::-1])
    nav = HighFriendNavigator(helper)
    nav.raw = Mock(return_value=raw)
    nav.home = Mock(return_value=True)
    nav.profile = nav.search = Mock(return_value=None)
    nav.tap = Mock()
    hit = nav.hit
    nav.hit = lambda f, key, cutoff: (100, 200) if key == 'friends_button' else hit(f, key, cutoff)
    nav.list_entry = Mock(return_value=None)
    with pytest.raises(FriendListLimit):
        nav.visit_id('0123456789')
    nav.list_entry.assert_not_called()
    nav.tap.assert_called_once()
    nav.raw.return_value = Image.fromarray(page(helper, 2)[:, :, ::-1])
    with pytest.raises(HighFriendNavigationError, match='添加好友'):
        nav.visit_id('0123456789')
    nav.list_entry.assert_called_once()


@pytest.mark.parametrize('mode', ['high', 'normal'])
def test_no_retry_even_if_return_fails_then_resume_next_game_day(mode):
    stop = Event()
    control = GardenControl(stop)
    control.start_friends(mode=mode)
    worker = GardenCoordinator(Mock(device='phone'), control, Mock(), Mock(), Mock())
    worker.ensure_friend_home = Mock(side_effect=HighFriendNavigationError('页面不明'))
    helper = Mock()
    run = helper.run_high if mode == 'high' else helper.run
    day = ['2026-12-14']
    def visit(*args, **kwargs):
        if run.call_count == 1:
            raise FriendListLimit()
        assert day[0] == '2026-12-15'
        stop.set()
        return False
    run.side_effect = visit
    waits = []
    def wait(seconds):
        assert control.friend_limit_reached and control.friend_limit_from_list
        assert control.friend_enabled.is_set() and worker.navigation_failures == 0
        if mode == 'high':
            snapshot = control.high_friend_runtime_snapshot()
            assert snapshot['next_run_at'] is None
            assert '按今日满额' in high_wait_text(snapshot)
        waits.append(seconds)
        if len(waits) == 3:
            day[0] = '2026-12-15'
        assert len(waits) <= 3
    control.wait = wait
    with patch('friend_harvest.game_day', side_effect=lambda: day[0]), patch(
            'friend_harvest.FriendHarvester', return_value=helper):
        worker.run()
    assert run.call_count == 2
    assert not control.friend_limit_reached and not control.friend_limit_from_list
    worker.ensure_friend_home.assert_called_once()
