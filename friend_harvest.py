"""Grouped, screenshot-checked friend harvesting during a garden wait."""
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from farm import FarmStopped
from diagnostics import save_diagnostic

SIZE = (630, 1422)
# The return button only appears near the lower-right corner of a friend's garden.
# Constraining this match prevents another similar astronaut icon from proving a visit.
RETURN_HOME_REGION = (475, 950, 630, 1210)
FRIEND_HEADER_REGION = (25, 145, 290, 220)

class FriendHarvester:
    def __init__(self, runner, count):
        self.runner = runner
        self.count = count
        if not 1 <= count <= 24:
            raise ValueError('好友采集次数须为 1 至 24。')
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

    def frame(self):
        image = self.runner.screenshot().convert('RGB').resize(SIZE, Image.Resampling.LANCZOS)
        return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)

    def match(self, frame, name, region=None):
        x1, y1, x2, y2 = region or (RETURN_HOME_REGION if name == 'return_home' else (0, 0, *SIZE))
        candidates = ('return_home', 'return_home_v2') if name == 'return_home' else (name,)
        best_score, best_pos = -1., (0, 0)
        for candidate in candidates:
            template = self.templates[candidate]
            result = cv2.matchTemplate(frame[y1:y2, x1:x2], template, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(result)
            if score > best_score:
                best_score = score
                best_pos = (x + x1 + template.shape[1] // 2, y + y1 + template.shape[0] // 2)
        return best_score, best_pos

    def tap(self, x, y):
        self.runner.click((round(x * 852 / 630), round(y * 1920 / 1422)))

    def await_screen(self, name, threshold=.84, attempts=4):
        best_score, best_pos = -1., (0, 0)
        for _ in range(attempts):
            frame = self.frame()
            score, pos = self.match(frame, name)
            if score >= threshold:
                return frame
            if score > best_score:
                best_score, best_pos = score, pos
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
            self.runner.device.command('shell', 'uitest', 'uiInput', 'swipe',
                                       '1060', '2510', '400', '2510', '500')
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
        scores = cv2.matchTemplate(frame[620:975, 100:630], template, cv2.TM_CCOEFF_NORMED)
        points = []
        while True:
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < .86:
                return points
            points.append((x + 100, y + 620))
            scores[max(0, y-20):y+21, max(0, x-20):x+21] = 0

    def made_progress(self, frame, before):
        template = self.templates['small_scissors']
        h, w = template.shape[:2]
        for x, y in before:
            region = frame[max(0, y-5):y+h+5, max(0, x-5):x+w+5]
            if region.shape[0] < h or region.shape[1] < w:
                continue
            if cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))[1] < .80:
                return True
        return False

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
        """Probe once, then verify short device-side batches before continuing.

        The popup can disappear before the configured maximum. A group may
        overshoot that moment, so bound groups and never replay uncertain ones.
        """
        r = self.runner
        frame = original
        # Capture the identity before opening the popup: its header is hidden
        # for the entire duration of the harvest overlay.
        reference = identity_reference if identity_reference is not None else original
        sent = 0
        while sent < self.count:
            if r.stop.is_set():
                raise FarmStopped('已暂停好友采集。')
            if (should_stop and should_stop()) or time.monotonic() + 18 >= deadline:
                r.log('好友采集：中断后续点击，优先返回花园检查种植。')
                break
            score, pos = self.match(frame, 'large_scissors')
            if score < .80:
                if self.match(frame, 'return_home')[0] < .84:
                    frame = self.await_screen('return_home', attempts=4)
                frame = self.confirm_friend_identity(reference, frame)
                if self.match(frame, 'large_scissors')[0] >= .80:
                    continue
                if not self.made_progress(frame, before):
                    # The game may still be finishing the harvest animation.
                    # Recheck without touching the screen before deciding it failed.
                    for _ in range(2):
                        r.wait(.5)
                        frame = self.frame()
                        if self.match(frame, 'large_scissors')[0] >= .80:
                            break
                        frame = self.confirm_friend_identity(reference, frame)
                        if self.made_progress(frame, before):
                            break
                    else:
                        raise FarmStopped('好友采集：大剪刀已消失，但未确认采集标记变化；已停止后续点击。')
                    if self.match(frame, 'large_scissors')[0] >= .80:
                        continue
                next_score, next_marker = self.match(frame, 'small_scissors', (100, 620, 630, 975))
                if next_score < .86:
                    r.log(f'好友采集：可采集标记已消失，提前结束（共发送 {sent} 次）。')
                    break
                # Another flower remains. Open its control before touching the
                # carousel area again; never replay the previous tap blindly.
                self.tap(next_marker[0], next_marker[1] + 52)
                frame = self.await_screen('large_scissors', threshold=.80, attempts=4)
                continue
            target = (round(pos[0] * 852 / 630), round(pos[1] * 1920 / 1422))
            group = min(self.count - sent, 1 if sent == 0 else r.friend_batch_size)
            r.click_batch_on_device(target, group, interval_ms=r.friend_interval_ms)
            sent += group
            # HDC only confirms delivered input events. Inspect the screen once
            # after each group, before the next command can hit friend cards.
            frame = self.frame()
        if self.match(frame, 'large_scissors')[0] >= .80:
            self.tap(550, 250)
            frame = self.await_screen('return_home', attempts=5)
        elif self.match(frame, 'return_home')[0] < .84:
            frame = self.await_screen('return_home', attempts=5)
        frame = self.confirm_friend_identity(reference, frame)
        if self.match(frame, 'large_scissors')[0] >= .80:
            raise FarmStopped('好友采集：关闭剪刀弹层后仍有弹层遮挡，未确认好友身份，已停止。')
        return frame, sent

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
            self.tap(565, 430)
            self.await_screen('friends_button', threshold=.78, attempts=8)
            return
        raise FarmStopped('无法确认好友采集页面或返回自己的花园，请检查手机。')

    def list_candidates(self, frame):
        """Locate visible, fully accessible marked rows in the friend list."""
        template = self.templates['list_scissors']
        scores = cv2.matchTemplate(frame[580:1250, 110:190], template, cv2.TM_CCOEFF_NORMED)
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

    def swipe_list(self, down):
        start, end = (700, 1080) if down else (1100, 700)
        self.runner.device.command('shell', 'uitest', 'uiInput', 'swipe',
                                   '620', str(start * 2), '620', str(end * 2), '500')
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
                identity = frame[row_y-50:row_y-18, 45:350].copy()
                if any(cv2.matchTemplate(identity, prior, cv2.TM_CCOEFF_NORMED)[0, 0] > .97
                       for prior in previous_entries):
                    continue
                previous_entries.append(identity)
                self.runner.log('好友列表已识别到剪刀标记，正在拜访。')
                self.tap(520, row_y)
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
                        candidate = current[current_y-50:current_y-18, 45:350]
                        if cv2.matchTemplate(candidate, identity, cv2.TM_CCOEFF_NORMED)[0, 0] > .97:
                            self.runner.log('好友列表仍在原页，已重新确认同一标记行，重试拜访一次。')
                            self.tap(520, current_y)
                            return self.await_screen('return_home', attempts=8)
                    raise FarmStopped('好友列表仍在显示，但无法确认原来的标记行，请检查手机。')
            before = frame[580:1250, 30:600].copy()
            frame = self.swipe_list(down=False)
            difference = float(np.mean(cv2.absdiff(before, frame[580:1250, 30:600])))
            stalls = stalls + 1 if difference < 2 else 0
            if stalls >= 2:
                self.runner.log('好友列表未继续滚动，当前未发现其他可拜访的剪刀标记。')
                break
        self.tap(565, 430)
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
            score, marker = self.match(frame, 'small_scissors', (100, 620, 630, 975))
            if score >= .86:
                empty_streak = 0
                before_frame = frame.copy()
                before = self.markers(frame)
                # Tap the crop below the badge; it opens the large scissors control.
                self.tap(marker[0], marker[1] + 52)
                overlay = self.await_screen('large_scissors', threshold=.80, attempts=4)
                frame, sent = self.harvest_current_friend(overlay, before, deadline,
                                                          should_stop, identity_reference=before_frame)
                for retry in range(3):
                    if not sent or self.made_progress(frame, before):
                        break
                    if retry < 2:
                        r.wait(1)
                        frame = self.await_screen('return_home', attempts=4)
                else:
                    try:
                        before_image = Image.fromarray(cv2.cvtColor(before_frame, cv2.COLOR_BGR2RGB))
                        path = save_diagnostic(before_image, r.data, 'friend_before_batch')
                        r.log(f'连点前截图：{path}')
                    except Exception as exc:
                        r.log(f'保存连点前截图失败：{exc}')
                    raise FarmStopped('好友采集：多次复查仍未确认任何标记变化，可能没有采集成功；不会自动重试，请检查手机。')
                score_after, _ = self.match(frame, 'small_scissors', (100, 620, 630, 975))
                if score_after >= .86:
                    r.log('本好友连点已发送；仍有标记，可能超过设定次数或游戏反馈尚未刷新。')
                r.log(f'好友采集：已发送 {sent}/{self.count} 次触摸，逐组复核画面，访问 {visited} 位好友。')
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
