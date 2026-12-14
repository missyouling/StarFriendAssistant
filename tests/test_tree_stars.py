import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from page_positions import REFERENCE_SIZE
from tree_stars import TreeStars, TreeVision

ROOT = Path(__file__).resolve().parents[1]
TREE_ASSETS = ROOT / "assets" / "tree"


def blank():
    return Image.new("RGB", REFERENCE_SIZE, (8, 12, 30))


def star(draw, center, width, height, fill=(255, 185, 165)):
    cx, cy = center
    points = [
        (cx, cy - height * .5),
        (cx + width * .18, cy - height * .16),
        (cx + width * .5, cy - height * .2),
        (cx + width * .28, cy + height * .08),
        (cx + width * .42, cy + height * .5),
        (cx, cy + height * .24),
        (cx - width * .42, cy + height * .5),
        (cx - width * .28, cy + height * .08),
        (cx - width * .5, cy - height * .2),
        (cx - width * .18, cy - height * .16),
    ]
    draw.polygon(points, fill=fill)


def home_frame(stars=3):
    image = blank()
    draw = ImageDraw.Draw(image)
    for index in range(stars):
        star(draw, (125 + index * 70, 735 + index * 60), 58, 46)
    return image


def panel_frame():
    image = blank()
    draw = ImageDraw.Draw(image)
    for index in range(3):
        star(draw, (650 + index * 200, 1100 + index * 100), 145, 100)
    return image


class FakeRunner:
    auto_tree = True

    class Stop:
        def is_set(self):
            return False

    class Device:
        def command(self, *args, **kwargs):
            return ""

    def __init__(self, frames):
        self.frames = list(frames)
        self.stop = self.Stop()
        self.device = self.Device()
        self.clicks = []

    def live_setting(self, key, default):
        return True

    def log(self, text):
        pass

    def wait(self, seconds):
        pass

    def screenshot(self):
        return self.frames.pop(0)

    def click(self, point, reference=None):
        self.clicks.append(point)


class TreeStarsFlowTest(unittest.TestCase):
    def test_click_tree_then_each_star_then_close(self):
        runner = FakeRunner([panel_frame() for _ in range(4)] + [blank()])
        tree = TreeStars(runner, TREE_ASSETS)
        self.assertTrue(tree.check(home_frame(), 0))
        # 点树 + 3 颗星星 + 关闭面板
        self.assertEqual(5, len(runner.clicks))


if __name__ == "__main__":
    unittest.main()



class TreeVisionTest(unittest.TestCase):
    def setUp(self):
        self.vision = TreeVision(TREE_ASSETS)

    def test_home_stars_are_small_and_bounded(self):
        frame = self.vision.frame(home_frame())
        boxes = self.vision.home_stars(frame)
        self.assertEqual(3, len(boxes))
        self.assertTrue(all(box[0] < 500 and box[1] < 1100 for box in boxes))

    def test_panel_requires_large_stars_or_title(self):
        frame = self.vision.frame(panel_frame())
        self.assertGreaterEqual(len(self.vision.panel_stars(frame)), 2)
        self.assertTrue(self.vision.panel(frame))

    def test_panel_title_template_is_recognized(self):
        image = blank()
        subtitle = Image.open(TREE_ASSETS / "subtitle.png").convert("RGB")
        width = round(subtitle.width * REFERENCE_SIZE[0] / 1280)
        height = round(subtitle.height * REFERENCE_SIZE[1] / 2832)
        image.paste(subtitle.resize((width, height), Image.Resampling.LANCZOS),
                    (round(180 * REFERENCE_SIZE[0] / 1280),
                     round(410 * REFERENCE_SIZE[1] / 2832)))
        self.assertTrue(self.vision.panel(self.vision.frame(image)))


if __name__ == "__main__":
    unittest.main()
