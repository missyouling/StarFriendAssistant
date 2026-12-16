import base64
from contextlib import nullcontext
import io
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from farm import FarmRunner, GardenPositionUnavailable, VIRTUAL
from farm_board import BoardLayout
from local_model_diagnostics import ModelTrace
from seedbar_calibration import propose_box


def service(box):
    connection = Mock()
    response = connection.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps({
        'choices': [{'message': {'content': json.dumps({'box': box})}}]}).encode()
    return connection


def report(data):
    entry, = (data / 'local_model_diagnostics').iterdir()
    return entry, json.loads((entry / 'result.json').read_text(encoding='utf-8'))


def read_input(connection):
    body = json.loads(connection.return_value.request.call_args.args[2])
    url = body['messages'][0]['content'][0]['image_url']['url']
    return base64.b64decode(url.split(',', 1)[1])


def runner(data, enabled=True):
    job = object.__new__(FarmRunner)
    job.data = data
    job.stop = Event()
    job.log = Mock()
    job.device = SimpleNamespace()
    job.vision = Mock()
    job.settings_provider = lambda: {'local_model_diagnostics': enabled}
    job.local_model_diagnostics = False
    job.local_seedbar_model = True
    job.seedbar_model_attempted = False
    return job


@pytest.mark.parametrize('outcome', ['accepted', 'stale', 'geometry', 'empty', 'invalid', 'http_error'])
def test_tray_records_exact_model_crop_and_verification_without_credentials(tmp_path, outcome):
    image = Image.new('RGB', (900, 1960), '#977851')
    connection = service({'empty': [], 'invalid': [900, 0, 4, 100]}.get(outcome, [100, 200, 900, 700]))
    if outcome == 'http_error':
        connection.return_value.getresponse.return_value.status = 503
    job = runner(tmp_path)
    job.screenshot = Mock(return_value=image.resize((850, 1920)) if outcome == 'stale' else image.copy())
    job.vision.basket_position.return_value = None
    job.vision.countdown_popup_score.return_value = 0
    verified = None if outcome == 'geometry' else (100, 1400, 750, 1600)
    with (patch('seedbar_calibration.HTTPConnection', connection),
          patch('farm.model_endpoint', return_value=nullcontext((8199, 'private-test-secret'))),
          patch('farm.tray_has_icon_row', return_value=True),  # bgr() is a Mock, not a real frame here.
          patch('farm.verified_tray', return_value=verified), patch('farm.refine_tray', return_value=None)):
        actual = job.calibrate_seedbar(image)
    assert (actual is not None) == (outcome == 'accepted')
    entry, info = report(tmp_path)
    assert set(p.name for p in entry.iterdir()) == {'input.png', 'candidate.png', 'result.json'}
    assert (entry / 'input.png').read_bytes() == read_input(connection)
    assert info['input_size'] == [426, 310] and info['subject'] == 'seed_tray'
    assert 'private-test-secret' not in (entry / 'result.json').read_text(encoding='utf-8')
    with Image.open(entry / 'candidate.png') as marked:
        if outcome in ('accepted', 'stale', 'geometry'):
            assert info['box_0_1000'] == [100, 200, 900, 700]
            left, top, _, _ = info['box_input_pixels']
            assert marked.getpixel((left, top)) == (255, 156, 0)
    assert info['status'] == ('accepted' if outcome == 'accepted' else 'error' if outcome == 'http_error' else 'rejected')
    if outcome == 'stale':
        assert '新截图' in info['reason']
    if outcome == 'geometry':
        assert '当前画面' in info['reason']
    if outcome in ('empty', 'invalid'):
        assert info['model_response'] == outcome and info['box_input_pixels'] is None
    assert job.vision.seedbar_positions.save.called == (outcome == 'accepted')


@pytest.mark.parametrize('outcome', ['accepted', 'cancelled', 'stale', 'geometry', 'no_grid'])
def test_garden_decision_not_confused_with_user_preview_or_other_geometry(tmp_path, outcome):
    job = runner(tmp_path)
    image = Image.new('RGB', (1260, 2844), '#45423b')
    plots = [(0, 0)]
    layout = BoardLayout(510, 1024, 90, 42)
    job.vision.preview_layouts.return_value = ([(layout, plots)], outcome != 'geometry')
    if outcome == 'no_grid':
        job.vision.preview_layouts.return_value = ([], False)
    job.vision.is_garden_frame.return_value = True
    job.vision.detect_grid.return_value = plots
    job.screenshot = Mock(return_value=image.resize((630, 1422)) if outcome == 'stale' else image.copy())
    job.grid_preview = Mock(return_value=Image.new('RGB', VIRTUAL))
    job.save_detected_grid = Mock()
    connection = service([120, 90, 850, 950])
    def confirm(_choices):
        assert report(tmp_path)[1]['status'] == ('rejected' if outcome == 'geometry' else 'pending')
        return None if outcome == 'cancelled' else 0
    with (patch('seedbar_calibration.HTTPConnection', connection),
          patch('farm.model_endpoint', return_value=nullcontext((8199, 'private-test-secret'))),
          patch('farm.outfit_view'), patch('farm.outfit_signature'), patch('farm.matches_outfit', return_value=True),
          patch('farm.verify_open_layout', return_value=True)):
        if outcome in ('stale', 'no_grid'):
            with pytest.raises(GardenPositionUnavailable):
                job.calibrate_decorated_board(image, True, confirm)
        else:
            job.calibrate_decorated_board(image, True, confirm)
    entry, info = report(tmp_path)
    assert info['subject'] == 'garden_board'
    assert (entry / 'input.png').read_bytes() == read_input(connection)
    assert info['status'] == {'accepted': 'accepted', 'cancelled': 'cancelled',
                              'geometry': 'rejected', 'stale': 'rejected', 'no_grid': 'rejected'}[outcome]
    if outcome == 'no_grid':
        assert '没有可安全复核的几何网格' in info['reason']
    assert job.save_detected_grid.called == (outcome in ('accepted', 'geometry'))


def test_off_no_call_and_unwritable_diagnostics_do_not_change_model_result(tmp_path):
    image = Image.new('RGB', (30, 20))
    trace = ModelTrace(tmp_path, True, Mock())
    with trace:
        pass
    assert not list(tmp_path.iterdir())
    for enabled in (False, True):
        if enabled:
            (tmp_path / 'local_model_diagnostics').write_text('unrelated', encoding='ascii')
        with ModelTrace(tmp_path, enabled, Mock()) as trace, patch('seedbar_calibration.HTTPConnection',
                                                                  service([100, 200, 900, 800])):
            assert propose_box(image, 'seed_tray', '', **trace.options()) == (3, 4, 27, 16)
        if not enabled:
            assert not list(tmp_path.iterdir())
    assert (tmp_path / 'local_model_diagnostics').read_text(encoding='ascii') == 'unrelated'


def test_retention_preserves_unrelated_entries(tmp_path, monkeypatch):
    monkeypatch.setattr('local_model_diagnostics.KEEP', 2)
    root = tmp_path / 'local_model_diagnostics'
    root.mkdir()
    (root / 'other').mkdir()
    (root / 'other' / 'note').write_bytes(b'keep')
    image = Image.new('RGB', (20, 20))
    with patch('seedbar_calibration.HTTPConnection', service([])):
        for _ in range(4):
            with ModelTrace(tmp_path, True, Mock()) as trace:
                assert propose_box(image, 'garden_board', '', **trace.options()) is None
    assert len(list(root.glob('*/result.json'))) == 2
    assert (root / 'other' / 'note').read_bytes() == b'keep'
