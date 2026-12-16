from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from farm import FarmNeedsReview, FarmRunner, GardenPositionUnavailable, PostBatchGardenUnavailable
from farm_board import outfit_signature, outfit_view


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'assets' / 'farm'


def runner(tmp_path):
    return FarmRunner(Mock(), ASSETS, tmp_path, '检测', 60, ASSETS / 'yellow.png', Event(), Mock())


def test_post_harvest_real_seedbar_is_closed_before_confirming_clean_board(tmp_path):
    diagnostics = ROOT / 'data' / 'farm_diagnostics'
    paths = [diagnostics / '20261209_140852_610468_pause_f10052.jpg',
             diagnostics / '20261209_131358_384673_pause_292d63.jpg']
    if not all(path.is_file() for path in paths):
        pytest.skip('现场原图不随项目分发')
    obscured, clean = [Image.open(path).convert('RGB') for path in paths]
    r = runner(tmp_path)
    v = r.vision
    layout, expected = v.preview_layouts(clean)[0][0]
    profile = dict(appearance=outfit_signature(outfit_view(v.bgr(clean))),
                   board=[layout.x, layout.y, layout.dx, layout.dy])
    positions = SimpleNamespace(values={'farm_outfit_profiles': [profile]}, box=lambda _: None, save=lambda **_: None)
    v.positions = positions
    v.outfit_positions_provider = lambda: positions
    v.grid = expected
    with pytest.raises(GardenPositionUnavailable):
        v.board_position(obscured)
    r.transition_screenshot = Mock(return_value=obscured)
    r.dismiss_garden_overlay = Mock(return_value=clean)
    r.is_reward_popup = Mock(return_value=False)
    state, current, _ = r.read_plot_response()
    assert state == 'empty'
    assert len(r.prepare_batch_probe(current, '收获', expected, previous_state=state)) == 24
    r.dismiss_garden_overlay.assert_called_once_with()
    r.device.click.assert_not_called()
    assert r.confirmed_seedbar_response is None


@pytest.mark.parametrize('reason', ['not-the-response', 'no-paired-tray', 'reward-popup'])
def test_unproven_overlay_does_not_authorize_dismissal(tmp_path, reason):
    r = runner(tmp_path)
    frame = object()
    r.confirmed_seedbar_response = object() if reason == 'not-the-response' else frame
    r.vision = Mock(overlay_scores=Mock(return_value=(.34, .99)),
                    countdown_popup_score=Mock(return_value=.31),
                    board_position=Mock(side_effect=GardenPositionUnavailable('地块不可见')),
                    seedbar_box=Mock(return_value=None if reason == 'no-paired-tray' else (87, 1619, 765, 1749)))
    r.transition_screenshot = Mock(return_value=frame)
    r.wait = Mock()
    r.is_reward_popup = Mock(return_value=reason == 'reward-popup')
    r.dismiss_garden_overlay = Mock()
    with pytest.raises(PostBatchGardenUnavailable):
        r.prepare_batch_probe(frame, '收获', [(0, 0)], previous_state='empty')
    r.dismiss_garden_overlay.assert_not_called()
    r.vision.plot_points.assert_not_called()


def test_changed_grid_after_dismissal_keeps_batch_pending(tmp_path):
    r = runner(tmp_path)
    r.pending_phase = '收获'
    frame, clean = object(), object()
    r.confirmed_seedbar_response = frame
    r.vision = Mock(overlay_scores=Mock(return_value=(.34, .99)),
                    countdown_popup_score=Mock(return_value=.31),
                    board_position=Mock(side_effect=GardenPositionUnavailable('地块不可见')),
                    seedbar_box=Mock(return_value=(87, 1619, 765, 1749)),
                    detect_grid=Mock(return_value=[(0, 1)]))
    r.is_reward_popup = Mock(return_value=False)
    r.dismiss_garden_overlay = Mock(return_value=clean)
    with pytest.raises(FarmNeedsReview, match='地块与本轮记录不一致'):
        r.prepare_batch_probe(frame, '收获', [(0, 0)], previous_state='empty')
    r.vision.detect_grid.assert_called_once_with(clean)
    r.vision.plot_points.assert_not_called()
    assert r.pending_phase == '收获'


@pytest.mark.parametrize('guard', ['confirmed', 'other_frame', 'reward', 'weak_label'])
def test_basket_only_bypasses_obscured_board_on_exact_response(tmp_path, guard):
    r = runner(tmp_path)
    frame, clean = object(), object()
    r.confirmed_harvest_frame = object() if guard == 'other_frame' else frame
    r.vision = Mock(overlay_scores=Mock(return_value=(.975, .089)),
                    countdown_popup_score=Mock(return_value=.53),
                    harvest_label_score=Mock(return_value=.81 if guard == 'weak_label' else .976),
                    board_position=Mock(side_effect=GardenPositionUnavailable('地块不可见')),
                    detect_grid=Mock(return_value=[(1, 2)]))
    r.wait = Mock()
    r.transition_screenshot = Mock(return_value=frame)
    r.is_reward_popup = Mock(return_value=guard == 'reward')
    r.dismiss_garden_overlay = Mock(return_value=clean)
    r.probe_points = Mock(return_value=[(425, 1179)])
    if guard == 'confirmed':
        assert r.prepare_batch_probe(frame, '恢复抽查', [(1, 2)], previous_state='mature') == [(425, 1179)]
        r.vision.board_position.assert_not_called()
        r.dismiss_garden_overlay.assert_called_once_with(first_response=frame)
        r.vision.detect_grid.assert_called_once_with(clean)
    else:
        with pytest.raises(FarmNeedsReview):
            r.prepare_batch_probe(frame, '恢复抽查', [(1, 2)], previous_state='mature')
        r.dismiss_garden_overlay.assert_not_called()
    r.device.click.assert_not_called()
