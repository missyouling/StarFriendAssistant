"""Grouped, screenshot-checked friend harvesting during a garden wait."""
import json
import hashlib
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

from farm import FRIEND_REFRESH_SPEED, FarmStopped, MAX_DEVICE_BATCH
from diagnostics import save_diagnostic
from crops import ALL_FRIEND_CROPS, CUSTOM_FRIEND_CROP, friend_crop_choices, friend_crop_sample_path
from page_positions import around, locate_template
import friend_icons

SIZE = friend_icons.FRIEND_SIZE
# The return button only appears near the lower-right corner of a friend's garden.
# Constraining this match prevents another similar astronaut icon from proving a visit.
RETURN_HOME_REGION = (475, 950, 630, 1210)
FRIEND_HEADER_REGION = (25, 145, 290, 220)
# Search around the quota label; this is not the rectangle handed to OCR.
GAME_QUOTA_SEARCH = (340, 1138, 462, 1166)
SMALL_SCISSORS_REGION = (65, 545, 630, 1035)
FAST_SCISSORS_REGION = (17, 656, 615, 1000)
WIDE_SCISSORS_REGION = (0, 490, 630, 1130)
BOARD_RIMS = ((108, 993, 148, 1021), (464, 934, 504, 962))
REGION_EDGE_MARGIN = 10
WIDE_BOARD_RIMS = ((228, 1041, 285, 1067), (332, 1006, 368, 1023))
CROP_MATCH_MIN = .86
CROP_MATCH_GAP = .08
CROP_RECHECK_MIN = .76  # Allows another screenshot, never a crop match.
PROBE_MISMATCH_MAX = .60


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
FRIEND_ROUND_LIMIT = 500
HARVEST_RECHECK_LIMIT = 3
GAME_TZ = timezone(timedelta(hours=8))


def game_day():
    return datetime.now(GAME_TZ).date().isoformat()


def parse_game_quota(text):
    """Return the displayed (used, limit), or None for any ambiguous OCR."""
    if not isinstance(text, str):
        return None
    match = re.fullmatch(r'\s*([0-9]{1,6})\s*/\s*([0-9]{1,6})\s*', text)
    if match is None:
        return None
    used, limit = map(int, match.groups())
    return (used, limit) if 0 <= used <= limit and limit > 0 else None


def game_quota_images(frame):
    """Find the complete digit run around the quota label's slash."""
    x1, y1, x2, y2 = GAME_QUOTA_SEARCH
    gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    foreground = (gray >= 185).astype(np.uint8)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(foreground, connectivity=8)
    # The icon and scenery are not part of the counter: its glyphs share a
    # baseline, height and near-uniform spacing, and contain a single slash.
    glyphs = sorted(
        (int(x), int(y), int(w), int(h), label)
        for label, (x, y, w, h, area) in enumerate(stats[1:], 1)
        if 3 <= w <= 13 and 13 <= h <= 20 and area >= 15
        and 2 <= y and y + h <= gray.shape[0] - 2
    )
    candidates = []
    for i, (x, y, w, h, label) in enumerate(glyphs):
        if not 27 <= x <= 85 or w > 10:
            continue
        rows, cols = np.nonzero(labels[y:y+h, x:x+w] == label)
        top, bottom = cols[rows < h // 3], cols[rows >= 2*h // 3]
        if (not len(top) or not len(bottom)
                or top.mean() - bottom.mean() < 3
                or any(np.count_nonzero(rows == row) > 4 for row in range(h))):
            continue
        def aligned(glyph):
            return abs(glyph[1] - y) <= 2 and abs(glyph[1] + glyph[3] - (y + h)) <= 2

        def adjacent(left, right):
            return (aligned(left) and aligned(right)
                    and 0 <= right[0] - left[0] - left[2] <= 9
                    and 7 <= right[0] - left[0] <= 17)

        start, end = i, i
        while start and adjacent(glyphs[start - 1], glyphs[start]):
            start -= 1
        while end + 1 < len(glyphs) and adjacent(glyphs[end], glyphs[end + 1]):
            end += 1
        run = glyphs[start:end+1]
        left, right = run[0][0], run[-1][0] + run[-1][2]
        if not (1 <= i-start <= 6 and 1 <= end-i <= 6
                and 9 <= left <= 41 and right <= gray.shape[1] - 6):
            continue
        # A clipped final zero can look like '1' to both OCR modes. Its
        # remaining left wall curls right at both ends, unlike a narrow '1'.
        gx, gy, gw, gh, gl = run[-1]
        if gw <= 6:
            rr, cc = np.nonzero(labels[gy:gy+gh, gx:gx+gw] == gl)
            upper = cc[rr < gh // 4]
            middle = cc[(rr >= gh // 3) & (rr < 2*gh // 3)]
            lower = cc[rr >= 3*gh // 4]
            if (len(upper) and len(middle) and len(lower)
                    and min(upper.mean(), lower.mean()) > middle.mean() + .8):
                continue
        # A split/partial character beside the run must not silently turn
        # a three-digit limit into a valid-looking two-digit one.
        selected = np.isin(labels, [g[4] for g in run])
        band = foreground[y+2:y+h-2, left:right+6] != 0
        stray = band & ~selected[y+2:y+h-2, left:right+6]
        if np.count_nonzero(stray) > 9:
            continue
        top_y = min(g[1] for g in run) - 2
        bottom_y = max(g[1] + g[3] for g in run) + 2
        core = selected[top_y:bottom_y, left-2:right+2]
        surround = cv2.dilate(core.astype(np.uint8), np.ones((3, 3), np.uint8)) != 0
        ink = (255 - gray[top_y:bottom_y, left-2:right+2]).astype(np.uint8)
        views = []
        for pixels in (np.where(surround, ink, 255), np.where(core, 0, 255)):
            image = Image.fromarray(np.pad(pixels.astype(np.uint8), 4, constant_values=255))
            views.append(image.resize((image.width * 4, image.height * 4), Image.Resampling.LANCZOS))
        candidates.append((views, (i-start, end-i)))
    return candidates[0] if len(candidates) == 1 else None


class FriendLimitState:
    """A game-day stop decision, never a local estimate of remaining touches."""

    def __init__(self, data, fingerprint):
        if not re.fullmatch(r'[0-9a-f]{64}', fingerprint):
            raise ValueError('设备指纹无效')
        self.path = Path(data) / 'friend_limits' / (fingerprint + '.json')

    def load(self, day):
        try:
            record = json.loads(self.path.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            return None
        if (isinstance(record, dict) and record.get('day') == day
                and record.get('source') in ('game_quota', 'friend_list')
                and isinstance(record.get('time'), str)
                and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d', record['time'])):
            return record
        return None

    def save(self, day, from_list):
        record = dict(day=day, source='friend_list' if from_list else 'game_quota',
                      time=datetime.now(GAME_TZ).strftime('%H:%M:%S'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(record), encoding='utf-8')
        temp.replace(self.path)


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


class FriendListLimit(Exception):
    """A stable, populated first page has no scissors. No numeric quota was read."""


class FriendHarvestNeedsReview(FarmStopped):
    def __init__(self, message, *, cleanup_attempted=False):
        super().__init__(message)
        self.cleanup_attempted = cleanup_attempted


class HighFriendReceiptOverflow(FriendHarvestNeedsReview):
    """Stable game quota, but the jump cannot be assigned to this batch."""

    def __init__(self, quota, message):
        super().__init__(message)
        self.quota = quota


class HighFriendRound:
    """Frozen IDs, not live row indices. A scheduler may recreate the harvester."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.ids = None
        self.cursor = 0
        self.current_id = None


def high_friend_receipt_path(data, fingerprint, account, day=None):
    if not isinstance(fingerprint, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', fingerprint):
        # Shared conservative scope for devices without verified identity.
        fingerprint = 'unknown'
    token = hashlib.sha256((fingerprint.lower() + ':' + account).encode('ascii')).hexdigest()
    return Path(data) / 'high_friend_receipts' / (day if day is not None else game_day()) / token


class _HighReceiptGuard:
    """Exclusive, per-day write-ahead marker. Never replay a possibly sent batch."""
    def __init__(self, data, device, account):
        self.path = high_friend_receipt_path(data, getattr(device, 'verified_fingerprint', None), account)

    def pending(self):
        return self.path.exists()

    def begin(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('xb') as f:
                f.write(b'pending\n')
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            raise FriendHarvestNeedsReview('高阶好友：无法安全登记本批操作，未发送采集。') from exc

    def confirm(self):
        try:
            self.path.unlink()
        except OSError as exc:
            raise FriendHarvestNeedsReview('高阶好友：游戏已确认本批，但无法清除待核验记录，已暂停。') from exc


def planet_matches(frame, samples):
    """Look across the upper garden rather than reusing the saved crop coordinates."""
    if not samples or not isinstance(frame, np.ndarray):
        return False
    # Compare normalized color, not just silhouettes or a blank patch of sky.
    area = cv2.resize(frame[:int(frame.shape[0] * .69)], None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
    for sample in samples:
        rgb = np.asarray(sample.convert('RGB'))
        base = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        if min(base.shape[:2]) < 12 or max(base.std(axis=(0, 1))) < 12:
            continue
        for scale in (1., .9, 1.1, .8, 1.2, .7, 1.3):
            patch = cv2.resize(base, None, fx=scale*.5, fy=scale*.5, interpolation=cv2.INTER_AREA)
            h, w = patch.shape[:2]
            if min(h,w) < 7 or h > area.shape[0] or w > area.shape[1]:
                continue
            scores = cv2.matchTemplate(area, patch, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x,y) = cv2.minMaxLoc(scores)
            if score < .89:
                continue
            region = area[y:y+h, x:x+w]
            if np.abs(region.astype(np.int16) - patch).mean() > 23:
                continue
            scores[max(0,y-h//2):y+h//2+1, max(0,x-w//2):x+w//2+1] = -1.
            if scores.max() <= score - .045:
                return True
    return False


class FriendHarvester:
    on_game_limit = None

    def __init__(self, runner):
        self.runner = runner
        device = getattr(runner, 'device', None)
        self.positions = {}
        self.icons = None
        self.icon_errors = {}
        data = getattr(runner, 'data', None)
        self.icon_dir = (Path(data) / 'friend_icons' if isinstance(data, (str, os.PathLike))
                         and callable(getattr(device, 'farm_view_identity', None)) else None)
        if self.icon_dir is not None:
            self.icons = friend_icons.IconLibrary(data, device)
        self.list_offset = (0, 0)
        self.fast_mode = False
        self.full_probe_scan = False
        self.region_issue = None
        self.last_reported_region_issue = None
        self.crop_issues = {}
        self.near_crop_matches = 0
        self.rim_templates = {}
        self.scissors_foreground_recovery = False
        self.last_capture_timing = None
        self.switch_capture_ms = 0.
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

    def frame(self, *, timeout_for=None):
        started = time.perf_counter()
        limits = {'timeout_for': timeout_for} if timeout_for is not None else {}
        frame = self.image_frame(self.runner.screenshot(**limits))
        elapsed = (time.perf_counter() - started) * 1000
        stages = getattr(getattr(self.runner, 'device', None), 'last_screenshot_timing', None)
        self.last_capture_timing = f'取图及归一化 {elapsed:.0f} 毫秒'
        if isinstance(stages, str):
            self.last_capture_timing += f'（{stages}）'
        return frame

    def icon_store(self, name, *, required=True):
        if self.icons is None:
            if not required:
                return None
            raise friend_icons.IconError('未确认手机和截图尺寸，请重新连接。')
        return self.icons.store(name, required=required)

    def check_builtin_conflict(self, frame, name, box):
        candidates = ('return_home', 'return_home_v2') if name == 'return_home' else (name,)
        for key in candidates:
            detail = {}
            hit = locate_template(frame, friend_icons.builtin(self, key), friend_icons.REGIONS[name],
                                  friend_icons.THRESHOLDS[name],
                                  friend_icons.SCALES, evidence=detail, ambiguity_margin=1.)
            if detail['ambiguous'] or (hit and not friend_icons.aligned(box, hit[1])):
                raise friend_icons.IconError('内置图标与框选位置冲突，请检查目标。')

    def accept_icon(self, name, hit, positions, force):
        score, box = hit
        point = friend_icons.center(box)
        if name == 'list_title':
            dx, dy = point[0]-314, point[1]-393
            if not (-30 <= dx <= 30 and -390 <= dy <= 172):
                raise FarmStopped('好友列表超出可操作区域，请检查界面。')
            self.list_offset = dx, dy
        positions.save(replace=force, **{name: box})
        return score, point

    def match(self, frame, name, region=None, force=False, *, evidence=None):
        default = RETURN_HOME_REGION if name == 'return_home' else (0, 0, *SIZE)
        candidates = ('return_home', 'return_home_v2') if name == 'return_home' else (name,)
        positions = self.positions.get(name) if region is None else None
        threshold = .78 if name == 'friends_button' else .84
        attempts = [(region or default, (1.,))]
        if positions is not None:
            if self.icon_dir is not None and self.icon_dir.is_dir() and name in friend_icons.LABELS:
                try:
                    versions = self.icons.versions(name)
                    hit = friend_icons.find_icon(self, frame, name, versions, evidence)
                    if hit:
                        self.check_builtin_conflict(frame, name, hit[1])
                        self.icon_errors.pop(name, None)
                        return self.accept_icon(name, hit, positions, force)
                except (friend_icons.IconError, OSError) as exc:
                    if self.icon_errors.get(name) != str(exc):
                        self.icon_errors[name] = str(exc)
                        size = self.runner.device.screen_size
                        self.runner.log(f'{friend_icons.LABELS[name]}（{size[0]}×{size[1]}）定位失败：{exc}'
                                        '请使用「重新识别页面位置 → 图标模板管理」。')
                        self.save_icon_diagnostic(frame, name)
                    return -1., (0, 0)
            cached = None if force else positions.box(name)
            if cached:
                attempts.insert(0, (around(cached, 65, SIZE), (1.,)))
            wider = (400, 845, *SIZE) if name == 'return_home' else (0, 0, *SIZE)
            attempts.append((wider, (1., .90, 1.10)))
        best = (-1., (0, 0))
        ambiguous = False
        for (left, top, right, bottom), scales in attempts:
            if positions is None:
                for candidate in candidates:
                    template = self.templates[candidate]
                    result = cv2.matchTemplate(frame[top:bottom, left:right], template, cv2.TM_CCOEFF_NORMED)
                    _, score, _, (x, y) = cv2.minMaxLoc(result)
                    height, width = template.shape[:2]
                    best = max(best, (score, (x + left + width//2, y + top + height//2)))
                return best
            hits = []
            for candidate in candidates:
                detail = {} if name == 'return_home' or evidence is not None else None
                hit = locate_template(frame, self.templates[candidate], (left, top, right, bottom),
                                      threshold, scales, evidence=detail)
                if evidence is not None:
                    evidence.append(detail)
                if detail and detail['ambiguous']:
                    ambiguous = True
                if hit:
                    hits.append(hit)
            if hits:
                return self.accept_icon(name, max(hits), positions, force)
        if name == 'return_home' and positions is not None and not ambiguous:
            hit = self.rescan_return_home(frame, candidates, threshold, evidence)
            if hit:
                return self.accept_icon(name, hit, positions, force)
        return best

    def save_icon_diagnostic(self, frame, name):
        try:
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            path = save_diagnostic(image, self.runner.data, 'friend_icon_' + name)
            self.runner.log(f'图标定位诊断图：{path}')
        except OSError as exc:
            self.runner.log(f'图标诊断图保存失败：{exc}')

    def return_home_row(self, frame):
        layout = self.card_layout(frame)
        if layout is not None:
            return layout[0][1], layout[0][3], len(layout[1])
        # A search visit can leave every visible card blue. This row bounds
        # the return button only, never the identity of a selected friend.
        hsv = cv2.cvtColor(frame[1000:], cv2.COLOR_BGR2HSV)
        cards = sorted(c for c in self.blue_cards(hsv, 1000) if c[2] >= 72)
        # The horizontal carousel can clip both ends, even inside its inset border.
        widest = max((c[2] for c in cards), default=0)
        cards = [c for c in cards if c[2] >= .90 * widest]
        if len(cards) < 3:
            return None
        top, width, height = (round(float(np.median([c[i] for c in cards]))) for i in (1, 2, 3))
        if any(abs(y - top) > .06 * height or abs(w - width) > .10 * width or
               abs(h - height) > .08 * height for _, y, w, h, _ in cards):
            return None
        if any(not 0 <= b[0] - a[0] - a[2] <= .25 * width for a, b in zip(cards, cards[1:])):
            return None
        return top, height, len(cards)

    def rescan_return_home(self, frame, candidates, threshold, evidence):
        row = self.return_home_row(frame)
        if row is None or row[2] < 2:
            return None
        top, height, _ = row
        # A visible return button sits above the friend cards on the right.
        region = (RETURN_HOME_REGION[0], top - round(1.45 * height),
                  SIZE[0], top - round(.10 * height))
        hits = []
        for candidate in candidates:
            detail = {}
            # Normalizing a tall screenshot can widen the icon without stretching it vertically.
            hit = locate_template(frame, self.templates[candidate], region, threshold, (.95, 1.05, (1.08, 1.)),
                                  evidence=detail)
            if evidence is not None:
                evidence.append(detail)
            if detail['ambiguous']:
                return None
            if hit:
                hits.append(hit)
        if len(hits) == 2:
            left, right = hits[0][1], hits[1][1]
            if (abs(left[0] + left[2] - right[0] - right[2]) > (left[2] - left[0]) or
                    abs(left[1] + left[3] - right[1] - right[3]) > (left[3] - left[1])):
                if evidence is not None:
                    evidence[-1]['ambiguous'] = True
                return None
        return max(hits, default=None)

    def require_return_home(self, frame, *, force=False):
        if force and self.return_home_row(frame) is None:
            self.report_return_home_failure(frame, [])
            raise FarmStopped('未能识别好友栏，请打开好友花园并关闭遮挡面板后重试。')
        evidence = []
        score, point = self.match(frame, 'return_home', force=force, evidence=evidence)
        if score < .84:
            self.report_return_home_failure(frame, evidence)
            raise FarmStopped('未能识别好友花园的回家按钮，请确认右下角「回家」可见并关闭遮挡后重试。')
        return score, point

    def report_return_home_failure(self, frame, evidence):
        size = self.runner.device.screen_size
        details = [item for item in evidence if item['score'] is not None]
        best = max(details, key=lambda item: item['score'], default=None)
        context = f'好友花园（{size[0]}×{size[1]}）回家定位诊断'
        if best:
            ambiguous = '，存在歧义候选' if any(item['ambiguous'] for item in details) else ''
            self.runner.log(f'{context}｜最高分 {best["score"]:.3f}（阈值 0.84）{ambiguous}，'
                            f'候选框 {best["box"]}，搜索范围 {best["roi"]}（归一化坐标）。')
        else:
            self.runner.log(f'{context}｜当前画面未能确认好友栏。')
        try:
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            if best:
                draw = ImageDraw.Draw(image)
                draw.rectangle(best['roi'], outline='#69dfff', width=2)
                draw.rectangle(best['box'], outline='#ffda77', width=3)
            path = save_diagnostic(image, self.runner.data, 'friend_return_home')
            self.runner.log(f'{context}｜诊断图：{path}')
        except OSError as exc:
            self.runner.log(f'{context}｜诊断图保存失败：{exc}')

    def redetect(self, image, name):
        frame = self.image_frame(image)
        if name == 'return_home':
            self.require_return_home(frame, force=True)
        elif self.match(frame, name, force=True)[0] < .84:
            raise FarmStopped('未能识别好友列表标题，请打开对应页面后重试。')

    def tap(self, x, y):
        self.runner.click((x, y), reference=SIZE)

    def await_screen(self, name, threshold=.84, attempts=4):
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

    @staticmethod
    def card_components(mask, top, selected):
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((11, 5), np.uint8))
        _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        return [(int(x), int(top + y), int(w), int(h), selected) for x, y, w, h, area in stats[1:]
                if 32 <= w <= 200 and 115 <= h <= 270 and area >= .56 * w * h]

    def blue_cards(self, hsv, top):
        blue = cv2.inRange(hsv, (77, 12, 214), (137, 86, 255))
        return self.card_components(blue, top, False)

    def card_layout(self, frame):
        # The selected card and its blue neighbors use different backgrounds.
        top = 1000
        hsv = cv2.cvtColor(frame[top:], cv2.COLOR_BGR2HSV)
        yellow = cv2.inRange(hsv, (5, 12, 210), (40, 110, 255))
        neighbors = self.blue_cards(hsv, top)
        selected_cards = [card for card in self.card_components(yellow, top, True) if card[2] >= 72]
        if not selected_cards and neighbors:
            # At the right edge the highlight can join the surrounding border.
            # Isolate the row using the full-width blue cards in this frame.
            widest = max(card[2] for card in neighbors)
            anchors = [card for card in neighbors if card[2] >= max(72, .9 * widest)]
            if len(anchors) >= 2:
                row_top = round(float(np.median([card[1] for card in anchors])))
                height = round(float(np.median([card[3] for card in anchors])))
                if all(abs(card[1] - row_top) <= .06 * height and
                       abs(card[3] - height) <= .08 * height for card in anchors):
                    row_start = row_top - top
                    row_yellow = yellow[row_start:row_start + height]
                    for card in self.card_components(row_yellow, row_top, True):
                        x, _, width, card_height, _ = card
                        if not (.86 * widest <= width <= 1.12 * widest and card_height >= .9 * height):
                            continue
                        gaps = [max(x, blue_x) - min(x + width, blue_x + blue_width)
                                for blue_x, _, blue_width, _, _ in anchors]
                        if any(-.08 * widest <= gap <= .25 * widest for gap in gaps):
                            selected_cards.append(card)
        if len(selected_cards) != 1:
            return None
        current = selected_cards[0]
        _, y, width, height, _ = current
        row = []
        for card in neighbors:
            left, card_top, card_width, card_height, _ = card
            if not (abs(card_top - y) <= height * .16 and .78 <= card_height / height <= 1.17
                    and card_width <= width * 1.12):
                continue
            bottom = card_top + card_height
            # A pale decoration can extend a blue component upwards. A shared
            # bottom with the selected card identifies the real row bounds.
            if card_top < y - 4 and abs(bottom - (y + height)) <= .04 * height:
                card = (left, y, card_width, bottom - y, False)
            row.append(card)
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
    def has_card_name(identity):
        return identity[1].std() >= 5

    @staticmethod
    def white_portrait(avatar):
        # In a blank portrait, template correlation carries no identity signal.
        # Look inside the ring so its highlight cannot count as a face.
        return float((avatar[12:36, 12:36] >= 225).mean()) >= .82

    @staticmethod
    def name_shape(ink):
        ink = np.clip(ink, 0, 255).astype(np.uint8)
        _, mask = cv2.threshold(ink, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        _, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
        keep = [i for i, (_, _, _, height, area) in enumerate(stats) if i and height >= 4 and area >= 4]
        mask = np.where(np.isin(labels, keep), 255, 0).astype(np.uint8)
        points = cv2.findNonZero(mask)
        if points is None:
            return None
        x, y, width, height = cv2.boundingRect(points)
        if width < 8 or height < 6:
            return None
        return (width / height, cv2.resize(mask[y:y+height, x:x+width], (100, 35),
                                           interpolation=cv2.INTER_AREA))

    @staticmethod
    def shape_score(first, second):
        if first is None or second is None or not .72 <= first[0] / second[0] <= 1.39:
            return 0.
        padded = cv2.copyMakeBorder(first[1], 4, 4, 6, 6, cv2.BORDER_CONSTANT)
        return float(cv2.matchTemplate(padded, second[1], cv2.TM_CCOEFF_NORMED).max())

    def review_white_avatar_switch(self, frame, layout, target_identity, selected,
                                   original_identity, alternatives, wanted):
        # Never accept a name match alone. Check both listings for competitors,
        # then confirm the old card moved left and the new page title agrees.
        if (wanted[0] < .90 or not self.white_portrait(target_identity[0]) or
                not self.white_portrait(selected[0]) or selected[0].std() >= 8):
            return None
        current, row = layout
        other_cards = [(card, self.card_identity(frame, card)) for card in row
                       if card != current and card[2] >= .86 * current[2]]
        other_ids = [identity for _, identity in other_cards]
        non_targets = [original_identity, *alternatives, *other_ids]
        if any(self.card_scores(target_identity, identity)[0] >= .80 or
               self.card_scores(selected, identity)[0] >= .80 for identity in non_targets):
            return None
        x, _, width, _, _ = current
        if not any(-.08*width <= x - (card[0] + card[2]) <= .25*width and
                   self.confirmed_card(self.card_scores(original_identity, identity))
                   for card, identity in other_cards):
            return None
        # The title is white on dark blue, while the card is darker text
        # on a light background. Compare tight glyph silhouettes, not color.
        title = cv2.cvtColor(frame[164:200, 113:247], cv2.COLOR_BGR2GRAY)
        header_shape = self.name_shape(np.maximum(title.astype(np.int16) - 175, 0) * 3)
        head_scores = [self.header_name_shape_score(self.name_shape(identity[1]), header_shape)
                       for identity in (target_identity, selected)]
        score = min(head_scores)
        competing = max((self.header_name_shape_score(self.name_shape(identity[1]), header_shape)
                         for identity in non_targets), default=0.)
        return score if score >= .44 and score - competing >= .16 else None

    @classmethod
    def header_name_shape_score(cls, first, second):
        # The header and carousel render the same glyphs at different font sizes.
        # One-pixel stroke/raster differences survive binary tight-cropping and
        # resizing. Smooth both normalized silhouettes equally, including every
        # competing name; keep the existing score and uniqueness thresholds.
        if first is None or second is None:
            return 0.
        first = first[0], cv2.GaussianBlur(first[1], (3, 3), 0)
        second = second[0], cv2.GaussianBlur(second[1], (3, 3), 0)
        return cls.shape_score(first, second)

    @staticmethod
    def avatar_score(left, right):
        if min(left.std(), right.std()) < 8:
            return 0.
        return float(cv2.matchTemplate(left, right, cv2.TM_CCOEFF_NORMED)[0, 0])

    @classmethod
    def card_scores(cls, left, right):
        old_avatar, old_name = left
        avatar, name = right
        avatar_score = cls.avatar_score(old_avatar, avatar)
        if not (cls.has_card_name(left) and cls.has_card_name(right)):
            return 0., avatar_score
        padded = cv2.copyMakeBorder(old_name, 4, 4, 6, 6, cv2.BORDER_CONSTANT)
        name_score = cv2.matchTemplate(padded, name, cv2.TM_CCOEFF_NORMED).max()
        return float(name_score), avatar_score

    @staticmethod
    def header_avatar_score(frame, card, avatar):
        # Match the center of the portrait across scales, away from the ring and badge.
        x, y, _, bottom = FRIEND_HEADER_REGION
        portrait = cv2.cvtColor(frame[y:bottom, x:x+130], cv2.COLOR_BGR2GRAY)
        portrait = cv2.GaussianBlur(portrait, (3, 3), 0)
        center = avatar[12:36, 12:36]
        if center.std() < 8:
            return 0.
        _, _, width, height, _ = card
        best = 0.
        for scale in (.9, 1., 1.1, 1.2):
            patch = cv2.resize(center, (round(.26 * width * scale), round(.18 * height * scale)))
            patch = cv2.GaussianBlur(patch, (3, 3), 0)
            score = cv2.matchTemplate(portrait, patch, cv2.TM_CCOEFF_NORMED).max()
            best = max(best, float(score))
        return best

    @staticmethod
    def confirmed_card(scores):
        name, avatar = scores
        return name >= .86 and avatar >= .78

    @classmethod
    def same_card_during_swipe(cls, left, right):
        scores = cls.card_scores(left, right)
        if cls.has_card_name(left) and cls.has_card_name(right):
            return cls.confirmed_card(scores)
        return scores[1] >= .90

    @staticmethod
    def review_card_avatar(left, right, scores):
        name, avatar = scores
        if name < .94 or avatar < .70:
            return 0.
        # Smoothing each card's thin strokes reduces subpixel sampling changes
        # when the blue card is redrawn as a slightly larger highlighted card.
        first = cv2.GaussianBlur(left[0], (5, 5), .85)
        second = cv2.GaussianBlur(right[0], (5, 5), .85)
        if min(first.std(), second.std()) < 8:
            return 0.
        return float(cv2.matchTemplate(first, second, cv2.TM_CCOEFF_NORMED)[0, 0])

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

    def switch_frame(self):
        started = time.perf_counter()
        try:
            return self.frame()
        finally:
            self.switch_capture_ms += (time.perf_counter() - started) * 1000

    def switch_diagnostic(self, before, after, action, evidence, *, original_card, target_card=None,
                          final_layout=None, point=None):
        self.runner.log(f'好友切换复核｜{action}（归一化坐标）｜' + '；'.join(evidence))
        highlight = final_layout[0] if final_layout else None
        neighbor = self.adjacent_card(*final_layout) if final_layout else None
        comparisons = (
            ('before', before, target_card, original_card, '黄框目标、蓝框原卡、红圈点击点'),
            ('after', after, highlight, neighbor, '黄框高亮卡、蓝框右邻'),
        )
        for label, frame, yellow, blue, legend in comparisons:
            try:
                image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                draw = ImageDraw.Draw(image)
                for card, color in ((yellow, '#ffda77'), (blue, '#69dfff')):
                    if card is not None:
                        x, y, width, height, _ = card
                        draw.rectangle((x, y, x + width - 1, y + height - 1), outline=color, width=3)
                if label == 'before' and point is not None:
                    x, y = point
                    draw.ellipse((x-8, y-8, x+8, y+8), outline='#ff4d64', width=3)
                path = save_diagnostic(image, self.runner.data, 'friend_switch_' + label)
                self.runner.log(f'好友切换诊断图（{label}）：{path}（{legend}，仅标注已定位内容）')
            except (OSError, ValueError):
                pass

    def next_friend(self, frame):
        self.switch_capture_ms = 0.
        layout = self.card_layout(frame)
        if layout is None or self.match(frame, 'return_home')[0] < .84:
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
            self.runner.log('好友采集：当前好友右侧没有可选卡片，向左滑一格查找下一位。')
            self.runner.swipe(start, end, 500, reference=SIZE)
            # Keep the selected friend as the anchor while the carousel moves.
            # A new slot must be adjacent to that friend, even after recentering.
            layout = None
            pending_target = None
            stable_end = 0
            evidence = []
            for _ in range(8):
                self.runner.wait(.45)
                frame = self.switch_frame()
                layout = self.card_layout(frame)
                home = self.match(frame, 'return_home')[0]
                header = self.friend_similarity(previous, frame)
                visible = self.card_identity(frame, layout[0]) if layout else None
                selected = self.card_scores(selected_identity, visible) if visible is not None else (0., 0.)
                evidence.append(f'回家 {home:.3f}，页首 {header:.3f}，原卡姓名/头像 {selected[0]:.3f}/{selected[1]:.3f}，'
                                f'高亮卡 {layout[0][:4] if layout else "未定位"}')
                if layout is None or home < .84 or header < .98:
                    pending_target = None
                    stable_end = 0
                    continue
                nameless = not (self.has_card_name(selected_identity) and self.has_card_name(visible))
                if not (self.confirmed_card(selected) or
                        (nameless and selected[1] >= .90 and
                         self.header_avatar_score(frame, layout[0], visible[0]) >= .84)):
                    pending_target = None
                    stable_end = 0
                    continue
                candidate = self.adjacent_card(*layout)
                if candidate is None:
                    pending_target = None
                    stable_end += 1
                    continue
                stable_end = 0
                identity = self.card_identity(frame, candidate)
                if (pending_target is not None and abs(candidate[0] - pending_target[0]) <= 3 and
                        self.same_card_during_swipe(pending_target[1], identity)):
                    current, row = layout
                    target = candidate
                    break
                pending_target = candidate[0], identity
            if target is None:
                if stable_end < 2:
                    self.switch_diagnostic(previous, frame, f'左滑 {start} → {end}', evidence,
                                           original_card=current, final_layout=layout)
                    self.stop_for_frame(frame, '好友采集：左滑后未能确认好友栏稳定，请检查手机。')
                self.runner.log('好友栏左滑一格后未出现下一位，本轮检查结束。')
                return None
        original = frame
        original_identity = self.card_identity(frame, current)
        target_identity = self.card_identity(frame, target)
        target_has_name = self.has_card_name(target_identity)
        original_has_name = self.has_card_name(original_identity)
        alternatives = [self.card_identity(frame, card) for card in row
                        if card not in (current, target) and card[2] >= .86 * current[2]]
        tx, ty, tw, th, _ = target
        point = (tx + tw//2, ty + round(th*.32))
        action = f'原卡 {current[:4]}，右邻 {target[:4]}，点击 {point}'
        evidence = []
        retried = False
        left_original = False
        stable = 0
        pending_identity = None
        self.tap(*point)
        for attempt in range(8):
            frame = self.switch_frame()
            layout = self.card_layout(frame)
            home = self.match(frame, 'return_home')[0]
            header = self.friend_similarity(original, frame)
            if layout is None or home < .84:
                stable = 0
                pending_identity = None
                evidence.append(f'第 {attempt+1} 帧回家 {home:.3f}，页首 {header:.3f}，好友栏未确认')
            else:
                selected = self.card_identity(frame, layout[0])
                wanted = self.card_scores(target_identity, selected)
                old = self.card_scores(original_identity, selected)
                selected_has_name = self.has_card_name(selected)
                missing_names = [label for label, present in (('原卡', original_has_name),
                                 ('目标', target_has_name), ('高亮卡', selected_has_name)) if not present]
                avatar_review = 0.
                header_avatar = None
                header_name = None
                competing = False
                review = None
                if header < .98 and not self.confirmed_card(old):
                    if self.confirmed_card(wanted):
                        return frame
                    if target_has_name and selected_has_name:
                        header_name = self.review_white_avatar_switch(
                            frame, layout, target_identity, selected, original_identity, alternatives, wanted)
                        if header_name is not None:
                            review = '白头像，页首与高亮卡姓名复核'
                        else:
                            avatar_review = self.review_card_avatar(target_identity, selected, wanted)
                        if header_name is None and avatar_review >= .88:
                            for identity in (original_identity, *alternatives):
                                scores = self.card_scores(identity, selected)
                                if (self.confirmed_card(scores) or
                                        self.review_card_avatar(identity, selected, scores) >= .88):
                                    competing = True
                                    break
                            review = '姓名和头像平滑复核'
                    elif wanted[1] >= .90:
                        header_avatar = self.header_avatar_score(frame, target, target_identity[0])
                        if header_avatar >= .84:
                            # Check full cards on both frames for a shared avatar.
                            other_cards = (self.card_identity(frame, card) for card in layout[1]
                                           if card != layout[0] and card[2] >= .86 * layout[0][2])
                            # The card background and avatar ring are similar across friends.
                            center = selected[0][12:36, 12:36]
                            competing = any(self.avatar_score(identity[0][12:36, 12:36], center) >= .82
                                            for identity in (original_identity, *alternatives, *other_cards))
                            review = '姓名区域空白，页首与高亮卡头像复核'
                if review and not competing:
                    if (pending_identity is not None and pending_identity[0] == review and
                            self.friend_similarity(pending_identity[1], frame) >= .98):
                        detail = (f'页首头像 {header_avatar:.3f}' if header_avatar is not None else
                                  f'页首姓名 {header_name:.3f}' if header_name is not None else
                                  f'姓名 {wanted[0]:.3f}，平滑复核 {avatar_review:.3f}')
                        self.runner.log(f'好友采集：连续两帧确认右邻身份（{review}），'
                                        f'卡片头像 {wanted[1]:.3f}，{detail}。')
                        return frame
                    pending_identity = review, frame
                else:
                    pending_identity = None
                neighbor = self.adjacent_card(*layout)
                scores = self.card_scores(target_identity, self.card_identity(frame, neighbor)) if neighbor else (0., 0.)
                evidence.append(f'第 {attempt+1} 帧回家 {home:.3f}，页首 {header:.3f}，高亮卡 {layout[0][:4]}，'
                                f'姓名/头像 目标 {wanted[0]:.3f}/{wanted[1]:.3f}，原卡 {old[0]:.3f}/{old[1]:.3f}，'
                                f'右邻 {neighbor[:4] if neighbor else "未定位"} {scores[0]:.3f}/{scores[1]:.3f}' +
                                (f'，头像平滑复核 {avatar_review:.3f}' if avatar_review else '') +
                                (f'，姓名区域空白（{"、".join(missing_names)}）' if missing_names else '') +
                                 (f'，页首头像 {header_avatar:.3f}' if header_avatar is not None else '') +
                                 (f'，页首姓名 {header_name:.3f}' if header_name is not None else '') +
                                 ('，默认头像无有效纹理，需页首姓名及原卡位移复核'
                                  if wanted[1] == 0. and self.white_portrait(selected[0]) else '') +
                                 ('，存在其他候选头像或身份相近' if competing else ''))
                still_original = header >= .98 and self.confirmed_card(old) and not self.confirmed_card(wanted)
                if header < .98 and not self.confirmed_card(old):
                    left_original = True
                if (still_original and neighbor and self.confirmed_card(scores) and
                        all(abs(a-b) <= 3 for a, b in zip(neighbor[:4], target[:4]))):
                    stable += 1
                else:
                    stable = 0
                if stable >= 3 and not left_original and not retried and attempt < 7:
                    self.runner.log(f'好友采集：连续三帧确认仍在原好友且右邻稳定，复点一次 {point}。')
                    self.tap(*point)
                    retried = True
                    stable = 0
            if attempt < 7:
                self.runner.wait(.5)
        self.switch_diagnostic(original, frame, action, evidence, original_card=current, target_card=target,
                               final_layout=layout, point=point)
        retry_note = '已复点一次' if retried else '未重复点击'
        self.stop_for_frame(frame, f'好友采集已暂停：未确认所点的相邻好友已选中。请检查好友栏，{retry_note}。',
                            error=FriendHarvestNeedsReview)

    def board_offset(self, frame, *, wide=False):
        boxes = WIDE_BOARD_RIMS if wide else BOARD_RIMS
        if wide not in self.rim_templates:
            prefix = 'board_rim_wide_' if wide else 'board_rim_'
            rims = []
            for index in range(len(boxes)):
                path = self.asset_dir / f'{prefix}{index + 1}.png'
                with Image.open(path) as image:
                    rims.append(np.asarray(image.convert('L')))
            self.rim_templates[wide] = rims
        x1 = min(box[0] for box in boxes) - 46
        y1 = min(box[1] for box in boxes) - 46
        x2 = min(SIZE[0], max(box[2] for box in boxes) + 46)
        y2 = min(SIZE[1], max(box[3] for box in boxes) + 46)
        gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
        offsets = []
        for raw_box, template in zip(boxes, self.rim_templates[wide]):
            box = shift_friend_region(raw_box, -x1, -y1)
            search = around(box, 46, (gray.shape[1], gray.shape[0]))
            hit = locate_template(gray, template, search, .88)
            if hit is None:
                return None
            _, (left, top, _, _) = hit
            offsets.append((left - box[0], top - box[1]))
        (x1, y1), (x2, y2) = offsets
        if abs(x1 - x2) > 6 or abs(y1 - y2) > 6:
            return None
        return round((x1 + x2) / 2), round((y1 + y2) / 2)

    def probe_positions(self):
        device = getattr(self.runner, 'device', None)
        if isinstance(getattr(device, 'screen_size', None), tuple):
            return device.page_positions('friend_crop_probe')
        return None

    def probe_calibration(self, frame):
        for wide in (False, True):
            offset = self.board_offset(frame, wide=wide)
            if offset is not None:
                return wide, offset
        return None

    def probe_record(self, crop):
        positions = self.probe_positions()
        record = positions.values.get(crop) if positions is not None else None
        if (isinstance(record, list) and len(record) == 3 and
                all(type(value) is int for value in record) and
                0 <= record[0] < SIZE[0] and 0 <= record[1] < SIZE[1] and record[2] in (0, 1)):
            return tuple(record)
        return None

    def probe_crop(self, frame, record, crop, samples):
        if record is None:
            return '复查', '尚未设置当前设备的预筛位置'
        x, y, wide = record
        offset = self.board_offset(frame, wide=bool(wide))
        if offset is None:
            return '复查', '花圃锚点未确认'
        x, y = x + offset[0], y + offset[1]
        if not (20 <= x < SIZE[0] - 20 and 16 <= y < SIZE[1] - 16):
            return '复查', '预筛位置超出画面'
        region = (max(0, x-65), max(0, y-95), min(SIZE[0], x+65), min(SIZE[1], y+62))
        markers = self.scan_markers(frame, region)
        candidates = [marker for marker in markers if all(abs(a-b) <= 12 for a, b in
                      zip(self.crop_point(marker, 36), (x, y)))]
        if len(candidates) != 1:
            return '复查', '预筛位置未确认唯一小剪刀'
        sample_region = self.crop_patch(frame, candidates[0], markers)
        if sample_region is None:
            return '复查', '花朵被遮挡'
        _, patch = sample_region
        if patch.std(axis=(0, 1)).max() < 12:
            return '复查', '花朵细节不足'
        scores = self.crop_scores(patch, samples)
        score, name = scores[0]
        target_score = next(value for value, species in scores if species == crop)
        detail = f'目标分数 {target_score:.3f}'
        if self.confirmed_crop(scores):
            return ('命中' if name == crop else '不匹配'), detail
        if target_score <= PROBE_MISMATCH_MAX:
            return '不匹配', detail
        return '复查', detail + '，匹配不确定'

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
        if self.full_probe_scan:
            return self.scan_markers(frame, WIDE_SCISSORS_REGION)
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
                break
            points.append((x + x1, y + y1))
            scores[max(0, y-20):y+21, max(0, x-20):x+21] = 0
        if not self.scissors_foreground_recovery:
            return points
        # Bright flowers shine through the translucent bubble. A correct blade
        # and handle can then have a poor whole-background correlation. Retain
        # the old detector unchanged, and recover only independently verified
        # foreground shapes. This reuses the same frame and correlation map.
        hue, sat, value = cv2.split(cv2.cvtColor(template, cv2.COLOR_BGR2HSV))
        handle = (hue < 28) & (sat > 100) & (value > 130)
        blade = (sat < 65) & (value > 135)
        height, width = template.shape[:2]
        candidates = foreground.copy()
        for px, py in points:
            x, y = px - x1, py - y1
            candidates[max(0, y-20):y+21, max(0, x-20):x+21] = -1
        for _ in range(256):
            _, score, _, (x, y) = cv2.minMaxLoc(candidates)
            if score < .86:
                break
            patch = region[y:y+height, x:x+width]
            ph, ps, pv = cv2.split(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV))
            orange = (ph < 28) & (ps > 80) & (pv > 110)
            white = (ps < 90) & (pv > 120)
            # Both parts must occupy the template's own pixel geometry; broad
            # orange flowers/white petals do not count as scissors.
            valid = (bool(handle.any()) and bool(blade.any())
                     and float(orange[handle].mean()) >= .78
                     and float(white[blade].mean()) >= .90
                     and np.count_nonzero(orange & handle) / max(1, np.count_nonzero(orange)) >= .65)
            radius = 20 if valid else 3
            candidates[max(0, y-radius):y+radius+1, max(0, x-radius):x+radius+1] = -1
            if valid:
                points.append((x + x1, y + y1))
        return points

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

    def crop_scores(self, patch, samples):
        return sorted(((self.crop_score(patch, sample), name) for name, sample in samples.items()), reverse=True)

    @staticmethod
    def confirmed_crop(scores):
        score = scores[0][0]
        second = scores[1][0] if len(scores) > 1 else -1.
        return score >= CROP_MATCH_MIN and score - second >= CROP_MATCH_GAP

    def target_crop_markers(self, frame, markers, crop, samples, *, first_only=False):
        targets = []
        self.crop_issues = {}
        self.near_crop_matches = 0
        self.confirmed_friend_crops = set()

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
            scores = self.crop_scores(patch, samples)
            score, name = scores[0]
            if self.confirmed_crop(scores):
                self.confirmed_friend_crops.add(name)
                if name == crop:
                    targets.append(marker)
                    if first_only:
                        break
            else:
                if name == crop and CROP_RECHECK_MIN <= score < CROP_MATCH_MIN:
                    self.near_crop_matches += 1
                issue('样本分数低' if score < CROP_MATCH_MIN else '作物匹配歧义')
        return targets, bool(self.crop_issues)

    def crop_samples(self, crop):
        samples = {}
        for name in friend_crop_choices(self.runner.data)[1:]:
            # The legacy slot has no species name and can duplicate a named sample.
            if name == CUSTOM_FRIEND_CROP and crop != name:
                continue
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

    def open_target_scissors(self, target):
        # The bubble is a hit target in its own right. A tap below it can land
        # on the overlapping artwork or the ground of a different plot.
        self.tap(*self.crop_point(target, 0))
        for attempt in range(HARVEST_RECHECK_LIMIT):
            if attempt:
                self.runner.wait(.35)
            overlay = self.frame()
            if self.match(overlay, 'large_scissors')[0] >= .80:
                break
        return overlay

    def selected_plot(self, garden, overlay, markers):
        """Locate the new gold V along the front edges of the selected tile."""
        blue, green, red = cv2.split(overlay)
        # The garden stays in place when the overlay opens. Exclude existing
        # gold scenery and glints, then require two sloped edges at the same tip.
        lit = ((red >= 215) & (green >= 167) & (cv2.subtract(red, blue) >= 55) &
               (cv2.subtract(green, blue) >= 33) &
               (cv2.subtract(red, garden[:, :, 2]) >= 45) &
               (cv2.subtract(green, garden[:, :, 1]) >= 35))
        across = np.arange(5, 39)
        # Scissors float above the crop. Allow height variation between crops
        # and reject shapes with incomplete or ambiguous support.
        tips = np.arange(78, 132)[:, None]
        slopes = np.rint(.46 * across).astype(int)
        tolerance = np.arange(-5, 6)
        matches = []
        for marker in markers:
            x, y = self.crop_point(marker, 0)
            if not (across[-1] <= x < lit.shape[1]-across[-1] and
                    y + tips[0, 0] - slopes[-1] + tolerance[0] >= 0 and
                    y + tips[-1, 0] + tolerance[-1] < lit.shape[0]):
                continue
            rows = (y + tips - slopes)[:, :, None] + tolerance
            left = lit[rows, (x-across)[None, :, None]].any(axis=2).mean(axis=1)
            right = lit[rows, (x+across)[None, :, None]].any(axis=2).mean(axis=1)
            if np.any(np.minimum(left, right) >= .55):
                matches.append(marker)
        return matches[0] if len(matches) == 1 else None

    def friend_similarity(self, original, current):
        """Compare visible name/avatar headers, never two scissors overlays."""
        x1, y1, x2, y2 = FRIEND_HEADER_REGION
        a = original[y1:y2, x1:x2]
        b = current[y1:y2, x1:x2]
        if a.shape != b.shape or not a.size:
            return 0.
        return float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0])

    def confirm_friend_identity(self, reference, frame, *, retries=2):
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
        for _ in range(retries):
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
        """Harvest verified batches. A None frame signals a scheduling interruption."""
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

        def confirmed_garden(current):
            if self.match(current, 'large_scissors')[0] >= .80:
                self.tap(550, 250)
                current = self.await_screen('return_home', attempts=5)
            elif self.match(current, 'return_home')[0] < .84:
                current = self.await_screen('return_home', attempts=5)
            current = self.confirm_friend_identity(reference, current)
            if self.match(current, 'large_scissors')[0] >= .80:
                raise FarmStopped('好友采集：关闭剪刀弹层后仍有弹层遮挡，未确认好友身份，已停止。')
            if self.match(current, 'return_home')[0] < .84:
                raise FarmStopped('好友采集：未确认好友花园，已停止点击。')
            return current

        while True:
            if interrupted():
                r.log('好友采集：中断后续点击，优先返回花园检查种植。')
                confirmed_garden(frame)
                return None, sent
            score, pos = self.match(frame, 'large_scissors')
            if score >= .80 and remaining:
                group = min(remaining, 1 if round_sent == 0 else MAX_DEVICE_BATCH)
                interval = r.live_setting('friend_interval_ms', r.friend_interval_ms)
                if interrupted((group - 1) * interval / 1000):
                    r.log('好友采集：剩余连点时间不足，优先返回花园检查种植。')
                    confirmed_garden(frame)
                    return None, sent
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
            counts = []
            for attempt in range(HARVEST_RECHECK_LIMIT):
                if attempt:
                    if interrupted():
                        return None, sent
                    r.wait(.5)
                    frame = confirmed_garden(self.frame())
                current = self.markers(frame)
                counts.append(len(current))
                if len(counts) >= 2 and counts[-1] == counts[-2] < len(before):
                    break
            else:
                if quota is not None and self.game_reports_limit(quota, last_touch_frame, frame):
                    return frame, sent
                if quota is not None and quota.remaining() == 0:
                    return frame, sent
                r.log(f'好友采集：连续 {HARVEST_RECHECK_LIMIT} 帧未确认剩余数量减少，'
                      f'批前 {len(before)}，复查 {counts}，跳过当前好友。')
                self.harvest_diagnostic(reference, 'friend_before_batch')
                self.harvest_diagnostic(frame, 'friend_after_batch')
                return frame, sent
            if not current:
                r.log(f'好友采集：已确认本好友小剪刀全部消失（共发送 {sent} 次触摸）。')
                return frame, sent
            if quota is not None and quota.remaining() == 0:
                return frame, sent
            r.log(f'好友采集：本轮标记 {len(before)} → {len(current)}，继续采集同一好友剩余标记。')
            if interrupted():
                return None, sent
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

    def harvest_diagnostic(self, frame, label):
        try:
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            path = save_diagnostic(image, self.runner.data, label)
            self.runner.log(f'好友采集诊断图：{path}')
        except (OSError, ValueError) as exc:
            self.runner.log(f'好友采集诊断图保存失败：{exc}')

    def harvest_target(self, frame, original_markers, targets, quota, deadline, should_stop):
        """Return None for a skipped selection, False for unconfirmed harvest, True for success."""
        target = targets[0]
        confirmed = set(targets)
        overlay = self.open_target_scissors(target)
        if quota.remaining() == 0 or (should_stop and should_stop()) or time.monotonic() + 18 >= deadline:
            return self.close_target_overlay(frame, overlay), False
        score, point = self.match(overlay, 'large_scissors')
        selected = self.selected_plot(frame, overlay, original_markers) if score >= .80 else None
        if selected != target:
            current = self.close_target_overlay(frame, overlay)
            detail = f'金色边框对应其他地块 {selected}' if selected else '未确认唯一选中地块的金色边框'
            self.runner.log(f'好友采集：目标 {target}，{detail}，本次未发送修剪。')
            if selected is not None:
                self.harvest_diagnostic(overlay, 'friend_selection_mismatch')
            return current, None
        if not quota.reserve(1):
            return self.close_target_overlay(frame, overlay), False
        self.tap(*point)
        after_touch = self.frame()
        try:
            current = self.close_target_overlay(frame, after_touch)
        except FarmStopped as exc:
            if self.game_reports_limit(quota, after_touch):
                return after_touch, False
            detail = str(exc).removeprefix('好友采集：')
            self.stop_for_frame(after_touch, f'好友采集：采后复核失败。{detail}', FriendHarvestNeedsReview)
        # The game can harvest a neighboring crop. Accept one unambiguous
        # disappearance in the set that matched before this touch.
        def nearby(marker, others):
            x, y = marker
            return any(abs(x - other_x) <= 8 and abs(y - other_y) <= 8 for other_x, other_y in others)

        changes = []
        for attempt in range(HARVEST_RECHECK_LIMIT):
            remaining = self.markers(current)
            removed = {marker for marker in original_markers if not nearby(marker, remaining)}
            added = [marker for marker in remaining if not nearby(marker, original_markers)]
            changes.append(f'{len(remaining)} 个，消失 {sorted(removed)}，新增 {added}')
            if (len(removed) == 1 and removed <= confirmed and not added and
                    len(remaining) == len(original_markers) - 1 and (remaining or attempt > 0)):
                harvested, = removed
                if harvested != target:
                    self.runner.log(f'好友采集：计划目标 {target}，实际确认采到同品种 {harvested}，重新识别剩余目标。')
                return current, True
            if attempt + 1 < HARVEST_RECHECK_LIMIT:
                if (should_stop and should_stop()) or time.monotonic() + 18 >= deadline:
                    return current, False
                self.runner.wait(.4)
                current = self.close_target_overlay(frame, self.frame())
        if self.game_reports_limit(quota, after_touch, current):
            return current, False
        self.runner.log(f'好友采集：指定作物采后 {HARVEST_RECHECK_LIMIT} 次仍未确认有效进展，'
                        f'目标 {target}，采前 {len(original_markers)} 个。' + '。'.join(changes) + '。跳过当前好友。')
        self.harvest_diagnostic(frame, 'friend_target_before')
        self.harvest_diagnostic(current, 'friend_target_after')
        return current, False

    def recheck_crop_targets(self, frame, crop, samples, interrupted):
        current = frame
        markers, targets = [], []
        for attempt in range(2, HARVEST_RECHECK_LIMIT + 1):
            if interrupted(18):
                return current, markers, targets
            self.runner.wait(.35)
            current = self.close_target_overlay(frame, self.frame())
            markers = self.markers(current)
            targets, _ = self.target_crop_markers(current, markers, crop, samples)
            reasons = '，'.join(f'{reason} {count} 处' for reason, count in self.crop_issues.items())
            self.runner.log(f'好友采集：同一好友第 {attempt} 次复查，「{crop}」匹配 {len(targets)}/{len(markers)}'
                            + (f'，{reasons}。' if reasons else '。'))
            if targets:
                return current, markers, targets
        self.runner.log(f'好友采集：连续 {HARVEST_RECHECK_LIMIT} 帧无法确认指定作物，跳过当前好友。')
        self.harvest_diagnostic(current, 'friend_crop_recheck')
        return current, markers, targets

    def close_target_overlay(self, reference, frame):
        if self.match(frame, 'large_scissors')[0] >= .80:
            self.tap(550, 250)
            frame = self.await_screen('return_home', attempts=5)
        elif self.match(frame, 'return_home')[0] < .84:
            # Harvest animation can hide the home button after the popup disappears.
            frame = self.await_screen('return_home', attempts=5)
        frame = self.confirm_friend_identity(reference, frame)
        if self.match(frame, 'large_scissors')[0] >= .80 or self.match(frame, 'return_home')[0] < .84:
            self.stop_for_frame(frame, '好友采集：未确认回到同一位好友的花园。')
        return frame

    def go_home(self):
        frame = self.await_screen('return_home')
        _, pos = self.require_return_home(frame)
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
        if self.match(frame, 'return_home')[0] >= .84:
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

    def unmarked_first_page(self, frame):
        """Called only after opening/refreshing the list, never after paging down."""
        if self.list_candidates(frame):
            return False
        # Relative to the confirmed title. Include the partially visible last
        # badge, which is deliberately excluded from the list of tappable rows.
        area = self.list_region(frame, (40, 550, 590, 1274))
        if area.shape[:2] != (724, 550):
            return False
        light, edges = friend_icons.list_bands(area)
        if not len(edges) or not 20 <= edges[0, 0] <= 42:
            return False
        for i, (top, bottom) in enumerate(edges):
            if i and not 111 <= top - edges[i-1, 0] <= 134:
                return False
            height = bottom - top
            if not 98 <= height <= 120 and not (bottom >= 720 and height >= 72):
                return False
            # Require a name, a visible orange visit button, and a clear
            # badge area. A covered or faint icon is not evidence of absence.
            if light[top+14:top+49, 86:310].mean() > .992:
                return False
            button = area[top+55:min(top+90, bottom), 425:535]
            if (cv2.inRange(button, (45, 110, 200), (175, 215, 255)) > 0).mean() < .30:
                return False
            if light[top+54:min(top+95, bottom-3), 83:145].mean() < .985:
                return False
        return True

    def confirm_list_limit(self, before, after):
        if self.unmarked_first_page(after) and self.same_list_rows(before, self.list_row_strips(after)):
            raise FriendListLimit()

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
        if time.monotonic() + 25 >= deadline or (should_stop and should_stop()):
            return None
        frame = self.open_list(refresh=True)
        if self.unmarked_first_page(frame):
            before = self.list_row_strips(frame)
            self.runner.wait(.4)
            frame = self.await_screen('list_title')
            self.confirm_list_limit(before, frame)
        return self.visit_marked_from_list(frame, deadline, previous_entries, should_stop)

    def harvest_matching_crops(self, frame, before, targets, crop, samples, quota, deadline, should_stop):
        r = self.runner
        skipped = []

        def interrupted(margin):
            return time.monotonic() + margin >= deadline or (should_stop and should_stop())

        if not targets and self.near_crop_matches and not interrupted(18):
            r.log('好友采集：当前帧有接近匹配的作物，复拍同一好友。')
            frame, before, targets = self.recheck_crop_targets(frame, crop, samples, interrupted)
        selection_limit = len(before)
        while targets and quota.remaining() and not interrupted(18):
            # Front rows are less often occluded. Their removal exposes the
            # crops behind them for a new, independent species match.
            pending = [marker for marker in targets if not any(
                abs(marker[0] - x) <= 8 and abs(marker[1] - y) <= 8 for x, y in skipped)]
            if not pending or len(skipped) >= selection_limit:
                r.log('好友采集：当前好友其余目标均未确认选中位置。')
                self.harvest_diagnostic(frame, 'friend_selection_unconfirmed')
                break
            target = max(pending, key=lambda marker: marker[1])
            expected_left = len(targets) - 1
            ordered = [target] + [marker for marker in targets if marker != target]
            frame, collected = self.harvest_target(frame, before, ordered, quota, deadline, should_stop)
            if collected is False:
                break
            if collected is None:
                skipped.append(target)
            else:
                skipped.clear()
                r.log(f'好友采集：已采集一株{crop}，今日剩余 {quota.remaining()} 次。')
            before = self.markers(frame)
            targets, _ = self.target_crop_markers(frame, before, crop, samples)
            if not targets and (expected_left or self.near_crop_matches) and quota.remaining() and not interrupted(18):
                r.log('好友采集：当前帧匹配为 0，复拍同一好友。')
                frame, before, targets = self.recheck_crop_targets(frame, crop, samples, interrupted)
        return frame

    def read_game_quota(self, frame, *, timeout_for=None):
        """Read the same confirmed garden frame used for the crop/marker scan."""
        if (self.match(frame, 'return_home')[0] < .84 or
                self.match(frame, 'large_scissors')[0] >= .80):
            return None
        started = time.perf_counter()
        status = '未定位完整数字'
        try:
            prepared = game_quota_images(frame)
            if prepared is None:
                return None
            images, lengths = prepared
            readings = []
            for image, mode in zip(images, ('7', '13')):
                raw = self.runner.device.recognize(
                    image, f'friend_game_quota_{mode}', 'eng', mode, '0123456789/',
                    timeout=timeout_for(2) if timeout_for else 2)
                value = parse_game_quota(raw)
                parts = ''.join(raw.split()).split('/') if value is not None else ()
                readings.append(value if tuple(map(len, parts)) == lengths else None)
            if readings[0] is not None and readings[0] == readings[1]:
                status = '通过'
                return readings[0]
            status = '数字校验未通过'
            return None
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            status = '识别工具异常'
            return None
        finally:
            self.runner.log(f'好友采集：游戏额度 OCR {(time.perf_counter() - started)*1000:.0f} 毫秒，{status}。')

    def prioritize_crop_probe(self, frame, markers, record):
        """A calibrated plot can put one candidate first, never veto this garden."""
        if record is None:
            return markers
        x, y, wide = record
        offset = self.board_offset(frame, wide=bool(wide))
        if offset is None:
            return markers
        x, y = x + offset[0], y + offset[1]
        def distance(marker):
            cx, cy = self.crop_point(marker, 36)
            return (cx - x)**2 + (cy - y)**2
        return sorted(markers, key=distance)

    def harvest_game_budget(self, frame, markers, deadline, should_stop, *, observed=None, all_crops=False):
        """Send one bounded batch and use the game's new count as the receipt."""
        r = self.runner
        def interrupted(cost=0):
            return (r.stop.is_set() or (should_stop and should_stop()) or
                    time.monotonic() + 18 + cost >= deadline)

        if interrupted():
            return None, False
        quota = observed if observed is not None else self.read_game_quota(frame)
        if quota is None:
            if interrupted():
                return None, False
            r.wait(.35)
            fresh = self.confirm_friend_identity(frame, self.frame())
            quota = self.read_game_quota(fresh)
            if quota is None:
                raise FriendHarvestNeedsReview('好友采集：两次未能读清游戏「修剪次数」，已暂停，未发送采集。')
            # If the garden needed a fresh frame, never tap coordinates
            # from the old view; recompute visible scissors on this frame.
            frame = fresh
            markers = self.markers(frame)
        while True:
            current, after, count = self.send_game_batch(
                frame, markers, quota, interrupted, deadline=deadline, should_stop=should_stop)
            if current is None or after[0] == after[1]:
                return current, after[0] == after[1]
            accepted = after[0] - quota[0]
            if not all_crops or count == 0 or accepted >= len(markers):
                return current, False
            if interrupted():
                return None, False
            # Keep collecting only if screen quota and fresh marker counts
            # agree that the previous batch had confirmed progress.
            remaining = self.markers(current)
            if len(remaining) != len(markers) - accepted:
                return current, False
            frame, markers, quota = current, remaining, after

    @staticmethod
    def receipt_problem(after, used, limit, count):
        if after is None:
            return '未读到完整修剪次数'
        updated, displayed_limit = after
        if displayed_limit != limit:
            return f'上限从 {limit} 变为 {displayed_limit}'
        if updated == used:
            return f'修剪次数仍为 {used}/{limit}'
        if not 0 < updated - used <= count:
            return f'修剪次数变化不符合本批（{used}/{limit} → {updated}/{limit}）'
        return None

    def receipt_diagnostics(self, frame, stage=''):
        if not isinstance(frame, np.ndarray):
            return
        try:
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            path = save_diagnostic(image, self.runner.data, 'friend_quota_receipt')
            self.runner.log(f'好友采集采后额度诊断图{stage}：{path}')
        except (OSError, ValueError, cv2.error):
            self.runner.log('好友采集：未能保存采后额度诊断图。')

    def recheck_game_receipt(self, reference, current, after, used, limit, count, deadline, should_stop):
        r = self.runner
        # The 18-second margin protects starting a batch, not a read-only
        # receipt. Keep a separate bounded window and leave time to go home.
        home_by = deadline - 8
        until = min(time.monotonic() + 8, home_by)
        first_failed = current

        def blocked():
            if r.stop.is_set():
                return '任务已暂停'
            reason = should_stop() if should_stop else None
            if reason:
                return reason if isinstance(reason, str) else '收到暂停或其他任务请求'
            return None

        def timeout_for(limit_seconds):
            reason = blocked()
            if reason:
                raise TimeoutError(reason)
            remaining = until - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('采后复查时间已用完')
            return min(limit_seconds, remaining)

        problem = self.receipt_problem(after, used, limit, count)
        verified_counts = [after]
        latest_read_confirmed = False
        reason = '已补拍两次'
        for index, delay in enumerate((.35, .60), 1):
            stop_reason = blocked()
            if stop_reason or time.monotonic() + delay + 2 >= until:
                reason = stop_reason or ('临近种植或订单截止' if until == home_by else '采后复查时间不足')
                break
            r.log(f'好友采集：采后第 {index}/2 次补拍（{problem}），只读次数，不补点。')
            latest_read_confirmed = False
            try:
                r.wait(delay)
                timeout_for(2)
                current = self.frame(timeout_for=timeout_for)
                self.confirm_friend_identity(reference, current, retries=0)
                after = self.read_game_quota(current, timeout_for=timeout_for)
                verified_counts.append(after)
                latest_read_confirmed = True
                problem = self.receipt_problem(after, used, limit, count)
                if problem is None:
                    return current, after
            except FarmStopped:
                problem = blocked() or '采后好友身份尚未复核'
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                problem = f'采后补拍未完成：{exc}' if isinstance(exc, TimeoutError) else '采后补拍未完成'
        reason = blocked() or reason
        if current is not first_failed:
            self.receipt_diagnostics(first_failed, '（首帧）')
        self.receipt_diagnostics(current, '（末帧）' if current is not first_failed else '')
        if (getattr(self,'_high_receipt',None) is not None and latest_read_confirmed and not blocked() and
                len(verified_counts) >= 2 and verified_counts[-1] is not None and
                verified_counts[-1] == verified_counts[-2] and
                verified_counts[-1][1] == limit and
                used+count < verified_counts[-1][0] <= limit):
            raise HighFriendReceiptOverflow(
                verified_counts[-1],
                f'高阶好友：游戏修剪次数连续确认 {used}/{limit} → {verified_counts[-1][0]}/{limit}，'
                f'涨幅超过本批 {count} 次；保留此好友的待核验记录，不补点。')
        raise FriendHarvestNeedsReview(
            f'好友采集：游戏次数未确认本批结果（{problem}；{reason}），已暂停，不会补点。')

    def send_game_batch(self, frame, markers, quota, interrupted, *, deadline, should_stop):
        r = self.runner
        used, limit = quota
        count = min(len(markers), limit - used, MAX_DEVICE_BATCH)
        r.log(f'好友采集：游戏修剪次数 {used}/{limit}，可见剪刀 {len(markers)}，本批最多 {count} 次。')
        if not count:
            return frame, quota, 0
        interval = r.live_setting('friend_interval_ms', r.friend_interval_ms)
        if interrupted((count - 1) * interval / 1000):
            return None, quota, 0
        overlay = self.open_scissors(markers)
        if interrupted((count - 1) * interval / 1000):
            return None, quota, 0
        score, point = self.match(overlay, 'large_scissors')
        if score < .80:
            raise FriendHarvestNeedsReview('好友采集：未确认大剪刀按钮，已暂停，未发送采集。')
        current = None
        guard = getattr(self, '_high_receipt', None)
        if guard is not None:
            guard.begin()
        try:
            r.click_batch_on_device(point, count, interval_ms=interval, reference=SIZE)
            current = self.frame()
            if self.match(current, 'large_scissors')[0] >= .80:
                self.tap(550, 250)
                current = self.await_screen('return_home', attempts=5)
            current = self.confirm_friend_identity(frame, current)
            after = self.read_game_quota(current)
        except Exception as exc:
            self.receipt_diagnostics(current)
            raise FriendHarvestNeedsReview('好友采集：批量点击结果未确认，已暂停，不会补点。') from exc
        if self.receipt_problem(after, used, limit, count) is not None:
            current, after = self.recheck_game_receipt(frame, current, after, used, limit, count, deadline, should_stop)
        if guard is not None:
            guard.confirm()
        audit = getattr(self, '_high_audit', None)
        if audit is not None:
            audit.confirm(quota, after, current)
        r.log(f'好友采集：游戏修剪次数 {used}/{limit} → {after[0]}/{after[1]}，'
              f'游戏确认增加 {after[0] - used} 次。')
        return current, after, count

    def _same_plain_garden(self, reference, frame):
        return (self.match(frame, 'return_home')[0] >= .84
                and self.match(frame, 'large_scissors')[0] < .80
                and self.friend_similarity(reference, frame) >= .90)

    def record_planet_friend(self, frame, samples, registry, interrupted):
        """Only change pages after two matches; never resume harvest on an old frame."""
        if not samples or interrupted(25) or not planet_matches(frame, samples):
            return frame
        from friend_profile_ocr import read_profile_id
        from friend_profile_regions import read_profile_regions
        from friend_search import HighFriendNavigator, HighFriendNavigationError, HighFriendInterrupted
        fresh = self.frame()
        if not self._same_plain_garden(frame, fresh):
            raise FriendHarvestNeedsReview('高阶好友记录：无法确认仍是同一好友，已停止点击。')
        if not planet_matches(fresh, samples) or interrupted(25):
            return fresh
        nav = HighFriendNavigator(self, should_stop=lambda: interrupted(8))
        try:
            first = nav.open_current_profile()
            if first is None:
                current = self.frame()
            else:
                account = None
                name = ''
                source = None
                try:
                    if not interrupted(10):
                        device = self.runner.device
                        identity_reader = getattr(device, 'farm_view_identity', None)
                        identity = identity_reader() if callable(identity_reader) else None
                        fingerprint = (identity[0] if isinstance(identity, tuple) and
                                       len(identity) == 2 and identity[1] == first.size else None)
                        reading = read_profile_regions(
                            first, nav.raw(), device.recognize_private,
                            data=self.runner.data, fingerprint=fingerprint, fallback=read_profile_id)
                        account, name, source = reading.account, reading.name, reading.source
                except HighFriendInterrupted:
                    raise
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    pass  # Unavailable private OCR must not stop ordinary visits.
                current = nav.close_current_profile()
                if not self._same_plain_garden(fresh, current):
                    raise FriendHarvestNeedsReview('高阶好友记录：离开资料页后未确认原好友，已停止点击。')
                if interrupted(0):
                    raise HighFriendInterrupted('高阶好友记录已让出手机，未写入名单。')
                if isinstance(account, str) and re.fullmatch(r'[0-9]{10}', account):
                    try:
                        changed = registry.upsert(account, name, preserve_name=True, keep_existing_name=True)
                        route = '已保存区域' if source == 'calibrated' else '自动定位'
                        action = '已更新本地名单' if changed else '本地名单已有记录'
                        self.runner.log(f'高阶好友记录：使用{route}核对专属 ID，{action}。')
                    except (OSError, ValueError):
                        self.runner.log('高阶好友记录：名单写入失败，未更改已有记录。')
                else:
                    self.runner.log('高阶好友记录：专属 ID 未通过两帧复核，跳过本次记录。')
        except HighFriendInterrupted:
            raise
        except HighFriendNavigationError as exc:
            nav.recording_diagnostic(str(exc))
            try:
                current = nav.recover_recording(fresh)
            except HighFriendInterrupted:
                raise
            except HighFriendNavigationError as recovery:
                raise FriendHarvestNeedsReview(
                    f'高阶好友记录：资料页导航未确认，且未恢复原好友，已停止点击。原因：{exc}') from recovery
            self.runner.log('高阶好友记录：已重新确认原好友，跳过本次 ID 记录，继续普通采集。')
        if not self._same_plain_garden(fresh, current):
            raise FriendHarvestNeedsReview('高阶好友记录：未能确认原好友，已停止点击。')
        return current

    def run_high(self, deadline, should_stop=None, round_state=None):
        """Return True for the daily limit only after confirming a return home."""
        from high_friend_list import HighFriendList
        from high_friend_audit import HighFriendHarvestAudit, friend_identity, report_unconfirmed_full_garden
        from high_friend_visits import (HighFriendVisits, configured_cooldown_minutes,
                                        estimated_cycle_seconds, growth_priority_minutes)
        from high_friend_growth import load_growth_sample, passive_stage
        from friend_search import HighFriendNavigator, HighFriendInterrupted, HighFriendNavigationError
        r = self.runner
        state = round_state if round_state is not None else HighFriendRound()
        def interrupted(margin=18):
            return (r.stop.is_set() or time.monotonic()+margin >= deadline
                    or (should_stop and should_stop()))
        if interrupted(25):
            return None
        crop = r.live_setting('friend_crop', ALL_FRIEND_CROPS)
        if crop == ALL_FRIEND_CROPS or (crop != CUSTOM_FRIEND_CROP and crop not in friend_crop_choices(r.data)):
            raise FriendHarvestNeedsReview('高阶好友：请选择具体的采集作物。')
        samples = self.crop_samples(crop)
        if not samples:
            raise FriendHarvestNeedsReview('高阶好友：缺少所选作物样本，未开始搜索。')
        self.fast_mode = r.live_setting('friend_fast_mode', False) is True
        self.full_probe_scan = True
        self.scissors_foreground_recovery = True
        probe = self.probe_record(crop) if r.live_setting('friend_crop_probe', False) is True else None
        registry = HighFriendList(r.data)
        visits = HighFriendVisits(r.data, getattr(r.device, 'verified_fingerprint', None))
        growth_minutes = growth_priority_minutes(r.data, crop)
        growth_sample = load_growth_sample(r.data, crop)
        def live_ids():
            try:
                return dict(registry.entries())
            except (ValueError, OSError) as exc:
                raise FriendHarvestNeedsReview('高阶好友：无法读取名单，请检查名单后继续。') from exc
        if state.ids is None:
            ids = tuple(live_ids())
            if not ids:
                raise FriendHarvestNeedsReview('高阶好友名单为空，请先添加好友。')
            if growth_sample is not None and growth_minutes:
                now = time.time()
                ranked = [(visits.policy_snapshot(account, crop, growth_minutes=growth_minutes,
                           now=now)[2], account) for account in ids]
                ids = tuple(account for _, account in sorted(ranked, key=lambda row: row[0]))
                r.log(f'高阶好友：本轮名单 {len(ids)} 位，成长期复访间隔 {growth_minutes} 分钟，'
                      f'已到期的优先候选 {sum(rank == 0 for rank, _ in ranked)} 位；'
                      '仍需通过游戏额度和待核验检查。')
            state.ids = ids
        nav = HighFriendNavigator(self, should_stop=lambda: interrupted(8))
        confirmed_home = False
        round_quota_checked = False
        try:
            while state.cursor < len(state.ids):
                state.current_id = None
                if interrupted(25):
                    return None
                account = state.ids[state.cursor]
                guard = _HighReceiptGuard(r.data, r.device, account)
                names = live_ids()
                pending = guard.pending()
                if account not in names or pending:
                    if pending:
                        r.log(f'高阶好友：{friend_identity(account, names.get(account, ""))} 今天有待核验批次，跳过，不会补点。')
                    state.cursor += 1
                    continue
                name = names[account]
                minutes = configured_cooldown_minutes(r.data, crop)
                delay_seconds = estimated_cycle_seconds(crop, minutes)
                current_growth_minutes = growth_priority_minutes(r.data, crop)
                _, delay, _ = visits.policy_snapshot(account, crop,
                    growth_minutes=current_growth_minutes if growth_sample is not None else 0,
                    cycle_seconds=delay_seconds, touch=True)
                if delay is not None and delay.remaining_seconds > 0:
                    until = time.strftime('%m-%d %H:%M:%S', time.localtime(delay.until))
                    reason = '成长期复访' if delay.source == 'growth_observation' else '采后估算间隔'
                    r.log(f'高阶好友：{friend_identity(account, name)} 的「{crop}」{reason}未到，本轮不搜索，最早 {until}（不是游戏倒计时）。')
                    state.cursor += 1
                    continue
                visit_started = time.monotonic()
                r.log(f'高阶好友拜访：{friend_identity(account, name)}。')
                state.current_id = account
                frame = nav.visit_id(account)
                if frame is None:
                    confirmed_home = True
                    state.cursor += 1
                    continue
                if interrupted():
                    nav.return_home()
                    return None
                arrived = time.monotonic()
                # Check for a full quota at the start of the round. Subsequent
                # gardens with no collectible target need no repeated OCR.
                # Any garden that can send a batch still needs its own read.
                quota = self.read_game_quota(frame) if not round_quota_checked else None
                round_quota_checked = round_quota_checked or quota is not None
                limited = quota is not None and quota[0] == quota[1]
                reuse_visited = True
                if not limited:
                    for attempt in range(2):
                        markers = self.markers(frame)
                        self.crop_issues = {}
                        self.confirmed_friend_crops = set()
                        targets, _ = self.target_crop_markers(
                            frame, self.prioritize_crop_probe(frame, markers, probe),
                            crop, samples, first_only=True) if markers else ([], False)
                        if targets or not markers or not self.near_crop_matches or attempt or interrupted():
                            break
                        r.wait(.35)
                        fresh = self.frame()
                        if not self._same_plain_garden(frame, fresh):
                            raise HighFriendNavigationError('高阶好友：补图后未确认原好友，未发送采集。')
                        frame, quota = fresh, None
                    if targets and account in live_ids():
                        r.log(f'高阶好友：{friend_identity(account, name)} 已确认一株成熟的「{crop}」，当前画面有 {len(markers)} 把剪刀。')
                        self._high_receipt = guard
                        template = getattr(self, 'templates', {}).get('small_scissors')
                        marker_size = (template.shape[1],template.shape[0]) if isinstance(template,np.ndarray) else (24,32)
                        self._high_audit = HighFriendHarvestAudit(r,account,name,crop,frame,markers,marker_size)
                        try:
                            reuse_visited = False
                            current, limited = self.harvest_game_budget(
                                frame, markers, deadline, should_stop, observed=quota)
                            if (isinstance(current,np.ndarray) and not limited and
                                    not interrupted() and account in live_ids()):
                                # A confirmed batch and a fresh frame may expose
                                # scissors hidden from the first count. Never
                                # reuse the original set or resend that batch.
                                newly_visible = [point for point in self.markers(current)
                                                 if all(max(abs(point[0]-old[0]),abs(point[1]-old[1]))>20
                                                        for old in markers)]
                                if newly_visible and self._same_plain_garden(frame,current):
                                    r.log(f'高阶好友：采后新画面确认 {len(newly_visible)} 把首次未计入的剪刀，重新核对额度后采集。')
                                    current, limited = self.harvest_game_budget(
                                        current, newly_visible, deadline, should_stop, observed=None)
                            audit = self._high_audit
                            full = (delay_seconds is not None and audit.confirmed >= 24 and
                                    isinstance(current, np.ndarray) and current is audit.after and
                                    not guard.pending() and not interrupted() and
                                    configured_cooldown_minutes(r.data, crop) == minutes and
                                    self._same_plain_garden(frame, current) and not self.markers(current))
                            saved = visits.record_visit(
                                account, name, requested_crop=crop, observed_crop=crop,
                                visible_scissors=len(markers), confirmed_collected=audit.confirmed,
                                remaining_scissors=0 if full else None,
                                outcome='collected' if audit.confirmed else 'observed',
                                scissors_known=True, crop_match='target', growth_stage='mature')
                            if full and saved and visits.defer_after_full_collection(
                                    account, crop, configured_minutes=minutes, fresh_same_friend=True):
                                r.log(f'高阶好友：{friend_identity(account, name)} 确认采完且无剩余剪刀，已保存 {delay_seconds / 60:g} 分钟估算间隔。')
                        except HighFriendReceiptOverflow as exc:
                            r.log(str(exc) + ' 安全回家后继续下一位。')
                            current, limited = frame, exc.quota[0]==exc.quota[1]
                        finally:
                            self._high_audit.finish()
                            self._high_audit = None
                            self._high_receipt = None
                        if current is None:
                            nav.return_home()
                            return None
                    else:
                        known_names = self.confirmed_friend_crops
                        observed, stage = (next(iter(known_names)), 'mature') if len(known_names) == 1 else (None, 'unknown')
                        if observed is None and not markers and not interrupted():
                            observed, stage = passive_stage(frame, WIDE_SCISSORS_REGION, crop,
                                                            samples, growth_sample)
                        relation = 'target' if observed == crop else 'other' if observed else 'unknown'
                        defer_minutes = (growth_minutes if growth_priority_minutes(r.data, crop) == growth_minutes
                                         else 0)
                        if account in live_ids():
                            saved = visits.record_visit(
                                account, name, requested_crop=crop, observed_crop=observed,
                                visible_scissors=len(markers), scissors_known=True,
                                crop_match=relation, growth_stage=stage, growth_minutes=defer_minutes)
                            if saved and relation == 'target' and stage == 'growing' and defer_minutes:
                                r.log(f'高阶好友：{friend_identity(account, name)} 命中「{crop}」成长期样本且没看到剪刀，{defer_minutes} 分钟后优先复访（不是成熟倒计时）。')
                        reason = ('名单项已移除' if targets else '无可见剪刀' if not markers
                                  else f'有 {len(markers)} 个剪刀，但未确认「{crop}」')
                        if markers and not targets and self.confirmed_friend_crops:
                            known = '、'.join(f'「{name}」' for name in sorted(self.confirmed_friend_crops))
                            reason += f'；成熟样本已匹配 {known}'
                        r.log(f'高阶好友：{reason}，跳过采集，不推算成熟时间。')
                        if not targets and len(markers) >= 24:
                            template = getattr(self, 'templates', {}).get('small_scissors')
                            size = (template.shape[1], template.shape[0]) if isinstance(template, np.ndarray) else (24,32)
                            report_unconfirmed_full_garden(r, account, name, crop, frame, markers,
                                                           size, self.crop_issues, game_day())
                state.cursor += 1
                if limited and self.on_game_limit:
                    self.on_game_limit()
                leaving = time.monotonic()
                nav.return_home(reuse_visited=reuse_visited)
                r.log(f'高阶好友本园耗时：寻友及拜访 {arrived-visit_started:.1f} 秒，'
                      f'园内 {leaving-arrived:.1f} 秒，回家 {time.monotonic()-leaving:.1f} 秒。')
                confirmed_home = True
                if limited:
                    return True
            if not confirmed_home:
                nav.return_home()
            state.reset()
            return False
        except HighFriendInterrupted:
            nav.return_home()
            return None
        finally:
            state.current_id = None

    def run(self, deadline, should_stop=None):
        """Return True for daily limit, False for a finished round, or None when preempted."""
        self.scissors_foreground_recovery = False
        r = self.runner
        def interrupted(margin):
            return time.monotonic() + margin >= deadline or (should_stop and should_stop())

        if interrupted(25):
            return None
        self.fast_mode = r.live_setting('friend_fast_mode', False) is True
        crop = r.live_setting('friend_crop', ALL_FRIEND_CROPS)
        if crop != CUSTOM_FRIEND_CROP and crop not in friend_crop_choices(r.data):
            raise FarmStopped('好友采集：请选择有效的采集作物。')
        samples = self.crop_samples(crop) if crop != ALL_FRIEND_CROPS else None
        probe_enabled = samples is not None and r.live_setting('friend_crop_probe', False) is True
        probe_record = self.probe_record(crop) if probe_enabled else None
        # To count the whole garden, a designated crop always uses one wide scan.
        self.full_probe_scan = samples is not None
        if probe_enabled and probe_record is None:
            r.log(f'「{crop}」尚未设置当前设备的预筛位置；本轮从全园剪刀中寻找一株。')
        frame = self.refresh_for_target(deadline, [], should_stop)
        if frame is None:
            return None if interrupted(25) else False
        visited = 0
        finished = False
        limited = False
        first_frame = frame
        first_quota = self.read_game_quota(first_frame)
        registry, planets = None, ()
        if r.live_setting('friend_high_record', False) is True:
            from high_friend_list import HighFriendList
            registry = HighFriendList(r.data)
            try:
                planets = registry.planet_samples()
            except (ValueError, OSError):
                planets = ()
            if not planets:
                r.log('高阶好友记录：没有可用星球样式，本轮仅执行普通采集。')
        if first_quota is not None and first_quota[0] == first_quota[1]:
            r.log(f'好友采集：游戏修剪次数 {first_quota[0]}/{first_quota[1]}，已满额。')
            limited = True
        while not limited and not interrupted(18):
            visited += 1
            if planets:
                from friend_search import HighFriendNavigator, HighFriendInterrupted
                try:
                    frame = self.record_planet_friend(frame, planets, registry, interrupted)
                except HighFriendInterrupted:
                    r.log('高阶好友记录：收到暂停或优先任务，结束记录并按已确认页面回家。')
                    HighFriendNavigator(self).return_home()
                    return None
                if interrupted(18):
                    break
            started = time.perf_counter()
            timing = self.last_capture_timing or '取图耗时未记录'
            before = self.markers(frame)
            self.crop_issues = {}
            targets, _ = (self.target_crop_markers(frame, self.prioritize_crop_probe(frame, before, probe_record),
                                                    crop, samples, first_only=True)
                          if samples and before else ([], False))
            if (samples and before and not targets and self.near_crop_matches and
                    not interrupted(18)):
                # Only a near match warrants a second image; normal visits stay
                # on the original frame and never reclassify after a first hit.
                r.wait(.35)
                frame = self.confirm_friend_identity(frame, self.frame())
                before = self.markers(frame)
                targets, _ = self.target_crop_markers(
                    frame, self.prioritize_crop_probe(frame, before, probe_record),
                    crop, samples, first_only=True)
                timing += '，品种接近阈值，补图一次'
            reasons = '，'.join(f'{name} {count} 处' for name, count in self.crop_issues.items())
            duration = (time.perf_counter() - started) * 1000
            match_log = (f'，「{crop}」' + ('已确认一株，按整园同品种处理' if targets else '未确认匹配')
                         if samples is not None else '')
            r.log(f'好友采集 {visited}/{FRIEND_ROUND_LIMIT}：{timing}，识别 {duration:.0f} 毫秒，'
                  f'剪刀 {len(before)} 个' + match_log + (f'，{reasons}。' if reasons else '。'))
            if before and (samples is None or targets):
                frame, limited = self.harvest_game_budget(
                    frame, before, deadline, should_stop,
                    observed=first_quota if visited == 1 and frame is first_frame else None,
                    all_crops=samples is None)
                if frame is None or limited:
                    break
            if interrupted(18):
                break
            if visited >= FRIEND_ROUND_LIMIT:
                r.log(f'好友采集：本轮已检查 {FRIEND_ROUND_LIMIT} 位好友，返回自己的花园。')
                finished = True
                break
            switching = time.perf_counter()
            try:
                next_frame = self.next_friend(frame)
            finally:
                r.log(f'好友采集：切换和复查 {(time.perf_counter() - switching) * 1000:.0f} 毫秒，'
                      f'其中取图及归一化 {self.switch_capture_ms:.0f} 毫秒。')
            if next_frame is None:
                finished = True
                break
            frame = next_frame
        if limited:
            if self.on_game_limit:
                self.on_game_limit()
            try:
                self.ensure_home()
            except FarmStopped as exc:
                r.log(f'好友采集已满额，暂未确认回家。{exc}')
        elif frame is None:
            # A higher-priority operation can arrive after the large-scissors
            # modal opens. This route closes it before asking for the home control.
            self.ensure_home()
        else:
            self.go_home()
        return True if limited else False if finished else None
