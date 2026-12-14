import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from page_positions import REFERENCE_SIZE
from wish import (COST_ONCE, COST_TEN, HOME_POINTS_ROI, HOME_WISH_CLICK,
                  ONCE_CLICK, PAGE_BACK, PAGE_POINTS_ROI, TEN_CLICK,
                  WishVision, WishWisher, _parse_points)

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets" / "wish"
SOURCE = (1280, 2832)


def blank():
    return Image.new("RGB", REFERENCE_SIZE, (8, 12, 30))


def paste(image, name, box):
    with Image.open(ASSETS / f"{name}.png") as source:
        width = round(source.width * REFERENCE_SIZE[0] / SOURCE[0])
        height = round(source.height * REFERENCE_SIZE[1] / SOURCE[1])
        patch = source.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
    x = round(box[0] * REFERENCE_SIZE[0] / SOURCE[0])
    y = round(box[1] * REFERENCE_SIZE[1] / SOURCE[1])
    image.paste(patch, (x, y))


def digits(image, roi, count=4):
    """在积分位置画几块白字，保证掩膜能圈出数字交给 OCR。"""
    draw = ImageDraw.Draw(image)
    x1, y1, _, y2 = roi
    for index in range(count):
        left = x1 + 20 + index * 30
        draw.rectangle((left, y1 + 10, left + 22, y2 - 18), fill=(255, 255, 255))


def home_frame(points=True):
    image = blank()
    if points:
        digits(image, HOME_POINTS_ROI)
    return image


def wish_frame(points=True):
    image = blank()
    paste(image, "title", (60, 190))
    if points:
        digits(image, PAGE_POINTS_ROI)
    return image


class FakeDevice:
    def __init__(self, text):
        self.text = text
        self.commands = []

    def recognize(self, image, name, language="eng", psm="7", whitelist=None, **kwargs):
        return self.text

    def command(self, *args, **kwargs):
        self.commands.append(args)
        return ""


class FakeRunner:
    auto_wish_once = False
    auto_wish_ten = False

    class Stop:
        def is_set(self):
            return False

    def __init__(self, frames, text="1,200"):
        self.frames = list(frames)
        self.stop = self.Stop()
        self.device = FakeDevice(text)
        self.clicks = []
        self.logs = []

    def live_setting(self, key, default):
        return getattr(self, key, default)

    def log(self, text):
        self.logs.append(text)

    def wait(self, seconds):
        pass

    def screenshot(self):
        return self.frames.pop(0)

    def click(self, point, reference=None):
        self.clicks.append(tuple(point))


def wired(runner):
    """综合流程里用合成图，真实锚点判定不适用：用标题模板反推是否在许愿室。"""
    wish = WishWisher(runner, ASSETS)
    wish.vision.home = lambda frame: not wish.vision.wish_page(frame)
    return wish


class WishVisionTest(unittest.TestCase):
    def setUp(self):
        self.vision = WishVision(ASSETS)

    def test_title_template_separates_pages(self):
        self.assertTrue(self.vision.wish_page(self.vision.frame(wish_frame())))
        self.assertFalse(self.vision.wish_page(self.vision.frame(home_frame())))

    def test_parse_points(self):
        self.assertEqual(7620, _parse_points("7,620"))
        self.assertEqual(7021, _parse_points(" 7,021\n"))
        self.assertIsNone(_parse_points(""))
        self.assertIsNone(_parse_points("no-text"))
        self.assertIsNone(_parse_points("99999999"))

    def test_ocr_roi_reads_digits(self):
        vision = WishVision(ASSETS)
        device = FakeDevice("7,620")
        self.assertEqual(7620, vision.home_points(vision.frame(home_frame()), device))
        self.assertEqual(7620, vision.page_points(vision.frame(wish_frame()), device))
        self.assertIsNone(vision.home_points(vision.frame(blank()), device))


class WishFlowTest(unittest.TestCase):
    def build(self, frames, text, once=False, ten=False):
        runner = FakeRunner(frames, text)
        runner.auto_wish_once = once
        runner.auto_wish_ten = ten
        return runner, wired(runner)

    def test_once_when_points_enough(self):
        runner, wish = self.build([wish_frame(), home_frame()], "1,200", once=True)
        self.assertTrue(wish.check(home_frame(), 0))
        self.assertEqual([HOME_WISH_CLICK, ONCE_CLICK], runner.clicks)
        self.assertIn("满足许愿一次", "\n".join(runner.logs))
        self.assertIn("已点击「许愿一次」", "\n".join(runner.logs))

    def test_once_skips_below_888(self):
        runner, wish = self.build([wish_frame(), home_frame()], "700", once=True)
        self.assertFalse(wish.check(home_frame(), 0))
        self.assertEqual([], runner.clicks)
        self.assertIn("还不到设定的许愿条件", "\n".join(runner.logs))

    def test_ten_needs_7999(self):
        runner, wish = self.build([wish_frame(), home_frame()], "1,200", ten=True)
        self.assertFalse(wish.check(home_frame(), 0))
        self.assertEqual([], runner.clicks)
        self.assertEqual(COST_TEN, 7999)
        self.assertEqual(COST_ONCE, 888)

    def test_ten_when_rich(self):
        runner, wish = self.build([wish_frame(), home_frame()], "8,100", once=True, ten=True)
        self.assertTrue(wish.check(home_frame(), 0))
        self.assertEqual([HOME_WISH_CLICK, TEN_CLICK], runner.clicks)
        self.assertIn("满足许愿十次", "\n".join(runner.logs))

    def test_once_used_when_between_cost(self):
        runner, wish = self.build([wish_frame(), home_frame()], "1,300", once=True, ten=True)
        self.assertTrue(wish.check(home_frame(), 0))
        self.assertEqual([HOME_WISH_CLICK, ONCE_CLICK], runner.clicks)

    def test_page_points_too_low_closes(self):
        runner, wish = self.build([wish_frame(), home_frame()], "800", once=True)
        # 首页读 1,200（入参），许愿室里只有 800：应当只开页再关掉，不点按钮。
        wish.vision.home_points = lambda frame, device: 1200
        self.assertFalse(wish.check(home_frame(), 0))
        self.assertEqual([HOME_WISH_CLICK, PAGE_BACK], runner.clicks)
        self.assertIn("不够许愿一次", "\n".join(runner.logs))

    def test_not_on_home_skips_without_click(self):
        runner, wish = self.build([wish_frame(), wish_frame()], "1,200", once=True)
        self.assertFalse(wish.check(wish_frame(), 0))
        self.assertEqual([], runner.clicks)
        self.assertIn("当前不在自己的花园首页", "\n".join(runner.logs))

    def test_disabled_does_nothing(self):
        runner, wish = self.build([wish_frame()], "9,999")
        self.assertFalse(wish.check(home_frame(), 0))
        self.assertEqual([], runner.clicks)

    def test_unreadable_points_skip(self):
        runner, wish = self.build([wish_frame(), wish_frame()], "no-text", once=True)
        self.assertFalse(wish.check(home_frame(), 0))
        self.assertEqual([], runner.clicks)
        self.assertIn("积分读不出来", "\n".join(runner.logs))

    def test_close_falls_back_to_back_key(self):
        # 点完许愿后还停在许愿室两帧，第三次才回到花园：返回箭头和 Back 键都要用上。
        runner, wish = self.build([wish_frame(), wish_frame(), wish_frame(), home_frame()],
                                  "1,200", once=True)
        self.assertTrue(wish.check(home_frame(), 0))
        self.assertEqual(HOME_WISH_CLICK, runner.clicks[0])
        self.assertEqual(ONCE_CLICK, runner.clicks[1])
        self.assertEqual(PAGE_BACK, runner.clicks[2])
        self.assertTrue(any(args[:3] == ("shell", "uitest", "uiInput")
                            for args in runner.device.commands))
        self.assertIn("已点击「许愿一次」", "\n".join(runner.logs))


if __name__ == "__main__":
    unittest.main()