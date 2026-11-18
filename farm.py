"""Screenshot-driven garden automation for the calibrated Pura 70 Pro layout."""
import json
import random
import re
import statistics
import time
from datetime import date
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw
from diagnostics import save_diagnostic

VIRTUAL = (852, 1920)
STAR_BUNDLE = 'com.atomicservice.6917586830203553346'
BATCH_CLICK_INTERVAL = .6
MAX_DEVICE_BATCH = 24  # Maximum number of plots in the calibrated 4×6 garden.
# Ten unlocked plots in the user's current garden, relative to the sign centre.
PLOTS = [(14, -126), (-77, -84), (-168, -42), (104, -84), (14, -42),
         (-77, 0), (194, -42), (104, 0), (288, 0), (194, 42)]

class FarmStopped(Exception):
    pass

class GardenPositionUnavailable(FarmStopped):
    """The plot grid cannot be located reliably in the current screenshot."""
    pass

def next_check_seconds(data, crop, minutes, planted, now=None):
    """Use a verified planting time when available; otherwise check periodically."""
    total = float(minutes) * 60
    if planted:
        return total + 2
    now = time.time() if now is None else now
    try:
        state = json.loads((Path(data) / 'farm_state.json').read_text(encoding='utf-8'))
        started = float(state['last_attempt_at'])
        if (state.get('confirmed') is True and state.get('crop') == crop and
            float(state.get('maturity_minutes')) == float(minutes) and started <= now):
            remaining = started + total - now
            if remaining > 0:
                return remaining + 2
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return min(300, max(30, total / 10))

def parse_crop_countdown(text, crop, minutes, allow_growth_label=False):
    """Read one unambiguous HH:MM:SS from the selected crop popup."""
    normalized = re.sub(r'\s+', '', text or '')
    matches = re.findall(r'(?<!\d)(\d{1,2}):(\d{2}):(\d{2})(?!\d)', normalized)
    if len(matches) != 1:
        return None
    hours, mins, secs = map(int, matches[0])
    remaining = hours * 3600 + mins * 60 + secs
    if mins >= 60 or secs >= 60:
        return None
    return remaining

def runner_next_check_seconds(runner, planted):
    observed = getattr(runner, 'observed_maturity_at', None)
    if not planted and observed is not None:
        return max(2, observed - time.time())
    return next_check_seconds(runner.data, runner.crop_name, runner.minutes, planted)

def run_scheduled_cycle(runner):
    """Retry uncertain maturity in-process instead of arming a 2-second OS task."""
    for attempt in range(3):
        harvested, planted = runner.run_cycle()
        if not getattr(runner, 'retry_soon', False):
            return harvested, planted
        if attempt < 2:
            runner.log('成熟状态仍不明确，2 秒后重新检查。')
            runner.wait(2)
    raise FarmStopped('成熟状态多次复查仍不明确，定时任务已暂停，请检查手机。')

class FarmVision:
    def __init__(self, assets):
        self.assets = Path(assets)
        self.sign = self.load('sign.png')
        self.basket = self.load('basket.png')
        self.seedbar = self.load('seedbar.png')
        self.seedbar_top = self.load('seedbar_top.png')
        self.white_sprout = self.load('white_sprout.png')
        self.white_bud = self.load('white_bud.png')
        self.white_mature = self.load('white_mature.png')
        self.harvest_label = self.load('harvest_label.png')
        self.countdown_clock = self.load('countdown_clock.png')
        self.ground_edge = self.load('ground_edge.png')
        with Image.open(self.assets / 'ground_edge_mask.png') as mask:
            self.ground_edge_mask = np.asarray(mask.convert('L'))
        self.go_space = self.load('go_space.png')
        self.return_garden = self.load('return_garden.png')
        self.grid = None

    def ground_match(self, frame):
        # The mask keeps only the lower soil rim/shadow and exterior ground.
        # It excludes tile contents, so grass, soil and crops may change freely.
        area = cv2.cvtColor(frame[900:1700, :], cv2.COLOR_BGR2GRAY)
        template = cv2.cvtColor(self.ground_edge, cv2.COLOR_BGR2GRAY)
        result = cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED,
                                   mask=self.ground_edge_mask)
        result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
        _, score, _, position = cv2.minMaxLoc(result)
        return score, position

    def board_position(self, image):
        """Locate row 0/column 0 from the board's lower outer edge."""
        score, (x, y) = self.ground_match(self.bgr(image))
        if score < .90:
            raise GardenPositionUnavailable(f'无法可靠定位地块边界（相似度 {score:.3f}/0.900），边界可能被遮挡或超出屏幕。')
        # Template top-left is (-240, +358) from the first plot centre.
        return x + 240, y + 900 - 358

    def recognition_details(self, image):
        """Use the exact search regions/thresholds used by the recognizers."""
        frame = self.bgr(image)
        details = []
        score, (x, y) = self.ground_match(frame)
        details.append(dict(name='ground_edge', score=float(score), threshold=.90,
                            accepted=bool(score >= .90), roi=[0, 900, 852, 1700],
                            box=[x, y+900, x+self.ground_edge.shape[1], y+900+self.ground_edge.shape[0]]))
        specs = [('sign', self.sign, (0, 600, 852, 1550), .80),
                 ('go_space', self.go_space, (0, 0, 852, 1920), .88),
                 ('return_garden', self.return_garden, (0, 0, 852, 1920), .88),
                 ('basket', self.basket, (180, 1600, 650, 1820), .80),
                 ('seedbar_bottom', self.seedbar, (85, 1750, 145, 1790), .72),
                 ('seedbar_top', self.seedbar_top, (80, 1620, 140, 1650), .72)]
        for name, template, roi, threshold in specs:
            left, top, right, bottom = roi
            score, (x, y) = self.match(frame[top:bottom, left:right], template)
            x, y = x + left, y + top
            details.append(dict(name=name, score=float(score), threshold=threshold,
                                accepted=bool(score >= threshold), roi=list(roi),
                                box=[x, y, x + template.shape[1], y + template.shape[0]]))
        return details

    def diagnostic_image(self, image, details, click=None, phase=''):
        marked = image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(marked)
        for item in details:
            color = '#32ff70' if item['accepted'] else '#ff5555'
            draw.rectangle(item['roi'], outline='#55bfff', width=1)
            draw.rectangle(item['box'], outline=color, width=3)
            x, y, _, _ = item['box']
            label = f"{item['name']} {item['score']:.3f}/{item['threshold']:.2f}"
            draw.text((min(x, 590), max(0, y-14)), label, fill=color,
                      stroke_width=1, stroke_fill='black')
        try:
            if self.grid is not None:
                points = self.plots(image)
            else:
                grid = self.detect_grid(image)
                bx, by = self.board_position(image)
                points = [(f'r{row+1}c{col+1}', (bx+90*(col-row), by+42*(col+row)))
                          for row, col in grid]
            for number, (state, (x, y)) in enumerate(points, 1):
                draw.rectangle((x-25, y-18, x+25, y+18), outline='yellow', width=2)
                draw.text((x-20, y), f'{number}:{state}', fill='yellow',
                          stroke_width=1, stroke_fill='black')
        except FarmStopped:
            pass
        if click is not None:
            x, y = click
            draw.line((x-15, y, x+15, y), fill='magenta', width=3)
            draw.line((x, y-15, x, y+15), fill='magenta', width=3)
        draw.rectangle((0, 0, 852, 28), fill='black')
        draw.text((8, 7), f'{phase} | green=pass red=fail blue=search yellow=plots pink=last click', fill='white')
        return marked

    def detect_grid(self, image, allow_uncertain=False):
        """Locate the visible 4-by-6 board using its own boundary."""
        bx, by = self.board_position(image)
        frame = self.bgr(image)
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        positions = []
        uncertain = []
        for row in range(6):
            for col in range(4):
                x = bx + 90 * (col - row)
                y = by + 42 * (col + row)
                if not (48 <= x < VIRTUAL[0] - 48 and 120 <= y < VIRTUAL[1] - 25):
                    raise FarmStopped('部分地块超出屏幕，无法完整检测，请先复位花园画面。')
                ratios = []
                greens = []
                for dx in (-35, 35):
                    patch = hsv[y+2:y+8, x+dx-4:x+dx+4]
                    h, s, val = cv2.split(patch)
                    ratios.append(float(((h < 28) & (s > 65) & (val > 35) & (val < 210)).mean()))
                    greens.append(float(((h >= 35) & (h <= 95) & (s > 60) & (val > 40)).mean()))
                if min(ratios) >= .65:
                    positions.append((row, col))
                elif min(greens) < .45:
                    # A leaf or sparkle can cover a tiny sampling patch. Require
                    # substantial soil on both sides in a larger independent area.
                    wider = []
                    for dx in (-35, 35):
                        h, s, val = cv2.split(hsv[y-2:y+13, x+dx-8:x+dx+8])
                        wider.append(float(((h < 28) & (s > 65) & (val > 35) & (val < 210)).mean()))
                    if min(wider) >= .40 and max(wider) >= .70:
                        positions.append((row, col))
                    else:
                        # Mature plants may cover the upper edge; the lower
                        # interior of each side still has to show soil.
                        lower = []
                        for dx in (-35, 35):
                            h, s, val = cv2.split(hsv[y+13:y+19, x+dx-8:x+dx+8])
                            lower.append(float(((h < 28) & (s > 65) & (val > 35) & (val < 210)).mean()))
                        if min(lower) >= .80:
                            positions.append((row, col))
                        else:
                            if not allow_uncertain:
                                raise FarmStopped(f'地块 ({row+1},{col+1}) 被遮挡或识别不清，请检查画面。')
                            uncertain.append((row, col))
        if not positions and not (allow_uncertain and uncertain):
            raise FarmStopped('没有可靠识别到已解锁地块，请检查花园画面。')
        return (positions, uncertain) if allow_uncertain else positions

    @staticmethod
    def bgr(image):
        return cv2.cvtColor(np.asarray(image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)), cv2.COLOR_RGB2BGR)

    def load(self, filename):
        with Image.open(self.assets / filename) as image:
            return cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)

    @staticmethod
    def match(image, template):
        if image.shape[0] < template.shape[0] or image.shape[1] < template.shape[1]:
            return 0.0, (0, 0)
        _, score, _, pos = cv2.minMaxLoc(cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED))
        return score, pos

    def anchor(self, image):
        frame = self.bgr(image)
        score, (x, y) = self.match(frame[600:1550, :], self.sign)
        if score < .80:
            raise FarmStopped(f'无法确认花园地块位置（相似度 {score:.2f}），请返回花园主页。')
        return x + self.sign.shape[1] // 2, y + 600 + self.sign.shape[0] // 2

    def plots(self, image):
        frame = self.bgr(image)
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        if self.grid is not None:
            bx, by = self.board_position(image)
            points = [(bx + 90 * (col-row), by + 42 * (col+row)) for row, col in self.grid]
            if any(not (48 <= x < VIRTUAL[0]-48 and 120 <= y < VIRTUAL[1]-25) for x, y in points):
                raise GardenPositionUnavailable('已识别地块边界，但部分已解锁地块超出屏幕，请复位花园画面。')
        else:
            ax, ay = self.anchor(image)
            points = [(ax + dx, ay + dy) for dx, dy in PLOTS]
        output = []
        for x, y in points:
            patch = hsv[y-18:y+18, x-25:x+25]
            sprout_roi = frame[y-38:y+10, x-24:x+24]
            sprout_score, _ = self.match(sprout_roi, self.white_sprout)
            bud_roi = frame[y-74:y-20, x-24:x+24]
            bud_score, _ = self.match(bud_roi, self.white_bud)
            mature_roi = frame[y-110:y-20, x-42:x+42]
            mature_score, _ = self.match(mature_roi, self.white_mature)
            hue, saturation, value = cv2.split(patch)
            green = float(((hue >= 35) & (hue <= 95) & (saturation > 60) & (value > 40)).mean())
            brown = float(((hue < 28) & (saturation > 65) & (value > 35) & (value < 210)).mean())
            if sprout_score >= .78 or bud_score >= .78 or mature_score >= .82:
                state = 'plant'
            elif green < .12 and brown > .40:
                state = 'empty'
            elif green > .22:
                state = 'plant'
            else:
                state = 'unknown'
            output.append((state, (x, y)))
        # Compare unknowns with both recognized and unknown plants: an animated
        # frame may leave only one plot unresolved after the first pass.
        candidates = []
        for index, (state, (x, y)) in enumerate(output):
            if state == 'empty':
                continue
            roi = frame[y-55:y-8, x-22:x+22]
            if roi.shape[:2] == (47, 44) and float(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).std()) >= 20:
                candidates.append((index, roi))
        for index, roi in candidates:
            if output[index][0] != 'unknown':
                continue
            scores = [self.match(roi, other)[0]
                      for other_index, other in candidates if other_index != index]
            if scores and ((max(scores) >= .88 and sum(score >= .68 for score in scores) >= 3) or
                           (max(scores) >= .79 and sum(score >= .75 for score in scores) >= 3)):
                output[index] = ('plant', output[index][1])
                continue
            # Animation and perspective shift flowers a few pixels within
            # their plots. Match the center against a small local search area
            # on several other non-empty plots, never against empty soil.
            x, y = output[index][1]
            center = frame[y-50:y-13, x-18:x+18]
            if center.shape[:2] != (37, 36) or float(cv2.cvtColor(center, cv2.COLOR_BGR2GRAY).std()) < 20:
                continue
            shifted_scores = []
            for other_index, _ in candidates:
                if other_index == index:
                    continue
                ox, oy = output[other_index][1]
                area = frame[oy-55:oy-8, ox-23:ox+23]
                if area.shape[:2] == (47, 46):
                    shifted_scores.append(self.match(area, center)[0])
            if sum(score >= .88 for score in shifted_scores) >= 3:
                output[index] = ('plant', (x, y))
        return output
    def basket_position(self, image):
        frame = self.bgr(image)
        score, (x, y) = self.match(frame[1600:1820, 180:650], self.basket)
        if score < .80:
            return None
        return (x + 180 + self.basket.shape[1] // 2, y + 1600 + self.basket.shape[0] // 2)

    def harvest_label_score(self, image):
        frame = self.bgr(image)
        score, _ = self.match(frame[700:1500, :], self.harvest_label)
        return score

    def overlay_scores(self, image):
        frame = self.bgr(image)
        basket, _ = self.match(frame[1600:1820, 180:650], self.basket)
        return basket, self.seedbar_score(frame)

    def seedbar_score(self, frame):
        bottom, _ = self.match(frame[1750:1790, 85:145], self.seedbar)
        top, _ = self.match(frame[1620:1650, 80:140], self.seedbar_top)
        # The left corner templates can be covered by a partially visible seed.
        # The long upper border remains fixed while the contents scroll.
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
        contrast = gray[1625, 150:700] - (gray[1621, 150:700] + gray[1629, 150:700]) / 2
        border = float(np.mean(contrast > 20))
        return max(bottom, top, border)

    def seedbar_visible(self, image):
        frame = self.bgr(image)
        return self.seedbar_score(frame) >= .72

    def seed_position(self, image, template):
        frame = self.bgr(image)
        roi = frame[1620:1750, 80:790]
        score, (x, y) = self.match(roi, template)
        # Adjacent white and pink flowers can exceed .90 similarity. Require
        # a stronger match rather than selecting a visually similar wrong crop.
        if score < .95:
            return None
        return x + 80 + template.shape[1] // 2, y + 1620 + template.shape[0] // 2

    def visibly_inconsistent_plants(self, image, plots):
        """Detect clearly different plants; this is a safeguard, not a crop classifier."""
        frame = self.bgr(image)
        patches = [(index, frame[y-36:y+4, x-18:x+18])
                   for index, (state, (x, y)) in enumerate(plots) if state == 'plant']
        if len(patches) < 3:
            return []
        inconsistent = []
        for index, current in patches:
            scores = [self.match(current, other)[0] for other_index, other in patches if other_index != index]
            if scores and max(scores) < .25:
                inconsistent.append(index + 1)
        return inconsistent

class FarmRunner:
    def __init__(self, device, assets, data, crop_name, minutes, seed_template, stop, log,
                 click_interval=BATCH_CLICK_INTERVAL, auto_open=False, device_batch=False,
                 friend_harvest=False, overlay_when_star_closed=False,
                 friend_interval_ms=100, settings_provider=None):
        self.device = device
        self.vision = FarmVision(assets)
        self.data = Path(data)
        self.crop_name = crop_name
        self.minutes = minutes
        with Image.open(seed_template) as image:
            self.seed_template = cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)
        self.stop = stop
        self.log = log
        if not .05 <= click_interval <= 3:
            raise ValueError('点击间隔必须在 0.05 至 3 秒之间。')
        self.click_interval = click_interval
        self.device_batch = device_batch
        self.auto_open = auto_open
        self.overlay_when_star_closed = overlay_when_star_closed
        self.friend_harvest = friend_harvest
        if not 50 <= friend_interval_ms <= 3000:
            raise ValueError('好友采集点击间隔必须为 50 至 3000 毫秒。')
        self.friend_interval_ms = friend_interval_ms
        self.settings_provider = settings_provider
        self.last_image = None
        self.retry_soon = False
        self.observed_maturity_at = None
        self.pending_phase = None
        self.phase = 'idle'
        self.last_click = None

    def reset_garden(self, image):
        frame = self.vision.bgr(image)
        score, (x, y) = self.vision.match(frame, self.vision.go_space)
        if score < .88:
            basket, bar = self.vision.overlay_scores(image)
            sign, _ = self.vision.match(frame, self.vision.sign)
            if basket >= .90 and bar < .72 and sign >= .90 and not self.is_reward_popup(image):
                self.log('收获篮仍然打开，先关闭面板，再检查复位入口。')
                self.click((790, 500))
                self.wait(1)
                image = self.screenshot()
                basket_after, bar_after = self.vision.overlay_scores(image)
                if basket_after >= .80 or bar_after >= .72:
                    raise FarmStopped('无法确认收获篮已关闭，请检查手机；不会重复点击篮子。')
                frame = self.vision.bgr(image)
                score, (x, y) = self.vision.match(frame, self.vision.go_space)
        if score < .88:
            raise FarmStopped(f'未找到“前往星空”入口（相似度 {score:.2f}），请手动回到花园并复位。')
        self.phase = 'go_space'
        self.log(f'花园位置需要复位，正在前往星空；入口相似度 {score:.3f}。')
        self.click((x + self.vision.go_space.shape[1] // 2, y + self.vision.go_space.shape[0] // 2))
        deadline = time.monotonic() + 15
        for attempt in range(10):
            image = self.screenshot()
            frame = self.vision.bgr(image)
            score, (x, y) = self.vision.match(frame, self.vision.return_garden)
            self.log(f'等待星空页面（{attempt+1}/10）：返回入口 {score:.3f}/0.880。')
            if score >= .88:
                self.phase = 'return_garden'
                self.click((x + self.vision.return_garden.shape[1] // 2, y + self.vision.return_garden.shape[0] // 2))
                deadline = time.monotonic() + 15
                last_error = ''
                visible_failures = 0
                for check in range(10):
                    image = self.screenshot()
                    try:
                        self.vision.board_position(image)
                        self.vision.anchor(image)
                    except FarmStopped as exc:
                        last_error = str(exc)
                        frame = self.vision.bgr(image)
                        sign = self.vision.match(frame[600:1550, :], self.vision.sign)[0]
                        go = self.vision.match(frame, self.vision.go_space)[0]
                        self.log(f'返回花园检查（{check+1}/10）：{exc}；路牌 {sign:.3f}/0.800，前往星空 {go:.3f}/0.880。')
                        visible_failures = visible_failures + 1 if sign >= .90 and go >= .88 else 0
                        if visible_failures >= 2:
                            raise GardenPositionUnavailable(f'已看到花园路牌和入口，但定位仍失败：{last_error}；停止重复等待，请检查地块边界遮挡或画面偏移。') from exc
                        if time.monotonic() >= deadline or check == 9:
                            break
                        self.log('等待页面切换或动画变化，0.3 秒后复查。')
                        self.wait(.3)
                        continue
                    self.log('已返回花园并确认画面。')
                    self.phase = 'garden_ready'
                    return image
                raise FarmStopped(f'返回后未能确认花园画面：{last_error}；请检查手机。')
            if time.monotonic() >= deadline or attempt == 9:
                break
            self.log('等待页面切换，0.3 秒后复查。')
            self.wait(.3)
        raise FarmStopped(f'未能确认星空页面的“回到花园”按钮（相似度 {score:.3f}/0.880），请检查手机。')

    def detect_daily_grid(self, image, force=False):
        path = self.data / 'farm_grid.json'
        today = date.today().isoformat()
        device_id = getattr(self.device, 'device', None)
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            saved = {}
        old = saved.get('plots') if saved.get('date') == today and saved.get('device') == device_id else None
        try:
            detected = self.vision.detect_grid(image)
        except GardenPositionUnavailable:
            image = self.reset_garden(image)
            detected = self.vision.detect_grid(image)
        except FarmStopped:
            # Resolve moving leaves and sparkles using independent frames. A
            # position must be visible at least once and may never conflict.
            self.log('地块边缘被遮挡，等待动画变化后复查。')
            evidence = {}
            for attempt in range(4):
                positions, uncertain = self.vision.detect_grid(image, allow_uncertain=True)
                positions, uncertain = set(positions), set(uncertain)
                for row in range(6):
                    for col in range(4):
                        point = (row, col)
                        if point not in uncertain:
                            evidence.setdefault(point, set()).add(point in positions)
                if all(len(evidence.get((row, col), ())) == 1
                       for row in range(6) for col in range(4)):
                    break
                if attempt < 3:
                    self.wait(1)
                    image = self.screenshot()
            if any(len(evidence.get((row, col), ())) != 1
                   for row in range(6) for col in range(4)):
                raise FarmStopped('多帧复查后地块仍被遮挡或识别结果不一致，请检查画面。')
            detected = [(row, col) for row in range(6) for col in range(4)
                        if True in evidence[(row, col)]]
            if not detected:
                raise FarmStopped('没有可靠识别到已解锁地块，请检查花园画面。')
        current = [list(p) for p in detected]
        if old is not None and old != current and not force:
            raise FarmStopped('当前地块与今日检测结果不一致；请确认地块变化后点击“重新检测地块”。')
        if force or old is None:
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps({'date': today, 'device': device_id, 'plots': current}, ensure_ascii=False), encoding='utf-8')
            temp.replace(path)
            self.log(f'已检测并保存 {len(current)} 块已解锁地块。')
        self.vision.grid = detected
        if force or old is None:
            marked = image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)
            draw = ImageDraw.Draw(marked)
            for number, (_, (x, y)) in enumerate(self.vision.plots(image), 1):
                draw.rectangle((x-20, y-20, x+20, y+20), outline='red', width=3)
                draw.text((x-12, y-15), str(number), fill='white', stroke_width=1, stroke_fill='black')
            marked_path = self.data / 'farm_grid_detected.png'
            marked.save(marked_path)
            self.log(f'地块编号图：{marked_path}')
        return image

    def wait(self, seconds):
        if seconds >= 1:
            self.log(f'等待 {seconds:g} 秒（界面动画或操作间隔）。')
        if self.stop.wait(seconds):
            raise FarmStopped('已暂停。')

    def screenshot(self):
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        started = time.monotonic()
        self.last_image = self.device.screenshot('farm_current')
        elapsed = time.monotonic() - started
        if elapsed >= 1:
            self.log(f'手机截图获取完成，耗时 {elapsed:.1f} 秒。')
        return self.last_image

    def diagnostic(self, reason):
        if self.last_image is not None:
            try:
                basket, bar = self.vision.overlay_scores(self.last_image)
                path = save_diagnostic(self.last_image, self.data)
                self.log(f'诊断原图：{path}；篮子相似度 {basket:.3f}，作物栏相似度 {bar:.3f}；原因：{reason}')
                details = self.vision.recognition_details(self.last_image)
                marked = self.vision.diagnostic_image(self.last_image, details, self.last_click, self.phase)
                marked_path = path.with_name(path.stem + '_marked.jpg')
                marked.save(marked_path, 'JPEG', quality=95)
                report = dict(reason=str(reason), phase=self.phase, virtual_size=list(VIRTUAL),
                              original_size=list(self.last_image.size), last_click=self.last_click,
                              seedbar_score=float(bar), matches=details)
                path.with_suffix('.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                scores = '，'.join(f"{d['name']} {d['score']:.3f}/{d['threshold']:.2f}" for d in details)
                self.log(f'诊断标注图：{marked_path}；{scores}。蓝框=搜索范围，绿框=通过，红框=未通过的最佳候选，黄框=地块，粉色十字=最近点击。')
            except Exception as exc:
                self.log(f'保存诊断截图失败：{exc}')

    def close_overlay(self, image, force=False):
        # The sign must be visible before clicking the calibrated empty sky.
        self.vision.anchor(image)
        basket, bar = self.vision.overlay_scores(image)
        if not force and basket < .80 and bar < .72:
            return image
        self.log(f'检查界面：篮子相似度 {basket:.3f}，作物栏相似度 {bar:.3f}；尝试关闭残留面板。')
        self.click((790, 500))
        self.wait(1.0)
        image = self.screenshot()
        self.vision.anchor(image)
        basket, bar = self.vision.overlay_scores(image)
        if basket >= .80 or bar >= .72:
            raise FarmStopped(f'无法确认面板已关闭（篮子 {basket:.3f}，作物栏 {bar:.3f}），请检查手机。')
        self.log('已确认回到花园操作画面。')
        return image

    def prepare_garden(self):
        self.phase = 'prepare_garden'
        self.log('正在获取手机截图并检查花园位置。')
        if self.auto_open and self.overlay_when_star_closed:
            try:
                state = self.device.set_overlay_visibility(False)
                self.log(f'星空打开前悬浮窗：{state}；准备检查并打开鸿蒙星空。')
            except Exception as exc:
                self.log(f'悬浮窗临时隐藏未确认：{exc}；继续检查鸿蒙星空。')
        image = self.screenshot()
        if self.auto_open:
            try:
                foreground = self.device.foreground_bundles()
            except Exception as exc:
                raise FarmStopped(f'无法确认前台应用：{exc}') from exc
            if STAR_BUNDLE not in foreground:
                self.log('鸿蒙星空不在前台，尝试打开其元服务。')
                try: self.device.start_star_service()
                except Exception as exc: self.log(f'直接启动未成功，将检查桌面卡片：{exc}')
            else:
                self.log('已检测到鸿蒙星空在前台。')
            deadline = time.monotonic() + 40
            card_attempted = False
            while time.monotonic() < deadline:
                handling_card = False
                try:
                    current = self.device.foreground_bundles()
                    if STAR_BUNDLE in current:
                        try:
                            self.vision.board_position(image)
                        except FarmStopped as exc:
                            self.log(f'花园定位检查：{exc}')
                            if self.vision.match(self.vision.bgr(image), self.vision.go_space)[0] >= .88:
                                image = self.reset_garden(image)
                        try:
                            self.vision.anchor(image)
                        except FarmStopped:
                            if self.is_reward_popup(image):
                                raise FarmStopped('检测到“图鉴等级奖励”弹窗，请手动关闭并检查地块后再继续。')
                        else:
                            break
                    if 'com.ohos.sceneboard.desktop' in current and not card_attempted:
                        card_attempted = True
                        handling_card = True
                        card = self.device.desktop_star_card()
                        if not card:
                            self.log('当前桌面未见星空卡片，尝试返回桌面首页。')
                            self.device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Home')
                            self.wait(1)
                            card = self.device.desktop_star_card()
                        if card and 'com.ohos.sceneboard.desktop' in self.device.foreground_bundles():
                            self.log('已确认桌面上的鸿蒙星空卡片，尝试打开。')
                            self.device.click(*card)
                        elif not card:
                            raise FarmStopped('桌面未找到鸿蒙星空卡片，请放置到桌面首页或手动打开。')
                except FarmStopped:
                    raise
                except Exception as exc:
                    if handling_card:
                        raise FarmStopped(f'检查或打开桌面星空卡片失败：{exc}') from exc
                    self.log(f'前台应用检查暂未成功：{exc}')
                self.log('等待鸿蒙星空进入花园，2 秒后重新获取截图与前台应用。')
                self.wait(2)
                image = self.screenshot()
            else:
                raise FarmStopped('已尝试打开星空，但未确认花园页面；请检查锁屏、登录或手机界面。')
        else:
            try:
                self.vision.board_position(image)
            except FarmStopped as exc:
                self.log(f'花园定位检查：{exc}')
                if self.vision.match(self.vision.bgr(image), self.vision.go_space)[0] >= .88:
                    image = self.reset_garden(image)
            try: self.vision.anchor(image)
            except FarmStopped as exc:
                if self.is_reward_popup(image):
                    raise FarmStopped('检测到“图鉴等级奖励”弹窗，请手动关闭并检查地块后再继续。') from exc
                raise FarmStopped('当前不是可识别的花园画面；请打开鸿蒙星空，或启用自动打开。') from exc
        return self.close_overlay(image)

    def click(self, pos):
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        x, y = pos
        self.last_click = (x, y)
        if self.phase in ('go_space', 'return_garden'):
            self.log(f'复位点击：{self.phase}，识别坐标 ({x}, {y})，手机坐标 ({round(x * 1260 / VIRTUAL[0])}, {round(y * 2844 / VIRTUAL[1])})。')
        self.device.click(round(x * 1260 / VIRTUAL[0]), round(y * 2844 / VIRTUAL[1]))

    def live_setting(self, key, default):
        return self.settings_provider().get(key, default) if self.settings_provider else default

    def click_batch(self, pos, count, on_attempt=None):
        """Pace click start times; account for time spent in the HDC command."""
        if self.live_setting('device_batch', self.device_batch):
            for offset in range(0, count, MAX_DEVICE_BATCH):
                if offset:
                    image = self.screenshot()
                    basket = self.vision.basket_position(image)
                    seed = self.vision.seed_position(image, self.seed_template) if self.vision.seedbar_visible(image) else None
                    target = basket or seed
                    if target is None or abs(target[0]-pos[0]) > 12 or abs(target[1]-pos[1]) > 12:
                        raise FarmStopped('批量点击中界面或目标发生变化，请检查手机。')
                self.click_batch_on_device(pos, min(MAX_DEVICE_BATCH, count-offset), on_attempt)
            return
        durations = []; starts = []
        try:
            for index in range(count):
                if self.stop.is_set(): raise FarmStopped('已暂停。')
                started = time.monotonic(); starts.append(started)
                try:
                    self.click(pos)
                finally:
                    durations.append(time.monotonic() - started)
                    if on_attempt:
                        on_attempt()
                if index + 1 < count:
                    interval = self.live_setting('click_interval_ms', self.click_interval * 1000) / 1000
                    self.wait(max(0, interval - (time.monotonic() - started)))
        finally:
            if durations:
                average = statistics.mean(durations)*1000
                actual = statistics.mean(b-a for a,b in zip(starts, starts[1:]))*1000 if len(starts)>1 else 0
                self.log(f'点击测速：已尝试 {len(durations)}/{count} 次，平均命令耗时 {average:.0f} 毫秒，平均起始间隔 {actual:.0f} 毫秒。')

    def click_batch_on_device(self, pos, count, on_attempt=None, interval_ms=None):
        """Send one bounded uinput sequence; never replay if its outcome is uncertain."""
        if self.stop.is_set(): raise FarmStopped('已暂停。')
        if not 1 <= count <= MAX_DEVICE_BATCH:
            raise FarmStopped(f'单次设备端批量点击数量必须在 1 至 {MAX_DEVICE_BATCH} 之间。')
        x = round(pos[0] * 1260 / VIRTUAL[0]); y = round(pos[1] * 2844 / VIRTUAL[1])
        if not (0 <= x < 1260 and 0 <= y < 2844):
            raise FarmStopped('批量点击坐标超出屏幕。')
        interval_ms = round(self.live_setting('click_interval_ms', self.click_interval * 1000)) if interval_ms is None else interval_ms
        if not 50 <= interval_ms <= 3000:
            raise FarmStopped('批量点击间隔必须为 50 至 3000 毫秒。')
        down_ms = 40
        args = ['shell', 'uinput', '-T']
        for index in range(count):
            args += ['-d', str(x), str(y), '-i', str(down_ms), '-u', str(x), str(y)]
            if index + 1 < count:
                args += ['-i', str(max(1, interval_ms - down_ms))]
        self.log(f'设备端批量点击：1 条 HDC 请求、{count} 次触摸，目标间隔 {interval_ms} 毫秒；暂停在本组完成后生效。')
        started = time.monotonic()
        if on_attempt: on_attempt()
        try:
            output = self.device.command(*args, timeout=15 + count * (interval_ms / 1000 + 1))
            events = re.findall(r'(?mi)^[ \t]*touch (down|up)[ \t]+(\d+)[ \t]+(\d+)[ \t\r]*$', output)
            expected = [(action, str(x), str(y)) for _ in range(count) for action in ('down', 'up')]
            downs = sum(action == 'down' for action, _, _ in events)
            ups = sum(action == 'up' for action, _, _ in events)
            if events != expected:
                raise RuntimeError(f'手机端返回按下/抬起 {downs}/{ups} 次，次数、顺序或坐标与预期不一致。')
        except Exception as exc:
            raise FarmStopped(f'批量点击结果不确定，未自动重试，请检查手机：{exc}') from exc
        finally:
            if on_attempt: on_attempt()
        self.log(f'设备端批量命令已返回：按下/抬起 {downs}/{ups}，总耗时 {(time.monotonic()-started)*1000:.0f} 毫秒；仍需检查画面。')
        if self.stop.is_set():
            try: self.last_image = self.device.screenshot('farm_pause_after_batch')
            except Exception: pass
            raise FarmStopped('已暂停；当前一组已经发送，请检查画面后再继续。')

    def popup_text(self, image):
        normalized = image.resize(VIRTUAL, Image.Resampling.LANCZOS)
        region = normalized.crop((80, 800, 790, 1250)).resize((1420, 900))
        return self.device.recognize(region, 'farm_popup', 'chi_sim+eng', '11')

    def popup_countdown_text(self, image):
        normalized = image.resize(VIRTUAL, Image.Resampling.LANCZOS)
        region = normalized.crop((80, 800, 790, 1250)).resize((1420, 900))
        frame = cv2.cvtColor(np.asarray(region.convert('RGB')), cv2.COLOR_RGB2BGR)
        score, (x, y) = self.vision.match(frame, self.vision.countdown_clock)
        if score >= .80:
            # The clock sits immediately before the timer in the moving popup.
            # Include only the digits, excluding the clock and shovel icons.
            left, top = x + 48, max(0, y - 12)
            right, bottom = min(region.width, x + 250), min(region.height, y + 55)
            if right - left >= 180 and bottom - top >= 55:
                try:
                    text = self.device.recognize(region.crop((left, top, right, bottom)),
                                                 'farm_countdown_digits', 'eng', '7')
                    if parse_crop_countdown(text, self.crop_name, self.minutes) is not None:
                        return text
                except Exception:
                    pass  # Keep the existing wider OCR as a fallback.
        return self.device.recognize(region, 'farm_countdown', 'chi_sim+eng', '6')

    def is_reward_popup(self, image):
        try:
            title = image.convert('RGB').crop((370, 450, 890, 570)).resize((1040, 240))
            text = self.device.recognize(title, 'farm_modal_title', 'chi_sim+eng', '11')
            return '图鉴' in text and '奖励' in text
        except Exception:
            return False

    def plots(self, image):
        try:
            return self.vision.plots(image)
        except FarmStopped as original:
            if self.is_reward_popup(image):
                raise FarmStopped('检测到“图鉴等级奖励”弹窗，批量操作可能已部分执行；请手动关闭弹窗并检查地块后再继续。') from original
            raise

    def batch_plot_reader(self, phase):
        """Allow at most one reset while checking an already-sent batch."""
        reset_attempted = False
        def read(current):
            nonlocal reset_attempted
            try:
                return current, self.plots(current)
            except GardenPositionUnavailable:
                if reset_attempted:
                    raise
                reset_attempted = True
                self.log(f'{phase}后无法定位花园，尝试复位画面并重新核对地块；不会重复{phase}。')
                current = self.reset_garden(current)
                if self.vision.detect_grid(current) != self.vision.grid:
                    raise FarmStopped(f'{phase}后复位时地块与本轮记录不一致；{phase}结果不确定，请检查手机。')
                return current, self.plots(current)
        return read

    def crop_position(self, image):
        # Search the current page first, then both directions. Never guess an icon.
        for direction in (0, *([-1] * 8), *([1] * 16)):
            if direction:
                if not self.vision.seedbar_visible(image):
                    raise FarmStopped('作物栏已关闭，停止查找。')
                # Keep substantial overlap so an icon clipped at an edge can
                # become fully visible on a subsequent frame.
                x1, x2 = (550, 350) if direction < 0 else (350, 550)
                self.device.command('shell', 'uitest', 'uiInput', 'swipe',
                                    str(round(x1*1260/852)), str(round(1710*2844/1920)),
                                    str(round(x2*1260/852)), str(round(1710*2844/1920)), '600')
                self.wait(.7)
                image = self.screenshot()
            if not self.vision.seedbar_visible(image):
                raise FarmStopped('未识别到作物选择栏。')
            pos = self.vision.seed_position(image, self.seed_template)
            if pos:
                return pos, image
        raise FarmStopped(f'未找到预选作物“{self.crop_name}”，请检查作物栏和种子数量。')

    def run_cycle(self):
        self.retry_soon = False
        self.observed_maturity_at = None
        image = self.prepare_garden()
        image = self.detect_daily_grid(image)
        plots = self.plots(image)
        pending_path = self.data / 'farm_pending.json'
        if pending_path.exists():
            try:
                pending = json.loads(pending_path.read_text(encoding='utf-8'))
                phase = pending['phase']
                if phase not in ('收获', '播种') or pending.get('crop') != self.crop_name:
                    raise ValueError('阶段或作物不匹配')
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise FarmStopped(f'上次批量操作记录无法确认：{exc}，请检查手机。') from exc
            expected = 'empty' if phase == '收获' else 'plant'
            if not plots or any(state != expected for state, _ in plots):
                raise FarmStopped(f'上次{phase}结果仍不确定；不会重复点击，请检查手机。')
            self.log(f'已根据当前地块确认上次{phase}结果，不重复发送点击。')
            if phase == '播种': self.record_planting(confirmed=False)
            self.clear_pending()
        unknown = [str(index + 1) for index, (state, _) in enumerate(plots) if state == 'unknown']
        if unknown:
            self.log(f'地块 {"、".join(unknown)} 状态不明确，等待画面稳定后复查。')
            self.wait(2)
            image = self.screenshot()
            plots = self.plots(image)
            unknown = [str(index + 1) for index, (state, _) in enumerate(plots) if state == 'unknown']
        if unknown:
            raise FarmStopped(f'地块 {"、".join(unknown)} 的状态无法判断，请保持花园页面无遮挡。')
        inconsistent = self.vision.visibly_inconsistent_plants(image, plots)
        if inconsistent:
            raise FarmStopped('检测到地块作物外观明显不一致，可能混种或生长阶段不同；请先人工确认后再开始。')
        harvested = planted = 0
        plants = [(i, xy) for i, (state, xy) in enumerate(plots) if state == 'plant']
        initial_empty = sum(state == 'empty' for state, _ in plots)
        self.log(f'地块检查：已种植 {len(plants)} 块，空地 {initial_empty} 块。')
        if plants and initial_empty:
            self.log('检测到已种植地块和空地并存，等待画面稳定后再次检查。')
            self.wait(2)
            image = self.screenshot()
            plots = self.plots(image)
            unknown = [str(i + 1) for i, (state, _) in enumerate(plots) if state == 'unknown']
            if unknown:
                raise FarmStopped(f'复查时地块 {"、".join(unknown)} 的状态无法判断。')
            plants = [(i, xy) for i, (state, xy) in enumerate(plots) if state == 'plant']
            initial_empty = sum(state == 'empty' for state, _ in plots)
            self.log(f'地块复查：已种植 {len(plants)} 块，空地 {initial_empty} 块。')
            if plants and initial_empty:
                raise FarmStopped('地块状态不一致：仍有作物且存在空地；为避免误判数量，请先核对手机画面。')
            if self.vision.visibly_inconsistent_plants(image, plots):
                raise FarmStopped('地块复查时作物外观明显不一致，请先人工确认。')
        if plants:
            index, (x, y) = random.choice(plants)
            # The user grows a single batch: check maturity once and harvest the
            # batch by consecutive basket clicks, then verify the final state.
            self.click((x, y - 50))
            self.wait(.8)
            selected = self.screenshot()
            selected_at = time.time()
            if self.vision.seedbar_visible(selected):
                raise FarmStopped('选中作物时意外打开了种子栏，已暂停。')
            basket = self.vision.basket_position(selected)
            label_score = self.vision.harvest_label_score(selected)
            visual_confirmed = basket is not None
            text = self.popup_text(selected)
            observed = parse_crop_countdown(text, self.crop_name, self.minutes)
            if observed is None and not visual_confirmed:
                try:
                    countdown_text = self.popup_countdown_text(selected)
                    observed = parse_crop_countdown(countdown_text, self.crop_name, self.minutes,
                                                    allow_growth_label=True)
                    if observed is None:
                        countdown_log = ' '.join(countdown_text.split())[:120] or '未识别'
                        self.log(f'倒计时未采用：补充识别文字={countdown_log}；需要唯一且格式有效的时间。将使用已有记录或定期复查。')
                except Exception as exc:
                    self.log(f'倒计时补充识别失败，将使用已有记录或定期复查：{exc}')
            if observed is not None:
                self.observed_maturity_at = selected_at + observed + 2
                self.log(f'已识别游戏剩余成熟时间 {observed} 秒，预计再加 2 秒后检查。')
            text_log = " ".join(text.split())[:120] or '未识别'
            self.log(f'成熟检查：文字={text_log}；可收获标记相似度={label_score:.3f}；篮子={"存在" if basket else "未识别"}。')
            if observed is None and basket is not None:
                self.log(f'已确认本批可收获，连续点击篮子 {len(plants)} 次。')
                self.mark_pending('收获')
                self.click_batch(basket, len(plants))
                read_harvest_plots = self.batch_plot_reader('收获')
                image = self.screenshot()
                image, after_plots = read_harvest_plots(image)
                empty_after = sum(state == 'empty' for state, _ in after_plots)
                if any(state == 'unknown' for state, _ in after_plots) or empty_after < initial_empty + len(plants):
                    self.wait(1.5)
                    image = self.screenshot()
                    image, after_plots = read_harvest_plots(image)
                    empty_after = sum(state == 'empty' for state, _ in after_plots)
                if any(state == 'unknown' for state, _ in after_plots) or empty_after < initial_empty + len(plants):
                    raise FarmStopped(f'批量收获后确认空地 {empty_after} 块，预期 {initial_empty + len(plants)} 块，请检查手机。')
                harvested = len(plants)
                self.clear_pending()
                self.log(f'已确认本批收获 {harvested} 株。')
            else:
                self.retry_soon = False
                self.log('未确认本批成熟，本轮不收获。')
                image = self.close_overlay(selected, force=True)
        else:
            image = self.screenshot()
        plots = self.plots(image)
        if any(state == 'unknown' for state, _ in plots):
            raise FarmStopped('收获后存在无法判断的地块，已暂停。')
        empty = [i for i, (state, _) in enumerate(plots) if state == 'empty']
        if empty:
            # Any empty plot opens the common seed bar; each seed click plants one.
            index = random.choice(empty)
            self.click(plots[index][1])
            self.wait(.8)
            image = self.screenshot()
            if not self.vision.seedbar_visible(image):
                if self.vision.basket_position(image):
                    raise FarmStopped('点选预计空地后出现收获篮，该地块可能已有成熟作物；已暂停，请检查手机。')
                raise FarmStopped('点击空地后未找到作物栏，请检查手机。')
            position, image = self.crop_position(image)
            if not self.vision.seedbar_visible(image) or self.vision.seed_position(image, self.seed_template) is None:
                raise FarmStopped('作物栏或选定作物无法确认，已暂停。')
            self.log(f'已确认作物，连续点击播种 {len(empty)} 次：{self.crop_name}。')
            self.mark_pending('播种')
            # Record attempts even if paused or a connection error occurs mid-batch.
            self.click_batch(position, len(empty), lambda: self.record_planting(confirmed=False))
            read_plant_plots = self.batch_plot_reader('播种')
            image = self.screenshot()
            image, after_plots = read_plant_plots(image)
            count_after = sum(state == 'empty' for state, _ in after_plots)
            if any(state == 'unknown' for state, _ in after_plots) or count_after:
                self.wait(1.5)
                image = self.screenshot()
                image, after_plots = read_plant_plots(image)
                count_after = sum(state == 'empty' for state, _ in after_plots)
            if any(state == 'unknown' for state, _ in after_plots) or count_after:
                raise FarmStopped(f'批量播种后仍有 {count_after} 块空地或地块状态不明，请检查手机。')
            planted = len(empty)
            self.record_planting(confirmed=True)
            self.clear_pending()
            self.log(f'已确认本批播种 {planted} 块：{self.crop_name}。')
        self.log(f'本轮结束：收获 {harvested} 株，播种 {planted} 块。')
        return harvested, planted

    def record_planting(self, confirmed):
        state = {'crop': self.crop_name, 'maturity_minutes': self.minutes,
                 'last_attempt_at': time.time(), 'confirmed': confirmed}
        temp = self.data / 'farm_state.tmp'
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(self.data / 'farm_state.json')

    def mark_pending(self, phase):
        path = self.data / 'farm_pending.json'
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps({'phase': phase, 'crop': self.crop_name}, ensure_ascii=False), encoding='utf-8')
        temp.replace(path)
        self.pending_phase = phase

    def clear_pending(self):
        (self.data / 'farm_pending.json').unlink(missing_ok=True)
        self.pending_phase = None

    def run(self):
        expected = getattr(self.device, 'device', None)
        first = True
        while not self.stop.is_set():
            try:
                if not first and expected and hasattr(self.device, 'reconnect_expected'):
                    self.device.reconnect_expected(expected)
                    self.log('已确认手机连接。')
                first = False
                _, planted = self.run_cycle()
                seconds = 2 if self.retry_soon else runner_next_check_seconds(self, planted)
                deadline = time.monotonic() + seconds
                self.log(f'等待 {seconds:g} 秒后再次检查；可随时暂停。')
                if self.friend_harvest and not self.retry_soon:
                    from friend_harvest import FriendHarvester
                    FriendHarvester(self).run(deadline)
                self.wait(max(0, deadline - time.monotonic()))
            except FarmStopped as exc:
                if not self.stop.is_set(): self.diagnostic(str(exc))
                raise
            except Exception as exc:
                self.diagnostic(str(exc))
                raise
