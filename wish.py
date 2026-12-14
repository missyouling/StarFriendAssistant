"""自动许愿。

花园首页右上角显示积分。用户勾选后，每轮种植结束读一次积分：
≥888 执行「许愿一次」，≥7999 执行「许愿十次」（两个都勾时优先十次）。
流程：点「星空许愿」小房子 → 星空许愿室 → 点对应按钮 → 关闭回花园。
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

# 首页：右上角积分数值（星星图标右侧那串数字）。
HOME_POINTS_ROI = (995, 335, 1248, 432)
# 「星空许愿」房车：车身中部的窗户一带（左侧那颗树是蒙蒙果树，别点错）。
HOME_WISH_CLICK = (342, 1208)
HOME_WISH_LABEL = (481, 1323)

# 星空许愿室：左上角返回、标题、居中积分、底部两个按钮。
PAGE_TITLE_ROI = (59, 165, 780, 305)
PAGE_POINTS_ROI = (600, 520, 850, 625)
PAGE_BACK = (84, 251)
ONCE_CLICK = (366, 2320)
TEN_CLICK = (950, 2320)

TITLE_SCORE = 0.60

COST_ONCE = 888
COST_TEN = 7999
POINTS_MAX = 9999999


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
    return float(score), (x1 + location[0], y1 + location[1])


def _parse_points(text):
    """把 OCR 的「7,620」之类读成整数；读不出返回 None。"""
    digits = ''.join(ch for ch in (text or '') if ch.isdigit())
    if not digits:
        return None
    value = int(digits)
    if value > POINTS_MAX:
        return None
    return value


class WishVision:
    """识别积分、许愿室页面和两个许愿按钮。"""

    def __init__(self, assets: Path):
        self.assets = Path(assets)
        with Image.open(self.assets / 'title.png') as source:
            image = source.convert('RGB')
            width = max(1, round(image.width * REFERENCE_SIZE[0] / TEMPLATE_SOURCE_SIZE[0]))
            height = max(1, round(image.height * REFERENCE_SIZE[1] / TEMPLATE_SOURCE_SIZE[1]))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
            self.title = _edges(np.asarray(image))
        self._orders = None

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

    def home(self, frame):
        """真·花园首页：底部导航标签和好友按钮都要在。

        花图鉴、奖励页这些面板底部图标栏还在，home_layout 会退回「只有好友按钮」
        的分支，那种画面不能当成首页去点房车。
        """
        layout = self._orders_vision().home_layout(frame)
        return layout is not None and layout[0] is not None

    def wish_page(self, frame, edges=None):
        edges = _edges(frame) if edges is None else edges
        score, _ = _match(edges, self.title, PAGE_TITLE_ROI)
        return score >= TITLE_SCORE

    def _digits(self, frame, roi, device, name):
        """白字掩膜收紧后交给 OCR，避开左侧星星图标和「积分」两个字。"""
        x1, y1, x2, y2 = roi
        hsv = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_RGB2HSV)
        mask = ((hsv[:, :, 1] <= 80) & (hsv[:, :, 2] >= 195)).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        # 先按列投影切出一段段白字，再从右往左把「字间距 ≤20px」的并成一串：
        # 比例字体里「1」左右留白会到 14px，阈值给紧了会把首位数字切走。
        columns = mask.sum(axis=0) >= 2
        runs, start = [], None
        for index, filled in enumerate(columns):
            if filled and start is None:
                start = index
            elif not filled and start is not None:
                runs.append((start, index - 1))
                start = None
        if start is not None:
            runs.append((start, len(columns) - 1))
        cluster = []
        for run in reversed(runs):
            if cluster and cluster[-1][0] - run[1] > 34:
                break
            cluster.append(run)
        cluster.reverse()
        # 领头那一段如果很宽，就是星星图标的白描边，丢掉。
        while len(cluster) > 1 and cluster[0][1] - cluster[0][0] + 1 >= 38:
            cluster.pop(0)
        if not cluster:
            return None
        left, right = cluster[0][0], cluster[-1][1] + 1
        if right - left < 30:
            return None
        rows = np.where(mask[:, left:right].any(axis=1))[0]
        if len(rows) == 0:
            return None
        top, bottom = int(rows.min()), int(rows.max()) + 1
        patch = frame[y1 + top:y1 + bottom, x1 + left:x1 + right].copy()
        # 逗号只有 4~6px 宽，放大后容易被认成「2」（7,021 读成 72021）；
        # 直接把过窄的笔画涂成底色，只留数字。
        for a, b in cluster:
            if b - a + 1 <= 7:
                start = max(0, a - left)
                stop = min(patch.shape[1], b - left + 1)
                if stop > start:
                    patch[:, start:stop] = patch[0, 0]
        region = Image.fromarray(patch)
        region = region.resize((region.width * 4, region.height * 4), Image.Resampling.LANCZOS)
        # 白字左右贴边容易被 OCR 吃掉首尾，补一圈底色留白。
        canvas = Image.new('RGB', (region.width + 48, region.height + 32), (10, 14, 32))
        canvas.paste(region, (24, 16))
        try:
            text = device.recognize(canvas, name, 'eng', '7', whitelist='0123456789,')
        except Exception:
            return None
        value = _parse_points(text)
        if value is not None and value < 100:
            # 读出来的数小得离谱（实际是四位数），把这一块存下来好对账。
            try:
                canvas.save(f'/tmp/wish_points_{name}.png')
            except Exception:
                pass
        return value

    def home_points(self, frame, device):
        return self._digits(frame, HOME_POINTS_ROI, device, 'wish_points_home')

    def page_points(self, frame, device):
        return self._digits(frame, PAGE_POINTS_ROI, device, 'wish_points_page')


class WishWisher:
    def __init__(self, runner, assets, log=None):
        self.runner = runner
        self.vision = WishVision(assets)
        self.log = log or getattr(runner, 'log', lambda text: None)
        self._said_low = None
        self._said_nohome = False
        self._said_unreadable = False

    # ---------- 设置 ----------
    def _on(self, key, default):
        return bool(self.runner.live_setting(key, getattr(self.runner, key, default)))

    def once_enabled(self):
        return self._on('auto_wish_once', False)

    def ten_enabled(self):
        return self._on('auto_wish_ten', False)

    def enabled(self):
        return self.once_enabled() or self.ten_enabled()

    def _device(self):
        return getattr(self.runner, 'device', None)

    # ---------- 基础动作 ----------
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

    def _plan(self, points):
        """按积分和用户勾选决定这次做哪种许愿；不满足返回 None。"""
        if self.ten_enabled() and points >= COST_TEN:
            return 'ten'
        if self.once_enabled() and points >= COST_ONCE:
            return 'once'
        return None

    def _read_home(self, image):
        """读首页积分：优先复用传入画面，读不到补拍；同时告诉调用方是否见过首页。

        面板动画收起的过渡帧整体压暗，积分白字会糊成一片，这时补拍一帧再读。
        """
        seen_home = False
        frame = None
        if image is not None:
            frame = self.vision.frame(image)
            if self.vision.home(frame):
                seen_home = True
                points = self.vision.home_points(frame, self._device())
                if points is not None:
                    return frame, points, True
        for attempt in range(2):
            frame = self._capture()
            if self.vision.home(frame):
                seen_home = True
                points = self.vision.home_points(frame, self._device())
                if points is not None:
                    return frame, points, True
            if attempt == 0:
                self.runner.wait(.8)
        if not seen_home and self._wake():
            # 熄屏或还没回到花园：唤醒后补拍一次，别把这一轮白白跳掉。
            frame = self._capture()
            if self.vision.home(frame):
                seen_home = True
                points = self.vision.home_points(frame, self._device())
                if points is not None:
                    return frame, points, True
        return frame, None, seen_home

    def _wake(self):
        ensure = getattr(getattr(self.runner, 'device', None), 'ensure_awake', None)
        if not callable(ensure):
            return False
        try:
            ensure()
        except Exception:
            return False
        self.runner.wait(.5)
        return True

    def check(self, image=None, started=None):
        """检查积分并许愿；返回是否真的点过许愿按钮。异常由调用方兜底。"""
        if not self.enabled():
            return False
        frame, points, on_home = self._read_home(image)
        if not on_home:
            if not self._said_nohome:
                self.log('星空许愿：当前不在自己的花园首页，本轮跳过。')
                self._said_nohome = True
            return False
        self._said_nohome = False
        if points is None or frame is None:
            if not self._said_unreadable:
                self.log('星空许愿：右上角积分读不出来，本轮不处理。')
                self._said_unreadable = True
            return False
        self._said_unreadable = False

        plan = self._plan(points)
        if plan is None:
            key = f'{points // COST_ONCE}'
            if self._said_low != key:
                self.log(f'星空许愿：当前积分 {points}，还不到设定的许愿条件，本轮不处理。')
                self._said_low = key
            return False
        self._said_low = None

        label = '许愿十次' if plan == 'ten' else '许愿一次'
        cost = COST_TEN if plan == 'ten' else COST_ONCE
        self.log(f'星空许愿：积分 {points}，满足{label}（{cost}）条件，打开星空许愿室。')
        self._click(HOME_WISH_CLICK)
        self.runner.wait(1.2)
        frame = self._capture()
        if not self.vision.wish_page(frame):
            # 车身没点开就再补一下「星空许愿」标签（截图慢，可能只是还没渲染完）。
            self._click(HOME_WISH_LABEL)
            self.runner.wait(1.2)
            frame = self._capture()
        if not self.vision.wish_page(frame):
            self.runner.wait(1.0)
            frame = self._capture()
            if not self.vision.wish_page(frame):
                self.log('星空许愿：许愿室没有打开，本轮跳过。')
                return False

        # 页面里也有积分：以页面为准再确认一次，避免读到旧数值。
        page_points = self.vision.page_points(frame, self._device())
        if page_points is None:
            self.runner.wait(.8)
            frame = self._capture()
            page_points = self.vision.page_points(frame, self._device())
        if page_points is None:
            # 读不出页面积分就不敢点：宁可这轮不做，也不能拿错数去许愿。
            self.log('星空许愿：许愿室里的积分读不出来，为免误点，先关闭页面。')
            self._close(frame)
            return False
        if page_points < cost:
            self.log(f'星空许愿：许愿室显示积分 {page_points}，不够{label}，关闭页面。')
            self._close(frame)
            return False

        self._click(TEN_CLICK if plan == 'ten' else ONCE_CLICK)
        self.log(f'星空许愿：已点击「{label}」。')
        # 许愿动画要 4~5 秒，等够了再拍一张就基本能一次收掉，
        # 比连拍好几张（每张 4~5 秒）更快。
        self.runner.wait(6.0)
        frame = self._capture()
        closed, frame = self._close(frame)
        if closed:
            after = self.vision.home_points(frame, self._device())
            if after is None:
                self.log(f'星空许愿：本次{label}已点击并回到花园，积分没复核。')
            elif after <= points - cost + 2:
                self.log(f'星空许愿：本次{label}完成，积分 {points} → {after}。')
            else:
                self.log(f'星空许愿：{label}没生效，积分仍是 {after}（许愿前读到 {points}），请检查。')
        else:
            self.log(f'星空许愿：{label}已点击，但许愿室没有确认关闭，请检查手机画面。')
        return True

    def _close(self, frame):
        """关掉许愿室（可能还有奖励弹窗），回到花园。"""
        if self.vision.home(frame):
            return True, frame
        for attempt in range(3):
            if attempt == 1:
                self._press_back()
            else:
                self._click(PAGE_BACK)
            self.runner.wait(1.0)
            frame = self._capture()
            if self.vision.home(frame):
                return True, frame
        if self.vision.wish_page(frame):
            self._press_back()
            self.runner.wait(1.0)
            frame = self._capture()
        return self.vision.home(frame), frame