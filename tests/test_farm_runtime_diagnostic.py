import json
from pathlib import Path
from threading import Event
from unittest.mock import patch

from PIL import Image, ImageDraw

from farm import FarmRunner, FarmVision, VIRTUAL
from page_positions import PagePositions
from seedbar_calibration import verified_tray


FIXTURES = Path(__file__).parent / 'fixtures'
ASSETS = Path(__file__).parents[1] / 'assets' / 'farm'


def seedbar_image():
    with Image.open(FIXTURES / 'first_seedbar.png') as image:
        return image.convert('RGB')


def test_tray_check_does_not_depend_on_harvest_count_badges():
    image = seedbar_image()
    vision = FarmVision(ASSETS)
    _, proposed = vision._locate_seedbar(vision.bgr(image), full_box=True)
    original = verified_tray(vision.bgr(image), proposed)
    # Cover the entire account of harvested crops, not just the digits.
    ImageDraw.Draw(image).rectangle((110, 1749, 745, 1788), fill=(34, 70, 30))
    assert original is not None
    assert verified_tray(vision.bgr(image), proposed) == original


def test_remembered_tray_rechecks_current_pixels_and_relocates(tmp_path):
    positions = PagePositions(tmp_path, 'test-device', VIRTUAL, 'farm_seedbar')
    vision = FarmVision(ASSETS)
    vision.seedbar_positions = positions
    image = seedbar_image()
    vision.remember_seedbar(image)
    initial = positions.box('runtime_tray')
    assert initial is not None
    assert positions.box('tray') is None

    other = FarmVision(ASSETS)
    other.seedbar_positions = PagePositions(tmp_path, 'test-device', VIRTUAL, 'farm_seedbar')
    with patch.object(other, '_locate_seedbar', side_effect=AssertionError('global scan on cache hit')):
        assert other.seedbar_score(other.bgr(image)) == 1.
        assert other.seedbar_evidence['source'] == 'position_cache'
        assert other.seedbar_evidence['score'] is None
        assert other.seedbar_box(image) is not None
        other.remember_seedbar(image)
    blank = Image.new('RGB', VIRTUAL)
    assert other.saved_seedbar(other.bgr(blank)) is None
    moved = Image.new('RGB', VIRTUAL)
    moved.paste(image, (0, 52))
    other.remember_seedbar(moved)
    recovered = other.seedbar_positions.box('runtime_tray')
    assert recovered is not None
    assert abs(recovered[1] - initial[1] - 52) <= 2


def test_diagnostic_renders_the_runtime_decision_without_rechecking(tmp_path):
    messages = []
    runner = FarmRunner(object(), ASSETS, tmp_path, '粉色初心蕊', 15,
                        ASSETS / 'pink_chuxin.png', Event(), messages.append)
    image = seedbar_image()
    runner.last_image = image
    runner.phase = 'inspect'
    runner.pending_phase = '播种'
    runner.record_decision('page', image.copy(), 'garden', source='navigation', score=.98)
    assert runner.vision.seedbar_visible(image)
    runner.record_decision('structure', image, 'seedbar', **runner.vision.seedbar_evidence)
    runner.last_click = (523, 1378)
    with patch.object(runner.vision, 'recognition_details', side_effect=AssertionError('background rescan')):
        runner.diagnostic('旧恢复规则拦截')
    report_path, = (tmp_path / 'farm_diagnostics').glob('*.json')
    report = json.loads(report_path.read_text(encoding='utf-8'))
    evidence = {item['stage']: item for item in report['decisions']}
    assert evidence['page']['status'] == 'garden' and not evidence['page']['current_frame']
    assert evidence['structure']['status'] == 'seedbar' and evidence['structure']['current_frame']
    assert evidence['structure']['box'] == list(runner.vision.seedbar_evidence['box'])
    assert evidence['target']['status'] == 'not_attempted'
    assert evidence['action']['status'] == 'blocked'
    assert report['matches'] == []
    assert any('结构：作物栏已确认' in line and '动作：未派发本批操作' in line for line in messages)
    assert report_path.with_name(report_path.stem + '_marked.jpg').is_file()



def test_same_capture_reuses_navigation_and_reward_checks_but_not_mutated_pixels(tmp_path):
    from unittest.mock import Mock

    device = Mock()
    device.recognize.return_value = ''
    runner = FarmRunner(device, ASSETS, tmp_path, '粉色初心蕊', 15,
                        ASSETS / 'pink_chuxin.png', Event(), lambda _: None)
    image = seedbar_image()
    runner.last_image = image
    runner.vision.bind_normalization_capture(image)
    runner.navigation = Mock(side_effect=[(.99, (20, 20)), (.1, None)] * 2)
    assert runner.garden_page(image)[0] == 'garden'
    assert runner.garden_page(image)[0] == 'garden'
    assert runner.navigation.call_count == 2
    assert runner.is_reward_popup(image) is False
    assert runner.is_reward_popup(image) is False
    assert device.recognize.call_count == 1
    image.putpixel((5, 5), (120, 130, 140))
    assert runner.garden_page(image)[0] == 'garden'
    assert runner.navigation.call_count == 4
    assert runner.is_reward_popup(image) is False
    assert device.recognize.call_count == 2
