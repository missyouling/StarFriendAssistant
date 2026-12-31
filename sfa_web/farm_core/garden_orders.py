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
# Gate 21B：多槽位订单弹窗数字孪生
PENDING_CROP_BACKOFF_SECONDS = 900   # 背包作物不足无法提交 → 等待作物退避 15 分钟
ORDER_UNKNOWN_RETRY_SECONDS = 60     # 槽位状态未识别/待同步 → 60 秒后补扫
# Gate 22A-fix4：已确认面板内个别槽位倒计时 OCR 未读清 → 保守 10 分钟复查（绝不视为不在前台）
SLOT_UNREADABLE_RETRY_SECONDS = 600
MANUAL_READY_DEFER_SECONDS = 10      # 手动清点不提交时，可提交槽位延后 10 秒再自动提交
SLOT_OCR_PSM = '7'
SLOT_OCR_WHITELIST = '0123456789:'
SLOT_TIMER_WIDTH_RANGE = (120, 320)
SLOT_TIMER_HEIGHT_RANGE = (26, 80)
# Gate 21M：顶格循环排空 / 缺货跳过 / 列表补位稳定等待 / 提交花种数量识别与库存脏信号
ORDER_SUBMIT_SAFETY_CAP = 10
ORDER_SUBMIT_SETTLE_SECONDS = 1.5
ORDER_DEDUCT_THRESHOLD = 0.80
ORDER_TIME_JUMP_DIRTY_SECONDS = 180
ORDER_ROW_ICON_SCALES = (0.55, 0.70, 0.85, 1.0, 1.15)


MATCH_LABELS = {
    'entry': '订单入口文字', 'entry_alt': '订单入口文字（另一角度）',
    'timer': '订单倒计时', 'ready': '订单绿勾', 'bubble_outline': '订单气泡边框',
    'ready_touch': '订单提交位置', 'timer_digits': '倒计时数字区域',
    'panel': '订单面板标题', 'close': '关闭按钮', 'refreshing': '订单刷新中', 'submit': '提交按钮',
    'go_space': '前往星空', 'friends_button': '好友按钮', 'backpack': '背包按钮',
    'return_home': '好友花园回家按钮', 'return_home_v2': '好友花园回家按钮',
}


def unlocked_order_slot_count(unlocked_crop_count: int) -> int:
    """Gate 21B：按已解锁作物数计算应扫描的花园订单槽位数（纯函数转发）。"""
    from ..services import digital_twin

    return digital_twin.unlocked_order_slot_count(unlocked_crop_count)


def merged_wake_at(due_timestamps, *, now=None,
                   merge_window=None, pad=None) -> int | None:
    """Gate 21B：同批到期合并唤醒纯函数转发。"""
    from ..services import digital_twin

    options = {}
    if merge_window is not None:
        options['merge_window'] = merge_window
    if pad is not None:
        options['pad'] = pad
    return digital_twin.merged_wake_at(list(due_timestamps), now=now, **options)


def parse_order_timer(text) -> tuple[int, int, int] | None:
    """解析 HH:MM:SS；分钟/秒严格 00~59，小时 0~99。"""
    match = re.fullmatch(r'\s*(\d{1,2}):([0-5]\d):([0-5]\d)\s*', str(text or ''))
    if not match:
        return None
    hours, minutes, seconds = (int(item) for item in match.groups())
    if hours > 99:
        return None
    return hours, minutes, seconds


def parse_required_quantities(text) -> list[int]:
    """Gate 21M：解析订单行 OCR 中的所需数量。

    优先识别 `库存/需求`（如 `7549/9` → 9），其次 `x9` / `×9` / `需要9`；
    最后回退到行内数字序列（交由配对阶段按置信度判定）。
    """
    raw = str(text or "").replace("，", ",").strip()
    if not raw:
        return []
    # 保留空格分隔多个 `库存/需求` 对（如 `7549/9 3656/2`），避免分母跨空格贪婪吞并
    pairs = re.findall(r"(\d[\d,]*)\s*/\s*(\d[\d,]*)", raw)
    if pairs:
        out: list[int] = []
        for _have, need in pairs:
            try:
                value = int(need.replace(",", ""))
            except ValueError:
                continue
            if 0 < value <= 100000:
                out.append(value)
        if out:
            return out
    compact = raw.replace(" ", "").replace("\u3000", "")
    crossed = re.findall(r"[xX×*]\s*(\d[\d,]*)", compact)
    if crossed:
        return [int(item.replace(",", "")) for item in crossed
                if 0 < int(item.replace(",", "")) <= 100000]
    needed = re.findall(r"需要\s*(\d[\d,]*)", compact)
    if needed:
        return [int(item.replace(",", "")) for item in needed
                if 0 < int(item.replace(",", "")) <= 100000]
    tokens = re.findall(r"\d[\d,]*", compact)
    out = []
    for token in tokens:
        try:
            value = int(token.replace(",", ""))
        except ValueError:
            continue
        if 0 < value <= 100000:
            out.append(value)
    return out


def pair_order_requirements(crop_codes: list[str], quantities: list[int]) -> list[dict]:
    """把按位置排序的花种与 OCR 数量配对；数量与花种数不匹配时返回空（低置信）。"""
    codes = [str(code or "").strip().upper() for code in crop_codes if str(code or "").strip()]
    if not codes or not quantities:
        return []
    if len(codes) != len(quantities):
        return []
    paired: list[dict] = []
    for code, qty in zip(codes, quantities, strict=True):
        try:
            amount = int(qty)
        except (TypeError, ValueError):
            return []
        if amount <= 0 or amount > 100000:
            return []
        paired.append({"crop_code": code, "qty": amount})
    return paired


def timer_digit_mask(crop):
    """Gate 21B：蓝底亮青字倒计时专用掩膜。

    真机实测：雪景/订单弹窗蓝底上倒计时数字 RGB≈(68,244,254)，胶囊底≈(89,132,187)，
    面板底≈(110,147,190)。旧阈值 (g>140 & b>150 & b-r>72) 会把整块蓝底一起纳入；
    收紧为 g≥190 & b≥200 & g-r≥60 & b-r≥70 后 5 槽/6 槽数字全部干净分离。
    """
    array = np.asarray(crop)
    if array.ndim != 3 or array.shape[2] < 3:
        return np.zeros(array.shape[:2], dtype=bool)
    red, green, blue = (array[..., index].astype(np.int16) for index in range(3))
    return (green >= 190) & (blue >= 200) & (green - red >= 60) & (blue - red >= 70)


def prepare_slot_timer_image(crop):
    """把倒计时裁片转为「白底黑字 + 3 倍放大 + 24px 白边」OCR 输入，返回 (PIL 图, 掩膜)。"""
    mask = timer_digit_mask(crop)
    digits = np.where(mask, 0, 255).astype(np.uint8)
    image = Image.fromarray(digits, mode='L')
    image = ImageOps.expand(
        image.resize((image.width * 3, image.height * 3), Image.Resampling.BICUBIC),
        border=24, fill=255)
    return image, mask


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
        # Gate 21M：作物图标模板（用于订单行所需花种识别）
        self.crop_templates = {}
        crop_dir = assets.parent / 'crops'
        if crop_dir.is_dir():
            for icon_path in sorted(crop_dir.glob('C*.png')):
                code = icon_path.stem.upper()
                try:
                    with Image.open(icon_path) as source:
                        self.crop_templates[code] = np.asarray(source.convert('RGB'))
                except OSError:
                    continue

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

    # ---------------------------------------------------------------- Gate 21B：多槽位弹窗识别
    def timer_digit_lines(self, frame):
        """在订单弹窗内定位蓝底亮青字 HH:MM:SS 倒计时行（与卡片主题/模板无关）。

        真机 15:07 / 15:33 实测：亮青数字掩膜按行投影得到 37~46px 高的连续行区间，
        再取每行掩膜列范围（x≈516~742）作为精确倒计时框；无需 refreshing.png 模板。
        """
        try:
            mask = timer_digit_mask(frame)
        except Exception:  # noqa: BLE001 - 非法帧按无倒计时处理
            return []
        height, width = mask.shape[:2]
        x1, x2 = max(0, int(width * .35)), min(width, int(width * .68))
        y1, y2 = max(0, int(height * .15)), min(height, int(height * .88))
        sub = mask[y1:y2, x1:x2]
        if sub.size == 0:
            return []
        active = sub.sum(axis=1) >= 6
        lines = []
        start = None
        for offset, flag in enumerate(active):
            if flag and start is None:
                start = offset
            elif not flag and start is not None:
                length = offset - start
                if SLOT_TIMER_HEIGHT_RANGE[0] <= length <= SLOT_TIMER_HEIGHT_RANGE[1]:
                    cols = np.nonzero(sub[start:offset].sum(axis=0) >= 2)[0]
                    if cols.size:
                        left = int(cols.min()) + x1
                        right = int(cols.max()) + 1 + x1
                        if SLOT_TIMER_WIDTH_RANGE[0] <= right - left <= SLOT_TIMER_WIDTH_RANGE[1]:
                            top, bottom = start + y1, offset + y1
                            lines.append(dict(box=(left, top, right, bottom),
                                              y=(top + bottom) // 2))
                start = None
        return lines

    def _order_row_band(self, frame, row_y):
        height, width = frame.shape[:2]
        top = max(0, int(round(float(row_y) - ROW_HEIGHT * 0.44)))
        bottom = min(height, int(round(float(row_y) + ROW_HEIGHT * 0.44)))
        left = max(0, PANEL_LIST[0] - 12)
        right = min(width, 688)
        if right <= left or bottom <= top:
            return None, (0, 0, 0, 0)
        return frame[top:bottom, left:right], (left, top, right, bottom)

    def match_row_crop_icons(self, frame, row_y):
        """Gate 21M：在订单行左侧区域匹配作物图标，按 x 从左到右返回高置信候选。"""
        band, _box = self._order_row_band(frame, row_y)
        if band is None or not getattr(self, 'crop_templates', None):
            return []
        band_h, band_w = band.shape[:2]
        best: dict[str, dict] = {}
        for code, template in self.crop_templates.items():
            base_h, base_w = template.shape[:2]
            for scale in ORDER_ROW_ICON_SCALES:
                tw = max(4, round(base_w * scale))
                th = max(4, round(base_h * scale))
                if tw > band_w or th > band_h:
                    continue
                resized = template if (tw, th) == (base_w, base_h) else cv2.resize(
                    template, (tw, th),
                    interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
                try:
                    scores = cv2.matchTemplate(band, resized, cv2.TM_CCOEFF_NORMED)
                except cv2.error:
                    continue
                _min_v, score, _min_l, loc = cv2.minMaxLoc(scores)
                if score < ORDER_DEDUCT_THRESHOLD:
                    continue
                candidate = {'crop_code': code, 'score': float(score),
                             'x': int(loc[0]) + tw / 2.0,
                             'y': int(loc[1]) + th / 2.0, 'box': (tw, th)}
                previous = best.get(code)
                if previous is None or candidate['score'] > previous['score']:
                    best[code] = candidate
        found = sorted(best.values(), key=lambda item: item['x'])
        deduped: list[dict] = []
        for item in found:
            if any(abs(item['x'] - kept['x']) <= max(28, item['box'][0] * 0.4)
                   for kept in deduped):
                if item['score'] > deduped[0]['score']:
                    deduped[0] = item
                continue
            deduped.append(item)
        return deduped[:3]

    def submit_buttons(self, frame):
        """在订单弹窗列表区内定位「提交订单」按钮（可提交槽位），返回框与中心。"""
        layout = self.panel_layout(frame)
        if layout is None:
            return []
        try:
            view = self.list_view(frame)
        except Exception:  # noqa: BLE001 - 面板不可用按未命中
            return []
        template = self.templates['submit']
        view_h, view_w = view.shape[:2]
        if view_h < template.shape[0] or view_w < template.shape[1]:
            return []
        offset = PANEL_LIST[0]
        x_start = max(0, min(view_w, 688 - offset))
        x_end = max(x_start, min(view_w, 1100 - offset))
        patch = view[:, x_start:x_end]
        if patch.shape[0] < template.shape[0] or patch.shape[1] < template.shape[1]:
            return []
        scores = cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)
        left_abs, top_abs = layout.point(*PANEL_LIST[:2])
        right_abs, bottom_abs = layout.point(*PANEL_LIST[2:])
        scale_x = (right_abs - left_abs) / max(1, view_w)
        scale_y = (bottom_abs - top_abs) / max(1, view_h)
        found = []
        while scores.size:
            _, score, _, (px, py) = cv2.minMaxLoc(scores)
            if score < .87:
                break
            vx = x_start + px
            vy = py
            box = (left_abs + vx * scale_x, top_abs + vy * scale_y,
                   left_abs + (vx + template.shape[1]) * scale_x,
                   top_abs + (vy + template.shape[0]) * scale_y)
            found.append(dict(box=box, score=float(score),
                              center=((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)))
            scores[max(0, py - ROW_HEIGHT // 3):py + ROW_HEIGHT // 3 + 1] = -1
        return found

    def garden_entry(self, frame):
        """Gate 21B：不依赖主界面订单小气泡的跨主题「花园订单」入口定位。

        先以 home_layout 确认当前是自己的花园（绿草/雪景均走既有跨主题兜底），
        再在主界面中部区域做「花园订单」白字墨迹字形匹配（entry / entry_alt 双模板）。
        与旧 entry() 使用同源字形模板和 .69 阈值，但不再读取或依赖订单气泡。
        """
        if self.home_layout(frame) is None:
            return None
        if self.evidence_frame is not frame:
            self.evidence_frame = frame
            self.evidence = {}
            self.half_frame = None
        height, width = frame.shape[:2]
        x1, y1 = width // 4, int(height * .30)
        x2, y2 = width * 9 // 10, int(height * .62)
        if x2 <= x1 or y2 <= y1:
            return None
        ink = self.entry_ink(frame[y1:y2, x1:x2])
        candidates = []
        ambiguous = False
        for name, glyph in self.entry_glyphs.items():
            evidence = {}
            hit = locate_template(ink, glyph, (0, 0, x2 - x1, y2 - y1), .69, ORDER_SCALES,
                                  evidence=evidence, ambiguity_margin=1.)
            evidence['roi'] = (x1, y1, x2, y2)
            if evidence.get('box') is not None:
                left, top, right, bottom = evidence['box']
                evidence['box'] = (left + x1, top + y1, right + x1, bottom + y1)
            self.evidence[name] = [evidence]
            ambiguous |= bool(evidence.get('ambiguous'))
            if hit:
                candidates.append((hit[0], evidence['box']))
        if not candidates:
            return None
        if len(candidates) == 2:
            (_, first), (_, second) = candidates
            overlap = (max(0, min(first[2], second[2]) - max(first[0], second[0]))
                       * max(0, min(first[3], second[3]) - max(first[1], second[1])))
            small_area = min((item[2] - item[0]) * (item[3] - item[1]) for _, item in candidates)
            ambiguous |= overlap < .5 * small_area
        if ambiguous:
            for name in self.entry_glyphs:
                self.evidence[name][-1].update(accepted=False, ambiguous=True)
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        if len(candidates) == 1 and candidates[0][0] < .80:
            return None
        return candidates[0][1]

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
        # Gate 21B：多槽位数字孪生唤醒时间（wall epoch）与本轮提交计数
        self._twin_wake_wall = None
        self.last_submitted = 0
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
        """距最近一条订单到期的秒数；Gate 21B 优先使用多槽位台账合并唤醒时间。"""
        twin_wake = getattr(self, '_twin_wake_wall', None)
        if twin_wake is not None:
            return max(0.0, float(twin_wake) - time.time())
        items = self.deadlines()
        if not items:
            return None
        return items[0] - time.monotonic()

    def _set_deadlines(self, values):
        self._twin_wake_wall = None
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
        from ..services import ocr_engine

        detail = ocr_engine.read_numeric(
            self.runner.device, image, 'garden_order_timer', psm='7',
            whitelist='0123456789:', min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE,
            single_line=True)
        text = str(detail.get('text') or '')
        match = (re.fullmatch(r'\s*(\d{1,2}):([0-5]\d):([0-5]\d)\s*', text)
                 if detail.get('accepted') else None)
        self._timer_telemetry(bool(match))
        if not match:
            suffix = ''
            if detail.get('reason') == 'low_confidence':
                suffix = f"，置信度 {float(detail.get('confidence') or 0.0):.2f} 低于 0.85 未采信"
            raise OrderViewUnavailable(
                f'花园订单倒计时未能读清（OCR：{text.strip()[:40]!r}{suffix}）。')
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
        self._twin_wake_wall = None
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

    # ================================================================ Gate 21B：多槽位订单弹窗数字孪生
    def expected_order_slots(self):
        try:
            from ..services import digital_twin

            return int(digital_twin.order_slot_capacity())
        except Exception:  # noqa: BLE001 - 数据层不可用时按默认 5 槽
            return 5

    def _twin_user_id(self):
        uid = int(getattr(self.runner, 'owner_user_id', 0) or 0)
        if uid <= 0:
            return None
        try:
            from ..services import digital_twin

            digital_twin.list_order_slots(uid)
            return uid
        except Exception:  # noqa: BLE001 - DB 未就绪/用户不存在时回退经典链路
            return None

    def _twin_apply_wake(self, wake_wall):
        if wake_wall is None:
            self._twin_wake_wall = None
            self.due = time.monotonic() + 1800
        else:
            self._twin_wake_wall = float(wake_wall)
            self.due = time.monotonic() + max(0.0, float(wake_wall) - time.time())
        self.order_deadlines = [self.due]

    def _twin_clock_gate(self, uid, digital_twin, *, manual=False, now_wall=None,
                         frame=None):
        """后台时钟先判：台账完整且全部槽位未到期 → 0 开窗 / 0 OCR / 0 点击。

        Gate 21H：若传入主页帧且气泡显示绿勾可提交，则跳过时钟直判立即触发订单巡检与提交。
        """
        if manual:
            return False
        now = int(time.time() if now_wall is None else now_wall)
        expected = int(digital_twin.order_slot_capacity())
        if expected <= 0:
            self._twin_apply_wake(now + 1800)
            self.runner.log('花园订单时钟：当前未解锁任何槽位（需先解锁 2 种花），跳过开窗。')
            return True
        pruner = getattr(digital_twin, 'prune_excess_order_slots', None)
        if callable(pruner):
            try:
                pruned = pruner(uid, expected)
                if pruned.get('deleted'):
                    self.runner.log(
                        f"订单槽位台账清理：当前仅解锁 {expected} 个槽位，"
                        f"已删除残留幽灵槽位 {pruned.get('slot_nos')}。")
            except Exception:  # noqa: BLE001 - 清理失败不阻断订单巡检
                pass
        digital_twin.ensure_order_slots(uid, expected)
        rows = [row for row in digital_twin.list_order_slots(uid)
                if int(row['slot_no']) <= expected]
        by_no = {int(row['slot_no']): row for row in rows}
        if len(by_no) < expected:
            return False
        active = [by_no[number] for number in range(1, expected + 1)]
        if not all(row.get('status') in ('refreshing', 'pending_crop')
                   and row.get('ready_at') is not None
                   and int(row['ready_at']) > now for row in active):
            return False
        wake_at = digital_twin.merged_wake_at([int(row['ready_at']) for row in active], now=now)
        if wake_at is None:
            return False
        if frame is not None:
            try:
                bubble_state, _position = self.read_bubble(frame)
            except Exception:  # noqa: BLE001
                bubble_state = None
            if bubble_state == 'ready':
                self.runner.log(
                    '花园订单：台账记录全部槽位冷却中，但主页气泡显示绿勾可提交，'
                    '立即触发订单巡检与提交（跳过时钟直判）。')
                return False
        self._twin_apply_wake(wake_at)
        earliest = min(int(row['ready_at']) for row in active)
        refreshing = sum(1 for row in active if row['status'] == 'refreshing')
        pending = sum(1 for row in active if row['status'] == 'pending_crop')
        self.count = OrderCount(0, refreshing + pending)
        clock = lambda value: datetime.fromtimestamp(value).strftime('%H:%M:%S')
        self.runner.log(
            f'花园订单时钟：{expected} 个槽位台账均未到期（最早 {clock(earliest)}，'
            f'合并下次唤醒 {clock(wake_at)}），本次跳过开窗与气泡识别。')
        self.status('前台时钟直判')
        return True

    def _twin_entry(self, frame):
        finder = getattr(self.vision, 'garden_entry', None)
        if callable(finder):
            try:
                return finder(frame)
            except Exception:  # noqa: BLE001 - 新入口定位异常按未命中
                return None
        legacy = getattr(self.vision, 'entry', None)
        if callable(legacy):
            try:
                return legacy(frame)
            except Exception:  # noqa: BLE001
                return None
        return None

    @staticmethod
    def _twin_obs_center(observation):
        """Gate 21H：提交按钮观测中心坐标（用于点击与重扫比对）。"""
        center = observation.get('submit_center')
        if center is not None:
            try:
                return (int(round(float(center[0]))), int(round(float(center[1]))))
            except (TypeError, ValueError, IndexError):
                pass
        box = observation.get('submit_box') or observation.get('box')
        if box:
            try:
                return (int(round((float(box[0]) + float(box[2])) / 2)),
                        int(round((float(box[1]) + float(box[3])) / 2)))
            except (TypeError, ValueError, IndexError):
                return None
        return None

    def twin_bubble_ready(self, image):
        """Gate 21H：主页订单气泡是否显示绿勾可提交（台账冷却期兜底信号）。"""
        if image is None:
            return False
        try:
            frame = self.vision.frame(image)
        except Exception:  # noqa: BLE001
            return False
        if frame is None:
            return False
        try:
            state, _position = self.read_bubble(frame)
        except Exception:  # noqa: BLE001
            return False
        return state == 'ready'

    def _twin_slot_observations(self, frame):
        try:
            lines = list(self.vision.timer_digit_lines(frame) or [])
        except Exception:  # noqa: BLE001 - 倒计时行识别异常按空处理
            lines = []
        observations = [
            dict(status='refreshing', y=int(item['y']), timer_box=tuple(item['box']),
                 box=tuple(item['box']))
            for item in lines
        ]
        finder = getattr(self.vision, 'submit_buttons', None)
        submits = []
        if callable(finder):
            try:
                submits = list(finder(frame) or [])
            except Exception:  # noqa: BLE001
                submits = []
        for item in submits:
            box = tuple(item['box'])
            y = (float(box[1]) + float(box[3])) / 2
            if any(abs(y - float(existing['y'])) <= ROW_HEIGHT * .42 for existing in observations):
                continue
            center = item.get('center') or ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
            observations.append(dict(status='ready', y=y, box=box, submit_box=box,
                                     submit_center=center, score=item.get('score')))
        observations.sort(key=lambda item: float(item['y']))
        return observations

    def read_slot_timer(self, frame, box):
        """Gate 21B：读取槽位倒计时（蓝底亮青字专用掩膜预处理 + tesseract）。"""
        height, width = frame.shape[:2]
        x1, y1, x2, y2 = (int(round(float(value))) for value in box)
        pad = 6
        left, top = max(0, x1 - pad), max(0, y1 - pad)
        right, bottom = min(width, x2 + pad), min(height, y2 + pad)
        if right - left < 20 or bottom - top < 12:
            raise OrderViewUnavailable('花园订单槽位倒计时区域超出截图。')
        crop = frame[top:bottom, left:right]

        from ..services import ocr_engine

        def recognize(image):
            # Gate 23A：RapidOCR 单行数字识别 + 置信度 >= 0.85 才采信（低置信走 Otsu 兜底）
            return ocr_engine.read_numeric(
                self.runner.device, image, 'garden_order_slot_timer', psm=SLOT_OCR_PSM,
                whitelist=SLOT_OCR_WHITELIST,
                min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE, single_line=True)

        first_text = ''
        second_text = ''
        first_conf = 0.0
        second_conf = 0.0
        match = None
        try:
            image, _mask = prepare_slot_timer_image(crop)
            detail = recognize(image)
            first_text = str(detail.get('text') or '')
            first_conf = float(detail.get('confidence') or 0.0)
            if detail.get('accepted'):
                match = parse_order_timer(first_text)
        except FarmStopped:
            raise
        except Exception:  # noqa: BLE001 - 首选掩膜失败时走 Otsu 兜底
            first_text = ''
        if match is None:
            try:
                gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
                _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                inverted = 255 - binary
                fallback = ImageOps.expand(
                    Image.fromarray(inverted).resize(
                        (inverted.shape[1] * 3, inverted.shape[0] * 3), Image.Resampling.BICUBIC),
                    border=24, fill=255)
                detail = recognize(fallback)
                second_text = str(detail.get('text') or '')
                second_conf = float(detail.get('confidence') or 0.0)
                if detail.get('accepted'):
                    match = parse_order_timer(second_text)
            except FarmStopped:
                raise
            except Exception:  # noqa: BLE001 - 兜底也失败则按未确认处理
                match = None
        self._timer_telemetry(bool(match))
        if match is None:
            # Gate 22A-fix4 / Gate 23A：打印裁剪框、置信度与原始/增强 OCR 摘要（至少 1 行诊断）
            self.runner.log(
                f'订单倒计时 OCR 未读清：裁剪框 [{left},{top},{right},{bottom}]，'
                f'原始 OCR {first_text.strip()[:40]!r}（置信度 {first_conf:.2f}），'
                f'增强 OCR {second_text.strip()[:40]!r}（置信度 {second_conf:.2f}）。')
            raise OrderViewUnavailable(
                f'花园订单槽位倒计时未能读清（OCR：{(first_text or second_text).strip()[:40]!r}）。')
        hours, minutes, seconds = match
        return hours * 3600 + minutes * 60 + seconds, f'{hours:02d}:{minutes:02d}:{seconds:02d}'

    def _twin_slot_unreadable(self, uid, digital_twin, slot_no, observation, exc):
        """Gate 22A-fix4：已确认面板内单个槽位倒计时 OCR 未读清 → 保留原台账或 10 分钟复查。

        绝不向上抛出 OrderViewUnavailable（那会被误判为鸿蒙星空不在前台 → 900s 死退避）。
        """
        now = int(time.time())
        previous = None
        try:
            for row in digital_twin.list_order_slots(uid):
                if int(row.get('slot_no') or 0) == int(slot_no):
                    previous = row
                    break
        except Exception:  # noqa: BLE001
            previous = None
        if (previous is not None and str(previous.get('status') or '') == 'refreshing'
                and int(previous.get('ready_at') or 0) > now):
            clock = datetime.fromtimestamp(int(previous['ready_at'])).strftime('%H:%M:%S')
            self.runner.log(
                f'订单槽位 {slot_no}：倒计时 OCR 未读清（{exc}），保留原台账（原到期 {clock}），'
                '其余槽位照常更新。')
            return
        timer_box = observation.get('timer_box') if isinstance(observation, dict) else None
        slot_box = {'timer_box': [int(value) for value in timer_box] if timer_box else None,
                    'unreadable': True}
        digital_twin.upsert_order_slot(uid, slot_no, {
            'status': 'unknown', 'ready_at': now + SLOT_UNREADABLE_RETRY_SECONDS,
            'slot_box_json': slot_box, 'last_synced_at': now})
        self.runner.log(
            f'订单槽位 {slot_no}：倒计时 OCR 未读清（{type(exc).__name__}: {exc}），'
            f'不视为不在前台，{SLOT_UNREADABLE_RETRY_SECONDS // 60} 分钟后保守复查。')

    def _twin_process_slot(self, uid, digital_twin, slot_no, observation, frame, *,
                           allow_submit, submitted_ys=None, submitted_count=0):
        status = observation.get('status')
        if status == 'refreshing':
            seconds, text = self.read_slot_timer(frame, observation['timer_box'])
            now_epoch = int(time.time())
            ready_at = int(now_epoch + seconds)
            slot_box = {'row_y': int(round(float(observation['y']))),
                        'timer_box': [int(value) for value in observation['timer_box']],
                        'ocr': text}
            matched_submitted = False
            if submitted_ys and observation.get('y') is not None:
                try:
                    obs_y = float(observation['y'])
                    matched_submitted = any(
                        abs(obs_y - float(item_y)) <= ROW_HEIGHT * .55
                        for item_y in submitted_ys)
                except (TypeError, ValueError):
                    matched_submitted = False
            # Gate 21M：人为介入自动感知——槽位到期时间后跳 >180s 或原可提交槽位被动进入冷却
            try:
                previous = digital_twin.get_order_slot(uid, slot_no)
            except Exception:  # noqa: BLE001
                previous = None
            prev_status = ''
            prev_ready = None
            if previous:
                prev_status = str(previous.get('status') or '')
                prev_ready = previous.get('ready_at')
            # Gate 21N-fix2：本轮有成功提交时，提交前已到期（ready_at <= now+60）或原状态
            # 为 ready 的槽位若回读进入新一轮刷新冷却，判定为本轮自提交回落并豁免误报
            self_fallback = False
            try:
                prev_ready_int = int(prev_ready) if prev_ready is not None else None
            except (TypeError, ValueError):
                prev_ready_int = None
            new_refresh_cooling = bool(seconds > 0 and ready_at > now_epoch + 60)
            prev_due_or_ready = bool(
                prev_status == 'ready'
                or (prev_ready_int is not None and prev_ready_int <= now_epoch + 60))
            if (int(submitted_count or 0) > 0 and not matched_submitted
                    and prev_due_or_ready and new_refresh_cooling):
                self_fallback = True
            effective_submitted = bool(matched_submitted or self_fallback)
            if effective_submitted:
                slot_box['submitted'] = True
                if self_fallback:
                    slot_box['submitted_fallback'] = True
            dirty_reason = ''
            if previous:
                if prev_status == 'ready' and not effective_submitted:
                    dirty_reason = 'order_ready_to_cooldown'
                elif (prev_status in ('refreshing', 'pending_crop')
                      and prev_ready is not None and not effective_submitted):
                    # Gate 21N-fix/fix2：本轮机器人刚成功提交过的槽位跳过人为介入判定，
                    # 避免提交后回读新倒计时误报 order_time_jump 置脏
                    try:
                        if ready_at - int(prev_ready) > ORDER_TIME_JUMP_DIRTY_SECONDS:
                            dirty_reason = 'order_time_jump'
                    except (TypeError, ValueError):
                        pass
                if dirty_reason:
                    try:
                        digital_twin.mark_stock_dirty(uid, reason=dirty_reason)
                        self.runner.log(
                            f'订单槽位 {slot_no}：检测到人为介入（{dirty_reason}），已标记库存待校准。')
                    except Exception:  # noqa: BLE001
                        pass
            rec = digital_twin.upsert_order_slot(uid, slot_no, {
                'status': 'refreshing', 'ready_at': ready_at,
                'slot_box_json': slot_box, 'last_synced_at': int(time.time())})
            clock = datetime.fromtimestamp(ready_at).strftime('%H:%M:%S')
            if effective_submitted:
                suffix = '（本轮自提交回落）' if self_fallback and not matched_submitted else ''
                self.runner.log(
                    f'订单槽位 {slot_no}：提交成功后回读到新倒计时 {text}，下次到期 {clock}。{suffix}')
            else:
                self.runner.log(
                    f'订单槽位 {slot_no}：刷新中，倒计时 {text}（{seconds} 秒），预计 {clock} 到期。')
            return rec, frame, 0
        if status == 'ready':
            if allow_submit:
                return self._twin_submit_slot(frame, uid, digital_twin, slot_no, observation)
            box = observation.get('submit_box') or observation.get('box')
            slot_box = {'row_y': int(round(float(observation['y']))),
                        'submit_box': [round(float(value), 1) for value in box]}
            rec = digital_twin.upsert_order_slot(uid, slot_no, {
                'status': 'ready', 'ready_at': int(time.time()),
                'slot_box_json': slot_box, 'last_synced_at': int(time.time())})
            self.runner.log(f'订单槽位 {slot_no}：检测到可提交（本轮手动清点不提交）。')
            return rec, frame, 0
        rec = digital_twin.upsert_order_slot(uid, slot_no, {
            'status': 'unknown', 'ready_at': None, 'slot_box_json': '',
            'last_synced_at': int(time.time())})
        self.runner.log(f'订单槽位 {slot_no}：未识别出倒计时或提交按钮，标记待同步。')
        return rec, frame, 0

    def _twin_submit_slot(self, frame, uid, digital_twin, slot_no, observation):
        box = observation.get('submit_box') or observation.get('box')
        center = observation.get('submit_center') or self.center(box)
        requirement = self._recognize_order_requirements(frame, observation.get('y'))
        self.runner.log(
            f'订单槽位 {slot_no}：检测到可提交，点击提交按钮坐标 '
            f'({int(round(float(center[0])))}, {int(round(float(center[1])))}）。')
        self.tap((int(round(float(center[0]))), int(round(float(center[1])))))
        last = frame
        for attempt in range(3):
            try:
                self.runner.wait(.8 if attempt == 0 else .6)
            except FarmStopped:
                raise
            try:
                current, _started = self.capture(stabilize=False)
            except FarmStopped:
                raise
            except Exception as exc:  # noqa: BLE001
                raise OrderPanelBlocked('订单提交后无法取得画面，请检查手机。') from exc
            if not self.vision.panel(current):
                last = self.last_frame if self.last_frame is not None else current
                continue
            last = current
            try:
                lines = list(self.vision.timer_digit_lines(current) or [])
            except Exception:  # noqa: BLE001
                lines = []
            candidate = None
            if lines:
                candidate = min(lines,
                                key=lambda item: abs(float(item['y']) - float(observation['y'])))
                if abs(float(candidate['y']) - float(observation['y'])) > ROW_HEIGHT * .55:
                    candidate = None
            if candidate is None:
                continue
            try:
                seconds, text = self.read_slot_timer(current, candidate['box'])
            except OrderViewUnavailable:
                continue
            ready_at = int(time.time() + seconds)
            slot_box = {'row_y': int(candidate['y']),
                        'timer_box': [int(value) for value in candidate['box']],
                        'ocr': text, 'submitted': True}
            rec = digital_twin.upsert_order_slot(uid, slot_no, {
                'status': 'refreshing', 'ready_at': ready_at,
                'slot_box_json': slot_box, 'last_synced_at': int(time.time())})
            self._apply_order_stock_deduction(uid, slot_no, requirement)
            clock = datetime.fromtimestamp(ready_at).strftime('%H:%M:%S')
            self.runner.log(
                f'订单槽位 {slot_no}：提交成功后回读到新倒计时 {text}，下次到期 {clock}。')
            return rec, current, 1
        retry_at = int(time.time() + PENDING_CROP_BACKOFF_SECONDS)
        slot_box = {'row_y': int(round(float(observation['y']))), 'submitted': True,
                    'retry_reason': '提交后未回读到新倒计时'}
        rec = digital_twin.upsert_order_slot(uid, slot_no, {
            'status': 'pending_crop', 'ready_at': retry_at,
            'slot_box_json': slot_box, 'last_synced_at': int(time.time())})
        self.runner.log(
            f'订单槽位 {slot_no}：提交后未回读到新倒计时（可能背包作物不足），已标记「等待作物」，'
            f'{PENDING_CROP_BACKOFF_SECONDS // 60} 分钟后重试。')
        return rec, last, 0

    def _twin_scan_sixth(self, frame):
        """expected_slots >= 6：首屏 5 槽后轻滑到底部补扫第 6 槽。"""
        layout = self.vision.panel_layout(frame)
        if layout is None:
            raise OrderPanelBlocked('滚动前无法确认订单列表的位置。')
        speed = self.scroll_speed
        if isinstance(self.runner, FarmRunner):
            speed = self.runner.live_setting('order_scroll_speed', speed)
        if (type(speed) is not int
                or not ORDER_SCROLL_SPEED_RANGE[0] <= speed <= ORDER_SCROLL_SPEED_RANGE[1]):
            speed = ORDER_SCROLL_SPEED
        self.runner.swipe(layout.point(627, 1960), layout.point(627, 1260), speed,
                          reference=REFERENCE_SIZE)
        slow_mode = isinstance(self.runner, FarmRunner) and self.runner.slow_mode_enabled()
        if slow_mode:
            self.runner.wait(.6)
        for attempt in range(3):
            if attempt:
                self.runner.wait(.4 if slow_mode else .25)
            try:
                current, _started = self.capture(stabilize=False)
            except FarmStopped:
                raise
            except Exception as exc:  # noqa: BLE001
                raise OrderPanelBlocked('补扫第 6 个槽位时无法取得画面。') from exc
            if not self.vision.panel(current):
                continue
            observations = self._twin_slot_observations(current)
            if observations:
                return observations[-1], current
        raise OrderViewUnavailable('未能确认第 6 个花园订单槽位（滚动后未识别到槽位）。')

    def _twin_schedule(self, uid, digital_twin, expected, *, now_wall, manual=False):
        now = int(now_wall)
        if expected <= 0:
            self._twin_apply_wake(now + 1800)
            self.runner.log('订单槽位台账：当前无已解锁槽位，30 分钟后再检查。')
            return
        rows = [row for row in digital_twin.list_order_slots(uid)
                if int(row['slot_no']) <= expected]
        by_no = {int(row['slot_no']): row for row in rows}
        ready_count = 0
        known = []
        unreadable_future = []
        unknown = False
        for number in range(1, expected + 1):
            row = by_no.get(number)
            if row is None or row.get('status') in (None, '', 'unknown'):
                # Gate 22A-v3：OCR 未读清槽位写入了 now+600 的复查时间 → 合并唤醒必须用该时间，
                # 不能被通用 unknown 的 60 秒覆盖（日志说 10 分钟、实际却 60 秒）
                ready_value = int(row.get('ready_at') or 0) if row is not None else 0
                if row is not None and row.get('status') == 'unknown' and ready_value > now:
                    unreadable_future.append(ready_value)
                else:
                    unknown = True
                continue
            if row.get('status') == 'ready':
                ready_count += 1
                continue
            if row.get('status') in ('refreshing', 'pending_crop') and row.get('ready_at') is not None:
                known.append(row)
            else:
                unknown = True
        future = [int(row['ready_at']) for row in known if int(row['ready_at']) > now]
        future.extend(unreadable_future)
        wake_at = digital_twin.merged_wake_at(future, now=now)
        if ready_count:
            defer = MANUAL_READY_DEFER_SECONDS if manual else 5
            wake_at = min(wake_at, now + defer) if wake_at is not None else now + defer
        if unknown:
            unknown_wake = now + ORDER_UNKNOWN_RETRY_SECONDS
            wake_at = min(wake_at, unknown_wake) if wake_at is not None else unknown_wake
        if wake_at is None:
            wake_at = now + 1800
        self._twin_apply_wake(wake_at)
        refreshing = sum(1 for row in known if row['status'] == 'refreshing')
        pending = len(known) - refreshing
        self.count = OrderCount(min(ready_count, MAX_DEVICE_BATCH),
                                min(refreshing + pending, MAX_DEVICE_BATCH))
        clock = datetime.fromtimestamp(wake_at).strftime('%H:%M:%S')
        summary = f'下次合并唤醒 {clock}'
        if pending:
            summary += f' · 等待作物 {pending}'
        self.runner.log(
            f'订单槽位台账已更新（{expected} 槽位，提交 {int(getattr(self, "last_submitted", 0) or 0)}）：'
            f'{summary}。')
        self.status(f'下次 {clock}')

    def _twin_mark_pending(self, frame, uid, digital_twin, slot_no, observation, *,
                           reason, submitted=False):
        """Gate 21H：真正的灰态/缺货（点击后仍可提交）→ 标记等待作物退避。"""
        retry_at = int(time.time() + PENDING_CROP_BACKOFF_SECONDS)
        box = observation.get('submit_box') or observation.get('box')
        retry_text = str(reason or '点击后未回读到新倒计时（灰态/作物不足）')
        if '回读' not in retry_text:
            retry_text = f'点击后未回读到新倒计时（{retry_text}）'
        slot_box = {
            'row_y': int(round(float(observation['y'])))
            if observation.get('y') is not None else None,
            'submit_box': [round(float(value), 1) for value in box] if box else None,
            'submitted': bool(submitted),
            'retry_reason': retry_text,
        }
        rec = digital_twin.upsert_order_slot(uid, slot_no, {
            'status': 'pending_crop', 'ready_at': retry_at,
            'slot_box_json': slot_box, 'last_synced_at': int(time.time())})
        self.runner.log(
            f'订单槽位 {slot_no}：{retry_text}，已标记「等待作物」，'
            f'{PENDING_CROP_BACKOFF_SECONDS // 60} 分钟后重试。')
        return rec

    def _recognize_order_requirements(self, frame, row_y):
        """Gate 21M：复用当前订单面板帧识别即将提交行的所需花种与数量（低置信返回 confident=False）。"""
        result = {"confident": False, "requirements": [], "crop_codes": [],
                  "quantities": [], "ocr_text": "", "reason": ""}
        if not isinstance(frame, np.ndarray):
            result["reason"] = "non_image_frame"
            return result
        try:
            matcher = getattr(self.vision, 'match_row_crop_icons', None)
            matches = list(matcher(frame, row_y) or []) if callable(matcher) else []
        except Exception:  # noqa: BLE001 - 图标匹配异常按低置信处理
            matches = []
        result["crop_codes"] = [str(item.get('crop_code') or '') for item in matches]
        if not result["crop_codes"]:
            result["reason"] = "crop_icon_not_found"
            return result
        band_getter = getattr(self.vision, '_order_row_band', None)
        band = None
        if callable(band_getter):
            try:
                band, _box = band_getter(frame, row_y)
            except Exception:  # noqa: BLE001
                band = None
        text = ""
        if band is not None and band.size:
            try:
                from ..services import ocr_engine

                device = getattr(self.runner, 'device', None)
                if device is not None:
                    detail = ocr_engine.read_numeric(
                        device, Image.fromarray(band), 'garden_order_item', psm='7',
                        whitelist='0123456789/,xX×*',
                        min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE, single_line=True)
                    text = str(detail.get('text') or '') if detail.get('accepted') else ''
            except Exception as exc:  # noqa: BLE001 - OCR 失败按低置信处理
                if isinstance(exc, FarmStopped):
                    raise
                text = ""
        result["ocr_text"] = text
        quantities = parse_required_quantities(text)
        result["quantities"] = quantities
        paired = pair_order_requirements(result["crop_codes"], quantities)
        if paired:
            result["requirements"] = paired
            result["confident"] = True
        else:
            result["reason"] = "quantity_unconfirmed"
        return result

    def _apply_order_stock_deduction(self, uid, slot_no, requirement):
        """Gate 21M：提交成功后原子扣减库存；识别置信不足则置位 stock_dirty。"""
        if not uid:
            return
        try:
            from ..services import digital_twin
        except Exception:  # noqa: BLE001
            return
        req = requirement or {}
        if req.get("confident") and req.get("requirements"):
            for item in req["requirements"]:
                code = str(item.get("crop_code") or '')
                qty = int(item.get("qty") or 0)
                try:
                    hook = digital_twin.on_order_submitted(
                        uid, slot_no or 1, crop_code=code, qty=qty)
                except Exception:  # noqa: BLE001 - 扣减失败不影响提交结果
                    hook = {}
                if int((hook or {}).get('deducted') or 0) > 0:
                    self.runner.log(
                        f"订单槽位 {slot_no}：提交成功，已扣减 {code}×{qty} 实时库存"
                        f"（剩余 {hook.get('stock_qty')}）。")
            return
        try:
            digital_twin.mark_stock_dirty(uid, reason="order_submit_unknown")
            self.runner.log(
                f"订单槽位 {slot_no}：提交成功但花种/数量识别置信度不足，已标记库存待校准。")
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _slot_no_for_row(row_y):
        try:
            return max(1, min(6, int(round((float(row_y) - 874.0) / ROW_HEIGHT)) + 1))
        except (TypeError, ValueError):
            return 1

    def _twin_submit_loop(self, frame, *, cap, uid=None, max_slots=None):
        """Gate 21M/23C：顶页全量重扫循环排空可提交订单。

        · 每次点击最上方绿态提交按钮后等待 1.5s 动画稳定，再整页重扫全部可见槽位；
        · 不按旧索引 i+=1 跳过槽位 1，允许补位上移后的新订单再次命中同一顶部坐标；
        · 灰态/缺货误判行记录坐标后跳过往下方继续检查；连续同位置两次无变化/整页无绿态/
          达到安全上限（10 次）才退出提交阶段。
        返回 (最新画面, 成功提交数, 是否出现缺货/未消失行, 点击过的 y 列表, 首个缺货观测)。
        """
        submitted = 0
        stalled_obs = None
        stalled_list: list[dict] = []
        self._twin_stalled_observations = stalled_list
        stalled_sigs: set[tuple[int, int]] = set()
        failed_sigs: set[tuple[int, int]] = set()
        clicked_ys: list[float] = []
        current = frame
        limit = max(1, min(ORDER_SUBMIT_SAFETY_CAP, int(cap) if int(cap or 0) > 0
                           else ORDER_SUBMIT_SAFETY_CAP))

        def _state_key(observations):
            ready_ys = tuple(sorted(
                round(float(item.get('y') or 0), 1) for item in observations
                if item.get('status') == 'ready'))
            refreshing = sum(1 for item in observations
                             if item.get('status') == 'refreshing')
            return (ready_ys, refreshing)

        last_fail_sig: tuple[int, int] | None = None
        last_fail_state: tuple = ()
        stall_streak = 0
        while submitted < limit:
            observations = self._twin_slot_observations(current)
            ready = sorted(
                [item for item in observations if item.get('status') == 'ready'],
                key=lambda item: float(item.get('y') or 0))
            pick = None
            for item in ready:
                if max_slots is not None:
                    try:
                        if self._slot_no_for_row(item.get('y')) > int(max_slots):
                            continue
                    except (TypeError, ValueError):
                        pass
                signature = self._twin_obs_center(item)
                if signature is None or signature in failed_sigs:
                    continue
                pick = (item, signature)
                break
            if pick is None:
                break
            item, signature = pick
            requirement = self._recognize_order_requirements(current, item.get('y'))
            before_refreshing = sum(1 for entry in observations
                                    if entry.get('status') == 'refreshing')
            self.runner.log(
                f'订单槽位：检测到可提交按钮，点击提交坐标 ({signature[0]}, {signature[1]})'
                f'（本轮第 {submitted + 1} 次，安全上限 {limit} 次）。')
            self.tap(signature)
            try:
                self.runner.wait(ORDER_SUBMIT_SETTLE_SECONDS)
            except FarmStopped:
                raise
            try:
                current, _started = self.capture(stabilize=False)
            except FarmStopped:
                raise
            except Exception as exc:  # noqa: BLE001
                raise OrderPanelBlocked('订单提交后无法取得画面，请检查手机。') from exc
            panel_lost = not self.vision.panel(current)
            new_obs = [] if panel_lost else self._twin_slot_observations(current)
            new_refreshing = sum(1 for entry in new_obs
                                 if entry.get('status') == 'refreshing')
            if not panel_lost and new_refreshing <= before_refreshing:
                # 复扫一次确认：可能是积分动画延迟，或真正灰态/缺货提示
                try:
                    self.runner.wait(.5)
                    confirm, _ = self.capture(stabilize=False)
                    if self.vision.panel(confirm):
                        current = confirm
                        new_obs = self._twin_slot_observations(current)
                        new_refreshing = sum(1 for entry in new_obs
                                             if entry.get('status') == 'refreshing')
                except FarmStopped:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            if not panel_lost and new_refreshing > before_refreshing:
                submitted += 1
                clicked_ys.append(float(signature[1]))
                self._apply_order_stock_deduction(
                    uid, self._slot_no_for_row(signature[1]), requirement)
                # 提交成功列表已变化：清空灰态跳过表，补位到同一顶部坐标的新订单可再次提交
                failed_sigs.clear()
                last_fail_sig = None
                last_fail_state = ()
                stall_streak = 0
                continue
            clicked_ys.append(float(signature[1]))
            if not panel_lost:
                failed_sigs.add(signature)
            if signature not in stalled_sigs:
                stalled_sigs.add(signature)
                stalled = dict(item)
                stalled_list.append(stalled)
                if stalled_obs is None:
                    stalled_obs = stalled
            self.runner.log(
                f'订单槽位：点击坐标 ({signature[0]}, {signature[1]}) 后未出现新倒计时'
                f'（灰态/缺货提示），跳过该行继续检查下方其他可提交订单。')
            now_state = _state_key(new_obs) if not panel_lost else ()
            if last_fail_sig == signature and last_fail_state == now_state:
                stall_streak += 1
            else:
                stall_streak = 1
                last_fail_sig = signature
                last_fail_state = now_state
            if panel_lost:
                break
            if stall_streak >= 2:
                self.runner.log(
                    '花园订单：同一位置连续 2 次点击后画面与按钮状态无变化，退出本轮提交阶段。')
                break
        return current, submitted, bool(stalled_list), clicked_ys, stalled_obs

    def _step_twin(self, image, started, *, manual, can_submit):
        uid = self._twin_user_id()
        if uid is None:
            return self._step_legacy(image, started, manual=manual, can_submit=can_submit)
        from ..services import digital_twin

        self.last_submitted = 0
        self._twin_stalled_observations = []
        self.scroll_failure = None
        now_wall = time.time()
        frame = None
        if image is not None:
            self.sync_positions()
            self.last_image = image
            frame = self.last_frame = self.vision.frame(image)
            started = time.monotonic() if started is None else started
        if self._twin_clock_gate(uid, digital_twin, manual=manual, now_wall=now_wall,
                                 frame=frame):
            return True
        if frame is None:
            frame, started = self.capture()
        expected = max(0, min(int(digital_twin.order_slot_capacity()), MAX_DEVICE_BATCH))
        pruner = getattr(digital_twin, 'prune_excess_order_slots', None)
        if callable(pruner):
            try:
                pruned = pruner(uid, expected)
                if pruned.get('deleted'):
                    self.runner.log(
                        f"订单槽位台账清理：当前仅解锁 {expected} 个槽位，"
                        f"已删除残留幽灵槽位 {pruned.get('slot_nos')}。")
            except Exception:  # noqa: BLE001 - 清理失败不阻断订单巡检
                pass
        if expected > 0:
            digital_twin.ensure_order_slots(uid, expected)
        if not self.vision.panel(frame):
            if self.vision.last_title is not None:
                raise OrderPanelBlocked('已识别花园订单标题，暂未确认关闭按钮和列表区域。')
            entry = self._twin_entry(frame)
            if entry is None:
                raise OrderEntryUnavailable(
                    '未确认花园订单入口。请回到自己的花园并关闭遮挡后重试。')
            self._confirm_control('entry')
            self.tap(self.center(entry))
            frame = self.panel_after_open()
        if self.vision.panel_layout(frame) is None:
            raise OrderPanelBlocked('未能确认订单面板的标题与关闭按钮。')
        allow_submit = bool(can_submit()) and not manual
        current = frame
        submitted_total = 0
        stalled_ready = False
        clicked_ys: list[float] = []
        cap = ORDER_SUBMIT_SAFETY_CAP
        try:
            # Gate 21H/21M：整页重扫循环提交 —— 提交后列表可能上浮重排，绝不原地复读同一行
            stalled_obs = None
            if allow_submit:
                (current, submitted_total, stalled_ready,
                 clicked_ys, stalled_obs) = self._twin_submit_loop(
                    current, cap=cap, uid=uid, max_slots=expected)
                if stalled_ready:
                    self.runner.log(
                        '花园订单：点击可提交按钮后未出现新倒计时（真正灰态/缺货提示），'
                        '停止本轮继续点击，转入等待作物退避。')
                elif submitted_total >= cap:
                    self.runner.log(
                        f'花园订单：本轮提交达到安全点击上限 {cap} 次，余下可提交订单留待下次巡检。')
            observations = self._twin_slot_observations(current)
            if allow_submit:
                for stalled_item in getattr(self, '_twin_stalled_observations', []) or []:
                    stalled_sig = self._twin_obs_center(stalled_item)
                    already = any(
                        self._twin_obs_center(entry) == stalled_sig
                        for entry in observations if entry.get('status') == 'ready')
                    if not already and stalled_item.get('y') is not None:
                        placeholder = dict(stalled_item)
                        placeholder['status'] = 'ready'
                        observations.append(placeholder)
                if observations:
                    observations.sort(key=lambda entry: float(entry['y']))
            page_limit = min(5, expected)
            for index in range(page_limit):
                slot_no = index + 1
                if index < len(observations):
                    observation = observations[index]
                else:
                    observation = dict(status='unknown', y=None, box=None)
                if observation.get('status') == 'ready' and allow_submit:
                    center = self._twin_obs_center(observation)
                    was_clicked = bool(center and any(
                        abs(center[1] - float(item_y)) <= ROW_HEIGHT * .55
                        for item_y in clicked_ys))
                    if was_clicked or stalled_ready:
                        reason = '点击后未回读到新倒计时（仍为灰态/作物不足）'
                    else:
                        reason = '单轮安全点击上限，余下可提交订单延后重试'
                    self._twin_mark_pending(current, uid, digital_twin, slot_no,
                                            observation, reason=reason,
                                            submitted=was_clicked)
                    continue
                try:
                    _rec, current, submitted = self._twin_process_slot(
                        uid, digital_twin, slot_no, observation, current,
                        allow_submit=False, submitted_ys=clicked_ys,
                        submitted_count=submitted_total)
                except OrderViewUnavailable as exc:
                    # Gate 22A-fix4：面板已确认打开时，个别槽位 OCR:'' 不再误判为「不在前台」
                    self._twin_slot_unreadable(uid, digital_twin, slot_no, observation, exc)
                    submitted = 0
                submitted_total += int(submitted or 0)
            if expected >= 6:
                slot_no = 6
                try:
                    sixth, current = self._twin_scan_sixth(current)
                    if allow_submit and sixth.get('status') == 'ready':
                        center = self._twin_obs_center(sixth)
                        if center is not None:
                            self.runner.log(
                                f'订单槽位 6：检测到可提交，点击提交按钮坐标 '
                                f'({center[0]}, {center[1]})。')
                            self.tap(center)
                            self.runner.wait(.8)
                            try:
                                captured, _ = self.capture(stabilize=False)
                            except FarmStopped:
                                raise
                            except Exception as exc:  # noqa: BLE001
                                raise OrderPanelBlocked(
                                    '订单提交后无法取得画面，请检查手机。') from exc
                            if self.vision.panel(captured):
                                current = captured
                                sixth, current = self._twin_scan_sixth(current)
                            clicked_ys.append(float(center[1]))
                        if sixth.get('status') == 'ready':
                            self._twin_mark_pending(
                                current, uid, digital_twin, slot_no, sixth,
                                reason='点击后未回读到新倒计时（仍为灰态/作物不足）',
                                submitted=center is not None)
                            sixth = None
                        else:
                            submitted_total += 1
                    if sixth is not None:
                        _rec, current, submitted = self._twin_process_slot(
                            uid, digital_twin, slot_no, sixth, current,
                            allow_submit=False, submitted_ys=clicked_ys,
                            submitted_count=submitted_total)
                        submitted_total += int(submitted or 0)
                except FarmStopped:
                    raise
                except Exception as exc:  # noqa: BLE001 - 第 6 槽不确定按待同步，不阻塞前 5 槽
                    self.runner.log(
                        f'订单槽位 6：补扫失败（{type(exc).__name__}: {exc}），标记待同步。')
                    digital_twin.upsert_order_slot(uid, slot_no, {
                        'status': 'unknown', 'ready_at': None, 'slot_box_json': '',
                        'last_synced_at': int(time.time())})
            current, started = self.close_panel(current)
        except Exception:
            try:
                if self.last_frame is not None and self.vision.panel(self.last_frame):
                    self.close_panel(self.last_frame)
            except Exception:  # noqa: BLE001 - 收尾关闭失败不掩盖原始异常
                pass
            raise
        self.last_submitted = submitted_total
        self._twin_schedule(uid, digital_twin, expected, now_wall=time.time(), manual=manual)
        return True

    def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
        # Gate 21B：order_auto_submit=True（can_submit 可用）时走多槽位弹窗数字孪生主链路；
        # 关闭自动提交时保留原有清点/气泡只读链路，既有行为零改动。
        if callable(can_submit) and can_submit() and self._twin_user_id() is not None:
            return self._step_twin(image, started, manual=manual, can_submit=can_submit)
        return self._step_legacy(image, started, manual=manual, can_submit=can_submit)

    def _step_legacy(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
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
