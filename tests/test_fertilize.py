import unittest

import numpy as np
from PIL import Image

from page_positions import REFERENCE_SIZE
from fertilize import BAR_CLICK, HOURS_ROI, Fertilizer, FertVision


def garden(with_bar=False, hours=None):
    """造一帧花园：可选画出底部肥料条和上面的白色余量文字。"""
    w, h = REFERENCE_SIZE
    frame = np.full((h, w, 3), 96, dtype=np.uint8)  # 草地绿
    if with_bar:
        x1, y1, x2, y2 = HOURS_ROI
        frame[y1:y2, x1:x2] = (70, 170, 90)          # 绿色药丸
        step = (x2 - x1) // 40
        for i in range(0, 30, 3):                     # 一排白块冒充字
            left = x1 + 8 + i * step
            frame[y1 + 14:y2 - 14, left:left + step] = (255, 255, 255)
    return Image.fromarray(frame)


class FakeRunner:
    def __init__(self, frames, text='38.6'):
        self.device = self          # Fertilizer 通过 runner.device 调 OCR
        self.frames = list(frames)
        self.text = text
        self.clicks = []
        self.waits = []
        self.closed = 0
        self.logs = []

    def screenshot(self):
        if len(self.frames) > 1:
            return self.frames.pop(0)
        return self.frames[0]

    def click(self, point, reference=None):
        self.clicks.append(tuple(point))

    def wait(self, seconds):
        self.waits.append(seconds)

    def close_overlay(self, image=None, force=False):
        self.closed += 1

    def log(self, message):
        self.logs.append(str(message))

    def recognize(self, image, name, lang=None, psm=None, whitelist=None):
        return self.text


class VisionTest(unittest.TestCase):
    def test_bar_visible_only_when_pill_drawn(self):
        vision = FertVision()
        self.assertTrue(vision.bar_visible(vision.frame(garden(with_bar=True))))
        self.assertFalse(vision.bar_visible(vision.frame(garden(with_bar=False))))

    def test_hours_reads_number(self):
        vision = FertVision()
        runner = FakeRunner([garden(with_bar=True)], text='38.6小时')
        self.assertAlmostEqual(vision.hours(vision.frame(garden(with_bar=True)), runner), 38.6)

    def test_hours_none_without_pill(self):
        vision = FertVision()
        runner = FakeRunner([garden()], text='38.6')
        self.assertIsNone(vision.hours(vision.frame(garden()), runner))


class CheckTest(unittest.TestCase):
    def test_whole_garden_used(self):
        """点一次肥料条就掉 16 小时 → 认为整园都施完了，只点一次。"""
        runner = FakeRunner([garden(with_bar=True)], text='38.6')
        fert = Fertilizer(runner)
        answers = iter(['38.6', '22.1'])

        def recognize(*args, **kwargs):
            return next(answers)

        runner.recognize = recognize
        plots = [(100, 100), (200, 200), (300, 300)]
        self.assertTrue(fert.check(garden(with_bar=True), plots))
        self.assertEqual(runner.clicks.count(BAR_CLICK), 1)
        self.assertEqual(len(runner.clicks), 1)
        self.assertEqual(runner.closed, 1)
        self.assertTrue(any('整园' in m for m in runner.logs))

    def test_single_crop_used_loops_plots(self):
        """只掉 1 小时 → 逐块补，每块点一次肥料条。"""
        runner = FakeRunner([garden(with_bar=True)])
        fert = Fertilizer(runner)
        answers = iter(['38.6', '37.6'])

        def recognize(*args, **kwargs):
            return next(answers)

        runner.recognize = recognize
        plots = [(100, 100), (200, 200), (300, 300)]
        self.assertTrue(fert.check(garden(with_bar=True), plots))
        self.assertEqual(runner.clicks.count(BAR_CLICK), 3)   # 1 次试探 + 后 2 块
        self.assertIn((200, 200), runner.clicks)
        self.assertIn((300, 300), runner.clicks)

    def test_no_bar_after_tapping_plot_skips(self):
        runner = FakeRunner([garden(with_bar=False)])
        fert = Fertilizer(runner)
        plots = [(100, 100)]
        self.assertFalse(fert.check(garden(), plots))
        self.assertEqual(runner.clicks, [(100, 100)])
        self.assertEqual(runner.closed, 1)
        self.assertTrue(any('肥料条' in m for m in runner.logs))

    def test_no_hours_change_stops(self):
        runner = FakeRunner([garden(with_bar=True)])
        fert = Fertilizer(runner)
        answers = iter(['38.6', '38.6'])

        def recognize(*args, **kwargs):
            return next(answers)

        runner.recognize = recognize
        self.assertFalse(fert.check(garden(with_bar=True), [(100, 100)]))
        self.assertEqual(runner.clicks.count(BAR_CLICK), 1)
        self.assertTrue(any('没变' in m for m in runner.logs))

    def test_no_plots(self):
        runner = FakeRunner([garden(with_bar=True)])
        self.assertFalse(Fertilizer(runner).check(garden(with_bar=True), []))


if __name__ == '__main__':
    unittest.main()