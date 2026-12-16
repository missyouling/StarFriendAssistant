from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from PIL import Image

from farm import FarmNeedsReview, FarmRunner, FarmVision

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'assets' / 'farm'


def proof_frame(scale=.95, shift=0, *, remove_yellow=False):
    with Image.open(ROOT / 'tests/fixtures/first_seedbar.png') as source:
        image = source.convert('RGB')
    width = round(image.width * scale)
    frame = Image.new('RGB', image.size)
    left = (image.width - width) // 2 + shift
    frame.paste(image.resize((width, image.height), Image.Resampling.BILINEAR), (left, 0))
    if remove_yellow:
        left_crop, right_crop = (round(left + x * scale) for x in (126, 235))
        frame.paste((42, 64, 31), (left_crop, 1635, right_crop, 1748))
    return frame


@pytest.mark.parametrize('scale', [.95, .96, 1.06])
def test_uncalibrated_seed_width_recovers_first_sunflower_without_hiding_rainbow(scale):
    vision = FarmVision(ASSETS)
    frame = proof_frame(scale)
    yellow = vision.seed_position(frame, vision.load('yellow.png'))
    assert vision.seed_match_adapted
    rainbow = vision.seed_position(frame, vision.load('rainbow.png'))
    assert yellow is not None and rainbow is not None
    left = (frame.width - round(frame.width * scale)) // 2
    assert abs(yellow[0] - (left + 180 * scale)) < 8
    assert abs(rainbow[0] - (left + 340 * scale)) < 8


def test_uncalibrated_width_cannot_substitute_rainbow_for_missing_yellow():
    vision = FarmVision(ASSETS)
    frame = proof_frame(remove_yellow=True)
    assert vision.seed_position(frame, vision.load('yellow.png')) is None
    assert vision.seed_position(frame, vision.load('rainbow.png')) is not None


@pytest.mark.parametrize('change', ['none', 'shifted', 'same_frame', 'resized'])
def test_width_fallback_requires_a_fresh_seed_in_the_same_position(tmp_path, change):
    runner = FarmRunner(Mock(screen_size=(852, 1920)), ASSETS, tmp_path, '黄色向日葵', 1,
                        ASSETS / 'yellow.png', Event(), Mock())
    original = proof_frame()
    updated = original if change == 'same_frame' else proof_frame(shift=18 if change == 'shifted' else 0)
    if change == 'resized':
        updated = updated.resize((850, 1920))
    runner.transition_screenshot = Mock(return_value=updated)
    runner.swipe = Mock()
    runner.click = Mock()
    if change != 'none':
        with pytest.raises(FarmNeedsReview, match='两张'):
            runner.crop_position(original)
    else:
        position, accepted = runner.crop_position(original)
        assert accepted is updated
        assert abs(position[0] - 192) < 8
    runner.transition_screenshot.assert_called_once()
    runner.swipe.assert_not_called()
    runner.click.assert_not_called()
