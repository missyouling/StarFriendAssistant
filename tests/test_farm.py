import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from PIL import Image, ImageDraw
import farm

ASSETS = Path(__file__).resolve().parents[1] / 'assets' / 'farm'

class Stop:
    def __init__(self): self.stopped = False
    def wait(self, seconds): return self.stopped
    def is_set(self): return self.stopped

class Device:
    def __init__(self, screenshots): self.screenshots = iter(screenshots); self.clicks = []
    def screenshot(self, label): return next(self.screenshots)
    def click(self, x, y): self.clicks.append((x, y))

class Vision:
    def board_position(self, image): return (519, 1127)
    def detect_grid(self, image): return [(0, 0)]
    def anchor(self, image): return (334, 1166)
    def overlay_scores(self, image): return (.9, 0) if image == 'basket' else (0, 0)
    def visibly_inconsistent_plants(self, image, plots): return []
    def basket_position(self, image): return (430, 1730) if image == 'selected' else None
    def harvest_label_score(self, image): return 0
    def seedbar_visible(self, image): return image == 'seedbar'
    def plots(self, image):
        return [('empty' if image in ('empty', 'seedbar') else 'plant', (400, 1050))]
    def seed_position(self, image, template): return (180, 1685) if image == 'seedbar' else None
    def visibly_inconsistent_plants(self, image, plots): return []

class FarmTests(unittest.TestCase):
    def test_house_and_upper_decorations_do_not_affect_grid_or_plots(self):
        fixtures = Path(__file__).parent / 'fixtures'
        for name in ('grid_buds.png', 'grid_pink_evening_1.jpg', 'garden_caravan.jpg'):
            with self.subTest(name=name), Image.open(fixtures / name) as source:
                image = source.convert('RGB').resize(farm.VIRTUAL, Image.Resampling.LANCZOS)
                vision = farm.FarmVision(ASSETS)
                position = vision.board_position(image)
                vision.grid = vision.detect_grid(image)
                plots = vision.plots(image)
                # Replace the entire house/order/tree region; preserve the board
                # and its crops, including the upward-shifted evening garden.
                ceiling = position[1] - 120
                for color in ('black', 'magenta', 'white'):
                    changed = image.copy()
                    ImageDraw.Draw(changed).rectangle((0, 600, 851, ceiling), fill=color)
                    self.assertEqual(vision.board_position(changed), position)
                    self.assertEqual(vision.detect_grid(changed), vision.grid)
                    self.assertEqual(vision.plots(changed), plots)

    def test_boundary_locator_ignores_grass_or_soil_inside_last_tile(self):
        with Image.open(Path(__file__).parent / 'fixtures' / 'grid_buds.png') as source:
            image = source.convert('RGB').resize(farm.VIRTUAL, Image.Resampling.LANCZOS)
        vision = farm.FarmVision(ASSETS)
        for color in ('#855737', 'green', 'magenta'):
            changed = image.copy()
            ImageDraw.Draw(changed).polygon(((339, 1430), (413, 1463), (339, 1496), (265, 1463)), fill=color)
            self.assertEqual(vision.board_position(changed), (519, 1127))

    def test_missing_boundary_or_non_garden_never_returns_coordinates(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        for image in (Image.new('RGB', farm.VIRTUAL, 'black'),
                      Image.new('RGB', farm.VIRTUAL, 'white')):
            with self.assertRaises(farm.GardenPositionUnavailable):
                vision.board_position(image)
        with Image.open(fixtures / 'reset_space.png') as image:
            with self.assertRaises(farm.GardenPositionUnavailable):
                vision.board_position(image)

    def test_shifted_grid_outside_screen_stops_before_plot_sampling(self):
        vision = farm.FarmVision(ASSETS)
        vision.grid = [(5, 0)]
        with Image.open(Path(__file__).parent / 'fixtures' / 'reset_shifted.png') as image:
            with self.assertRaisesRegex(farm.GardenPositionUnavailable, '超出屏幕'):
                vision.plots(image)

    def test_caravan_skin_locates_twenty_plots_without_reset(self):
        with Image.open(Path(__file__).parent / 'fixtures' / 'garden_caravan.jpg') as image:
            with tempfile.TemporaryDirectory() as folder:
                device = Device([image])
                runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                         ASSETS / 'white_chuxin.png', Stop(), lambda _: None)
                with patch.object(runner, 'reset_garden') as reset:
                    result = runner.prepare_garden()
                reset.assert_not_called()
                self.assertEqual(runner.vision.board_position(result), (519, 1127))
                self.assertEqual(runner.vision.detect_grid(result),
                                 [(row, col) for row in range(5) for col in range(4)])
                self.assertEqual(device.clicks, [])

    def test_diagnostic_keeps_raw_and_marks_actual_matches(self):
        with Image.open(Path(__file__).parent / 'fixtures' / 'garden_caravan.jpg') as image:
            with tempfile.TemporaryDirectory() as folder:
                logs = []
                runner = farm.FarmRunner(Device([]), ASSETS, folder, '白色初心蕊', 15,
                                         ASSETS / 'white_chuxin.png', Stop(), logs.append)
                runner.last_image = image.copy()
                before = runner.last_image.tobytes()
                runner.last_click = (400, 600)
                runner.diagnostic('测试识别失败')
                paths = list((Path(folder) / 'farm_diagnostics').glob('*'))
                self.assertEqual(len(paths), 3)
                report = json.loads(next(p for p in paths if p.suffix == '.json').read_text(encoding='utf-8'))
                matches = {item['name']: item for item in report['matches']}
                self.assertTrue(matches['ground_edge']['accepted'])
                self.assertEqual(matches['ground_edge']['box'], [279, 1485, 399, 1550])
                self.assertFalse(any('house' in name for name in matches))
                self.assertEqual(report['last_click'], [400, 600])
                marked_path = next(p for p in paths if '_marked' in p.name)
                with Image.open(marked_path) as marked:
                    self.assertEqual(marked.size, farm.VIRTUAL)
                    r, g, b = marked.getpixel((279, 1510))
                    self.assertGreater(g, r)
                self.assertEqual(runner.last_image.tobytes(), before)
                self.assertTrue(any('诊断标注图' in entry for entry in logs))

    def test_reset_reports_hidden_boundary_and_stops_redundant_polling(self):
        fixtures = Path(__file__).parent / 'fixtures'
        with Image.open(fixtures / 'garden_caravan.jpg') as source, Image.open(fixtures / 'reset_space.png') as space:
            source = source.convert('RGB').resize(farm.VIRTUAL, Image.Resampling.LANCZOS)
            ImageDraw.Draw(source).rectangle((250, 1470, 420, 1570), fill='black')
            with tempfile.TemporaryDirectory() as folder:
                logs = []
                runner = farm.FarmRunner(Device([space, source, source]), ASSETS, folder,
                                         '白色初心蕊', 15, ASSETS / 'white_chuxin.png', Stop(), logs.append)
                with self.assertRaisesRegex(farm.GardenPositionUnavailable, '已看到花园路牌和入口'):
                    runner.reset_garden(source)
                self.assertEqual(len(runner.device.clicks), 2)
                self.assertEqual(sum('返回花园检查' in entry for entry in logs), 2)
                self.assertTrue(any('无法可靠定位地块边界' in entry for entry in logs))

    def test_reset_returns_immediately_when_garden_is_confirmed(self):
        fixtures = Path(__file__).parent / 'fixtures'
        with Image.open(fixtures / 'reset_shifted.png') as shifted, Image.open(fixtures / 'reset_space.png') as space, Image.open(fixtures / 'grid_buds.png') as home:
            with tempfile.TemporaryDirectory() as folder:
                runner = farm.FarmRunner(Device([space, home]), ASSETS, folder,
                                         '白色初心蕊', 15, ASSETS / 'white_chuxin.png', Stop(), lambda _: None)
                with patch.object(runner, 'wait') as wait:
                    result = runner.reset_garden(shifted)
                self.assertIs(result, home)
                wait.assert_not_called()
                self.assertEqual(len(runner.device.clicks), 2)

    def test_countdown_clock_locates_moving_popup_and_falls_back(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.vision = farm.FarmVision(ASSETS)
            with Image.open(Path(__file__).parent / 'fixtures' / 'countdown_popup.png') as image:
                popup = image.convert('RGB').resize((220, 135), Image.Resampling.LANCZOS)
            for position in ((260, 920), (460, 1030)):
                screen = Image.new('RGB', farm.VIRTUAL, 'black')
                screen.paste(popup, position)
                device.recognize = MagicMock(return_value='00:09:45')
                self.assertEqual(runner.popup_countdown_text(screen), '00:09:45')
                args = device.recognize.call_args.args
                self.assertEqual(args[1:], ('farm_countdown_digits', 'eng', '7'))
                self.assertLess(args[0].width, 250)
            device.recognize = MagicMock(side_effect=['unclear', 'fallback'])
            self.assertEqual(runner.popup_countdown_text(screen), 'fallback')
            self.assertEqual(device.recognize.call_count, 2)
            device.recognize = MagicMock(return_value='fallback')
            self.assertEqual(runner.popup_countdown_text(Image.new('RGB', farm.VIRTUAL)), 'fallback')
            self.assertEqual(device.recognize.call_args.args[1], 'farm_countdown')

    def test_prepare_garden_disables_overlay_before_screen_check(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.auto_open = True
            runner.overlay_when_star_closed = True
            device.set_overlay_visibility = MagicMock()
            with self.assertRaises(StopIteration):
                runner.prepare_garden()
            device.set_overlay_visibility.assert_called_once_with(False)

    def test_overlay_command_failure_does_not_stop_screen_check(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.auto_open = True
            runner.overlay_when_star_closed = True
            device.set_overlay_visibility = MagicMock(side_effect=RuntimeError('权限不足'))
            messages = []
            runner.log = messages.append
            with self.assertRaises(StopIteration):
                runner.prepare_garden()
            self.assertTrue(any('权限不足' in message for message in messages))

    def test_uncertain_harvest_never_repeats_until_state_confirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home'], folder)
            runner.mark_pending('收获')
            with self.assertRaisesRegex(farm.FarmStopped, '不会重复点击'):
                runner.run_cycle()
            self.assertEqual(device.clicks, [])
            self.assertTrue((Path(folder) / 'farm_pending.json').exists())

    def test_existing_crop_countdown_is_based_on_selected_screenshot(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            runner.vision.basket_position = lambda image: None
            runner.popup_text = lambda image: '黄色向日葵 生长期 00:00:30'
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(runner.observed_maturity_at, 1032)

    def test_time_without_label_prevents_harvest_and_sets_due_time(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            runner.popup_text = lambda image: '杂字 00:06:44 可收获'
            runner.click_batch = MagicMock()
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
                self.assertEqual(farm.runner_next_check_seconds(runner, 0), 406)
            self.assertFalse(runner.retry_soon)
            runner.click_batch.assert_not_called()

    def test_supplementary_ocr_finds_time_without_initial_time_or_label(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            runner.vision.basket_position = lambda image: None
            runner.popup_text = lambda image: '无法识别'
            runner.popup_countdown_text = lambda image: '杂字 00:06:44'
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(runner.observed_maturity_at, 1406)

    def test_countdown_rechecks_growth_label_when_crop_name_is_missed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            runner.vision.basket_position = lambda image: None
            runner.popup_text = lambda image: '00:00:30'
            runner.popup_countdown_text = lambda image: '成长期 00:00:30'
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(runner.observed_maturity_at, 1032)

    def test_countdown_rechecks_seedling_label_when_crop_name_is_missed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            runner.vision.basket_position = lambda image: None
            runner.popup_text = lambda image: '幼苗期 00:14:23'
            runner.popup_countdown_text = lambda image: '幼苗期 00:14:23'
            runner.minutes = 15
            with patch('farm.time.time', return_value=1000):
                self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(runner.observed_maturity_at, 1865)

    def test_ground_edge_locates_shifted_plant_and_empty_garden(self):
        fixtures = Path(__file__).parent / 'fixtures'
        vision = farm.FarmVision(ASSETS)
        with Image.open(fixtures / 'grid_buds.png') as image:
            vision.grid = vision.detect_grid(image)
        for name, expected in [('reset_shifted.png', 'plant'), ('reset_shifted_empty.png', 'empty')]:
            with self.subTest(name=name), Image.open(fixtures / name) as image:
                self.assertEqual([state for state, _ in vision.plots(image)], [expected] * 12)
        with Image.open(fixtures / 'reset_shifted.png') as source:
            image = source.convert('RGB')
        draw = ImageDraw.Draw(image)
        draw.rectangle((305, 1030, 325, 1060), fill='black')
        self.assertEqual(vision.board_position(image), (348, 1038))

    def test_basket_confirms_maturity_without_label(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'empty', 'seedbar', 'planted'], folder)
            runner.popup_text = lambda image: '成熟期'
            scores = iter([.927, .974])
            runner.vision.harvest_label_score = lambda image: next(scores)
            waits = []
            runner.wait = lambda seconds: waits.append(seconds)
            self.assertEqual(runner.run_cycle(), (1, 1))
            self.assertNotIn(2, waits)
            self.assertFalse(runner.retry_soon)
            self.assertEqual(len(device.clicks), 4)

    def test_reset_closes_actual_basket_before_entering_space(self):
        fixtures = Path(__file__).parent / 'fixtures'
        def load(name):
            with Image.open(fixtures / name) as image:
                return image.convert('RGB')
        basket = load('reset_basket.png')
        with tempfile.TemporaryDirectory() as folder:
            device = Device([load('reset_shifted.png'), load('reset_space.png'),
                             load('grid_buds.png'), load('grid_buds.png')])
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), lambda _: None)
            result = runner.reset_garden(basket)
            self.assertIsNotNone(runner.vision.board_position(result))
            self.assertEqual(len(device.clicks), 3)
            self.assertEqual(device.clicks[0], (round(790 * 1260 / 852), round(500 * 2844 / 1920)))

    def test_mixed_plot_states_are_rechecked_and_not_harvested(self):
        class MixedVision(Vision):
            def plots(self, image):
                return [('plant', (400, 1050)), ('empty', (490, 1092))]
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'home'], folder)
            runner.vision = MixedVision()
            with self.assertRaisesRegex(farm.FarmStopped, '地块状态不一致'):
                runner.run_cycle()
            self.assertEqual(device.clicks, [])

    def test_visual_harvest_label_matches_actual_mature_screens(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        for name in ('harvest_ocr_missed.png', 'white_mature_selected.png'):
            with self.subTest(name=name), Image.open(fixtures / name) as image:
                self.assertGreaterEqual(vision.harvest_label_score(image), .93)
        for name in ('white_buds.png', 'grid_empty.png', 'grid_buds.png', 'white_mature.png', 'first_seedbar.png'):
            with self.subTest(name=name), Image.open(fixtures / name) as image:
                self.assertLess(vision.harvest_label_score(image), .93)

    def test_visual_label_recovers_ocr_failure_but_requires_basket(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'empty'], folder)
            runner.popup_text = lambda image: '可收区'
            runner.vision.harvest_label_score = lambda image: .99
            original = device.click
            def stop_before_sowing(x, y):
                original(x, y)
                if len(device.clicks) == 3:
                    raise RuntimeError('播种步骤')
            device.click = stop_before_sowing
            with self.assertRaisesRegex(RuntimeError, '播种步骤'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 3)
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            runner.popup_text = lambda image: '可收区'
            runner.vision.harvest_label_score = lambda image: .99
            runner.vision.basket_position = lambda image: None
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 2)

    def test_grid_detects_twelve_empty_buds_and_mature_plots(self):
        vision = farm.FarmVision(ASSETS)
        for filename, state in [('grid_empty.png', 'empty'), ('grid_buds.png', 'plant'), ('grid_mature.png', 'plant')]:
            with self.subTest(filename=filename), Image.open(Path(__file__).parent / 'fixtures' / filename) as image:
                vision.grid = vision.detect_grid(image)
                self.assertEqual(len(vision.grid), 12)
                self.assertEqual([s for s, _ in vision.plots(image)], [state] * 12)
                self.assertEqual(vision.visibly_inconsistent_plants(image, vision.plots(image)), [])

    def test_pink_mature_flowers_and_leaf_covered_plot_edges(self):
        vision = farm.FarmVision(ASSETS)
        with Image.open(Path(__file__).parent / 'fixtures' / 'grid_pink_mature.jpg') as image:
            vision.grid = vision.detect_grid(image)
            self.assertEqual(vision.grid, [(row, col) for row in range(4) for col in range(4)])
            plots = vision.plots(image)
            self.assertEqual([state for state, _ in plots], ['plant'] * 16)
            self.assertEqual(vision.visibly_inconsistent_plants(image, plots), [])

    def test_pink_mature_animation_at_both_garden_positions(self):
        for number in range(1, 5):
            with self.subTest(frame=number), Image.open(Path(__file__).parent / 'fixtures' / f'grid_pink_animation_{number}.jpg') as image:
                vision = farm.FarmVision(ASSETS)
                vision.grid = vision.detect_grid(image)
                self.assertEqual(len(vision.grid), 16)
                self.assertEqual([state for state, _ in vision.plots(image)], ['plant'] * 16)

    def test_evening_pink_animation_matches_with_small_shifts(self):
        for number in range(1, 7):
            with self.subTest(frame=number), Image.open(Path(__file__).parent / 'fixtures' / f'grid_pink_evening_{number}.jpg') as image:
                vision = farm.FarmVision(ASSETS)
                vision.grid = vision.detect_grid(image)
                self.assertEqual(len(vision.grid), 16)
                self.assertEqual([state for state, _ in vision.plots(image)], ['plant'] * 16)

    def test_one_obscured_crop_remains_unknown_among_recognized_plants(self):
        with Image.open(Path(__file__).parent / 'fixtures' / 'grid_pink_animation_1.jpg') as source:
            image = source.convert('RGB')
        vision = farm.FarmVision(ASSETS)
        vision.grid = vision.detect_grid(image)
        x, y = vision.plots(image)[3][1]
        sx, sy = image.width / farm.VIRTUAL[0], image.height / farm.VIRTUAL[1]
        ImageDraw.Draw(image).rectangle(((x-23)*sx, (y-56)*sy, (x+23)*sx, (y-9)*sy), fill='black')
        self.assertEqual(vision.plots(image)[3][0], 'unknown')

    def test_obscured_plot_still_stops_grid_detection(self):
        vision = farm.FarmVision(ASSETS)
        with Image.open(Path(__file__).parent / 'fixtures' / 'grid_pink_mature.jpg') as source:
            image = source.convert('RGB')
        x, y = vision.board_position(image)
        draw = ImageDraw.Draw(image)
        # The source image is larger than the vision's virtual coordinates.
        sx, sy = image.width / farm.VIRTUAL[0], image.height / farm.VIRTUAL[1]
        draw.rectangle((int((x-50)*sx), int((y-5)*sy), int((x+50)*sx), int((y+20)*sy)), fill='black')
        with self.assertRaisesRegex(farm.FarmStopped, '识别不清'):
            vision.detect_grid(image)

    def test_grid_multiframe_resolves_animation_and_rejects_conflicts(self):
        class AnimatedVision(Vision):
            grid = None
            def detect_grid(self, image, allow_uncertain=False):
                if not allow_uncertain:
                    raise farm.FarmStopped('地块被遮挡')
                if image == 'first':
                    return ([(0, 0)], [(0, 1)])
                if image == 'second':
                    return ([(0, 0), (0, 1)], [])
                return ([(0, 1)], [])
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(['second'], folder)
            del runner.detect_daily_grid
            runner.vision = AnimatedVision()
            runner.vision.plots = lambda image: [('plant', (100, 100)), ('plant', (200, 100))]
            runner.wait = lambda seconds: None
            image = Image.new('RGB', farm.VIRTUAL)
            # Use a saved grid so this test exercises the normal daily path.
            from datetime import date
            (Path(folder) / 'farm_grid.json').write_text(json.dumps({
                'date': date.today().isoformat(), 'device': None,
                'plots': [[0, 0], [0, 1]]}), encoding='utf-8')
            runner.vision.detect_grid = MagicMock(side_effect=[
                farm.FarmStopped('地块被遮挡'), ([(0, 0)], [(0, 1)]),
                ([(0, 0), (0, 1)], [])])
            self.assertEqual(runner.detect_daily_grid(image), 'second')
            self.assertEqual(runner.vision.grid, [(0, 0), (0, 1)])
            runner.vision.detect_grid = MagicMock(side_effect=[
                farm.FarmStopped('地块被遮挡'), ([(0, 0)], [(0, 1)]),
                ([(0, 1)], []), ([(0, 1)], []), ([(0, 1)], [])])
            runner.screenshot = lambda: 'second'
            with self.assertRaisesRegex(farm.FarmStopped, '不一致'):
                runner.detect_daily_grid(image)

    def test_changed_grid_requires_manual_redetection(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner([], folder)
            runner.vision = farm.FarmVision(ASSETS)
            del runner.detect_daily_grid
            image = Image.open(Path(__file__).parent / 'fixtures' / 'grid_buds.png').convert('RGB')
            runner.detect_daily_grid(image, force=True)
            changed = image.copy()
            draw = ImageDraw.Draw(changed)
            x, y = 519 - 270, 1127 + 126
            color = image.getpixel((484, 1132))
            for dx in (-35, 35):
                draw.rectangle((x+dx-4, y+2, x+dx+3, y+7), fill=color)
            with self.assertRaisesRegex(farm.FarmStopped, '重新检测地块'):
                runner.detect_daily_grid(changed)
            runner.detect_daily_grid(changed, force=True)
            self.assertEqual(len(runner.vision.grid), 13)

    def test_large_batch_checks_screen_between_groups(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, _ = self.make_runner(['selected'], folder)
            runner.device_batch = True
            with patch.object(runner, 'click_batch_on_device') as send:
                runner.click_batch((430, 1730), 25)
            self.assertEqual([call.args[1] for call in send.call_args_list], [24, 1])

    def test_twelve_plots_use_one_device_command(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.device_batch = True
            device.command = unittest.mock.Mock(return_value=('touch down 636 2563\ntouch up 636 2563\n') * 12)
            runner.click_batch((430, 1730), 12)
            device.command.assert_called_once()
            args = device.command.call_args.args
            self.assertEqual(args.count('-d'), 12)
            self.assertEqual(args.count('-u'), 12)

    def make_runner(self, images, folder):
        device = Device(images)
        runner = farm.FarmRunner(device, ASSETS, folder, '黄色向日葵', 1,
                                 ASSETS / 'yellow.png', Stop(), lambda message: None)
        runner.vision = Vision()
        runner.detect_daily_grid = lambda image: image
        runner.popup_text = lambda image: '成熟期 可收获' if image == 'selected' else ''
        return runner, device

    def test_single_harvest_and_plant_checks_each_transition(self):
        with tempfile.TemporaryDirectory() as folder, patch('farm.PLOTS', [(0, 0)]):
            runner, device = self.make_runner(['home', 'selected', 'empty', 'seedbar', 'planted'], folder)
            self.assertEqual(runner.run_cycle(), (1, 1))
            self.assertEqual(len(device.clicks), 4)
            self.assertTrue((Path(folder) / 'farm_state.json').is_file())

    def test_unknown_plot_is_rechecked_before_harvesting(self):
        class TransientVision(Vision):
            def plots(self, image):
                if image == 'uncertain':
                    return [('unknown', (400, 1050))]
                return super().plots(image)
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['uncertain', 'home', 'selected', 'empty', 'seedbar', 'planted'], folder)
            runner.vision = TransientVision()
            self.assertEqual(runner.run_cycle(), (1, 1))
            self.assertEqual(len(device.clicks), 4)

    def test_unknown_plot_after_recheck_does_not_click(self):
        class UnknownVision(Vision):
            def plots(self, image): return [('unknown', (400, 1050))]
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'home'], folder)
            runner.vision = UnknownVision()
            with self.assertRaisesRegex(farm.FarmStopped, '状态无法判断'):
                runner.run_cycle()
            self.assertEqual(device.clicks, [])

    def test_unconfirmed_harvest_stops_without_planting(self):
        with tempfile.TemporaryDirectory() as folder, patch('farm.PLOTS', [(0, 0)]):
            runner, device = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            with self.assertRaisesRegex(farm.FarmStopped, '批量收获后确认空地'):
                runner.run_cycle()
            self.assertEqual(len(device.clicks), 2)

    def test_harvest_repositions_once_and_does_not_repeat_basket_click(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'shifted', 'seedbar', 'planted'], folder)
            runner.vision.grid = [(0, 0)]
            original_plots = runner.plots
            def plots(image):
                if image == 'shifted':
                    raise farm.GardenPositionUnavailable('画面偏移')
                return original_plots(image)
            runner.plots = plots
            with patch.object(runner, 'reset_garden', return_value='empty') as reset:
                self.assertEqual(runner.run_cycle(), (1, 1))
            reset.assert_called_once_with('shifted')
            self.assertEqual(len(device.clicks), 4)

    def test_harvest_reset_rejects_changed_grid_without_sowing(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'shifted'], folder)
            runner.vision.grid = [(0, 0), (0, 1)]
            original_plots = runner.plots
            def plots(image):
                if image == 'shifted':
                    raise farm.GardenPositionUnavailable('画面偏移')
                return original_plots(image)
            runner.plots = plots
            with patch.object(runner, 'reset_garden', return_value='empty'):
                with self.assertRaisesRegex(farm.FarmStopped, '地块与本轮记录不一致'):
                    runner.run_cycle()
            self.assertEqual(len(device.clicks), 2)

    def test_harvest_reset_still_requires_confirmed_empty_plots(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'selected', 'shifted', 'home'], folder)
            runner.vision.grid = [(0, 0)]
            original_plots = runner.plots
            def plots(image):
                if image == 'shifted':
                    raise farm.GardenPositionUnavailable('画面偏移')
                return original_plots(image)
            runner.plots = plots
            with patch.object(runner, 'reset_garden', return_value='home'):
                with self.assertRaisesRegex(farm.FarmStopped, '批量收获后确认空地'):
                    runner.run_cycle()
            self.assertEqual(len(device.clicks), 2)

    def test_planting_repositions_and_confirms_without_repeating_seed_click(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['empty', 'empty', 'seedbar', 'shifted'], folder)
            runner.vision.grid = [(0, 0)]
            original_plots = runner.plots
            def plots(image):
                if image == 'shifted':
                    raise farm.GardenPositionUnavailable('画面偏移')
                return original_plots(image)
            runner.plots = plots
            with patch.object(runner, 'reset_garden', return_value='planted') as reset:
                self.assertEqual(runner.run_cycle(), (0, 1))
            reset.assert_called_once_with('shifted')
            self.assertEqual(len(device.clicks), 2)
            state = json.loads((Path(folder) / 'farm_state.json').read_text(encoding='utf-8'))
            self.assertTrue(state['confirmed'])

    def test_planting_reset_grid_mismatch_keeps_result_unconfirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['empty', 'empty', 'seedbar', 'shifted'], folder)
            runner.vision.grid = [(0, 0), (0, 1)]
            original_plots = runner.plots
            def plots(image):
                if image == 'shifted':
                    raise farm.GardenPositionUnavailable('画面偏移')
                return original_plots(image)
            runner.plots = plots
            with patch.object(runner, 'reset_garden', return_value='planted'):
                with self.assertRaisesRegex(farm.FarmStopped, '播种后复位时地块与本轮记录不一致'):
                    runner.run_cycle()
            self.assertEqual(len(device.clicks), 2)
            state = json.loads((Path(folder) / 'farm_state.json').read_text(encoding='utf-8'))
            self.assertFalse(state['confirmed'])

    def test_known_reward_popup_reports_partial_batch_without_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.vision.plots = unittest.mock.Mock(side_effect=farm.FarmStopped('地块位置不可识别'))
            device.recognize = unittest.mock.Mock(return_value='图鉴等级奖励')
            with self.assertRaisesRegex(farm.FarmStopped, '图鉴等级奖励.*部分执行'):
                runner.plots(Image.new('RGB', (1260, 2844)))
            self.assertEqual(device.clicks, [])

    def test_detected_actual_seedbar_templates(self):
        with Image.open(ASSETS / 'yellow.png') as image:
            self.assertEqual(image.size, (80, 90))

    def test_white_sprouts_are_not_mistaken_for_empty_plots(self):
        vision = farm.FarmVision(ASSETS)
        for name, expected in [('white_sprouts.png', 'plant'), ('white_buds.png', 'plant'), ('white_mature.png', 'plant'), ('green.png', 'plant'), ('empty.png', 'empty')]:
            with Image.open(Path(__file__).parent / 'fixtures' / name) as image:
                states = [state for state, _ in vision.plots(image)]
            self.assertEqual(states, [expected] * 10, name)

    def test_empty_plots_among_white_flowers_are_not_detected_as_mature(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        with Image.open(fixtures / 'white_mature.png') as f: white = f.convert('RGB')
        with Image.open(fixtures / 'empty.png') as f: empty = f.convert('RGB')
        white_anchor, empty_anchor = vision.anchor(white), vision.anchor(empty)
        for index, (dx, dy) in enumerate(farm.PLOTS):
            modified = white.copy()
            x, y = white_anchor[0] + dx, white_anchor[1] + dy
            ex, ey = empty_anchor[0] + dx, empty_anchor[1] + dy
            modified.paste(empty.crop((ex-42, ey-110, ex+42, ey+18)), (x-42, y-110))
            self.assertEqual(vision.plots(modified)[index][0], 'empty', index)

    def test_selected_white_flower_is_closed_before_classification(self):
        fixtures = Path(__file__).parent / 'fixtures'
        with Image.open(fixtures / 'white_mature_selected.png') as f: selected = f.convert('RGB')
        with Image.open(fixtures / 'white_mature.png') as f: home = f.convert('RGB')
        with tempfile.TemporaryDirectory() as folder:
            device = Device([home])
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), lambda message: None)
            self.assertIsNotNone(runner.vision.basket_position(selected))
            restored = runner.close_overlay(selected)
            self.assertEqual([state for state, _ in runner.plots(restored)], ['plant'] * 10)
            self.assertEqual(len(device.clicks), 1)

    def test_visibly_mixed_crop_is_detected_without_rejecting_uniform_samples(self):
        vision = farm.FarmVision(ASSETS)
        for name in ('white_sprouts.png', 'white_buds.png', 'white_mature.png', 'green.png'):
            with Image.open(Path(__file__).parent / 'fixtures' / name) as image:
                self.assertEqual(vision.visibly_inconsistent_plants(image, vision.plots(image)), [], name)
        with Image.open(Path(__file__).parent / 'fixtures' / 'crop_icons1_safe.png') as image:
            self.assertTrue(vision.visibly_inconsistent_plants(image, vision.plots(image)))

    def test_seedbar_recognized_while_scrolling_and_colours_not_confused(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        for page in (1, 2, 3):
            with Image.open(fixtures / f'seedbar_scroll_{page}.png') as image:
                self.assertTrue(vision.seedbar_visible(image), page)
        with Image.open(fixtures / 'seedbar_scroll_1.png') as image:
            self.assertIsNotNone(vision.seed_position(image, vision.load('pink_zhumeng.png')))
        with Image.open(fixtures / 'seedbar_scroll_2.png') as image:
            self.assertIsNotNone(vision.seed_position(image, vision.load('blue_zhumeng.png')))
        with Image.open(fixtures / 'first_seedbar.png') as image:
            missing_white = image.copy(); missing_white.paste((0, 0, 0), (460, 1640, 540, 1730))
            self.assertIsNone(vision.seed_position(missing_white, vision.load('white_chuxin.png')))
            self.assertIsNotNone(vision.seed_position(missing_white, vision.load('pink_chuxin.png')))

    def test_seedbar_border_survives_clipped_crops(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        with Image.open(fixtures / 'seedbar_clipped.png') as image:
            self.assertTrue(vision.seedbar_visible(image))
        for name in ('reset_shifted.png', 'reset_shifted_empty.png', 'reset_basket.png', 'white_mature_selected.png'):
            with self.subTest(name=name), Image.open(fixtures / name) as image:
                self.assertFalse(vision.seedbar_visible(image))

    def test_crop_search_continues_after_clipped_icon(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['fully_visible'], folder)
            device.command = unittest.mock.MagicMock()
            runner.vision.seedbar_visible = lambda image: True
            runner.vision.seed_position = lambda image, template: (400, 1680) if image == 'fully_visible' else None
            position, image = runner.crop_position('clipped')
            self.assertEqual((position, image), ((400, 1680), 'fully_visible'))
            args = device.command.call_args.args
            self.assertLess(abs(int(args[4]) - int(args[6])), 350)

    def test_blue_bell_calibration_on_live_scrolled_frames(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        template = vision.load(str(fixtures / 'blue_tinghai_live.png'))
        with Image.open(fixtures / 'seedbar_live_1.png') as image:
            self.assertIsNone(vision.seed_position(image, template))
        for page in (3, 4):
            with self.subTest(page=page), Image.open(fixtures / f'seedbar_live_{page}.png') as image:
                self.assertIsNotNone(vision.seed_position(image, template))
                without_blue = image.copy()
                x, y = vision.seed_position(image, template)
                ImageDraw.Draw(without_blue).rectangle((x-60, y-55, x+60, y+55), fill='black')
                self.assertIsNone(vision.seed_position(without_blue, template))

    def test_batch_harvest_clicks_basket_without_intermediate_screenshots(self):
        class BatchVision(Vision):
            def plots(self, image):
                return [('plant' if image in ('home', 'selected') else 'empty', (400 + i, 1050)) for i in range(3)]
        with tempfile.TemporaryDirectory() as folder, patch('farm.PLOTS', [(0, 0)] * 3):
            runner, device = self.make_runner(['home', 'selected', 'empty'], folder)
            runner.vision = BatchVision()
            # Stop at the first sowing click after the harvest verification.
            original = device.click
            def stop_after_harvest(x, y):
                original(x, y)
                if len(device.clicks) == 5:
                    raise RuntimeError('sowing reached')
            device.click = stop_after_harvest
            with self.assertRaisesRegex(RuntimeError, 'sowing reached'):
                runner.run_cycle()
            self.assertEqual(device.clicks[1], device.clicks[2])
            self.assertEqual(device.clicks[2], device.clicks[3])

    def test_click_pacing_accounts_for_command_duration(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            waits = []
            runner.wait = lambda seconds: waits.append(seconds)
            with patch('farm.time.monotonic', side_effect=[10.0, 10.2, 10.2, 20.0, 20.8, 20.8, 30.0, 30.1]):
                runner.click_batch((430, 1730), 3)
            self.assertEqual(len(device.clicks), 3)
            self.assertAlmostEqual(waits[0], .4)
            self.assertEqual(waits[1], 0)

    def test_custom_interval_and_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.click_interval = .9
            waits = []
            runner.wait = lambda seconds: waits.append(seconds)
            with patch('farm.time.monotonic', side_effect=[10.0, 10.2, 10.2, 20.0, 20.1]):
                runner.click_batch((430, 1730), 2)
            self.assertAlmostEqual(waits[0], .7)
            with self.assertRaises(ValueError):
                farm.FarmRunner(device, ASSETS, folder, '黄色向日葵', 1, ASSETS / 'yellow.png',
                                Stop(), lambda message: None, click_interval=.04)
            farm.FarmRunner(device, ASSETS, folder, '黄色向日葵', 1, ASSETS / 'yellow.png',
                            Stop(), lambda message: None, click_interval=.05)

    def test_wait_uses_confirmed_time_and_handles_unknown_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            state = {'crop': '长周期作物', 'maturity_minutes': 30,
                     'last_attempt_at': 1000, 'confirmed': True}
            (Path(folder) / 'farm_state.json').write_text(json.dumps(state), encoding='utf-8')
            self.assertEqual(farm.next_check_seconds(folder, '长周期作物', 30, 0, now=1100), 1702)
            self.assertEqual(farm.next_check_seconds(folder, '另一种作物', 30, 0, now=1100), 180)
            self.assertEqual(farm.next_check_seconds(folder, '长周期作物', 30, 1, now=1100), 1802)
            self.assertEqual(farm.next_check_seconds(folder, '长周期作物', 30, 0, now=3000), 180)

    def test_leftover_basket_is_closed_before_next_cycle(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home'], folder)
            result = runner.close_overlay('basket')
            self.assertEqual(result, 'home')
            self.assertEqual(len(device.clicks), 1)

    def test_unconfirmed_maturity_closes_panel_before_waiting(self):
        with tempfile.TemporaryDirectory() as folder, patch('farm.PLOTS', [(0, 0)]):
            runner, device = self.make_runner(['home', 'selected', 'home', 'home'], folder)
            runner.popup_text = lambda image: ''
            runner.vision.basket_position = lambda image: None
            self.assertEqual(runner.run_cycle(), (0, 0))
            self.assertEqual(len(device.clicks), 2)  # inspect crop, then close panel

    def test_auto_open_only_if_foreground_is_not_star(self):
        class OpeningDevice(Device):
            def __init__(self):
                super().__init__([Image.new('RGB', (852, 1920)), Image.new('RGB', (852, 1920))])
                self.calls = []
            def foreground_bundles(self):
                self.calls.append('foreground')
                return {'other'} if self.calls.count('foreground') == 1 else {farm.STAR_BUNDLE}
            def start_star_service(self): self.calls.append('start')
        with tempfile.TemporaryDirectory() as folder:
            device = OpeningDevice()
            runner = farm.FarmRunner(device, ASSETS, folder, '黄色向日葵', 1,
                                     ASSETS / 'yellow.png', Stop(), lambda message: None, auto_open=True)
            runner.vision = Vision()
            runner.prepare_garden()
            self.assertEqual(device.calls.count('start'), 1)

    def test_auto_open_does_not_start_if_focus_is_unknown(self):
        class UnknownDevice(Device):
            def __init__(self): super().__init__([Image.new('RGB', (852, 1920))]); self.started = False
            def foreground_bundles(self): raise RuntimeError('无法确认窗口')
            def start_star_service(self): self.started = True
        with tempfile.TemporaryDirectory() as folder:
            device = UnknownDevice()
            runner = farm.FarmRunner(device, ASSETS, folder, '黄色向日葵', 1,
                                     ASSETS / 'yellow.png', Stop(), lambda message: None, auto_open=True)
            runner.vision = Vision()
            with self.assertRaisesRegex(farm.FarmStopped, '无法确认前台'):
                runner.prepare_garden()
            self.assertFalse(device.started)

    def test_device_batch_uses_one_command_and_correct_press_spacing(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.device_batch = True; runner.click_interval = .2
            calls = []
            def command(*args, **kwargs):
                calls.append((args, kwargs)); return ('touch down 636 2563\ntouch up 636 2563\n') * 3
            device.command = command
            runner.click_batch((430, 1730), 3)
            self.assertEqual(len(calls), 1)
            args = calls[0][0]
            self.assertEqual(args[:3], ('shell', 'uinput', '-T'))
            self.assertEqual(args.count('-d'), 3); self.assertEqual(args.count('-u'), 3)
            self.assertEqual(args.count('160'), 2)
            self.assertEqual(device.clicks, [])

    def test_device_batch_uncertain_result_never_replays(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.device_batch = True
            device.command = unittest.mock.Mock(return_value='parameter error')
            with self.assertRaisesRegex(farm.FarmStopped, '未自动重试'):
                runner.click_batch((430, 1730), 3)
            device.command.assert_called_once()
            self.assertEqual(device.clicks, [])

    def test_device_batch_rejects_wrong_coordinates_and_order(self):
        with tempfile.TemporaryDirectory() as folder:
            for output in [
                'touch down 1 2\ntouch up 1 2\n',
                'touch up 636 2563\ntouch down 636 2563\n',
            ]:
                runner, device = self.make_runner([], folder)
                runner.device_batch = True
                device.command = unittest.mock.Mock(return_value=output)
                with self.assertRaisesRegex(farm.FarmStopped, '坐标与预期不一致'):
                    runner.click_batch((430, 1730), 1)
                device.command.assert_called_once()
                self.assertEqual(device.clicks, [])

    def test_device_batch_pause_waits_for_group_and_never_repeats(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['after'], folder)
            runner.device_batch = True
            def command(*args, **kwargs):
                runner.stop.stopped = True
                return ('touch down 636 2563\ntouch up 636 2563\n') * 3
            device.command = unittest.mock.Mock(side_effect=command)
            with self.assertRaisesRegex(farm.FarmStopped, '当前一组已经发送'):
                runner.click_batch((430, 1730), 3)
            device.command.assert_called_once()
            self.assertEqual(device.clicks, [])

    def test_desktop_card_opens_when_direct_start_does_not_foreground(self):
        class DesktopDevice(Device):
            def __init__(self):
                super().__init__([Image.new('RGB', (852, 1920)), Image.new('RGB', (852, 1920))])
                self.states = iter([{'com.ohos.sceneboard.desktop'}, {'com.ohos.sceneboard.desktop'},
                                    {'com.ohos.sceneboard.desktop'}, {farm.STAR_BUNDLE}])
                self.started = 0
            def foreground_bundles(self): return next(self.states)
            def start_star_service(self): self.started += 1
            def desktop_star_card(self): return (331, 1723)
        with tempfile.TemporaryDirectory() as folder:
            device = DesktopDevice()
            runner = farm.FarmRunner(device, ASSETS, folder, '黄色向日葵', 1,
                                     ASSETS / 'yellow.png', Stop(), lambda message: None, auto_open=True)
            runner.vision = Vision()
            runner.prepare_garden()
            self.assertEqual(device.started, 1)
            self.assertEqual(device.clicks, [(331, 1723)])

if __name__ == '__main__': unittest.main()
