"""蒙蒙果树自动摘星。

果园首页左侧的蒙蒙果树结出星星后，树冠上会出现 3 颗左右的小星星。
点一下果树会打开「蒙蒙果树」面板，面板里的星星是领取按钮；领完用右上角
X 关闭，回到自己的花园。这里只负责识别与点击，调度由 WebFarmRunner 负责。
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from page_positions import REFERENCE_SIZE, normalized

# 首页果树区域（归一化坐标）。星星只出现在树冠上，y 太小会把树叶的
# 高光当成星星，y 太大则会扫到花园房顶的遮阳棚。
HOME_ROI = (0, 480, 500, 1120)
# 打开面板后，星星在屏幕右半边、树干两侧。
PANEL_ROI = (400, 850, 1260, 1900)
SUBTITLE_ROI = (40, 250, 1010, 760)
CLOSE_ROI = (900, 280, 1230, 570)
PANEL_SUBTITLE_SCORE = 0.70
PANEL_STARS_MIN = 2
CLOSE_SCORE = 0.75
CLOSE_POINT = (1068, 417)
# 模板是从 1280×2832 的手机截图里裁的；识别统一在 1260×2844 的参考画面
# 上做，所以模板只按这个比例缩放，不能当成整屏图去 resize。
TEMPLATE_SOURCE_SIZE = (1280, 2832)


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


def _component_boxes(frame, roi, *, min_width, max_width, min_height, max_height,
                     min_ratio, max_ratio, min_area, max_area,
                     close_kernel=(7, 7), open_kernel=(5, 5)):
    hsv = cv2.cvtColor(frame, cv2.COLOR_RGB2HSV)
    x1, y1, x2, y2 = roi
    region = hsv[y1:y2, x1:x2]
    # 星星是粉/桃色发光体，绿色树叶和白色文字都不在这个色相里。
    mask = ((region[:, :, 0] <= 26) & (region[:, :, 1] >= 45)
            & (region[:, :, 2] >= 165)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones(close_kernel, np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones(open_kernel, np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        x, y, width, height = cv2.boundingRect(contour)
        area = cv2.contourArea(contour)
        if not width or not height:
            continue
        ratio = width / height
        if not (min_width <= width <= max_width
                and min_height <= height <= max_height
                and min_ratio <= ratio <= max_ratio
                and min_area <= area <= max_area):
            continue
        boxes.append((x1 + x, y1 + y, x1 + x + width, y1 + y + height))
    return boxes


class TreeVision:
    """识别首页小星星、面板大星星、面板标题和关闭按钮。"""

    def __init__(self, assets: Path):
        self.assets = Path(assets)
        self.subtitle = self._load_template("subtitle.png")
        self.close = self._load_template("close.png")

    def _load_template(self, name):
        path = self.assets / name
        with Image.open(path) as source:
            image = source.convert("RGB")
            width = max(1, round(image.width * REFERENCE_SIZE[0] / TEMPLATE_SOURCE_SIZE[0]))
            height = max(1, round(image.height * REFERENCE_SIZE[1] / TEMPLATE_SOURCE_SIZE[1]))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
            return _edges(np.asarray(image))

    @staticmethod
    def frame(image):
        if isinstance(image, np.ndarray):
            image = Image.fromarray(image)
        return np.asarray(normalized(image.convert("RGB"), REFERENCE_SIZE))

    def home_stars(self, frame):
        """首页树冠上的小星星，返回归一化坐标框。"""
        return sorted(_component_boxes(
            frame, HOME_ROI,
            min_width=40, max_width=110, min_height=35, max_height=100,
            min_ratio=.65, max_ratio=1.7, min_area=900, max_area=6000),
            key=lambda box: (box[1], box[0]))

    def panel_stars(self, frame):
        """蒙蒙果树面板里带数字的大星星（领取按钮）。"""
        return sorted(_component_boxes(
            frame, PANEL_ROI,
            min_width=70, max_width=240, min_height=55, max_height=200,
            min_ratio=.85, max_ratio=1.9, min_area=2200, max_area=24000,
            close_kernel=(9, 9)),
            key=lambda box: (box[1], box[0]))

    def panel(self, frame, edges=None):
        """面板识别：副标题模板优先，大星星数量和关闭按钮兜底。"""
        edges = _edges(frame) if edges is None else edges
        score, _ = _match(edges, self.subtitle, SUBTITLE_ROI)
        if score >= PANEL_SUBTITLE_SCORE:
            return True
        if len(self.panel_stars(frame)) >= PANEL_STARS_MIN:
            return True
        close_score, _ = _match(edges, self.close, CLOSE_ROI)
        return close_score >= CLOSE_SCORE

    def close_box(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, box = _match(edges, self.close, CLOSE_ROI)
        if score >= CLOSE_SCORE and box is not None:
            return box
        # 面板模板偶尔被动画干扰；调用方已经确认是果树面板时，用固定
        # 右上角位置兜底。首页不会走到这里。
        return None


class TreeStars:
    def __init__(self, runner, assets, log=None):
        self.runner = runner
        self.vision = TreeVision(assets)
        self.log = log or getattr(runner, "log", lambda text: None)
        self._said_empty = False
        self._last_count = None

    def enabled(self):
        return bool(self.runner.live_setting(
            "auto_tree", getattr(self.runner, "auto_tree", False)))

    @staticmethod
    def _center(box):
        return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2

    def _capture(self):
        image = self.runner.screenshot()
        return image, self.vision.frame(image)

    def _click(self, box):
        self.runner.click(self._center(box), reference=REFERENCE_SIZE)

    def _orders_panel(self, frame):
        """这一帧是不是花园订单面板（和果树面板长得像，要分开）。"""
        check = getattr(self.runner, "orders_panel_open", None)
        return bool(check and check(frame))

    def _panel_open(self, frame):
        return self.vision.panel(frame)

    def _close_panel(self, frame):
        """关闭蒙蒙果树面板；关不掉时按一次返回键兜底。"""
        for attempt in range(2):
            edges = _edges(frame)
            box = self.vision.close_box(frame, edges)
            if box is None:
                # 面板确认存在但模板暂时没匹配到：点固定位置。
                self.runner.click(CLOSE_POINT, reference=REFERENCE_SIZE)
            else:
                self._click(box)
            self.runner.wait(.7)
            _, frame = self._capture()
            if not self._panel_open(frame):
                return True, frame
            if attempt == 0:
                try:
                    self.runner.device.command(
                        "shell", "uitest", "uiInput", "keyEvent", "Back",
                        timeout=15, check_output=False)
                except Exception:
                    pass
                self.runner.wait(.5)
                _, frame = self._capture()
                if not self._panel_open(frame):
                    return True, frame
        self.log("蒙蒙果树：面板未能确认关闭，请检查手机画面。")
        return False, frame

    def _collect_panel(self, frame):
        """逐颗点击面板星星，点完关闭面板。"""
        clicked = 0
        seen = []
        for _ in range(8):
            stars = self.vision.panel_stars(frame)
            if not stars:
                break
            # 只点还没点过的星星。若全部点过仍停留，说明领取动画还没结束或
            # 这颗星当前不可领，直接关面板，绝不重复点同一颗。
            star = next((box for box in stars
                         if all(abs(self._center(box)[0] - x) + abs(self._center(box)[1] - y) > 60
                                for x, y in seen)), None)
            if star is None:
                break
            center = self._center(star)
            seen.append(center)
            self._click(star)
            clicked += 1
            self.log(f"蒙蒙果树：点击面板星星 {center}。")
            self.runner.wait(.9)
            _, frame = self._capture()
            if not self._panel_open(frame):
                # 个别领取动画会直接收起面板，此时已经回到花园。
                break
        closed, frame = (True, frame)
        if self._panel_open(frame):
            closed, frame = self._close_panel(frame)
        if clicked:
            self.log(f"蒙蒙果树：本次点击 {clicked} 颗星星" + ("，面板已关闭。" if closed else "，面板关闭未确认。"))
        return clicked > 0, frame

    def check(self, image=None, started=None):
        """检查并收取；返回是否真的点了星星。任何异常都由调用方兜底。"""
        if not self.enabled():
            return False
        if image is None:
            image, frame = self._capture()
        else:
            frame = self.vision.frame(image)
        if self._orders_panel(frame):
            # 订单面板是模态弹窗，点进去会误触提交，先关掉再说。
            self.log("蒙蒙果树：界面还开着花园订单面板，先关掉。")
            self.runner.close_orders_panel(image or self.runner.screenshot())
            return False
        if self._panel_open(frame):
            changed, _ = self._collect_panel(frame)
            return changed

        stars = self.vision.home_stars(frame)
        if not stars:
            if not self._said_empty:
                self.log("蒙蒙果树：当前没有可收星星。")
                self._said_empty = True
            self._last_count = 0
            return False
        self._said_empty = False
        self._last_count = len(stars)
        self.log(f"蒙蒙果树：发现 {len(stars)} 颗星星，点击果树收取。")

        # 先点树冠中心（星星簇的中心），一般就是果树的点击区域；
        # 如果这个位置正好是某颗星星，也会打开面板或直接领取。
        xs = [self._center(box)[0] for box in stars]
        ys = [self._center(box)[1] for box in stars]
        self.runner.click((sum(xs) // len(xs), sum(ys) // len(ys)),
                          reference=REFERENCE_SIZE)
        self.runner.wait(.9)
        _, frame = self._capture()
        if not self._panel_open(frame):
            # 面板有淡入动画，0.9 秒时偶尔还没出现副标题或大星星；再等一帧。
            self.runner.wait(.6)
            _, frame = self._capture()
        if self._orders_panel(frame):
            self.log("蒙蒙果树：这次点击误开了花园订单面板，先关掉。")
            self.runner.close_orders_panel(image or self.runner.screenshot())
            return False
        if self._panel_open(frame):
            changed, _ = self._collect_panel(frame)
            return changed

        # 没有面板，可能是点一下直接收一颗：逐颗点击剩余星星。
        for _ in range(4):
            current = self.vision.home_stars(frame)
            if not current:
                # 领取动画有时会先让星星消失、面板稍后才出现；再确认一次，
                # 避免把过渡画面误判成已经回到花园。
                self.runner.wait(.5)
                _, frame = self._capture()
                if self._panel_open(frame):
                    changed, _ = self._collect_panel(frame)
                    return changed
                if not self.vision.home_stars(frame):
                    if self._last_count:
                        self.log("蒙蒙果树：星星已收取。")
                    self._last_count = 0
                    return True
                current = self.vision.home_stars(frame)
            self._click(current[0])
            self.runner.wait(.8)
            _, frame = self._capture()
            if self._panel_open(frame):
                changed, _ = self._collect_panel(frame)
                return changed
            stars = current
        self.log("蒙蒙果树：点击后仍未确认星星消失，请检查手机画面。")
        return False
