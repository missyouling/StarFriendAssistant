"""Garden order recognition and device-side submission."""
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

from diagnostics import diagnostic_chinese_font, draw_match_label, save_diagnostic
from farm import FarmRunner, FarmStopped, MAX_DEVICE_BATCH
from page_positions import REFERENCE_SIZE, around, locate_template, normalized

PANEL_LIST = (148, 702, 1130, 2390)
TITLE_CENTER = (635, 548)
CLOSE_CENTER = (1085, 612.5)
ORDER_SCALES = (.70, .74, .78, .82, .84, .86, .88, .90, .92, .94, .96, .98,
                1., 1.02, 1.04, 1.06, 1.08, 1.10, 1.13, 1.16, 1.19, 1.22, 1.26, 1.30, 1.35, 1.40)
ROW_HEIGHT = 309
SCROLL_STEP = 174
ORDER_SCROLL_SPEED = 500
ORDER_SCROLL_SPEED_RANGE = (250, 1000)
ORDER_CLICK_INTERVAL_MS = 600
TIMER_SETTLE_SECONDS = 5


MATCH_LABELS = {
    'entry': '订单入口', 'timer': '订单倒计时', 'ready': '可查看订单气泡',
    'panel': '订单面板标题', 'close': '关闭按钮', 'refreshing': '订单刷新中', 'submit': '提交按钮',
}


class OrderViewUnavailable(FarmStopped):
    """Order state is unreadable before any action was taken on this view."""


class OrderScrollUnconfirmed(FarmStopped):
    """The list's displacement is unclear, so its row count cannot be used."""


class OrderPanelBlocked(FarmStopped):
    """The order UI could not be restored safely for another garden task."""


class OrderScrollPanelUnavailable(OrderScrollUnconfirmed, OrderPanelBlocked):
    """The panel was not visible in a usable post-swipe frame."""


@dataclass(frozen=True)
class OrderCount:
    ready: int
    refreshing: int

    @property
    def total(self):
        return self.ready + self.refreshing


@dataclass(frozen=True)
class OrderPanelLayout:
    title: tuple
    close: tuple
    scale_x: float
    scale_y: float

    def point(self, x, y):
        return (round((self.title[0] + self.title[2]) / 2 + (x - TITLE_CENTER[0]) * self.scale_x),
                round((self.title[1] + self.title[3]) / 2 + (y - TITLE_CENTER[1]) * self.scale_y))


class OrderVision:
    def __init__(self, assets):
        self.templates = {}
        self.positions = None
        self.last_frame = None
        self.last_layout = None
        self.last_title = None
        self.evidence_frame = None
        self.evidence = {}
        for name in ('entry', 'timer', 'ready', 'panel', 'close', 'refreshing', 'submit'):
            with Image.open(assets / (name + '.png')) as source:
                self.templates[name] = np.asarray(source.convert('RGB'))

    @staticmethod
    def frame(image):
        return np.asarray(normalized(image.convert('RGB'), REFERENCE_SIZE))

    def find(self, frame, name, region, threshold=.84):
        hit = locate_template(frame, self.templates[name], region, threshold)
        return hit[1] if hit else None

    def match(self, frame, name, region, threshold, scales=(1.,)):
        if self.evidence_frame is not frame:
            self.evidence_frame = frame
            self.evidence = {}
        evidence = {}
        hit = locate_template(frame, self.templates[name], region, threshold, scales, evidence=evidence)
        self.evidence.setdefault(name, []).append(evidence)
        return hit[1] if hit else None

    def find_anchor(self, frame, name, threshold, reference_region, wide_region):
        height, width = frame.shape[:2]
        cached = self.positions.box(name) if self.positions is not None else None
        if cached:
            base_h, base_w = self.templates[name].shape[:2]
            sx, sy = (cached[2] - cached[0]) / base_w, (cached[3] - cached[1]) / base_h
            if .65 <= sx <= 1.45 and .65 <= sy <= 1.45:
                nearby = around(cached, 115, (width, height))
                hit = self.match(frame, name, nearby, threshold,
                                 ((sx, sy), (sx * .94, sy * .94), (sx * 1.06, sy * 1.06)))
                if hit:
                    return hit
        hit = self.match(frame, name, reference_region, threshold)
        if hit:
            return hit
        hit = self.match(frame, name, reference_region, threshold,
                         (.90, .94, .96, .98, 1.02, 1.04, 1.07, 1.14))
        return hit or self.match(frame, name, wide_region, threshold, ORDER_SCALES)

    def entry(self, frame):
        box = self.find_anchor(frame, 'entry', .84, (530, 1010, 1170, 1690),
                               (0, frame.shape[0]//5, frame.shape[1], frame.shape[0]*4//5))
        if box is not None and self.positions is not None:
            self.remember(entry=box)
        return box

    def remember(self, **boxes):
        try:
            self.positions.save(**boxes)
        except OSError:
            # The live match still applies when the cache cannot be written.
            pass

    def detect_panel(self, frame):
        height, width = frame.shape[:2]
        title = self.find_anchor(frame, 'panel', .89, (360, 400, 900, 690),
                                 (0, 80, width, height*3//5))
        self.last_title = title
        if title is None:
            return None
        template_h, template_w = self.templates['panel'].shape[:2]
        sx, sy = (title[2]-title[0])/template_w, (title[3]-title[1])/template_h
        x = (title[0]+title[2])/2 + (CLOSE_CENTER[0]-TITLE_CENTER[0])*sx
        y = (title[1]+title[3])/2 + (CLOSE_CENTER[1]-TITLE_CENTER[1])*sy
        radius_x, radius_y = round(135*sx), round(145*sy)
        roi = (max(0, round(x)-radius_x), max(0, round(y)-radius_y),
               min(width, round(x)+radius_x), min(height, round(y)+radius_y))
        if roi[2] <= roi[0] or roi[3] <= roi[1]:
            return None
        close = self.match(frame, 'close', roi, .89,
                           ((sx, sy), (sx*.93, sy*.93), (sx*1.07, sy*1.07)))
        if close is None:
            return None
        # The distance between anchors constrains scale more precisely than rounded template dimensions.
        scale_x = ((close[0]+close[2]-title[0]-title[2])/2) / (CLOSE_CENTER[0]-TITLE_CENTER[0])
        if not .89*sx <= scale_x <= 1.11*sx or abs((close[1]+close[3])/2-y) > 38*sy:
            return None
        layout = OrderPanelLayout(title, close, scale_x, sy)
        left, top = layout.point(*PANEL_LIST[:2])
        right, bottom = layout.point(*PANEL_LIST[2:])
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            return None
        self.evidence['list'] = [dict(box=(left, top, right, bottom), accepted=True)]
        if self.positions is not None:
            self.remember(panel=title, close=close)
        return layout

    def panel_layout(self, frame):
        if self.last_frame is not frame:
            self.last_layout = self.detect_panel(frame)
            self.last_frame = frame
        return self.last_layout

    def panel(self, frame):
        layout = self.panel_layout(frame)
        return layout.title if layout else None

    def close(self, frame):
        layout = self.panel_layout(frame)
        return layout.close if layout else None

    def list_view(self, frame):
        layout = self.panel_layout(frame)
        if layout is None:
            raise OrderPanelBlocked('未能确认订单标题和关闭按钮的位置。')
        left, top = layout.point(*PANEL_LIST[:2])
        right, bottom = layout.point(*PANEL_LIST[2:])
        patch = frame[top:bottom, left:right]
        size = (PANEL_LIST[2]-PANEL_LIST[0], PANEL_LIST[3]-PANEL_LIST[1])
        return patch if patch.shape[:2] == size[::-1] else cv2.resize(patch, size, interpolation=cv2.INTER_LINEAR)

    def bubble(self, frame, entry):
        left, top, right, bottom = entry
        width, height = right-left, bottom-top
        if width <= 0 or height <= 0:
            return None, None
        frame_height, frame_width = frame.shape[:2]
        # The 3-D entrance supplies the search location. The bubble is a separate
        # overlay, so its horizontal and vertical scales can differ from the entrance.
        region = (max(0, left-round(.70*width)), max(0, top-round(7*height)),
                  min(frame_width, right+round(1.55*width)), max(0, top-round(1.4*height)))
        entry_h, entry_w = self.templates['entry'].shape[:2]
        sx, sy = width / entry_w, height / entry_h
        ready = self.find_bubble(frame, 'ready', region, .88, sx, sy)
        timer = None
        if self.evidence['ready'][-1]['ambiguous']:
            return None, None
        if ready is None:
            timer = self.find_bubble(frame, 'timer', region, .87, sx, sy)
            if timer is None and not self.evidence['timer'][-1]['ambiguous']:
                timer = self.find_bubble(frame, 'timer', region, .87, sx, sy, wide=True)
                if timer is None and not self.evidence['timer'][-1]['ambiguous']:
                    ready = self.find_bubble(frame, 'ready', region, .88, sx, sy, wide=True)
        if timer:
            left, top, right, bottom = timer
            height, width = self.templates['timer'].shape[:2]
            sx, sy = (right-left)/width, (bottom-top)/height
            crop = (left+round(12*sx), bottom, right-round(14*sx), min(frame_height, bottom+round(63*sy)))
            self.evidence['timer_digits'] = [dict(box=crop, accepted=True)]
            x1, y1, x2, y2 = crop
            return 'timer', frame[y1:y2, x1:x2]
        if ready:
            left, top, right, bottom = ready
            height, width = self.templates['ready'].shape[:2]
            x = left - round(106*(right-left)/width)
            y = top + round(97*(bottom-top)/height)
            if 0 <= x < frame_width and 0 <= y < frame_height:
                self.evidence.pop('timer', None)
                self.evidence['ready_touch'] = [dict(box=(x-5, y-5, x+5, y+5), accepted=True)]
                return 'ready', (x, y)
        return None, None

    def find_bubble(self, frame, name, region, threshold, sx, sy, *, wide=False):
        if not wide:
            nearby = ((1., 1.), (sx, sy), (sx*.94, sy*.94), (sx*1.06, sy*1.06),
                      (sx*.96, sy), (sx*1.04, sy), (sx, sy*.96), (sx, sy*1.04))
            return self.match(frame, name, region, threshold, dict.fromkeys(nearby))
        # Search fractional widths independently of height. The timer label is
        # long enough for a few pixels of stretch to change the match materially.
        widths = (.80, .86, .90, .94, .96, .98, 1., 1.02, 1.04, 1.07, 1.12, 1.20,
                  round(sx, 2), round(sx*.96, 2), round(sx*1.04, 2))
        heights = (.86, .94, .98, 1., 1.02, 1.06, 1.14, round(sy*.96, 2), round(sy, 2), round(sy*1.04, 2))
        scales = dict.fromkeys((x, y) for x in widths for y in heights
                               if .70 <= x <= 1.45 and .70 <= y <= 1.45 and .82 <= x/y <= 1.22)
        return self.match(frame, name, region, threshold, scales)

    def recognition_details(self, frame):
        if self.evidence_frame is not frame:
            return {}
        details = {}
        for name, attempts in self.evidence.items():
            # Prefer the accepted result or the rejected candidates that passed the threshold.
            details[name] = max(attempts, key=lambda item: (
                item['accepted'], item.get('ambiguous', False), item['score'] if item.get('score') is not None else -2))
        return details

    @staticmethod
    def marked_frame(frame, details):
        marked = Image.fromarray(frame)
        draw = ImageDraw.Draw(marked)
        font = diagnostic_chinese_font(20)
        regions = {item['roi'] for item in details.values() if item.get('roi')}
        for region in regions:
            draw.rectangle(region, outline='#55bfff', width=2)
        for name, item in details.items():
            if not item.get('box'):
                continue
            color = '#32ff70' if item['accepted'] else '#ff5555'
            box = item['box']
            draw.rectangle(box, outline=color, width=3)
            score = item.get('score')
            label = MATCH_LABELS.get(name, '识别项') if font else name
            if score is not None:
                label += f" {score:.3f}/{item['threshold']:.2f}"
            if item.get('ambiguous'):
                label += ' 候选不唯一' if font else ' ambiguous'
            draw_match_label(draw, box[:2], label, font, marked.width, color)
        return marked

    def rows(self, frame):
        view = self.list_view(frame)
        left_edge, top = PANEL_LIST[:2]
        rows = []
        for state, left, right, offset in (('submit', 688, 1100, -49),
                                            ('refreshing', 412, 840, 50)):
            template = self.templates[state]
            patch = view[:, left-left_edge:right-left_edge]
            scores = cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)
            while True:
                _, score, _, (_, y) = cv2.minMaxLoc(scores)
                if score < .87:
                    break
                center = top + y + template.shape[0]//2 + offset
                rows.append((center, state))
                scores[max(0, y-ROW_HEIGHT//3):y+ROW_HEIGHT//3+1] = -1
        return sorted(rows)

    SCROLL_BANDS = ((26, 62), (657, 689), (918, 944))
    SCROLL_ROWS = (46, 1608)

    def scroll_strip(self, frame):
        top, bottom = self.SCROLL_ROWS
        view = self.list_view(frame)[top:bottom]
        return np.concatenate([view[:, left:right] for left, right in self.SCROLL_BANDS], axis=1)

    def scroll_boxes(self, frame):
        layout = self.panel_layout(frame)
        if layout is None:
            return []
        x, y = PANEL_LIST[:2]
        top, bottom = self.SCROLL_ROWS
        return [(*layout.point(x+left, y+top), *layout.point(x+right, y+bottom))
                for left, right in self.SCROLL_BANDS]

    def scroll_match(self, old, new, direction, pitch):
        # Search below one row spacing. Equal dividers one full row apart
        # cannot establish which order row is actually on screen.
        margin = round(pitch * .95)
        score_floor = .89
        evidence = dict(shift=None, score=None, runner_up=None, limit=margin, threshold=score_floor)
        if min(float(old.std()), float(new.std())) < 3:
            return {**evidence, 'result': 'no_texture'}
        result = cv2.matchTemplate(old, new[margin:-margin], cv2.TM_CCOEFF_NORMED)[:, 0]
        window = result[margin-3:] if direction > 0 else result[:margin+4]
        offset = -3 if direction > 0 else -margin
        index = int(np.argmax(window))
        shift = index + offset
        score = float(window[index])
        distant = abs(np.arange(window.size) - index) > 12
        runner_up = float(window[distant].max())
        evidence.update(shift=shift, score=score, runner_up=runner_up)
        if score < score_floor:
            return {**evidence, 'result': 'low_score'}
        if abs(shift) >= margin-3:
            return {**evidence, 'result': 'search_limit'}
        if score - runner_up < .025:
            return {**evidence, 'result': 'ambiguous'}
        reverse = result[:margin-3] if direction > 0 else result[margin+4:]
        reverse_index = int(np.argmax(reverse))
        reverse_shift = reverse_index + (-margin if direction > 0 else 4)
        reverse_score = float(reverse[reverse_index])
        if reverse_score > score + .015:
            # Identical order rows can yield a stronger peak one row away.
            # Keep the directed match only near the requested travel. The
            # caller also checks the overlap and waits for the panel to settle.
            is_row_alias = (SCROLL_STEP * .55 <= abs(shift) <= SCROLL_STEP * 1.55 and
                            abs(abs(shift - reverse_shift) - pitch) <= pitch * .03)
            evidence.update(reverse_shift=reverse_shift, reverse_score=reverse_score, reverse_is_row_alias=is_row_alias)
            if not is_row_alias:
                return {**evidence, 'result': 'reverse'}
        return {**evidence, 'result': 'matched'}

    @staticmethod
    def row_pitch(rows):
        gaps = [b[0]-a[0] for a, b in zip(rows, rows[1:]) if 235 <= b[0]-a[0] <= 385]
        return float(np.median(gaps)) if gaps else ROW_HEIGHT

    @staticmethod
    def rows_overlap(before, after, shift):
        if min(len(before), len(after)) < 2:
            return True  # the edge strips are still required
        top, bottom = PANEL_LIST[1], PANEL_LIST[3]
        for rows, other, offset in ((before, after, shift), (after, before, -shift)):
            for y, _ in rows:
                expected = y - offset
                if top + 100 <= expected <= bottom - 100 and not any(abs(p-expected) <= 24 for p, _ in other):
                    return False
        return True

    def measure_scroll(self, before_strip, before_rows, current, current_strip, direction):
        match = self.scroll_match(before_strip, current_strip, direction, self.row_pitch(before_rows))
        if match['result'] == 'matched' and not self.rows_overlap(before_rows, self.rows(current), match['shift']):
            match['result'] = 'rows_disagree'
        return match


class GardenOrders:
    def __init__(self, runner, assets, publish, *, scroll_speed=ORDER_SCROLL_SPEED):
        self.runner = runner
        self.vision = OrderVision(assets)
        self.publish = publish
        self.scroll_speed = scroll_speed
        key = hashlib.sha256(str(runner.device.device).encode()).hexdigest()[:24]
        self.cache = runner.data / f'garden_orders_{key}.json'
        self.day = None
        self.count = None
        self.due = 0.
        self.uncertain_submission = False
        self.last_image = None
        self.last_frame = None
        self.scroll_failure = None
        self.load_today()

    def load_today(self):
        today = date.today().isoformat()
        if today == self.day:
            return
        self.day, self.count = today, None
        try:
            state = json.loads(self.cache.read_text(encoding='utf-8'))
            ready, refreshing = state['ready'], state['refreshing']
            if (type(ready) is int and type(refreshing) is int
                    and min(ready, refreshing) >= 0 and 1 <= ready+refreshing <= MAX_DEVICE_BATCH):
                self.uncertain_submission = state.get('pending') is True
                if state['day'] == today:
                    self.count = OrderCount(ready, refreshing)
        except (OSError, TypeError, ValueError, KeyError):
            pass
        self.status()

    def status(self, detail=''):
        count = self.count
        label = (f'订单总数 {count.total} · 最近清点时可提交 {count.ready}、刷新中 {count.refreshing}'
                 if count else '订单数量尚未清点')
        self.publish(f'{label} · {detail}' if detail else label)

    def save(self, count, pending=False):
        temp = self.cache.with_suffix('.tmp')
        temp.write_text(json.dumps({'day': self.day, 'ready': count.ready,
                                    'refreshing': count.refreshing, 'pending': pending}), encoding='utf-8')
        temp.replace(self.cache)
        self.count = count
        self.uncertain_submission = pending

    @staticmethod
    def center(box):
        return (box[0]+box[2])//2, (box[1]+box[3])//2

    def tap(self, pos):
        self.runner.click(pos, reference=REFERENCE_SIZE)

    def sync_positions(self):
        device = self.runner.device
        if isinstance(getattr(device, 'screen_size', None), tuple) and callable(getattr(device, 'page_positions', None)):
            self.vision.positions = device.page_positions('garden_orders')

    def capture(self, *, stabilize=True):
        started = time.monotonic()
        if isinstance(self.runner, FarmRunner):
            self.last_image = (self.runner.transition_screenshot() if stabilize else self.runner.screenshot())
            started = self.runner.last_capture_started
        else:
            self.last_image = self.runner.screenshot()
        self.sync_positions()
        self.last_frame = self.vision.frame(self.last_image)
        return self.last_frame, started

    def diagnostic(self, reason):
        failure = self.scroll_failure
        image = failure['after'] if failure else self.last_image
        if image is None:
            return
        try:
            path = save_diagnostic(image, self.runner.data, 'garden_orders')
            self.runner.log(f'花园订单诊断截图：{path}；原因：{reason}')
            frame = failure['frame'] if failure else self.last_frame
            if frame is None:
                frame = self.vision.frame(image)
            details = failure['matches'] if failure else self.vision.recognition_details(frame)
            report = dict(reason=str(reason), original_size=image.size,
                          reference_size=REFERENCE_SIZE, matches=details)
            if failure:
                before_path = path.with_name(path.stem + '_before.jpg')
                failure['before'].convert('RGB').save(before_path, 'JPEG', quality=90)
                report['scroll'] = {**failure['scroll'], 'before_image': before_path.name, 'after_image': path.name}
                self.runner.log(f'花园订单滑动前截图：{before_path}')
            path.with_suffix('.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            marked_path = path.with_name(path.stem + '_marked.jpg')
            self.vision.marked_frame(frame, details).save(marked_path, 'JPEG', quality=94)
            scores = '，'.join(f"{MATCH_LABELS.get(name, name)} {item['score']:.3f}/{item['threshold']:.2f}"
                              for name, item in details.items() if item.get('score') is not None)
            self.runner.log(f'花园订单诊断标注图：{marked_path}；{scores or "当前帧无匹配分数"}。'
                            '蓝框=搜索范围，绿框=通过，红框=未通过的最佳候选。')
        except Exception as exc:
            self.runner.log(f'保存花园订单诊断截图失败：{exc}')

    def panel_after_open(self):
        for attempt in range(3):
            frame, _ = self.capture()
            if self.vision.panel(frame):
                return frame
            if attempt < 2:
                self.runner.wait(.2)
        raise OrderPanelBlocked('打开花园订单后无法确认面板，请检查手机画面。')

    def close_panel(self, frame):
        close = self.vision.close(frame)
        if not self.vision.panel(frame) or close is None:
            raise OrderPanelBlocked('未能确认订单面板的关闭按钮。')
        self.tap(self.center(close))
        for attempt in range(3):
            frame, started = self.capture()
            if not self.vision.panel(frame) and self.vision.last_title is None and self.vision.entry(frame):
                return frame, started
            if attempt < 2:
                self.runner.wait(.2)
        raise OrderPanelBlocked('订单面板关闭后无法确认已回到花园。')

    def scroll(self, frame, direction):
        start, end = (1720, 1720-SCROLL_STEP) if direction > 0 else (1450, 1450+SCROLL_STEP)
        layout = self.vision.panel_layout(frame)
        if layout is None:
            raise OrderPanelBlocked('滚动前无法确认订单列表的位置。')
        before = self.last_image if frame is self.last_frame and self.last_image is not None else Image.fromarray(frame)
        before_boxes = self.vision.scroll_boxes(frame)
        before_strip = self.vision.scroll_strip(frame)
        before_rows = self.vision.rows(frame)
        pitch = self.vision.row_pitch(before_rows)
        speed = self.scroll_speed
        if isinstance(self.runner, FarmRunner):
            speed = self.runner.live_setting('order_scroll_speed', speed)
        if type(speed) is not int or not ORDER_SCROLL_SPEED_RANGE[0] <= speed <= ORDER_SCROLL_SPEED_RANGE[1]:
            speed = ORDER_SCROLL_SPEED
        self.runner.swipe(layout.point(627, start), layout.point(627, end), speed, reference=REFERENCE_SIZE)
        slow_mode = isinstance(self.runner, FarmRunner) and self.runner.slow_mode_enabled()
        if slow_mode:
            self.runner.wait(.6)
        previous_strip = None
        attempts = []
        for attempt in range(3):
            if attempt:
                self.runner.wait(.4 if slow_mode else .25)
            current, _ = self.capture(stabilize=False)
            if not self.vision.panel(current):
                attempts.append(dict(result='panel_unavailable'))
                previous_strip = None
                continue
            current_strip = self.vision.scroll_strip(current)
            match = self.vision.measure_scroll(before_strip, before_rows, current, current_strip, direction)
            stable = False
            if previous_strip is not None:
                settle = self.vision.scroll_match(previous_strip, current_strip, direction, pitch)
                stable = settle['result'] == 'matched' and abs(settle['shift']) <= 3 and settle['score'] >= .94
                match['settle'] = settle
            match['settled'] = stable
            previous_strip = current_strip
            shift = match['shift']
            if match['result'] == 'matched':
                # A short first displacement can still be an in-flight swipe.
                normal_step = SCROLL_STEP * .8 <= abs(shift) <= pitch * .67
                quick = (not slow_mode and attempt == 0 and match['score'] >= .94 and normal_step
                         and not match.get('reverse_is_row_alias'))
                if stable or quick:
                    return current, 0 if abs(shift) <= 3 else shift
            attempts.append(match)
        after_boxes = self.vision.scroll_boxes(current)
        details = self.vision.recognition_details(current)
        for i, box in enumerate(after_boxes, 1):
            details[f'scroll_strip_{i}'] = dict(roi=box)
        after = self.last_image if current is self.last_frame and self.last_image is not None else Image.fromarray(current)
        self.scroll_failure = dict(before=before, after=after, frame=current, matches=details,
                                   scroll=dict(direction=direction, speed=speed, row_pitch=pitch, attempts=attempts,
                                               before_regions=before_boxes, after_regions=after_boxes))
        if not after_boxes:
            raise OrderScrollPanelUnavailable('滚动后无法确认订单列表。')
        raise OrderScrollUnconfirmed('订单列表滚动位置无法确认，请重新清点。')

    def scan_rows(self, frame):
        # The game retains the previous scroll position when the panel opens.
        for _ in range(64):
            frame, shift = self.scroll(frame, -1)
            if not shift:
                break
        else:
            raise FarmStopped('未能确认花园订单列表顶部。')

        positions = {}
        distance = 0
        for _ in range(64):
            for y, kind in self.vision.rows(frame):
                position = distance + y
                same_row = next((prior for prior in positions if abs(prior-position) <= 75), None)
                if same_row is None:
                    positions[position] = kind
                elif positions[same_row] != kind:
                    raise FarmStopped('清点时订单正在刷新，请稍后重新清点。')
            frame, shift = self.scroll(frame, 1)
            if not shift:
                break
            distance += shift
        else:
            raise FarmStopped('未能确认花园订单列表底部。')
        # Every adjacent item should be a single row apart. A missed row
        # invalidates the count instead of silently lowering the click budget.
        rows = sorted(positions)
        if not 1 <= len(rows) <= MAX_DEVICE_BATCH or any(
                not 235 <= b-a <= 385 for a, b in zip(rows, rows[1:])):
            raise FarmStopped('花园订单行未完整识别，请重新清点。')
        ready = sum(state == 'submit' for state in positions.values())
        return OrderCount(ready, len(rows)-ready), frame

    def recount(self, frame=None, *, pending=False):
        self.scroll_failure = None
        self.load_today()
        if frame is None:
            frame, _ = self.capture()
        if not self.vision.panel(frame):
            if self.vision.last_title is not None:
                raise OrderPanelBlocked('已识别花园订单标题，暂未确认关闭按钮和列表区域。')
            entry = self.vision.entry(frame)
            if not entry:
                raise OrderViewUnavailable('暂未确认自己的花园或订单面板。')
            self.tap(self.center(entry))
            frame = self.panel_after_open()
        try:
            count, frame = self.scan_rows(frame)
        except Exception as error:
            # The title and close button are checked on the last confirmed
            # panel frame. A fresh frame is captured only on failure.
            try:
                current, _ = self.capture()
                self.close_panel(current)
            except Exception as close_error:
                blocked = OrderScrollPanelUnavailable if isinstance(error, OrderScrollUnconfirmed) else OrderPanelBlocked
                raise blocked('清点失败，且无法确认订单列表已关闭。') from close_error
            raise
        frame, started = self.close_panel(frame)
        self.save(count, pending=pending)
        self.status()
        self.runner.log(f'花园订单已清点：共 {count.total} 条，可提交 {count.ready} 条，刷新中 {count.refreshing} 条。')
        return frame, started

    def read_timer(self, crop):
        if not crop.size:
            raise OrderViewUnavailable('花园订单倒计时区域超出截图。')
        r, g, b = np.moveaxis(crop.astype(np.int16), 2, 0)
        digits = np.where((g > 140) & (b > 150) & (b-r > 72), 0, 255).astype(np.uint8)
        image = Image.fromarray(digits)
        image = ImageOps.expand(image.resize((image.width*3, image.height*3), Image.Resampling.BICUBIC),
                                border=20, fill=255)
        text = self.runner.device.recognize(image, 'garden_order_timer', psm='7', whitelist='0123456789:')
        match = re.fullmatch(r'\s*(\d{1,2}):([0-5]\d):([0-5]\d)\s*', text)
        if not match:
            raise OrderViewUnavailable(f'花园订单倒计时未能读清（OCR：{text.strip()[:40]!r}）。')
        h, m, s = map(int, match.groups())
        return h*3600 + m*60 + s

    def read_bubble(self, frame):
        entry = self.vision.entry(frame)
        return self.vision.bubble(frame, entry) if entry else (None, None)

    def set_timer(self, started, crop):
        remaining = self.read_timer(crop)
        expires = started + remaining
        now = time.monotonic()
        # An expiring timer can still be part of the transition after a batch.
        self.due = max(now + TIMER_SETTLE_SECONDS, expires)
        wall_now = time.time()
        deadline = datetime.fromtimestamp(wall_now + (self.due - now))
        scheduled = deadline.strftime('%H:%M:%S')
        self.status(f'下次检查 {scheduled}')
        if deadline.date() != datetime.fromtimestamp(wall_now).date():
            scheduled = deadline.strftime('%Y-%m-%d %H:%M:%S')
        self.runner.log(f'花园订单倒计时读数 {remaining} 秒，下次检查 {scheduled}。')
        confirmed = expires >= now + TIMER_SETTLE_SECONDS
        if confirmed and self.uncertain_submission:
            self.save(self.count)
        return confirmed

    def verify_submission(self):
        previous = None
        for attempt in range(3):
            try:
                frame, started = self.capture()
            except FarmStopped:
                raise
            except Exception as exc:
                raise OrderPanelBlocked('订单连点后无法取得画面，请检查手机。') from exc
            if self.vision.panel(frame):
                frame, started = self.close_panel(frame)
            elif self.vision.last_title is not None:
                raise OrderPanelBlocked('连点后发现订单标题，但关闭按钮或列表尚未确认。')
            state, value = self.read_bubble(frame)
            if state == 'timer' or (state == 'ready' and previous == 'ready'):
                return state, value, started
            if attempt == 0:
                detail = '仍见绿勾' if state == 'ready' else '气泡暂时看不清'
                self.runner.log(f'订单连点后{detail}，等积分动画结束后复查。')
            if attempt < 2:
                self.runner.wait(.35)
            previous = state
        if not self.vision.entry(frame):
            raise OrderPanelBlocked('订单连点后无法确认已回到花园。')
        raise FarmStopped('复查后仍未识别到订单绿勾或倒计时。')

    def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
        self.last_image = image
        self.last_frame = None
        self.scroll_failure = None
        self.load_today()
        if image is None:
            frame, started = self.capture()
        else:
            self.sync_positions()
            frame = self.last_frame = self.vision.frame(image)
            started = time.monotonic() if started is None else started
        counted = manual or self.count is None
        if counted:
            frame, started = self.recount(frame, pending=self.uncertain_submission)
        elif self.vision.panel(frame):
            frame, started = self.close_panel(frame)
        elif self.vision.last_title is not None:
            raise OrderPanelBlocked('已识别花园订单标题，暂未确认关闭按钮和列表区域。')
        if manual and not can_submit():
            return
        state, position = self.read_bubble(frame)
        if state == 'ready' and self.uncertain_submission and not counted and can_submit():
            self.runner.log('上次订单点击结果待确认，重新清点当前可提交订单。')
            frame, started = self.recount(frame, pending=True)
            counted = True
            state, position = self.read_bubble(frame)
        if state == 'timer':
            return self.set_timer(started, position)
        if state != 'ready':
            if not self.vision.entry(frame):
                raise OrderViewUnavailable('暂未确认花园订单入口。')
            raise OrderViewUnavailable('未能确认花园订单气泡。')
        self.due = time.monotonic()
        if manual or not can_submit():
            return
        budget = self.count.ready if counted else self.count.total
        if not budget:
            raise FarmStopped('订单列表暂无可提交项，等待气泡与列表同步。')
        source = '刚清点的可提交数' if counted else '当天记录的订单总数'
        self.runner.log(f'已识别订单绿勾，点击坐标 {position}，按{source}发送 {budget} 次触摸。')
        self.save(self.count, pending=True)
        try:
            self.runner.click_batch_on_device(position, budget, interval_ms=ORDER_CLICK_INTERVAL_MS,
                                              reference=REFERENCE_SIZE)
        except Exception as exc:
            raise OrderPanelBlocked(f'订单连点结果未确认：{exc}') from exc
        state, position, started = self.verify_submission()
        if state != 'timer':
            raise FarmStopped('订单连点后未确认进入刷新，复查仍有绿勾，下次先核对可提交数量。')
        return self.set_timer(started, position)
