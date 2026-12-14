import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from page_positions import REFERENCE_SIZE
from friend_approve import (FriendApprovals, FriendVision, HOME_FRIENDS_CLICK,
                            ADD_BUTTON_CLICK, SEARCH_X_POINT, LIST_X_POINT)

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets" / "friend_approve"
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
        draw.ellipse((1166, 2459, 1190, 2483), fill=(230, 40, 45))
    return image


def list_frame():
    image = blank()
    paste(image, "tabs", (60, 845))
    paste(image, "list_x", (1090, 750))
    paste(image, "add_button", (700, 2610))
    return image


ROW_FILL = {"AAAA": (210, 120, 80), "BBBB": (80, 150, 90), "CCCC": (120, 110, 210)}


def search_frame(names=("AAAA", "BBBB", "CCCC")):
    image = blank()
    paste(image, "search_title", (380, 470))
    paste(image, "search_x", (1040, 540))
    draw = ImageDraw.Draw(image)
    for index, name in enumerate(names):
        top = 1759 + index * 246
        draw.ellipse((170, top + 8, 290, top + 120), fill=ROW_FILL[name])
        draw.rectangle((330, top + 20, 330 + len(name) * 42, top + 72), fill=(235, 190, 160))
        draw.rounded_rectangle((849, top, 849 + 113, top + 67), radius=30,
                               fill=(74, 190, 243))
    return image


class FakeRunner:
    auto_friends = True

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
        self.swipes = []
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

    def swipe(self, start, end, speed, reference=None):
        self.swipes.append((start, end))


class FriendVisionTest(unittest.TestCase):
    def setUp(self):
        self.vision = FriendVision(ASSETS)

    def test_red_dot_only_on_home(self):
        self.assertTrue(self.vision.red_dot(self.vision.frame(home_frame())))
        self.assertFalse(self.vision.red_dot(self.vision.frame(home_frame(dot=False))))
        self.assertFalse(self.vision.red_dot(self.vision.frame(list_frame())))

    def test_each_panel_is_distinct(self):
        list_view = self.vision.frame(list_frame())
        search_view = self.vision.frame(search_frame())
        self.assertTrue(self.vision.friend_list(list_view))
        self.assertFalse(self.vision.friend_list(search_view))
        self.assertTrue(self.vision.add_button(list_view))
        self.assertTrue(self.vision.star_search(search_view))
        self.assertFalse(self.vision.star_search(list_view))

    def test_checks_are_counted_and_ordered(self):
        boxes = self.vision.check_boxes(self.vision.frame(search_frame()))
        self.assertEqual(3, len(boxes))
        self.assertEqual(sorted(box[1] for box in boxes), [box[1] for box in boxes])
        self.assertEqual(0, len(self.vision.check_boxes(self.vision.frame(search_frame(())))))
        self.assertEqual(0, len(self.vision.check_boxes(self.vision.frame(list_frame()))))


class FriendApprovalFlowTest(unittest.TestCase):
    def test_approve_each_request_then_exit(self):
        frames = [list_frame(), list_frame(), search_frame(("AAAA", "BBBB", "CCCC")),
                  search_frame(("BBBB", "CCCC")), search_frame(("CCCC",)), search_frame(()),
                  search_frame(()), list_frame(), home_frame(dot=False)]
        runner = FakeRunner(frames)
        approver = FriendApprovals(runner, ASSETS)
        approver.vision.home = lambda frame: True

        self.assertTrue(approver.check(home_frame(), 0))
        # 好友头像 → 星空好友标签 → 添加好友 → 3 个 ✅ → 关寻友页 → 关好友列表
        self.assertEqual(8, len(runner.clicks))
        self.assertEqual(HOME_FRIENDS_CLICK, runner.clicks[0])
        self.assertEqual(ADD_BUTTON_CLICK, runner.clicks[2])
        checkpoints = runner.clicks[3:6]
        self.assertTrue(all(900 <= point[0] <= 910 for point in checkpoints))
        self.assertEqual(sorted(point[1] for point in checkpoints),
                         [point[1] for point in checkpoints])
        self.assertEqual(SEARCH_X_POINT, runner.clicks[6])
        self.assertEqual(LIST_X_POINT, runner.clicks[7])
        self.assertEqual(1, len(runner.swipes))
        self.assertIn("本次批准 3 条好友申请", "\n".join(runner.logs))

    def test_no_red_dot_does_nothing(self):
        runner = FakeRunner([home_frame(dot=False), home_frame(dot=False)])
        approver = FriendApprovals(runner, ASSETS)
        approver.vision.home = lambda frame: True
        self.assertFalse(approver.check(home_frame(dot=False), 0))
        self.assertEqual(0, len(runner.clicks))


if __name__ == "__main__":
    unittest.main()
