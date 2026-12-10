"""Grouped, screenshot-checked friend harvesting during a garden wait."""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

from farm import FRIEND_REFRESH_SPEED, FarmStopped, MAX_DEVICE_BATCH
from diagnostics import save_diagnostic
from crops import ALL_FRIEND_CROPS, CUSTOM_FRIEND_CROP, FRIEND_CROP_CHOICES, PRESETS
from page_positions import around, locate_template

SIZE = (630, 1422)
# The return button only appears near the lower-right corner of a friend's garden.
# Constraining this match prevents another similar astronaut icon from proving a visit.
RETURN_HOME_REGION = (455, 1040, 630, 1350)
FRIEND_HEADER_REGION = (25, 145, 290, 220)
SMALL_SCISSORS_REGION = (65, 545, 630, 1035)
FAST_SCISSORS_REGION = (17, 656, 615, 1000)
WIDE_SCISSORS_REGION = (0, 490, 630, 1130)
BOARD_RIMS = ((108, 993, 148, 1021), (464, 934, 504, 962))
REGION_EDGE_MARGIN = 10


def valid_friend_region(box):
    if box is None:
        return False
    left, top, right, bottom = box
    return (0 <= left < right <= SIZE[0] and 0 <= top < bottom <= SIZE[1]
            and right - left >= 60 and bottom - top >= 60)


def friend_fallback_region(box):
    left, top, right, bottom = box
    wide_left, wide_top, wide_right, wide_bottom = WIDE_SCISSORS_REGION
    return min(left, wide_left), min(top, wide_top), max(right, wide_right), max(bottom, wide_bottom)


def shift_friend_region(box, dx, dy):
    left, top, right, bottom = box
    return left + dx, top + dy, right + dx, bottom + dy
DAILY_LIMIT = 200
GAME_TZ = timezone(timedelta(hours=8))


def game_day():
    return datetime.now(GAME_TZ).date().isoformat()


class FriendQuota:
    """Charge touches before sending them, including uncertain deliveries."""

    def __init__(self, data):
        self.path = Path(data) / 'friend_daily_limit.json'

    def used(self, day):
        try:
            record = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return 0
        except (OSError, ValueError) as exc:
            raise FarmStopped('好友采集：每日次数记录无法读取，请检查本地数据。') from exc
        if (not isinstance(record, dict) or not isinstance(record.get('day'), str) or
                not re.fullmatch(r'\d{4}-\d{2}-\d{2}', record['day']) or
                type(record.get('used')) is not int or not 0 <= record['used'] <= DAILY_LIMIT):
            raise FarmStopped('好友采集：每日次数记录无效，请检查本地数据。')
        return record['used'] if record['day'] >= day else 0

    def remaining(self):
        return DAILY_LIMIT - self.used(game_day())

    def save(self, day, used):
        # The garden coordinator already holds FarmRunLock for this data directory.
        pending = self.path.with_suffix('.tmp')
        try:
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.write_text(json.dumps({'day': day, 'used': used}), encoding='utf-8')
            pending.replace(self.path)
        except OSError as exc:
            raise FarmStopped('好友采集：每日次数记录无法保存，已停止点击。') from exc

    def reserve(self, requested):
        day = game_day()
        used = self.used(day)
        count = min(requested, DAILY_LIMIT - used)
        if count:
            self.save(day, used + count)
        return count

    def exhaust(self):
        self.save(game_day(), DAILY_LIMIT)


class FriendHarvestNeedsReview(FarmStopped):
    pass


def friend_crop_sample_path(data, crop):
    filename = 'custom.png' if crop == CUSTOM_FRIEND_CROP else PRESETS[crop][1]
    return Path(data) / 'friend_crop_templates' / filename

class FriendHarvester:
    def __init__(self, runner):
        self.runner = runner
        device = getattr(runner, 'device', None)
        self.positions = {}
        self.list_offset = (0, 0)
        self.fast_mode = False
        self.region_issue = None
        self.last_reported_region_issue = None
        self.crop_issues = {}
        self.board_rims = None
        self.last_capture_timing = None
        if isinstance(getattr(device, 'screen_size', None), tuple):
            self.positions = {name: device.page_positions(page) for name, page in
                              (('return_home', 'friend_garden'), ('list_title', 'friend_list'),
                               ('friends_button', 'friend_entry'))}
        root = Path(runner.vision.assets).parent / 'friend'
        self.asset_dir = root
        self.templates = {}
        for name in ('friends_button', 'list_title', 'return_home', 'return_home_v2',
                     'large_scissors', 'small_scissors', 'list_scissors'):
            path = root / (name + '.png')
            try:
                with Image.open(path) as image:
                    self.templates[name] = cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)
            except (OSError, ValueError) as exc:
                raise FarmStopped(f'无法读取好友采集识别图：{path}；请完整解压整个安装包，不要只复制 exe。原始错误：{exc}') from exc
        # The bubble is translucent: flowers behind it can change the green
        # background substantially. Compare the white blade and orange handle
        # separately, while retaining a minimum whole-template match.
        hue, sat, value = cv2.split(cv2.cvtColor(self.templates['small_scissors'], cv2.COLOR_BGR2HSV))
        self.scissors_mask = (((sat < 65) & (value > 135)) |
                              ((hue < 28) & (sat > 100) & (value > 130))).astype(np.uint8) * 255

    @staticmethod
    def image_frame(image):
        image = image.convert('RGB').resize(SIZE, Image.Resampling.LANCZOS)
        return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)

    def frame(self):
        started = time.perf_counter()
        frame = self.image_frame(self.runner.screenshot())
        elapsed = (time.perf_counter() - started) * 1000
        stages = getattr(getattr(self.runner, 'device', None), 'last_screenshot_timing', None)
        self.last_capture_timing = f'取图及归一化 {elapsed:.0f} 毫秒'
        if isinstance(stages, str):
            self.last_capture_timing += f'（{stages}）'
        return frame

    def match(self, frame, name, region=None, force=False):
        default = RETURN_HOME_REGION if name == 'return_home' else (0, 0, *SIZE)
        candidates = ('return_home', 'return_home_v2') if name == 'return_home' else (name,)
        positions = self.positions.get(name) if region is None else None
        threshold = .78 if name == 'friends_button' else .76 if name == 'return_home' else .84
        attempts = [(region or default, (1.,))]
        if positions is not None:
            cached = None if force else positions.box(name)
            if cached:
                attempts.insert(0, (around(cached, 65, SIZE), (1.,)))
            wider = (400, 845, *SIZE) if name == 'return_home' else (0, 0, *SIZE)
            attempts.append((wider, (1., .90, 1.10)))
        best = (-1., (0, 0))
        for (left, top, right, bottom), scales in attempts:
            if positions is None:
                for candidate in candidates:
                    template = self.templates[candidate]
                    result = cv2.matchTemplate(frame[top:bottom, left:right], template, cv2.TM_CCOEFF_NORMED)
                    _, score, _, (x, y) = cv2.minMaxLoc(result)
                    height, width = template.shape[:2]
                    best = max(best, (score, (x + left + width//2, y + top + height//2)))
                return best
            hits = [hit for candidate in candidates
                    if (hit := locate_template(frame, self.templates[candidate],
                                               (left, top, right, bottom), threshold, scales))]
            if hits:
                score, box = max(hits)
                center = (box[0]+box[2])//2, (box[1]+box[3])//2
                if name == 'list_title':
                    self.list_offset = center[0]-314, center[1]-393
                    dx, dy = self.list_offset
                    if not (-30 <= dx <= 30 and -390 <= dy <= 172):
                        raise FarmStopped('好友列表超出可操作区域，请检查界面。')
                positions.save(replace=force, **{name: box})
                return score, center
        return best

    def redetect(self, image, name):
        frame = self.image_frame(image)
        if name == 'return_home' and self.card_layout(frame) is None:
            raise FarmStopped('未能识别好友栏，请打开好友花园并关闭遮挡面板后重试。')
        if self.match(frame, name, force=True)[0] < .84:
            label = '好友花园的回家按钮' if name == 'return_home' else '好友列表标题'
            raise FarmStopped(f'未能识别{label}，请打开对应页面后重试。')

    def tap(self, x, y):
        self.runner.click((x, y), reference=SIZE)

    def await_screen(self, name, threshold=.84, attempts=4):
        if name == 'return_home':
            # 回家按钮在深色背景上对比度低，0.84 经常差一点
            threshold = min(threshold, .76)
        best_score, best_pos = -1., (0, 0)
        for attempt in range(attempts):
            frame = self.frame()
            score, pos = self.match(frame, name)
            if score >= threshold:
                return frame
            if score > best_score:
                best_score, best_pos = score, pos
            if attempt + 1 < attempts:
                self.runner.wait(.5)
        raise FarmStopped(f'好友采集：未能确认 {name}（最高相似度 {best_score:.3f}，'
                          f'要求 {threshold:.2f}，位置 {best_pos}），请检查手机。')

    def card_layout(self, frame):
        # Connected card backgrounds provide live bounds. The yellow selected
        # card and the blue cards are separated even when their edges touch.
        top = 1000
        hsv = cv2.cvtColor(frame[top:], cv2.COLOR_BGR2HSV)
        cards = []
        for selected, lower, upper in (
                (True, (5, 12, 210), (40, 110, 255)),
                (False, (77, 12, 214), (137, 86, 255))):
            mask = cv2.inRange(hsv, lower, upper)
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((11, 5), np.uint8))
            _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
            for x, y, w, h, area in stats[1:]:
                if 32 <= w <= 200 and 115 <= h <= 270 and area >= .56 * w * h:
                    cards.append((int(x), int(top + y), int(w), int(h), selected))
        selected_cards = [card for card in cards if card[4] and card[2] >= 72]
        if len(selected_cards) != 1:
            return None
        current = selected_cards[0]
        _, y, width, height, _ = current
        row = [card for card in cards if not card[4] and
               abs(card[1] - y) <= height * .16 and .78 <= card[3] / height <= 1.17 and
               card[2] <= width * 1.12]
        row.append(current)
        return current, sorted(row)

    @staticmethod
    def card_identity(frame, card):
        x, y, w, h, _ = card
        gray = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
        avatar = gray[round(.12*h):round(.48*h), round(.24*w):round(.76*w)]
        name = gray[round(.51*h):round(.70*h), round(.09*w):round(.91*w)]
        ink = np.maximum(0, 210-cv2.resize(name, (80, 28)).astype(np.float32))
        return cv2.resize(avatar, (48, 48)), cv2.GaussianBlur(ink, (3, 3), 0)

    @staticmethod
    def same_card(left, right):
        old_avatar, old_name = left
        avatar, name = right
        if min(name.std(), old_name.std()) < 5:
            return False
        padded = cv2.copyMakeBorder(old_name, 4, 4, 6, 6, cv2.BORDER_CONSTANT)
        name_score = cv2.matchTemplate(padded, name, cv2.TM_CCOEFF_NORMED).max()
        avatar_score = cv2.matchTemplate(old_avatar, avatar, cv2.TM_CCOEFF_NORMED)[0, 0]
        return name_score >= .86 and avatar_score >= .78

    @staticmethod
    def adjacent_card(current, row):
        x, _, width, _, _ = current
        for card in row:
            gap = card[0] - (x + width)
            if -.08 * width <= gap <= .25 * width and card[2] >= .86 * width:
                return card
        return None

    def stop_for_frame(self, frame, message, error=FarmStopped):
        image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        try:
            path = save_diagnostic(image, self.runner.data, 'friend_position')
            size = getattr(self.runner.device, 'screen_size', None) or SIZE
            self.runner.log(f'好友花园（{size[0]}×{size[1]}）定位诊断：{path}')
        except (OSError, ValueError):
            pass
        raise error(message)

    def next_friend(self, frame):
        layout = self.card_layout(frame)
        if layout is None or self.match(frame, 'return_home')[0] < .76:
            self.stop_for_frame(frame, '好友采集：未能定位好友栏。请打开好友花园、关闭遮挡面板后重新识别。')
        current, row = layout
        target = self.adjacent_card(current, row)
        if target is None:
            x, y, width, height, _ = current
            centers = [card[0] + card[2]/2 for card in row if card[2] >= .86*width]
            gaps = [b - a for a, b in zip(centers, centers[1:]) if .85*width <= b-a <= 1.25*width]
            pitch = round(float(np.median(gaps))) if gaps else width
            start = (x + width//2, y + height//2)
            end = (start[0] - pitch, start[1])
            if end[0] < 8:
                self.stop_for_frame(frame, '好友采集：好友栏没有安全滑动范围，请检查是否被遮挡。')
            previous = frame
            selected_identity = self.card_identity(frame, current)
            self.runner.swipe(start, end, 500, reference=SIZE)
            # Keep the selected friend as the anchor while the carousel moves.
            # A new slot must be adjacent to that friend, even after recentering.
            layout = None
            pending_target = None
            for _ in range(8):
                self.runner.wait(.45)
                frame = self.frame()
                layout = self.card_layout(frame)
                if layout is None or self.match(frame, 'return_home')[0] < .76:
                    pending_target = None
                    continue
                if (self.friend_similarity(previous, frame) < .98 or
                        not self.same_card(selected_identity, self.card_identity(frame, layout[0]))):
                    pending_target = None
                    continue
                candidate = self.adjacent_card(*layout)
                if candidate is None:
                    pending_target = None
                    continue
                identity = self.card_identity(frame, candidate)
                if (pending_target is not None and abs(candidate[0] - pending_target[0]) <= 3 and
                        self.same_card(pending_target[1], identity)):
                    target = candidate
                    break
                pending_target = candidate[0], identity
            if target is None:
                if (layout is None or self.match(frame, 'return_home')[0] < .76 or
                        not self.same_card(selected_identity, self.card_identity(frame, layout[0])) or
                        self.adjacent_card(*layout) is not None):
                    self.stop_for_frame(frame, '好友采集：左滑后未能确认好友栏稳定，请检查手机。')
                self.runner.log('好友栏左滑一格后未出现下一位，将回到好友列表。')
                return None
        original = frame
        tx, ty, tw, th, _ = target
        identity = self.card_identity(frame, target)
        self.tap(tx + tw//2, ty + round(th*.32))
        for attempt in range(8):
            frame = self.frame()
            layout = self.card_layout(frame)
            if (layout is not None and self.match(frame, 'return_home')[0] >= .76 and
                    self.friend_similarity(original, frame) <= .98 and
                    self.same_card(identity, self.card_identity(frame, layout[0]))):
                return frame
            if attempt < 7:
                self.runner.wait(.5)
        self.stop_for_frame(frame, '好友采集：未确认所点的相邻好友已选中。请检查好友栏，未重复点击。')

    def board_offset(self, frame):
        if self.board_rims is None:
            rims = []
            for index in range(len(BOARD_RIMS)):
                path = self.asset_dir / f'board_rim_{index + 1}.png'
                with Image.open(path) as image:
                    rims.append(np.asarray(image.convert('L')))
            self.board_rims = rims
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        offsets = []
        for box, template in zip(BOARD_RIMS, self.board_rims):
            search = around(box, 46, SIZE)
            hit = locate_template(gray, template, search, .88)
            if hit is None:
                return None
            _, (left, top, _, _) = hit
            offsets.append((left - box[0], top - box[1]))
        (x1, y1), (x2, y2) = offsets
        if abs(x1 - x2) > 6 or abs(y1 - y2) > 6:
            return None
        return round((x1 + x2) / 2), round((y1 + y2) / 2)

    def region_positions(self):
        device = getattr(self.runner, 'device', None)
        if isinstance(getattr(device, 'screen_size', None), tuple):
            return device.page_positions('friend_fast_region')
        return None

    def region_selection(self, frame, *, default=False):
        positions = None if default else self.region_positions()
        box = positions.box('region') if positions is not None else None
        origin = positions.box('rim') if positions is not None else None
        home_origin = positions.box('home') if positions is not None else None
        offset = self.board_offset(frame)
        if not valid_friend_region(box):
            shifted = shift_friend_region(FAST_SCISSORS_REGION, *offset) if offset is not None else None
            return (shifted, offset) if valid_friend_region(shifted) else (FAST_SCISSORS_REGION, None)
        if offset is not None and origin is not None:
            dx = offset[0] - (origin[0] - BOARD_RIMS[0][0])
            dy = offset[1] - (origin[1] - BOARD_RIMS[0][1])
        elif origin is None and home_origin is not None:
            # On a different board style, the manually calibrated range is
            # usable while the uniquely matched page anchor stays near its saved position.
            score, (x, y) = self.match(frame, 'return_home')
            if score < .84 or max(abs(x - home_origin[0]), abs(y - home_origin[1])) > 12:
                return box, None
            dx, dy = x - home_origin[0], y - home_origin[1]
        else:
            return box, None
        translated = shift_friend_region(box, dx, dy)
        return (translated, (dx, dy)) if valid_friend_region(translated) else (box, None)

    def save_region(self, positions, frame, box, home):
        if not valid_friend_region(box):
            raise ValueError('请框住完整种植地和外围剪刀气泡。')
        x, y = home
        values = {'region': box, 'home': (x, y, x + 1, y + 1)}
        offset = self.board_offset(frame)
        if offset is not None:
            values['rim'] = shift_friend_region(BOARD_RIMS[0], *offset)
        positions.save(replace=True, **values)

    def near_region_edge(self, marker, region, margin=REGION_EDGE_MARGIN):
        x, y = marker
        height, width = self.templates['small_scissors'].shape[:2]
        if region[0] <= x and region[1] <= y and x + width <= region[2] and y + height <= region[3]:
            return min(x - region[0], y - region[1], region[2] - (x + width),
                       region[3] - (y + height)) <= margin
        return True

    def markers(self, frame):
        self.region_issue = None
        if not self.fast_mode:
            return self.scan_markers(frame, SMALL_SCISSORS_REGION)
        region, offset = self.region_selection(frame)
        if offset is not None:
            points = self.scan_markers(frame, region)
            if points and not any(self.near_region_edge(point, region) for point in points):
                self.last_reported_region_issue = None
                return points
            self.region_issue = '剪刀靠近框边' if points else '框内无剪刀'
        else:
            self.region_issue = '花圃锚点不一致、无法确认或框越界'
        wide = friend_fallback_region(region)
        points = self.scan_markers(frame, wide)
        if self.region_issue != '框内无剪刀' or points:
            self.report_region_fallback(frame, region, wide)
        return points

    def report_region_fallback(self, frame, region, wide):
        if self.region_issue == self.last_reported_region_issue:
            return
        self.last_reported_region_issue = self.region_issue
        runner = self.runner
        size = getattr(getattr(runner, 'device', None), 'screen_size', SIZE)
        size = size if isinstance(size, tuple) else SIZE
        runner.log(f'好友花园（{size[0]}×{size[1]}）：{self.region_issue}，已用较宽范围复查。'
                   '如反复出现，请关闭弹层后使用「框选识别范围」。')
        try:
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            draw = ImageDraw.Draw(image)
            draw.rectangle(wide, outline='#69dfff', width=3)
            draw.rectangle(region, outline='#ffda77', width=3)
            path = save_diagnostic(image, runner.data, 'friend_region_marked')
            runner.log(f'好友花园范围诊断图：{path}（蓝框为复查范围，黄框为快速范围）')
        except OSError as exc:
            runner.log(f'好友花园范围诊断图保存失败：{exc}')

    def scan_markers(self, frame, region):
        template = self.templates['small_scissors']
        x1, y1, x2, y2 = region
        region = frame[y1:y2, x1:x2]
        whole = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        foreground = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED,
                                       mask=self.scissors_mask)
        foreground = np.nan_to_num(foreground, nan=-1., posinf=-1., neginf=-1.)
        scores = np.maximum(np.where(whole >= .86, whole, -1.),
                            np.where((whole >= .60) & (foreground >= .88), foreground, -1.))
        points = []
        while True:
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < .86:
                return points
            points.append((x + x1, y + y1))
            scores[max(0, y-20):y+21, max(0, x-20):x+21] = 0

    def crop_patch(self, frame, marker, markers):
        x, y = self.crop_point(marker, 36)
        h, w = self.templates['small_scissors'].shape[:2]
        left, top, right, bottom = x-20, y-16, x+20, y+16
        if left < 0 or top < 0 or right > frame.shape[1] or bottom > frame.shape[0]:
            return None
        # Refuse patches with a neighboring bubble on the flower face.
        if any((mx, my) != marker and abs(mx+w//2-x) < 29 and abs(my+h//2-y) < 26
               for mx, my in markers):
            return None
        return (x, y), frame[top:bottom, left:right]

    @staticmethod
    def crop_score(patch, sample):
        best = -1.
        for scale in (.82, .92, 1.):
            candidate = cv2.resize(sample, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            if candidate.shape[0] <= patch.shape[0] and candidate.shape[1] <= patch.shape[1]:
                best = max(best, float(cv2.matchTemplate(patch, candidate, cv2.TM_CCOEFF_NORMED).max()))
        return best

    def target_crop_markers(self, frame, markers, crop, samples):
        targets = []
        self.crop_issues = {}

        def issue(reason):
            self.crop_issues[reason] = self.crop_issues.get(reason, 0) + 1

        for marker in markers:
            sample_region = self.crop_patch(frame, marker, markers)
            if sample_region is None:
                x, y = self.crop_point(marker, 36)
                if not (20 <= x <= frame.shape[1] - 20 and 16 <= y <= frame.shape[0] - 16):
                    issue('取样框超出画面')
                else:
                    issue('相邻剪刀气泡遮挡')
                continue
            _, patch = sample_region
            scores = sorted(((self.crop_score(patch, sample), name) for name, sample in samples.items()),
                            reverse=True)
            score, name = scores[0]
            second = scores[1][0] if len(scores) > 1 else -1.
            if score >= .86 and score - second >= .08:
                if name == crop:
                    targets.append(marker)
            else:
                issue('样本分数低' if score < .86 else '作物匹配歧义')
        return targets, bool(self.crop_issues)

    def crop_samples(self, crop):
        samples = {}
        candidates = (*PRESETS, CUSTOM_FRIEND_CROP) if crop == CUSTOM_FRIEND_CROP else PRESETS
        for name in candidates:
            path = friend_crop_sample_path(self.runner.data, name)
            if not path.is_file():
                continue
            try:
                with Image.open(path) as image:
                    if image.size != (36, 28):
                        raise ValueError('样本尺寸无效')
                    sample = cv2.cvtColor(np.array(image.convert('RGB')), cv2.COLOR_RGB2BGR)
                    if sample.std(axis=(0, 1)).max() < 12:
                        raise ValueError('样本缺少可辨认的作物细节')
                    samples[name] = sample
            except (OSError, ValueError) as exc:
                if name == crop:
                    raise FriendHarvestNeedsReview(f'好友采集：请重新录入「{name}」的成熟作物样本。') from exc
        if crop not in samples:
            raise FriendHarvestNeedsReview(f'好友采集：请先为「{crop}」录入好友花园里的成熟作物样本。')
        return samples

    def crop_point(self, marker, offset):
        x, y = marker
        h, w = self.templates['small_scissors'].shape[:2]
        return x + w//2, y + h//2 + offset

    def open_scissors(self, markers):
        self.tap(*self.crop_point(markers[0], 52))
        return self.await_screen('large_scissors', threshold=.80, attempts=4)

    def friend_similarity(self, original, current):
        """Compare visible name/avatar headers, never two scissors overlays."""
        x1, y1, x2, y2 = FRIEND_HEADER_REGION
        a = original[y1:y2, x1:x2]
        b = current[y1:y2, x1:x2]
        if a.shape != b.shape or not a.size:
            return 0.
        return float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0])

    def confirm_friend_identity(self, reference, frame):
        """Only inspect the header after the scissors popup is fully closed.

        A popup hides the header. Treating those pixels as an identity causes
        false friend-switch alarms even when every tap is on the large scissors.
        """
        if self.match(frame, 'large_scissors')[0] >= .80:
            return frame
        score = self.friend_similarity(reference, frame)
        if score >= .90:
            return frame
        # A closing animation can briefly obscure the header. Recheck before
        # declaring that a different friend is being shown; never tap here.
        for _ in range(2):
            self.runner.wait(.35)
            frame = self.frame()
            if self.match(frame, 'large_scissors')[0] >= .80:
                return frame
            score = self.friend_similarity(reference, frame)
            if score >= .90:
                return frame
        raise FarmStopped(f'好友采集：弹层关闭后头像姓名持续不匹配（相似度 {score:.3f}），'
                          '可能切换好友；已停止点击。')

    def harvest_current_friend(self, original, before, deadline, should_stop=None,
                               identity_reference=None, quota=None):
        """Harvest in verified rounds until the same garden has no markers."""
        r = self.runner
        frame = original
        reference = identity_reference if identity_reference is not None else original
        sent = 0
        remaining = len(before)
        last_touch_frame = None
        round_sent = 0
        r.log(f'好友采集：识别到 {remaining} 个小剪刀，按实际数量采集。')

        def interrupted(extra=0):
            if r.stop.is_set():
                raise FarmStopped('已暂停好友采集。')
            return ((should_stop and should_stop()) or
                    time.monotonic() + 18 + extra >= deadline)

        def confirmed_garden(current, close_popup=True):
            if self.match(current, 'large_scissors')[0] >= .80:
                if not close_popup:
                    raise FarmStopped('好友采集：复查标记时弹层重新出现，已停止点击。')
                self.tap(550, 250)
                current = self.await_screen('return_home', attempts=5)
            elif self.match(current, 'return_home')[0] < .76:
                current = self.await_screen('return_home', attempts=5)
            current = self.confirm_friend_identity(reference, current)
            if self.match(current, 'large_scissors')[0] >= .80:
                raise FarmStopped('好友采集：关闭剪刀弹层后仍有弹层遮挡，未确认好友身份，已停止。')
            if self.match(current, 'return_home')[0] < .76:
                raise FarmStopped('好友采集：未确认好友花园，已停止点击。')
            return current

        while True:
            if interrupted():
                r.log('好友采集：中断后续点击，优先返回花园检查种植。')
                return confirmed_garden(frame), sent
            score, pos = self.match(frame, 'large_scissors')
            if score >= .80 and remaining:
                group = min(remaining, 1 if round_sent == 0 else MAX_DEVICE_BATCH)
                interval = r.live_setting('friend_interval_ms', r.friend_interval_ms)
                if interrupted((group - 1) * interval / 1000):
                    r.log('好友采集：剩余连点时间不足，优先返回花园检查种植。')
                    return confirmed_garden(frame), sent
                if quota is not None:
                    group = quota.reserve(group)
                    if not group:
                        return confirmed_garden(frame), sent
                r.click_batch_on_device(pos, group, interval_ms=interval, reference=SIZE)
                sent += group
                round_sent += group
                remaining -= group
                frame = last_touch_frame = self.frame()
                continue

            # Even if the whole budget was delivered, HDC cannot prove that the
            # game accepted every tap. Recount on the confirmed friend garden.
            try:
                frame = confirmed_garden(frame)
            except FarmStopped:
                if quota is not None and self.game_reports_limit(quota, last_touch_frame):
                    return frame, sent
                raise
            current = self.markers(frame)
            for retry in range(3):
                # A closing animation may briefly hide all badges. Verify an
                # empty garden on a second screenshot before switching friends.
                if not current:
                    if interrupted():
                        return frame, sent
                    r.wait(.5)
                    frame = confirmed_garden(self.frame(), close_popup=False)
                    current = self.markers(frame)
                if len(current) < len(before):
                    break
                if interrupted():
                    return frame, sent
                if retry < 2:
                    r.wait(.5)
                    frame = confirmed_garden(self.frame(), close_popup=False)
                    current = self.markers(frame)
            else:
                if quota is not None and self.game_reports_limit(quota, last_touch_frame, frame):
                    return frame, sent
                if quota is not None and quota.remaining() == 0:
                    return frame, sent
                try:
                    before_image = Image.fromarray(cv2.cvtColor(reference, cv2.COLOR_BGR2RGB))
                    path = save_diagnostic(before_image, r.data, 'friend_before_batch')
                    r.log(f'连点前截图：{path}')
                except Exception as exc:
                    r.log(f'保存连点前截图失败：{exc}')
                raise FarmStopped(f'好友采集：多次复查仍未确认任何标记变化（本批 {len(before)} 个，当前 {len(current)} 个），已停止后续点击。')
            if not current:
                r.log(f'好友采集：已确认本好友小剪刀全部消失（共发送 {sent} 次触摸）。')
                return frame, sent
            if quota is not None and quota.remaining() == 0:
                return frame, sent
            r.log(f'好友采集：本轮标记 {len(before)} → {len(current)}，继续采集同一好友剩余标记。')
            if interrupted():
                return frame, sent
            before = current
            remaining = len(current)
            round_sent = 0
            frame = self.open_scissors(current)

    def game_reports_limit(self, quota, *frames):
        if not callable(getattr(type(self.runner.device), 'recognize', None)):
            return False
        for frame in frames:
            if frame is None:
                continue
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            try:
                text = self.runner.device.recognize(image, 'friend_daily_limit', 'chi_sim', '11')
            except (OSError, RuntimeError):
                continue
            text = re.sub(r'\s+', '', text)
            if re.search(r'(?:采集|修剪).{0,12}(?:已达|达到|用完).{0,12}(?:上限|200次)|'
                         r'(?:今日|今天).{0,14}(?:采集|修剪).{0,14}(?:次数已用完|已达上限|达到上限)', text):
                quota.exhaust()
                return True
        return False

    def harvest_target(self, frame, original_markers, target, quota, deadline, should_stop):
        overlay = self.open_scissors([target])
        if quota.remaining() == 0 or (should_stop and should_stop()) or time.monotonic() + 18 >= deadline:
            return self.close_target_overlay(frame, overlay), False
        score, point = self.match(overlay, 'large_scissors')
        if score < .80:
            self.stop_for_frame(overlay, '好友采集：未确认指定地块的剪刀。')
        if not quota.reserve(1):
            return self.close_target_overlay(frame, overlay), False
        self.tap(*point)
        after_touch = self.frame()
        try:
            current = self.close_target_overlay(frame, after_touch)
        except FarmStopped:
            if self.game_reports_limit(quota, after_touch):
                return after_touch, False
            self.stop_for_frame(after_touch, '好友采集：采集后未确认同一好友，请检查手机后再启动。',
                                FriendHarvestNeedsReview)
        # Verify that precisely the selected badge disappeared. Never repeat
        # an unconfirmed touch or continue after a different plot changed.
        for attempt in range(3):
            remaining = self.markers(current)
            present = {marker for marker in original_markers if any(
                abs(marker[0]-x) <= 8 and abs(marker[1]-y) <= 8 for x, y in remaining)}
            removed = set(original_markers) - present
            if (removed == {target} and len(remaining) == len(original_markers) - 1 and
                    (remaining or attempt > 0)):
                return current, True
            if attempt < 2:
                self.runner.wait(.4)
                current = self.close_target_overlay(frame, self.frame())
        if self.game_reports_limit(quota, after_touch, current):
            return current, False
        self.stop_for_frame(current, '好友采集：未确认只有指定作物的标记消失。请检查目标地块和样本后再启动。',
                            FriendHarvestNeedsReview)

    def close_target_overlay(self, reference, frame):
        if self.match(frame, 'large_scissors')[0] >= .80:
            self.tap(550, 250)
            frame = self.await_screen('return_home', attempts=5)
        frame = self.confirm_friend_identity(reference, frame)
        if self.match(frame, 'large_scissors')[0] >= .80 or self.match(frame, 'return_home')[0] < .76:
            self.stop_for_frame(frame, '好友采集：未确认回到同一位好友的花园。')
        return frame

    def go_home(self):
        frame = self.await_screen('return_home')
        _, pos = self.match(frame, 'return_home')
        self.tap(*pos)
        self.await_screen('friends_button', threshold=.78, attempts=8)
        self.runner.log('已确认回到自己的花园。')

    def ensure_home(self):
        """Leave a friend garden or list before a higher-priority crop check."""
        frame = self.frame()
        if self.match(frame, 'friends_button')[0] >= .78:
            return
        if self.match(frame, 'large_scissors')[0] >= .80:
            self.tap(550, 250)
            frame = self.await_screen('return_home', attempts=5)
        if self.match(frame, 'return_home')[0] >= .76:
            self.go_home()
            return
        if self.match(frame, 'list_title')[0] >= .84:
            self.tap_list(565, 430)
            self.await_screen('friends_button', threshold=.78, attempts=8)
            return
        raise FarmStopped('无法确认好友采集页面或返回自己的花园，请检查手机。')

    def list_region(self, frame, box):
        left, top, right, bottom = box
        dx, dy = self.list_offset
        return frame[top+dy:bottom+dy, left+dx:right+dx]

    def tap_list(self, x, y):
        dx, dy = self.list_offset
        self.tap(x+dx, y+dy)

    def list_candidates(self, frame):
        """Locate visible, fully accessible marked rows in the friend list."""
        template = self.templates['list_scissors']
        scores = cv2.matchTemplate(self.list_region(frame, (110, 580, 190, 1250)),
                                   template, cv2.TM_CCOEFF_NORMED)
        rows = []
        while True:
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < .86:
                break
            row_y = y + 580 + template.shape[0] // 2
            if 610 <= row_y <= 1230:
                rows.append(row_y)
            scores[max(0, y-25):y+26, :] = 0
        return sorted(rows)

    def list_row_strips(self, frame):
        # Use the avatar/name lanes. The scissors, action buttons and status
        # text can change without the corresponding row moving.
        return tuple(self.list_region(frame, box).copy() for box in (
            (45, 580, 105, 1250), (190, 580, 350, 1250),
        ))

    @staticmethod
    def same_list_rows(before, after):
        for old, new in zip(before, after):
            if old.shape != new.shape or not old.size:
                return False
            unchanged = np.max(cv2.absdiff(old, new), axis=2) <= 18
            # A local change is tolerated, but movement across a row is not.
            if unchanged.mean() < .97 or min(band.mean() for band in np.array_split(unchanged, 8)) < .90:
                return False
        return True

    def swipe_list(self, down):
        start, end = (700, 1080) if down else (1100, 700)
        dx, dy = self.list_offset
        speed = self.runner.live_setting('friend_refresh_speed', FRIEND_REFRESH_SPEED) if down else 500
        self.runner.swipe((310+dx, start+dy), (310+dx, end+dy), speed, reference=SIZE)
        self.runner.wait(.7)
        return self.await_screen('list_title', attempts=5)

    def open_list(self, refresh=False):
        frame = self.frame()
        score, pos = self.match(frame, 'friends_button')
        if score < .78:
            raise FarmStopped('好友采集：无法确认自己的好友入口。')
        self.tap(*pos)
        frame = self.await_screen('list_title')
        if refresh:
            self.runner.log('正在下拉刷新好友列表。')
            frame = self.swipe_list(down=True)
        return frame

    def visit_marked_from_list(self, frame, deadline, previous_entries, should_stop=None):
        """Only enter a row with a visible scissors badge; search the list if necessary."""
        stalls = 0
        while time.monotonic() + 25 < deadline and not (should_stop and should_stop()):
            for row_y in self.list_candidates(frame):
                identity = self.list_region(frame, (45, row_y-50, 350, row_y-18)).copy()
                if any(cv2.matchTemplate(identity, prior, cv2.TM_CCOEFF_NORMED)[0, 0] > .97
                       for prior in previous_entries):
                    continue
                previous_entries.append(identity)
                self.runner.log('好友列表已识别到剪刀标记，正在拜访。')
                self.tap_list(520, row_y)
                try:
                    return self.await_screen('return_home', attempts=8)
                except FarmStopped:
                    if self.runner.stop.is_set():
                        raise
                    current = self.frame()
                    if self.match(current, 'list_title')[0] < .84:
                        raise
                    # A list refresh can still be moving after the swipe. Retry
                    # only when the list and the same marked row are visible.
                    for current_y in self.list_candidates(current):
                        candidate = self.list_region(current, (45, current_y-50, 350, current_y-18))
                        if cv2.matchTemplate(candidate, identity, cv2.TM_CCOEFF_NORMED)[0, 0] > .97:
                            self.runner.log('好友列表仍在原页，已重新确认同一标记行，重试拜访一次。')
                            self.tap_list(520, current_y)
                            return self.await_screen('return_home', attempts=8)
                    raise FarmStopped('好友列表仍在显示，但无法确认原来的标记行，请检查手机。')
            before = self.list_row_strips(frame)
            frame = self.swipe_list(down=False)
            stalls = stalls + 1 if self.same_list_rows(before, self.list_row_strips(frame)) else 0
            if stalls >= 2:
                self.runner.log('好友列表未继续滚动，当前未发现其他可拜访的剪刀标记。')
                break
        self.tap_list(565, 430)
        self.await_screen('friends_button', threshold=.78, attempts=8)
        self.runner.log('已关闭好友列表并返回花园。')
        return None

    def refresh_for_target(self, deadline, previous_entries, should_stop=None):
        for attempt in range(3):
            if time.monotonic() + 25 >= deadline or (should_stop and should_stop()):
                return None
            frame = self.visit_marked_from_list(self.open_list(refresh=True), deadline, previous_entries, should_stop)
            if frame is not None:
                return frame
            if time.monotonic() + 25 >= deadline or (should_stop and should_stop()):
                return None
            self.runner.log(f'刷新后未找到可拜访好友（{attempt + 1}/3）。')
        self.runner.log('连续三次刷新没有可拜访好友，回家等待 2 分钟。')
        return None

    def run(self, deadline, should_stop=None):
        """Return True when the current day has no remaining friend quota."""
        r = self.runner
        quota = FriendQuota(r.data)
        if quota.remaining() == 0:
            return True
        if time.monotonic() + 25 >= deadline or (should_stop and should_stop()):
            return False
        self.fast_mode = r.live_setting('friend_fast_mode', False) is True
        crop = r.live_setting('friend_crop', ALL_FRIEND_CROPS)
        if crop not in FRIEND_CROP_CHOICES:
            raise FarmStopped('好友采集：请选择有效的采集作物。')
        samples = self.crop_samples(crop) if crop != ALL_FRIEND_CROPS else None
        previous_entries = []
        frame = self.refresh_for_target(deadline, previous_entries, should_stop)
        if frame is None:
            return False
        empty_streak = unknown_streak = 0
        while time.monotonic() + 18 < deadline and not (should_stop and should_stop()):
            if quota.remaining() == 0:
                break
            started = time.perf_counter()
            before = self.markers(frame)
            self.crop_issues = {}
            targets, unknown = self.target_crop_markers(frame, before, crop, samples) if samples and before else ([], False)
            reasons = '，'.join(f'{name} {count} 处' for name, count in self.crop_issues.items())
            timing = self.last_capture_timing or '取图耗时未记录'
            duration = (time.perf_counter() - started) * 1000
            r.log(f'好友采集：{timing}，识别 {duration:.0f} 毫秒，剪刀 {len(before)} 个' +
                  (f'，{reasons}。' if reasons else '。'))
            if samples is not None and before:
                if unknown and not targets:
                    empty_streak = 0
                    unknown_streak += 1
                    r.log(f'好友采集：部分作物无法确认，跳过当前好友（{unknown_streak}/3）。')
                else:
                    unknown_streak = 0
                    empty_streak = 0 if targets else empty_streak + 1
                while targets and quota.remaining() and time.monotonic() + 18 < deadline:
                    if should_stop and should_stop():
                        break
                    frame, collected = self.harvest_target(frame, before, targets[0], quota, deadline, should_stop)
                    if not collected:
                        break
                    empty_streak = 0
                    r.log(f'好友采集：已采集一株{crop}，今日剩余 {quota.remaining()} 次。')
                    before = self.markers(frame)
                    targets, _ = self.target_crop_markers(frame, before, crop, samples)
            elif before:
                empty_streak = unknown_streak = 0
                reference = frame.copy()
                overlay = self.open_scissors(before)
                frame, sent = self.harvest_current_friend(overlay, before, deadline, should_stop,
                                                          identity_reference=reference, quota=quota)
                if quota.remaining() == 0 or time.monotonic() + 18 >= deadline or (should_stop and should_stop()):
                    break
                residual = self.markers(frame)
                if residual:
                    r.log(f'好友采集：当前好友仍有 {len(residual)} 个标记，本次中断，返回自己的花园。')
                    break
                r.log(f'好友采集：已确认当前好友标记清空，共发送 {sent} 次触摸，今日剩余 {quota.remaining()} 次。')
            else:
                unknown_streak = 0
                empty_streak += 1
            if quota.remaining() == 0 or time.monotonic() + 18 >= deadline or (should_stop and should_stop()):
                break
            if empty_streak < 3 and unknown_streak < 3:
                switching = time.perf_counter()
                try:
                    next_frame = self.next_friend(frame)
                finally:
                    r.log(f'好友采集：切换和复查（含取图）耗时 {(time.perf_counter() - switching) * 1000:.0f} 毫秒。')
                if next_frame is not None:
                    frame = next_frame
                    continue
            elif unknown_streak >= 3:
                r.log('连续三位好友的作物无法确认，返回好友列表刷新。')
            else:
                r.log('连续三位好友无符合条件的可采作物，返回好友列表刷新。')
            self.go_home()
            frame = self.refresh_for_target(deadline, previous_entries, should_stop)
            if frame is None:
                return False
            empty_streak = unknown_streak = 0
        limited = quota.remaining() == 0
        if limited:
            try:
                self.ensure_home()
            except FarmStopped as exc:
                r.log(f'好友采集已满额，暂未确认回家。{exc}')
        else:
            self.go_home()
        return limited
