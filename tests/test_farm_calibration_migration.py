import os
import threading
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from app import Device
from farm import FarmRunner, GardenCalibrationRequired, GardenPositionUnavailable, PostBatchGardenUnavailable
from garden_control import GardenControl, GardenCoordinator, run_scheduled_with_recovery
from page_positions import PagePositions, legacy_farm_calibration_records


DATA = Path(__file__).resolve().parents[1] / 'data'
ASSETS = DATA.parent / 'assets' / 'farm'
SIZE = (1260, 2844)
FINGERPRINT = '1a' * 32
PORT = 'phone:4321'
LEGACY = [494.88297872340434, 1157.99, 86.42553191489361, 40.62]


def legacy_fixture(base, *, fingerprint=FINGERPRINT, age=80, conflicting=False):
    path = PagePositions(base, PORT, SIZE, 'farm')
    path.save(confirmed_board=LEGACY)
    timestamp = datetime(2026, 12, 8, 20, 7).timestamp()
    os.utime(path.path, (timestamp + age, timestamp + age))
    logs = base / 'logs'
    logs.mkdir()
    observed = f'2026-12-08 20:07:00.000 无线重连｜任务目标 {PORT}｜原手机 UDID 指纹 {fingerprint[:16]}\n'
    if conflicting:
        observed += f'2026-12-08 20:07:01.000 无线重连｜手动检查 {PORT}｜UDID 指纹 {"b"*16}\n'
    (logs / 'assistant.log.1').write_text(observed, encoding='utf-8')
    return path


def test_legacy_candidate_requires_matching_observation_and_size(tmp_path):
    path = legacy_fixture(tmp_path)
    assert legacy_farm_calibration_records(tmp_path, FINGERPRINT, SIZE) == [path.values]
    assert legacy_farm_calibration_records(tmp_path, FINGERPRINT[:16], SIZE) == []
    assert legacy_farm_calibration_records(tmp_path, 'a' * 64, SIZE) == []
    assert legacy_farm_calibration_records(tmp_path, FINGERPRINT, (1080, 2438)) == []


@pytest.mark.parametrize('options', [{'conflicting': True}, {'age': 601}, {'age': -1}])
def test_stale_or_conflicting_identity_does_not_offer_legacy_grid(tmp_path, options):
    legacy_fixture(tmp_path, **options)
    assert legacy_farm_calibration_records(tmp_path, FINGERPRINT, SIZE) == []


def incident_runner(tmp_path, monkeypatch):
    path = DATA / 'farm_diagnostics' / '20261209_131358_384673_pause_292d63.jpg'
    if not path.exists():
        pytest.skip('现场截图不随项目分发')
    old = legacy_fixture(tmp_path)
    monkeypatch.setattr('app.DATA', tmp_path)
    device = Device('hdc', None)
    device.device, device.screen_size = 'phone:8765', SIZE
    device.verified_fingerprint = FINGERPRINT
    image = Image.open(path).convert('RGB')
    device.screenshot = Mock(side_effect=lambda *_: image.copy())
    runner = FarmRunner(device, ASSETS, tmp_path, '检测', 1, ASSETS / 'yellow.png', threading.Event(), Mock())
    return runner, old


def test_incident_requires_confirmation_before_legacy_candidate_can_be_used(tmp_path, monkeypatch):
    runner, old = incident_runner(tmp_path, monkeypatch)
    frame = runner.screenshot()
    with pytest.raises(GardenPositionUnavailable):
        runner.vision.board_layout(frame)
    before = old.path.read_bytes()
    offered = []

    def cancel(previews):
        offered.extend(previews)
        return None

    assert runner.calibrate_decorated_board(frame, False, cancel) is None
    assert offered[0].info['legacy_outfit']
    assert not runner.device.farm_outfit_positions().path.exists()
    with patch('farm.model_endpoint') as model:
        assert runner.calibrate_decorated_board(frame, True, lambda _: 0)
        model.assert_not_called()
    assert old.path.read_bytes() == before
    assert len(runner.vision.detect_grid(runner.screenshot())) == 24


def test_two_home_frames_confirm_incident_grid_without_migrating_legacy(tmp_path, monkeypatch):
    runner, old = incident_runner(tmp_path, monkeypatch)
    previous_record = old.path.read_bytes()
    first = runner.screenshot()
    space = Image.new('RGB', first.size)
    def nav(frame, name):
        is_space = not frame.any()
        if (name == 'return_garden') == is_space:
            return .98, (425, 1698) if is_space else (426, 602)
        return .25, None
    runner.navigation = Mock(side_effect=nav)
    runner.transition_screenshot = Mock(side_effect=[space, space.copy(), first.copy(), first.copy()])
    runner.click = Mock()
    runner.wait = Mock()
    home = runner.reset_garden(first)
    assert runner.phase == 'garden_ready'
    assert runner.vision.verified_garden_frame[0] is home
    assert len(runner.vision.detect_grid(home)) == 24
    assert runner.click.call_count == 2  # Only space and the route back, not a plot.
    assert runner.transition_screenshot.call_count == 4
    assert old.path.read_bytes() == previous_record
    saved = runner.device.farm_outfit_positions().values
    assert 'farm_runtime_layout' in saved
    assert 'farm_outfit_profiles' not in saved and 'confirmed_board' not in saved


@pytest.mark.parametrize('after_batch', [False, True])
def test_live_coordinator_waits_for_successful_calibration_without_restarting(after_batch):
    device = Mock(address=PORT, reload_page_positions=Mock(return_value={'farm'}))
    control = GardenControl(threading.Event())
    control.start_farm({})
    control.start_friends()
    farm = Mock(pending_phase='harvest' if after_batch else None)
    coordinator = GardenCoordinator(device, control, Mock(), Mock(), Mock())
    coordinator.farm = farm
    error = GardenCalibrationRequired('确认预览')
    if after_batch:
        wrapper = PostBatchGardenUnavailable('收获', error)
        wrapper.__cause__ = error
        error = wrapper
    with patch.object(coordinator, 'restore_garden') as restore:
        coordinator.defer_recovery('种植', error)
        assert not coordinator.retry_ready('种植', control.farm_enabled)
        control.position_refresh_requested.set()  # Cancelled or unrelated manual operation.
        coordinator.refresh_garden_positions()
        assert not coordinator.retry_ready('种植', control.farm_enabled)
        control.farm_calibration_confirmed.set()
        coordinator.refresh_garden_positions()
        assert coordinator.retry_ready('种植', control.farm_enabled)
        restore.assert_not_called()
    assert control.friend_enabled.is_set()
    assert farm.pending_phase == ('harvest' if after_batch else None)


def test_scheduled_run_finishes_without_restart_when_missing_calibration():
    device = Mock(address=PORT)
    runner = Mock(device=device, stop=threading.Event())
    runner.run_cycle.side_effect = GardenCalibrationRequired('确认预览')
    with patch.object(GardenCoordinator, 'restore_garden') as restore:
        with pytest.raises(GardenCalibrationRequired):
            run_scheduled_with_recovery(runner, True)
        restore.assert_not_called()
