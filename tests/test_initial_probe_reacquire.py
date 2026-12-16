from itertools import product
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image

import farm
from farm_board import BoardLayout


ASSETS = Path(__file__).resolve().parents[1] / 'assets' / 'farm'


@pytest.mark.parametrize('failure', [
    None, 'duplicate', 'changed_size', 'outdated', 'ambiguous', 'outdated_proof',
    'no_board', 'no_tile', 'background', 'pending', 'partial',
])
def test_only_initial_check_can_reanchor_to_a_fresh_supported_neighbor(tmp_path, monkeypatch, failure):
    device = SimpleNamespace(foreground_bundles=Mock(return_value={farm.STAR_BUNDLE}))
    work = farm.FarmRunner(device, ASSETS, tmp_path, '测试作物', 60, ASSETS / 'yellow.png', Event(), Mock())
    old, first, latest = [Image.new('RGB', (1260, 2844)) for _ in range(3)]
    if failure == 'duplicate':
        first = latest
    elif failure == 'changed_size':
        first = Image.new('RGB', (1316, 2832))
    elif failure == 'background':
        device.foreground_bundles.return_value = {'other'}
    elif failure == 'pending':
        (tmp_path / 'farm_pending.json').write_text('{}', encoding='utf-8')
    a, b = [np.zeros((1920, 852, 3), np.uint8) for _ in range(2)]
    work.last_image = old if failure == 'outdated' else latest
    grid = list(product(range(6), range(4)))
    work.vision.grid = grid[:-1] if failure == 'partial' else grid
    work.vision.countdown_popup_score = Mock(return_value=.3)
    old_layout = BoardLayout(526, 1062, 89, 42)
    current = BoardLayout(512, 1049, 90, 43)
    work.vision.plot_points = Mock(return_value=[old_layout.point(*cell) for cell in work.vision.grid])
    work.vision.confirm_repeated_pair = Mock(return_value=failure != 'ambiguous')
    work.vision.verified_garden_frame = (old if failure == 'outdated_proof' else latest, current)
    work.checked_probe_point = Mock(side_effect=farm.ProbeLandingUnconfirmed([(first, a), (latest, b)]))
    work.click = Mock()
    work.wait = Mock()
    expected = ('mature', object(), (430, 1730))
    work.read_plot_response = Mock(return_value=expected)
    monkeypatch.setattr(farm, 'verify_open_layout', lambda f, l, **kw: f is b or failure != 'no_board')
    # One central plot is obscured. The actual alternate must be supported
    # in both frames, not just on a single frame where foliage moved.
    alt = (2, 0)
    monkeypatch.setattr(farm, 'probe_tile_supported',
                        lambda f, l, cell: (cell == alt and (f is b or failure != 'no_tile')))
    if failure is None:
        assert work.inspect_plot(old, '检查本批状态') == expected
        work.vision.confirm_repeated_pair.assert_called_once_with(first, latest)
        device.foreground_bundles.assert_called_once()
        assert work.click.call_args.args == (current.point(*alt),)
        work.click.assert_called_once()
    else:
        with pytest.raises(farm.ProbeLandingUnconfirmed, match='未点击'):
            work.inspect_plot(old, '检查本批状态')
        work.click.assert_not_called()
        work.read_plot_response.assert_not_called()


def test_batch_verification_only_allows_reanchoring_same_numbered_plot(tmp_path):
    device = SimpleNamespace()
    work = farm.FarmRunner(device, ASSETS, tmp_path, '测试作物', 60, ASSETS / 'yellow.png', Event(), Mock())
    work.vision.grid = list(product(range(6), range(4)))
    work.prepare_batch_probe = Mock(return_value=[(x * 20, y * 30) for x, y in work.vision.grid])
    work.checked_probe_point = Mock(side_effect=farm.ProbeLandingUnconfirmed([]))
    work.recheck_probe_landing = Mock(return_value=None)
    work.click = Mock()
    with pytest.raises(farm.ProbeLandingUnconfirmed):
        work.inspect_batch_samples(object(), '收获')
    assert work.recheck_probe_landing.call_args.kwargs == {'allow_alternate': False}
    work.click.assert_not_called()


def test_sow_readback_can_reanchor_the_same_cell_after_camera_motion(tmp_path, monkeypatch):
    device = SimpleNamespace(foreground_bundles=lambda: {farm.STAR_BUNDLE})
    work = farm.FarmRunner(device, ASSETS, tmp_path, '测试作物', 60, ASSETS / 'yellow.png', Event(), Mock())
    (tmp_path / 'farm_pending.json').write_text('{}', encoding='utf-8')
    first, latest = [Image.new('RGB', (1260, 2844)) for _ in range(2)]
    frames = [(image, object()) for image in (first, latest)]
    work.last_image = latest
    work.vision.grid = list(product(range(6), range(4)))
    old = BoardLayout(526, 1062, 90, 43)
    current = BoardLayout(515, 1138, 90, 43)
    work.vision.confirm_repeated_pair = Mock(return_value=True)
    work.vision.verified_garden_frame = (latest, current)
    work.checked_probe_point = Mock(side_effect=farm.ProbeLandingUnconfirmed(frames))
    sample = work.vision.grid[5]
    monkeypatch.setattr(farm, 'verify_open_layout', lambda *a, **kw: True)
    monkeypatch.setattr(farm, 'probe_tile_supported', lambda frame, layout, cell: cell == sample)
    work.click = Mock()
    work.wait = Mock()
    work.read_plot_response = Mock(return_value=('growing', latest, None))
    assert work.probe_plot([old.point(*c) for c in work.vision.grid], 5, '播种后抽查',
                           'verify_sow') == ('growing', latest, None)
    work.click.assert_called_once_with(current.point(*sample))
