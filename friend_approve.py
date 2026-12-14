"""自动批准星空好友申请。

花园首页右下角「好友」图标右上角出现红点，一般就是有人发来好友申请。
流程：点头像 → 好友列表 → 「＋添加好友」→ 星空寻友 → 在「好友申请」
列表里把带蓝色 ✅ 的申请逐个批准 → 关闭页面回到花园。
这里只负责识别与点击，调度由 WebFarmRunner 负责。
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from page_positions import REFERENCE_SIZE, normalized

# 模板裁自 1280×2832 的手机截图；识别统一在 1260×2844 的参考画面做，
# 所以模板只按比例缩放，不能当整屏图去 resize。
TEMPLATE_SOURCE_SIZE = (1280, 2832)

# 首页：好友按钮的红点在头像右上角，点击头像中间打开好友列表。
HOME_FRIENDS_CLICK = (1147, 2608)
HOME_DOT_ROI = (1150, 2445, 1230, 2505)
RED_DOT_MIN = 150

# 好友列表：顶部两个标签、右上角 X、底部「＋添加好友」。
FRIENDS_TAB_CLICK = (345, 914)
LIST_TABS_ROI = (50, 840, 1215, 990)
LIST_X_ROI = (1040, 720, 1220, 900)
LIST_X_POINT = (1127, 808)
ADD_BUTTON_ROI = (660, 2580, 1110, 2760)
ADD_BUTTON_CLICK = (901, 2676)

# 星空寻友：标题、右上角 X；标题下面那行「星空专属ID」用来二次确认。
SEARCH_TITLE_ROI = (310, 450, 950, 660)
SEARCH_ID_ROI = (280, 670, 1030, 810)
SEARCH_X_ROI = (1000, 510, 1190, 700)
SEARCH_X_POINT = (1088, 607)

# 「好友申请」列表里，蓝色 ✅ 在每行右侧操作列，红色 ✕ 在它右边。
CHECK_ROI = (790, 1080, 1000, 2410)
CHECK_TOP = 1120
CHECK_BOTTOM = 2340

TABS_SCORE = 0.60
LIST_X_SCORE = 0.65
ADD_SCORE = 0.70
SEARCH_TITLE_SCORE = 0.70
SEARCH_ID_SCORE = 0.75
SEARCH_X_SCORE = 0.70

MAX_APPROVALS = 30
MAX_SCROLLS = 8
SCROLL_START = (700, 2180)
SCROLL_END = (700, 1560)
SCROLL_SPEED = 600
LIST_VIEW = (100, 1100, 1180, 2360)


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


class FriendVision:
    """识别好友红点、好友列表、星空寻友和待批准的 ✅。"""

    def __init__(self, assets: Path):
        self.assets = Path(assets)
        self.templates = {
            name: self._load_template(name + '.png')
            for name in ('tabs', 'list_x', 'add_button', 'search_title', 'search_id', 'search_x')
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

    def red_dot(self, frame, box=None):
        """首页好友头像右上角是否挂着红点。

        有好友按钮的锚点就按按钮右上角算红点位置，图标行整体挪动也不会漏判。
        """
        hsv = cv2.cvtColor(frame, cv2.COLOR_RGB2HSV)
        if box is None:
            roi = HOME_DOT_ROI
        else:
            roi = (box[2] - 12, box[1] - 52, box[2] + 40, box[1] + 4)
        x1, y1, x2, y2 = roi
        region = hsv[y1:y2, x1:x2]
        mask = (((region[:, :, 0] <= 10) | (region[:, :, 0] >= 170))
                & (region[:, :, 1] >= 120) & (region[:, :, 2] >= 140))
        return int(mask.sum()) >= RED_DOT_MIN

    def friend_list(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, _ = _match(edges, self.templates['tabs'], LIST_TABS_ROI)
        return score >= TABS_SCORE

    def add_button(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, _ = _match(edges, self.templates['add_button'], ADD_BUTTON_ROI)
        return score >= ADD_SCORE

    def list_close_box(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, box = _match(edges, self.templates['list_x'], LIST_X_ROI)
        return box if score >= LIST_X_SCORE else None

    def star_search(self, frame, edges=None):
        """星空寻友页：标题为主，必要时用「星空专属ID」二次确认。"""
        edges = _edges(frame) if edges is None else edges
        score, _ = _match(edges, self.templates['search_title'], SEARCH_TITLE_ROI)
        if score >= SEARCH_TITLE_SCORE:
            return True
        id_score, _ = _match(edges, self.templates['search_id'], SEARCH_ID_ROI)
        return id_score >= SEARCH_ID_SCORE

    def search_close_box(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, box = _match(edges, self.templates['search_x'], SEARCH_X_ROI)
        return box if score >= SEARCH_X_SCORE else None

    def check_boxes(self, frame):
        """好友申请行右侧的蓝色 ✅，按屏幕从上到下排序。"""
        hsv = cv2.cvtColor(frame, cv2.COLOR_RGB2HSV)
        x1, y1, x2, y2 = CHECK_ROI
        region = hsv[y1:y2, x1:x2]
        mask = ((region[:, :, 0] >= 88) & (region[:, :, 0] <= 105)
                & (region[:, :, 1] >= 100) & (region[:, :, 2] >= 160)).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes = []
        for contour in contours:
            x, y, width, height = cv2.boundingRect(contour)
            if not (90 <= width <= 140 and 45 <= height <= 90):
                continue
            if not 1.2 <= width / height <= 2.4:
                continue
            area = cv2.contourArea(contour)
            if area < .5 * width * height or area > 9000:
                continue
            box = (x1 + x, y1 + y, x1 + x + width, y1 + y + height)
            if not CHECK_TOP <= box[1] + height // 2 <= CHECK_BOTTOM:
                continue
            boxes.append(box)
        return sorted(boxes, key=lambda item: (item[1], item[0]))

    @staticmethod
    def _virtual(frame):
        """订单锚点是按 852x1920 做的，本模块的帧是 1260x2844，先缩放再比。"""
        if frame.shape[0] == 1920 and frame.shape[1] == 852:
            return frame
        return cv2.resize(frame, (852, 1920), interpolation=cv2.INTER_AREA)

    def home(self, frame):
        """是不是自己的花园首页（复用订单模块的锚点，避免在别人花园误点）。"""
        if self._orders is None:
            from garden_orders import OrderVision

            self._orders = OrderVision(self.assets.parent / 'orders')
        if self._orders.home_layout(self._virtual(frame)) is not None:
            return True
        # 好友图标带红点时订单锚点会失配，退回种植模块的地块定位兜底。
        return bool(self.home_hint and self.home_hint(frame))

    @staticmethod
    def _reference_box(box):
        """852x1920 里的框换算回本模块的 1260x2844。"""
        if box is None:
            return None
        sx = REFERENCE_SIZE[0] / 852
        sy = REFERENCE_SIZE[1] / 1920
        return (round(box[0] * sx), round(box[1] * sy), round(box[2] * sx), round(box[3] * sy))

    def home_box(self, frame):
        """首页好友按钮的实际位置；锚点不齐时返回 None，改用固定坐标。"""
        if self._orders is None:
            from garden_orders import OrderVision

            self._orders = OrderVision(self.assets.parent / 'orders')
        anchors = self._orders.home_layout(self._virtual(frame))
        return self._reference_box(anchors[1]) if anchors else None

    def list_view(self, frame):
        x1, y1, x2, y2 = LIST_VIEW
        return cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_RGB2GRAY)

    def row_patch(self, frame, point):
        """点过的那一行（昵称 + 操作列），用来判断这次批准确实生效。"""
        y = point[1]
        top = max(0, y - 70)
        bottom = min(frame.shape[0], y + 70)
        return frame[top:bottom, 60:1200]


class FriendApprovals:
    def __init__(self, runner, assets, log=None):
        self.runner = runner
        self.vision = FriendVision(assets)
        self.log = log or getattr(runner, 'log', lambda text: None)
        self._said_empty = False
        self._said_not_home = False

    def enabled(self):
        return bool(self.runner.live_setting(
            'auto_friends', getattr(self.runner, 'auto_friends', False)))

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

    def _scroll_down(self):
        self.runner.swipe(SCROLL_START, SCROLL_END, SCROLL_SPEED, reference=REFERENCE_SIZE)

    def _close_search(self, frame):
        """关闭星空寻友页；关不掉时按一次返回键兜底。"""
        if not self.vision.star_search(frame):
            return True, frame
        for attempt in range(2):
            box = self.vision.search_close_box(frame)
            self._click(_center(box) if box else SEARCH_X_POINT)
            self.runner.wait(.8)
            frame = self._capture()
            if not self.vision.star_search(frame):
                return True, frame
            self._press_back()
            self.runner.wait(.6)
            frame = self._capture()
            if not self.vision.star_search(frame):
                return True, frame
        self.log('星空好友：星空寻友页未能确认关闭，请检查手机画面。')
        return False, frame

    def _close_list(self, frame):
        """关闭好友列表，回到花园。"""
        for attempt in range(2):
            box = self.vision.list_close_box(frame)
            self._click(_center(box) if box else LIST_X_POINT)
            self.runner.wait(.8)
            frame = self._capture()
            if self.vision.home(frame):
                return True, frame
            self._press_back()
            self.runner.wait(.6)
            frame = self._capture()
            if self.vision.home(frame):
                return True, frame
        self.log('星空好友：好友列表未能确认关闭，请检查手机画面。')
        return False, frame

    def _approve_requests(self, frame):
        """在当前画面里逐个批准 ✅，点完一屏就下滑，直到到底或达到上限。"""
        approved = 0
        scrolls = 0
        while approved < MAX_APPROVALS and scrolls <= MAX_SCROLLS:
            if not self.vision.star_search(frame):
                break
            while approved < MAX_APPROVALS:
                if not self.vision.star_search(frame):
                    break
                boxes = self.vision.check_boxes(frame)
                if not boxes:
                    break
                box = boxes[0]
                point = _center(box)
                before = self.vision.row_patch(frame, point)
                self._click(point)
                self.log(f'星空好友：批准好友申请 {point}。')
                self.runner.wait(1.0)
                frame = self._capture()
                after = self.vision.row_patch(frame, point)
                # 批准确认后这一行会消失、下面的行往上补；如果这一行原样
                # 不动，说明这次没生效（上限/网络），立即收手别再连点。
                if before is not None and after is not None:
                    if float(cv2.absdiff(before, after).mean()) < 3.0:
                        self.log('星空好友：点击后列表没有变化，停止本轮批准。')
                        return approved, frame
                approved += 1
                if not self.vision.star_search(frame):
                    return approved, frame
            if approved >= MAX_APPROVALS:
                break
            before = self.vision.list_view(frame)
            self._scroll_down()
            self.runner.wait(1.0)
            frame = self._capture()
            after = self.vision.list_view(frame)
            if before is not None and after is not None:
                if float(cv2.absdiff(before, after).mean()) < 1.5:
                    break
            scrolls += 1
        return approved, frame

    def _frame_with_dot(self, image):
        """拿一帧能同时看到红点和花园首页的画面。

        果树面板收起的那一帧整体被压暗，红点会暗到认不出来，首页锚点也
        可能匹配不上；遇到这种过渡画面就重拍一帧再判。
        """
        frame = self.vision.frame(image) if image is not None else None
        if frame is not None and self.vision.home(frame):
            box = self.vision.home_box(frame)
            if self.vision.red_dot(frame, box):
                return frame, 'ok'
        frame = self._capture()
        for attempt in range(2):
            box = self.vision.home_box(frame)
            if box is not None and self.vision.red_dot(frame, box):
                return frame, 'ok'
            if attempt == 0:
                self.runner.wait(.8)
                frame = self._capture()
                continue
            return None, ('not_home' if not self.vision.home(frame) else 'no_dot')

    def check(self, image=None, started=None):
        """检查并批准；返回是否真的点过 ✅。异常由调用方兜底。"""
        if not self.enabled():
            return False
        frame, reason = self._frame_with_dot(image)
        if frame is None:
            if reason == 'not_home':
                self.log('星空好友：当前不在自己的花园首页，本轮跳过。')
                self._said_not_home = True
            else:
                self.log('星空好友：好友图标没有红点，本轮不处理。')
                self._said_empty = True
            return False
        self._said_empty = False
        self._said_not_home = False
        self.log('星空好友：发现好友申请红点，打开好友列表。')
        box = self.vision.home_box(frame)
        self._click(_center(box) if box else HOME_FRIENDS_CLICK)
        self.runner.wait(1.0)
        frame = self._capture()
        if not self.vision.friend_list(frame):
            self.runner.wait(.8)
            frame = self._capture()
            if not self.vision.friend_list(frame):
                self.log('星空好友：好友列表没有打开，本轮跳过。')
                return False

        # 先切到「星空好友」标签，避免上次停在「好友动态」。
        self._click(FRIENDS_TAB_CLICK)
        self.runner.wait(.5)
        frame = self._capture()
        if not self.vision.friend_list(frame):
            self.log('星空好友：好友列表意外关闭，本轮跳过。')
            return False
        if not self.vision.add_button(frame):
            self.log('星空好友：没有找到「添加好友」按钮，本轮跳过。')
            self._close_list(frame)
            return False
        self._click(ADD_BUTTON_CLICK)
        self.runner.wait(1.1)
        frame = self._capture()
        if not self.vision.star_search(frame):
            self.runner.wait(.8)
            frame = self._capture()
            if not self.vision.star_search(frame):
                self.log('星空好友：星空寻友页没有打开，退回好友列表。')
                self._close_list(frame)
                return False

        approved, frame = self._approve_requests(frame)
        closed, frame = self._close_search(frame)
        if self.vision.friend_list(frame):
            self._close_list(frame)
        if approved:
            self.log(f'星空好友：本次批准 {approved} 条好友申请。')
        else:
            self.log('星空好友：本轮没有批准新的申请（列表无待处理 ✅ 或点击未生效）。')
        return approved > 0
