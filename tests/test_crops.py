import tempfile
import unittest
from pathlib import Path
from PIL import Image
from crops import CHOICES, CUSTOM, CUSTOM_FRIEND_CROP, FRIEND_CROP_CHOICES, PRESETS, save_template, template_path

class CropPresetTests(unittest.TestCase):
    def test_extended_crop_maturity_times(self):
        expected = {'白色初心蕊': 15, '粉色初心蕊': 15,
                    '粉色筑梦花': 30, '蓝色筑梦花': 30,
                    '紫色听海铃': 60, '蓝色听海铃': 60,
                    '珊瑚星云球': 120, '彩色星云球': 120,
                    '黄色时光珀': 180, '红色时光珀': 180, '草莓毛绒绒': 240}
        for crop, minutes in expected.items():
            self.assertIn(crop, CHOICES)
            self.assertEqual(PRESETS[crop][0], minutes)
        self.assertEqual(len({PRESETS[crop][1] for crop in expected}), len(expected))

    def test_default_catalog_has_a_builtin_icon_for_each_crop(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(len(CHOICES), 14)
        self.assertIn(CUSTOM, CHOICES)
        self.assertEqual(FRIEND_CROP_CHOICES, ('全部作物', *PRESETS, CUSTOM_FRIEND_CROP))
        with tempfile.TemporaryDirectory() as data:
            for name in PRESETS:
                with self.subTest(name=name), Image.open(template_path(root, data, name)) as icon:
                    self.assertEqual(icon.size, (80, 90))

    def test_preset_calibration_is_isolated_from_custom_and_other_crops(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            image = Image.new('RGB', (852, 1920), (200, 30, 80))
            first = save_template(image, data, '白色初心蕊', 332, 1685)
            custom = save_template(image, data, CUSTOM, 492, 1685)
            self.assertNotEqual(first, custom)
            self.assertTrue(first.is_file()); self.assertTrue(custom.is_file())
            self.assertEqual(template_path('missing-root', data, '白色初心蕊'), first)
            self.assertNotEqual(template_path('missing-root', data, '粉色初心蕊'), first)

    def test_locked_grey_icon_cannot_be_saved_as_template(self):
        with tempfile.TemporaryDirectory() as folder:
            with Image.open(Path(__file__).parent / 'fixtures' / 'seedbar_scroll_2.png') as image:
                with self.assertRaisesRegex(ValueError, '锁定'):
                    save_template(image, folder, '紫色听海铃', 450, 1685)
            self.assertFalse((Path(folder) / 'farm_crop_templates' / PRESETS['紫色听海铃'][1]).exists())

    def test_unlocked_preset_icons_can_be_calibrated(self):
        with tempfile.TemporaryDirectory() as folder:
            fixtures = Path(__file__).parent / 'fixtures'
            with Image.open(fixtures / 'first_seedbar.png') as image:
                self.assertTrue(save_template(image, folder, '白色初心蕊', 500, 1685).is_file())
                self.assertTrue(save_template(image, folder, '粉色初心蕊', 660, 1685).is_file())
            with Image.open(fixtures / 'seedbar_scroll_1.png') as image:
                self.assertTrue(save_template(image, folder, '粉色筑梦花', 655, 1685).is_file())
            with Image.open(fixtures / 'seedbar_scroll_2.png') as image:
                self.assertTrue(save_template(image, folder, '蓝色筑梦花', 291, 1685).is_file())

    def test_calibration_rejects_clipped_edge_and_normalizes_height(self):
        fixtures = Path(__file__).parent / 'fixtures'
        with tempfile.TemporaryDirectory() as folder, Image.open(fixtures / 'seedbar_live_3.png') as image:
            with self.assertRaisesRegex(ValueError, '边缘'):
                save_template(image, folder, '蓝色听海铃', 125, 1685)
            path = save_template(image, folder, '蓝色听海铃', 462, 1710)
            with Image.open(path) as icon:
                self.assertEqual(icon.tobytes(), image.crop((422, 1640, 502, 1730)).tobytes())

if __name__ == '__main__': unittest.main()
