from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest
from PIL import Image

from farm import FarmRunner, FarmVision, GardenCalibrationRequired, STAR_BUNDLE, VIRTUAL
from farm_board import BoardLayout, narrow_layouts_with_manual_outline


ROOT = Path(__file__).resolve().parents[1]


def vision():
    return FarmVision(ROOT / 'assets' / 'farm')


@pytest.mark.parametrize('dx, expected', [(2, True), (12, False)])
def test_rimless_pair_requires_two_frames_and_matching_centers(dx, expected):
    v = vision()
    im = Image.fromarray(np.random.default_rng(123).integers(0, 256, (240, 106, 3), dtype=np.uint8))
    im = im.resize(VIRTUAL, Image.Resampling.NEAREST)
    fresh = im.copy()
    board = BoardLayout(514, 1050, 85, 42)
    with patch.object(v, 'rimless_candidate', side_effect=[board, board.translated(dx, 0)]) as candidate:
        assert not v.confirm_rimless_pair(im, im)
        candidate.assert_not_called()
        assert v.confirm_rimless_pair(im, fresh) is expected
    assert (v.rimless_reference is not None) is expected
    assert (v.verified_garden_frame is not None) is expected


def test_rimless_candidate_rejects_distinct_fits_without_independent_outline():
    v = vision()
    board = BoardLayout(510, 1050, 70, 36)
    im = Image.new('RGB', VIRTUAL)
    with patch.object(v, 'clear_garden_frame', return_value=True), \
         patch('farm.fit_open_board', return_value=[(board, False), (board.translated(30, 0), False)]):
        assert v.rimless_candidate(im) is None
    with patch.object(v, 'clear_garden_frame', return_value=True), \
         patch('farm.fit_open_board', return_value=[(board, False), (board.translated(3, 0), False)]):
        assert v.rimless_candidate(im) == board


def test_manual_outline_only_selects_given_candidates():
    board = BoardLayout(500, 1050, 70, 36)
    other = board.translated(42, 30)
    candidates = [(board, [(0, 0)]), (other, [(0, 0)])]
    assert narrow_layouts_with_manual_outline(candidates, (1920, 852), (80, 1014, 780, 1374)) == candidates[:1]
    assert narrow_layouts_with_manual_outline(candidates, (1920, 852), (90, 290, 390, 450)) == candidates


def test_real_new_outfit_reset_parks_even_when_raw_entry_fails(tmp_path):
    p = ROOT / 'data/farm_diagnostics/20261209_191300_790742_pause_201596.jpg'
    if not p.exists():
        pytest.skip('仅在有本机诊断截图的环境运行')
    # Use production initialization so the recovery guard sees the real
    # pending batch state. Phone operations are still mocked.
    assets = ROOT / 'assets' / 'farm'
    device = SimpleNamespace(foreground_bundles=Mock(return_value={STAR_BUNDLE}))
    runner = FarmRunner(device, assets, tmp_path, 'test', 1, assets / 'yellow.png', Event(), Mock())
    v = runner.vision
    with Image.open(p) as im:
        assert v.match(v.bgr(im), v.go_space)[0] < .88
        assert v.is_garden_frame(v.bgr(im))
        runner.click, runner.wait = Mock(), Mock()
        runner.is_reward_popup = Mock(return_value=False)
        space = Image.new('RGB', VIRTUAL)
        fresh = im.copy()
        runner.transition_screenshot = Mock(side_effect=[space, space.copy(), im.copy(), fresh])
        original_navigation = v.navigation

        def navigation(frame, name, score, location):
            if name == 'return_garden' and not frame.any():
                return .98, (424, 1693)
            return original_navigation(frame, name, score, location)

        with patch.object(v, 'navigation', side_effect=navigation), patch('farm.time.monotonic', return_value=0):
            with pytest.raises(GardenCalibrationRequired, match='无法唯一确认'):
                runner.reset_garden(im)
        assert runner.click.call_count == 2
        assert runner.transition_screenshot.call_count == 4
        assert v.rimless_reference is None
