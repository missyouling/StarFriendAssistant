"""Locate the search form on a fresh frame before using its coordinates."""
import cv2
import re
import time
import numpy as np
from PIL import Image, ImageOps

from page_positions import REFERENCE_SIZE, around, locate_template, normalized

TITLE = (385, 490, 875, 620)
ICON = (990, 790, 1085, 890)
SCALES = (1., .92, 1.08, .84, 1.16)


class FriendSearch:
    def __init__(self, assets, positions):
        self.positions = positions
        self.templates = {}
        for name, filename in (('title', 'title_reference.png'), ('filled', 'clear_icon.png'),
                               ('empty', 'search_icon.png')):
            with Image.open(assets / filename) as image:
                self.templates[name] = np.asarray(image.convert('RGB'))

    def locate(self, image, force=False):
        screen = normalized(image, REFERENCE_SIZE)
        frame = np.asarray(screen)
        # Only learn from independent successful observations.  Coordinates are
        # never sufficient: the current title and control pixels must agree.
        scope = (id(self.positions), image.size)
        stable = getattr(self, '_stable_form', None)
        if not force and stable and stable[0] == scope and stable[4] >= 3:
            _, title_box, icon_box, state_boxes, _, _ = stable
            title_score = self._exact_score(frame, 'title', title_box, 15)
            hits = [(self._exact_score(frame, name, state_boxes.get(name, icon_box), 6), name)
                    for name in ('filled', 'empty')]
            hits = sorted((score, name) for score, name in hits if score is not None)
            if title_score is not None and hits and (len(hits) == 1 or hits[-1][0]-hits[-2][0] >= .06):
                name = hits[-1][1]
                view = SearchView(screen, state_boxes.get(name, icon_box), name)
                view.reused_position = True
                return view
        # Seeing home/profile between searches is normal, not a layout change.
        # A failed page lookup cannot erase the learned search-page anchors.
        if force or (stable and stable[0] != scope):
            self._stable_form = None
        cached_title = None if force else self.positions.box('title')
        title = self.find(frame, 'title', cached_title or TITLE, (75, 135, 1185, 1060), .85,
                          exact_limit=15)
        if title is None:
            raise RuntimeError('未识别到“星空寻友”标题，请打开寻友页后重试。')
        _, title_box = title
        dx, dy = title_box[0] - TITLE[0], title_box[1] - TITLE[1]
        expected = (ICON[0] + dx, ICON[1] + dy, ICON[2] + dx, ICON[3] + dy)
        icon_region = (max(0, expected[0]-400), max(title_box[3], expected[1]-320),
                       REFERENCE_SIZE[0], min(REFERENCE_SIZE[1], expected[3]+350))
        hits = []
        for state in ('filled', 'empty'):
            cached = None if force else self.positions.box(state)
            hit = self.find(frame, state, cached or expected, icon_region, .89, exact_limit=6)
            if hit:
                hits.append((*hit, state))
        hits.sort(reverse=True)
        if not hits or (len(hits) > 1 and hits[0][0] - hits[1][0] < .06):
            raise RuntimeError('无法唯一识别寻友输入框的清除或搜索图标，请检查页面。')
        _, box, state = hits[0]
        if box[1] < title_box[3]:
            raise RuntimeError('寻友输入框位置与标题不一致。')
        view = SearchView(screen, box, state)
        x, y = view.point((360, 840))
        if not (0 <= x < screen.width and 0 <= y < screen.height):
            raise RuntimeError('寻友输入位置超出画面。')
        self.positions.save(replace=force, title=title_box, **{state: box})
        count = 1
        state_boxes = {state: box}
        if (not force and stable and stable[0] == scope and
                max(abs(a-b) for a,b in zip(stable[1],title_box)) <= 3 and
                max(abs((stable[2][i]+stable[2][i+2])-(box[i]+box[i+2])) for i in (0,1)) <= 6):
            count = stable[4] + (stable[5] is not image)
            state_boxes = dict(stable[3], **state_boxes)
        self._stable_form = (scope, title_box, box, state_boxes, count, image)
        return view

    def _exact_score(self, frame, name, box, limit):
        x,y,r,b = box
        if not (0 <= x < r <= frame.shape[1] and 0 <= y < b <= frame.shape[0]):
            return None
        patch = frame[y:b,x:r]
        template = self.templates[name]
        if patch.shape != template.shape:
            return None
        distance = float(np.abs(patch.astype(np.int16)-template.astype(np.int16)).mean())
        return 1.-distance/255 if distance < limit else None

    def find(self, frame, name, expected, region, threshold, exact_limit):
        template = self.templates[name]
        x1, y1, x2, y2 = expected
        left, top, right, bottom = region
        if left <= x1 < x2 <= right and top <= y1 < y2 <= bottom:
            patch = frame[y1:y2, x1:x2]
            if patch.shape == template.shape:
                distance = np.abs(patch.astype(np.int16) - template).mean()
                if distance < exact_limit:
                    return 1. - float(distance) / 255, expected
            local = around(expected, 75, REFERENCE_SIZE)
            local = (max(left, local[0]), max(top, local[1]),
                     min(right, local[2]), min(bottom, local[3]))
            found = locate_template(frame, template, local, threshold, SCALES)
            if found:
                return found
        return locate_template(frame, template, region, threshold, SCALES)


class SearchView:
    def __init__(self, screen, icon, state):
        self.screen = screen
        self.state = state
        self.sx = (icon[2] - icon[0]) / (ICON[2] - ICON[0])
        self.sy = (icon[3] - icon[1]) / (ICON[3] - ICON[1])
        self.dx = icon[0] - ICON[0] * self.sx
        self.dy = icon[1] - ICON[1] * self.sy
        self.image = self.shifted()

    def point(self, point):
        x, y = point
        return round(self.sx*x + self.dx), round(self.sy*y + self.dy)

    def shifted(self, dx=0, dy=0):
        if (self.sx, self.sy, self.dx, self.dy, dx, dy) == (1, 1, 0, 0, 0, 0):
            return self.screen
        return self.screen.transform(REFERENCE_SIZE, Image.Transform.AFFINE,
                                     (self.sx, 0, self.dx + dx*self.sx,
                                      0, self.sy, self.dy + dy*self.sy), Image.Resampling.BICUBIC)

    def result(self):
        """Return a result crop aligned to the existing OCR and its live tap point."""
        left, top, right, bottom = (550, 905, 1240, 1640)
        r, g, b = np.moveaxis(np.asarray(self.image)[top:bottom, left:right].astype(np.int16), 2, 0)
        masks = {'blue': (b > 190) & (g > 150) & (b-r > 80),
                 'orange': (r > 180) & (r-b > 30) & (r > g)}
        candidates = []
        for color, mask in masks.items():
            count, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
            for x, y, width, height, area in stats[1:count]:
                center = left + x + width//2, top + y + height//2
                if 125 <= width <= 365 and 45 <= height <= 140 and area >= .60*width*height:
                    candidates.append((color, center))
                elif (color == 'orange' and 210 <= width <= 340 and 170 <= height <= 250
                      and area >= .52*width*height):
                    # Sent status can be attached to the card above the action row.
                    candidates.append((color, (center[0]-8, center[1]+38)))
        if len(candidates) > 1:
            raise RuntimeError('寻友结果区域出现多个可能的按钮，无法确认操作目标。')
        if not candidates:
            return 'unknown', self.image, None
        color, (x, y) = candidates[0]
        return color, self.shifted(x-1003, y-1152), self.point((x, y))


class HighFriendNavigationError(RuntimeError):
    """The currently displayed controls or identity cannot be confirmed."""


class HighFriendInterrupted(HighFriendNavigationError):
    pass


class HighFriendCleanupUnconfirmed(HighFriendNavigationError):
    """The bounded cleanup already tried; immediate retries must not resend Back."""


def _label_point(image, recognize, labels, region=None):
    """Find exactly one entire OCR label, joining adjacent Chinese word boxes."""
    from friend_profile_ocr import _rows
    x, y, r, b = region or (0, 0, *image.size)
    if r <= x or b <= y:
        return None
    hits = []
    data = recognize(image.crop((x, y, r, b)), language='chi_sim+eng', psm='11', tsv=True)
    for row in _rows(data or ''):
        groups = []
        for word in row:
            if not groups or word[0]-groups[-1][-1][2] > .85*(word[3]-word[1]):
                groups.append([])
            groups[-1].append(word)
        for group in groups:
            if ''.join(w[4] for w in group) in labels:
                hits.append((x+(group[0][0]+group[-1][2])//2,
                             y+(min(w[1] for w in group)+max(w[3] for w in group))//2))
    return hits[0] if len(hits) == 1 else None


def _portrait(image, box, radii):
    """Return a unique circular portrait candidate in a page-anchored ROI only."""
    x,y,r,b = box
    if not (0 <= x < r <= image.width and 0 <= y < b <= image.height):
        return None
    gray = np.asarray(image.crop(box).convert('L'))
    circles = cv2.HoughCircles(cv2.medianBlur(gray, 5), cv2.HOUGH_GRADIENT, 1.25,
                               minDist=radii[0]*1.6, param1=95, param2=38,
                               minRadius=radii[0], maxRadius=radii[1])
    if circles is None:
        return None
    valid = [(round(cx)+x, round(cy)+y) for cx,cy,rad in circles[0]
             if cx-rad >= -2 and cy-rad >= -2 and cx+rad <= r-x+2 and cy+rad <= b-y+2]
    return valid[0] if len(valid) == 1 else None


class HighFriendNavigator:
    """Search without ever using the result's add/apply action as a tap target."""
    def __init__(self, harvester, should_stop=None):
        self.h = harvester
        self.runner = harvester.runner
        self.device = self.runner.device
        self.ocr = self.device.recognize_private
        self.should_stop = should_stop

    def check(self):
        if self.should_stop and self.should_stop():
            raise HighFriendInterrupted('高阶好友拜访已中断。')

    def raw(self):
        raw = self.runner.screenshot(timeout_for=lambda cap: min(8, cap))
        self._last_raw = raw
        self._last_raw_at = time.monotonic()
        return raw

    def norm(self, raw):
        return self.h.image_frame(raw)

    def hit(self, frame, key, cutoff):
        score, point = self.h.match(frame, key)
        return point if score >= cutoff else None

    def search(self, raw):
        if getattr(self, '_last_search_raw', None) is not raw:
            try:
                self._last_search = self.device.locate_friend_search(raw)
                if (getattr(self._last_search, 'reused_position', False) is True and
                        not getattr(self, '_logged_search_position_reuse', False)):
                    self.runner.log('高阶好友：连续三帧位置一致，复用寻友框坐标；当前图仅核对标题与输入图标。')
                    self._logged_search_position_reuse = True
            except RuntimeError:
                self._last_search = None
            self._last_search_raw = raw
        return self._last_search

    def _remember_frame(self, slot, raw):
        if getattr(self,'_last_raw',None) is raw:
            setattr(self,slot,(raw,self._last_raw_at,self.device.device,self.device.screen_size))

    def _take_frame(self, slot):
        saved = getattr(self,slot,None)
        setattr(self,slot,None)
        if saved is not None:
            raw, stamp, target, size = saved
            if (0 <= time.monotonic()-stamp <= 4 and self.runner.last_image is raw and
                    (self.device.device,self.device.screen_size)==(target,size)):
                return raw
        return None

    def profile(self, raw):
        from friend_profile_ocr import profile_page
        if getattr(self, '_last_profile_raw', None) is not raw:
            self._last_profile = profile_page(raw, self.ocr)
            self._last_profile_raw = raw
        return self._last_profile

    def tap(self, point, reference):
        self.check()
        self.runner.click(point, reference=reference)

    def await_raw(self, predicate, *, cleanup=False, stage='页面切换', diagnostic=None, attempts=4):
        for i in range(attempts):
            if not cleanup:
                self.check()
            if i:
                self.runner.wait(.4)
            im = self.raw()
            self._last_raw = im
            if predicate(im):
                return im
        if diagnostic is not None and isinstance(im, Image.Image):
            from diagnostics import save_diagnostic
            try:
                path = save_diagnostic(im, self.runner.data, diagnostic)
                self.runner.log(f'高阶好友导航诊断（{stage}）：{path}')
            except (OSError, ValueError):
                pass
        raise HighFriendNavigationError(f'高阶好友：{stage}，{attempts} 帧未确认预期页面，未继续点击。')

    def await_transition(self, kind, predicate, **kwargs):
        """Avoid taking a predictably early frame; learn only from completed turns."""
        key = self.device.device, self.device.screen_size
        if getattr(self,'_transition_device',None) != key:
            self._transition_device = key
            self._transition_samples = {}
        misses, delay = self._transition_samples.get(kind,(0,0.))
        if delay < 0:  # This transition did not benefit from the bounded delay.
            return self.await_raw(predicate,**kwargs)
        if delay:
            if not kwargs.get('cleanup'):
                self.check()
            self.runner.wait(delay)
        seen = 0
        def measure(raw):
            nonlocal seen
            seen += 1
            return predicate(raw)
        raw = self.await_raw(measure,**kwargs)
        if seen > 1:
            misses += 1
            if misses >= 2:
                delay = .65 if not delay else 1. if delay < 1 else -1.
                misses = 0
                if delay > 0:
                    stage = '进好友花园' if kind == 'visit' else '回自己花园'
                    self.runner.log(f'高阶好友：{stage}连续未能用首帧确认，后续先等 {delay:.2f} 秒再取首帧。')
        elif seen == 1:
            misses = 0
        self._transition_samples[kind] = misses,delay
        return raw

    def recording_diagnostic(self, reason):
        """Keep local navigation evidence, without writing OCR text or IDs to logs."""
        from diagnostics import save_diagnostic
        self.runner.log(f'高阶好友记录导航：{reason}')
        for tag, raw in (('before', getattr(self, '_profile_origin', None)),
                         ('after', getattr(self, '_last_raw', None))):
            if not isinstance(raw, Image.Image):
                continue
            try:
                path = save_diagnostic(raw, self.runner.data, 'friend_profile_' + tag)
                self.runner.log(f'高阶好友记录导航诊断（{tag}）：{path}')
            except (OSError, ValueError):
                pass

    def same_recording_garden(self, raw, reference):
        """A background return button alone cannot authorize continuing harvest."""
        if not self.garden(raw) or self.profile(raw) is not None or self.search(raw) is not None:
            return False
        frame = self.norm(raw)
        # A translucent unrecognized modal can leave the old header/cards visible.
        # Require the untouched central scene to match as well; this is only an
        # optional-recording recovery check, not a generic garden/crop classifier.
        if frame.shape != reference.shape:
            return False
        height, width = frame.shape[:2]
        def scene(im):
            patch = im[round(.24*height):round(.79*height),
                       round(.12*width):round(.88*width)]
            return cv2.GaussianBlur(cv2.resize(patch, (64, 96)), (3, 3), 0).astype(np.int16)
        delta = np.abs(scene(frame) - scene(reference)).mean(axis=2)
        if float(delta.mean()) > 6 or float((delta > 18).mean()) > .02:
            return False
        before, current = self.h.card_layout(reference), self.h.card_layout(frame)
        if before is None or current is None or self.h.friend_similarity(reference, frame) < .98:
            return False
        a = self.h.card_identity(reference, before[0])
        b = self.h.card_identity(frame, current[0])
        scores = self.h.card_scores(a, b)
        return (self.h.confirmed_card(scores) or
                (not (self.h.has_card_name(a) and self.h.has_card_name(b)) and
                 scores[1] >= .90 and self.h.header_avatar_score(frame, current[0], b[0]) >= .84))

    def recover_recording(self, reference):
        """Optional recording failure may resume only at the proven original friend.

        At most one Back, and only from a positively identified profile. Unknown
        screens never trigger a key or coordinate. Two new garden frames must
        independently agree with the original identity before returning control.
        """
        stable = 0
        closed = getattr(self, '_recording_back_sent', False)
        previous = None
        for attempt in range(3):
            self.check()
            if attempt:
                self.runner.wait(.35)
            raw = self.raw()
            self._last_raw = raw
            if self.profile(raw) is not None:
                if closed:
                    break
                self.check()
                self._back_recording()
                closed = True
                stable = 0
                continue
            if self.same_recording_garden(raw, reference):
                if previous is not None and raw is not previous:
                    stable += 1
                else:
                    stable = 1
                if stable >= 2:
                    return self.norm(raw)
            else:
                stable = 0
            previous = raw
        self.recording_diagnostic('恢复后仍未确认原好友，保留现场，不盲退。')
        raise HighFriendNavigationError('高阶好友：记录失败后未确认原好友，未继续采集。')

    def garden(self, raw):
        f = self.norm(raw)
        return (self.hit(f, 'return_home', .84) is not None and
                self.hit(f, 'large_scissors', .80) is None and
                self.hit(f, 'list_title', .84) is None)

    def home(self, raw):
        f = self.norm(raw)
        return (self.hit(f,'friends_button',.78) is not None and
                self.hit(f,'list_title',.84) is None and self.hit(f,'return_home',.84) is None)

    def back(self):
        # Only called once per independently identified modal; never guess an X.
        self.device.garden_input((), 'shell','uitest','uiInput','keyEvent','Back')
        self.runner.wait(.45)

    def _back_recording(self):
        if getattr(self, '_recording_back_sent', False):
            raise HighFriendNavigationError('高阶好友：本次资料页已发送返回，不重复发送。')
        # The command may be delivered even if its transport acknowledgement fails.
        self._recording_back_sent = True
        self.back()

    def return_home(self, *, reuse_visited=False):
        self._recent_home = None
        raw = self._take_frame('_recent_garden') if reuse_visited else None
        if raw is None:
            raw = self._take_frame('_search_cleanup_frame')
        self._recent_garden = None
        search_backs = 0
        mini_closed = False
        for _ in range(6):
            if raw is None:
                raw = self.raw()
            f = self.norm(raw)
            # Small search-result cards are not full profile pages and can
            # cover the search title. A known, current mini-card is sufficient
            # to close that one layer, regardless of its ID mismatch.
            if self.cleanup_mini(raw) is not None:
                if mini_closed:
                    raise HighFriendCleanupUnconfirmed('高阶好友：小资料卡返回后仍未关闭，不重复返回。')
                mini_closed = True
                self.back()
                raw = self.raw()
                continue
            # Positive modal anchors outrank background garden/menu templates.
            if self.profile(raw) is not None or self.search(raw) is not None:
                was_search = self.search(raw) is not None
                if was_search:
                    if search_backs >= 2:
                        raise HighFriendCleanupUnconfirmed('高阶好友：寻友页两次返回后仍未关闭，保留现场。')
                    search_backs += 1
                self.back()
                advanced = self.raw()
                if self.profile(raw) is not None and self.profile(advanced) is not None:
                    raise HighFriendCleanupUnconfirmed('高阶好友：资料页未关闭，不再重复返回。')
                if self.search(raw) is not None and self.search(advanced) is not None:
                    # A Back can consume the input layer rather than the search
                    # modal. Settle without tapping; a second Back is permitted
                    # only from a freshly, positively identified search form.
                    self.runner.wait(.35)
                    advanced = self.raw()
                    if self.search(advanced) is not None:
                        if search_backs >= 2:
                            raise HighFriendCleanupUnconfirmed('高阶好友：寻友页两次返回后仍未关闭，保留现场。')
                        self.runner.log('高阶好友：返回后仍确认寻友页，再关闭一层；不点击搜索结果。')
                raw = advanced
                continue
            if self.garden(raw):
                point = self.hit(f,'return_home',.84)
                if point is not None:
                    self.h.tap(*point)
                    try:
                        home = self.await_transition('home', self.home, cleanup=True,
                                                     stage='确认回到自己的花园', attempts=8,
                                                     diagnostic='high_friend_return_home_after')
                    except HighFriendNavigationError:
                        self.return_home_diagnostic(raw, point)
                        raise
                    self._remember_frame('_recent_home',home)
                    self.runner.log('已确认回到自己的花园。')
                    return
            if self.hit(f,'large_scissors',.80) or self.hit(f,'list_title',.84):
                self.h.ensure_home()
                home = self.await_raw(self.home, cleanup=True)
                self._remember_frame('_recent_home',home)
                return
            if self.home(raw):
                self._remember_frame('_recent_home',raw)
                return
            raise HighFriendCleanupUnconfirmed('高阶好友：当前页面不明，未尝试盲退。')
        raise HighFriendCleanupUnconfirmed('高阶好友：没有确认回到自己的花园。')

    def cleanup_mini(self, raw):
        context = getattr(self, '_mini_cleanup_context', None)
        if context is None:
            return None
        target, size, avatar, seen, result = context
        if (self.device.device, raw.size) != (target, size):
            self._mini_cleanup_context = None
            return None
        if raw is seen:
            return result
        result = self.search_mini_profile(raw, avatar)
        self._mini_cleanup_context = (target, size, avatar, raw, result)
        return result

    def return_home_diagnostic(self, before, point):
        """Failure-only evidence: reuse the actual click source and last frame."""
        from diagnostics import save_diagnostic
        try:
            path = save_diagnostic(before, self.runner.data, 'high_friend_return_home_before')
            self.runner.log(f'高阶好友回家诊断（点击前）：{path}')
            after = getattr(self, '_last_raw', None)
            if isinstance(after, Image.Image):
                frame = self.norm(after)
                scores = '，'.join(f'{key} {self.h.match(frame,key)[0]:.3f}'
                                  for key in ('friends_button','list_title','return_home'))
                self.runner.log(f'高阶好友回家复核：归一化点击点 {point}；末帧 {scores}；未重发点击。')
        except (OSError, ValueError, TypeError):
            self.runner.log('高阶好友回家诊断保存失败；保留原导航异常。')

    def open_current_profile(self):
        self.check()
        raw = self.raw()
        if not self.garden(raw):
            return None
        if self.profile(raw) is not None or self.search(raw) is not None:
            raise HighFriendNavigationError('高阶好友：打开资料前仍有已识别面板，未点击头像。')
        from friend_harvest import SIZE, FRIEND_HEADER_REGION
        # Match the selected bottom card's portrait to the header, or abstain.
        f = self.norm(raw)
        layout = self.h.card_layout(f)
        if not layout:
            return None
        card = layout[0]
        avatar, _ = self.h.card_identity(f, card)
        if self.h.header_avatar_score(f,card,avatar) < .82:
            return None
        x,y,_,b = FRIEND_HEADER_REGION
        point = _portrait(Image.fromarray(cv2.cvtColor(f,cv2.COLOR_BGR2RGB)),
                          (x,y,x+130,b), (15,36))
        if not point:
            return None
        self._profile_origin = raw
        self._recording_back_sent = False
        self.tap(point, SIZE)
        self.runner.wait(.4)
        return self.await_raw(self.profile, stage='点击头像后，资料页标题/专属 ID 标签未确认')

    def close_current_profile(self):
        raw = self.raw()
        if self.profile(raw) is None:
            raise HighFriendNavigationError('高阶好友：尚未确认资料页，未发送返回。')
        origin = getattr(self, '_profile_origin', None)
        if origin is None:
            raise HighFriendNavigationError('高阶好友：缺少本次记录的原好友画面。')
        self._back_recording()
        reference = self.norm(origin)
        return self.norm(self.await_raw(lambda im: self.same_recording_garden(im, reference),
                                        cleanup=True, stage='关闭资料页后未确认原好友'))

    def field(self, view, expected=None):
        region = view.image.crop((175,780,600,880)).convert('L').resize((1275,300))
        first = (self.ocr(region, language='eng', psm='7', whitelist='0123456789') or '').strip()
        if expected is not None and first == expected:
            return first  # The actual result card is checked separately before visiting.
        alternate = region.point(lambda v: 255 if v>=150 else 0)
        second = (self.ocr(alternate, language='eng', psm='13', whitelist='0123456789') or '').strip()
        if expected is not None and second == expected:
            # Both OCR modes have the same authority for the already-known
            # search input. The destination profile still verifies its own ID.
            return second
        return first if first == second and re.fullmatch('[0-9]{10}',first) else None

    def result_avatar(self, view):
        # Existing friends need not have an add/apply button. Find the actual
        # light result card, then an independently observed circle at its left.
        # All positions below are measured within the live form or result card.
        cards = self.cards(view)
        if len(cards) != 1:
            return None
        x,y,w,h = cards[0]
        def box(l,t,r,b):
            return (round(x+w*l), round(y+h*t), round(x+w*r), round(y+h*b))
        point = _portrait(view.image,box(.012,.02,.194,.97),(round(.205*h),round(.38*h)))
        if not point:
            return None
        return view.point(point)

    @staticmethod
    def cards(view):
        rgb = np.asarray(view.image.convert('RGB'))[905:1650]
        mask = cv2.inRange(rgb,(225,210,185),(255,255,250))
        count,_,stats,_ = cv2.connectedComponentsWithStats(mask)
        return [(x,y+905,w,h) for x,y,w,h,a in stats[1:count].tolist()
                if 645 <= w <= 1200 and 135 <= h <= 340 and y > 2 and
                y+h < len(mask)-2 and a > .45*w*h]

    def list_entry(self, raw):
        previous = getattr(self, '_stable_list_entry', None)
        self._stable_list_entry = None
        # The footer has an orange Add control beside a blue Invite control.
        # A visit button inside a list row never forms this pair. Use color and
        # geometry plus a private OCR of just the orange control, sans icon.
        f = self.norm(raw)
        title = self.hit(f,'list_title',.84)
        if title is None:
            return None
        height,width = f.shape[:2]
        y0 = max(title[1]+1,round(height*.76))
        hsv = cv2.cvtColor(f[y0:],cv2.COLOR_BGR2HSV)
        def buttons(lo,hi):
            count,_,stats,_ = cv2.connectedComponentsWithStats(cv2.inRange(hsv,lo,hi))
            return [(x,y+y0,w,h) for x,y,w,h,a in stats[1:count].tolist()
                    if .20*width < w < .43*width and .023*height<h<.075*height
                    and a > .45*w*h]
        pairs = [(x,y,w,h) for x,y,w,h in buttons((0,65,130),(28,255,255))
                 for bx,by,bw,bh in buttons((88,65,130),(118,255,255))
                 if 0 < x-bx-bw < .23*width and abs(y-by)<.25*h and
                 .80 < w/bw < 1.25 and .80 < h/bh < 1.25]
        if len(pairs)!=1:
            return None
        x,y,w,h = pairs[0]
        sx,sy = raw.width/width,raw.height/height
        roi = (round((x+.23*w)*sx), round((y+.10*h)*sy),
               round((x+.995*w)*sx), round((y+.90*h)*sy))
        label = raw.crop(roi).convert('L')
        label = label.resize((label.width*2,label.height*2))
        scope = (getattr(getattr(self, 'device', None), 'device', None), raw.size)
        point = (round((x+w/2)*sx), round((y+h/2)*sy))
        pixels = np.asarray(label)
        same = False
        if previous and previous[0] == scope:
            _, old_point, old_pixels, count, old_raw = previous
            if (max(abs(a-b) for a,b in zip(point,old_point)) <= 3 and
                    old_pixels.shape == pixels.shape and pixels.std() > 12):
                score = float(cv2.matchTemplate(pixels,old_pixels,cv2.TM_CCOEFF_NORMED)[0,0])
                same = score >= .985 and float(np.abs(pixels.astype(np.int16)-old_pixels.astype(np.int16)).mean()) < 4
            if same and count >= 3:
                # Title + unique live orange/blue geometry were checked above;
                # reuse only the OCR-confirmed label, never a user's identity.
                self._stable_list_entry = previous
                if (not getattr(self, '_logged_list_position_reuse', False) and
                        getattr(self, 'runner', None) is not None):
                    self.runner.log('高阶好友：连续三帧入口一致，复用添加好友定位；本帧标题、按钮和文字图像已核对，跳过重复 OCR。')
                    self._logged_list_position_reuse = True
                return point
        self._stable_list_entry = None
        seen = self.ocr(label, language='chi_sim', psm='7')
        if ''.join((seen or '').split()).strip('。:：()（）|丨') != '添加好友':
            # Fallback for stylized type: the footer geometry is still required.
            return _label_point(raw,self.ocr,{'添加好友'},roi)
        count = previous[3] + (previous[4] is not raw) if same else 1
        self._stable_list_entry = (scope, point, pixels.copy(), count, raw)
        return point

    def search_mini_profile(self, raw, avatar):
        """Recognize the small profile above the exact search result just tapped."""
        self._mini_failure = '头像关联搜索范围无效'
        w, h = raw.size
        x0, y0 = max(0, avatar[0]-round(.14*w)), max(0, avatar[1]-round(.17*h))
        x1, y1 = min(w, avatar[0]+round(.43*w)), min(h, avatar[1]-round(.02*h))
        if x1 <= x0 or y1 <= y0:
            return None
        rgb = np.asarray(raw.crop((x0,y0,x1,y1)).convert('RGB')).astype(np.int16)
        r,g,b = np.moveaxis(rgb,2,0)
        mask = ((r>195)&(g>=110)&(g<205)&(b<162)&(r-g>15)&(r-b>56)).astype(np.uint8)
        _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        buttons = [(x+x0,y+y0,a,b) for x,y,a,b,area in stats[1:]
                   if .13*w <= a <= .26*w and .016*h <= b <= .044*h and
                   2 <= a/b <= 4.6 and area >= .67*a*b]
        if len(buttons) != 1:
            self._mini_failure = f'拜访按钮候选 {len(buttons)} 个'
            return None
        x,y,bw,bh = buttons[0]
        label_box = (round(x+.22*bw),round(y+.12*bh),round(x+.78*bw),round(y+.90*bh))
        label = raw.crop(label_box)
        text = self.ocr(label.resize((label.width*2,label.height*2)),language='chi_sim',psm='7') or ''
        if ''.join(text.split()).strip('·|丨-–—.。:：()（）[]【】“”‘’') != '拜访':
            self._mini_failure = '按钮文字未确认拜访'
            return None
        # The mini card has one labeled ID row above its orange Visit button.
        # Do not accept a nearby number, the search field, or the owner's ID.
        box=(round(x+.03*bw),round(y-3.69*bh),round(x+1.78*bw),round(y-2.79*bh))
        if not (0 <= box[0] < box[2] <= w and
                max(0,avatar[1]-round(.24*h)) <= box[1] < box[3] < y):
            self._mini_failure = '小卡 ID 区域越界'
            return None
        row = raw.crop(box)
        row = row.resize((row.width*2,row.height*2))
        pattern = re.compile(r'星\s*空\s*[I1l|]\s*D\s*[:：]?\s*([0-9]{10})',re.I)
        values = set()
        for image in (row, ImageOps.autocontrast(ImageOps.grayscale(row))):
            result = pattern.fullmatch((self.ocr(image,language='chi_sim+eng',psm='7') or '').strip())
            if result:
                values.add(result[1])
        if len(values) != 1:
            self._mini_failure = '小卡完整 ID 未读清' if not values else '小卡两种识别结果冲突'
            return None
        self._mini_failure = None
        return values.pop(),(x+bw//2,y+bh//2),(x,y,bw,bh)

    def visit_id(self, account):
        from friend_profile_ocr import read_profile_id
        from friend_profile_regions import read_profile_regions
        if not isinstance(account,str) or not re.fullmatch('[0-9]{10}',account):
            raise HighFriendNavigationError('高阶好友：ID 格式不正确。')
        self.check()
        self._mini_cleanup_context = None
        self._recent_garden = None
        raw = self._take_frame('_recent_home')
        if raw is None:
            raw = self.raw()
        if not self.home(raw):
            # The own-garden entry marker can disappear during a brief camera
            # animation. One read-only refresh is enough to avoid aborting a
            # whole round on a single frame; never act without current proof.
            raw = self.await_raw(self.home, stage='重新确认自己的花园',
                                 diagnostic='high_friend_home_before_visit', attempts=1)
        if self.profile(raw) or self.search(raw):
            raise HighFriendNavigationError('高阶好友：没有确认自己的花园，未打开列表。')
        from friend_harvest import SIZE
        self.tap(self.hit(self.norm(raw),'friends_button',.78), SIZE)
        list_frame = None
        def list_ready(im):
            nonlocal list_frame
            list_frame = self.norm(im)
            return self.hit(list_frame, 'list_title', .84)
        try:
            raw = self.await_raw(list_ready,stage='打开好友列表',diagnostic='high_friend_open_list')
        except HighFriendInterrupted:
            raise
        except HighFriendNavigationError:
            last = getattr(self,'_last_raw',None)
            if last is None or not self.home(last) or self.profile(last) or self.search(last):
                raise
            point = self.hit(self.norm(last),'friends_button',.78)
            if not point:
                raise
            self.runner.log('高阶好友：打开好友列表未完成，新截图仍确认在自家花园；重试一次好友入口。')
            self.tap(point,SIZE)
            raw = self.await_raw(list_ready,stage='重试打开好友列表',diagnostic='high_friend_open_list_retry')
        if list_frame is not None and self.h.unmarked_first_page(list_frame):
            before = self.h.list_row_strips(list_frame)
            self.runner.wait(.4)
            raw = self.await_raw(list_ready, stage='复核好友列表首页', diagnostic='high_friend_first_page')
            self.h.confirm_list_limit(before, list_frame)
        entry = self.list_entry(raw)
        if not entry:
            raise HighFriendNavigationError('高阶好友：未唯一识别好友列表的「添加好友」入口。')
        self.tap(entry,raw.size)
        raw = self.await_raw(self.search, stage='打开星空寻友')
        view = self.search(raw)
        if view.state == 'filled':
            self.tap(view.point((1037,840)),REFERENCE_SIZE)
            raw = self.await_raw(lambda im:(v:=self.search(im)) and v.state=='empty', stage='清空旧搜索结果')
            view = self.search(raw)
        if view.state != 'empty' or view.result()[0] != 'unknown' or self.cards(view):
            raise HighFriendNavigationError('高阶好友：未确认搜索框为空且旧结果已消失。')
        x,y = self.device.search_input_point(view)
        self.check()
        self.device.garden_input(((x,y),),'shell','uitest','uiInput','inputText',str(x),str(y),account)
        self.runner.wait(.6)
        failures = []
        for attempt in range(4):
            self.check()
            raw = self.raw()
            view = self.search(raw)
            field = self.field(view, expected=account) if view and view.state == 'filled' else None
            if view and view.state == 'filled' and field == account:
                point = self.result_avatar(view)
                if point:
                    break
                if _label_point(view.image,self.ocr,{'未找到该用户','未搜索到用户','未找到用户','暂无搜索结果'},
                                (60,905,1200,1640)) and not self.cards(view):
                    self.runner.log('高阶好友：输入 ID 已核对，页面明确无搜索结果，跳过本项。')
                    self._remember_frame('_search_cleanup_frame',raw)
                    self.return_home()
                    return None
                failures.append(f'第{attempt+1}帧：输入一致，结果卡{len(self.cards(view))}个，头像未唯一确认')
            else:
                reason = ('寻友页未识别' if view is None else
                          '输入框未填入' if view.state != 'filled' else
                          '完整输入 ID OCR 未通过' if field is None else '输入 ID 与本项不一致')
                failures.append(f'第{attempt+1}帧：{reason}')
            if attempt < 3:
                self.runner.wait(.45)
        else:
            self.runner.log('高阶好友搜索复核｜' + '；'.join(failures))
            self._remember_frame('_search_cleanup_frame',raw)
            if isinstance(raw, Image.Image):
                from diagnostics import save_diagnostic
                try:
                    path = save_diagnostic(raw,self.runner.data,'high_friend_search_result')
                    self.runner.log(f'高阶好友搜索结果诊断：{path}')
                except (OSError,ValueError,TypeError):
                    pass
            if view is not None:
                # No result/avatar touch was sent. Recover from the positively
                # identified search form and skip this attempt, not the saved ID.
                self.return_home()
                self.runner.log('高阶好友：本项搜索未确认，已回家；仅本轮跳过，名单保留。')
                return None
            raise HighFriendNavigationError('高阶好友：未确认输入的完整 ID 或唯一的结果头像，未点击；详见搜索复核原因。')
        self.runner.log('高阶好友：输入和唯一结果已核对，正在打开好友资料。')
        self.tap(point,REFERENCE_SIZE)
        raw_avatar = (round(point[0]*raw.width/REFERENCE_SIZE[0]),
                      round(point[1]*raw.height/REFERENCE_SIZE[1]))
        mini = None
        def confirmed_profile(im):
            nonlocal mini
            mini = self.search_mini_profile(im,raw_avatar)
            self._mini_cleanup_context = (self.device.device, im.size, raw_avatar, im, mini)
            return mini is not None or self.profile(im) is not None
        try:
            first = self.await_raw(confirmed_profile, stage='点击搜索结果后确认资料页',
                                   diagnostic='high_friend_search_profile')
        except HighFriendInterrupted:
            raise
        except HighFriendNavigationError:
            self.runner.log('高阶好友小卡复核：' + (getattr(self, '_mini_failure', None) or '完整资料页未确认'))
            # A visible but unreadable mini card is not a reason to terminate
            # the entire roster. Cleanup is still page-confirmed and bounded;
            # never retry the avatar or Visit touch on an unknown screen.
            last = getattr(self, '_last_raw', None)
            if last is not None and self.search(last) is not None:
                self._remember_frame('_search_cleanup_frame', last)
                self.return_home()
                self.runner.log('高阶好友：资料识别未确认，已回家；仅本轮跳过，名单保留。')
                return None
            raise
        self.check()
        if mini is not None:
            if mini[0]!=account:
                self.runner.log('高阶好友：小资料卡 ID 与本次搜索不一致，未拜访，回家后跳过本项。')
                from diagnostics import save_diagnostic
                try:
                    path = save_diagnostic(first, self.runner.data, 'high_friend_mini_id_mismatch')
                    self.runner.log(f'高阶好友小资料卡不一致诊断：{path}')
                except (OSError, ValueError, TypeError):
                    pass
                self._remember_frame('_search_cleanup_frame',first)
                self.return_home()
                return None
            self.runner.log('高阶好友：小资料卡当前帧确认 ID 与拜访按钮，点击拜访。')
            self.tap(mini[1],first.size)
            return self.await_visited_garden()
        fresh = self.raw()
        self.check()
        identity_reader = getattr(self.device, 'farm_view_identity', None)
        identity = identity_reader() if callable(identity_reader) else None
        fingerprint = (identity[0] if isinstance(identity, tuple) and len(identity) == 2 and
                       identity[1] == first.size else None)
        reading = read_profile_regions(first, fresh, self.ocr, data=self.runner.data,
                                       fingerprint=fingerprint, fallback=read_profile_id)
        if reading.account != account:
            raise HighFriendNavigationError('高阶好友：资料页完整 ID 未能与本次搜索一致，未拜访。')
        page = self.profile(fresh)
        if not page:
            raise HighFriendNavigationError('高阶好友：资料页已变化。')
        visit = _label_point(fresh,self.ocr,{'拜访'},(0,page.id_box[3],fresh.width,fresh.height))
        if not visit:
            raise HighFriendNavigationError('高阶好友：资料页没有唯一可确认的「拜访」按钮。')
        route = '已保存区域' if reading.source == 'calibrated' else '自动定位'
        self.runner.log(f'高阶好友：用{route}双帧核对 ID 一致，点击拜访。')
        self.tap(visit, fresh.size)
        return self.await_visited_garden()

    def await_visited_garden(self):
        garden = self.await_transition('visit',
                                       lambda im: self.garden(im) and self.profile(im) is None
                                       and self.search(im) is None, stage='拜访后确认好友花园',
                                       diagnostic='high_friend_search_garden')
        self._remember_frame('_recent_garden',garden)
        self._mini_cleanup_context = None
        return self.norm(garden)
