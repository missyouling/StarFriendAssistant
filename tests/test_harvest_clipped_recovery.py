import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image

import farm
import farm_board
from farm_board import BoardLayout


ASSETS = Path(__file__).resolve().parents[1] / 'assets' / 'farm'
GRID = [(r, c) for r in range(6) for c in range(4)]


@pytest.mark.parametrize('corner_x, rival_safe, accepted', [
    (437, False, True), (460, False, False), (437, True, False),
])
def test_corner_witness_requires_an_actual_cut_and_no_safe_alternative(
        monkeypatch, corner_x, rival_safe, accepted):
    frame = np.zeros((1920, 852, 3), np.uint8)
    fits = [(BoardLayout(corner_x+step, 1050, 90, 43), True) for step in (0, 3, 7)]
    if rival_safe:
        fits.append((BoardLayout(516, 1050, 90, 43), True))
    monkeypatch.setattr(farm_board, 'fit_open_board', lambda f: iter(fits))
    monkeypatch.setattr(farm_board, 'layout_guesses', lambda *a, **k: iter([((437, 1050, 90, 43), (0, 790))]))
    verdict = farm_board.clipped_corner_candidates(frame)
    assert (verdict is not None) is accepted
    if accepted:
        assert verdict[0] == 'left'


def build_runner(tmp_path, monkeypatch, phase='收获'):
    r = farm.FarmRunner(SimpleNamespace(foreground_bundles=lambda: {farm.STAR_BUNDLE}),
                        ASSETS, tmp_path, '紫色听海铃', 60, ASSETS/'purple_tinghai.png', Event(), Mock())
    r.vision.grid = GRID[:]
    r.garden_page = Mock(return_value=('garden', .99, (425, 601)))
    r.vision.clear_garden_frame = Mock(return_value=True)
    r.is_reward_popup = Mock(return_value=False)
    r.wait = Mock()
    r.click = Mock(side_effect=AssertionError('test must not touch phone'))
    r.click_batch = Mock(side_effect=AssertionError('test must not replay batch'))
    r.vision.bgr = Mock(return_value=np.zeros((1920, 852, 3), np.uint8))
    pending = tmp_path/'farm_pending.json'
    pending.write_text(json.dumps({'phase': phase, 'crop': r.crop_name, 'grid': GRID}, ensure_ascii=False),
                       encoding='utf-8')
    before, fresh, centered = [Image.new('RGB', (1260, 2844)) for _ in range(3)]
    r.transition_screenshot = Mock(return_value=fresh)
    r.reset_garden = Mock(return_value=centered)
    monkeypatch.setattr(farm, 'clipped_corner_candidates',
                        Mock(return_value=('left', [BoardLayout(437, 1050, 90, 43)])))
    return r, before, fresh, centered, pending


@pytest.mark.parametrize('guard', ['other_phase', 'other_page', 'same_object', 'twice'])
def test_recenter_does_not_use_ambiguous_or_unrelated_frames(tmp_path, monkeypatch, guard):
    r, before, fresh, centered, pending = build_runner(tmp_path, monkeypatch)
    if guard == 'other_phase':
        payload = json.loads(pending.read_text(encoding='utf-8'))
        payload['phase'] = '播种'
        pending.write_text(json.dumps(payload), encoding='utf-8')
    elif guard == 'other_page':
        r.garden_page.side_effect = [('garden', .99, (1,1)), ('unknown', .2, None)]
    elif guard == 'same_object':
        r.transition_screenshot.return_value = before
    elif guard == 'twice':
        assert r.recenter_pending_batch(before, required_phase='收获') is centered
        r.reset_garden.assert_called_once_with(fresh)
        r.reset_garden.reset_mock()
    previous = pending.read_bytes()
    assert r.recenter_pending_batch(before, required_phase='收获') is None
    r.reset_garden.assert_not_called()
    assert pending.read_bytes() == previous


@pytest.mark.parametrize('same_grid', [True, False])
@pytest.mark.parametrize('batch', ['收获', '播种'])
def test_restart_checks_pending_batch_after_recenter_but_never_replays_it(
        tmp_path, monkeypatch, same_grid, batch):
    r, before, fresh, centered, pending = build_runner(tmp_path, monkeypatch, batch)
    r.last_image = before
    r.prepare_garden = Mock(side_effect=farm.GardenCalibrationRequired('原地无法确认'))
    def detect(current):
        assert current is centered
        r.vision.grid = GRID[:] if same_grid else GRID[1:]
        return current
    r.detect_daily_grid = Mock(side_effect=detect)
    r.inspect_batch_samples = Mock(side_effect=farm.FarmNeedsReview('test stops at readback'))
    original = pending.read_bytes()
    with pytest.raises(farm.FarmNeedsReview, match='test stops at readback' if same_grid else '网格编号'):
        r.run_cycle()
    r.reset_garden.assert_called_once_with(fresh)
    if same_grid:
        r.inspect_batch_samples.assert_called_once_with(centered, first_probe=None)
    else:
        r.inspect_batch_samples.assert_not_called()
    r.click_batch.assert_not_called()
    assert pending.read_bytes() == original


@pytest.mark.parametrize('shared', [True, False])
def test_sow_recovery_corroborates_same_edge_even_if_best_fit_changes(tmp_path, monkeypatch, shared):
    r, before, fresh, centered, pending = build_runner(tmp_path, monkeypatch, '播种')
    left_fit = BoardLayout(589, 1135, 88, 41)
    other_fit = BoardLayout(601, 1129, 90, 43)
    monkeypatch.setattr(farm, 'clipped_corner_candidates', Mock(
        side_effect=[('right', [left_fit]), ('right', [other_fit, left_fit] if shared else [other_fit])]))
    assert r.recenter_pending_batch(before, required_phase='播种') is (centered if shared else None)
    if shared:
        r.reset_garden.assert_called_once_with(fresh)
    else:
        r.reset_garden.assert_not_called()
    assert pending.exists()


def test_in_cycle_sow_recovery_revalidates_grid_before_returning_probe_points(tmp_path, monkeypatch):
    r, before, fresh, centered, pending = build_runner(tmp_path, monkeypatch, '播种')
    r.vision.overlay_scores = Mock(return_value=(.2, .2))
    r.vision.countdown_popup_score = Mock(return_value=.2)
    r.navigation = Mock(return_value=(.98, (425, 513)))
    r.last_image = before
    r.recheck_home_grid = Mock(side_effect=farm.GardenCalibrationRequired('原地无法确认'))
    r.detect_daily_grid = Mock(return_value=centered)
    r.probe_points = Mock(side_effect=[farm.GardenPositionUnavailable('初次不清'),
                                       farm.GardenPositionUnavailable('复查不清'), [(515, 1100)]])
    assert r.prepare_batch_probe(before, '播种', GRID) == [(515, 1100)]
    r.reset_garden.assert_called_once_with(fresh)
    r.detect_daily_grid.assert_called_once_with(centered)
    r.click_batch.assert_not_called()
    assert pending.exists()


def test_pending_sow_only_finishes_existing_record_after_readback(tmp_path, monkeypatch):
    r, before, _, centered, pending = build_runner(tmp_path, monkeypatch, '播种')
    r.last_image = before
    r.prepare_garden = Mock(side_effect=farm.GardenCalibrationRequired('原地无法确认'))
    r.detect_daily_grid = Mock(return_value=centered)
    def verified(current, first_probe):
        assert pending.exists()
        assert current is centered and r.pending_phase == '播种'
        r.observed_maturity_at = 123456
        return 'growing', centered, None
    r.inspect_batch_samples = Mock(side_effect=verified)
    r.close_overlay = Mock()
    r.record_planting = Mock()
    r.crop_position = Mock(side_effect=AssertionError('应当复核已有作物，不应重新找种子'))
    assert r.run_cycle() == (0, 0)
    r.record_planting.assert_called_once_with(confirmed=True)
    r.crop_position.assert_not_called()
    r.click_batch.assert_not_called()
    assert not pending.exists()


def test_one_recenter_per_batch_when_harvesting_and_sowing_in_the_same_cycle(tmp_path, monkeypatch):
    r, before, fresh, centered, pending = build_runner(tmp_path, monkeypatch)
    r.clear_pending()
    r.prepare_garden = Mock(return_value=before)
    r.inspect_plot = Mock(return_value=('mature', before, (430, 1730)))
    r.detect_daily_grid = Mock(side_effect=lambda image: image)
    r.crop_position = Mock(return_value=((433, 1610), before))
    r.confirm_seed = Mock(return_value=(433, 1610))
    r.click_batch = Mock(return_value=24)
    r.close_overlay = Mock()
    r.transition_screenshot = Mock(side_effect=[before, fresh, before, fresh])

    def inspect_batch(image, phase):
        assert json.loads(pending.read_text(encoding='utf-8'))['phase'] == phase
        assert r.recenter_pending_batch(image, GRID, required_phase=phase) is centered
        assert r.recenter_pending_batch(image, GRID, required_phase=phase) is None
        return centered

    r.inspect_batch = Mock(side_effect=inspect_batch)
    assert r.run_cycle() == (24, 24)
    assert r.reset_garden.call_count == 2
    assert [call.args for call in r.click_batch.call_args_list] == [((430, 1730), 24), ((433, 1610), 24)]
    assert not pending.exists()
