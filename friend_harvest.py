"""Grouped, screenshot-checked friend harvesting during a garden wait."""
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from farm import FRIEND_REFRESH_SPEED, FarmStopped, MAX_DEVICE_BATCH
from diagnostics import save_diagnostic
from page_positions import around, locate_template

SIZE = (630, 1422)
# The return button only appears near the lower-right corner of a friend's garden.
# Constraining this match prevents another similar astronaut icon from proving a visit.
RETURN_HOME_REGION = (475, 950, 630, 1210)
FRIEND_HEADER_REGION = (25, 145, 290, 220)
SMALL_SCISSORS_REGION = (100, 620, 630, 975)

class FriendHarvester:
    def __init__(self, runner):
        self.runner = runner
        device = getattr(runner, 'device', None)
        self.positions = {}
        self.list_offset = (0, 0)
        if isinstance(getattr(device, 'screen_size', None), tuple):
            self.positions = {name: device.page_positions(page) for name, page in
                              (('return_home', 'friend_garden'), ('list_title', 'friend_list'),
                               ('friends_button', 'friend_entry'))}
        root = Path(runner.vision.assets).parent / 'friend'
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
        return self.image_frame(self.runner.screenshot())

    def match(self, frame, name, region=None, force=False):
        default = RETURN_HOME_REGION if name == 'return_home' else (0, 0, *SIZE)
        candidates = ('return_home', 'return_home_v2') if name == 'return_home' else (name,)
        positions = self.positions.get(name) if region is None else None
        threshold = .78 if name == 'friends_button' else .84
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
        if self.match(self.image_frame(image), name, force=True)[0] < .84:
            label = '好友花园的回家按钮' if name == 'return_home' else '好友列表标题'
            raise FarmStopped(f'未能识别{label}，请打开对应页面后重试。')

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

    def selected_center(self, frame):
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (5, 60, 180), (30, 255, 255))
        strengths = (mask[1200:1385] > 0).sum(axis=0)
        xs = np.flatnonzero(strengths > 65)
        groups = np.split(xs, np.flatnonzero(np.diff(xs) > 1) + 1)
        edges = [int(round(float(g.mean()))) for g in groups if len(g) >= 3]
        pairs = [(l, r) for l in edges for r in edges if 133 <= r-l <= 143]
        if len(pairs) != 1:
            raise FarmStopped('好友采集：无法确认当前好友卡片，请检查手机。')
        return (pairs[0][0] + pairs[0][1]) // 2

    def card_present(self, frame, center):
        if not 45 <= center <= 585:
            return False
        patch = frame[1204:1212, center-30:center+30]
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        return float((hsv[:, :, 2] > 180).mean()) > .55

    def next_friend(self, frame):
        center = self.selected_center(frame)
        target = center + 156
        if target > 585:
            self.runner.swipe((530, 1255), (200, 1255), 500, reference=SIZE)
            self.runner.wait(.7)
            frame = self.await_screen('return_home', attempts=5)
            center = self.selected_center(frame)
            target = center + 156
        if not self.card_present(frame, target):
            return None
        previous = frame[145:220, 25:290].copy()
        self.tap(target, 1250)
        # The return button is already present on the old page; it cannot prove
        # the switch finished. Poll the header without sending another tap.
        for attempt in range(8):
            frame = self.frame()
            if (self.match(frame, 'return_home')[0] >= .84 and
                cv2.matchTemplate(frame[145:220, 25:290], previous, cv2.TM_CCOEFF_NORMED)[0, 0] <= .98):
                return frame
            if attempt < 7:
                self.runner.wait(.5)
        raise FarmStopped('好友采集：切换好友后多次检查画面仍未变化，请检查手机；未重复点击。')

    def markers(self, frame):
        template = self.templates['small_scissors']
        x1, y1, x2, y2 = SMALL_SCISSORS_REGION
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

    def open_scissors(self, markers):
        x, y = markers[0]
        h, w = self.templates['small_scissors'].shape[:2]
        self.tap(x + w // 2, y + h // 2 + 52)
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
                               identity_reference=None):
        """Harvest in verified rounds until the same garden has no markers."""
        r = self.runner
        frame = original
        reference = identity_reference if identity_reference is not None else original
        sent = 0
        remaining = len(before)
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
                return confirmed_garden(frame), sent
            score, pos = self.match(frame, 'large_scissors')
            if score >= .80 and remaining:
                group = min(remaining, 1 if round_sent == 0 else MAX_DEVICE_BATCH)
                interval = r.live_setting('friend_interval_ms', r.friend_interval_ms)
                if interrupted((group - 1) * interval / 1000):
                    r.log('好友采集：剩余连点时间不足，优先返回花园检查种植。')
                    return confirmed_garden(frame), sent
                r.click_batch_on_device(pos, group, interval_ms=interval, reference=SIZE)
                sent += group
                round_sent += group
                remaining -= group
                frame = self.frame()
                continue

            # Even if the whole budget was delivered, HDC cannot prove that the
            # game accepted every tap. Recount on the confirmed friend garden.
            frame = confirmed_garden(frame)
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
            r.log(f'好友采集：本轮标记 {len(before)} → {len(current)}，继续采集同一好友剩余标记。')
            if interrupted():
                return frame, sent
            before = current
            remaining = len(current)
            round_sent = 0
            frame = self.open_scissors(current)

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
        r = self.runner
        # Leave enough time to return before the crop needs another check.
        if time.monotonic() + 25 >= deadline or (should_stop and should_stop()):
            return
        previous_entries = []
        frame = self.refresh_for_target(deadline, previous_entries, should_stop)
        if frame is None:
            return
        visited = 0
        empty_streak = 0
        while time.monotonic() + 18 < deadline:
            if should_stop and should_stop():
                r.log('已请求暂停好友采集，正在返回自己的花园。')
                break
            visited += 1
            before = self.markers(frame)
            if before:
                empty_streak = 0
                before_frame = frame.copy()
                overlay = self.open_scissors(before)
                frame, sent = self.harvest_current_friend(overlay, before, deadline,
                                                          should_stop, identity_reference=before_frame)
                if (should_stop and should_stop()) or time.monotonic() + 18 >= deadline:
                    r.log('好友采集：已中断，返回自己的花园。')
                    break
                residual = self.markers(frame)
                if residual:
                    r.log(f'好友采集：当前好友仍有 {len(residual)} 个标记，本次中断，返回自己的花园。')
                    break
                r.log(f'好友采集：已确认第 {visited} 位好友标记清空，共发送 {sent} 次触摸。')
            else:
                empty_streak += 1
                r.log(f'好友采集：访问第 {visited} 位好友，未发现可采集标记，跳过。')
            if time.monotonic() + 18 >= deadline:
                r.log('接近下次种植检查时间，结束本次好友采集。')
                break
            if should_stop and should_stop():
                r.log('已请求暂停好友采集，正在返回自己的花园。')
                break
            if empty_streak < 3:
                next_frame = self.next_friend(frame)
                if next_frame is not None:
                    frame = next_frame
                    continue
                r.log('好友栏未显示下一位，返回好友列表刷新。')
            else:
                r.log('连续三位好友无可采集标记，返回好友列表刷新。')
            self.go_home()
            if time.monotonic() + 25 >= deadline:
                return
            frame = self.refresh_for_target(deadline, previous_entries, should_stop)
            if frame is None:
                return
            if empty_streak >= 3:
                empty_streak = 0
        self.go_home()
