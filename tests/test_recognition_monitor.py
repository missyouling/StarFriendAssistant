from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from farm import FarmRunner, STAR_BUNDLE, VIRTUAL
from farm_board import BoardLayout
from local_model_diagnostics import ModelTrace
import recognition_monitor as live
import monitor_window


ASSETS = Path(__file__).parents[1] / 'assets/farm'
SAMPLES = Path(__file__).parent / 'fixtures'


@pytest.fixture
def feed():
    session = live.Feed()
    session.start()
    try:
        yield session
    finally:
        session.close()


def fixture(name='first_seedbar.png'):
    with Image.open(SAMPLES/name) as source:
        return source.convert('RGB')


def test_capture_is_not_mutated_and_late_marks_are_dropped(feed):
    original = fixture()
    frame = feed.push(original, '自动种植')
    feed.add(original, 'ok', [live.Mark('box', (90, 1500, 700, 1750), live.GOOD)])
    rendered = live.render(feed.current, 426, 960)
    assert rendered.getpixel((45, 750)) == (57, 227, 154)
    original.putpixel((0, 0), (123, 45, 67))
    assert frame.image.getpixel((0, 0)) != (123, 45, 67)
    newer = original.copy()
    feed.push(newer, '检查')
    live.tap(original, (100, 1600))
    live.decision(original, dict(stage='structure', status='seedbar', box=(10, 400, 600, 700)))
    assert not feed.current.marks and not feed.current.details
    live.tap(newer, (100, 1600))
    assert len(feed.current.marks) == 1
    for n in range(100):
        feed.add(newer, f'event {n}')
    assert len(feed.timeline) == 36 and len(feed.current.details) == 6
    feed.close()
    live.capture(newer, 'idle', 1)
    assert not live.observing() and feed.current is None


def test_runner_shares_frame_and_cache_without_extra_capture_or_click(feed, tmp_path):
    shot = fixture()
    device = SimpleNamespace(screenshot=Mock(return_value=shot), click=Mock())
    runner = FarmRunner(device, ASSETS, tmp_path, '彩色向日葵', 10, ASSETS/'yellow.png', Event(), Mock())
    assert runner.screenshot() is shot
    assert runner.vision.seedbar_visible(shot)
    runner.record_decision('structure', shot, 'seedbar', **runner.vision.seedbar_evidence)
    assert feed.current.marks and feed.current.details
    layout = BoardLayout(475, 910, 91, 43)
    live.track_layout(shot, layout)
    for _ in range(2):
        runner.record_decision('structure', shot, 'grid', cells=[(0, 0), (1, 1)], source='board_cache')
    assert [m.coords for m in feed.current.marks if m.kind=='grid'] == [(475,910,91,43),(475,996,91,43)]
    assert feed.stats['cache'] == 1
    runner.record_decision('structure', shot, 'growing', remaining_seconds=2446, _monitor_ms=82)
    assert '00:40:46' in feed.current.details[-1] and '82 ms' in feed.current.details[-1]
    device.screenshot.assert_called_once_with('farm_current')
    device.click.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('status, fallback, received, saved, rescued',
                         [('accepted', True, 'box', 1, 1), ('accepted', False, 'box', 1, 0),
                          ('rejected', True, 'box', 0, 0), ('error', True, 'empty', 0, 0)])
def test_model_observes_exact_crop_even_if_disk_logging_is_off(feed, tmp_path, status, fallback,
                                                            received, saved, rescued):
    shot = fixture()
    feed.push(shot, '采集')
    buffer = BytesIO()
    shot.crop((0, 1000, 426, 1310)).save(buffer, 'PNG')
    png = buffer.getvalue()
    observer = live.model_observer(shot, 'seed_tray', fallback)
    with ModelTrace(tmp_path, False, Mock(), observer=observer) as trace:
        assert trace.options() == {'trace': trace}
        trace.start('seed_tray', png, (426,310))
        assert feed.model.png == png
        trace.response(png, received, None, (10,15,300,210) if received=='box' else None)
        feed.push(shot.copy(), '新帧')
        trace.decision(status, '已复核')
        trace.decision('accepted', '禁止重复统计')
    assert feed.stats['requests'] == feed.stats['responses'] == 1
    assert feed.stats['candidates'] == int(received == 'box')
    assert feed.stats['accepted'] == saved and feed.stats['rescued'] == rescued
    assert feed.model.frame == 1 and not feed.current.marks and feed.current.number == 2
    assert live.render_crop(feed.model, 426, 310).size == (426,310)
    assert not list(tmp_path.iterdir())


def test_observer_failure_never_changes_decision(feed, tmp_path):
    job = FarmRunner(object(), ASSETS, tmp_path, '彩色向日葵', 10, ASSETS/'yellow.png', Event(), Mock())
    shot = fixture()
    feed.push(shot, 'test')
    with patch.object(feed, 'add', side_effect=ValueError):
        job.record_decision('target', shot, 'found', point=(101, 820))
    assert job._decision_trace['target'][1]['status'] == 'found'


def test_analysis_and_comparison_are_distinct_from_live_stats(feed, tmp_path):
    shot = fixture()
    frame = feed.push(shot, '运行中')
    original = frame.image.tobytes()
    baseline, passed = live.baseline(frame, ASSETS, 'seed_tray')
    assert passed and baseline.marks and '图标行已定位' in baseline.details[-1]
    updates = []
    with patch('local_model_install.model_endpoint') as endpoint:
        with pytest.raises(ValueError, match='未安装'):
            live.compare(frame, ASSETS, tmp_path, 'seed_tray', Event(), Mock())
        endpoint.assert_not_called()
    def propose(img, *, trace, **kwargs):
        assert img.size == VIRTUAL
        trace.start('seed_tray', b'crop', (426,310))
        trace.response(b'crop', 'box', None, (46,162,380,250))
        return (91,1623,765,1802)
    with patch('local_model_install.installed', return_value=True), \
         patch('local_model_install.model_endpoint', return_value=nullcontext((2345,'private'))), \
         patch('seedbar_calibration.suggest_tray', side_effect=propose):
        live.compare(frame, ASSETS, tmp_path, 'seed_tray', Event(), lambda result, _: updates.append(result))
    assert updates[-1].status == 'compared' and '单帧结构通过' in updates[-1].reason
    assert not feed.model and not feed.stats and not feed.current.marks
    assert frame.image.tobytes() == original
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('change_app', [False, True])
def test_idle_snapshot_never_navigates_or_accepts_switched_app(tmp_path, change_app):
    device = Mock()
    device.foreground_bundles.side_effect = [{STAR_BUNDLE}, {'other'} if change_app else {STAR_BUNDLE}]
    device.screenshot.return_value = fixture()
    if change_app:
        with pytest.raises(ValueError, match='丢弃'):
            monitor_window.capture_once(device, tmp_path, Event())
    else:
        assert monitor_window.capture_once(device, tmp_path, Event()) is device.screenshot.return_value
    device.screenshot.assert_called_once()
    assert device.screenshot.call_args.kwargs['raw']
    assert 'timeout_for' in device.screenshot.call_args.kwargs
    device.click.assert_not_called()


def test_verified_model_fallback_is_bound_to_request_and_followup_frames(feed, tmp_path):
    """The real runner, real model crop + real tray checks, with only the local HTTP reply replaced."""
    import json
    from page_positions import PagePositions
    frames = [fixture(), fixture()]
    pos = PagePositions(tmp_path, 'phone', VIRTUAL, 'farm_seedbar')
    device = SimpleNamespace(device='phone', screen_size=VIRTUAL, address='',
                             screenshot=Mock(side_effect=frames),
                             page_positions=lambda key: pos if key == 'farm_seedbar' else None)
    runner = FarmRunner(device, ASSETS, tmp_path, '彩色向日葵', 10, ASSETS/'yellow.png', Event(), Mock(),
                        local_seedbar_model=True)
    first = runner.screenshot()
    transport = Mock()
    response = transport.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps({'choices': [{'message': {
        'content': '{"box":[107,521,898,810]}'}}]}).encode()
    with patch('farm.model_endpoint', return_value=nullcontext((8181,'dummy'))), \
         patch('seedbar_calibration.HTTPConnection', transport):
        assert runner.calibrate_seedbar(first, fallback=True) is frames[1]
    assert feed.model.status == 'accepted' and feed.model.frame == 1
    assert feed.current.number == 2 and feed.stats['rescued'] == feed.stats['accepted'] == 1
    assert feed.stats['cache'] == 0
    assert device.screenshot.call_count == 2 and feed.model.png
    assert not (tmp_path/'local_model_diagnostics').exists()
    assert any(m.color == live.GOOD for m in feed.current.marks)
    assert not any(m.color == live.PROPOSED for m in feed.current.marks)


def test_old_model_response_cannot_leak_after_reopen(feed):
    first = fixture()
    feed.push(first, 'A')
    pending = live.model_observer(first, 'garden_board', True)
    pending.start('garden_board', b'crop', (420,600))
    feed.close()
    other = live.Feed()
    other.start()
    try:
        other.push(first, 'B')
        pending.response(b'crop', 'box', None, (10, 10, 250, 300))
        pending.decision('accepted', 'old')
        assert not other.stats and other.model is None
    finally:
        other.close()
