"""Regression: the one-bag card below the countdown is not a seed tray."""
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PIL import Image, ImageDraw

import app
from farm import (FarmRunner, GardenPositionUnavailable, PanelRecognitionConflict,
                  VIRTUAL, STAR_BUNDLE)
from garden_control import GardenControl, GardenCoordinator, run_scheduled_with_recovery
from page_positions import PagePositions
from recognition_tools import inspect_page
from seedbar_calibration import verified_tray

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / 'tests/fixtures'
ASSETS = ROOT / 'assets'
HINT = (91, 1623, 765, 1802)


def sample(timer=True, tray=False):
    if tray:
        with Image.open(SAMPLES / 'first_seedbar.png') as image:
            shot = image.convert('RGB')
    else:
        shot = Image.new('RGB', VIRTUAL, '#202020')
        ImageDraw.Draw(shot).rectangle((222, 1642, 630, 1820), outline='white', width=2)
    if timer:
        with Image.open(SAMPLES / 'countdown_popup.png') as image:
            shot.paste(image.resize((220, 135), Image.Resampling.LANCZOS), (260, 920))
    return shot


@pytest.fixture
def runner(tmp_path):
    device = SimpleNamespace(device='test', screen_size=VIRTUAL, address='',
                             foreground_bundles=Mock(return_value={STAR_BUNDLE}))
    device.page_positions = lambda page: PagePositions(tmp_path, device.device, device.screen_size, page)
    r = FarmRunner(device, ASSETS/'farm', tmp_path, '蓝色听海铃', 60,
                   ASSETS/'farm/yellow.png', threading.Event(), Mock())
    r.vision.seedbar_positions = device.page_positions('farm_seedbar')
    r.vision.seedbar_positions.save(runtime_tray=HINT)
    r.garden_input, r.click, r.wait = Mock(), Mock(), Mock()
    r.popup_countdown_text = Mock(return_value='00:40:46')
    r.popup_text = Mock(side_effect=AssertionError('must use clock-local OCR'))
    r.is_reward_popup = Mock(return_value=False)
    r.transition_screenshot = Mock()
    return r


@pytest.mark.parametrize('key', ['tray', 'runtime_tray'])
def test_reject_single_card_even_when_edges_match(runner, key):
    v = runner.vision
    v.seedbar_positions.save(replace=True, **{key: HINT})
    card = sample()
    frame = v.bgr(card)
    assert verified_tray(frame, HINT) is not None
    assert v.saved_seedbar(frame) is None
    assert not v.seedbar_visible(card)
    assert v.seedbar_box(card) is None
    assert v.seedbar_offset(card) is None
    assert v.seed_position(card, v.load('yellow.png')) is None
    runner.transition_screenshot.return_value = card
    assert runner.read_plot_response(max_frames=1) == ('growing', card, None)
    assert runner._decision_trace['structure'][1]['remaining_seconds'] == 2446
    runner.popup_countdown_text.assert_called_once_with(card)
    runner.click.assert_not_called()
    runner.garden_input.assert_not_called()
    assert v.seedbar_positions.values == {key: list(HINT)}
    real = sample(timer=False, tray=True)
    assert v.seedbar_visible(real)
    assert v.seedbar_evidence['source'] == 'position_cache'


def test_empty_borders_cannot_recreate_runtime_cache(runner):
    v = runner.vision
    empty = Image.new('RGB', VIRTUAL)
    ImageDraw.Draw(empty).rectangle(HINT, outline='white', width=2)
    assert v._locate_seedbar(v.bgr(empty), full_box=True)[1]
    assert not v.seedbar_visible(empty)
    v.seedbar_positions.clear_runtime_tray()
    v.remember_seedbar(empty)
    assert v.seedbar_positions.box('runtime_tray') is None


@pytest.mark.parametrize('both,text', [(False, ''), (False, '00:20:30 00:20:31'), (True, '00:40:46')])
def test_dual_signal_or_invalid_timer_never_becomes_empty(runner, both, text):
    shot = sample(tray=both)
    runner.transition_screenshot.return_value = shot
    runner.popup_countdown_text.return_value = text
    runner.pending_phase = '播种'
    with pytest.raises(PanelRecognitionConflict):
        runner.read_plot_response(max_frames=2)
    assert runner.popup_countdown_text.call_count == 2
    assert runner.confirmed_seedbar_response is None and runner.observed_maturity_at is None
    assert runner.pending_phase == '播种'
    detail = runner._decision_trace['structure'][1]
    assert detail['status'] == 'overlay_conflict' and detail['tray_confirmed'] is both
    with pytest.raises(PanelRecognitionConflict):
        runner.dismiss_garden_overlay()
    runner.garden_input.assert_not_called()
    runner.click.assert_not_called()


def test_bypass_cached_hit_and_check_clock_with_same_frame(runner):
    shot = sample()
    runner.transition_screenshot.return_value = shot
    with patch.object(runner.vision, 'saved_seedbar', return_value=HINT):
        assert runner.read_plot_response(max_frames=1) == ('growing', shot, None)
    detail = runner._decision_trace['structure'][1]
    assert detail['uncached_score'] < .72 and detail['tray_source'] == 'position_cache'
    runner.popup_countdown_text.assert_called_once_with(shot)
    runner.transition_screenshot.assert_called_once()


@pytest.mark.parametrize('second', ['00:40:45', '00:22:13', '', 'repeated-frame'])
def test_residual_timer_obscures_board_requires_two_consistent_captures(runner, second):
    shot = sample()
    clean = Image.new('RGB', VIRTUAL)
    runner.check_home_grid = Mock(side_effect=[GardenPositionUnavailable('blocked'), None])
    runner.garden_page = lambda im, **opts: ('garden' if im is clean else 'unknown', 0., None)
    runner.transition_screenshot.side_effect = [shot if second == 'repeated-frame' else shot.copy(), clean]
    runner.popup_countdown_text.side_effect = ['00:40:46', '00:40:45' if second == 'repeated-frame' else second]
    if second == '00:40:45':
        assert runner.locate_open_garden(shot, recover_basket=True) is clean
        runner.garden_input.assert_called_once_with((), 'shell', 'uitest', 'uiInput', 'keyEvent', 'Back')
        runner.check_home_grid.assert_called_with(clean)
    else:
        with pytest.raises(PanelRecognitionConflict):
            runner.locate_open_garden(shot, recover_basket=True)
        runner.garden_input.assert_not_called()
    runner.click.assert_not_called()


@pytest.mark.parametrize('page', ['自动判断', '倒计时面板', '作物栏'])
def test_preview_exposes_conflict_and_never_changes_cache(runner, page):
    saved = runner.vision.seedbar_positions.path
    before = saved.read_bytes()
    for real in (True, False):
        report = inspect_page(runner.device, sample(tray=real), ASSETS, runner.data, page)
        assert [c.key for c in report.checks] == ['countdown_clock', 'seedbar']
        assert '识别冲突' in report.checks[-1].detail
        if real:
            assert report.target == 'seedbar'
        else:
            assert '已排除' in report.checks[-1].detail
    assert before == saved.read_bytes()


def test_clear_cache_preserves_other_fields_and_scopes(runner, tmp_path):
    positions = runner.vision.seedbar_positions
    second = runner.device.page_positions('farm_seedbar')
    second.save(tray=HINT, another=(4, 6))
    others = [PagePositions(tmp_path, device, size, 'farm_seedbar')
              for device, size in [('other', VIRTUAL), ('test', (1316, 2832))]]
    for store in others:
        store.save(runtime_tray=HINT)
    assert positions.clear_runtime_tray() is True
    assert not positions.clear_runtime_tray()
    assert json.loads(positions.path.read_bytes()) == {'tray': list(HINT), 'another': [4, 6]}
    assert all(json.loads(store.path.read_bytes())['runtime_tray'] == list(HINT) for store in others)
    positions.path.write_bytes(b'broken')
    with pytest.raises(ValueError):
        positions.clear_runtime_tray()
    assert positions.path.read_bytes() == b'broken'


def test_ui_clear_requires_idle_and_confirmation(runner, monkeypatch):
    monkeypatch.setattr(app, 'DATA', runner.data)
    controller = app.App.__new__(app.App)
    controller.running = True
    controller.garden_control = None
    controller.launch, controller.events, controller.stop = Mock(), Mock(), threading.Event()
    runner.device.connect = Mock()
    runner.device.screenshot = Mock()
    with patch('app.messagebox.showinfo'), patch('app.messagebox.askyesno', side_effect=[False, True]):
        controller.clear_runtime_tray()
        controller.running = False
        controller.clear_runtime_tray()
        controller.launch.assert_not_called()
        controller.clear_runtime_tray()
        controller.launch.assert_called_once()
        controller.launch.call_args.args[0](runner.device)
        assert runner.device.page_positions('farm_seedbar').box('runtime_tray') is None
        assert '已清除' in controller.events.put.call_args.args[0][1][1]


def test_unresolved_conflict_does_not_restart_or_retry_old_batch(runner):
    control = GardenControl(runner.stop)
    control.start_farm({'auto_recover': True})
    error = PanelRecognitionConflict('双面板')
    worker = GardenCoordinator(runner.device, control, Mock(), Mock(), Mock())
    worker.restore_garden = Mock()
    with patch('garden_control.time.monotonic', return_value=100):
        worker.defer_recovery('种植', error)
    assert worker.retries['种植'][1] is error
    with patch('garden_control.time.monotonic', return_value=2000):
        assert worker.retry_ready('种植', control.farm_enabled)
    worker.restore_garden.assert_not_called()
    with patch('garden_control.run_scheduled_cycle', side_effect=error):
        assert run_scheduled_with_recovery(runner, True) == (0, 0)
    assert runner.batch_retry_seconds > 0
