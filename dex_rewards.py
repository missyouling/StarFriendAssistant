"""自动领取图鉴等级奖励。

花园首页底部「图鉴」图标右上角出现红点，一般就是图鉴升级或新奖励可领。
流程：点图鉴图标 → 花朵图鉴 → 点顶部带红点的五角星（等级奖励入口）→
图鉴等级奖励页 → 依次点黄色（激活状态）的奖励 → 关闭页面回花园。
这里只负责识别与点击，调度由 WebFarmRunner 负责。
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from page_positions import REFERENCE_SIZE, normalized

# 模板裁自 1280×2832 的手机截图；识别统一在 1260×2844 的参考画面做。
TEMPLATE_SOURCE_SIZE = (1280, 2832)

# 首页：底部三个圆形图标（图鉴 / 背包 / 好友）。用订单模块的锚点定位后再
# 按等间距推图鉴的位置，换了屏幕或图标行挪动也不会点空。
HOME_DEX_CLICK = (765, 2573)
HOME_DEX_DOT_ROI = (795, 2432, 852, 2500)
RED_DOT_MIN = 120

# 花朵图鉴：顶部右侧的五角星就是等级奖励入口，红点挂在它右上角。
STAR_CLICK = (999, 803)
STAR_DOT_ROI = (1013, 728, 1078, 787)
DEX_TITLE_ROI = (400, 470, 820, 640)
DEX_X_POINT = (1088, 525)

# 图鉴等级奖励：标题、右上角 X，激活（黄色）的奖励行。
REWARD_TITLE_ROI = (380, 415, 910, 545)
REWARD_X_POINT = (1088, 520)
ROW_REGION = (610, 840, 1120, 2400)

DEX_TITLE_SCORE = 0.60
REWARD_TITLE_SCORE = 0.60
ROW_MIN_AREA = 15000
MAX_CLAIMS = 4


def _edges(rgb):
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    return cv2.Canny(gray, 70, 150)


def _match(edges, template, roi):
    x1, y1, x2, y2 = roi
    area = edges[y1:y2, x1:x2]
    if area.shape[0] < template.shape[0] or area.shape[1] < template.shape[1]:
        return 0.0, None
    result = cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, location = cv2.minMaxLoc(result)
    box = (x1 + location[0], y1 + location[1],
           x1 + location[0] + template.shape[1], y1 + location[1] + template.shape[0])
    return float(score), box


def _center(box):
    return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2


class DexVision:
    """识别图鉴红点、花朵图鉴、图鉴等级奖励和激活状态的奖励行。"""

    def __init__(self, assets: Path):
        self.assets = Path(assets)
        self.templates = {
            name: self._load_template(name + '.png')
            for name in ('dex_title', 'reward_title')
        }
        self._orders = None
        self.home_hint = None

    def _load_template(self, name):
        path = self.assets / name
        with Image.open(path) as source:
            image = source.convert('RGB')
            width = max(1, round(image.width * REFERENCE_SIZE[0] / TEMPLATE_SOURCE_SIZE[0]))
            height = max(1, round(image.height * REFERENCE_SIZE[1] / TEMPLATE_SOURCE_SIZE[1]))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
            return _edges(np.asarray(image))

    @staticmethod
    def frame(image):
        if isinstance(image, np.ndarray):
            image = Image.fromarray(image)
        return np.asarray(normalized(image.convert('RGB'), REFERENCE_SIZE))

    def _orders_vision(self):
        if self._orders is None:
            from garden_orders import OrderVision

            self._orders = OrderVision(self.assets.parent / 'orders')
        return self._orders

    @staticmethod
    def red_dot(frame, roi):
        hsv = cv2.cvtColor(frame, cv2.COLOR_RGB2HSV)
        x1, y1, x2, y2 = roi
        region = hsv[y1:y2, x1:x2]
        mask = (((region[:, :, 0] <= 10) | (region[:, :, 0] >= 170))
                & (region[:, :, 1] >= 120) & (region[:, :, 2] >= 140))
        return int(mask.sum()) >= RED_DOT_MIN

    def dex_back(self, frame):
        """底部图鉴图标的位置；锚点不齐时退回固定坐标。"""
        orders = self._orders_vision()
        small = self._virtual(frame)
        anchors = orders.home_layout(small)
        if not anchors:
            return HOME_DEX_CLICK
        friend = anchors[1]
        region = (max(0, friend[0] - 420), friend[1] - 100, friend[0] + 10, friend[3] + 100)
        try:
            backpack = orders.home_control(small, 'backpack', region)
        except Exception:
            backpack = None
        if backpack is None:
            return HOME_DEX_CLICK
        cx = 2 * ((backpack[0] + backpack[2]) // 2) - ((friend[0] + friend[2]) // 2)
        cy = (backpack[1] + backpack[3] + friend[1] + friend[3]) // 4
        sx = REFERENCE_SIZE[0] / 852
        sy = REFERENCE_SIZE[1] / 1920
        return round(cx * sx), round(cy * sy)

    def dex_dot(self, frame, point=None):
        point = point or self.dex_back(frame)
        x, y = point
        roi = (x + 30, y - 140, x + 86, y - 74)
        return self.red_dot(frame, roi)

    def star_dot(self, frame):
        return self.red_dot(frame, STAR_DOT_ROI)

    def dex_page(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, _ = _match(edges, self.templates['dex_title'], DEX_TITLE_ROI)
        return score >= DEX_TITLE_SCORE

    def reward_page(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, _ = _match(edges, self.templates['reward_title'], REWARD_TITLE_ROI)
        return score >= REWARD_TITLE_SCORE

    @staticmethod
    def _virtual(frame):
        """订单锚点是按 852x1920 做的，本模块的帧是 1260x2844，先缩放再比。"""
        if frame.shape[0] == 1920 and frame.shape[1] == 852:
            return frame
        return cv2.resize(frame, (852, 1920), interpolation=cv2.INTER_AREA)

    def home(self, frame):
        """自己的花园首页：订单锚点齐，且没有图鉴的两个面板挡着。"""
        if self.dex_page(frame) or self.reward_page(frame):
            return False
        if self._orders_vision().home_layout(self._virtual(frame)) is not None:
            return True
        # 图标带红点时订单锚点会失配，退回种植模块的地块定位兜底。
        return bool(self.home_hint and self.home_hint(frame))

    def activated_rows(self, frame):
        """图鉴等级奖励里黄色（激活）的奖励条，按从上到下排序。"""
        rgb = frame.astype(int)
        red, green, blue = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
        mask = ((red >= 220) & (green >= 170) & (blue <= 175) & (red - blue >= 60))
        mask = np.zeros_like(mask, dtype=bool) | mask
        x1, y1, x2, y2 = ROW_REGION
        keep = np.zeros_like(mask)
        keep[y1:y2, x1:x2] = True
        mask &= keep
        contours, _ = cv2.findContours(mask.astype(np.uint8) * 255,
                                       cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes = []
        for contour in contours:
            x, y, width, height = cv2.boundingRect(contour)
            if cv2.contourArea(contour) < ROW_MIN_AREA:
                continue
            if not 280 <= width <= 480 or not 90 <= height <= 190:
                continue
            if not 2.2 <= width / height <= 3.8:
                continue
            boxes.append((x, y, x + width, y + height))
        return sorted(boxes, key=lambda item: (item[1], item[0]))

    def row_patch(self, frame, box):
        y1, y2 = max(0, box[1]), min(frame.shape[0], box[3])
        return frame[y1:y2, box[0]:box[2]]


class DexRewards:
    def __init__(self, runner, assets, log=None):
        self.runner = runner
        self.vision = DexVision(assets)
        self.log = log or getattr(runner, 'log', lambda text: None)
        self._said_empty = False
        self._said_not_home = False

    def enabled(self):
        return bool(self.runner.live_setting(
            'auto_dex', getattr(self.runner, 'auto_dex', False)))

    def _capture(self):
        return self.vision.frame(self.runner.screenshot())

    def _click(self, point):
        self.runner.click(point, reference=REFERENCE_SIZE)

    def _press_back(self):
        try:
            self.runner.device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Back',
                                       timeout=15, check_output=False)
        except Exception:
            pass

    def _frame_with_dot(self, image):
        """拿一帧能同时看到首页和图鉴红点的画面；暗场过渡帧会重拍。"""
        frame = self.vision.frame(image) if image is not None else None
        if frame is not None and self.vision.home(frame) and self.vision.dex_dot(frame):
            return frame, 'ok'
        frame = self._capture()
        for attempt in range(2):
            if self.vision.home(frame) and self.vision.dex_dot(frame):
                return frame, 'ok'
            if attempt == 0:
                self.runner.wait(.8)
                frame = self._capture()
                continue
            return None, ('not_home' if not self.vision.home(frame) else 'no_dot')

    def check(self, image=None, started=None):
        """检查并领取；返回是否真的点过奖励。异常由调用方兜底。"""
        if not self.enabled():
            return False
        frame, reason = self._frame_with_dot(image)
        if frame is None:
            if reason == 'not_home':
                self.log('图鉴：当前不在自己的花园首页，本轮跳过。')
                self._said_not_home = True
            elif not self._said_empty:
                self.log('图鉴：底部图鉴图标没有红点，本轮不处理。')
                self._said_empty = True
            return False
        self._said_empty = False
        self._said_not_home = False
        point = self.vision.dex_back(frame)
        self.log('图鉴：底部图鉴图标有红点，打开花朵图鉴。')
        self._click(point)
        self.runner.wait(1.0)
        frame = self._capture()
        if not self.vision.dex_page(frame):
            self.runner.wait(.8)
            frame = self._capture()
            if not self.vision.dex_page(frame):
                self.log('图鉴：花朵图鉴没有打开，本轮跳过。')
                return False

        if not self.vision.star_dot(frame):
            self.log('图鉴：花朵图鉴顶部的五角星没有红点，关闭页面。')
            self._close_all(frame)
            return False

        self._click(STAR_CLICK)
        self.runner.wait(1.0)
        frame = self._capture()
        if not self.vision.reward_page(frame):
            self.runner.wait(.8)
            frame = self._capture()
            if not self.vision.reward_page(frame):
                self.log('图鉴：等级奖励页没有打开，关闭页面。')
                self._close_all(frame)
                return False

        claimed = self._claim(frame)
        closed, frame = self._close_all(frame)
        if not closed:
            self.log('图鉴：页面没有确认关闭，请检查手机画面。')
        elif claimed:
            self.log(f'图鉴：本轮领取 {claimed} 个等级奖励。')
        else:
            self.log('图鉴：没有可领取的等级奖励。')
        return bool(claimed)

    def _claim(self, frame):
        claimed = 0
        for _ in range(MAX_CLAIMS):
            rows = self.vision.activated_rows(frame)
            if not rows:
                break
            box = rows[0]
            patch = self.vision.row_patch(frame, box)
            self._click(_center(box))
            claimed += 1
            self.log(f'图鉴：点击激活状态的奖励 {_center(box)}。')
            self.runner.wait(.9)
            frame = self._capture()
            if not self.vision.reward_page(frame):
                break
            rows = self.vision.activated_rows(frame)
            if not rows:
                break
            new_box = rows[0]
            new_patch = self.vision.row_patch(frame, new_box)
            if (new_patch.shape == patch.shape
                    and float(np.mean(cv2.absdiff(new_patch, patch))) < 3.0):
                self.log('图鉴：点击后奖励行没有变化，停止本轮领取。')
                break
        return claimed

    def _close_all(self, frame):
        """关掉等级奖励页和花朵图鉴，回到花园。"""
        for _ in range(2):
            if not self.vision.reward_page(frame):
                break
            self._click(REWARD_X_POINT)
            self.runner.wait(.8)
            frame = self._capture()
        for _ in range(2):
            if not self.vision.dex_page(frame):
                break
            self._click(DEX_X_POINT)
            self.runner.wait(.8)
            frame = self._capture()
        if self.vision.dex_page(frame) or self.vision.reward_page(frame):
            self._press_back()
            self.runner.wait(.6)
            frame = self._capture()
        closed = not (self.vision.dex_page(frame) or self.vision.reward_page(frame))
        return closed, frame
