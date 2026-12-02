"""Garden order recognition and device-side submission."""
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime

import cv2
import numpy as np
from PIL import Image, ImageOps

from farm import FarmStopped, MAX_DEVICE_BATCH
from page_positions import REFERENCE_SIZE, locate_template, normalized

PANEL_LIST = (148, 702, 1130, 2390)
ROW_HEIGHT = 309
SCROLL_STEP = 174
FAST_INTERVAL_MS = 100
FOLLOWUP_INTERVAL_MS = 600
TIMER_SETTLE_SECONDS = 5


class OrderPanelBlocked(FarmStopped):
    """The order UI could not be restored safely for another garden task."""


@dataclass(frozen=True)
class OrderCount:
    ready: int
    refreshing: int

    @property
    def total(self):
        return self.ready + self.refreshing


class OrderVision:
    def __init__(self, assets):
        self.templates = {}
        for name in ('entry', 'timer', 'ready', 'panel', 'close', 'refreshing', 'submit'):
            with Image.open(assets / (name + '.png')) as source:
                self.templates[name] = np.asarray(source.convert('RGB'))

    @staticmethod
    def frame(image):
        return np.asarray(normalized(image.convert('RGB'), REFERENCE_SIZE))

    def find(self, frame, name, region, threshold=.84):
        hit = locate_template(frame, self.templates[name], region, threshold)
        return hit[1] if hit else None

    def entry(self, frame):
        return self.find(frame, 'entry', (530, 1010, 1170, 1690))

    def panel(self, frame):
        # Close match is verified independently before dismissing the panel.
        return self.find(frame, 'panel', (360, 400, 900, 690), .89)

    def close(self, frame):
        return self.find(frame, 'close', (972, 460, 1215, 745), .89)

    def bubble(self, frame, entry):
        x, y = entry[:2]
        region = (max(0, x-60), max(0, y-530), min(1260, x+390), max(0, y-170))
        ready = self.find(frame, 'ready', region, .88)
        if ready:
            return 'ready', (ready[0]-106, ready[1]+97)
        timer = self.find(frame, 'timer', region, .87)
        if timer:
            left, top, right, bottom = timer
            return 'timer', frame[bottom:bottom+63, left+12:right-14]
        return None, None

    def rows(self, frame):
        top, bottom = PANEL_LIST[1], PANEL_LIST[3]
        rows = []
        for state, left, right, offset in (('submit', 688, 1100, -49),
                                            ('refreshing', 412, 840, 50)):
            template = self.templates[state]
            patch = frame[top:bottom, left:right]
            scores = cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)
            while True:
                _, score, _, (_, y) = cv2.minMaxLoc(scores)
                if score < .87:
                    break
                center = top + y + template.shape[0]//2 + offset
                rows.append((center, state))
                scores[max(0, y-ROW_HEIGHT//3):y+ROW_HEIGHT//3+1] = -1
        return sorted(rows)

    @staticmethod
    def scroll_offset(previous, current, direction):
        # Row edges move with the list. Exclude the panel frame and the
        # animated countdown digits, which otherwise look like movement.
        def strip(frame):
            return np.concatenate((frame[748:2310, 174:210], frame[748:2310, 805:837],
                                   frame[748:2310, 1066:1092]), axis=1)
        old, new = strip(previous), strip(current)
        margin = 244  # Below one row, so a repeating divider cannot alias a row.
        result = cv2.matchTemplate(old, new[margin:-margin], cv2.TM_CCOEFF_NORMED)[:, 0]
        window = result[margin:] if direction > 0 else result[:margin+1]
        index = int(np.argmax(window))
        shift = index if direction > 0 else index-margin
        score = float(result[margin+shift])
        if score < .89 or abs(shift) >= margin-3:
            raise FarmStopped('订单列表滚动位置无法确认，请重新清点。')
        return 0 if abs(shift) <= 3 else shift


class GardenOrders:
    def __init__(self, runner, assets, publish):
        self.runner = runner
        self.vision = OrderVision(assets)
        self.publish = publish
        key = hashlib.sha256(str(runner.device.device).encode()).hexdigest()[:24]
        self.cache = runner.data / f'garden_orders_{key}.json'
        self.day = None
        self.count = None
        self.due = 0.
        self.uncertain_submission = False
        self.load_today()

    def load_today(self):
        today = date.today().isoformat()
        if today == self.day:
            return
        self.day, self.count, self.due = today, None, 0.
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

    def capture(self):
        started = time.monotonic()
        return self.vision.frame(self.runner.screenshot()), started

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
            if not self.vision.panel(frame) and self.vision.entry(frame):
                return frame, started
            if attempt < 2:
                self.runner.wait(.2)
        raise OrderPanelBlocked('订单面板关闭后无法确认已回到花园。')

    def scroll(self, frame, direction):
        start, end = (1720, 1720-SCROLL_STEP) if direction > 0 else (1450, 1450+SCROLL_STEP)
        self.runner.swipe((627, start), (627, end), 250, reference=REFERENCE_SIZE)
        current, _ = self.capture()
        if not self.vision.panel(current):
            raise OrderPanelBlocked('滚动后无法确认订单列表。')
        return current, self.vision.scroll_offset(frame, current, direction)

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
        self.load_today()
        if frame is None:
            frame, _ = self.capture()
        if not self.vision.panel(frame):
            entry = self.vision.entry(frame)
            if not entry:
                raise OrderPanelBlocked('暂未确认自己的花园或订单面板。')
            self.tap(self.center(entry))
            frame = self.panel_after_open()
        try:
            count, frame = self.scan_rows(frame)
        except Exception:
            # The title and close button are checked on the last confirmed
            # panel frame. A fresh frame is captured only on failure.
            try:
                current, _ = self.capture()
                self.close_panel(current)
            except Exception as close_error:
                raise OrderPanelBlocked('清点失败，且无法确认订单列表已关闭。') from close_error
            raise
        frame, started = self.close_panel(frame)
        self.save(count, pending=pending)
        self.status()
        self.runner.log(f'花园订单已清点：共 {count.total} 条，可提交 {count.ready} 条，刷新中 {count.refreshing} 条。')
        return frame, started

    def read_timer(self, crop):
        r, g, b = np.moveaxis(crop.astype(np.int16), 2, 0)
        digits = np.where((g > 140) & (b > 150) & (b-r > 72), 0, 255).astype(np.uint8)
        image = Image.fromarray(digits)
        image = ImageOps.expand(image.resize((image.width*3, image.height*3), Image.Resampling.BICUBIC),
                                border=20, fill=255)
        text = self.runner.device.recognize(image, 'garden_order_timer', psm='7', whitelist='0123456789:')
        match = re.fullmatch(r'\s*(\d{1,2}):([0-5]\d):([0-5]\d)\s*', text)
        if not match:
            raise FarmStopped('花园订单倒计时未能读清。')
        h, m, s = map(int, match.groups())
        return h*3600 + m*60 + s

    def read_bubble(self, frame):
        entry = self.vision.entry(frame)
        return self.vision.bubble(frame, entry) if entry else (None, None)

    def set_timer(self, started, crop):
        expires = started + self.read_timer(crop)
        now = time.monotonic()
        # An expiring timer can still be part of the transition after a batch.
        self.due = max(now + TIMER_SETTLE_SECONDS, expires)
        scheduled = datetime.fromtimestamp(time.time() + self.due-now).strftime('%H:%M:%S')
        self.status(f'下次检查 {scheduled}')
        self.runner.log(f'花园订单下次检查 {scheduled}。')
        return expires >= now + TIMER_SETTLE_SECONDS

    def verify_submission(self):
        for attempt in range(3):
            try:
                frame, started = self.capture()
            except FarmStopped:
                raise
            except Exception as exc:
                raise OrderPanelBlocked('订单连点后无法取得画面，请检查手机。') from exc
            if self.vision.panel(frame):
                frame, started = self.close_panel(frame)
            state, value = self.read_bubble(frame)
            if state is not None:
                return state, value, started
            if attempt == 0:
                self.runner.log('订单连点后气泡暂时看不清，等积分动画结束后复查。')
            if attempt < 2:
                self.runner.wait(.35)
        if not self.vision.entry(frame):
            raise OrderPanelBlocked('订单连点后无法确认已回到花园。')
        raise FarmStopped('复查后仍未识别到订单绿勾或倒计时。')

    def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
        self.load_today()
        if image is None:
            frame, started = self.capture()
        else:
            frame = self.vision.frame(image)
            started = time.monotonic() if started is None else started
        counted = manual or self.count is None
        if counted:
            frame, started = self.recount(frame, pending=self.uncertain_submission and not manual)
        elif self.vision.panel(frame):
            frame, started = self.close_panel(frame)
        if manual and not can_submit():
            return
        state, position = self.read_bubble(frame)
        if state == 'ready' and self.uncertain_submission and not counted and can_submit():
            self.runner.log('上次订单点击结果待确认，重新清点当前可提交订单。')
            frame, started = self.recount(frame, pending=True)
            state, position = self.read_bubble(frame)
        if state == 'timer':
            if self.set_timer(started, position) and self.uncertain_submission:
                self.save(self.count)
            return
        if state != 'ready':
            if not self.vision.entry(frame):
                raise OrderPanelBlocked('暂未确认花园订单入口。')
            raise FarmStopped('未能确认花园订单气泡。')
        self.due = time.monotonic()
        if manual or not can_submit():
            return
        intervals = (FAST_INTERVAL_MS, FOLLOWUP_INTERVAL_MS)
        budget = self.count.total
        if self.uncertain_submission:
            budget = self.count.ready
            if not budget:
                raise FarmStopped('订单列表暂无可提交项，等待气泡与列表同步。')
            intervals = (FOLLOWUP_INTERVAL_MS,)
        for interval in intervals:
            if not can_submit():
                return
            self.save(self.count, pending=True)
            try:
                self.runner.click_batch_on_device(position, budget, interval_ms=interval,
                                                  reference=REFERENCE_SIZE)
            except Exception as exc:
                raise OrderPanelBlocked(f'订单连点结果未确认：{exc}') from exc
            state, position, started = self.verify_submission()
            if state == 'timer':
                if self.set_timer(started, position):
                    self.save(self.count)
                return
            if interval == FAST_INTERVAL_MS:
                self.runner.log('快速连点后仍有可提交订单，已确认绿勾，按实测间隔补发一组。')
        raise FarmStopped('订单连点后未确认进入刷新。')
