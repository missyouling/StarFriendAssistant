import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from page_positions import REFERENCE_SIZE
from dex_rewards import (DexRewards, DexVision, HOME_DEX_CLICK, STAR_CLICK,
                         DEX_X_POINT, REWARD_X_POINT, STAR_DOT_ROI)

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets" / "dex"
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


def home_frame(dot=True):
    image = blank()
    if dot:
        draw = ImageDraw.Draw(image)
        draw.ellipse((797, 2435, 833, 2471), fill=(230, 40, 45))
    return image


def dex_frame(dot=True):
    image = blank()
    paste(image, "dex_title", (430, 490))
    if dot:
        draw = ImageDraw.Draw(image)
        cx = (STAR_DOT_ROI[0] + STAR_DOT_ROI[2]) // 2
        cy = (STAR_DOT_ROI[1] + STAR_DOT_ROI[3]) // 2
        draw.ellipse((cx - 14, cy - 14, cx + 14, cy + 14), fill=(230, 40, 45))
    return image


def reward_frame(rows=1):
    image = blank()
    paste(image, "reward_title", (420, 440))
    draw = ImageDraw.Draw(image)
    for index in range(rows):
        top = 995 + index * 246
        draw.rounded_rectangle((652, top, 1032, top + 133), radius=40, fill=(250, 225, 160))
    return image


class FakeRunner:
    auto_dex = True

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
        self.logs = []

    def live_setting(self, key, default):
        return True

    def log(self, text):
        self.logs.append(text)

    def wait(self, seconds):
        pass

    def screenshot(self):
        return self.frames.pop(0)

    def click(self, point, reference=None):
        self.clicks.append(point)


class DexVisionTest(unittest.TestCase):
    def setUp(self):
        self.vision = DexVision(ASSETS)

    def test_panels_are_distinct(self):
        dex_view = self.vision.frame(dex_frame())
        reward_view = self.vision.frame(reward_frame(2))
        self.assertTrue(self.vision.dex_page(dex_view))
        self.assertFalse(self.vision.dex_page(reward_view))
        self.assertTrue(self.vision.reward_page(reward_view))
        self.assertFalse(self.vision.reward_page(dex_view))

    def test_red_dots(self):
        self.assertTrue(self.vision.dex_dot(self.vision.frame(home_frame())))
        self.assertFalse(self.vision.dex_dot(self.vision.frame(home_frame(dot=False))))
        self.assertTrue(self.vision.star_dot(self.vision.frame(dex_frame())))
        self.assertFalse(self.vision.star_dot(self.vision.frame(dex_frame(dot=False))))

    def test_activated_rows(self):
        self.assertEqual(1, len(self.vision.activated_rows(self.vision.frame(reward_frame(1)))))
        self.assertEqual(2, len(self.vision.activated_rows(self.vision.frame(reward_frame(2)))))
        self.assertEqual(0, len(self.vision.activated_rows(self.vision.frame(reward_frame(0)))))
        self.assertEqual(0, len(self.vision.activated_rows(self.vision.frame(dex_frame()))))


class DexRewardFlowTest(unittest.TestCase):
    def test_claim_then_close(self):
        frames = [dex_frame(True), reward_frame(1), reward_frame(0),
                  dex_frame(False), home_frame(dot=False)]
        runner = FakeRunner(frames)
        rewards = DexRewards(runner, ASSETS)
        rewards.vision.home = lambda frame: True

        self.assertTrue(rewards.check(home_frame(), 0))
        self.assertEqual(5, len(runner.clicks))
        self.assertEqual(HOME_DEX_CLICK, runner.clicks[0])
        self.assertEqual(STAR_CLICK, runner.clicks[1])
        self.assertEqual((842, 1062), runner.clicks[2])
        self.assertEqual(REWARD_X_POINT, runner.clicks[3])
        self.assertEqual(DEX_X_POINT, runner.clicks[4])
        self.assertIn("本轮领取 1 个等级奖励", "\n".join(runner.logs))

    def test_no_red_dot_does_nothing(self):
        runner = FakeRunner([home_frame(dot=False), home_frame(dot=False)])
        rewards = DexRewards(runner, ASSETS)
        rewards.vision.home = lambda frame: True
        self.assertFalse(rewards.check(home_frame(dot=False), 0))
        self.assertEqual(0, len(runner.clicks))

    def test_star_without_dot_closes_page(self):
        frames = [dex_frame(False), home_frame(dot=False)]
        runner = FakeRunner(frames)
        rewards = DexRewards(runner, ASSETS)
        rewards.vision.home = lambda frame: True
        self.assertFalse(rewards.check(home_frame(), 0))
        self.assertEqual([HOME_DEX_CLICK, DEX_X_POINT], runner.clicks)


if __name__ == "__main__":
    unittest.main()
