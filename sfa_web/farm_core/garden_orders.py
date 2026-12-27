"""Garden order recognition and device-side submission."""
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

from . import friend_icons as icons_api
from .diagnostics import diagnostic_chinese_font, draw_match_label, prune_diagnostics, save_diagnostic
from .farm import FarmRunner, FarmStopped, MAX_DEVICE_BATCH
from .page_positions import REFERENCE_SIZE, around, locate_template, normalized

PANEL_LIST = (148, 702, 1130, 2390)
TITLE_CENTER = (635, 548)
CLOSE_CENTER = (1085, 612.5)
ORDER_SCALES = (.70, .74, .78, .82, .84, .86, .88, .90, .92, .94, .96, .98,
                1., 1.02, 1.04, 1.06, 1.08, 1.10, 1.13, 1.16, 1.19, 1.22, 1.26, 1.30, 1.35, 1.40)
HOME_CONTROL_SCALES = (.56, .58, .60, .62, .64, .66, .68) + ORDER_SCALES
HOME_STRETCHED_SCALES = tuple((scale, scale * aspect) for scale in HOME_CONTROL_SCALES
                              for aspect in (.92, .96, 1.04, 1.08))
ROW_HEIGHT = 309
SCROLL_STEP = 174
ORDER_SCROLL_SPEED = 500
ORDER_SCROLL_SPEED_RANGE = (250, 1000)
ORDER_CLICK_INTERVAL_MS = 600
TIMER_SETTLE_SECONDS = 5


MATCH_LABELS = {
    'entry': '订单入口文字', 'entry_alt': '订单入口文字（另一角度）',
    'timer': '订单倒计时', 'ready': '订单绿勾', 'bubble_outline': '订单气泡边框',
    'ready_touch': '订单提交位置', 'timer_digits': '倒计时数字区域',
    'panel': '订单面板标题', 'close': '关闭按钮', 'refreshing': '订单刷新中', 'submit': '提交按钮',
    'go_space': '前往星空', 'friends_button': '好友按钮', 'backpack': '背包按钮',
    'return_home': '好友花园回家按钮', 'return_home_v2': '好友花园回家按钮',
}


class OrderViewUnavailable(FarmStopped):
    """Order state is unreadable before any action was taken on this view."""


class OrderEntryUnavailable(OrderViewUnavailable):
    """No order panel or validated entrance on the initial frame of a count."""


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
    def __init__(self, assets, *, icons=None, cache_path=None):
        self.icons = icons
        self.templates = {}
        self.positions = None
        self.last_frame = None
        self.last_layout = None
        self.last_title = None
        self.home_frame = None
        self.home_anchors = None
        self.bubble_frame = None
        self.bubble_result = None, None
        self.evidence_frame = None
        self.half_frame = None
        self.evidence = {}
        # Gate 9B：按 (设备指纹, 分辨率, 模板键) 缓存上次命中的最优 scale，
        # 下次优先尝试 [cached, 相邻 ±1 档]，未命中再回退全量多尺度扫描。
        # Gate 9D：轻量持久化到用户目录，容器重启后不丢冷启动（覆盖 detect_panel /
        # home_layout / 气泡与绿勾匹配等全部多尺度模板）。
        self._scale_cache = {}
        self._scale_cache_path = Path(cache_path) if cache_path else None
        self._load_scale_cache()
        order_names = ('entry', 'timer', 'ready', 'panel', 'close', 'refreshing', 'submit', 'entry_delivery', 'backpack')
        paths = {name: assets / (name + '.png') for name in order_names}
        home_templates = {'go_space': 'farm', 'friends_button': 'friend',
                          'return_home': 'friend', 'return_home_v2': 'friend'}
        paths.update({name: assets.parent / folder / (name + '.png') for name, folder in home_templates.items()})
        for name, path in paths.items():
            with Image.open(path) as source:
                self.templates[name] = np.asarray(source.convert('RGB'))

        # Keep the bright text strokes. Exclude the part of each crop occupied by
        # the vehicle or its platform so a paint or model change cannot move the entrance.
        self.entry_glyphs = {}
        for key, source, polygon, width in (
                ('entry', 'entry', [(0, 0), (30, 4), (132, 42), (131, 83), (0, 42)], 131),
                ('entry_alt', 'entry_delivery', [(0, 0), (36, 6), (116, 31), (116, 69), (0, 43)], 116)):
            ink = self.entry_ink(self.templates[source])
            mask = np.zeros_like(ink)
            cv2.fillPoly(mask, [np.array(polygon)], 1)
            self.entry_glyphs[key] = (ink * mask)[:, :width]

    @staticmethod
    def frame(image):
        return np.asarray(normalized(image.convert('RGB'), REFERENCE_SIZE))

    def _serialize_scale_key(self, key):
        identity, size, name = key
        dims = f'{size[0]}x{size[1]}' if size else ''
        return f'{identity}|{dims}|{name}'

    def _load_scale_cache(self):
        path = self._scale_cache_path
        if path is None:
            return
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(raw, dict):
            return
        loaded = {}
        for text, value in raw.items():
            parts = str(text).split('|', 2)
            if len(parts) != 3:
                continue
            if isinstance(value, list) and len(value) == 2 and all(
                    isinstance(item, (int, float)) for item in value):
                value = (float(value[0]), float(value[1]))
            elif isinstance(value, (int, float)):
                value = float(value)
            else:
                continue
            dims = parts[1]
            size = ()
            if 'x' in dims:
                left, _, right = dims.partition('x')
                if left.isdigit() and right.isdigit():
                    size = (int(left), int(right))
            loaded[(parts[0], size, parts[2])] = value
        if loaded:
            self._scale_cache.update(loaded)

    def _persist_scale_cache(self):
        path = getattr(self, '_scale_cache_path', None)
        if path is None:
            return
        try:
            payload = {self._serialize_scale_key(key): (
                [round(float(value[0]), 4), round(float(value[1]), 4)]
                if isinstance(value, tuple) else round(float(value), 4))
                for key, value in self._scale_cache.items()
                if isinstance(value, tuple) or isinstance(value, (int, float))}
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            temporary.replace(path)
        except (OSError, TypeError, ValueError):
            pass

    def _remember_scale(self, key, value):
        previous = self._scale_cache.get(key)
        if previous is not None:
            if isinstance(value, tuple) and isinstance(previous, tuple):
                if (abs(previous[0] - value[0]) < 0.004
                        and abs(previous[1] - value[1]) < 0.004):
                    return
            elif not isinstance(value, tuple) and not isinstance(previous, tuple):
                if abs(float(previous) - float(value)) < 0.004:
                    return
        self._scale_cache[key] = value
        self._persist_scale_cache()

    def _scale_key(self, name):
        device = getattr(self.icons, 'device', None)
        identity = getattr(device, 'verified_fingerprint', None) or getattr(device, 'device', '')
        size = getattr(device, 'screen_size', None)
        return (str(identity or ''), tuple(size) if isinstance(size, (tuple, list)) else (),
                name)

    def _scale_from_box(self, box, name, half_size, *, tuple_scales=False):
        template = self.templates[name]
        width = max(1, box[2] - box[0])
        height = max(1, box[3] - box[1])
        if half_size:
            # half_size 的 evidence['box'] 已乘 2 还原到全分辨率，先折半再算比例
            width = width / 2
            height = height / 2
        sx = width / max(1, template.shape[1])
        if tuple_scales:
            # Gate 9D：气泡/绿勾使用 (sx, sy) 二维尺度，缓存完整二元组避免纵向错配
            return (round(sx, 4), round(height / max(1, template.shape[0]), 4))
        return sx

    def _ordered_scales(self, scales, cached):
        """缓存命中时把 [cached, 相邻 ±1 档] 提到最前；否则原样全量扫描。"""
        if cached is None:
            return list(scales), None
        plain = [scale for scale in scales if not isinstance(scale, tuple)]
        if plain:
            if isinstance(cached, tuple):
                cached = float(cached[0])
            index = min(range(len(plain)), key=lambda i: abs(plain[i] - cached))
            priority = [plain[index]]
            if index > 0:
                priority.append(plain[index - 1])
            if index + 1 < len(plain):
                priority.append(plain[index + 1])
            rest = [scale for scale in plain if scale not in priority]
            return priority + rest, (index, len(plain))
        # 元组 scale（sx, sy）：优先精确缓存二元组，再按 sx/sy 距离排序
        tuples = [item for item in scales if isinstance(item, tuple)]
        if isinstance(cached, tuple):
            target = (float(cached[0]), float(cached[1]))
            ordered = sorted(tuples, key=lambda item: (abs(float(item[0]) - target[0])
                                                       + abs(float(item[1]) - target[1])))
        else:
            ordered = sorted(tuples, key=lambda item: abs(float(item[0]) - float(cached)))
        return ordered, (0, len(tuples))

    def match(self, frame, name, region, threshold, scales=(1.,), *, half_size=False, ambiguity_margin=.035):
        if self.evidence_frame is not frame:
            self.evidence_frame = frame
            self.evidence = {}
            self.half_frame = None
        evidence = {}
        key = self._scale_key(name)
        cached = self._scale_cache.get(key)
        scale_list = tuple(scales)
        tuple_scales = bool(scale_list) and all(isinstance(item, tuple) for item in scale_list)
        if half_size:
            # These UI templates were captured at half the order reference resolution.
            if self.half_frame is None:
                self.half_frame = cv2.resize(frame, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
            smaller = self.half_frame
            search = tuple(edge//2 for edge in region)

            def run_half(candidates, target):
                locate_template(smaller, self.templates[name], search, threshold,
                                candidates, evidence=target)
                if target['box'] is not None:
                    target['box'] = tuple(edge*2 for edge in target['box'])

            if cached is not None and len(tuple(scales)) > 1:
                ordered, _ = self._ordered_scales(tuple(scales), cached)
                # 先试缓存档 + 相邻档；命中即返回，未命中再全量回退
                head = ordered[:3]
                quick = {}
                run_half(head, quick)
                if quick.get('accepted'):
                    evidence = quick
                    evidence['roi'] = region
                    evidence['scale_cached'] = True
                    self.evidence.setdefault(name, []).append(evidence)
                    self._remember_scale(key, self._scale_from_box(evidence['box'], name, True, tuple_scales=tuple_scales))
                    return evidence['box']
                run_half(list(scales), evidence)
            else:
                run_half(list(scales), evidence)
            evidence['roi'] = region
        else:
            if cached is not None and len(tuple(scales)) > 1:
                ordered, _ = self._ordered_scales(tuple(scales), cached)
                head = ordered[:3]
                quick = {}
                locate_template(frame, self.templates[name], region, threshold, head,
                                evidence=quick, ambiguity_margin=ambiguity_margin)
                if quick.get('accepted'):
                    evidence = quick
                    evidence['scale_cached'] = True
                    self.evidence.setdefault(name, []).append(evidence)
                    self._remember_scale(key, self._scale_from_box(evidence['box'], name, False, tuple_scales=tuple_scales))
                    return evidence['box']
            locate_template(frame, self.templates[name], region, threshold, scales, evidence=evidence,
                            ambiguity_margin=ambiguity_margin)
        self.evidence.setdefault(name, []).append(evidence)
        if evidence.get('accepted') and evidence.get('box') is not None:
            self._remember_scale(key, self._scale_from_box(evidence['box'], name, half_size, tuple_scales=tuple_scales))
        return evidence['box'] if evidence['accepted'] else None

    def shared_anchor(self, frame, name, region, default, *, versions=None):
        if self.icons is None:
            return default
        detail = self.evidence[name][-1]
        if detail.get('ambiguous'):
            return None
        try:
            if versions is None:
                versions = self.icons.versions(name)
            if not versions:
                return default
            size = icons_api.reference(name)
            native = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
            if size != REFERENCE_SIZE:
                native = cv2.resize(native, size, interpolation=cv2.INTER_AREA)
            attempts = []
            hit = icons_api.version_hit(native, name, versions, attempts)
            if not hit:
                return default
            score, found = hit
            box = icons_api.project(found, size, REFERENCE_SIZE)
            if not (region[0] <= box[0] < box[2] <= region[2] and region[1] <= box[1] < box[3] <= region[3]):
                raise icons_api.IconError('自定义图标不在业务允许的区域内。')
            if default is not None:
                icons_api.compatible((score, box), (detail['score'], default))
            selected = next(item for item in attempts if item['accepted'] and item['box'] == found and item['score'] == score)
            self.evidence[name].append(dict(selected, box=box, roi=region))
            return box
        except (icons_api.IconError, OSError) as exc:
            self.evidence[name].append(dict(detail, accepted=False, ambiguous=True, error=str(exc)))
            return None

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
        cached_scale = self._scale_cache.get(self._scale_key(name))
        if cached_scale is not None:
            hit = self.match(frame, name, reference_region, threshold, (cached_scale,))
            if hit:
                return hit
        hit = self.match(frame, name, reference_region, threshold)
        if hit:
            return hit
        hit = self.match(frame, name, reference_region, threshold,
                         (.90, .94, .96, .98, 1.02, 1.04, 1.07, 1.14))
        return hit or self.match(frame, name, wide_region, threshold, ORDER_SCALES)

    @staticmethod
    def entry_ink(frame):
        red, green, blue = np.moveaxis(frame.astype(np.int16), 2, 0)
        gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY).astype(np.float32)
        detail = gray - cv2.GaussianBlur(gray, (0, 0), 3)
        white = (red > 165) & (green > 160) & (blue > 118) & (red-blue < 103) & (blue-red < 47)
        return (np.clip((detail-5)*9, 0, 255) * white).astype(np.uint8)

    def entry(self, frame):
        state, _ = self.bubble(frame)
        if state is None:
            return None
        bubble = self.evidence['bubble_outline'][-1]['box']
        left, _, right, bottom = bubble
        span = right-left
        # The label is below the bubble. Its exact position depends on the skin.
        region = (max(0, left-span//2), bottom+span//5,
                  min(frame.shape[1], right+span//3), min(frame.shape[0], bottom+2*span))
        x1, y1, x2, y2 = region
        if x1 >= x2 or y1 >= y2:
            return None
        ink = self.entry_ink(frame[y1:y2, x1:x2])
        scale = span/280
        scales = ORDER_SCALES + tuple((scale*x, scale*y) for x, y in
                                      ((1, 1), (.94, 1), (1.06, 1), (1, .94), (1, 1.06)))
        candidates = []
        ambiguous = False
        for name, glyph in self.entry_glyphs.items():
            evidence = {}
            hit = locate_template(ink, glyph, (0, 0, x2-x1, y2-y1), .69, scales, evidence=evidence,
                                  ambiguity_margin=1.)
            evidence['roi'] = region
            if evidence['box'] is not None:
                l, t, r, b = evidence['box']
                evidence['box'] = l+x1, t+y1, r+x1, b+y1
            self.evidence[name] = [evidence]
            ambiguous |= evidence['ambiguous']
            if hit:
                candidates.append((hit[0], evidence['box']))
        if len(candidates) == 2:
            (_, a), (_, b) = candidates
            overlap = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
            small_area = min((r-l)*(b-t) for _, (l, t, r, b) in candidates)
            ambiguous |= overlap < .5*small_area
        if ambiguous:
            for name in self.entry_glyphs:
                self.evidence[name][-1].update(accepted=False, ambiguous=True)
            return None
        if candidates:
            return max(candidates)[1]
        return None

    def remember(self, **boxes):
        try:
            self.positions.save(**boxes)
        except OSError:
            # The live match still applies when the cache cannot be written.
            pass

    def detect_panel(self, frame):
        height, width = frame.shape[:2]
        wide = (0, 80, width, height*3//5)
        try:
            versions = self.icons.versions('panel') if self.icons is not None else []
        except (icons_api.IconError, OSError) as exc:
            # Initialize the evidence for this frame and block any home fallback.
            self.match(frame, 'panel', wide, .89)
            self.evidence['panel'][-1].update(accepted=False, ambiguous=True, error=str(exc))
            self.last_title = None
            return None
        title = None
        if versions:
            # Verify both sources in the wide band. Do not perform the 28-scale
            # native fallback on every frame after a successful user repair.
            fixed = self.match(frame, 'panel', wide, .89, ambiguity_margin=1.)
            title = self.shared_anchor(frame, 'panel', wide, fixed, versions=versions)
            if self.evidence['panel'][-1]['ambiguous']:
                self.last_title = None
                return None
        if title is None:
            title = self.find_anchor(frame, 'panel', .89, (360, 400, 900, 690), wide)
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
        close = self.shared_anchor(frame, 'close', roi, close)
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

    def home_layout(self, frame):
        if self.home_frame is frame:
            return self.home_anchors
        self.home_frame = frame
        self.home_anchors = None
        height, width = frame.shape[:2]
        # Gate 9D：先匹配主页控件（go_space / 好友按钮，带尺度缓存通常 <0.2 秒）。
        # 两个控件都强命中且相对位置合法 → 确定是自己花园主页，直接跳过昂贵的
        # 订单面板全屏多尺度搜索（实测每次 ~2.3 秒）与回家模板复核（~1.6 秒）。
        navigation = self.home_control(frame, 'go_space', (width//6, height//8, width*5//6, height*9//20))
        if self.evidence['go_space'][-1].get('error'):
            return None
        friends = self.home_control(frame, 'friends_button', (width*3//5, height*7//10, width, height))
        if navigation is not None and friends is not None and friends[0] > navigation[2]:
            self.home_anchors = navigation, friends
            return self.home_anchors
        # 未确认主页：先排除订单面板（面板打开时 go_space 被遮挡不会命中）。
        if (self.panel(frame) or self.last_title is not None or
                any(item.get('ambiguous') for item in self.evidence.get('panel', ()))):
            return None
        if friends is None:
            return None
        if navigation is None:
            # A transient overlay can cover the upper navigation label. Require
            # two distinct bottom controls in their normal relative arrangement.
            span = friends[2]-friends[0]
            backpack = self.home_control(frame, 'backpack',
                                         (max(0, friends[0]-3*span), max(0, friends[1]-span),
                                          friends[0], min(height, friends[3]+span)))
            if backpack is None or abs((friends[1]+friends[3])-(backpack[1]+backpack[3])) > span:
                return None
        elif friends[0] <= navigation[2]:
            return None
        # The lower-right control in a friend's garden can look like an astronaut too.
        for name in ('return_home', 'return_home_v2'):
            back = self.home_control(frame, name, (width*3//5, height*3//5, width, height))
            if back or self.evidence[name][-1]['ambiguous']:
                return None
        self.home_anchors = navigation, friends
        return self.home_anchors

    def home_control(self, frame, name, region):
        box = self.match(frame, name, region, .84, HOME_CONTROL_SCALES, half_size=True)
        if box is None and not self.evidence[name][-1]['ambiguous']:
            box = self.match(frame, name, region, .84, HOME_STRETCHED_SCALES, half_size=True)
        if box is None and not self.evidence[name][-1]['ambiguous']:
            # Gate 20K-Hotfix4：雪景等主题换肤让整图模板外围背景变色（幼苗雪景实测 go_space
            # 整图 0.785 < 0.84），裁掉模板外圈 18% 背景边只留中心文字/图标做灰度匹配兜底
            # （雪景实测 0.886/0.894）；仅唯一强命中 >=0.84 才采用，绝不降低原有阈值。
            box = self.center_cropped_home_control(frame, name, region)
        if name == 'return_home_v2':
            return box  # the shared return_home entry already covers both versions
        return self.shared_anchor(frame, name, region, box)

    def center_cropped_home_control(self, frame, name, region):
        """主题无关花园页控件兜底：中心裁剪灰度匹配（去背景边距），返回参考分辨率框。"""
        template = self.templates.get(name)
        if not isinstance(template, np.ndarray) or template.size == 0:
            return None
        height, width = template.shape[:2]
        inset_y, inset_x = max(1, int(height * .18)), max(1, int(width * .18))
        core = template[inset_y:height - inset_y, inset_x:width - inset_x]
        if core.size == 0 or core.shape[0] < 8 or core.shape[1] < 8:
            return None
        if self.half_frame is None:
            self.half_frame = cv2.resize(frame, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
        search = tuple(edge // 2 for edge in region)
        evidence = {}
        try:
            locate_template(cv2.cvtColor(self.half_frame, cv2.COLOR_RGB2GRAY),
                            cv2.cvtColor(core, cv2.COLOR_RGB2GRAY),
                            search, .84, HOME_CONTROL_SCALES, evidence=evidence)
        except Exception:  # noqa: BLE001 - 兜底匹配异常按未命中
            return None
        evidence['roi'] = region
        evidence['center_cropped'] = True
        self.evidence.setdefault(name, []).append(evidence)
        if not evidence.get('accepted') or evidence.get('box') is None:
            return None
        return tuple(edge * 2 for edge in evidence['box'])

    def bubble(self, frame):
        if self.bubble_frame is not frame or self.evidence_frame is not frame:
            self.bubble_frame = frame
            self.bubble_result = self.detect_bubble(frame)
        return self.bubble_result

    def detect_bubble(self, frame):
        anchors = self.home_layout(frame)
        if anchors is None:
            return None, None
        navigation, friends = anchors
        height, width = frame.shape[:2]
        if navigation is not None:
            left, top, right, bottom = navigation
            span = right-left
            region = ((left+right)//2, max(0, top-span//3),
                      min(width, friends[2]+span//3), min(height, bottom+5*span//2))
            sx, sy = span/220, (bottom-top)/56
        else:
            sx, sy = (friends[2]-friends[0])/94, (friends[3]-friends[1])/140
            # The backup anchors confirm the page but have less predictive power
            # for the bubble's position. Expand the search without lowering scores.
            region = (width//2, height//4, width, height//2)
        # Gate 9D：先用缓存尺度快查两种气泡（每项仅 3 档）。任一命中后，
        # 另一项只按同一尺度复核冲突（不再做 89 档全量扫描），把热路径从 ~1.6s 压到毫秒级；
        # 若另一项在快查中出现 ambiguous（可能在其他尺度存在），才回退全量确认冲突。
        # Gate 9D：气泡快查。先用缓存尺度（或调用方推导的 sx/sy）快查，命中一个后，
        # 另一个气泡只按同一物理尺度的少量变体复核冲突（两张徽章在屏幕上同尺寸），
        # 不再做 89 档全量扫描；若快查结果 ambiguous（不确定是否同时存在）才回退全量。
        # 先查已有缓存尺度的那一项（热路径通常已有 timer/ready 缓存），命中后另一项只做
        # 9 档同尺寸冲突复核；冷启动才走 89 档全量，并把命中尺度写入持久化缓存。
        has_ready = self._scale_cache.get(self._scale_key('ready')) is not None
        has_timer = self._scale_cache.get(self._scale_key('timer')) is not None
        first, second = ('timer', 'ready') if (has_timer and not has_ready) else ('ready', 'timer')
        thresholds = {'ready': .88, 'timer': .87}
        ready = timer = None
        hit = self._find_bubble_fast(frame, first, region, thresholds[first], sx, sy)
        if first == 'ready':
            ready = hit
        else:
            timer = hit
        if hit is not None:
            other = self._conflict_bubble(frame, second, region, thresholds[second], hit, sx, sy)
            if second == 'ready':
                ready = other
            else:
                timer = other
        else:
            other = self._find_bubble_fast(frame, second, region, thresholds[second], sx, sy)
            if second == 'ready':
                ready = other
            else:
                timer = other
        if ready and timer:
            for name in ('ready', 'timer'):
                self.evidence[name][-1].update(accepted=False, conflict=True)
            return None, None
        if any(self.evidence[name][-1]['ambiguous'] for name in ('ready', 'timer')):
            return None, None
        if ready is None and timer is None:
            return None, None
        outline = self.bubble_outline(frame, ready or timer, ready is not None)
        if outline is None:
            return None, None
        if timer:
            crop = self.timer_crop(frame, timer)
            x1, y1, x2, y2 = self.evidence['timer_digits'][-1]['box']
            l, t, r, b = outline
            if not (l <= x1 < x2 <= r and t <= y1 < y2 <= b):
                self.evidence['timer_digits'][-1]['accepted'] = False
                return None, None
            return 'timer', crop
        l, t, r, b = outline
        point = ((l+r)//2, (t+b)//2)
        x, y = point
        self.evidence['ready_touch'] = [dict(box=(x-5, y-5, x+5, y+5), accepted=True)]
        return 'ready', point

    def bubble_outline(self, frame, marker, ready):
        left, top, right, bottom = marker
        base_h, base_w = self.templates['ready' if ready else 'timer'].shape[:2]
        sx, sy = (right-left)/base_w, (bottom-top)/base_h
        x = left-round((245 if ready else 34)*sx)
        y = top+round((22 if ready else -19)*sy)
        w, h = round(280*sx), round(147*sy)
        expected = (x, y, x+w, y+h)
        dx, dy = round(21*sx), round(17*sy)
        x1, y1, x2, y2 = x-dx-3, y-dy-3, x+w+dx+4, y+h+dy+4
        evidence = dict(box=expected, accepted=False)
        self.evidence['bubble_outline'] = [evidence]
        if x1 < 0 or y1 < 0 or x2 > frame.shape[1] or y2 > frame.shape[0]:
            return None
        gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_RGB2GRAY)

        def edge(start, stop, position, radius, strip):
            # A frosted bubble has a continuous bright transition along its
            # straight edges. Ignore the rounded corners, badge and bottom tail.
            candidates = []
            for pos in range(position-radius, position+radius+1):
                band = strip[pos-2:pos+3, start:stop]
                change = band.max(axis=0) - band.min(axis=0)
                coverage = float(np.mean(change >= 14))
                candidates.append((coverage, float(np.median(change)), pos))
            coverage, contrast, pos = max(candidates)
            return pos, coverage, contrast

        u, v = x-x1, y-y1
        lo, lc, lm = edge(v+h//4, v+3*h//4, u, dx, gray.T)
        hi, rc, rm = edge(v+h//3, v+3*h//4, u+w, dx, gray.T)
        top, tc, tm = edge(u+w//5, u+3*w//4, v, dy, gray)
        bot, bc, bm = edge(u+w//6, u+2*w//5, v+h, dy, gray)
        box = lo+x1, top+y1, hi+x1, bot+y1
        evidence.update(box=box, edge_coverage=[lc, rc, tc, bc], edge_contrast=[lm, rm, tm, bm])
        if (min(lc, rc, tc, bc) < .72 or min(lm, rm, tm, bm) < 22
                or not (.88*w <= hi-lo <= 1.12*w and .86*h <= bot-top <= 1.12*h)):
            return None
        evidence['accepted'] = True
        return box

    def timer_crop(self, frame, timer):
        left, top, right, bottom = timer
        height, width = self.templates['timer'].shape[:2]
        sx, sy = (right-left)/width, (bottom-top)/height
        crop = (left+round(12*sx), bottom, right-round(14*sx), min(frame.shape[0], bottom+round(63*sy)))
        self.evidence['timer_digits'] = [dict(box=crop, accepted=True)]
        x1, y1, x2, y2 = crop
        return frame[y1:y2, x1:x2]

    @staticmethod
    def _scale_variants(sx, sy):
        """同尺寸徽章的少量尺度变体（原尺度 ±4%/±8%），远少于 89 档全量。"""
        values = set()
        for fx in (.96, 1.0, 1.04):
            for fy in (.96, 1.0, 1.04):
                x = round(float(sx) * fx, 3)
                y = round(float(sy) * fy, 3)
                if .70 <= x <= 1.45 and .70 <= y <= 1.45 and .82 <= x / y <= 1.22:
                    values.add((x, y))
        return tuple(sorted(values))

    def _find_bubble_fast(self, frame, name, region, threshold, sx, sy):
        """气泡快查：缓存命中时只试 3 档；未命中且无缓存才全量（冷启动兜底）。"""
        key = self._scale_key(name)
        cached = self._scale_cache.get(key)
        if cached is not None:
            if isinstance(cached, tuple):
                scales = (cached,) + tuple(
                    (round(cached[0] * f, 3), round(cached[1] * f, 3))
                    for f in (.96, 1.04) if .70 <= cached[0] * f <= 1.45 and .70 <= cached[1] * f <= 1.45)
            else:
                scales = tuple((round(float(cached) * f, 3), round(float(cached) * f, 3))
                               for f in (.96, 1.0, 1.04) if .70 <= float(cached) * f <= 1.45)
            hit = self.match(frame, name, region, threshold, scales, ambiguity_margin=1.)
            if hit is not None:
                return hit
            if self.evidence.get(name) and self.evidence[name][-1].get('ambiguous'):
                return self.find_bubble(frame, name, region, threshold, sx, sy)
            return None
        return self.find_bubble(frame, name, region, threshold, sx, sy)

    def _conflict_bubble(self, frame, name, region, threshold, marker, sx, sy):
        """已知另一气泡命中：仅按同尺寸徽章的少量尺度变体复核是否同时出现（冲突）。"""
        other = self.templates['timer' if name == 'ready' else 'ready']
        bx = (marker[2] - marker[0]) / max(1, other.shape[1])
        by = (marker[3] - marker[1]) / max(1, other.shape[0])
        base_x = bx if .70 <= bx <= 1.45 else sx
        base_y = by if .70 <= by <= 1.45 else sy
        scales = self._scale_variants(base_x, base_y)
        hit = self.match(frame, name, region, threshold, scales, ambiguity_margin=1.)
        if hit is None and self.evidence.get(name) and self.evidence[name][-1].get('ambiguous'):
            return self.find_bubble(frame, name, region, threshold, sx, sy)
        return hit

    def find_bubble(self, frame, name, region, threshold, sx, sy):
        widths = (.84, .90, .94, .96, .98, 1., 1.02, 1.04, 1.08, 1.14, 1.22,
                  round(sx, 2), round(sx*.96, 2), round(sx*1.04, 2))
        heights = (.88, .94, .98, 1., 1.02, 1.06, 1.14, round(sy*.96, 2), round(sy, 2), round(sy*1.04, 2))
        scales = dict.fromkeys((x, y) for x in widths for y in heights
                               if .70 <= x <= 1.45 and .70 <= y <= 1.45 and .82 <= x/y <= 1.22)
        return self.match(frame, name, region, threshold, scales, ambiguity_margin=1.)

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
            elif item.get('conflict'):
                label += ' 两种状态冲突' if font else ' conflicting states'
            elif not item['accepted']:
                label += ' 未通过' if font else ' rejected'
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
        self.vision = OrderVision(assets, icons=icons_api.IconLibrary(runner.data, runner.device),
                                  cache_path=Path(runner.data) / 'order_scale_cache.json')
        self.publish = publish
        self.scroll_speed = scroll_speed
        key = hashlib.sha256(str(runner.device.device).encode()).hexdigest()[:24]
        self.cache = runner.data / f'garden_orders_{key}.json'
        self.count = None
        self.due = 0.
        # Gate 9D：多订单各自到期时间戳（monotonic，升序去重，自动剔除过期）
        self.order_deadlines: list[float] = []
        self.uncertain_submission = False
        self.last_image = None
        self.last_frame = None
        self.scroll_failure = None
        self.load_count()

    def load_count(self):
        try:
            state = json.loads(self.cache.read_text(encoding='utf-8'))
            ready, refreshing = state['ready'], state['refreshing']
            if (type(ready) is int and type(refreshing) is int
                    and min(ready, refreshing) >= 0 and 1 <= ready+refreshing <= MAX_DEVICE_BATCH):
                self.uncertain_submission = state.get('pending') is True
                self.count = OrderCount(ready, refreshing)
        except (OSError, TypeError, ValueError, KeyError):
            pass
        self.status()

    def deadlines(self) -> list[float]:
        """当前仍有效的订单到期时间戳列表（monotonic 升序，去重，自动剔除过期）。"""
        now = time.monotonic()
        return sorted({float(item) for item in self.order_deadlines if item > now})

    def next_deadline_in(self):
        """距最近一条刷新中订单到期的秒数；没有有效订单返回 None。"""
        items = self.deadlines()
        if not items:
            return None
        return items[0] - time.monotonic()

    def _set_deadlines(self, values):
        now = time.monotonic()
        cleaned = sorted({float(value) for value in values if value and value > now})
        self.order_deadlines = cleaned
        if cleaned:
            self.due = cleaned[0]

    def _merge_deadline(self, value):
        now = time.monotonic()
        items = {float(item) for item in self.order_deadlines if item > now}
        if value and value > now:
            items.add(float(value))
        self.order_deadlines = sorted(items)

    def status(self, detail=''):
        count = self.count
        label = (f'订单总数 {count.total} · 最近清点时可提交 {count.ready}、刷新中 {count.refreshing}'
                 if count else '订单数量尚未清点')
        self.publish(f'{label} · {detail}' if detail else label)

    def save(self, count, pending=False):
        temp = self.cache.with_suffix('.tmp')
        temp.write_text(json.dumps({'day': date.today().isoformat(), 'ready': count.ready,
                                    'refreshing': count.refreshing, 'pending': pending}), encoding='utf-8')
        temp.replace(self.cache)
        self.count = count
        self.uncertain_submission = pending

    @staticmethod
    def center(box):
        return (box[0]+box[2])//2, (box[1]+box[3])//2

    def tap(self, pos):
        self.runner.click(pos, reference=REFERENCE_SIZE)

    # ---------------------------------------------------------------- Gate 19C：订单 UI 缺失自愈
    def _heal_control(self, name):
        helper = getattr(self.runner, 'heal_ui_control', None)
        image = self.last_image
        if image is None or not callable(helper):
            return None
        try:
            return helper(image, 'order_ui', name)
        except Exception:  # noqa: BLE001 - 自愈异常不影响原有报错路径
            return None

    def _confirm_control(self, name):
        confirmer = getattr(self.runner, 'confirm_ui_heal', None)
        if not callable(confirmer):
            return None
        try:
            return confirmer('order_ui', name)
        except Exception:  # noqa: BLE001
            return None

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
            width, height = image.size
            self.runner.log(f'花园订单诊断截图：{path}（{width}×{height}）；原因：{reason}')
            prune_diagnostics(self.runner.data)
            frame = failure['frame'] if failure else self.last_frame
            if frame is None:
                frame = self.vision.frame(image)
            details = failure['matches'] if failure else self.vision.recognition_details(frame)
            report = dict(reason=str(reason), original_size=image.size,
                          reference_size=REFERENCE_SIZE, matches=details)
            if failure:
                before_path = path.with_name(path.stem + '_before.jpg')
                failure['before'].convert('RGB').save(before_path, 'JPEG', quality=75)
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
                self._confirm_control('panel')
                return frame
            if attempt < 2:
                self.runner.wait(.2)
        self._heal_control('panel')
        raise OrderPanelBlocked('打开花园订单后无法确认面板，请检查手机画面。')

    def close_panel(self, frame):
        close = self.vision.close(frame)
        if not self.vision.panel(frame) or close is None:
            if self.vision.panel(frame):
                self._heal_control('close')
            raise OrderPanelBlocked('未能确认订单面板的关闭按钮。')
        self.tap(self.center(close))
        for attempt in range(3):
            frame, started = self.capture()
            if self.vision.panel(frame):
                reason = '点击关闭后仍识别到订单面板'
            elif self.vision.last_title is not None:
                reason = '点击关闭后仍识别到订单标题，面板可能被遮挡'
            elif self.vision.home_layout(frame):
                self._confirm_control('close')
                return frame, started
            else:
                reason = '点击关闭后未识别到订单面板，自己的花园尚未确认'
            if attempt < 2:
                self.runner.wait(.2)
        raise OrderPanelBlocked(f'{reason}。请在手机上关闭弹窗并返回自己的花园，再重试。')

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

    # Gate 9D：刷新中订单倒计时数字框相对行中心的偏移（参考坐标系，来自实测面板：
    # 行中心 y=856 时数字框 y∈[176,221]，即相对中心 -53 ~ -8）
    ROW_TIMER_BOX = (369, -53, 592, -8)

    def read_row_timer(self, frame, center):
        """读取一条「订单刷新中」行的倒计时秒数；读不清返回 None（不阻塞清点）。"""
        layout = self.vision.panel_layout(frame)
        if layout is None:
            return None
        left = PANEL_LIST[0] + self.ROW_TIMER_BOX[0]
        top = center + self.ROW_TIMER_BOX[1]
        right = PANEL_LIST[0] + self.ROW_TIMER_BOX[2]
        bottom = center + self.ROW_TIMER_BOX[3]
        x1, y1 = layout.point(left, top)
        x2, y2 = layout.point(right, bottom)
        height, width = frame.shape[:2]
        x1, x2 = max(0, min(width, x1)), max(0, min(width, x2))
        y1, y2 = max(0, min(height, y1)), max(0, min(height, y2))
        if x2 - x1 < 20 or y2 - y1 < 10:
            return None
        try:
            return self.read_timer(frame[y1:y2, x1:x2])
        except (FarmStopped, OSError, ValueError, RuntimeError):
            return None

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
        deadlines = []
        for _ in range(64):
            started = time.monotonic()
            for y, kind in self.vision.rows(frame):
                position = distance + y
                same_row = next((prior for prior in positions if abs(prior-position) <= 75), None)
                if same_row is None:
                    positions[position] = kind
                    if kind == 'refreshing':
                        remaining = self.read_row_timer(frame, y)
                        if remaining is not None:
                            deadlines.append(started + remaining)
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
        self._scan_deadlines = deadlines
        return OrderCount(ready, len(rows)-ready), frame

    def recount(self, frame=None, *, pending=False):
        self.scroll_failure = None
        if frame is None:
            frame, _ = self.capture()
        if not self.vision.panel(frame):
            if self.vision.last_title is not None:
                raise OrderPanelBlocked('已识别花园订单标题，暂未确认关闭按钮和列表区域。')
            entry = self.vision.entry(frame)
            if entry is None:
                self._heal_control('entry')
                raise OrderEntryUnavailable('未确认花园订单入口。请在手机上打开订单面板、关闭其他弹窗，再点「手动清点订单」。')
            self._confirm_control('entry')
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
        deadlines = list(getattr(self, '_scan_deadlines', []) or [])
        self._scan_deadlines = []
        self._set_deadlines(deadlines)
        if self.order_deadlines:
            first = self.order_deadlines[0]
            clock = datetime.fromtimestamp(time.time() + max(0.0, first - time.monotonic())).strftime('%H:%M:%S')
            self.runner.log(f'订单倒计时：{len(self.order_deadlines)} 条刷新中订单，最近到期约 {clock}。')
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
        self._timer_telemetry(bool(match))
        if not match:
            raise OrderViewUnavailable(f'花园订单倒计时未能读清（OCR：{text.strip()[:40]!r}）。')
        h, m, s = map(int, match.groups())
        return h*3600 + m*60 + s

    def _timer_telemetry(self, hit):
        """Gate 18B：订单倒计时 OCR 命中/失配遥测（供样本字典展示真实命中率，失败忽略）。"""
        try:
            from ..services import sample_registry

            device = getattr(self.runner, 'device', None)
            sample_registry.telemetry(
                'order_ui', 'timer', hit=bool(hit),
                user_id=int(getattr(self.runner, 'owner_user_id', 0) or 0) or None,
                device_fp=str(getattr(device, 'verified_fingerprint', '') or ''))
        except Exception:  # noqa: BLE001 - 遥测失败不影响订单识别
            pass

    def read_bubble(self, frame):
        return self.vision.bubble(frame)

    def set_timer(self, started, crop):
        ocr_start = time.perf_counter()
        remaining = self.read_timer(crop)
        ocr_ms = round((time.perf_counter() - ocr_start)*1000)
        expires = started + remaining
        now = time.monotonic()
        # An expiring timer can still be part of the transition after a batch.
        self.due = max(now + TIMER_SETTLE_SECONDS, expires)
        self._merge_deadline(self.due)
        self.due = self.deadlines()[0] if self.deadlines() else self.due
        wall_now = time.time()
        deadline = datetime.fromtimestamp(wall_now + (self.due - now))
        scheduled = deadline.strftime('%H:%M:%S')
        self.status(f'下次检查 {scheduled}')
        if deadline.date() != datetime.fromtimestamp(wall_now).date():
            scheduled = deadline.strftime('%Y-%m-%d %H:%M:%S')
        self.runner.log(f'花园订单倒计时读数 {remaining} 秒，下次检查 {scheduled}。')
        self.runner.log(f'订单倒计时 OCR：{ocr_ms} 毫秒（含数字预处理）。')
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
        if not self.vision.home_layout(frame):
            raise OrderPanelBlocked('订单连点后无法确认已回到花园。')
        raise FarmStopped('复查后仍未识别到订单绿勾或倒计时。')

    def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
        tick = time.perf_counter()
        self.last_image = image
        self.last_frame = None
        self.scroll_failure = None
        if image is None:
            frame, started = self.capture()
        else:
            self.sync_positions()
            frame = self.last_frame = self.vision.frame(image)
            started = time.monotonic() if started is None else started
        counted = manual or self.count is None
        prepared = time.perf_counter()
        source = '新截图' if image is None else '沿用传入截图'
        def log_stages(guarded):
            self.runner.log(f'订单识别耗时：{source}及归一化 {round((prepared-tick)*1000)} 毫秒，'
                            f'{"清点/入口检查" if counted else "订单面板检查"} {round((guarded-prepared)*1000)} 毫秒，'
                            f'主页与气泡识别 {round((time.perf_counter()-guarded)*1000)} 毫秒。')
        if counted:
            try:
                frame, started = self.recount(frame, pending=self.uncertain_submission)
            except OrderEntryUnavailable:
                if manual:
                    raise
                guarded = time.perf_counter()
                state, position = self.read_bubble(frame)
                log_stages(guarded)
                if state != 'timer':
                    raise
                return self.set_timer(started, position)
        elif self.vision.panel(frame):
            frame, started = self.close_panel(frame)
        elif self.vision.last_title is not None:
            raise OrderPanelBlocked('已识别花园订单标题，暂未确认关闭按钮和列表区域。')
        if manual and not can_submit():
            return
        guarded = time.perf_counter()
        state, position = self.read_bubble(frame)
        log_stages(guarded)
        if state == 'ready' and self.uncertain_submission and not counted and can_submit():
            self.runner.log('上次订单点击结果待确认，重新清点当前可提交订单。')
            frame, started = self.recount(frame, pending=True)
            counted = True
            state, position = self.read_bubble(frame)
        if state == 'timer':
            return self.set_timer(started, position)
        if state != 'ready':
            if not self.vision.home_layout(frame):
                raise OrderViewUnavailable('未确认自己的花园。请回到自己的花园并关闭遮挡。')
            self._heal_control('ready')
            raise OrderViewUnavailable('未能确认花园订单气泡。请关闭遮挡，或打开订单面板手动清点。')
        self._confirm_control('ready')
        self.due = time.monotonic()
        self.order_deadlines = [item for item in self.order_deadlines if item > self.due]
        if manual or not can_submit():
            return
        budget = self.count.ready if counted else self.count.total
        if not budget:
            raise FarmStopped('订单列表暂无可提交项，等待气泡与列表同步。')
        source = '刚清点的可提交数' if counted else '已记录的订单总数'
        interval = ORDER_CLICK_INTERVAL_MS
        if isinstance(self.runner, FarmRunner):
            interval = self.runner.live_setting('order_interval_ms', interval)
        if type(interval) is not int or not 50 <= interval <= 3000:
            interval = ORDER_CLICK_INTERVAL_MS
        self.runner.log(f'已识别订单绿勾，点击坐标 {position}，按{source}发送 {budget} 次触摸，间隔 {interval} 毫秒。')
        self.save(self.count, pending=True)
        try:
            self.runner.click_batch_on_device(position, budget, interval_ms=interval,
                                              reference=REFERENCE_SIZE)
        except Exception as exc:
            raise OrderPanelBlocked(f'订单连点结果未确认：{exc}') from exc
        state, position, started = self.verify_submission()
        if state != 'timer':
            self._heal_control('submit')
            raise FarmStopped('订单连点后未确认进入刷新，复查仍有绿勾，下次先核对可提交数量。')
        self._confirm_control('submit')
        return self.set_timer(started, position)
