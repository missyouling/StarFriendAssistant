import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from PIL import Image, ImageDraw
import farm
from page_positions import PagePositions

ASSETS = Path(__file__).resolve().parents[1] / 'assets' / 'farm'
# Known plots in the older classification fixtures, which crop out the rim.
CROPPED_OFFSETS = [(14, -126), (-77, -84), (-168, -42), (104, -84), (14, -42),
                   (-77, 0), (194, -42), (104, 0), (288, 0), (194, 42)]


def cropped_points(cx, cy):
    return [(cx + x, cy + y) for x, y in CROPPED_OFFSETS]


def fully_unlocked_garden():
    image = Image.new('RGB', farm.VIRTUAL)
    with Image.open(Path(__file__).parent / 'fixtures' / 'fully_unlocked_garden_board.jpg') as crop:
        image.paste(crop, (0, 1040))
    return image

class Stop:
    def __init__(self): self.stopped = False
    def wait(self, seconds): return self.stopped
    def is_set(self): return self.stopped

class Device:
    class Frame(str):
        size = (1260, 2844)
    def __init__(self, screenshots):
        self.screenshots = iter(screenshots)
        self.clicks = []
        self.garden_keys = []
    def screenshot(self, label):
        image = next(self.screenshots)
        return self.Frame(image) if isinstance(image, str) else image
    def foreground_bundles(self): return {farm.STAR_BUNDLE}
    def garden_input(self, points, *args, **kwargs):
        if args[-1] == 'Back':
            self.garden_keys.append('Back')
        else:
            return self.command(*args, **kwargs)
    def click(self, x, y): self.clicks.append((x, y))

class Vision:
    grid = [(0, 0)]
    def plot_points(self, image, grid=None): return [(400+i*90, 1050) for i, _ in enumerate(grid or self.grid)]
    def countdown_popup_score(self, image): return 0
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
                self.assertTrue(any('地块边界 ' in line for line in logs))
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
                runner = farm.FarmRunner(Device([space, space.copy(), source, source.copy()]), ASSETS, folder,
                                         '白色初心蕊', 15, ASSETS / 'white_chuxin.png', Stop(), logs.append)
                with self.assertRaisesRegex(farm.GardenCalibrationRequired, '无法唯一确认'):
                    runner.reset_garden(source)
                self.assertEqual(len(runner.device.clicks), 2)
                self.assertEqual(sum('返回花园检查' in entry for entry in logs), 2)
                self.assertTrue(any('无法可靠定位地块边界' in entry for entry in logs))

    def test_fully_unlocked_garden_needs_only_board_rim(self):
        image = fully_unlocked_garden().resize((1080, 2504), Image.Resampling.LANCZOS)
        with tempfile.TemporaryDirectory() as folder:
            device = Device([image])
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), lambda _: None)
            garden = runner.prepare_garden()
            self.assertEqual(runner.vision.board_position(garden), (519, 1127))
            self.assertEqual(runner.vision.detect_grid(garden),
                             [(row, col) for row in range(6) for col in range(4)])
            self.assertEqual(len(runner.vision.plots(garden)), 24)
            self.assertEqual(device.clicks, [])

    def test_reset_returns_immediately_when_garden_is_confirmed(self):
        fixtures = Path(__file__).parent / 'fixtures'
        with (Image.open(fixtures / 'reset_shifted.png') as shifted,
              Image.open(fixtures / 'reset_space.png') as space,
              Image.open(fixtures / 'garden_caravan.jpg') as home):
            with tempfile.TemporaryDirectory() as folder:
                runner = farm.FarmRunner(Device([space, space.copy(), home]), ASSETS, folder,
                                         '白色初心蕊', 15, ASSETS / 'white_chuxin.png', Stop(), lambda _: None)
                with patch.object(runner, 'wait') as wait:
                    result = runner.reset_garden(shifted)
                self.assertIs(result, home)
                self.assertEqual(wait.call_count, 2)
                self.assertEqual(len(runner.device.clicks), 2)

    def test_countdown_clock_locates_moving_popup_and_falls_back(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.vision = farm.FarmVision(ASSETS)
            with Image.open(Path(__file__).parent / 'fixtures' / 'countdown_popup.png') as image:
                popup = image.convert('RGB').resize((220, 135), Image.Resampling.LANCZOS)
            for position in ((260, 920), (460, 1030), (320, 1290)):
                screen = Image.new('RGB', farm.VIRTUAL, 'black')
                screen.paste(popup, position)
                device.recognize = MagicMock(return_value='00:09:45')
                self.assertEqual(runner.popup_countdown_text(screen), '00:09:45')
                countdown = runner.vision.recognition_details(screen)[-1]
                self.assertTrue(countdown['accepted'])
                self.assertGreaterEqual(countdown['box'][1], position[1])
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
            device.foreground_bundles = MagicMock(return_value={farm.STAR_BUNDLE})
            device.set_overlay_visibility = MagicMock()
            with self.assertRaises(StopIteration):
                runner.prepare_garden()
            device.set_overlay_visibility.assert_called_once_with(False)

    def test_overlay_command_failure_does_not_stop_screen_check(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner([], folder)
            runner.auto_open = True
            runner.overlay_when_star_closed = True
            device.foreground_bundles = MagicMock(return_value={farm.STAR_BUNDLE})
            device.set_overlay_visibility = MagicMock(side_effect=RuntimeError('权限不足'))
            messages = []
            runner.log = messages.append
            with self.assertRaises(StopIteration):
                runner.prepare_garden()
            self.assertTrue(any('权限不足' in message for message in messages))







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


    def test_reset_closes_actual_basket_before_entering_space(self):
        fixtures = Path(__file__).parent / 'fixtures'
        def load(name):
            with Image.open(fixtures / name) as image:
                return image.convert('RGB')
        basket = load('reset_basket.png')
        with tempfile.TemporaryDirectory() as folder:
            device = Device([basket.copy(), basket.copy(), load('reset_shifted.png'), load('reset_space.png'), load('reset_space.png'),
                             load('garden_caravan.jpg')])
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), lambda _: None)
            result = runner.reset_garden(basket)
            self.assertIsNotNone(runner.vision.board_position(result))
            self.assertEqual(len(device.clicks), 2)
            self.assertEqual(device.garden_keys, ['Back'])


    @staticmethod
    def compact_board_view(dx=0, dy=0, *, size=farm.VIRTUAL):
        image = Image.new('RGB', farm.VIRTUAL)
        fixture = Path(__file__).parent / 'fixtures' / 'garden_compact_board.jpg'
        with Image.open(fixture) as crop:
            image.paste(crop, (60 + dx, 974 + dy))
        return image.resize(size, Image.Resampling.LANCZOS)

    def test_compact_board_recalculates_spacing_and_tracks_a_shift_for_same_device(self):
        cells = [(row, col) for row in range(6) for col in range(4)]
        phone_size = (1316, 2832)
        source = self.compact_board_view(size=phone_size)
        with tempfile.TemporaryDirectory() as folder:
            positions = PagePositions(folder, 'compact', phone_size, 'farm')
            vision = farm.FarmVision(ASSETS, positions)
            self.assertLess(vision.ground_match(vision.bgr(source))[0], .90)
            points = vision.plot_points(source, cells)
            self.assertEqual(len(set(points)), 24)
            for index, reference in ((0, (496, 1034)), (3, (705, 1130)),
                                     (20, (147, 1197)), (23, (357, 1296))):
                self.assertAlmostEqual(points[index][0], reference[0], delta=13)
                self.assertAlmostEqual(points[index][1], reference[1], delta=13)
            visible, uncertain = vision.detect_grid(source, allow_uncertain=True)
            self.assertGreaterEqual(len(visible), 21)
            self.assertIn((0, 0), uncertain)  # The tutorial hand is still visible.
            self.assertEqual(set(visible + uncertain), set(cells))
            self.assertTrue(positions.values.get('farm_geometry'))
            shifted = self.compact_board_view(27, -66, size=phone_size)
            reloaded = farm.FarmVision(ASSETS, PagePositions(folder, 'compact', phone_size, 'farm'))
            with patch.object(reloaded, 'calibrate_board', side_effect=AssertionError('expected live tracking')):
                shifted_points = reloaded.plot_points(shifted, cells)
            for (x, y), (new_x, new_y) in zip(points, shifted_points):
                self.assertAlmostEqual(new_x, x + 27, delta=2)
                self.assertAlmostEqual(new_y, y - 66, delta=2)
            self.assertFalse(PagePositions(folder, 'compact', (1080, 2504), 'farm').values)
            self.assertFalse(PagePositions(folder, 'other', phone_size, 'farm').values)

    def test_compact_board_calibrates_at_different_zoom_and_position(self):
        fixture = Path(__file__).parent / 'fixtures' / 'garden_compact_board.jpg'
        with Image.open(fixture) as source:
            for zoom, left, top, size in ((.83, 110, 891, (1080, 2504)),
                                          (1.08, 21, 920, (1440, 3120))):
                with self.subTest(zoom=zoom, size=size):
                    image = Image.new('RGB', farm.VIRTUAL)
                    scaled = source.resize((round(source.width * zoom), round(source.height * zoom)),
                                           Image.Resampling.LANCZOS)
                    image.paste(scaled, (left, top))
                    image = image.resize(size, Image.Resampling.LANCZOS)
                    vision = farm.FarmVision(ASSETS)
                    layout = vision.board_layout(image)
                    x, y = layout.point(5, 3)
                    self.assertAlmostEqual(x, left + (357 - 60) * zoom, delta=12)
                    self.assertAlmostEqual(y, top + (1296 - 974) * zoom, delta=12)
                    self.assertAlmostEqual(layout.dx, 68 * zoom, delta=5)
                    self.assertAlmostEqual(layout.dy, 33 * zoom, delta=4)

    @staticmethod
    def edge_clipped_board_view(dx=0, dy=0, *, size=farm.VIRTUAL):
        # Board-only crop from the 19:18 diagnostic. No account UI is retained.
        image = Image.new('RGB', farm.VIRTUAL)
        fixture = Path(__file__).parent / 'fixtures' / 'garden_edge_clipped_board.png'
        with Image.open(fixture) as crop:
            image.paste(crop, (dx, 1004 + dy))
        return image.resize(size, Image.Resampling.LANCZOS)

    def test_clipped_rim_can_initialize_or_replace_an_older_zoom(self):
        cells = [(row, col) for row in range(6) for col in range(4)]
        corners = {(0, 0): (512, 1052), (0, 3): (773, 1180),
                   (5, 0): (77, 1264), (5, 3): (338, 1392)}
        phone_size = (1316, 2832)
        source = self.edge_clipped_board_view(size=phone_size)
        with tempfile.TemporaryDirectory() as folder:
            positions = PagePositions(folder, 'same-device', phone_size, 'farm')
            old_view = farm.FarmVision(ASSETS, positions)
            old_layout = old_view.board_layout(self.compact_board_view(size=phone_size))
            self.assertAlmostEqual(old_layout.dx, 68, delta=5)
            reloaded = farm.FarmVision(ASSETS, PagePositions(folder, 'same-device', phone_size, 'farm'))
            for vision, force in ((reloaded, False), (farm.FarmVision(ASSETS), False), (old_view, True)):
                with self.subTest(vision=vision, force=force):
                    layout = vision.board_layout(source, force=force)
                    self.assertAlmostEqual(layout.dx, 87, delta=4)
                    for (row, column), (expected_x, expected_y) in corners.items():
                        x, y = layout.point(row, column)
                        self.assertAlmostEqual(x, expected_x, delta=12)
                        self.assertAlmostEqual(y, expected_y, delta=12)
                    self.assertEqual(vision.detect_grid(source, allow_uncertain=True), (cells, []))

    def test_clipped_rim_tracks_safe_changes_and_rejects_centers_near_or_off_screen(self):
        cells = [(row, col) for row in range(6) for col in range(4)]
        size = (1080, 2504)
        vision = farm.FarmVision(ASSETS)
        points = vision.plot_points(self.edge_clipped_board_view(size=size), cells)
        shifted = self.edge_clipped_board_view(10, -18, size=size)
        with patch.object(vision, 'calibrate_board', side_effect=AssertionError('expected live tracking')):
            shifted_points = vision.plot_points(shifted, cells)
        for (x, y), (new_x, new_y) in zip(points, shifted_points):
            self.assertAlmostEqual(new_x, x + 10, delta=2)
            self.assertAlmostEqual(new_y, y - 18, delta=2)
        for dx in (-85, -40, 40, 85):
            with self.subTest(dx=dx):
                blocked = self.edge_clipped_board_view(dx, 12, size=size)
                with self.assertRaisesRegex(farm.GardenPositionUnavailable, '重新检测地块'):
                    vision.plot_points(blocked, cells)

    def test_compact_board_cache_rejects_rim_without_a_live_grid(self):
        source = self.compact_board_view()
        vision = farm.FarmVision(ASSETS)
        vision.board_position(source)
        cached = vision.calibrated_board
        rim = (cached.rim_x, cached.rim_y, cached.rim_x + cached.rim_width, cached.rim_y + cached.rim_height)
        unrelated = Image.new('RGB', farm.VIRTUAL)
        unrelated.paste(source.crop(rim), rim[:2])
        with self.assertRaisesRegex(farm.GardenPositionUnavailable, '重新检测地块'):
            vision.plot_points(unrelated, [(5, 3)])

    def test_open_garden_recovers_confirmed_basket_with_missing_boundary(self):
        fixtures = Path(__file__).parent / 'fixtures'
        phone_size = (1316, 2832)
        with Image.open(fixtures / 'reset_basket.png') as source:
            blocked = source.convert('RGB')
        ImageDraw.Draw(blocked).rectangle((0, 1260, 630, 1560), fill=(25, 20, 0))
        blocked = blocked.resize(phone_size, Image.Resampling.LANCZOS)
        with Image.open(fixtures / 'garden_caravan.jpg') as source:
            cleared = source.convert('RGB').resize(phone_size, Image.Resampling.LANCZOS)
        with tempfile.TemporaryDirectory() as folder:
            device = Device([blocked, blocked.copy(), blocked.copy(), cleared])
            device.screen_size = phone_size
            device.page_positions = MagicMock(return_value=None)
            device.foreground_bundles = MagicMock(return_value={farm.STAR_BUNDLE})
            messages = []
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), messages.append, auto_open=True)
            with self.assertRaises(farm.GardenPositionUnavailable):
                runner.vision.board_position(blocked)
            with patch.object(runner.vision, 'harvest_label_score', return_value=.60):
                with self.assertRaises(farm.GardenPositionUnavailable):
                    runner.locate_open_garden(blocked, recover_basket=True)
                self.assertEqual(device.clicks, [])
            self.assertIs(runner.prepare_garden(), cleared)
            self.assertEqual(device.clicks, [])
            self.assertEqual(device.garden_keys, ['Back'])
            self.assertTrue(any('可收获' in entry for entry in messages))

    def test_visual_harvest_label_matches_actual_mature_screens(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        for name in ('harvest_ocr_missed.png', 'white_mature_selected.png'):
            with self.subTest(name=name), Image.open(fixtures / name) as image:
                self.assertGreaterEqual(vision.harvest_label_score(image), .93)
        for name in ('white_buds.png', 'grid_empty.png', 'grid_buds.png', 'white_mature.png', 'first_seedbar.png'):
            with self.subTest(name=name), Image.open(fixtures / name) as image:
                self.assertLess(vision.harvest_label_score(image), .93)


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

    def test_hidden_plots_can_only_reuse_matching_daily_device_grid(self):
        from datetime import date

        image = fully_unlocked_garden()
        grid = [(row, col) for row in range(6) for col in range(4)]
        with tempfile.TemporaryDirectory() as folder:
            device = Device([])
            device.device = 'farm-phone'
            logs = []
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), logs.append)
            path = Path(folder) / 'farm_grid.json'
            runner.detect_daily_grid(image)
            saved = json.loads(path.read_text(encoding='utf-8'))
            blocked = image.copy()
            x, y = runner.vision.plot_points(image)[0]
            ImageDraw.Draw(blocked).rectangle((x-50, y-5, x+50, y+20), fill='black')
            runner.screenshot = lambda: blocked
            self.assertIn((0, 0), runner.vision.detect_grid(blocked, allow_uncertain=True)[1])
            self.assertIs(runner.detect_daily_grid(blocked), blocked)
            self.assertEqual(runner.vision.grid, grid)
            self.assertTrue(any('补足 1 块' in line for line in logs))
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), saved)
            with self.assertRaisesRegex(farm.FarmStopped, '多帧复查'):
                runner.detect_daily_grid(blocked, force=True)
            for changes in ({'date': '2000-01-01'}, {'device': 'other-phone'},
                            {'plots': saved['plots'][1:]}, {'plots': saved['plots'][:-1]}):
                with self.subTest(changes=changes):
                    path.write_text(json.dumps(saved | changes), encoding='utf-8')
                    with self.assertRaisesRegex(farm.FarmStopped, '多帧复查'):
                        runner.detect_daily_grid(blocked)

    def test_beta_requires_repeated_support_and_keeps_daily_grid_independent(self):
        image = fully_unlocked_garden()
        grid = [(row, col) for row in range(6) for col in range(4)]
        with tempfile.TemporaryDirectory() as folder:
            device = Device([])
            device.device = 'farm-phone'
            settings = {'grid_model_beta': True}
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), lambda _: None,
                                     settings_provider=lambda: settings)
            runner.screenshot = lambda: image

            def obscured_grid(image, allow_uncertain=False):
                if allow_uncertain:
                    return grid[1:], [grid[0]]
                raise farm.FarmStopped('地块被遮挡')

            with patch.object(runner.vision, 'detect_grid', side_effect=obscured_grid), \
                    patch('farm_grid_model.PlotClassifier.unlocked') as model:
                model.side_effect = [True, False, False, False]
                with self.assertRaisesRegex(farm.FarmStopped, '多帧复查'):
                    runner.detect_daily_grid(image)
                model.side_effect = [True, True, False, False]
                runner.detect_daily_grid(image)
                self.assertEqual(runner.vision.grid, grid)
                self.assertFalse((Path(folder) / 'farm_grid.json').exists())
                model.reset_mock(side_effect=True)
                settings['grid_model_beta'] = False
                with self.assertRaisesRegex(farm.FarmStopped, '多帧复查'):
                    runner.detect_daily_grid(image)
                model.assert_not_called()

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
        runner.garden_page = lambda image, **kw: ('garden', 1., (0, 0))
        runner.detect_daily_grid = lambda image: image
        runner.popup_text = lambda image: '成熟期 可收获' if image == 'selected' else ''
        return runner, device











    def test_detected_actual_seedbar_templates(self):
        with Image.open(ASSETS / 'yellow.png') as image:
            self.assertEqual(image.size, (80, 90))

    def test_white_sprouts_are_not_mistaken_for_empty_plots(self):
        vision = farm.FarmVision(ASSETS)
        for name, expected, cx in [('white_sprouts.png', 'plant', 426), ('white_buds.png', 'plant', 426),
                                   ('white_mature.png', 'plant', 405), ('green.png', 'plant', 426),
                                   ('empty.png', 'empty', 334)]:
            with Image.open(Path(__file__).parent / 'fixtures' / name) as image:
                plots = vision.classify_plots(vision.bgr(image), cropped_points(cx, 1166))
            self.assertEqual([state for state, _ in plots], [expected] * 10, name)

    def test_empty_plots_among_white_flowers_are_not_detected_as_mature(self):
        vision = farm.FarmVision(ASSETS)
        fixtures = Path(__file__).parent / 'fixtures'
        with Image.open(fixtures / 'white_mature.png') as f: white = f.convert('RGB')
        with Image.open(fixtures / 'empty.png') as f: empty = f.convert('RGB')
        points = cropped_points(405, 1166)
        for index, ((x, y), (ex, ey)) in enumerate(zip(points, cropped_points(334, 1166))):
            modified = white.copy()
            modified.paste(empty.crop((ex-42, ey-110, ex+42, ey+18)), (x-42, y-110))
            plots = vision.classify_plots(vision.bgr(modified), points)
            self.assertEqual(plots[index][0], 'empty', index)

    def test_selected_white_flower_is_closed_before_classification(self):
        fixtures = Path(__file__).parent / 'fixtures'
        with Image.open(fixtures / 'white_mature_selected.png') as f: selected = f.convert('RGB')
        with Image.open(fixtures / 'white_mature.png') as f: home = f.convert('RGB')
        with tempfile.TemporaryDirectory() as folder:
            device = Device([selected.copy(), selected.copy(), home])
            runner = farm.FarmRunner(device, ASSETS, folder, '白色初心蕊', 15,
                                     ASSETS / 'white_chuxin.png', Stop(), lambda message: None)
            self.assertIsNotNone(runner.vision.basket_position(selected))
            # These legacy fixtures contain only a cropped garden; isolate the
            # board locator while testing actual basket-panel dismissal.
            runner.garden_page = MagicMock(return_value=('garden', 1., (0, 0)))
            runner.check_home_grid = MagicMock()
            with patch.object(runner.vision, 'board_position', return_value=(519, 1127)):
                restored = runner.close_overlay(selected)
            plots = runner.vision.classify_plots(runner.vision.bgr(restored), cropped_points(405, 1166))
            self.assertEqual([state for state, _ in plots], ['plant'] * 10)
            self.assertEqual(device.clicks, [])
            self.assertEqual(device.garden_keys, ['Back'])

    def test_visibly_mixed_crop_is_detected_without_rejecting_uniform_samples(self):
        vision = farm.FarmVision(ASSETS)
        for name, cx in (('white_sprouts.png', 426), ('white_buds.png', 426),
                         ('white_mature.png', 405), ('green.png', 426)):
            with Image.open(Path(__file__).parent / 'fixtures' / name) as image:
                plots = vision.classify_plots(vision.bgr(image), cropped_points(cx, 1166))
                self.assertEqual(vision.visibly_inconsistent_plants(image, plots), [], name)
        with Image.open(Path(__file__).parent / 'fixtures' / 'crop_icons1_safe.png') as image:
            plots = vision.classify_plots(vision.bgr(image), cropped_points(422, 1028))
            self.assertTrue(vision.visibly_inconsistent_plants(image, plots))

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

    def test_seedbar_search_survives_vertical_shift_and_changed_border_gap(self):
        vision = farm.FarmVision(ASSETS)
        fixture = Path(__file__).parent / 'fixtures' / 'seedbar_live_3.png'
        template = vision.load(str(fixture.with_name('blue_tinghai_live.png')))
        with Image.open(fixture) as source:
            original = vision.seed_position(source, template)
            self.assertIsNotNone(original)
            shifted = source.copy()
            shifted.paste(source.crop((0, 1609, 852, 1780)), (0, 1603))
            # The bottom border stays put while the top border moves up.
            ImageDraw.Draw(shifted).rectangle((0, 1595, 159, 1815), fill='black')
            self.assertTrue(vision.seedbar_visible(shifted))
            dx, dy = vision.seedbar_offset(shifted)
            left, top, right, bottom = vision.seedbar_box(shifted)
            self.assertTrue(left <= 350 + dx < 550 + dx < right)
            self.assertTrue(top <= 1710 + dy < bottom)
            self.assertAlmostEqual(dy, -6, delta=3)
            x, y = vision.seed_position(shifted, template)
            self.assertEqual((x, y), (original[0], original[1] - 6))

    def test_seedbar_geometry_rejects_a_single_border_and_conflicting_pairs(self):
        vision = farm.FarmVision(ASSETS)
        image = Image.new('RGB', farm.VIRTUAL, 'black')
        draw = ImageDraw.Draw(image)
        draw.line((90, 1625, 775, 1625), fill='white')
        self.assertIsNone(vision.seedbar_offset(image))
        draw.line((90, 1804, 775, 1804), fill='white')
        self.assertIsNotNone(vision.seedbar_offset(image))
        draw.line((90, 1550, 775, 1550), fill='white')
        draw.line((90, 1729, 775, 1729), fill='white')
        self.assertIsNone(vision.seedbar_offset(image))

    def test_crop_search_continues_after_clipped_icon(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['fully_visible'], folder)
            device.command = unittest.mock.MagicMock()
            runner.vision.seedbar_visible = lambda image: True
            runner.vision.seedbar_offset = lambda image: (0, 0)
            runner.vision.seed_position = lambda image, template: (400, 1680) if image == 'fully_visible' else None
            position, image = runner.crop_position('clipped')
            self.assertEqual((position, image), ((400, 1680), 'fully_visible'))
            args = device.command.call_args.args
            self.assertLess(abs(int(args[4]) - int(args[6])), 350)

    def test_crop_calibration_follows_shifted_bar_after_device_resize(self):
        from crops import CUSTOM, save_template

        vision = farm.FarmVision(ASSETS)
        fixture = Path(__file__).parent / 'fixtures' / 'seedbar_live_3.png'
        with tempfile.TemporaryDirectory() as data, Image.open(fixture) as source:
            original_box = vision.seedbar_box(source)
            point = vision.seed_position(source, vision.load(str(fixture.with_name('blue_tinghai_live.png'))))
            shifted = Image.new('RGB', farm.VIRTUAL)
            shifted.paste(source, (30, -48))
            resized = shifted.resize((1316, 2832), Image.Resampling.LANCZOS)
            shifted_box = vision.seedbar_box(resized)
            self.assertIsNotNone(shifted_box)
            self.assertAlmostEqual(shifted_box[0], original_box[0] + 30, delta=2)
            self.assertAlmostEqual(shifted_box[1], original_box[1] - 48, delta=2)
            normalized = resized.resize(farm.VIRTUAL, Image.Resampling.LANCZOS)
            template = save_template(normalized, data, CUSTOM, point[0] + 30, point[1] - 48, bar=shifted_box)
            hit = vision.seed_position(resized, vision.load(str(template)))
            self.assertAlmostEqual(hit[0], point[0] + 30, delta=1)
            self.assertAlmostEqual(hit[1], point[1] - 48, delta=3)
            ImageDraw.Draw(normalized).rectangle((0, 1700, 851, 1790), fill='black')
            self.assertIsNone(vision.seedbar_box(normalized))
            self.assertIsNone(vision.seed_position(normalized, vision.load(str(template))))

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

    def test_read_countdown_then_close_before_rechecking_garden(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['home', 'timer', 'timer', 'timer', 'clean'], folder)
            device.device = 'test-phone'
            runner.vision.countdown_popup_score = lambda frame: .966 if frame == 'timer' else .315
            runner.popup_countdown_text = lambda frame: '00:09:20'

            def board_position(frame):
                if frame == 'timer':
                    raise farm.GardenPositionUnavailable('garden anchor hidden by timer')
                return (495, 1158)

            runner.garden_page = MagicMock(wraps=runner.garden_page)
            with patch.object(runner.vision, 'board_position', side_effect=board_position) as locate:
                with patch('farm.time.time', return_value=1000):
                    self.assertEqual(runner.run_cycle(), (0, 0))
                    self.assertEqual(farm.runner_next_check_seconds(runner, 0), 562)
                # A terminal timer requires a clean garden page, not another grid scan.
                self.assertEqual([call.args[0] for call in locate.call_args_list], ['home', 'home'])
                self.assertEqual(runner.garden_page.call_args.args[0], 'clean')
            self.assertEqual(len(device.clicks), 1)
            self.assertEqual(device.garden_keys, ['Back'])
            self.assertEqual(json.loads((Path(folder) / 'farm_maturity.json').read_text())['maturity_at'], 1562)

    def test_confirmed_countdown_requires_fresh_board_for_batch_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['timer', 'timer', 'timer', 'clean'], folder)
            runner.vision.countdown_popup_score = lambda frame: .966 if frame == 'timer' else 0
            runner.popup_countdown_text = lambda frame: '00:09:20'
            state, image, _ = runner.read_plot_response()
            self.assertEqual(state, 'growing')
            with patch.object(runner.vision, 'board_position', side_effect=farm.GardenPositionUnavailable):
                with self.assertRaises(farm.GardenPositionUnavailable):
                    runner.close_overlay('unverified')
                self.assertEqual(device.clicks, [])
            with patch.object(runner.vision, 'plot_points', return_value=[(421, 1154)]) as points:
                self.assertEqual(runner.prepare_batch_probe(image, '播种', runner.vision.grid,
                                                            previous_state=state), [(421, 1154)])
                points.assert_called_once_with('clean')
            self.assertEqual(device.clicks, [])
            self.assertEqual(device.garden_keys, ['Back'])

    def test_dismissing_confirmed_countdown_still_requires_clean_garden(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['timer', 'timer', 'timer', 'blocked'], folder)
            runner.vision.countdown_popup_score = lambda frame: .966 if frame == 'timer' else 0
            runner.popup_countdown_text = lambda frame: '00:09:20'
            _, image, _ = runner.read_plot_response()
            with patch.object(runner.vision, 'board_position', side_effect=farm.GardenPositionUnavailable) as locate:
                with self.assertRaises(farm.GardenPositionUnavailable):
                    runner.close_overlay(image, force=True)
                locate.assert_called_once_with('blocked')
            self.assertEqual(device.clicks, [])
            self.assertEqual(device.garden_keys, ['Back'])

    def test_leftover_basket_is_closed_before_next_cycle(self):
        with tempfile.TemporaryDirectory() as folder:
            runner, device = self.make_runner(['basket', 'basket', 'home'], folder)
            result = runner.close_overlay('basket')
            self.assertEqual(result, 'home')
            self.assertEqual(device.clicks, [])
            self.assertEqual(device.garden_keys, ['Back'])


    def test_auto_open_captures_only_after_star_reaches_foreground(self):
        class OpeningDevice(Device):
            def __init__(self):
                super().__init__([Image.new('RGB', (852, 1920)), Image.new('RGB', (852, 1920))])
                self.calls = []
            def foreground_bundles(self):
                self.calls.append('foreground')
                if self.calls == ['foreground']:
                    return {'other'}
                if self.calls == ['foreground', 'start', 'foreground']:
                    raise RuntimeError('过场动画')
                return {farm.STAR_BUNDLE}
            def start_star_service(self): self.calls.append('start')
            def screenshot(self, label):
                self.calls.append('screenshot')
                return super().screenshot(label)
        with tempfile.TemporaryDirectory() as folder:
            device = OpeningDevice()
            runner = farm.FarmRunner(device, ASSETS, folder, '黄色向日葵', 1,
                                     ASSETS / 'yellow.png', Stop(), lambda message: None, auto_open=True)
            runner.vision = Vision()
            runner.prepare_garden()
            self.assertEqual(device.calls, ['foreground', 'start', 'foreground', 'foreground', 'screenshot'])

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
