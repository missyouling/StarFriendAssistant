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
from diagnostics import diagnostic_chinese_font, draw_match_label, save_diagnostic
from farm_board import (BoardLayout, CalibratedBoard, board_centers_are_safe, board_is_visible,
                        fit_open_board, plot_center_is_safe, seam_evidence, soil_pixels, soil_support)
from garden_capture import CaptureUnavailable
from page_positions import REFERENCE_SIZE, around, locate_template, map_point
from seedbar_calibration import refine_tray, seed_template_path, suggest_tray, verified_tray

VIRTUAL = (852, 1920)
STAR_BUNDLE = 'com.atomicservice.6917586830203553346'
BATCH_CLICK_INTERVAL = .6
SEEDBAR_SCROLL_SPEED = 600
FRIEND_REFRESH_SPEED = 500
GARDEN_SWIPE_SPEED_RANGE = (250, 1000)
MAX_DEVICE_BATCH = 24  # Maximum number of plots in the calibrated 4×6 garden.
COUNTDOWN_ROI = (80, 800, 790, 1700)
PLOT_RESPONSE_AREA = (0, 790, 852, 1840)
SEEDBAR_AREA = (0, 1510, 852, 1840)

MATCH_LABELS = {
    'ground_edge': '地块边界', 'go_space': '前往星空', 'return_garden': '返回花园',
    'basket': '收获篮子', 'harvest_label': '收获提示', 'seedbar_bottom': '作物栏底部',
    'seedbar_top': '作物栏顶部', 'countdown': '倒计时图标',
}
PHASE_LABELS = {
    'select_seed': '选种',
    'idle': '待机', 'go_space': '前往星空', 'return_garden': '返回花园',
    'garden_ready': '花园就绪', 'prepare_garden': '定位花园', 'inspect': '检查本批状态',
    'verify_harvest': '收获后抽查', 'verify_sow': '播种后抽查', 'harvest': '收获', 'sow': '播种',
}

class FarmStopped(Exception):
    pass

class FarmForegroundUnavailable(FarmStopped):
    """The current foreground could not be verified before garden actions."""


class FarmDeviceLocked(FarmStopped):
    """Launching the garden requires the user to unlock the phone."""

    def __init__(self, code=None):
        detail = f'（{code}）' if code is not None else ''
        super().__init__(f'手机处于锁屏状态{detail}。请手动解锁手机。')


class SeedBarUnavailable(FarmStopped):
    """The seed bar could not be confirmed before sowing."""


class FarmNeedsReview(FarmStopped):
    """Stop the current cycle until a fresh check can confirm the game state."""
    pass

class PlotResponseUnconfirmed(FarmNeedsReview):
    """The selected plot did not give a clear response on repeated captures."""

class FarmBatchConflict(FarmNeedsReview):
    """The verified plot state conflicts with the batch or with another sample."""

    def __init__(self, detail):
        super().__init__(f'{detail}已保留待确认记录。请在手机上核对地块，'
                         '处理后点击「按当前花园状态继续」。')

class GardenPositionUnavailable(FarmStopped):
    """The plot grid cannot be located reliably in the current screenshot."""
    pass

class PostBatchGardenUnavailable(GardenPositionUnavailable):
    """A dispatched batch is pending and the garden cannot be confirmed."""

    def __init__(self, batch, reason):
        self.batch = batch
        super().__init__(f'{batch}批量点击已发送，连续复查仍无法定位花园：{reason} '
                         '已保留待确认记录，恢复后先抽查，不重放批量点击。')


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
        self.seedbar_positions = None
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
        self.calibrated_board = None
        self.last_adaptive_image = None

    def navigation(self, frame, name, score, location):
        template = getattr(self, name)
        threshold = .88
        if score >= threshold:
            x, y = location
            height, width = template.shape[:2]
            return score, (x + width//2, y + height//2)
        hit = locate_template(frame, template, (0, 0, *VIRTUAL), threshold,
                              scales=(.77, .82, .87, .91, .94, .97, 1.03, 1.07, 1.13, 1.2, 1.27))
        if hit:
            score, (left, top, right, bottom) = hit
            return score, ((left + right)//2, (top + bottom)//2)
        return score, None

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

    def match_scaled_rim(self, gray, expected, widths, heights, padding):
        left, top, right, bottom = around(expected, padding, VIRTUAL)
        area = gray[top:bottom, left:right]
        template = cv2.cvtColor(self.ground_edge, cv2.COLOR_BGR2GRAY)
        best = (.90, None)
        for width in widths:
            for height in heights:
                if width > area.shape[1] or height > area.shape[0]:
                    continue
                resized = cv2.resize(template, (width, height), interpolation=cv2.INTER_LINEAR)
                mask = cv2.resize(self.ground_edge_mask, (width, height), interpolation=cv2.INTER_NEAREST)
                scores = cv2.matchTemplate(area, resized, cv2.TM_CCOEFF_NORMED, mask=mask)
                scores = np.nan_to_num(scores, nan=-1, posinf=-1, neginf=-1)
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if score > best[0]:
                    best = score, (x + left, y + top, width, height)
        return best[1]

    def track_board(self, frame, gray, cached):
        x, y, width, height = cached.rim_x, cached.rim_y, cached.rim_width, cached.rim_height
        rim = self.match_scaled_rim(gray, (x, y, x + width, y + height), (width,), (height,), 90)
        if rim is None:
            return None
        left, top, _, _ = rim
        layout = cached.layout.translated(left - x, top - y)
        clipped = not board_is_visible(layout, frame)
        if not board_centers_are_safe(layout, frame, clipped=clipped):
            return None
        strength, support = seam_evidence(gray, np.array([(layout.x, layout.y, layout.dx, layout.dy)]))[:, 0]
        min_strength, min_support, min_plots = (16, .58, 23) if clipped else (12, .40, 16)
        if strength < min_strength or support < min_support or soil_support(soil_pixels(frame), layout) < min_plots:
            return None
        return CalibratedBoard(layout, *rim)

    def calibrate_board(self, frame, gray):
        for layout, clipped in fit_open_board(frame):
            x, y = layout.point(5, 3)
            width = round(self.ground_edge.shape[1] * layout.dx / 90)
            height = round(self.ground_edge.shape[0] * layout.dy / 42)
            left, top = x - width // 2, y + round(layout.dy * .4)
            widths = sorted({round(width * scale) for scale in (.87, .94, 1, 1.06, 1.13)})
            heights = sorted({round(height * scale) for scale in (.87, .94, 1, 1.06, 1.13)})
            rim = self.match_scaled_rim(gray, (left, top, left+width, top+height), widths, heights, 22)
            if rim is None:
                continue
            if clipped:
                # The independent template must confirm the projected last plot,
                # not merely resemble a nearby edge.
                rim_x, rim_y, rim_width, _ = rim
                if (abs(rim_x + rim_width / 2 - x) > layout.dx * .13 or
                        not -.12 * layout.dy <= rim_y - y <= .72 * layout.dy):
                    continue
            if not board_centers_are_safe(layout, frame, clipped=clipped):
                raise GardenPositionUnavailable('部分地块中心过于靠近屏幕边缘。请缩小或复位花园画面，'
                                                '再点击「重新检测地块」。')
            return CalibratedBoard(layout, *rim)
        return None

    def remember_board(self, image, calibrated, force):
        self.calibrated_board = calibrated
        self.last_adaptive_image = image
        if self.positions is not None:
            self.positions.save(replace=force, farm_geometry=calibrated.record())
        return calibrated.layout

    def board_layout(self, image, force=False):
        if not force and self.last_adaptive_image is image and self.calibrated_board is not None:
            return self.calibrated_board.layout
        frame = self.bgr(image)
        cached = self.calibrated_board
        if not force and cached is None and self.positions is not None:
            cached = CalibratedBoard.read(self.positions.values.get('farm_geometry'))
        if not force and cached is not None:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            tracked = self.track_board(frame, gray, cached)
            if tracked is not None:
                return self.remember_board(image, tracked, False)
        score, (x, y) = self.ground_match(frame, force=True) if force else self.ground_match(frame)
        if score >= .90:
            self.last_adaptive_image = None
            self.calibrated_board = None
            if self.positions is not None:
                height, width = self.ground_edge.shape[:2]
                self.positions.save(replace=force, ground_edge=(x, y+900, x+width, y+900+height))
            return BoardLayout(x + 240, y + 900 - 358, 90, 42)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        calibrated = self.calibrate_board(frame, gray)
        if calibrated is not None:
            return self.remember_board(image, calibrated, force)
        raise GardenPositionUnavailable(
            f'无法可靠定位地块边界（相似度 {score:.3f}/0.900）。请让地块中心远离屏幕边缘，'
            '关闭引导或弹窗后点击「重新检测地块」。')

    def board_position(self, image, force=False):
        return self.board_layout(image, force).point(0, 0)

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
                 ('harvest_label', self.harvest_label, (0, 700, 852, 1500), .92),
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
        font = diagnostic_chinese_font(16)
        for item in details:
            color = '#32ff70' if item['accepted'] else '#ff5555'
            draw.rectangle(item['roi'], outline='#55bfff', width=1)
            draw.rectangle(item['box'], outline=color, width=3)
            name = item['name']
            label = MATCH_LABELS.get(name, '识别项') if font else name
            label += f" {item['score']:.3f}/{item['threshold']:.2f}"
            draw_match_label(draw, item['box'][:2], label, font, marked.width, color)
        try:
            grid = self.grid if self.grid is not None else self.detect_grid(image)
            for number, ((row, col), (x, y)) in enumerate(zip(grid, self.plot_points(image, grid)), 1):
                draw.rectangle((x-25, y-18, x+25, y+18), outline='yellow', width=2)
                label = f'{number}：{row+1}行{col+1}列' if font else f'{number}:r{row+1}c{col+1}'
                draw_match_label(draw, (x-25, y+18), label, font, marked.width, 'yellow')
        except FarmStopped:
            pass
        if click is not None:
            x, y = click
            draw.line((x-15, y, x+15, y), fill='magenta', width=3)
            draw.line((x, y-15, x, y+15), fill='magenta', width=3)
        draw.rectangle((0, 0, marked.width, 28), fill='black')
        if font:
            legend = (f"{PHASE_LABELS.get(phase, '种植诊断')}｜绿框=通过  红框=未通过  蓝框=搜索范围  "
                      '黄框=地块  粉色十字=最近点击')
        else:
            legend = f'{phase} | green=pass red=fail blue=search yellow=plots pink=last click'
        draw.text((8, 14), legend, font=font, anchor='lm', fill='white')
        return marked

    def popup_box(self, frame):
        """找作物弹窗的米白卡片，返回 (left, top, right, bottom)。

        弹窗跟着点到的地块移动，位置不固定；按颜色取它的框比写死坐标稳。
        """
        b, g, r = cv2.split(frame.astype(np.int16))
        mask = ((r > 235) & (g > 225) & (b > 190) & (r - b > 18) & (r - b < 90)).astype(np.uint8)
        mask[:int(frame.shape[0] * .18), :] = 0  # 顶部状态栏和云朵也会偏白，直接排除
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        floor = frame.shape[0] * frame.shape[1] * .004
        best = None
        for index in range(1, count):
            x, y, width, height, area = stats[index]
            if area < floor or height <= 0 or not 1.4 <= width / height <= 4.0:
                continue
            if best is None or area > best[0]:
                best = (int(area), (int(x), int(y), int(x + width), int(y + height)))
        return best[1] if best else None

    def plot_points(self, image, grid=None):
        grid = self.grid if grid is None else grid
        if not grid:
            raise GardenPositionUnavailable('尚未确认已解锁地块，不能点击。')
        layout = self.board_layout(image)
        points = [layout.point(row, col) for row, col in grid]
        if any(not plot_center_is_safe(x, y, *VIRTUAL) for x, y in points):
            raise GardenPositionUnavailable('部分已解锁地块超出屏幕，请复位花园画面。')
        return points

    def grid_assist(self, image, board, log=None):
        """Beta 补识别：先用视觉模型 API 判定，不可用或回包含糊时退回本地分类器。

        返回 (视觉模型认出的地块集合或 None, 本地分类器或 None)，两者最多只有一个非空。
        """
        log = log or (lambda _: None)
        try:
            points = self.plot_points(image, board)
        except GardenPositionUnavailable as exc:
            log(f'地块补识别拿不到全部点位：{exc}')
            points = None
        if points:
            try:
                import vision_api

                labels = vision_api.classify_plots(image, points)
            except Exception as exc:  # noqa: BLE001 - 补识别失败不能打断整轮
                log(f'视觉模型补识别失败，改用本地分类器兜底：{exc}')
                labels = None
            if labels and len(labels) < len(board):
                log(f'地块视觉补识别（Beta）：视觉模型认出 {len(labels)} 块可用地。')
                return {point for number, point in enumerate(board, 1) if number in labels}, None
            if labels:
                log('视觉模型把所有地块都判成可用，结果不可信，改用本地分类器兜底。')
        from farm_grid_model import PlotClassifier

        try:
            return None, PlotClassifier(self.assets)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log(f'本地分类器也不可用，继续常规检测：{exc}')
            return None, None

    def locate_countdown(self, frame):
        left, top, right, bottom = COUNTDOWN_ROI
        region = cv2.resize(frame[top:bottom, left:right], None, fx=2, fy=2)
        score, position = self.match(region, self.countdown_clock)
        return region, score, position

    def countdown_popup_score(self, image):
        return self.locate_countdown(self.bgr(image))[1]

    def detect_grid(self, image, allow_uncertain=False, known=None):
        """Locate the visible 4-by-6 board using its own boundary."""
        layout = self.board_layout(image)
        frame = self.bgr(image)
        if (layout.dx, layout.dy) != (90, 42):
            # Sample the same part of each tile as in the original viewport.
            width = round(frame.shape[1] * 90 / layout.dx)
            height = round(frame.shape[0] * 42 / layout.dy)
            frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_LINEAR)
            scale_x, scale_y = width / VIRTUAL[0], height / VIRTUAL[1]
        else:
            scale_x = scale_y = 1
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        positions = []
        uncertain = []
        for row in range(6):
            for col in range(4):
                x, y = layout.point(row, col)
                if not (48 <= x < VIRTUAL[0] - 48 and 120 <= y < VIRTUAL[1] - 25):
                    # The board is always 4-by-6 while only the upper rows may be
                    # unlocked; a confirmed locked slot outside the viewport is
                    # normal and must not abort the whole detection. A slot that is
                    # outside and not known to be locked still stops the cycle.
                    if known is not None and (row, col) not in known:
                        continue
                    raise FarmStopped('部分地块超出屏幕，无法完整检测，请先复位花园画面。')
                x, y = round(x * scale_x), round(y * scale_y)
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
        hits, moved = [], None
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
                        hits.append(score)
                        moved = moved or (found, name, dx, dy)
                        break
        # 只认到一块角标时很容易在首页底栏上误命中（实测 0.800），
        # 所以单块命中必须非常像才算数，两块都命中才是真的作物栏。
        best = max(hits) if hits else 0.
        if len(hits) >= 2 or (len(hits) == 1 and best >= .90):
            found, name, dx, dy = moved
            self.positions.save(**{name: found})
            return best, (dx, dy)
        return 0., (0, 0)

    def seedbar_offset(self, image):
        tray = self.saved_seedbar(self.bgr(image)) if self.seedbar_positions is not None else None
        if tray is not None:
            left, top, right, bottom = tray
            return (left + right) // 2 - 450, (top + bottom) // 2 - 1710
        bar = self.seedbar_box(image)
        if bar is None:
            return None
        left, top, right, _ = bar
        return (left + right) // 2 - 450, top - 1618

    def saved_seedbar(self, frame):
        if self.seedbar_positions is None:
            return None
        saved = self.seedbar_positions.box('tray')
        return verified_tray(frame, saved) if saved is not None else None

    def seedbar_score(self, frame):
        if self.saved_seedbar(frame) is not None:
            return 1.
        bottom, _ = self.match(frame[1750:1790, 85:145], self.seedbar)
        top, _ = self.match(frame[1620:1650, 80:140], self.seedbar_top)
        # The left corner templates can be covered by a partially visible seed.
        # The long upper border remains fixed while the contents scroll.
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
        contrast = gray[1625, 150:700] - (gray[1621, 150:700] + gray[1629, 150:700]) / 2
        border = float(np.mean(contrast > 20))
        score = max(bottom, top, border)
        if score < .72:
            paired_score, _ = self._locate_seedbar(frame)
            score = max(score, paired_score)
            if score < .72 and self.positions is not None:
                score = max(score, self.seedbar_anchor(frame)[0])
        return score

    def seedbar_visible(self, image):
        frame = self.bgr(image)
        return self.seedbar_score(frame) >= .72

    def seedbar_box(self, image):
        if image.width >= image.height:
            return None
        frame = self.bgr(image)
        tray = self.saved_seedbar(frame)
        return self.tray_icon_area(tray) if tray is not None else self._locate_seedbar(frame)[1]

    @staticmethod
    def tray_icon_area(tray):
        left, top, right, bottom = tray
        return left, top - 5, right, top - 5 + round((bottom - top) * 130 / 179)

    @staticmethod
    def _locate_seedbar(frame):
        # Match both borders over the same columns. Allow a small change in
        # their spacing and prefer the reference gap when candidates tie.
        first_row, reference_gap = 1510, 179
        gray = cv2.cvtColor(frame[1506:1874], cv2.COLOR_BGR2GRAY).astype(np.float32)
        edges = gray[4:-4] - (gray[:-8] + gray[8:]) / 2 > 12
        center = edges[:, 150:700]
        candidates = []
        for gap in sorted(range(reference_gap - 8, reference_gap + 9), key=lambda n: abs(n - reference_gap)):
            strength = (center[:-gap] & center[gap:]).mean(axis=1)
            for row in np.flatnonzero(strength >= .75):
                candidates.append((float(strength[row]), int(row), gap))
        if not candidates:
            return 0., None
        score, row, gap = max(candidates, key=lambda candidate: candidate[0])
        # Adjacent rows can belong to the same thick border. Reject distinct top or bottom candidates.
        for _, other_row, other_gap in candidates:
            if abs(other_row - row) > 7 or abs((other_row + other_gap) - (row + gap)) > 7:
                return 0., None
        columns = np.flatnonzero(edges[row] & edges[row + gap])
        left, right = np.percentile(columns, (1, 99)).astype(int)
        top = first_row + row - 5
        return score, (int(left), top, int(right) + 1, top + 130)

    def seed_position(self, image, template):
        frame = self.bgr(image)
        tray = self.saved_seedbar(frame)
        bar = self.tray_icon_area(tray) if tray is not None else self._locate_seedbar(frame)[1]
        if bar is None:
            return None
        scales = (1.,)
        if tray is not None:
            width_ratio = (tray[2] - tray[0]) / 650
            height_ratio = (tray[3] - tray[1]) / 179
            factors = (.91, .96, 1., 1.04, 1.09)
            scales = (1., *((height_ratio * factor) for factor in factors),
                      *((width_ratio * factor, height_ratio * factor) for factor in factors))
        # Adjacent white and pink flowers can exceed .90 similarity.
        hit = locate_template(frame, template, bar, .95, scales)
        if hit is None:
            return None
        _, (left, top, right, bottom) = hit
        return (left + right) // 2, (top + bottom) // 2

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
                 friend_interval_ms=100, settings_provider=None, grid_model_beta=False, slow_mode=False,
                 *, seedbar_scroll_speed=SEEDBAR_SCROLL_SPEED, resume_current_garden=False,
                 local_seedbar_model=False):
        self.device = device
        self.vision = FarmVision(assets)
        self.data = Path(data)
        self.crop_name = crop_name
        self.minutes = minutes
        self.seed_template = None
        if Path(seed_template).is_file():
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
        self.seedbar_scroll_speed = seedbar_scroll_speed
        # local_seedbar_model 仅为兼容旧调用方保留，作物栏校准已改走视觉模型 API。
        self.seedbar_model_attempted = False
        self.device_seed = (None, None, None)
        self.settings_provider = settings_provider
        self.grid_model_beta = grid_model_beta
        self.slow_mode = slow_mode
        self.last_image = None
        self.last_capture_started = None
        self.retry_soon = False
        self.observed_maturity_at = None
        self.pending_phase = None
        self.phase = 'idle'
        self.resume_current_garden = resume_current_garden
        self.last_click = None

    def navigation(self, frame, name):
        template = getattr(self.vision, name)
        score, location = self.vision.match(frame, template)
        if isinstance(self.vision, FarmVision):
            return self.vision.navigation(frame, name, score, location)
        if score >= .88:
            x, y = location
            return score, (x + template.shape[1]//2, y + template.shape[0]//2)
        return score, None

    def reset_garden(self, image):
        frame = self.vision.bgr(image)
        score, point = self.navigation(frame, 'go_space')
        if score < .88:
            basket, bar = self.vision.overlay_scores(image)
            if basket >= .90 and bar < .72 and not self.is_reward_popup(image):
                self.vision.board_position(image)
                self.log('收获篮仍然打开，先关闭面板，再检查复位入口。')
                self.click((790, 500))
                self.wait(1)
                image = self.transition_screenshot()
                basket_after, bar_after = self.vision.overlay_scores(image)
                if basket_after >= .80 or bar_after >= .72:
                    raise FarmStopped('无法确认收获篮已关闭，请检查手机；不会重复点击篮子。')
                frame = self.vision.bgr(image)
                score, point = self.navigation(frame, 'go_space')
        if score < .88:
            raise FarmStopped(f'未找到“前往星空”入口（相似度 {score:.2f}），请手动回到花园并复位。')
        self.phase = 'go_space'
        self.log(f'花园位置需要复位，正在前往星空；入口相似度 {score:.3f}。')
        self.click(point)
        deadline = time.monotonic() + 15
        for attempt in range(10):
            image = self.transition_screenshot()
            frame = self.vision.bgr(image)
            score, point = self.navigation(frame, 'return_garden')
            self.log(f'等待星空页面（{attempt+1}/10）：返回入口 {score:.3f}/0.880。')
            if score >= .88:
                self.phase = 'return_garden'
                self.click(point)
                deadline = time.monotonic() + 15
                last_error = ''
                visible_failures = 0
                for check in range(10):
                    image = self.transition_screenshot()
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

    @staticmethod
    def _grid_rectangle(plots):
        points = {tuple(point) for point in (plots or [])}
        if not points:
            return None
        rows = sorted({row for row, _ in points})
        columns = sorted({column for _, column in points})
        if rows != list(range(rows[0], rows[-1] + 1)):
            return None
        if columns != list(range(columns[0], columns[-1] + 1)):
            return None
        if len(points) != len(rows) * len(columns):
            return None
        return rows, columns

    @classmethod
    def _is_grid_expansion(cls, old, current):
        """已保存的左上角矩形地块扩大时，允许自动更新今日记录。"""
        old_points = {tuple(point) for point in (old or [])}
        current_points = {tuple(point) for point in (current or [])}
        if not old_points or not current_points:
            return False
        if not old_points < current_points:
            return False
        old_rect = cls._grid_rectangle(old_points)
        current_rect = cls._grid_rectangle(current_points)
        if not old_rect or not current_rect:
            return False
        old_rows, old_columns = old_rect
        current_rows, current_columns = current_rect
        if old_rows[0] != 0 or old_columns[0] != 0:
            return False
        if current_rows[0] != 0 or current_columns[0] != 0:
            return False
        if current_rows[:len(old_rows)] != old_rows:
            return False
        if current_columns[:len(old_columns)] != old_columns:
            return False
        return len(current_rows) > len(old_rows) or len(current_columns) > len(old_columns)

    def detect_daily_grid(self, image, force=False):
        path = self.data / 'farm_grid.json'
        today = date.today().isoformat()
        device_id = getattr(self.device, 'device', None)
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        old = saved.get('plots') if saved.get('date') == today and saved.get('device') == device_id else None
        # Today's record tells which slots are unlocked, so the boards that are
        # still locked may sit outside the viewport without blocking detection.
        known = {tuple(point) for point in old} if old else None
        used_model = False
        detected = None
        try:
            detected = self.vision.detect_grid(image, known=known)
        except GardenPositionUnavailable:
            image = self.reset_garden(image)
        except FarmStopped:
            pass
        if detected is None:
            # Resolve moving leaves and sparkles using independent frames. A
            # position may never conflict, even when today's grid is available.
            board = [(row, col) for row in range(6) for col in range(4)]
            evidence = {point: set() for point in board}
            model_hits = {}
            model = None
            api_visible = None
            if not force and self.live_setting('grid_model_beta', self.grid_model_beta):
                api_visible, model = self.vision.grid_assist(image, board, self.log)
            for attempt in range(4):
                positions, uncertain = self.vision.detect_grid(image, allow_uncertain=True, known=known)
                positions, uncertain = set(positions), set(uncertain)
                if attempt == 0 and uncertain:
                    self.log('地块边缘被遮挡，等待动画变化后复查。')
                for point, states in evidence.items():
                    if point not in uncertain:
                        states.add(point in positions)
                if all(len(states) == 1 for states in evidence.values()):
                    break
                candidates = sorted(point for point in uncertain if not evidence[point])
                if api_visible is not None and candidates:
                    # 视觉模型的结论同样要跨帧重复命中才算数，单次判断不作数。
                    for point in candidates:
                        if point in api_visible:
                            model_hits[point] = model_hits.get(point, 0) + 1
                elif model is not None and candidates:
                    frame = self.vision.bgr(image)
                    for point, (x, y) in zip(candidates, self.vision.plot_points(image, candidates)):
                        if model.unlocked(frame, x, y):
                            model_hits[point] = model_hits.get(point, 0) + 1
                if attempt < 3:
                    self.wait(1)
                    image = self.screenshot()
            detected = [point for point, states in evidence.items() if states == {True}]
            hidden = [point for point, states in evidence.items() if not states]
            if any(len(states) > 1 for states in evidence.values()):
                raise FarmStopped('多帧复查后地块仍被遮挡或识别结果不一致，请检查画面。')
            if hidden:
                # Reuse only previously unlocked plots. A hidden, previously
                # locked plot could have been unlocked since the saved check.
                combined = sorted(detected + hidden)
                if not force and device_id and detected and old == [list(point) for point in combined]:
                    self.vision.plot_points(image, combined)
                    self.log(f'当前画面确认 {len(detected)} 块地，按同设备今日记录补足 {len(hidden)} 块被遮挡的地。')
                elif detected and all(model_hits.get(point, 0) >= 2 for point in hidden):
                    self.vision.plot_points(image, combined)
                    used_model = True
                else:
                    raise FarmStopped('多帧复查后仍有地块被遮挡。请在手机上完成引导、关闭弹窗，'
                                      '让整块地入镜后点击「重新检测地块」。')
                detected = combined
            if not detected:
                raise FarmStopped('没有可靠识别到已解锁地块，请检查花园画面。')
        current = [list(p) for p in detected]
        current_points = {tuple(point) for point in current}
        old_points = {tuple(point) for point in (old or [])}
        expanded = False
        if old is not None and old_points != current_points and not force:
            if self._is_grid_expansion(old, current):
                expanded = True
            else:
                raise FarmStopped('当前地块与今日检测结果不一致；请确认地块变化后点击“重新检测地块”。')
        if used_model:
            self.log(f'地块视觉补识别（Beta）：两帧或以上确认 {len(hidden)} 块被遮挡的地，仅用于本轮。')
        save_grid = (force or old is None or expanded) and not used_model
        if save_grid:
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps({'date': today, 'device': device_id, 'plots': current}, ensure_ascii=False), encoding='utf-8')
            temp.replace(path)
            if expanded:
                self.log(f'地块从 {len(old)} 块扩展到 {len(current)} 块，已自动更新今日记录并继续。')
            else:
                self.log(f'已检测并保存 {len(current)} 块已解锁地块。')
        self.vision.grid = detected
        if save_grid:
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
            self.vision.seedbar_positions = self.device.page_positions('farm_seedbar')
        elapsed = time.monotonic() - started
        self.shot_count = getattr(self, 'shot_count', 0) + 1
        self.shot_seconds = getattr(self, 'shot_seconds', 0.0) + elapsed
        if elapsed >= 1:
            self.log(f'手机截图获取完成，耗时 {elapsed:.1f} 秒。')
        return self.last_image

    def slow_mode_enabled(self):
        return self.live_setting('slow_mode', self.slow_mode)

    @staticmethod
    def transition_sample(image, focus=None):
        width, height = image.size
        if focus is None:
            # Use most of the screen during page navigation, excluding system bars.
            box = (0, height//16, width, height*15//16)
        else:
            left, top, right, bottom = focus
            box = (round(left*width/VIRTUAL[0]), round(top*height/VIRTUAL[1]),
                   round(right*width/VIRTUAL[0]), round(bottom*height/VIRTUAL[1]))
        body = image.crop(box)
        return np.asarray(body.convert('L').resize((144, 240), Image.Resampling.BOX), dtype=np.int16)

    def transition_screenshot(self, *, focus=None):
        if not self.slow_mode_enabled():
            return self.screenshot()
        self.wait(1.0)
        previous = self.transition_sample(self.screenshot(), focus)
        for _ in range(4):
            self.wait(.5)
            image = self.screenshot()
            current = self.transition_sample(image, focus)
            changed = np.abs(current - previous) >= 18
            tiles = changed.reshape(8, 30, 6, 24).mean(axis=(1, 3))
            if changed.mean() <= .025 and tiles.max() <= .12:
                return image
            previous = current
        raise FarmNeedsReview('慢速兼容模式：连续截图仍有明显变化，请等手机画面稳定后复查。')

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
                report = dict(reason=str(reason), phase=self.phase, pending_batch=self.pending_phase,
                              virtual_size=list(VIRTUAL),
                              original_size=list(self.last_image.size), last_click=self.last_click,
                              seedbar_score=float(bar), matches=details)
                before_slide = getattr(self, 'seedbar_before_slide', None)
                if before_slide is not None:
                    before_path = path.with_name(path.stem + '_before_slide.jpg')
                    before_slide.convert('RGB').save(before_path, 'JPEG', quality=90)
                    report['seedbar_before_slide'] = before_path.name
                    self.log(f'作物栏滑动前截图：{before_path}')
                path.with_suffix('.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                scores = '，'.join(f"{MATCH_LABELS.get(d['name'], d['name'])} {d['score']:.3f}/{d['threshold']:.2f}"
                                  for d in details)
                self.log(f'诊断标注图：{marked_path}；{scores}。蓝框=搜索范围，绿框=通过，红框=未通过的最佳候选，黄框=地块，粉色十字=最近点击。')
            except Exception as exc:
                self.log(f'保存诊断截图失败：{exc}')

    def countdown_text_visible(self, image):
        # An OCR-only timer cannot be confirmed closed from the clock score alone.
        try:
            return any(parse_crop_countdown(read(image), self.crop_name, self.minutes) is not None
                       for read in (self.popup_text, self.popup_countdown_text))
        except FarmStopped:
            raise
        except Exception as exc:
            raise FarmNeedsReview(f'无法核对上一次点击的倒计时是否已关闭：{exc}') from exc

    def prepare_batch_probe(self, image, batch, expected, *, previous_state=None):
        """Use current-frame plot coordinates and navigate only after a fresh recheck."""
        clock = self.vision.countdown_popup_score(image)
        check_timer_text = previous_state == 'growing' and clock < .80
        for attempt in range(2):
            basket, bar = self.vision.overlay_scores(image)
            panel_open = previous_state is not None or basket >= .80 or bar >= .72 or clock >= .80
            if attempt and check_timer_text and not panel_open:
                panel_open = self.countdown_text_visible(image)
            try:
                if panel_open:
                    self.vision.board_position(image)
                    self.log(f'{batch}后确认有面板，关闭后重新定位地块。')
                    image = self.dismiss_garden_overlay()
                    if check_timer_text and self.countdown_text_visible(image):
                        raise FarmNeedsReview('上一次点击的倒计时仍未关闭，已保留待确认记录。')
                    check_timer_text = panel_open = False
                return self.vision.plot_points(image)
            except GardenPositionUnavailable as exc:
                size = getattr(image, 'size', None)
                if attempt:
                    if panel_open or self.navigation(self.vision.bgr(image), 'go_space')[1] is None:
                        raise PostBatchGardenUnavailable(batch, exc) from exc
                    self.log(f'{batch}后地块仍无法确认（截图 {size}）：{exc} '
                             '复位后重新定位，不重发批量点击。')
                    try:
                        image = self.detect_daily_grid(self.reset_garden(image))
                        if list(self.vision.grid) != expected:
                            raise FarmNeedsReview('复位后地块与本轮记录不一致，已保留待确认记录。')
                        return self.vision.plot_points(image)
                    except GardenPositionUnavailable as reset_error:
                        raise PostBatchGardenUnavailable(batch, reset_error) from reset_error
                self.log(f'{batch}后暂未确认地块（截图 {size}）：{exc} 等待动画后重新截图。')
            self.wait(.75)
            image = self.transition_screenshot()
            previous_state = None
            clock = self.vision.countdown_popup_score(image)

    def recover_garden_page(self, step, launched_here=False):
        """花园定位失败时别干等：背包/面板挡住就按返回，跑到负一屏就回桌面重开。

        这两种情况前台 bundle 仍然是鸿蒙星空（或桌面），原来的循环只会每 2 秒
        重拍一张同样的画面，直到 40 秒超时，看起来像「定位坏了」。

        launched_here：本轮是脚本自己刚拉起的元服务。新开的元服务不会带背包/图鉴/
        好友/负一屏遮挡，此时按返回只会把应用退掉，白白多一轮「关了再开」。所以
        刚拉起时先只静置重拍，把返回键留给第二次恢复。
        """
        device = self.device
        try:
            if step == 1:
                if launched_here:
                    self.log('元服务是刚拉起的，画面无面板，先静置重拍再定位（不按返回）。')
                    self.wait(1.5)
                    return True
                self.log('花园被面板挡住，发送返回键关闭面板后重新定位。')
                device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Back')
                self.wait(1.5)
                return True
            if step == 2:
                if launched_here:
                    self.log('重拍后仍无法定位，发送返回键关闭可能的面板。')
                    device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Back')
                    self.wait(1.5)
                    return True
                self.log('返回键后仍未恢复，回桌面重新打开鸿蒙星空。')
                device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Home')
                self.wait(1)
                try:
                    device.start_star_service()
                except FarmDeviceLocked:
                    raise
                except Exception as exc:
                    self.log(f'重新打开元服务未成功：{exc}')
                self.wait(3)
                return True
        except FarmStopped:
            raise
        except Exception as exc:
            self.log(f'页面恢复动作失败：{exc}')
        return False

    def close_overlay(self, image, force=False):
        self.vision.board_position(image)
        basket, bar = self.vision.overlay_scores(image)
        clock = self.vision.countdown_popup_score(image)
        if not force and basket < .80 and bar < .72 and clock < .80:
            return image
        self.log(f'检查界面：篮子 {basket:.3f}，作物栏 {bar:.3f}，倒计时图标 {clock:.3f}；关闭残留面板。')
        image = self.dismiss_garden_overlay(from_popup=clock >= .80)
        self.vision.board_position(image)
        self.log('已确认回到花园操作画面。')
        return image

    def dismiss_garden_overlay(self, from_popup=False):
        self.click((790, 500))
        self.wait(1.0)
        for attempt in range(3 if self.slow_mode_enabled() else 1):
            if attempt:
                self.wait(.6)
            image = self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
            basket, bar = self.vision.overlay_scores(image)
            clock = self.vision.countdown_popup_score(image)
            # 作物弹窗和作物栏互斥：从弹窗收面板时，只要弹窗和收获篮都不在了就算收干净，
            # 别让首页底栏被作物栏模板误判成「没关」（实测会到 0.800）。
            if basket < .80 and clock < .80 and (bar < .72 or from_popup):
                return image
        raise FarmNeedsReview(f'无法确认面板已关闭（篮子 {basket:.3f}，作物栏 {bar:.3f}），请检查手机。')

    def locate_open_garden(self, image, *, recover_basket=False):
        try:
            self.vision.board_position(image)
            return image
        except GardenPositionUnavailable as error:
            self.log(f'花园定位检查：{error}')
            if self.navigation(self.vision.bgr(image), 'go_space')[1] is not None:
                return self.reset_garden(image)
            if self.is_reward_popup(image):
                raise FarmNeedsReview('检测到“图鉴等级奖励”弹窗，暂未确认花园位置。') from error
            if not recover_basket:
                raise
            basket, bar = self.vision.overlay_scores(image)
            label = self.vision.harvest_label_score(image)
            if basket < .95 or bar >= .72 or label < .92:
                raise
        self.log('已确认鸿蒙星空的收获篮和“可收获”标签，先关闭面板，再重新定位地块。')
        try:
            image = self.dismiss_garden_overlay()
        except FarmNeedsReview as error:
            raise GardenPositionUnavailable(str(error)) from error
        return self.locate_open_garden(image)

    def _leave_negative_screen(self) -> bool:
        """熄屏唤醒后停在负一屏时，Home 键经常被负一屏吞掉，先左划翻回桌面首页。

        负一屏在最左边，手指从右往左划（也就是「左划」）才是往首页翻；
        划完用前景应用确认，确认不到也不当失败，让调用方按 Home 兜底。
        """
        for attempt in range(2):
            try:
                self.swipe((1150, 1380), (170, 1380), 500, reference=REFERENCE_SIZE)
                self.wait(.8)
            except Exception as exc:
                self.log(f'左划退出负一屏失败：{exc}')
                return False
            try:
                bundles = self.device.foreground_bundles()
            except Exception:
                return True
            if 'com.ohos.sceneboard.desktop' in bundles:
                self.log('已左划返回桌面首页。')
                return True
            self.log(f'第 {attempt + 1} 次左划后仍不在桌面首页，继续翻。')
        return False

    def prepare_garden(self):
        self.phase = 'prepare_garden'
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        self.last_image = None
        self.last_capture_started = None
        self.log('正在检查手机界面和花园位置。')
        if self.auto_open and self.overlay_when_star_closed:
            try:
                state = self.device.set_overlay_visibility(False)
                self.log(f'星空打开前悬浮窗：{state}；准备检查并打开鸿蒙星空。')
            except Exception as exc:
                self.log(f'悬浮窗临时隐藏未确认：{exc}；继续检查鸿蒙星空。')
        launched_here = False
        if self.auto_open:
            try:
                current = self.device.foreground_bundles()
            except FarmDeviceLocked:
                raise
            except Exception as exc:
                # 某些第三方应用（购物、视频）的界面读不到 focused root，dump 不出前台，
                # 这不是锁屏也不是致命错误：按「星空不在前台」处理，直接拉起元服务。
                self.log(f'无法确认前台应用（{exc}），按星空不在前台处理并尝试拉起。')
                current = set()
            if STAR_BUNDLE not in current:
                self.log('鸿蒙星空不在前台，尝试打开其元服务。')
                try: self.device.start_star_service()
                except FarmDeviceLocked:
                    raise
                except Exception as exc: self.log(f'直接启动未成功，将检查桌面卡片：{exc}')
                else: launched_here = True
                current = None
            else:
                self.log('已检测到鸿蒙星空在前台。')
            deadline = time.monotonic() + 40
            card_attempted = False
            last_boundary_error = None
            recoveries = 0
            while time.monotonic() < deadline:
                if current is None:
                    try:
                        current = self.device.foreground_bundles()
                    except FarmDeviceLocked:
                        raise
                    except Exception as exc:
                        self.log(f'前台应用检查暂未成功：{exc}')
                        current = set()
                if STAR_BUNDLE in current:
                    image = self.transition_screenshot()
                    try:
                        image = self.locate_open_garden(image, recover_basket=True)
                    except GardenPositionUnavailable as exc:
                        last_boundary_error = exc
                        if self.last_image is not image:
                            # Recovery was already attempted on the original frame.
                            raise
                        # 背包/面板/负一屏：先做一次页面恢复，别只会重拍
                        if recoveries < 3 and self.recover_garden_page(
                                recoveries + 1, launched_here=launched_here):
                            recoveries += 1
                            current = None
                            continue
                    else:
                        break
                elif not card_attempted and (not current or any('sceneboard' in b for b in current)):
                    card_attempted = True
                    if getattr(self.device, 'garden_capture', None) is not None:
                        raise CaptureUnavailable('未能自动打开鸿蒙星空。请打开花园后重新启动种植。')
                    # 负一屏也落在 sceneboard 上，先回桌面首页再找卡片。
                    if not current or 'com.ohos.sceneboard.desktop' not in current:
                        self.log('当前不在桌面首页（可能在负一屏），先左划退出负一屏。')
                        if not self._leave_negative_screen():
                            self.log('左划没回到桌面，改用 Home 键兜底。')
                            try:
                                self.device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Home')
                                self.wait(1)
                            except Exception as exc:
                                self.log(f'回桌面失败：{exc}')
                    # Check the current screen dimensions before using desktop card bounds.
                    self.screenshot()
                    try:
                        card = self.device.desktop_star_card()
                        if not card:
                            self.log('当前桌面未见星空卡片，尝试返回桌面首页。')
                            self.device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Home')
                            self.wait(1)
                            card = self.device.desktop_star_card()
                        if card and 'com.ohos.sceneboard.desktop' in self.device.foreground_bundles():
                            self.log('已确认桌面上的鸿蒙星空卡片，尝试打开。')
                            self.device.click(*card)
                            launched_here = True
                        elif not card:
                            raise FarmStopped('桌面未找到鸿蒙星空卡片，请放置到桌面首页或手动打开。')
                    except FarmStopped:
                        raise
                    except Exception as exc:
                        raise FarmStopped(f'检查或打开桌面星空卡片失败：{exc}') from exc
                if STAR_BUNDLE in current:
                    self.log('鸿蒙星空已在前台，2 秒后重新定位花园。')
                else:
                    self.log('等待鸿蒙星空进入前台，2 秒后重新检查。')
                current = None
                self.wait(2)
            else:
                if self.last_image is None:
                    try:
                        self.screenshot()
                    except Exception as exc:
                        self.log(f'花园打开超时后无法取得诊断截图：{exc}')
                if last_boundary_error is not None:
                    raise GardenPositionUnavailable(
                        f'鸿蒙星空已进入过前台，但花园定位超时。{last_boundary_error} 请手动回到自己的花园并关闭面板。'
                    ) from last_boundary_error
                raise FarmStopped('已尝试打开星空，但未确认进入前台；请检查锁屏、登录或手机界面。')
        else:
            image = self.locate_open_garden(self.transition_screenshot())
        image = self.close_overlay(image)
        if isinstance(self.vision, FarmVision) and self.vision.last_adaptive_image is image:
            layout = self.vision.calibrated_board.layout
            self.log(f'已按当前画面确认花园布局，地块步长为 ({layout.dx:.1f}, {layout.dy:.1f})。')
        return image

    def phone_point(self, pos, reference=VIRTUAL):
        size = getattr(self.device, 'screen_size', None)
        return map_point(pos, reference, size if isinstance(size, tuple) else REFERENCE_SIZE)

    def swipe(self, start, end, speed, reference=VIRTUAL):
        points = (*self.phone_point(start, reference), *self.phone_point(end, reference))
        self.garden_input((points[:2], points[2:]), 'shell', 'uitest', 'uiInput', 'swipe',
                          *(str(value) for value in points), str(speed))

    def garden_input(self, points, *args, **kwargs):
        if callable(getattr(type(self.device), 'garden_input', None)):
            return self.device.garden_input(points, *args, **kwargs)
        return self.device.command(*args, **kwargs)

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
                    if self.phase == 'sow':
                        target = self.confirm_seed(image)
                    else:
                        target = self.vision.basket_position(image)
                    if target is None or abs(target[0]-pos[0]) > 12 or abs(target[1]-pos[1]) > 12:
                        raise FarmStopped('批量点击中界面或目标发生变化，请检查手机。')
                self.click_batch_on_device(pos, min(MAX_DEVICE_BATCH, count-offset), on_attempt)
            return count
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
        return len(durations)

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
            output = self.garden_input(((x, y),), *args, timeout=15 + count * (interval_ms / 1000 + 1))
            events = re.findall(r'(?mi)^[ \t]*touch (down|up)[ \t]+(\d+)[ \t]+(\d+)[ \t\r]*$', output)
            expected = [(action, str(x), str(y)) for _ in range(count) for action in ('down', 'up')]
            downs = sum(action == 'down' for action, _, _ in events)
            ups = sum(action == 'up' for action, _, _ in events)
            if events != expected:
                raise RuntimeError(f'手机端返回按下/抬起 {downs}/{ups} 次，次数、顺序或坐标与预期不一致。')
        except CaptureUnavailable:
            raise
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
        """读作物弹窗的剩余时间。

        弹窗是米白卡片，位置跟着点到的地块上下左右乱跑（实测同一台机器能从
        y=1431 跳到 y=1038），写死裁剪框必然读不到；先按颜色找到卡片，再只读
        卡片下半部分的倒计时行。
        """
        frame = cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)
        box = self.vision.popup_box(frame)
        if box is not None:
            left, top, right, bottom = box
            band_top = top + int((bottom - top) * .52)
            band = Image.fromarray(cv2.cvtColor(frame[band_top:bottom, left:right], cv2.COLOR_BGR2RGB))
            band = band.resize((band.width * 6, band.height * 6), Image.Resampling.LANCZOS)
            gray = np.asarray(band.convert('L'))
            _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            if binary.mean() < 128:
                binary = 255 - binary
            text = self.device.recognize(Image.fromarray(binary), 'farm_popup_digits', 'eng', '7',
                                        whitelist='0123456789:')
            found = re.search(r'\d{1,2}:\d{2}:\d{2}', re.sub(r'\s+', '', text or ''))
            if found:
                return found.group(0)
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



    def calibrate_seedbar(self, image):
        """读不出作物栏时，由管理员配置的视觉模型给范围，再按当前画面复核。

        本地 llama.cpp 模型在 2 核 ARM 上冷启动要 45~180 秒，比一整轮种植还慢，
        已彻底弃用；没配视觉模型 API 就直接跳过，不碰手机。
        """
        positions = getattr(self.vision, 'seedbar_positions', None)
        if positions is None:
            return None
        session = getattr(self, 'session', None)
        if self.seedbar_model_attempted or getattr(session, 'seedbar_model_attempted', False):
            return None
        try:
            import vision_api
        except Exception as exc:  # 桌面端没有 webapp，按未配置处理
            self.log(f'视觉模型不可用，跳过作物栏校准：{exc}')
            return None
        if not vision_api.configured():
            self.log('未配置视觉模型 API，跳过作物栏校准')
            return None
        self.seedbar_model_attempted = True
        if session is not None:
            session.seedbar_model_attempted = True
        size = getattr(self.device, 'screen_size', image.size)
        context = f'作物栏（{size[0]}×{size[1]}）'
        hint = '请在自己的花园点击空地打开作物栏，关闭遮挡后重试。'
        try:
            preview = image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)
            candidate = suggest_tray(preview, propose=vision_api.propose_seedbar)
            frame = self.vision.bgr(image)
            tray = (verified_tray(frame, candidate) or refine_tray(frame, candidate)) if candidate is not None else None
            if tray is not None:
                if self.stop.is_set():
                    raise FarmStopped('已暂停。')
                fresh = self.screenshot()
                confirmed = verified_tray(self.vision.bgr(fresh), tray) if fresh.size == image.size else None
                if (confirmed is not None and all(abs(a - b) <= 12 for a, b in zip(tray, confirmed)) and
                        self.vision.basket_position(fresh) is None and
                        self.vision.countdown_popup_score(fresh) < .80):
                    positions.save(tray=confirmed)
                    self.log(f'{context}：视觉模型给出的范围已复核并保存 {confirmed}。')
                    return fresh
        except (OSError, ValueError) as exc:
            self.log(f'{context}：校准失败。{exc} {hint}')
            return None
        self.log(f'{context}：视觉模型给出的范围未通过当前画面复核。{hint}')
        return None

    def device_seed_path(self):
        positions = getattr(self.vision, 'seedbar_positions', None)
        return seed_template_path(positions, self.crop_name) if positions is not None else None

    def selected_seed(self, image):
        path = self.device_seed_path()
        if path is not None:
            try:
                stamp = path.stat().st_mtime_ns
                old_path, old_stamp, template = self.device_seed
                if (path, stamp) != (old_path, old_stamp):
                    with Image.open(path) as sample:
                        template = cv2.cvtColor(np.asarray(sample.convert('RGB')), cv2.COLOR_RGB2BGR)
                    self.device_seed = path, stamp, template
                return self.vision.seed_position(image, template)
            except OSError:
                pass
        return self.vision.seed_position(image, self.seed_template) if self.seed_template is not None else None

    def confirm_seed(self, image):
        if self.vision.seedbar_visible(image):
            return self.selected_seed(image)
        return None

    def crop_position(self, image):
        # Search the current page first, then both directions. Never guess an icon.
        self.seedbar_before_slide = None
        self.seedbar_slid = False
        self.phase = 'select_seed'
        for direction in (0, *([-1] * 8), *([1] * 16)):
            if direction:
                # Keep substantial overlap so an icon clipped at an edge can
                # become fully visible on a subsequent frame.
                x1, x2 = (550, 350) if direction < 0 else (350, 550)
                offset = self.vision.seedbar_offset(image) if isinstance(self.vision, FarmVision) else (0, 0)
                if offset is None:
                    refreshed = self.calibrate_seedbar(image)
                    if refreshed is not None:
                        image = refreshed
                        offset = self.vision.seedbar_offset(image)
                    if offset is None:
                        raise SeedBarUnavailable('无法确认作物栏的滑动范围。请关闭遮挡，并在自己的花园点击空地重新打开作物栏。')
                dx, dy = offset
                speed = self.live_setting('seedbar_scroll_speed', self.seedbar_scroll_speed)
                self.seedbar_before_slide = image
                self.swipe((x1+dx, 1710+dy), (x2+dx, 1710+dy), speed)
                self.wait(.7)
                image = self.transition_screenshot(focus=SEEDBAR_AREA)
                self.seedbar_slid = True
            # 只补拍一次：0.3 秒短于界面动画，重试两次基本是白拍，等待放宽到 0.6 秒更划算。
            for attempt in range(2):
                if self.vision.seedbar_visible(image):
                    break
                if attempt == 0:
                    self.log('暂未确认作物选择栏，停止滑动并重新截图复核。')
                    self.wait(.6)
                    image = self.transition_screenshot(focus=SEEDBAR_AREA)
            else:
                refreshed = self.calibrate_seedbar(image)
                if refreshed is None:
                    raise SeedBarUnavailable('未识别到作物选择栏。请关闭遮挡，并在自己的花园点击空地确认作物栏。')
                image = refreshed
            pos = self.selected_seed(image)
            if pos:
                self.seedbar_before_slide = None
                return pos, image
        raise SeedBarUnavailable(f'未找到预选作物“{self.crop_name}”，请检查作物栏和种子数量。图标换样式时，请使用「从手机作物栏采集图标」。')

    def inspect_plot(self, image, phase):
        """Probe the central plot, with one recovery probe if its response is unclear."""
        self.phase = 'inspect'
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
            try:
                return self.probe_plot(points, index, phase, 'inspect')
            except PlotResponseUnconfirmed:
                if attempt:
                    raise
                points = self.recover_plot_points(self.last_image, expected)
                if points is None:
                    raise

    def probe_plot(self, points, index, label, phase):
        self.phase = phase
        point = points[index]
        self.log(f'{label}：点击第 {index+1}/{len(points)} 块地，坐标 {point}。')
        self.click(point)
        self.wait(.8)
        return self.read_plot_response()

    def inspect_batch(self, image, batch):
        """Verify separated plots before clearing the pending operation."""
        _, image, _ = self.inspect_batch_samples(image, batch)
        return image

    def inspect_batch_samples(self, image, batch=None):
        expected = list(self.vision.grid)
        if batch is None:
            phase, label, valid = 'inspect', '恢复前抽查', None
        else:
            phase = 'verify_harvest' if batch == '收获' else 'verify_sow'
            label = PHASE_LABELS[phase]
            valid = ('empty',) if batch == '收获' else ('growing', 'mature')
        preparation_label = batch or '恢复抽查'
        # 收获误判代价低（重收一次），抽查 1 块即可；播种误判会白等一整个周期，仍查 2 块。
        hard_check = batch in (None, '播种')
        sample_count = min(2 if hard_check else 1, len(expected))
        self.phase = phase
        points = self.prepare_batch_probe(image, preparation_label, expected)
        cx = sum(x for x, _ in points) / len(points)
        cy = sum(y for _, y in points) / len(points)
        by_center = sorted(range(len(points)), key=lambda i: (points[i][0]-cx)**2 + (points[i][1]-cy)**2)
        first = by_center[0]
        indices = [first]
        if sample_count == 2:
            row, col = expected[first]
            # Prefer a separation of at least two grid steps without favoring the corners.
            indices.append(max(by_center[1:], key=lambda i: min(
                4, (expected[i][0]-row)**2 + (expected[i][1]-col)**2)))
        maturities = []
        previous_state = None
        for checked, index in enumerate(indices):
            if checked:
                points = self.prepare_batch_probe(image, preparation_label, expected, previous_state=previous_state)
            try:
                state, image, basket = self.probe_plot(points, index, label, phase)
            except PlotResponseUnconfirmed:
                points = self.recover_plot_points(self.last_image, expected)
                if points is None:
                    raise
                state, image, basket = self.probe_plot(points, index, f'{label}复查', phase)
            if valid is None and previous_state is not None and state != previous_state:
                raise FarmBatchConflict('恢复前抽查发现地块状态不一致，未开始新的批量操作。')
            if valid is not None and state not in valid:
                actual = {'empty': '为空地', 'growing': '尚未成熟', 'mature': '已成熟'}[state]
                raise FarmBatchConflict(f'{label}未通过（{checked}/{sample_count} 符合预期）：第 {index+1} 块{actual}。'
                                        '不会重复点击或继续下一步。')
            previous_state = state
            if state == 'growing':
                maturities.append(self.observed_maturity_at)
        if maturities:
            self.observed_maturity_at = max(maturities)
        elif batch == '播种':
            self.observed_maturity_at = time.time() + 2
        if batch is not None:
            result_label = '为空地' if batch == '收获' else '已有作物'
            self.log(f'{batch}抽查 {sample_count}/{sample_count} 块{result_label}。')
        return state, image, basket

    def recover_plot_points(self, image, expected):
        self.log('首次抽查未确认，检查是否可以恢复花园并重新抽查；不重放批量操作。')
        clock = self.vision.countdown_popup_score(image)
        frame = self.vision.bgr(image)
        entry = self.navigation(frame, 'go_space')[0]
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
            image = self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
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
            if attempt == 2 and not bar and basket is None and clock < .80 and self.phase != 'verify_sow':
                refreshed = self.calibrate_seedbar(image)
                if refreshed is not None:
                    self.log('点击结果：已校准作物栏，确认抽查地块为空地。')
                    return 'empty', refreshed, None
            self.log(f'点击响应未确认（{attempt+1}/3）：作物栏={bar}，篮子={basket is not None}，倒计时图标={clock:.3f}。')
            if attempt < 2:
                self.wait(.5)
        detail = f'（倒计时识别失败：{last_ocr_error}）' if last_ocr_error is not None else ''
        raise PlotResponseUnconfirmed(f'点击地块后无法确认倒计时、收获篮或作物栏{detail}，请检查诊断图。')

    def run_cycle(self):
        self.seedbar_model_attempted = False
        self.shot_count = 0
        self.shot_seconds = 0.0
        # An interrupted cycle may already have changed the batch.
        maturity_path = self.data / 'farm_maturity.json'
        maturity_path.unlink(missing_ok=True)
        try:
            harvested, planted = self._run_cycle()
        finally:
            if self.shot_count:
                self.log(f'本轮共截图 {self.shot_count} 张，耗时 {self.shot_seconds:.1f} 秒。')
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
        self.seedbar_before_slide = None
        pending_path = self.data / 'farm_pending.json'
        resume = self.resume_current_garden
        try:
            image = self.prepare_garden()
            path = self.device_seed_path()
            if self.seed_template is None and (path is None or not path.is_file()):
                raise SeedBarUnavailable('当前设备尚未配置预选种子的图标，请使用「从手机作物栏采集图标」。')
            image = self.detect_daily_grid(image)
            count = len(self.vision.grid)
            if not 1 <= count <= MAX_DEVICE_BATCH:
                raise FarmNeedsReview('已解锁地块数量无效。')
        except (FarmNeedsReview, GardenPositionUnavailable) as exc:
            if resume:
                raise FarmBatchConflict(f'恢复前无法确认花园或地块：{exc}') from exc
            raise
        self.log(f'已确认 {count} 块已解锁地块；点击抽查状态，不按作物颜色或外观分类。')
        pending_phase = None
        obsolete_pending = False
        if pending_path.exists() and not resume:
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
        if resume:
            try:
                state, image, basket = self.inspect_batch_samples(image)
                if state == 'growing':
                    self.close_overlay(image, force=True)
            except FarmBatchConflict:
                raise
            except (FarmNeedsReview, GardenPositionUnavailable) as exc:
                raise FarmBatchConflict(f'恢复前无法确认当前地块状态：{exc}。') from exc
            if self.stop.is_set():
                raise FarmStopped('已暂停。')
            self.clear_pending()
            self.resume_current_garden = False
            self.log('已按当前花园状态结束旧批次，根据本轮抽查结果继续。')
        elif pending_phase and not obsolete_pending:
            self.pending_phase = pending_phase
            image = self.inspect_batch(image, pending_phase)
            self.log(f'已抽查上次{pending_phase}结果，不重发原批次。')
            if pending_phase == '播种':
                self.record_planting(confirmed=True)
                self.clear_pending()
                self.close_overlay(image, force=True)
                return 0, 0
            self.clear_pending()
            state, basket = 'empty', None
        else:
            state, image, basket = self.inspect_plot(image, '检查本批状态')
            if obsolete_pending:
                self.clear_pending()
                self.log('作物设置或已确认地块已变化，已清除旧批次记录，按当前地块的点击结果继续。')
        if state == 'growing':
            if not resume:
                self.close_overlay(image, force=True)
            self.log('本批尚未成熟，本轮只读取游戏剩余时间，不收获或播种。')
            return 0, 0
        harvested = planted = 0
        if state == 'mature':
            self.phase = 'harvest'
            self.log(f'按同一批次的 {count} 块地连续点击收获篮 {count} 次。')
            self.mark_pending('收获')
            harvested = self.click_batch(basket, count)
            self.log(f'收获触摸回执 {harvested}/{count}。')
            image = self.inspect_batch(self.transition_screenshot(), '收获')
            state = 'empty'
            self.clear_pending()
        if state == 'empty':
            position, image = self.crop_position(image)
            if getattr(self, 'seedbar_slid', False):
                # 只有滑动过作物栏才需要重拍核对；没滑时这一帧刚确认过种子图标，别重复拍。
                image = self.screenshot()
            current = self.confirm_seed(image)
            if current is None or any(abs(a - b) > 8 for a, b in zip(position, current)):
                raise FarmNeedsReview('暂未确认作物栏或预选种子。')
            position = current
            self.phase = 'sow'
            self.log(f'已确认预选种子，按同一批次播种 {count} 次：{self.crop_name}。')
            self.mark_pending('播种')
            self.record_planting(confirmed=False)
            planted = self.click_batch(position, count)
            self.log(f'播种触摸回执 {planted}/{count}。')
            image = self.inspect_batch(self.transition_screenshot(), '播种')
            self.record_planting(confirmed=True)
            self.clear_pending()
            self.close_overlay(image, force=True)
            if planted:
                # 播种后施肥：Web 端按开关覆盖，桌面端默认不动。
                # 直接复用关面板那一帧，不要再拍一张。
                self.fertilize_if_needed(self.last_image)
        self.log(f'本轮结束：收获触摸 {harvested} 次，播种触摸 {planted} 次；结果按同批次抽查。')
        return harvested, planted

    def fertilize_if_needed(self, image=None):
        """播种后自动施肥，默认不做；Web 端按「自动施肥」开关覆盖。"""
        return False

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
