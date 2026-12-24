"""Shared, per-device visual anchors. Never dispatch input here."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import cv2
import numpy as np
from PIL import Image

from .page_positions import REFERENCE_SIZE, locate_template

LABELS = {'return_home': '好友花园 · 回家', 'friends_button': '我的花园 · 好友',
          'list_title': '好友列表 · 标题'}
REGIONS = {'return_home': (370, 800, 630, 1340), 'friends_button': (300, 1000, 630, 1422),
           'list_title': (160, 0, 470, 625)}

# Keep the original three keys, BGR patches and filenames compatible with v0.2.52.
FRIEND_SIZE = (630, 1422)
FARM_SIZE = (852, 1920)
COUNTDOWN_ROI = (80, 800, 790, 1700)
EXTRA = {
    # title, page, recording guidance, reference region, asset group, threshold
    'go_space': ('花园 · 前往星空', '我的花园', '回到自己的花园，关闭弹窗，框选前往星空的完整文字。', (80, 265, 772, 1010), 'farm', .88),
    'return_garden': ('星空 · 返回花园', '星空', '在星空主页，框选下方居中的回到花园按钮。', (175, 1390, 677, 1880), 'farm', .88),
    'backpack': ('我的花园 · 背包', '我的花园', '关闭面板，框选好友按钮左侧的背包。', (180, 990, 630, 1422), 'orders', .84),
    'basket': ('收获 · 篮子', '收获面板', '点开成熟作物，框选底部篮子，不含背景。', (180, 1600, 650, 1820), 'farm', .80),
    'harvest_label': ('收获 · 可收获提示', '收获面板', '点开成熟作物，框选气泡中的可收获文字，不含作物名。', (0, 700, 852, 1500), 'farm', .92),
    'countdown_clock': ('作物 · 倒计时图标', '倒计时面板', '点开生长中的作物，只框选倒计时左侧时钟，不含数字。', COUNTDOWN_ROI, 'farm', .80),
    'panel': ('花园订单 · 标题', '花园订单', '打开订单面板，露出关闭按钮，居中框选完整标题。', (0, 80, 1260, 1706), 'orders', .89),
    'close': ('花园订单 · 关闭按钮', '花园订单', '打开订单面板，露出标题，框选右上角完整关闭按钮。', (660, 100, 1260, 1750), 'orders', .89),
}
LABELS.update({key: spec[0] for key, spec in EXTRA.items()})
REGIONS.update({key: spec[3] for key, spec in EXTRA.items()})
THRESHOLDS = {key: spec[5] for key, spec in EXTRA.items()}
THRESHOLDS.update(friends_button=.78, return_home=.84, list_title=.84)
# Native normalized dimensions, never raw device pixels.
LIMITS = {
    'go_space': (85, 240, 22, 68, 2.1, 6.5),
    'return_garden': (139, 365, 39, 132, 1.9, 5.2),
    'backpack': (32, 105, 36, 125, .45, 1.5),
    'basket': (55, 165, 58, 168, .6, 1.4),
    'harvest_label': (41, 135, 17, 62, 1.55, 4.7),
    'countdown_clock': (14, 32, 14, 32, .7, 1.45),
    'panel': (230, 480, 49, 115, 3., 6.4),
    'close': (53, 136, 53, 138, .65, 1.45),
}


def reference(name):
    if name in ('panel', 'close'):
        return REFERENCE_SIZE
    if name in EXTRA and EXTRA[name][4] == 'farm':
        return FARM_SIZE
    return FRIEND_SIZE


def project(box, source, target):
    return tuple(round(n * target[i % 2] / source[i % 2]) for i, n in enumerate(box))


def builtin(helper, name):
    if name not in helper.templates:
        group = EXTRA[name][4]
        with Image.open(helper.asset_dir.parent / group / (name+'.png')) as src:
            patch = cv2.cvtColor(np.asarray(src.convert('RGB')), cv2.COLOR_RGB2BGR)
        if name == 'countdown_clock':  # the OCR subsystem matches this at 2x
            patch = cv2.resize(patch, (23, 22), interpolation=cv2.INTER_AREA)
        helper.templates[name] = patch
    return helper.templates[name]

SCALES = (1., .95, 1.05, .9, 1.1, (1.08, 1.), (.92, 1.))
THRESHOLD = .88
MAX_VERSIONS = 6


class IconError(ValueError):
    pass


def center(box):
    return (box[0]+box[2])//2, (box[1]+box[3])//2


def aligned(a, b):
    x, y = center(a)
    u, v = center(b)
    return (abs(x-u) <= min(a[2]-a[0], b[2]-b[0]) * .25 and
            abs(y-v) <= min(a[3]-a[1], b[3]-b[1]) * .25)


def check_patch(name, patch):
    h, w = patch.shape[:2]
    if name in LIMITS:
        a, b, c, d, low, high = LIMITS[name]
        valid = a <= w <= b and c <= h <= d and low <= w/h <= high
    elif name == 'list_title':
        valid = 78 <= w <= 218 and 24 <= h <= 80 and 1.8 <= w/h <= 6
    else:
        valid = 30 <= w <= 110 and 36 <= h <= 145 and .35 <= w/h <= 1.5
    if not valid or patch.std(axis=(0, 1)).max() < 18:
        raise IconError('请紧贴完整图标和文字框选，避免纯色、背景和相邻按钮。')


class IconStore:
    """One atomic file per physical phone, screenshot size and navigation control."""
    def __init__(self, data, identity, name):
        if not identity or name not in LABELS:
            raise IconError('无法核对手机身份，请重新连接并获取截图。')
        self.identity = identity
        fingerprint, self.size = identity
        if not re.fullmatch('[0-9a-f]{64}', fingerprint) or not 0 < self.size[0] < self.size[1]:
            raise IconError('请连接原手机并使用竖屏。')
        key = hashlib.sha256(f'{fingerprint}|{self.size}|{name}'.encode()).hexdigest()
        self.name = name
        self.path = Path(data) / 'friend_icons' / (key + '.json')
        self.stamp = None
        self.versions = []

    def revision(self):
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        return stat.st_mtime_ns, stat.st_ino, stat.st_size

    def load(self):
        stamp = self.revision()
        if stamp is None:
            self.stamp, self.versions = None, []
            return []
        if stamp != self.stamp:
            try:
                if stamp[2] > 2 * 1024 * 1024:
                    raise ValueError
                items = json.loads(self.path.read_text(encoding='utf8'))
                if not isinstance(items, list) or len(items) > MAX_VERSIONS:
                    raise ValueError
                versions = []
                for item in items:
                    raw = base64.b64decode(item, validate=True)
                    patch = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
                    if patch is None:
                        raise ValueError
                    check_patch(self.name, patch)
                    versions.append(patch)
            except (TypeError, ValueError, cv2.error) as exc:
                raise IconError('自定义图标文件损坏，请在图标模板管理中恢复默认。') from exc
            self.stamp, self.versions = stamp, versions
        return self.versions

    def replace(self, versions):
        if not versions:
            self.path.unlink(missing_ok=True)
        else:
            if len(versions) > MAX_VERSIONS:
                raise IconError('已保存六个版本，请先删除不用的版本。')
            items = []
            for patch in versions:
                check_patch(self.name, patch)
                items.append(base64.b64encode(cv2.imencode('.png', patch)[1]).decode('ascii'))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
                temp = Path(f.name)
            try:
                temp.write_text(json.dumps(items), encoding='utf8')
                os.replace(temp, self.path)
            finally:
                temp.unlink(missing_ok=True)
        self.stamp = None


class IconLibrary:
    """One resolver for a live device, including transport and resolution changes."""
    def __init__(self, data, device):
        self.data, self.device = Path(data), device
        self.stores = {}

    def store(self, name, *, required=True):
        read = getattr(self.device, 'farm_view_identity', None)
        identity = read() if callable(read) else None
        if (not isinstance(identity, tuple) or len(identity) != 2 or
                identity[1] != self.device.screen_size):
            if required:
                raise IconError('未确认手机和截图尺寸，请重新连接。')
            return None
        key = (identity, name)
        if key not in self.stores:
            self.stores[key] = IconStore(self.data, identity, name)
        return self.stores[key]

    def versions(self, name):
        patches = []
        if (self.data / 'friend_icons').is_dir():
            store = self.store(name, required=False)
            patches = list(store.load() if store else [])
        # Gate 18B：样本字典里生效的全局/订单 UI 图标桥接为运行时 patch（上传即热生效）。
        # 尺寸或内容不合法的上传样本一律跳过，绝不影响原生图标匹配。
        try:
            from ..services import sample_registry

            device = self.device
            user_id = int(getattr(device, 'user_id', 0) or 0) or None
            fingerprint = str(getattr(device, 'verified_fingerprint', '') or '')
            size = getattr(device, 'screen_size', None)
            screen = f'{size[0]}x{size[1]}' if isinstance(size, (tuple, list)) and len(size) == 2 else ''
            for category in ('global_ui', 'order_ui'):
                for patch in sample_registry.icon_patches(
                        category, name, user_id=user_id, device_fp=fingerprint, screen_size=screen):
                    try:
                        check_patch(name, patch)
                    except IconError:
                        continue
                    patches.append(patch)
        except Exception:  # noqa: BLE001 - 样本桥接失败时等同无自定义图标
            pass
        return patches


def version_hit(frame, name, versions, evidence=None, *, require_first=False):
    hits = []
    threshold = max(THRESHOLD, THRESHOLDS[name])
    for i, patch in enumerate(versions):
        detail = {'source': f'自定义 {i+1}'}
        # A newly recorded, same-device patch normally needs no resizing.
        # Keep a full search for editing and for the legacy friend controls.
        scales = (1.,) if name in EXTRA and not require_first else SCALES
        hit = locate_template(frame, patch, REGIONS[name], threshold, scales,
                              evidence=detail, ambiguity_margin=1.)
        if not hit and not detail['ambiguous'] and scales != SCALES:
            expanded = {'source': detail['source']}
            hit = locate_template(frame, patch, REGIONS[name], threshold, SCALES[1:],
                                  evidence=expanded, ambiguity_margin=1.)
            if hit or expanded['ambiguous'] or (expanded['score'] or -1.) > (detail['score'] or -1.):
                detail = expanded
        if evidence is not None:
            evidence.append(detail)
        if detail['ambiguous']:
            raise IconError('同一图标出现多个候选，请缩小框选范围或关闭遮挡。')
        if require_first and i == 0 and not hit:
            raise IconError('独立截图未匹配新图标，请等待画面稳定后重新截图。')
        if hit:
            if any(not aligned(other[1], hit[1]) for other in hits):
                raise IconError('多个图标版本指向不同位置，请检查并删除错误版本。')
            hits.append(hit)
    return (hits[0] if require_first else max(hits)) if hits else None


def compatible(custom, default):
    if custom and default and not aligned(custom[1], default[1]):
        raise IconError('内置图标与自定义位置冲突，请重新框选或删除错误版本。')
    return custom or default


def list_bands(area):
    """Recover visible rows independently of badges, avatars and friend count."""
    light = cv2.inRange(area, (180, 210, 225), (255, 255, 255)) > 0
    bands = (light[:, 170:385].mean(axis=1) > .55).astype(np.uint8)
    bands = cv2.morphologyEx(bands[:, None], cv2.MORPH_CLOSE, np.ones((5, 1), np.uint8))
    return light, np.flatnonzero(np.diff(np.r_[0, bands[:, 0], 0])).reshape(-1, 2)


def companion(helper, frame, name):
    custom = version_hit(frame, name, helper.icons.versions(name)) if helper.icons else None
    info = {}
    fixed = locate_template(frame, builtin(helper, name), REGIONS[name], THRESHOLDS[name],
                            SCALES, evidence=info, ambiguity_margin=1.)
    if info['ambiguous']:
        raise IconError(f'{LABELS[name]}存在多个候选，请先关闭遮挡。')
    return compatible(custom, fixed)


def check_scene(frame, name, box):
    """Independent context for custom targets whose coordinates can drive input."""
    x, y = center(box)
    if name == 'return_garden':
        sky = frame[430:1380:6, 50:800:6].astype(np.int16)
        if abs(x - FARM_SIZE[0]//2) > 130 or (sky[:, :, 0] > sky[:, :, 2] + 35).mean() < .35:
            raise IconError('尚未确认星空背景和底部中央按钮，请回到星空主页。')
    elif name in ('countdown_clock', 'harvest_label'):
        # Both sit in a light popup, unlike the order timer or the crop bar.
        area = frame[max(0, y-39):y+21, max(0, x-34):x+80]
        if cv2.inRange(area, (120, 175, 192), (255, 255, 255)).mean() < 255*.32:
            raise IconError('请打开对应的作物气泡，避开遮挡、倒计时数字和其他图标。')
        if name == 'countdown_clock' and x + 93 > COUNTDOWN_ROI[2]:
            raise IconError('时钟右侧没有足够空间读取数字，请露出完整倒计时。')


def verify_page(helper, frame, name, box):
    check_scene(frame, name, box)
    if name == 'go_space':
        bottom = cv2.resize(frame, FRIEND_SIZE, interpolation=cv2.INTER_AREA)
        if not (companion(helper, bottom, 'backpack') or companion(helper, bottom, 'friends_button')):
            raise IconError('未确认自家花园底部按钮，请露出背包或好友按钮。')
        return
    if name == 'return_garden' or name == 'countdown_clock':
        return
    if name in ('basket', 'harvest_label'):
        other = 'basket' if name == 'harvest_label' else 'harvest_label'
        if not companion(helper, frame, other):
            raise IconError(f'请在成熟作物面板同时露出「{LABELS[other]}」。')
        return
    if name in ('panel', 'close'):
        # Preview must satisfy exactly the same paired geometry as production.
        from .garden_orders import OrderVision
        class PreviewIcons:
            def versions(self, key):
                if key == name:
                    l, t, r, b = box
                    return [frame[t:b, l:r].copy()]
                return helper.icons.versions(key)
        orders = OrderVision(helper.asset_dir.parent / 'orders', icons=PreviewIcons())
        layout = orders.detect_panel(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        if not layout or not aligned(box, getattr(layout, 'title' if name == 'panel' else 'close')):
            raise IconError('未确认订单标题、关闭按钮及列表布局，请居中框选完整目标并露出另一处锚点。')
        return
    x, y = center(box)
    if name == 'return_home':
        row = helper.return_home_row(frame)
        if row and row[2] >= 2 and .1*row[1] < row[0]-y < 1.45*row[1] and box[3] <= row[0]:
            if helper.match(frame, 'large_scissors')[0] < .80:
                return
        raise IconError('请打开好友花园，关闭剪刀弹层，框选好友栏右上方的回家按钮。')
    if name == 'backpack':
        hit = companion(helper, frame, 'friends_button')
        span = box[2]-box[0]
        if hit and hit[1][0] >= box[2] and center(hit[1])[0]-box[2] <= 1.35*span and abs(center(hit[1])[1]-y) <= span*.45:
            return
        raise IconError('请露出好友按钮，框选它左侧完整的背包。')
    if name == 'friends_button':
        hit = companion(helper, frame, 'backpack')
        if hit:
            left, top, right, bottom = hit[1]
            span = right-left
            if right <= box[0] and x-right <= 1.35*span and abs(y-(top+bottom)//2) <= span*.45:
                return
        raise IconError('请打开自己的花园，露出背包和右侧好友按钮，关闭所有面板。')
    # List actions use an offset from the title. Verify that offset independently
    # against the light row backgrounds and their orange visit buttons.
    dx, dy = x-314, y-393
    if abs(dx) <= 30 and -390 <= dy <= 172:
        rows = frame[550+dy:1250+dy, 40+dx:590+dx]
        _, edges = list_bands(rows)
        if len(edges) >= 2 and 20 <= edges[0, 0] <= 42 and 111 <= edges[1, 0]-edges[0, 0] <= 134:
            if all(98 <= end-start <= 120 and cv2.inRange(
                    rows[start+55:start+90, 425:535], (45, 110, 200), (175, 215, 255)).mean() > .30*255
                   for start, end in edges[:2]):
                return
    raise IconError('请在好友列表顶部露出两行拜访按钮，居中框选完整标题。')


def find_icon(helper, frame, name, versions, evidence=None, *, require_first=False):
    best = version_hit(frame, name, versions, evidence, require_first=require_first)
    if not best:
        return None
    verify_page(helper, frame, name, best[1])
    return best


def preview(helper, frames, name, box, versions):
    if len(frames) != 2 or frames[0] is frames[1]:
        raise IconError('需要两张独立截图。')
    left, top, right, bottom = box
    x, y, r, b = REGIONS[name]
    if not (x <= left < right <= r and y <= top < bottom <= b):
        raise IconError('请在虚线范围内框选目标图标。')
    patch = frames[0][top:bottom, left:right].copy()
    check_patch(name, patch)
    if any(np.array_equal(patch, other) for other in versions):
        raise IconError('已经保存了这个版本。')
    for frame in frames:
        hit = find_icon(helper, frame, name, [patch, *versions], require_first=True)
        if not hit or not aligned(box, hit[1]):
            raise IconError('两帧未能在同一位置唯一确认图标，请等待画面稳定后重新截图。')
        helper.check_builtin_conflict(frame, name, hit[1])
    return patch, hit
