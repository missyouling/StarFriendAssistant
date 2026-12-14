"""播种后的自动施肥。

实测（1280×2832 真机）：点任意一块作物，底部会浮出一条肥料条，袋子上方的绿色
药丸写着剩余肥料时长（例如「38.6小时」，和背包里「肥料」的余量一致）。点袋子
本身就会施肥，游戏按「每次最多加速 1 小时」扣时长。

所以流程跟播种一样是「点地块」，区别只是把第二次点击落到肥料条上：
    点地块 → 肥料条出现（读余量）→ 点肥料条 → 再读余量看扣了多少
扣掉 ≥1.5 小时说明一次就把整园挨个施了；只扣 1 小时说明只作用于这一株，
那就按地块逐块补。
"""

from __future__ import annotations

import re

import cv2
import numpy as np
from PIL import Image

from page_positions import REFERENCE_SIZE

# 底部肥料条：袋子中心（参考图 1260×2844 坐标）与余量文字所在的绿色药丸。
BAR_CLICK = (639, 2513)
HOURS_ROI = (520, 2585, 762, 2668)
PILL_GREEN_MIN = 1500
HOURS_PAD = 20


def _normalize(image):
    """统一缩放到参考分辨率，坐标才能和模板/常量对齐。"""
    if isinstance(image, np.ndarray):
        image = Image.fromarray(image)
    if image.size == REFERENCE_SIZE:
        return np.asarray(image.convert('RGB'))
    return np.asarray(image.convert('RGB').resize(REFERENCE_SIZE, Image.Resampling.LANCZOS))


class FertVision:
    def __init__(self, assets=None):
        self.assets = assets

    @staticmethod
    def frame(image):
        return _normalize(image)

    def bar_visible(self, frame):
        x1, y1, x2, y2 = HOURS_ROI
        hsv = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_RGB2HSV)
        green = ((hsv[:, :, 0] >= 45) & (hsv[:, :, 0] <= 90)
                 & (hsv[:, :, 1] >= 120) & (hsv[:, :, 2] >= 120))
        return int(green.sum()) >= PILL_GREEN_MIN

    def hours(self, frame, device, name='fert_hours'):
        """读肥料条上的剩余小时数；读不到返回 None。"""
        x1, y1, x2, y2 = HOURS_ROI
        region = frame[y1:y2, x1:x2]
        hsv = cv2.cvtColor(region, cv2.COLOR_RGB2HSV)
        green = ((hsv[:, :, 0] >= 45) & (hsv[:, :, 0] <= 90)
                 & (hsv[:, :, 1] >= 120) & (hsv[:, :, 2] >= 120))
        if int(green.sum()) < PILL_GREEN_MIN:
            return None
        # 药丸上的字是白色（饱和度低），拿它做掩膜把数字抠出来。
        white = ((hsv[:, :, 1] <= 70) & (hsv[:, :, 2] >= 185)).astype(np.uint8)
        white = cv2.morphologyEx(white, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        cols = np.where(white.sum(axis=0) >= 2)[0]
        rows = np.where(white.sum(axis=1) >= 2)[0]
        if len(cols) < 8 or len(rows) < 6:
            return None
        left, right = int(cols.min()), int(cols.max()) + 1
        top, bottom = int(rows.min()), int(rows.max()) + 1
        patch = Image.fromarray(region[top:bottom, left:right])
        patch = patch.resize((patch.width * 5, patch.height * 5), Image.Resampling.LANCZOS)
        canvas = Image.new('RGB', (patch.width + 40, patch.height + 30), (40, 150, 70))
        canvas.paste(patch, (20, 15))
        try:
            text = device.recognize(canvas, name, 'eng', '7', whitelist='0123456789.')
        except Exception:
            return None
        match = re.search(r'\d+(?:\.\d+)?', text or '')
        if not match:
            return None
        try:
            return float(match.group(0))
        except ValueError:
            return None


class Fertilizer:
    """一轮施肥：先点一株试扣一次，再按扣掉的时长决定要不要逐块补。"""

    SETTLE = 1.2
    AFTER = 2.2
    SINGLE_STEP = 0.9

    def __init__(self, runner, assets=None):
        self.runner = runner
        self.vision = FertVision(assets)
        self.log = getattr(runner, 'log', print)

    def _device(self):
        return getattr(self.runner, 'device', None)

    def _capture(self):
        return self.vision.frame(self.runner.screenshot())

    def _click(self, point):
        self.runner.click(point, reference=REFERENCE_SIZE)

    def check(self, image, plots):
        plots = [p for p in (plots or []) if p]
        if not plots:
            return False
        frame = self.vision.frame(image) if image is not None else self._capture()
        if not self.vision.bar_visible(frame):
            # 肥料条只在点开作物时出现，先点第一块地把它叫出来。
            self._click(plots[0])
            self.runner.wait(self.SETTLE)
            frame = self._capture()
        before = self.vision.hours(frame, self._device())
        if before is None:
            self.log('施肥：点开作物后没看到底部肥料条，本轮跳过。')
            self._close()
            return False
        self._click(BAR_CLICK)
        self.runner.wait(self.AFTER)
        after = self.vision.hours(self._capture(), self._device(), 'fert_hours_after')
        if after is None:
            self.log(f'施肥：已点肥料条，但余量读不出来（原 {before:.1f} 小时），本轮就此收手。')
            self._close()
            return False
        used = before - after
        if used <= 0.05:
            self.log('施肥：点了肥料条但余量没变，可能不是施肥入口，本轮不再点。')
            self._close()
            return False
        if used >= 1.5:
            self.log(f'施肥：肥料 {before:.1f} → {after:.1f} 小时，整园已一并施肥。')
            self._close()
            return True
        # 只给了一株：剩下每块地各点一次肥料条。
        done = 1
        for plot in plots[1:]:
            self._click(plot)
            self.runner.wait(self.SINGLE_STEP)
            self._click(BAR_CLICK)
            self.runner.wait(self.SINGLE_STEP)
            done += 1
        self.log(f'施肥：肥料 {before:.1f} → {after:.1f} 小时（每株 1 小时），已逐块点了 {done} 块。')
        self._close()
        return True

    def _close(self):
        """把作物弹窗收掉，别把面板留给后续步骤。"""
        try:
            self.runner.close_overlay(None, force=True)
        except TypeError:
            try:
                self.runner.close_overlay()
            except Exception:
                pass
        except Exception:
            pass