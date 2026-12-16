import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

import farm
from farm_board import BoardLayout
from garden_control import GardenControl, GardenCoordinator
from page_positions import PagePositions
from wol_notifications import WolGardenAlerts


@pytest.fixture
def runner(tmp_path):
    size = (1260, 2844)
    device = SimpleNamespace(device='phone', screen_size=size, verified_fingerprint='a'*64,
                             foreground_bundles=Mock(return_value={farm.STAR_BUNDLE}))
    assets = Path(__file__).resolve().parents[1] / 'assets' / 'farm'
    result = farm.FarmRunner(device, assets, tmp_path, '作物', 60, assets/'yellow.png', Event(), Mock())
    result.vision.grid = [(r, c) for r in range(6) for c in range(4)]
    return result


@pytest.mark.parametrize('case', ['read_only', 'pending', 'moved', 'covered', 'background'])
def test_first_plot_reuses_aligned_frame_only_for_a_clear_read(runner, monkeypatch, case):
    before, fresh = (Image.new('RGB', runner.device.screen_size) for _ in range(2))
    layout = BoardLayout(530, 1052, 90, 43)
    cell = runner.vision.grid[9]
    runner.vision.grid = [cell]
    point = layout.point(*cell)
    runner.phase = 'inspect'
    runner.probe_reference = (before, (point,))
    runner.vision.board_layout = Mock(side_effect=lambda im, **_: layout if im is before else
                                      (_ for _ in ()).throw(farm.GardenPositionUnavailable('no fit')))
    runner.vision.bgr = Mock()
    runner.vision.clear_garden_frame = Mock(return_value=True)
    runner.garden_page = Mock(return_value=('garden', .99, (0, 0)))
    runner.is_reward_popup = Mock(return_value=False)
    runner.device.foreground_bundles.return_value = {'another.app'} if case == 'background' else {farm.STAR_BUNDLE}
    if case == 'pending':
        (runner.data / 'farm_pending.json').write_text('{}', encoding='utf-8')

    def capture():
        runner.last_image = fresh
        return fresh

    runner.transition_screenshot = Mock(side_effect=capture)
    monkeypatch.setattr(farm, 'board_surface_shift', lambda *a: (100, 0) if case == 'moved' else (0, 0))
    monkeypatch.setattr(farm, 'probe_tile_supported', lambda *a: case != 'covered')
    full_fit = Mock(return_value=False)
    monkeypatch.setattr(farm, 'verify_open_layout', full_fit)
    if case == 'read_only':
        assert runner.checked_probe_point([point], 0) == point
        runner.transition_screenshot.assert_called_once()
        full_fit.assert_not_called()
    else:
        with pytest.raises(farm.ProbeLandingUnconfirmed):
            runner.checked_probe_point([point], 0)


@pytest.mark.parametrize('case', ['same', 'minor_shift', 'cold_start', 'changed_outfit',
                                  'wrong_front', 'moved', 'locked', 'other_page', 'pending', 'no_identity'])
def test_stationary_layout_reuses_count_with_current_evidence(runner, monkeypatch, case):
    import numpy as np
    image = Image.new('RGB', runner.device.screen_size)
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    layout = BoardLayout(515, 1052, 85, 43)
    proof = list(runner.vision.grid)
    runner.read_daily_grid = Mock(return_value=(list(map(list, proof)), False))
    runner.is_reward_popup = Mock(return_value=False)
    runner.vision.clear_garden_frame = Mock(return_value=case != 'other_page')
    runner.vision.outfit_positions = Mock(return_value=SimpleNamespace(values={
        'farm_runtime_layout': ['signature', [layout.x, layout.y, layout.dx, layout.dy]],
        'farm_surface_samples': []}))
    runner.vision.detect_grid = Mock(return_value=(proof[:16], proof[16:-1] if case == 'locked' else proof[16:]))
    monkeypatch.setattr(farm, 'matches_outfit', lambda *args: case != 'changed_outfit')
    def shift(*args, wide_vertical=False):
        if case in ('cold_start', 'changed_outfit', 'wrong_front'):
            return (0, -89) if wide_vertical else None
        return {'moved': (24, 0), 'minor_shift': (10, 0)}.get(case, (0, 0))
    monkeypatch.setattr(farm, 'match_surface_samples', shift)
    monkeypatch.setattr(farm, 'front_edges_match', lambda *args: case != 'wrong_front')
    monkeypatch.setattr(farm, 'soil_support', lambda *args: 22)
    if case == 'pending':
        (runner.data / 'farm_pending.json').write_text('{}', encoding='utf-8')
    if case == 'no_identity':
        runner.device.verified_fingerprint = None
    assert runner.reuse_stationary_full_grid(image, frame) is (
        case in ('same', 'minor_shift', 'cold_start', 'pending'))
    if case == 'cold_start':
        assert runner.vision.verified_garden_frame[1] == layout.translated(0, -89)


@pytest.mark.parametrize('case', ['stable', 'first_tile_blocked', 'rimless', 'moved', 'ambiguous',
                                  'other_phone', 'other_page', 'reward', 'slow', 'stale'])
def test_local_probe_does_not_require_recount(runner, monkeypatch, case):
    before, fresh = (Image.new('RGB', runner.device.screen_size) for _ in range(2))
    layout = BoardLayout(530, 1052, 90, 43)
    grid = tuple((r, c) for r in range(6) for c in range(4))
    runner.vision.grid = list(grid)
    runner.vision.positions = object()
    scope = (runner.device.device, runner.daily_grid_identity(), runner.vision.positions)
    runner._batch_probe_reference = (before, layout, grid, scope)
    runner._probe_capture = (fresh, 2 if case == 'stale' else 8, *scope)
    runner.last_image = fresh
    runner.vision.bgr = Mock()
    runner.vision.clear_garden_frame = Mock(return_value=True)
    runner.vision.detect_grid = Mock(side_effect=AssertionError('no recount'))
    runner.reuse_stationary_full_grid = Mock(return_value=False)
    runner.clipped_cache_batch_target = Mock(return_value=None)
    runner.vision.board_layout = Mock(side_effect=AssertionError('no fit'))
    runner.vision.rimless_candidate = Mock(return_value=layout if case == 'rimless' else None)
    runner.transition_screenshot = Mock(side_effect=AssertionError('no extra capture'))
    runner.garden_page = Mock(return_value=('space' if case == 'other_page' else 'garden', .99, (0, 0)))
    runner.is_reward_popup = Mock(return_value=case == 'reward')
    runner.slow_mode_enabled = Mock(return_value=case == 'slow')
    if case == 'other_phone':
        runner.device.verified_fingerprint = 'b'*64
    monkeypatch.setattr(farm.time, 'monotonic', lambda: 10)
    monkeypatch.setattr(farm, 'board_surface_shift', Mock(return_value=
                        {'moved': (160, 0), 'ambiguous': None, 'rimless': None}.get(case, (0, 0))))
    monkeypatch.setattr(farm, 'board_scenery_shift', Mock(return_value=None))
    monkeypatch.setattr(runner, 'clipped_local_batch_target', Mock(return_value=None))
    soil = Mock(side_effect=[False, True] if case == 'first_tile_blocked' else [True])
    monkeypatch.setattr(farm, 'probe_tile_supported', soil)
    chosen = runner.quick_batch_target(fresh, 24)
    if case in ('stable', 'first_tile_blocked', 'rimless'):
        assert chosen[1] == layout
        assert soil.call_count == (2 if case == 'first_tile_blocked' else 1)
    else:
        assert chosen is None


@pytest.mark.parametrize('case', ['local_agreement', 'other_pitch', 'different_plot', 'covered'])
def test_clipped_post_batch_checks_only_agreeing_current_plot(runner, monkeypatch, case):
    import numpy as np
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    reference = BoardLayout(525, 1050, 90, 42)
    base = reference.translated(-115, 0)
    other = (BoardLayout(410, 1050, 106, 50) if case == 'other_pitch'
             else base.translated(0, 42 if case == 'different_plot' else 2))
    monkeypatch.setattr(farm, 'clipped_corner_candidates',
                        lambda _, **kw: ('left', [base, base.translated(4, -3), other]))
    monkeypatch.setattr(farm, 'probe_tile_supported', lambda *a, **kw: case != 'covered')
    chosen = runner.clipped_local_batch_target(frame, reference, runner.vision.grid)
    if case == 'local_agreement':
        assert chosen is not None
        cell, layout = chosen
        assert 0 < cell[0] < 5 and 0 < cell[1] < 3
        assert layout.x < reference.x - 100
    else:
        assert chosen is None


@pytest.mark.parametrize('case', ['shifted', 'outfit_changed', 'direction_disagrees', 'weak_soil'])
def test_clipped_surface_translation_needs_independent_current_evidence(runner, monkeypatch, case):
    import numpy as np
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    layout = BoardLayout(505, 1134, 87, 44)
    moved = layout.translated(-80, -89)
    runner.vision.outfit_positions = Mock(return_value=SimpleNamespace(values={
        'farm_runtime_layout': ['signature', [layout.x, layout.y, layout.dx, layout.dy]],
        'farm_surface_samples': []}))
    monkeypatch.setattr(farm, 'match_surface_samples', lambda *a, **kw: (-80, -89))
    monkeypatch.setattr(farm, 'matches_outfit', lambda *a: case != 'outfit_changed')
    monkeypatch.setattr(farm, 'clipped_corner_candidates',
                        lambda _: ('right' if case == 'direction_disagrees' else 'left',
                                   [moved, moved.translated(2, 0), moved.translated(-2, 0)]))
    monkeypatch.setattr(farm, 'soil_support', lambda *a: 20 if case == 'weak_soil' else 23)
    monkeypatch.setattr(farm, 'probe_tile_supported', lambda *a, **kw: True)
    result = runner.clipped_cache_batch_target(frame, layout, runner.vision.grid)
    if case == 'shifted':
        assert result is not None and result[1] == moved
    else:
        assert result is None


@pytest.mark.parametrize('batch,state', [('收获', 'empty'), ('播种', 'growing')])
def test_receipt_survives_fast_probe_miss(runner, batch, state):
    runner._full_batch_receipt = 24
    runner.pending_phase = batch
    runner.quick_batch_target = Mock(return_value=None)
    response = object()
    runner.inspect_batch_samples = Mock(return_value=(state, response, None))
    assert runner.verify_dispatched_batch('screen', batch, 24, 24) is response
    runner.inspect_batch_samples.assert_called_once_with('screen', batch, sample_limit=1)
    runner.inspect_batch_samples.reset_mock()
    assert runner.inspect_batch('screen', batch) is response
    runner.inspect_batch_samples.assert_called_once_with('screen', batch)


@pytest.mark.parametrize('batch,state', [('收获', 'empty'), ('播种', 'growing')])
def test_one_game_response_is_reused_after_complete_receipt(runner, batch, state):
    layout = BoardLayout(530, 1052, 90, 43)
    shot, response = object(), object()
    runner._full_batch_receipt = 24
    runner.pending_phase = batch
    runner._batch_probe_reference = (None, layout, (), None)
    runner.quick_batch_target = Mock(return_value=((2, 2), layout))
    runner.click = Mock()
    runner.wait = Mock()
    runner.read_plot_response = Mock(return_value=(state, response, None))
    runner.inspect_batch = Mock()
    assert runner.verify_dispatched_batch(shot, batch, 24, 24) is response
    runner.click.assert_called_once_with(layout.point(2, 2))
    runner.read_plot_response.assert_called_once()
    runner.inspect_batch.assert_not_called()
    assert runner.pending_phase == batch
    assert runner._full_batch_receipt is None


@pytest.mark.parametrize('receipt,sent', [(None, 24), (24, 23), (23, 24)])
def test_incomplete_or_missing_device_receipt_keeps_full_verification(runner, receipt, sent):
    runner.pending_phase = '收获'
    runner._full_batch_receipt = receipt
    runner.quick_batch_target = Mock()
    runner.inspect_batch = Mock(return_value='normal')
    assert runner.verify_dispatched_batch('image', '收获', 24, sent) == 'normal'
    runner.quick_batch_target.assert_not_called()
    runner.inspect_batch.assert_called_once_with('image', '收获')


@pytest.mark.parametrize('same_device', [True, False])
def test_full_receipt_can_prove_recenter_before_slow_grid_work(runner, same_device):
    before, image, relocated, response = (Image.new('RGB', runner.device.screen_size) for _ in range(4))
    layout = BoardLayout(530,1052,90,43)
    runner.last_image = image
    runner._full_batch_receipt = 24
    runner.pending_phase = '播种'
    scope = ('phone', runner.daily_grid_identity(), runner.vision.positions)
    runner.device.device = 'phone' if same_device else 'other'
    grid = tuple(runner.vision.grid)
    runner._probe_capture = (image, 0, *scope)
    runner._batch_probe_reference = (before, layout, grid, scope)
    runner.quick_batch_target = Mock(return_value=None)
    runner.recenter_pending_batch = Mock(return_value=relocated)
    runner.inspect_batch = Mock(return_value=response)
    assert runner.verify_dispatched_batch(image,'播种',24,24) is response
    if same_device:
        runner.recenter_pending_batch.assert_called_once_with(image,grid,required_phase='播种')
        runner.inspect_batch.assert_called_once_with(relocated,'播种',receipt_confirmed=True)
    else:
        runner.recenter_pending_batch.assert_not_called()
        runner.inspect_batch.assert_called_once_with(image,'播种',receipt_confirmed=True)
    assert runner.pending_phase == '播种'


def test_pending_landing_failure_is_restartable_but_calibration_is_not(runner):
    runner.pending_phase = '收获'
    runner.mark_pending('收获')
    runner.inspect_batch_samples = Mock(side_effect=farm.ProbeLandingUnconfirmed([]))
    with pytest.raises(farm.PostBatchGardenUnavailable) as caught:
        runner.inspect_batch('image', '收获')
    assert not GardenCoordinator.waiting_for_calibration(caught.value)
    assert GardenCoordinator.waiting_for_calibration(farm.GardenCalibrationRequired('新布局'))
    assert (runner.data / 'farm_pending.json').exists()


@pytest.mark.parametrize('unchanged,expected', [(True, 0), (False, 1)])
def test_current_exact_pose_reuses_full_daily_count(runner, unchanged, expected):
    fresh = Image.new('RGB', runner.device.screen_size)
    grid = list(runner.vision.grid)
    runner.vision.remember_verified_frame(fresh, BoardLayout(530, 1052, 90, 43),
                                          from_outfit_profile=True, unchanged_pose=unchanged)
    runner.read_daily_grid = Mock(return_value=([list(p) for p in grid], False))
    runner.vision.detect_grid = Mock(return_value=grid)
    assert runner.detect_daily_grid(fresh) is fresh
    assert runner.vision.grid == grid
    assert runner.vision.detect_grid.call_count == expected


def test_old_sow_timer_schedules_without_second_probe_or_replay(runner):
    runner.seed_template = object()
    runner.mark_pending('播种')
    shot, response = object(), object()
    runner.prepare_garden = Mock(return_value=shot)
    runner.detect_daily_grid = Mock(return_value=shot)
    runner.device_seed_path = Mock(return_value=None)
    def read_timer(image):
        runner.observed_maturity_at = farm.time.time() + 240
        return (2, 1), ('growing', response, None)
    runner.pending_sow_probe = Mock(side_effect=read_timer)
    runner.inspect_batch = Mock()
    runner.close_overlay = Mock()
    runner.click_batch = Mock()
    assert runner._run_cycle() == (0, 0)
    runner.pending_sow_probe.assert_called_once_with(shot)
    runner.close_overlay.assert_called_once_with(response, force=True)
    runner.inspect_batch.assert_not_called()
    runner.click_batch.assert_not_called()
    assert (runner.data / 'farm_pending.json').exists()


def test_pending_sow_timer_taps_one_current_point_and_reads_game(runner):
    shot, response = object(), object()
    runner.vision.verified_garden_frame = (shot, BoardLayout(530, 1052, 90, 43))
    runner.cached_probe_point = Mock(return_value=(430, 1300))
    runner.click = Mock()
    runner.wait = Mock()
    runner.observed_maturity_at = farm.time.time() + 240
    runner.read_plot_response = Mock(return_value=('growing', response, None))
    assert runner.pending_sow_probe(shot)[1] == ('growing', response, None)
    runner.click.assert_called_once_with((430, 1300))
    runner.read_plot_response.assert_called_once()


@pytest.mark.parametrize('error', [
    farm.GardenCalibrationRequired('未定位'),
    farm.FarmBatchConflict('结果不一致'),
    farm.GardenReturnRequired('未确认回园'),
])
def test_unattended_recheck_keeps_enabled_and_does_not_restart(error, monkeypatch):
    control = GardenControl(Event())
    control.start_farm({'auto_recover': True})
    coordinator = GardenCoordinator(SimpleNamespace(), control, Mock(), Mock(), Mock())
    coordinator.defer_wireless_error = Mock(return_value=False)
    coordinator.restore_garden = Mock()
    tick = [100.0]
    monkeypatch.setattr(farm.time, 'monotonic', lambda: tick[0])
    coordinator.defer_recovery('种植', error)
    when, _ = coordinator.retries['种植']
    assert control.farm_enabled.is_set()
    assert 100 < when < float('inf')
    assert not coordinator.retry_ready('种植', control.farm_enabled)
    tick[0] = when
    assert coordinator.retry_ready('种植', control.farm_enabled)
    coordinator.restore_garden.assert_not_called()


@pytest.mark.parametrize('order_due,closes_directly', [(None, False), (100, False), (1000, True)])
def test_terminal_countdown_does_not_recheck_plots(runner, monkeypatch, order_due, closes_directly):
    control = GardenControl(Event())
    control.start_farm({'close_star_after_planting': True})
    runner.device.command = Mock()
    worker = GardenCoordinator(runner.device, control, Mock(), Mock(), Mock(), make_orders=Mock())
    worker.generation = control.farm_generation
    worker.farm = runner
    worker.farm_due = 900
    worker.orders = SimpleNamespace(due=order_due)
    worker.service_orders = Mock()
    runner.last_image = runner.confirmed_countdown_frame = object()
    runner.last_capture_started = 98
    runner.defer_countdown_cleanup = True
    image = runner.last_image
    runner.close_overlay = Mock()
    monkeypatch.setattr(farm.time, 'monotonic', lambda: 100)
    runner.finish_countdown(image)
    runner.close_overlay.assert_not_called()
    worker.finish_farm_cycle()
    assert runner.deferred_countdown_frame is None
    if closes_directly:
        runner.close_overlay.assert_not_called()
        worker.service_orders.assert_not_called()
        runner.device.command.assert_called_once_with('shell', 'aa', 'force-stop', farm.STAR_BUNDLE)
    else:
        runner.close_overlay.assert_called_once_with(image, force=True, page_only=True)
        worker.service_orders.assert_called_once_with(image, 98)
        runner.device.command.assert_not_called()


def test_terminal_overlay_uses_page_only_without_grid(runner):
    response = runner.confirmed_countdown_frame = object()
    runner.vision.overlay_scores = Mock(return_value=(.4, .1))
    runner.vision.countdown_popup_score = Mock(return_value=.96)
    runner.vision.board_position = Mock()
    runner.dismiss_garden_overlay = Mock(return_value='clean garden')
    assert runner.close_overlay(response, force=True, page_only=True) == 'clean garden'
    runner.dismiss_garden_overlay.assert_called_once_with(page_only=True)
    runner.vision.board_position.assert_not_called()


def test_runtime_layout_reloads_without_replacing_manual_and_rejects_changed_frame(runner, monkeypatch):
    current = object()
    size = (1260, 2844)
    vision = runner.vision
    layout = BoardLayout(515, 1050, 90, 43)
    manual = [{'appearance': ['different'], 'board': [530, 1052, 90, 43]}]
    store = PagePositions(runner.data, 'udid:' + 'a'*64, size, 'farm_outfits')
    store.save(farm_outfit_profiles=manual)
    vision.outfit_positions_provider = lambda: store
    vision.remember_verified_frame(current, layout)
    vision.is_garden_frame = Mock(return_value=True)
    monkeypatch.setattr(farm, 'outfit_view', lambda frame: frame)
    monkeypatch.setattr(farm, 'outfit_signature', lambda view: [view])
    monkeypatch.setattr(farm, 'matches_outfit', lambda view, saved: saved == [view])
    monkeypatch.setattr(farm.cv2, 'cvtColor', lambda frame, _: frame)
    monkeypatch.setattr(farm, 'surface_samples', lambda *_: [[100, 200, 0, 'test']])
    verify = Mock(return_value=True)
    monkeypatch.setattr(farm, 'verify_open_layout', verify)
    assert vision.save_runtime_layout(current, 'current')
    assert not vision.save_runtime_layout(current, 'current')
    vision.outfit_positions_provider = lambda: PagePositions(runner.data, 'udid:' + 'a'*64, size, 'farm_outfits')
    assert vision.outfit_positions().values['farm_outfit_profiles'] == manual
    assert vision.confirmed_outfit_layout('current') == layout
    assert vision._runtime_outfit_pose
    assert vision.confirmed_outfit_layout('changed') is None
    verify.return_value = False
    assert vision.confirmed_outfit_layout('current') is None
    verify.return_value = True
    vision.outfit_positions_provider = lambda: PagePositions(runner.data, 'udid:' + 'b'*64, size, 'farm_outfits')
    assert vision.confirmed_outfit_layout('current') is None


@pytest.mark.parametrize('state', ['growing', 'mature'])
def test_early_countdown_uses_one_receipt_without_sending_batch(runner, state):
    image, response = object(), object()
    layout = BoardLayout(515, 1050, 90, 43)
    runner._fast_timer_expected = True
    runner.prepare_garden = Mock(return_value=image)
    runner._prepared_foreground_frame = image
    runner.vision.remember_verified_frame(image, layout, from_outfit_profile=True, unchanged_pose=True)
    runner.cached_probe_point = Mock(return_value=layout.point(2, 1))
    runner.click = Mock()
    runner.wait = Mock()
    runner.read_plot_response = Mock(return_value=(state, response, None))
    runner.finish_countdown = Mock()
    runner.click_batch = Mock()
    if state == 'growing':
        runner.detect_daily_grid = Mock(side_effect=AssertionError('must not recount'))
        assert runner._run_cycle() == (0, 0)
        runner.finish_countdown.assert_called_once_with(response)
    else:
        assert runner.try_cached_countdown(image) is False
        runner.finish_countdown.assert_not_called()
    runner.click.assert_called_once_with(layout.point(2, 1))
    runner.read_plot_response.assert_called_once_with(max_frames=1)
    runner.click_batch.assert_not_called()


@pytest.mark.parametrize('notify_fails', [False, True])
def test_real_wol_family_cannot_abort_pending_recheck(tmp_path, notify_fails):
    control = GardenControl(Event())
    control.start_farm({'auto_recover': True})
    alerts = WolGardenAlerts(tmp_path, Mock())
    alerts._wake = Mock(side_effect=OSError('notification offline') if notify_fails else None)
    coordinator = GardenCoordinator(SimpleNamespace(address=''), control, Mock(), Mock(), Mock(), alerts)
    coordinator.defer_wireless_error = Mock(return_value=False)
    failure = farm.GardenCalibrationRequired('请校准')
    coordinator.defer_recovery('种植', failure)
    assert control.farm_enabled.is_set()
    assert coordinator.retries['种植'][1] is failure
    assert alerts.fault.kind == 'planting_blocked'
    assert '自动复查' in alerts.fault.body
    if notify_fails:
        assert any('复查不受影响' in args[0] for args, _ in coordinator.log.call_args_list)


@pytest.mark.parametrize('case', ['all_evidence', 'explicit_locked', 'missing_shoulder', 'missing_interior'])
def test_runtime_exact_pose_only_promotes_tiles_with_present_frame_evidence(runner, monkeypatch, case):
    image = object()
    layout = BoardLayout(518, 1058, 90, 42)
    runner.vision.remember_verified_frame(image, layout, from_outfit_profile=True,
                                          unchanged_pose=True, from_runtime_cache=True)
    grid = list(runner.vision.grid)
    old = [list(p) for p in grid]
    unclear = grid[:6]
    runner.vision.bgr = Mock()
    runner.vision.detect_grid = Mock(return_value=(grid[6:], unclear if case != 'explicit_locked' else unclear[1:]))
    runner.vision.exposed_plot_shoulders = Mock(return_value=set(unclear if case != 'missing_shoulder' else unclear[1:]))
    monkeypatch.setattr(farm, 'soil_pixels', Mock(return_value=object()))
    monkeypatch.setattr(farm, 'probe_tile_supported', Mock(return_value=case != 'missing_interior'))
    if case == 'all_evidence':
        runner.read_daily_grid = Mock(return_value=(old, False))
        runner.screenshot = Mock(side_effect=AssertionError('no extra screenshot'))
        assert runner.detect_daily_grid(image) is image
        runner.vision.detect_grid.assert_called_once()
        assert runner.vision.grid == grid
    else:
        assert runner.check_runtime_grid_once(image, old) is None


@pytest.mark.parametrize('case', ['partly_hidden', 'known_locked'])
def test_paired_garden_reuses_full_count_with_no_locked_contradiction(runner, case):
    image = object()
    layout = BoardLayout(514, 1140, 90, 42)
    grid = list(runner.vision.grid)
    old = [list(p) for p in grid]
    unclear = grid[15:]
    runner.vision.remember_verified_frame(image, layout)
    runner.read_daily_grid = Mock(return_value=(old, False))
    runner.vision.detect_grid = Mock(return_value=(grid[:15], unclear if case == 'partly_hidden' else unclear[:-1]))
    runner.screenshot = Mock(side_effect=AssertionError('unexpected capture'))
    if case == 'partly_hidden':
        assert runner.reuse_paired_grid(image, object())
        assert runner.detect_daily_grid(image) is image
        assert runner.vision.grid == grid
        runner.vision.detect_grid.assert_called_once()
    else:
        assert not runner.reuse_paired_grid(image, object())
        assert getattr(runner, '_paired_full_grid', None) is None


@pytest.mark.parametrize('case', ['agrees', 'disagrees', 'wrong_pose', 'blocked'])
def test_consensus_checks_only_current_safe_point_without_full_recount(monkeypatch, case):
    anchor = BoardLayout(514, 1140, 90, 42)
    first = anchor.translated(35, 14) if case == 'wrong_pose' else anchor
    other = first.translated(10 if case == 'disagrees' else 2, 2)
    monkeypatch.setattr(farm, 'fit_open_board', lambda _: [(first, False), (other, False)])
    monkeypatch.setattr(farm, 'verify_open_layout', Mock(return_value=True))
    monkeypatch.setattr(farm, 'soil_pixels', Mock(return_value=object()))
    monkeypatch.setattr(farm, 'probe_tile_supported', Mock(return_value=case != 'blocked'))
    result = farm.FarmRunner.current_plot_consensus(object(), anchor, (2, 1))
    assert result == (anchor.point(2, 1) if case == 'agrees' else None)


@pytest.mark.parametrize('attempts,seconds', [(0, 8), (2, 8), (3, 300)])
def test_failed_initial_probe_schedules_short_retry_then_backs_off(monkeypatch, attempts, seconds):
    control = GardenControl(Event())
    control.start_farm({'auto_recover': True})
    worker = GardenCoordinator(SimpleNamespace(address=''), control, Mock(), Mock(), Mock())
    worker.defer_wireless_error = Mock(return_value=False)
    worker.recovery_attempts['种植'] = attempts
    monkeypatch.setattr(farm.time, 'monotonic', lambda: 10)
    error = farm.ProbeLandingUnconfirmed([])
    worker.defer_recovery('种植', error)
    assert worker.retries['种植'] == (10 + seconds, error)
    assert control.farm_enabled.is_set()


@pytest.mark.parametrize('case', ['compatible', 'moved', 'no_soil', 'covered', 'both_ambiguous'])
def test_later_unique_rimless_frame_is_corroborated_by_earlier_ambiguous_frame(runner, monkeypatch, case):
    v = runner.vision
    first, fresh = (Image.new('RGB', (1260, 2844)) for _ in range(2))
    fresh_fit = BoardLayout(515, 1140, 90, 42)
    older_fit = fresh_fit.translated(42 if case == 'moved' else 2, 0)
    v.bgr = Mock(side_effect=lambda image: image)
    v.clear_garden_frame = Mock(return_value=case != 'covered')
    v.rimless_candidate = Mock(side_effect=[None, None if case == 'both_ambiguous' else fresh_fit])
    monkeypatch.setattr(farm, 'outfit_view', lambda image: image)
    monkeypatch.setattr(farm, 'outfit_signature', lambda image: ['outfit'])
    monkeypatch.setattr(farm, 'matches_outfit', lambda *_: True)
    monkeypatch.setattr(farm, 'fit_open_board', lambda _: [(older_fit, False)])
    monkeypatch.setattr(farm, 'verify_open_layout', lambda frame, *_a, **_k: frame is fresh or case != 'no_soil')
    assert v.confirm_rimless_pair(first, fresh) == (case == 'compatible')
    if case == 'compatible':
        assert v.verified_garden_frame == (fresh, fresh_fit)
    else:
        assert v.verified_garden_frame is None


@pytest.mark.parametrize('guard', ['valid', 'missing_receipt', 'different_cell', 'early', 'different_device'])
def test_mature_resume_requires_matching_game_evidence(runner, monkeypatch, guard):
    now = [1000]
    monkeypatch.setattr(farm.time, 'time', lambda: now[0])
    record = runner.mark_pending('播种')
    if guard != 'missing_receipt':
        record['receipt_count'] = 24
        runner.save_pending(record)
    shot, timer, basket = object(), object(), object()
    runner.pending_sow_probe = Mock(return_value=((2, 1), ('growing', timer, None)))
    runner.observed_maturity_at = 1300
    assert runner.resume_pending(shot, record) == ('waiting', timer, None)
    saved = json.loads((runner.data / 'farm_pending.json').read_text(encoding='utf8'))
    now[0] = 1200 if guard == 'early' else 1310
    first = ((3, 1) if guard == 'different_cell' else (2, 1), ('mature', basket, (430, 1730)))
    runner.pending_sow_probe.return_value = first
    runner.inspect_batch_samples = Mock(return_value=first[1])
    runner.confirmed_basket = Mock(return_value=True)
    if guard == 'different_device':
        runner.device.verified_fingerprint = 'b' * 64
        with pytest.raises(farm.FarmBatchConflict):
            runner.resume_pending(shot, saved)
        assert runner.pending_sow_probe.call_count == 1
        return
    assert runner.resume_pending(shot, saved) == first[1]
    if guard == 'valid':
        runner.inspect_batch_samples.assert_not_called()
    else:
        runner.inspect_batch_samples.assert_called_once_with(shot, first_probe=first)


def test_mixed_batch_retries_with_backoff_without_stopping(monkeypatch):
    control = GardenControl(Event())
    control.start_farm({'auto_recover': True})
    worker = GardenCoordinator(SimpleNamespace(), control, Mock(), Mock(), Mock())
    worker.defer_wireless_error = Mock(return_value=False)
    worker.restore_garden = Mock()
    now = [100]
    monkeypatch.setattr(farm.time, 'monotonic', lambda: now[0])
    for delay in (8, 60, 300, 300):
        worker.defer_recovery('种植', farm.FarmBatchConflict('状态混杂'))
        assert worker.retries['种植'][0] == now[0] + delay
        now[0] += delay
        assert worker.retry_ready('种植', control.farm_enabled)
        assert control.farm_enabled.is_set()
    worker.restore_garden.assert_not_called()

@pytest.mark.parametrize('prior', ['receipt', 'finished', 'unknown', 'partial', 'changed_size', 'not_all_empty', 'new_game_unconfirmed'])
def test_pending_sow_new_batch_uses_current_twenty_empty_cells(runner, prior):
    runner.vision.grid = [(r, c) for r in range(5) for c in range(4)]
    existing = runner.mark_pending('播种')
    if prior in {'receipt', 'changed_size', 'not_all_empty', 'new_game_unconfirmed'}:
        existing['receipt_count'] = 20
    if prior == 'partial':
        existing['receipt_count'] = 19
    if prior == 'finished':
        existing['dispatch_finished'] = True
    if prior == 'changed_size':
        existing['size'] = [1316, 2832]
    runner.save_pending(existing)
    path = runner.data / 'farm_pending.json'
    original = path.read_bytes()
    shot, seed_panel, verified = object(), object(), object()
    runner.prepare_garden = Mock(return_value=shot)
    runner.detect_daily_grid = Mock(return_value=shot)
    runner.pending_sow_probe = Mock(return_value=None)
    runner.inspect_batch_samples = Mock(return_value=('empty', shot, None))
    runner.confirm_empty_board_for_new_sow = Mock(return_value=seed_panel)
    if prior == 'not_all_empty':
        runner.confirm_empty_board_for_new_sow.side_effect = farm.FarmBatchConflict('not all empty')
    runner.crop_position = Mock(return_value=((100, 200), seed_panel))
    runner.confirm_seed = Mock(return_value=(100, 200))
    runner.verify_dispatched_batch = Mock(return_value=verified)
    runner.transition_screenshot = Mock(return_value=verified)
    runner.finish_countdown = Mock()

    def physically_send(position, count):
        pending = json.loads(path.read_text(encoding='utf-8'))
        assert 'receipt_count' not in pending and 'dispatch_finished' not in pending
        assert position == (100, 200) and count == 20
        return count

    runner.click_batch = Mock(side_effect=physically_send)
    if prior == 'new_game_unconfirmed':
        runner.verify_dispatched_batch.side_effect = farm.FarmBatchConflict('new game result unconfirmed')
        with pytest.raises(farm.FarmBatchConflict):
            runner._run_cycle()
        runner.click_batch.assert_called_once_with((100, 200), 20)
        pending = json.loads(path.read_text(encoding='utf-8'))
        assert pending['dispatch_finished'] is True
        assert 'receipt_count' not in pending
        runner.finish_countdown.assert_not_called()
        return

    if prior not in {'receipt', 'finished'}:
        with pytest.raises(farm.FarmBatchConflict):
            runner._run_cycle()
        assert path.read_bytes() == original
        runner.click_batch.assert_not_called()
        return

    assert runner._run_cycle() == (0, 20)
    runner.crop_position.assert_called_once_with(seed_panel)
    runner.confirm_seed.assert_called_once_with(seed_panel)
    runner.click_batch.assert_called_once_with((100, 200), 20)
    runner.verify_dispatched_batch.assert_called_once_with(verified, '播种', 20, 20)
    assert not path.exists()


@pytest.mark.parametrize('case', ['clear', 'one_uncertain', 'planted', 'probe_growing', 'same_frame', 'view_shift'])
def test_new_sow_uses_paired_current_geometry_and_probes_only_uncertain_cells(runner, case):
    cells = [(r, c) for r in range(5) for c in range(4)]
    runner.vision.grid = cells
    first, second, tray = object(), object(), object()
    final = first if case == 'same_frame' else second
    pose = BoardLayout(510, 1100, 90, 42)
    first_states = dict.fromkeys(cells, 'empty')
    fresh_states = dict(first_states)
    if case in {'one_uncertain', 'probe_growing'}:
        fresh_states.pop(cells[-1])
    if case == 'planted':
        first_states[cells[4]] = fresh_states[cells[4]] = 'plant'
    later_pose = pose.translated(20, 0) if case == 'view_shift' else pose

    def prepare(frame, *_args, **_kwargs):
        pts = [pose.point(*c) for c in cells]
        runner.probe_reference = (first if frame is tray else frame, tuple(pts))
        return pts

    runner.prepare_batch_probe = Mock(side_effect=prepare)
    runner.vision.board_layout = Mock(return_value=pose)
    runner.transition_screenshot = Mock(return_value=final)
    runner.recovery_empty_frame = Mock(side_effect=[(pose, first_states), (later_pose, fresh_states)])
    runner.probe_plot = Mock(return_value=('growing' if case == 'probe_growing' else 'empty', tray, None))

    if case in {'planted', 'probe_growing', 'same_frame', 'view_shift'}:
        with pytest.raises(farm.FarmBatchConflict):
            runner.confirm_empty_board_for_new_sow(tray, runner.daily_grid_identity())
        assert runner.probe_plot.call_count == (1 if case == 'probe_growing' else 0)
    else:
        assert runner.confirm_empty_board_for_new_sow(tray, runner.daily_grid_identity()) is tray
        assert runner.probe_plot.call_count == 1
        assert runner.probe_plot.call_args.args[1] == (19 if case == 'one_uncertain' else 10)
