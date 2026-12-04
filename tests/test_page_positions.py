import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from PIL import Image, ImageDraw

import app
from farm import FarmRunner, FarmVision, VIRTUAL
from friend_harvest import FriendHarvester, SIZE
from friend_search import FriendSearch
from page_positions import PagePositions, REFERENCE_SIZE, map_point

ASSETS = app.ROOT / 'assets'
NEW_SIZE = (1080, 2504)


def search_screen(state, dx=0, dy=0, result=False):
    image = Image.new('RGB', REFERENCE_SIZE, '#234369')
    for file, (x, y) in (('title_reference.png', (385, 490)),
                         ('clear_icon.png' if state == 'filled' else 'search_icon.png', (990, 790))):
        with Image.open(ASSETS / file) as patch_image:
            image.paste(patch_image.convert('RGB'), (x+dx, y+dy))
    if result:
        ImageDraw.Draw(image).rectangle((890+dx, 1113+dy, 1116+dx, 1191+dy), fill='#20cdf5')
    return image.resize(NEW_SIZE, Image.Resampling.LANCZOS)


class PagePositionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def positions(self, page):
        return PagePositions(self.directory, 'test-phone', NEW_SIZE, page)

    def test_first_page_initialization_logs_once_and_again_for_a_new_size(self):
        messages = []
        device = app.Device('hdc', 'ocr', log=messages.append)
        device.device, device.screen_size = 'test-phone', NEW_SIZE
        with patch('app.DATA', self.directory):
            positions = device.page_positions('garden_orders')
            self.assertIs(device.page_positions('garden_orders'), positions)
            self.assertEqual(len(messages), 1)
            self.assertIn('花园订单（1080×2504）：没有已保存的页面位置', messages[0])
            positions.save(entry=(100, 200, 120, 240))
            positions.save(panel=(300, 500, 350, 550))
            self.assertEqual(len(messages), 2)
            self.assertIn('已识别并保存首批页面定位信息', messages[1])
            reloaded = app.Device('hdc', 'ocr', log=messages.append)
            reloaded.device, reloaded.screen_size = 'test-phone', NEW_SIZE
            self.assertEqual(reloaded.page_positions('garden_orders').box('entry'), (100, 200, 120, 240))
            self.assertEqual(len(messages), 2)
            resized = app.Device('hdc', 'ocr', log=messages.append)
            resized.device, resized.screen_size = 'test-phone', (1316, 2832)
            self.assertIsNone(resized.page_positions('garden_orders').box('entry'))
            self.assertEqual(len(messages), 3)
            self.assertIn('花园订单（1316×2832）：没有已保存的页面位置', messages[2])

    def test_new_resolution_connects_and_rotation_requires_reconnect(self):
        device = app.Device('hdc', 'ocr')
        with patch.object(device, 'command', return_value='test-phone'), patch.object(
                device, 'screenshot', return_value=Image.new('RGB', NEW_SIZE)):
            self.assertEqual(device.connect(), 'test-phone')
        self.assertEqual(device.phone_point((630, 1422)), (540, 1252))
        with self.assertRaisesRegex(RuntimeError, '画面从'):
            device.set_screen_size((1080, 2400))
        with self.assertRaisesRegex(RuntimeError, '竖屏'):
            device.set_screen_size((2504, 1080))

    def test_search_relocates_and_failed_force_keeps_cache(self):
        search = FriendSearch(ASSETS, self.positions('star_search'))
        view = search.locate(search_screen('empty'))
        self.assertEqual(view.state, 'empty')
        self.assertEqual(view.point((360, 840)), (360, 840))
        view = search.locate(search_screen('filled', -100, 130, result=True), force=True)
        self.assertEqual(view.state, 'filled')
        self.assertEqual(view.point((360, 840)), (260, 970))
        color, _, point = view.result()
        self.assertEqual(color, 'blue')
        self.assertEqual(point, (903, 1282))
        written = self.positions('star_search').path.read_bytes()
        self.assertIsNone(self.positions('star_search').box('empty'))
        with self.assertRaisesRegex(RuntimeError, '未识别到'):
            search.locate(Image.new('RGB', NEW_SIZE), force=True)
        self.assertEqual(self.positions('star_search').path.read_bytes(), written)
        self.assertIsNone(self.positions('farm').box('filled'))
        self.assertIsNone(PagePositions(self.directory, 'other', NEW_SIZE, 'star_search').box('filled'))

    def test_add_uses_new_phone_coordinates_and_stops_when_ocr_disagrees(self):
        device = app.Device('hdc', 'ocr')
        device.device = 'test-phone'
        device.set_screen_size(NEW_SIZE)
        account = '1234567890'
        initial = search_screen('empty', -100, 130)
        result = search_screen('filled', -100, 130, result=True)
        confirmed = search_screen('filled', -100, 130)
        canvas = confirmed.resize(REFERENCE_SIZE, Image.Resampling.LANCZOS)
        ImageDraw.Draw(canvas).rectangle((790, 1243, 1016, 1321), fill='#e29e66')
        confirmed = canvas.resize(NEW_SIZE, Image.Resampling.LANCZOS)
        with (patch('app.DATA', self.directory), patch('app.time.sleep'),
              patch.object(device, 'window_layout', return_value={}),
              patch.object(device, 'command') as command,
              patch.object(device, 'id_on_screen', side_effect=['0000000000', account]),
              patch.object(device, 'blue_button_text', return_value='添加'),
              patch.object(device, 'result_text', return_value='已申请'),
              patch.object(device, 'screenshot', side_effect=[initial, result, initial, result, confirmed])):
            with self.assertRaisesRegex(app.AccountProblem, '输入校验失败'):
                device.add_one(account)
            command.assert_called_once_with('shell', 'uitest', 'uiInput', 'inputText', '223', '854', account)
            command.reset_mock()
            self.assertEqual(device.add_one(account), '已发出申请')
            self.assertEqual(command.call_args_list, [
                call('shell', 'uitest', 'uiInput', 'inputText', '223', '854', account),
                call('shell', 'uitest', 'uiInput', 'click', '774', '1129'),
            ])

    def test_farm_position_follows_moved_board_and_taps_phone_coordinates(self):
        fixture = Path(__file__).parent / 'fixtures' / 'grid_buds.png'
        with Image.open(fixture) as source:
            frame = source.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)
        vision = FarmVision(ASSETS / 'farm', self.positions('farm'))
        downscaled = frame.resize(NEW_SIZE, Image.Resampling.LANCZOS)
        self.assertEqual(vision.board_position(downscaled), (519, 1127))
        shifted = Image.new('RGB', VIRTUAL)
        shifted.paste(frame, (0, -125))
        self.assertEqual(vision.board_position(shifted.resize(NEW_SIZE, Image.Resampling.LANCZOS)),
                         (519, 1002))
        device = app.Device('hdc', 'ocr')
        device.set_screen_size(NEW_SIZE)
        runner = FarmRunner(device, ASSETS / 'farm', self.directory, 'test', 1,
                            ASSETS / 'farm' / 'yellow.png', threading.Event(), lambda _: None)
        with patch.object(device, 'command') as command:
            runner.click((519, 1002))
            command.assert_called_once_with('shell', 'uitest', 'uiInput', 'click', '658', '1307')
        with patch.object(device, 'command', return_value='touch down 540 1252\ntouch up 540 1252') as command:
            runner.click_batch_on_device((315, 711), 1, interval_ms=100, reference=SIZE)
            self.assertEqual(command.call_args.args, ('shell', 'uinput', '-T',
                             '-d', '540', '1252', '-i', '40', '-u', '540', '1252'))

    def test_list_title_offset_moves_marked_rows_and_coordinates(self):
        device = SimpleNamespace(screen_size=NEW_SIZE, page_positions=self.positions)
        runner = SimpleNamespace(device=device, vision=SimpleNamespace(assets=ASSETS / 'farm'))
        helper = FriendHarvester(runner)
        image = Image.new('RGB', SIZE)
        for name, center in (('list_title', (332, 480)), ('list_scissors', (158, 741))):
            with Image.open(ASSETS / 'friend' / (name + '.png')) as template:
                image.paste(template.convert('RGB'),
                            (center[0]-template.width//2, center[1]-template.height//2))
        helper.redetect(image, 'list_title')
        self.assertEqual(helper.list_offset, (18, 87))
        self.assertEqual(helper.list_candidates(helper.image_frame(image)), [654])
        with patch.object(helper, 'tap') as tap:
            helper.tap_list(520, 654)
            tap.assert_called_once_with(538, 741)

    def test_comment_region_uses_live_widget_or_locates_moved_header(self):
        device = app.Device('hdc', 'ocr')
        device.device = 'test-phone'
        device.set_screen_size(NEW_SIZE)
        image = Image.new('RGB', NEW_SIZE)
        layout = {'attributes': {'type': 'root', 'focused': 'true', 'bundleName': app.DOUYIN},
                  'children': [{'attributes': {'scrollable': 'true', 'bounds': '[80,650][1000,2250]'}}]}
        with patch('app.DATA', self.directory):
            with patch.object(device, 'window_layout', return_value=layout):
                self.assertEqual(device.comment_region(image), (80, 650, 1000, 2250))
            with patch.object(device, 'window_layout', return_value={}), patch.object(
                    device, 'recognize', return_value='5\t1\t1\t1\t1\t1\t500\t649\t60\t35\t90\t评论'):
                self.assertEqual(device.comment_region(image, force=True), (0, 859, 1080, 2354))
            self.assertIsNotNone(self.positions('douyin_comments').box('header'))

    def test_comment_header_disambiguates_background_and_nested_lists(self):
        device = app.Device('hdc', 'ocr')
        device.device = 'test-phone'
        image = Image.new('RGB', (1260, 2844))
        device.set_screen_size(image.size)
        nodes = [{'scrollable': 'true', 'bounds': bounds} for bounds in (
            '[0,300][1260,2700]', '[0,1120][1260,2530]', '[20,1130][1240,2530]')]
        tsv = ('5\t1\t23\t1\t1\t1\t528\t867\t204\t40\t92\t447\n'
               '5\t1\t23\t1\t1\t2\t608\t863\t49\t59\t92\t条\n'
               '5\t1\t23\t1\t1\t3\t656\t867\t76\t40\t96\t评论')
        with patch('app.DATA', self.directory), patch.object(device, 'foreground_nodes', return_value=nodes), \
                patch.object(device, 'recognize', return_value=tsv) as recognize:
            box = device.comment_region(image)
            self.assertEqual(box, (20, 1130, 1240, 2530))
            self.assertEqual(device.page_positions('douyin_comments').box('scroll'), box)
            recognize.return_value = '5\t1\t1\t1\t1\t1\t600\t870\t60\t45\t96\t评论'
            with self.assertRaisesRegex(RuntimeError, '多个可能的滚动列表'):
                device.comment_region(image)
            self.assertEqual(device.page_positions('douyin_comments').box('scroll'), box)

    def test_mapping_keeps_last_pixel_in_bounds_and_rejects_outside(self):
        self.assertEqual(map_point((1259, 2843), REFERENCE_SIZE, (540, 1252)), (539, 1251))
        with self.assertRaises(ValueError):
            map_point((1260, 100), REFERENCE_SIZE, NEW_SIZE)
