"""Screenshot-driven garden automation in reference coordinates."""
import json
import re
import statistics
import time
from datetime import date
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw
from diagnostics import save_diagnostic
from page_positions import REFERENCE_SIZE, around, locate_template, map_point

VIRTUAL = (852, 1920)
STAR_BUNDLE = 'com.atomicservice.6917586830203553346'
BATCH_CLICK_INTERVAL = .6
MAX_DEVICE_BATCH = 24  # Maximum number of plots in the calibrated 4×6 garden.
COUNTDOWN_ROI = (80, 800, 790, 1700)

class FarmStopped(Exception):
    pass

class FarmForegroundUnavailable(FarmStopped):
    """The current foreground could not be verified before garden actions."""


class FarmDeviceLocked(FarmStopped):
    """Launching the garden requires the user to unlock the phone."""

    def __init__(self, code=None):
        detail = f'（{code}）' if code is not None else ''
        super().__init__(f'手机处于锁屏状态{detail}。请手动解锁手机。')


class FarmNeedsReview(FarmStopped):
    """Stop the current cycle until a fresh check can confirm the game state."""
    pass

class PlotResponseUnconfirmed(FarmNeedsReview):
    """The selected plot did not give a clear response on repeated captures."""

class GardenPositionUnavailable(FarmStopped):
    """The plot grid cannot be located reliably in the current screenshot."""
    pass

def next_check_seconds(data, crop, minutes, planted, now=None):
    """Use a verified planting time when available; otherwise check periodically."""
    total = float(minutes) * 60
    if planted:
        return total + 2
    now = time.time() if now is None else now
    maturity = confirmed_planting_maturity(data, crop, minutes, now)
    if maturity is not None:
        return maturity - now
    return min(300, max(30, total / 10))


def confirmed_planting_maturity(data, crop, minutes, now):
    try:
        state = json.loads((Path(data) / 'farm_state.json').read_text(encoding='utf-8'))
        started = float(state['last_attempt_at'])
        if (state.get('confirmed') is True and state.get('crop') == crop and
            float(state.get('maturity_minutes')) == float(minutes) and started <= now):
            maturity = started + float(minutes) * 60
            if maturity > now:
                return maturity + 2
    except (OSError, ValueError, TypeError, KeyError):
        pass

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
    if observed is not None:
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
    def __init__(self, assets, positions=None):
        self.positions = positions
        self.assets = Path(assets)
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
            visible = np.asarray(mask.convert('L')) > 0
        # Keep the narrow strip following the rim. The far lawn and the
        # inner tile change when the last row is unlocked or decorated.
        rim_start = visible.argmax(axis=0)
        row_from_rim = np.arange(visible.shape[0])[:, None] - rim_start
        self.ground_edge_mask = (visible & (7 <= row_from_rim) & (row_from_rim <= 34)).astype(np.uint8)
        self.go_space = self.load('go_space.png')
        self.return_garden = self.load('return_garden.png')
        self.grid = None

    def ground_match(self, frame, force=False):
        template = cv2.cvtColor(self.ground_edge, cv2.COLOR_BGR2GRAY)
        height, width = template.shape
        regions = [(0, 900, VIRTUAL[0], 1700)]
        if self.positions is not None:
            cached = None if force else self.positions.box('ground_edge')
            if cached:
                regions.insert(0, around(cached, 110, VIRTUAL))
            regions.append((0, 730, VIRTUAL[0], 1820))
        best = (-1., (0, 0))
        for left, top, right, bottom in regions:
            if right - left < width or bottom - top < height:
                continue
            area = cv2.cvtColor(frame[top:bottom, left:right], cv2.COLOR_BGR2GRAY)
            result = cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED,
                                       mask=self.ground_edge_mask)
            result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
            _, score, _, (x, y) = cv2.minMaxLoc(result)
            hit = score, (x + left, y + top - 900)
            best = max(best, hit)
            if score >= .90:
                return hit
        return best

    def board_position(self, image, force=False):
        """Locate row 0/column 0 from the board's lower outer edge."""
        frame = self.bgr(image)
        score, (x, y) = self.ground_match(frame, force=True) if force else self.ground_match(frame)
        if score < .90:
            raise GardenPositionUnavailable(f'无法可靠定位地块边界（相似度 {score:.3f}/0.900），边界可能被遮挡或超出屏幕。')
        if self.positions is not None:
            height, width = self.ground_edge.shape[:2]
            self.positions.save(replace=force, ground_edge=(x, y+900, x+width, y+900+height))
        return x + 240, y + 900 - 358

    def recognition_details(self, image):
        """Use the exact search regions/thresholds used by the recognizers."""
        frame = self.bgr(image)
        details = []
        score, (x, y) = self.ground_match(frame)
        details.append(dict(name='ground_edge', score=float(score), threshold=.90,
                            accepted=bool(score >= .90), roi=[0, 900, 852, 1700],
                            box=[x, y+900, x+self.ground_edge.shape[1], y+900+self.ground_edge.shape[0]]))
        specs = [('go_space', self.go_space, (0, 0, 852, 1920), .88),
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
        _, score, (x, y) = self.locate_countdown(frame)
        left, top, _, _ = COUNTDOWN_ROI
        height, width = self.countdown_clock.shape[:2]
        details.append(dict(name='countdown', score=float(score), threshold=.80,
                            accepted=bool(score >= .80), roi=list(COUNTDOWN_ROI),
                            box=[left+x//2, top+y//2, left+(x+width)//2, top+(y+height)//2]))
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
            grid = self.grid if self.grid is not None else self.detect_grid(image)
            points = [(f'r{row+1}c{col+1}', point)
                      for (row, col), point in zip(grid, self.plot_points(image, grid))]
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

    def plot_points(self, image, grid=None):
        grid = self.grid if grid is None else grid
        if not grid:
            raise GardenPositionUnavailable('尚未确认已解锁地块，不能点击。')
        bx, by = self.board_position(image)
        points = [(bx + 90*(col-row), by + 42*(col+row)) for row, col in grid]
        if any(not (48 <= x < VIRTUAL[0]-48 and 120 <= y < VIRTUAL[1]-25) for x, y in points):
            raise GardenPositionUnavailable('部分已解锁地块超出屏幕，请复位花园画面。')
        return points

    def locate_countdown(self, frame):
        left, top, right, bottom = COUNTDOWN_ROI
        region = cv2.resize(frame[top:bottom, left:right], None, fx=2, fy=2)
        score, position = self.match(region, self.countdown_clock)
        return region, score, position

    def countdown_popup_score(self, image):
        return self.locate_countdown(self.bgr(image))[1]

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

    def plots(self, image):
        grid = self.grid if self.grid is not None else self.detect_grid(image)
        return self.classify_plots(self.bgr(image), self.plot_points(image, grid))

    def classify_plots(self, frame, points):
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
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

    def seedbar_anchor(self, frame):
        for name, template, (x, y) in (('seedbar_top', self.seedbar_top, (80, 1620)),
                                        ('seedbar_bottom', self.seedbar, (85, 1750))):
            height, width = template.shape[:2]
            expected = (x, y, x+width, y+height)
            cached = self.positions.box(name)
            for box, padding in ((cached or expected, 25), (expected, 85)):
                hit = locate_template(frame, template, around(box, padding, VIRTUAL), .80)
                if hit:
                    score, found = hit
                    dx, dy = found[0]-x, found[1]-y
                    if -80 <= dx <= 62 and 0 <= 1620+dy < 1750+dy <= VIRTUAL[1]:
                        self.positions.save(**{name: found})
                        return score, (dx, dy)
        return 0., (0, 0)

    def seedbar_offset(self, image):
        if self.positions is None:
            return (0, 0)
        return self.seedbar_anchor(self.bgr(image))[1]

    def seedbar_score(self, frame):
        bottom, _ = self.match(frame[1750:1790, 85:145], self.seedbar)
        top, _ = self.match(frame[1620:1650, 80:140], self.seedbar_top)
        # The left corner templates can be covered by a partially visible seed.
        # The long upper border remains fixed while the contents scroll.
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
        contrast = gray[1625, 150:700] - (gray[1621, 150:700] + gray[1629, 150:700]) / 2
        border = float(np.mean(contrast > 20))
        score = max(bottom, top, border)
        if score < .72 and self.positions is not None:
            score = max(score, self.seedbar_anchor(frame)[0])
        return score

    def seedbar_visible(self, image):
        frame = self.bgr(image)
        return self.seedbar_score(frame) >= .72

    def seed_position(self, image, template):
        frame = self.bgr(image)
        dx, dy = self.seedbar_anchor(frame)[1] if self.positions is not None else (0, 0)
        roi = frame[1620+dy:1750+dy, 80+dx:790+dx]
        score, (x, y) = self.match(roi, template)
        # Adjacent white and pink flowers can exceed .90 similarity. Require
        # a stronger match rather than selecting a visually similar wrong crop.
        if score < .95:
            return None
        return x + 80 + dx + template.shape[1] // 2, y + 1620 + dy + template.shape[0] // 2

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
        self.last_capture_started = None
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
            if basket >= .90 and bar < .72 and not self.is_reward_popup(image):
                self.vision.board_position(image)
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
                    except GardenPositionUnavailable as exc:
                        last_error = str(exc)
                        frame = self.vision.bgr(image)
                        go = self.vision.match(frame, self.vision.go_space)[0]
                        self.log(f'返回花园检查（{check+1}/10）：{exc}；前往星空 {go:.3f}/0.880。')
                        visible_failures = visible_failures + 1 if go >= .88 else 0
                        if visible_failures >= 2:
                            raise GardenPositionUnavailable(f'已返回花园，但地块边界仍无法确认：{last_error}') from exc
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
            for number, (x, y) in enumerate(self.vision.plot_points(image), 1):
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
        self.last_capture_started = started
        self.last_image = self.device.screenshot('farm_current')
        if isinstance(getattr(self.device, 'screen_size', None), tuple) and isinstance(self.vision, FarmVision):
            self.vision.positions = self.device.page_positions('farm')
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
        self.vision.board_position(image)
        basket, bar = self.vision.overlay_scores(image)
        clock = self.vision.countdown_popup_score(image)
        if not force and basket < .80 and bar < .72 and clock < .80:
            return image
        self.log(f'检查界面：篮子 {basket:.3f}，作物栏 {bar:.3f}，倒计时图标 {clock:.3f}；关闭残留面板。')
        self.click((790, 500))
        self.wait(1.0)
        image = self.screenshot()
        self.vision.board_position(image)
        basket, bar = self.vision.overlay_scores(image)
        if basket >= .80 or bar >= .72 or self.vision.countdown_popup_score(image) >= .80:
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
            except FarmDeviceLocked:
                raise
            except Exception as exc:
                raise FarmForegroundUnavailable(f'无法确认前台应用：{exc}') from exc
            if STAR_BUNDLE not in foreground:
                self.log('鸿蒙星空不在前台，尝试打开其元服务。')
                try: self.device.start_star_service()
                except FarmDeviceLocked:
                    raise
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
                                self.vision.board_position(image)
                                break
                            if self.is_reward_popup(image):
                                raise FarmNeedsReview('检测到“图鉴等级奖励”弹窗，暂未确认花园位置。')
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
                    self.vision.board_position(image)
                else:
                    raise FarmStopped('当前不是可定位的花园画面；请打开花园，或启用自动打开。') from exc
        return self.close_overlay(image)

    def phone_point(self, pos, reference=VIRTUAL):
        size = getattr(self.device, 'screen_size', None)
        return map_point(pos, reference, size if isinstance(size, tuple) else REFERENCE_SIZE)

    def swipe(self, start, end, speed, reference=VIRTUAL):
        points = (*self.phone_point(start, reference), *self.phone_point(end, reference))
        self.device.command('shell', 'uitest', 'uiInput', 'swipe', *(str(value) for value in points), str(speed))

    def click(self, pos, reference=VIRTUAL):
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        self.last_click = map_point(pos, reference, VIRTUAL)
        target = self.phone_point(pos, reference)
        if self.phase in ('go_space', 'return_garden'):
            self.log(f'复位点击：{self.phase}，识别坐标 {pos}，手机坐标 {target}。')
        self.device.click(*target)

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

    def click_batch_on_device(self, pos, count, on_attempt=None, interval_ms=None, *, reference=VIRTUAL):
        """Send one bounded uinput sequence; never replay if its outcome is uncertain."""
        if self.stop.is_set(): raise FarmStopped('已暂停。')
        if not 1 <= count <= MAX_DEVICE_BATCH:
            raise FarmStopped(f'单次设备端批量点击数量必须在 1 至 {MAX_DEVICE_BATCH} 之间。')
        try:
            x, y = self.phone_point(pos, reference)
        except ValueError as exc:
            raise FarmStopped('批量点击坐标超出屏幕。') from exc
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
        frame, score, (x, y) = self.vision.locate_countdown(self.vision.bgr(image))
        region = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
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
                except FarmStopped:
                    raise
                except Exception:
                    pass  # Keep the existing wider OCR as a fallback.
            region = region.crop((max(0, x-100), max(0, y-190),
                                  min(region.width, x+350), min(region.height, y+70)))
        else:
            # Without a matching icon, limit fallback OCR to the original popup area.
            region = region.crop((0, 0, region.width, 900))
        return self.device.recognize(region, 'farm_countdown', 'chi_sim+eng', '6')

    def is_reward_popup(self, image):
        try:
            frame = image.convert('RGB').resize(REFERENCE_SIZE, Image.Resampling.LANCZOS)
            title = frame.crop((370, 450, 890, 570)).resize((1040, 240))
            text = self.device.recognize(title, 'farm_modal_title', 'chi_sim+eng', '11')
            return '图鉴' in text and '奖励' in text
        except Exception:
            return False



    def crop_position(self, image):
        # Search the current page first, then both directions. Never guess an icon.
        for direction in (0, *([-1] * 8), *([1] * 16)):
            if direction:
                if not self.vision.seedbar_visible(image):
                    raise FarmStopped('作物栏已关闭，停止查找。')
                # Keep substantial overlap so an icon clipped at an edge can
                # become fully visible on a subsequent frame.
                x1, x2 = (550, 350) if direction < 0 else (350, 550)
                dx, dy = self.vision.seedbar_offset(image) if isinstance(self.vision, FarmVision) else (0, 0)
                self.swipe((x1+dx, 1710+dy), (x2+dx, 1710+dy), 600)
                self.wait(.7)
                image = self.screenshot()
            if not self.vision.seedbar_visible(image):
                raise FarmStopped('未识别到作物选择栏。')
            pos = self.vision.seed_position(image, self.seed_template)
            if pos:
                return pos, image
        raise FarmStopped(f'未找到预选作物“{self.crop_name}”，请检查作物栏和种子数量。')

    def inspect_plot(self, image, phase):
        """Probe the central plot, with one recovery probe if its response is unclear."""
        probe_phase = {'检查本批状态': 'inspect', '收获后抽查': 'verify_harvest',
                       '播种后抽查': 'verify_sow'}.get(phase, 'inspect')
        self.phase = probe_phase
        expected = list(self.vision.grid)
        try:
            points = self.vision.plot_points(image)
        except GardenPositionUnavailable:
            self.log('地块位置无法确认，复位后核对本轮地块；不重复批量操作。')
            image = self.reset_garden(image)
            image = self.detect_daily_grid(image)
            if list(self.vision.grid) != expected:
                raise FarmNeedsReview('复位后地块与本轮记录不一致，需重新确认。')
            points = self.vision.plot_points(image)
        # Prefer the middle of the board to reduce camera panning when a plot
        # near the screen edge is selected, and keep diagnostics reproducible.
        cx = sum(x for x, _ in points) / len(points)
        cy = sum(y for _, y in points) / len(points)
        indices = sorted(range(len(points)), key=lambda i: (points[i][0]-cx)**2 + (points[i][1]-cy)**2)
        for attempt in range(2):
            index = indices[min(attempt, len(indices)-1)]
            point = points[index]
            self.phase = probe_phase
            self.log(f'{phase}：点击第 {index+1}/{len(points)} 块地，坐标 {point}；按同一批次处理。')
            self.click(point)
            self.wait(.8)
            try:
                return self.read_plot_response()
            except PlotResponseUnconfirmed:
                if attempt:
                    raise
                points = self.recover_plot_points(self.last_image, expected)
                if points is None:
                    raise

    def recover_plot_points(self, image, expected):
        self.log('首次抽查未确认，检查是否可以恢复花园并重新抽查；不重放批量操作。')
        clock = self.vision.countdown_popup_score(image)
        frame = self.vision.bgr(image)
        entry = self.vision.match(frame, self.vision.go_space)[0]
        if clock >= .80:
            try:
                image = self.close_overlay(image)
            except GardenPositionUnavailable:
                if entry < .88:
                    return None
                image = self.reset_garden(image)
        elif entry >= .88:
            image = self.reset_garden(image)
        else:
            self.log('当前画面缺少可确认的倒计时面板或花园入口，无法安全复查。')
            return None
        image = self.detect_daily_grid(image)
        if list(self.vision.grid) != expected:
            raise FarmNeedsReview('恢复后地块与本轮记录不一致，需重新确认。')
        return self.vision.plot_points(image)

    def read_plot_response(self):
        last_ocr_error = None
        for attempt in range(3):
            image = self.screenshot()
            observed_at = time.time()
            bar = self.vision.seedbar_visible(image)
            basket = self.vision.basket_position(image)
            clock = self.vision.countdown_popup_score(image)
            if bar and basket is None and clock < .80:
                self.log('点击结果：作物栏已打开，确认抽查地块为空地。')
                return 'empty', image, None
            remaining = None
            if not bar and (basket is None or clock >= .80):
                if clock < .80 and self.is_reward_popup(image):
                    raise FarmNeedsReview('检测到“图鉴等级奖励”弹窗，需重新核对批量操作结果。')
                self.log('正在读取点击结果中的倒计时。')
                readers = (self.popup_countdown_text, self.popup_text) if clock >= .80 else (
                    self.popup_text, self.popup_countdown_text)
                for read in readers:
                    try:
                        text = read(image) or ''
                    except FarmStopped:
                        raise
                    except Exception as exc:
                        last_ocr_error = exc
                        self.log(f'倒计时识别失败：{exc}；尝试其他读法或重新截图。')
                        continue
                    remaining = parse_crop_countdown(text, self.crop_name, self.minutes)
                    if remaining is not None:
                        break
            if remaining is not None:
                self.observed_maturity_at = observed_at + remaining + 2
                self.log(f'点击结果：作物尚未成熟，剩余 {remaining} 秒，额外留 2 秒后检查。')
                return 'growing', image, None
            if not bar and basket is not None and clock < .80:
                self.log(f'点击结果：已识别收获篮，坐标 {basket}。')
                return 'mature', image, basket
            self.log(f'点击响应未确认（{attempt+1}/3）：作物栏={bar}，篮子={basket is not None}，倒计时图标={clock:.3f}。')
            if attempt < 2:
                self.wait(.5)
        detail = f'（倒计时识别失败：{last_ocr_error}）' if last_ocr_error is not None else ''
        raise PlotResponseUnconfirmed(f'点击地块后无法确认倒计时、收获篮或作物栏{detail}，请检查诊断图。')

    def run_cycle(self):
        # An interrupted cycle may already have changed the batch.
        maturity_path = self.data / 'farm_maturity.json'
        maturity_path.unlink(missing_ok=True)
        harvested, planted = self._run_cycle()
        target = getattr(self.device, 'device', None)
        if target and not self.retry_soon:
            maturity = self.observed_maturity_at
            if maturity is None and planted:
                maturity = confirmed_planting_maturity(self.data, self.crop_name, self.minutes, time.time())
            if maturity is not None:
                temporary = maturity_path.with_suffix('.tmp')
                try:
                    temporary.write_text(json.dumps({
                        'target': target, 'maturity_at': maturity,
                    }, ensure_ascii=False), encoding='utf-8')
                    temporary.replace(maturity_path)
                except OSError as exc:
                    self.log(f'无法保存外出提醒所需的成熟时间：{exc}')
        return harvested, planted

    def _run_cycle(self):
        self.retry_soon = False
        self.observed_maturity_at = None
        image = self.prepare_garden()
        image = self.detect_daily_grid(image)
        count = len(self.vision.grid)
        if not 1 <= count <= MAX_DEVICE_BATCH:
            raise FarmNeedsReview('已解锁地块数量无效。')
        self.log(f'已确认 {count} 块已解锁地块；点击抽查状态，不按作物颜色或外观分类。')
        pending_path = self.data / 'farm_pending.json'
        pending_phase = None
        obsolete_pending = False
        if pending_path.exists():
            try:
                pending = json.loads(pending_path.read_text(encoding='utf-8'))
                pending_phase = pending['phase']
                if pending_phase not in ('收获', '播种'):
                    raise ValueError('批量操作阶段无效')
                pending_crop = pending['crop']
                if not isinstance(pending_crop, str) or not pending_crop.strip():
                    raise ValueError('记录的作物名称无效')
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise FarmNeedsReview(f'上次批量操作记录无法确认：{exc}') from exc
            obsolete_pending = pending_crop != self.crop_name or (
                'grid' in pending and pending['grid'] != [list(p) for p in self.vision.grid]
            )
        state, image, basket = self.inspect_plot(image, '检查本批状态')
        if obsolete_pending:
            self.clear_pending()
            pending_phase = None
            self.log('作物设置或已确认地块已变化，已清除旧批次记录，按当前地块的点击结果继续。')
        if pending_phase:
            expected = state == 'empty' if pending_phase == '收获' else state in ('growing', 'mature')
            if not expected:
                raise FarmNeedsReview(f'上次{pending_phase}结果仍不确定；保留待确认记录，不会重复点击。')
            self.log(f'已按点击响应抽查确认上次{pending_phase}结果，不重放批量点击。')
            if pending_phase == '播种':
                self.record_planting(confirmed=True)
                self.clear_pending()
                self.close_overlay(image, force=True)
                return 0, 0
            self.clear_pending()
        if state == 'growing':
            self.close_overlay(image, force=True)
            self.log('本批尚未成熟，本轮只读取游戏剩余时间，不收获或播种。')
            return 0, 0
        harvested = planted = 0
        if state == 'mature':
            self.phase = 'harvest'
            self.log(f'按同一批次的 {count} 块地连续点击收获篮 {count} 次。')
            self.mark_pending('收获')
            self.click_batch(basket, count)
            image = self.close_overlay(self.screenshot(), force=True)
            state, image, _ = self.inspect_plot(image, '收获后抽查')
            if state != 'empty':
                raise FarmNeedsReview('收获后抽查未出现作物栏，结果不确定；不会重复收获或继续播种。')
            harvested = count
            self.clear_pending()
            self.log(f'已发送 {count} 次收获，抽查地块确认为空地。')
        if state == 'empty':
            position, image = self.crop_position(image)
            if not self.vision.seedbar_visible(image) or self.vision.seed_position(image, self.seed_template) is None:
                raise FarmNeedsReview('暂未确认作物栏或预选种子。')
            self.phase = 'sow'
            self.log(f'已确认预选种子，按同一批次播种 {count} 次：{self.crop_name}。')
            self.mark_pending('播种')
            self.record_planting(confirmed=False)
            self.click_batch(position, count)
            image = self.close_overlay(self.screenshot(), force=True)
            state, image, _ = self.inspect_plot(image, '播种后抽查')
            if state not in ('growing', 'mature'):
                raise FarmNeedsReview('播种后抽查仍为空地，结果不确定；保留待确认记录。')
            planted = count
            if state == 'mature':
                self.observed_maturity_at = time.time() + 2
            self.record_planting(confirmed=True)
            self.clear_pending()
            self.close_overlay(image, force=True)
            self.log(f'已发送 {count} 次播种，抽查响应确认已有作物。')
        self.log(f'本轮结束：收获 {harvested} 次，播种 {planted} 次；按同批次和单块抽查确认。')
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
        temp.write_text(json.dumps({'phase': phase, 'crop': self.crop_name,
                                    'grid': [list(p) for p in self.vision.grid]}, ensure_ascii=False), encoding='utf-8')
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
