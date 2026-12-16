import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from crops import save_template
from farm import FarmRunner, FarmStopped, VIRTUAL
from page_positions import PagePositions
from seedbar_calibration import propose_seedbar, seed_template_path, suggest_tray

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'assets' / 'farm'
FIXTURE = ROOT / 'tests' / 'fixtures' / 'seedbar_live_1.png'
MODEL_BOX = (114, 1400, 750, 1614)
CROP = '粉色筑梦花'


def shifted_tray():
    with Image.open(FIXTURE) as source:
        styled = Image.new('RGB', source.size)
        styled.paste(source.crop((60, 1600, 800, 1810)).resize((666, 252)), (96, 1370))
    return styled.resize((1080, 2400))


class ReplayDevice:
    def __init__(self, folder, frames, device='test-phone'):
        self.folder = folder
        self.frames = iter(frames)
        self.device = device
        self.positions = {}

    def screenshot(self, label):
        image = next(self.frames)
        self.screen_size = image.size
        return image

    def page_positions(self, page):
        key = (self.screen_size, page)
        if key not in self.positions:
            self.positions[key] = PagePositions(self.folder, self.device, self.screen_size, page)
        return self.positions[key]


class SeedbarCalibrationTests(unittest.TestCase):
    def runner(self, folder, frames, *, enable=True, device='test-phone', seed='pink_zhumeng.png'):
        phone = ReplayDevice(folder, frames, device)
        runner = FarmRunner(phone, ASSETS, folder, CROP, 60, ASSETS / seed,
                            Event(), Mock(), local_seedbar_model=enable)
        runner.wait = Mock()
        return runner

    @patch('farm.suggest_tray')
    def test_baseline_seedbar_never_calls_model(self, model):
        with TemporaryDirectory() as folder, Image.open(FIXTURE) as fixture:
            runner = self.runner(folder, [fixture])
            image = runner.screenshot()
            position, _ = runner.crop_position(image)
            self.assertEqual(runner.confirm_seed(image), position)
            model.assert_not_called()

    @patch('farm.suggest_tray', return_value=(30, 1314, 822, 1656))
    def test_layout_calibrated_from_two_frames_and_reused_after_restart(self, model):
        image = shifted_tray()
        with TemporaryDirectory() as folder:
            runner = self.runner(folder, [image, image.copy()])
            first = runner.screenshot()
            self.assertIsNone(runner.vision.seedbar_box(first))
            self.assertIsNotNone(runner.calibrate_seedbar(first))
            positions = runner.vision.seedbar_positions
            self.assertIsNotNone(positions.box('tray'))
            model.assert_called_once()
            reopened = self.runner(folder, [image], enable=False)
            frame = reopened.screenshot()
            self.assertIsNotNone(reopened.vision.seedbar_box(frame))
            point, _ = reopened.crop_position(frame)
            self.assertAlmostEqual(point[0], 533, delta=3)
            model.assert_called_once()
            other = self.runner(folder, [image], device='another-phone')
            self.assertIsNone(other.vision.seedbar_box(other.screenshot()))
            resized = self.runner(folder, [image.resize(VIRTUAL)])
            self.assertIsNone(resized.vision.seedbar_box(resized.screenshot()))

    @patch('farm.suggest_tray', return_value=MODEL_BOX)
    def test_plot_response_invokes_model_after_standard_retries(self, model):
        image = shifted_tray()
        with TemporaryDirectory() as folder:
            runner = self.runner(folder, [image] * 4)
            runner.popup_text = Mock(return_value='')
            runner.popup_countdown_text = Mock(return_value='')
            runner.is_reward_popup = Mock(return_value=False)
            state, frame, basket = runner.read_plot_response()
            self.assertEqual((state, frame, basket), ('empty', image, None))
            self.assertEqual(runner.popup_text.call_count, 3)
            model.assert_called_once()
            self.assertIsNotNone(runner.vision.seedbar_positions.box('tray'))

    @patch('farm.suggest_tray', return_value=MODEL_BOX)
    def test_stale_model_frame_never_replaces_good_record(self, model):
        image = shifted_tray()
        covered = Image.new('RGB', image.size)
        with TemporaryDirectory() as folder:
            runner = self.runner(folder, [image, covered])
            first = runner.screenshot()
            positions = runner.vision.seedbar_positions
            previous = (100, 1625, 752, 1804)
            positions.save(tray=previous)
            self.assertIsNone(runner.calibrate_seedbar(first))
            self.assertEqual(positions.box('tray'), previous)
            self.assertIsNone(runner.confirm_seed(covered))
            self.assertIsNone(runner.calibrate_seedbar(first))
            model.assert_called_once()

    @patch('farm.suggest_tray', return_value=MODEL_BOX)
    def test_parallel_lines_without_crop_icons_are_rejected(self, model):
        image = Image.new('RGB', VIRTUAL, '#202020')
        draw = ImageDraw.Draw(image)
        for y in (1400, 1614):
            draw.line((114, y, 750, y), fill='white', width=2)
        with TemporaryDirectory() as folder:
            runner = self.runner(folder, [image])
            self.assertIsNone(runner.calibrate_seedbar(runner.screenshot()))
            self.assertIsNone(runner.vision.seedbar_positions.box('tray'))

    @patch('farm.suggest_tray', return_value=(30, 1314, 822, 1656))
    def test_shifted_calibration_ignores_harvest_count_row(self, model):
        original = shifted_tray().resize(VIRTUAL)
        for payload in (None, '999999'):
            with self.subTest(payload=payload), TemporaryDirectory() as folder:
                image = original.copy()
                draw = ImageDraw.Draw(image)
                draw.rectangle((142, 1547, 709, 1599), fill='#083a17')
                if payload is not None:
                    for x in (175, 320, 465, 610):
                        draw.rectangle((x, 1557, x + 70, 1585), fill='white')
                        draw.text((x + 5, 1562), payload, fill='black')
                runner = self.runner(folder, [image, image.copy()])
                self.assertIsNotNone(runner.calibrate_seedbar(runner.screenshot()))
                tray = runner.vision.seedbar_positions.box('tray')
                self.assertIsNotNone(tray)
                if payload is None:
                    reference = tray
                else:
                    self.assertEqual(tray, reference)

    @patch('farm.suggest_tray', return_value=MODEL_BOX)
    def test_count_shaped_badges_do_not_turn_lines_into_seed_tray(self, model):
        image = Image.new('RGB', VIRTUAL, '#202020')
        draw = ImageDraw.Draw(image)
        for y in (1400, 1614):
            draw.line((114, y, 750, y), fill='white', width=2)
        for x in (180, 335, 490, 645):
            draw.rounded_rectangle((x, 1550, x + 70, 1580), radius=6, fill='white')
            draw.text((x + 20, 1560), '646', fill='black')
        with TemporaryDirectory() as folder:
            runner = self.runner(folder, [image])
            self.assertIsNone(runner.calibrate_seedbar(runner.screenshot()))
            self.assertIsNone(runner.vision.seedbar_positions.box('tray'))

    @patch('farm.suggest_tray', return_value=MODEL_BOX)
    def test_fresh_frame_requires_crop_icons_even_if_borders_remain(self, model):
        image = shifted_tray().resize(VIRTUAL)
        no_icons = image.copy()
        ImageDraw.Draw(no_icons).rectangle((128, 1426, 731, 1535), fill='#202020')
        with TemporaryDirectory() as folder:
            runner = self.runner(folder, [image, no_icons])
            self.assertIsNone(runner.calibrate_seedbar(runner.screenshot()))
            self.assertIsNone(runner.vision.seedbar_positions.box('tray'))

    @patch('farm.suggest_tray', side_effect=ValueError('服务不可用'))
    def test_switch_and_unavailable_service(self, model):
        image = shifted_tray()
        with TemporaryDirectory() as folder:
            disabled = self.runner(folder, [image], enable=False)
            self.assertIsNone(disabled.calibrate_seedbar(disabled.screenshot()))
            model.assert_not_called()
            enabled = self.runner(folder, [image])
            self.assertIsNone(enabled.calibrate_seedbar(enabled.screenshot()))
            model.assert_called_once()
            self.assertIsNone(enabled.vision.seedbar_positions.box('tray'))

    @patch('farm.suggest_tray', return_value=MODEL_BOX)
    def test_user_verified_device_icon_is_reused_and_batches_recheck_it(self, model):
        image = shifted_tray()
        with TemporaryDirectory() as folder:
            runner = self.runner(folder, [image, image])
            first = runner.screenshot()
            self.assertIsNotNone(runner.calibrate_seedbar(first))
            bar = runner.vision.seedbar_box(first)
            path = seed_template_path(runner.vision.seedbar_positions, CROP)
            save_template(first.resize(VIRTUAL, Image.Resampling.LANCZOS), folder, CROP,
                          536, bar[1] + 65, bar=bar, path=path)
            self.assertTrue(path.is_file())
            covered = Image.new('RGB', image.size)
            replay = self.runner(folder, [image, image, covered], enable=False, seed='missing.png')
            frame = replay.screenshot()
            point, _ = replay.crop_position(frame)
            self.assertAlmostEqual(point[0], 536, delta=2)
            self.assertEqual(replay.confirm_seed(frame), point)
            replay.phase = 'sow'
            replay.device_batch = True
            replay.click_batch_on_device = Mock()
            replay.click_batch(point, 25)
            self.assertEqual(replay.click_batch_on_device.call_count, 2)
            with self.assertRaises(FarmStopped):
                replay.click_batch(point, 25)
            self.assertEqual(replay.click_batch_on_device.call_count, 3)
            model.assert_called_once()

    @patch('seedbar_calibration.propose_seedbar', return_value=(15, 7, 411, 178))
    def test_model_crop_coordinates_are_mapped_back_to_the_full_frame(self, model):
        self.assertEqual(suggest_tray(Image.new('RGB', VIRTUAL)), (30, 1314, 822, 1656))
        self.assertEqual(model.call_args.args[0].size, (426, 310))

    @patch('seedbar_calibration.HTTPConnection')
    def test_loopback_api_uses_image_and_normalized_json(self, connection_type):
        connection = connection_type.return_value
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({'choices': [{'message': {'content':
            json.dumps({'box': [100, 200, 800, 900]})}}]}).encode()
        self.assertEqual(propose_seedbar(Image.new('RGB', (200, 300))), (20, 60, 160, 270))
        connection_type.assert_called_once_with('127.0.0.1', 8080, timeout=30)
        method, route, payload, _ = connection.request.call_args.args
        self.assertEqual((method, route), ('POST', '/v1/chat/completions'))
        self.assertIn('data:image/png;base64,', payload)
        connection.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
