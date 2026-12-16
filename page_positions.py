"""Device coordinate conversion and per-page visual anchor storage."""
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

REFERENCE_SIZE = (1260, 2844)
PAGE_NAMES = {
    'farm': '我的花园', 'farm_seedbar': '作物栏', 'garden_orders': '花园订单', 'star_search': '星空寻友',
    'friend_garden': '好友花园', 'friend_fast_region': '好友花园识别范围', 'friend_list': '好友列表', 'friend_entry': '好友列表入口',
    'douyin_comments': '抖音评论或消息', 'friend_crop_probe': '好友单株预筛位置',
}

# Historical logs only stored 16 characters of the digest. A matching
# observation can suggest a legacy preview, never authorize its use.
_LEGACY_ENDPOINT = r'[A-Za-z0-9._-]+:\d{1,5}'
_LEGACY_IDENTITY_LINE = re.compile(
    r'^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) 无线重连｜'
    rf'(?:任务目标 (?P<task>{_LEGACY_ENDPOINT})｜原手机 |手动检查 (?P<manual>{_LEGACY_ENDPOINT})｜|'
    rf'{_LEGACY_ENDPOINT}｜[\d.]+ 秒｜已接回 {_LEGACY_ENDPOINT} → '
    rf'(?P<adopted>{_LEGACY_ENDPOINT})｜截图 \d+×\d+｜)'
    r'UDID 指纹 (?P<fingerprint>[a-f0-9]{16})$'
)


def legacy_farm_calibration_records(directory, fingerprint, size):
    """Offer records with contemporaneous, non-conflicting identity evidence."""
    if not isinstance(fingerprint, str) or not re.fullmatch(r'[a-f0-9]{64}', fingerprint):
        return []
    directory = Path(directory)
    observed = {}
    for name in ('assistant.log.1', 'assistant.log'):
        try:
            with (directory / 'logs' / name).open('rb') as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 6 * 1024 * 1024))
                lines = stream.read(6 * 1024 * 1024).decode('utf-8', errors='replace').splitlines()
        except OSError:
            continue
        for line in lines:
            match = _LEGACY_IDENTITY_LINE.fullmatch(line)
            if match is None:
                continue
            endpoint = match['task'] or match['manual'] or match['adopted']
            try:
                when = datetime.fromisoformat(match['time'])
            except ValueError:
                continue
            observed.setdefault(endpoint, []).append((when, match['fingerprint']))
    records = []
    for endpoint, events in observed.items():
        if {prefix for _, prefix in events} != {fingerprint[:16]}:
            continue
        path = Path(directory) / 'page_positions' / (
            hashlib.sha256(f'{endpoint}|{size}|farm'.encode()).hexdigest() + '.json')
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime)
            if not any(0 <= (modified - when).total_seconds() <= 600 for when, _ in events):
                continue
            record = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, OverflowError):
            continue
        if isinstance(record, dict) and ('confirmed_board' in record or 'farm_outfit_profiles' in record):
            records.append((modified, record))
    return [value for _, value in sorted(records, key=lambda item: item[0], reverse=True)]


def map_point(point, source, target):
    x, y = point
    width, height = source
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError(f'坐标 {point} 超出识别画面 {source}。')
    return (min(target[0] - 1, round(x * target[0] / width)),
            min(target[1] - 1, round(y * target[1] / height)))


class PagePositions:
    def __init__(self, directory, device, size, page, *, log=None):
        self.log, self.page = log, page
        self.context = f'{PAGE_NAMES.get(page, page)}（{size[0]}×{size[1]}）'
        key = hashlib.sha256(f'{device}|{size}|{page}'.encode()).hexdigest()
        self.path = Path(directory) / 'page_positions' / (key + '.json')
        self.reload()
        if not self.values and self.log is not None:
            hints = {
                'friend_entry': '若无法确认，请在手机上返回自己的花园后重试好友采集。',
                'friend_crop_probe': '请打开好友花园并使用「设置预筛位置」。',
                'friend_fast_region': '若无法确认，请打开好友花园、关闭弹层后使用「框选识别范围」。',
            }
            hint = hints.get(page, '若无法确认，请在手机上打开对应页面后使用「重新识别页面位置」。')
            self.log(f'{self.context}：没有已保存的页面位置，将根据当前手机画面定位。{hint}')

    def reload(self):
        self.values = {}
        try:
            values = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(values, dict):
                self.values = values
        except (OSError, ValueError):
            pass

    def box(self, name):
        box = self.values.get(name)
        if (isinstance(box, list) and len(box) == 4 and
                all(type(value) is int for value in box) and
                0 <= box[0] < box[2] and 0 <= box[1] < box[3]):
            return tuple(box)
        return None

    def save(self, *, replace=False, **boxes):
        updated = {} if replace else self.values.copy()
        if replace and self.page == 'farm' and 'farm_outfit_profiles' in self.values:
            # Force re-detection replaces transient positions, not the user's
            # separately confirmed outfit calibrations for this viewport.
            updated['farm_outfit_profiles'] = self.values['farm_outfit_profiles']
        updated.update({name: list(box) for name, box in boxes.items()})
        self._write(updated)

    def clear_runtime_tray(self):
        """Called under FarmRunLock. Never reconstruct a damaged or missing record."""
        if self.page != 'farm_seedbar':
            raise ValueError('只能清除作物栏的自动定位缓存。')
        try:
            current = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            self.values = {}
            return False
        except ValueError as exc:
            raise ValueError('定位文件无法解析，未更改原文件。') from exc
        if not isinstance(current, dict):
            raise ValueError('定位文件格式异常，未更改原文件。')
        self.values = current
        if 'runtime_tray' not in current:
            return False
        self._write({k: v for k, v in current.items() if k != 'runtime_tray'})
        return True

    def _write(self, updated):
        if updated == self.values:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                                             delete=False) as stream:
                pending = Path(stream.name)
                json.dump(updated, stream)
            os.replace(pending, self.path)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        first_save = not self.values
        self.values = updated
        if first_save and self.log is not None:
            self.log(f'{self.context}：已识别并保存首批页面定位信息。')


class PreviewPositions:
    """Frozen inputs for a read-only probe, even if a live recognizer calls save()."""
    def __init__(self, positions):
        values = getattr(positions, 'values', None)
        self.values = values.copy() if isinstance(values, dict) else {}

    box = PagePositions.box

    def save(self, **kwargs):
        pass


def around(box, padding, size):
    left, top, right, bottom = box
    return (max(0, left - padding), max(0, top - padding),
            min(size[0], right + padding), min(size[1], bottom + padding))


def locate_template(frame, template, region, threshold, scales=(1.,), *, evidence=None, ambiguity_margin=.035):
    """Find a distinct match within a bounded search region."""
    left, top, right, bottom = region
    roi = frame[top:bottom, left:right]
    if evidence is not None:
        evidence.update(roi=region, threshold=threshold, score=None, box=None,
                        accepted=False, ambiguous=False)
    if not roi.size:
        return None
    hits = []
    for scale in scales:
        factors = scale if isinstance(scale, tuple) else (scale, scale)
        candidate = template if factors == (1, 1) else cv2.resize(
            template, None, fx=factors[0], fy=factors[1], interpolation=cv2.INTER_LINEAR)
        height, width = candidate.shape[:2]
        if height > roi.shape[0] or width > roi.shape[1]:
            continue
        scores = cv2.matchTemplate(roi, candidate, cv2.TM_CCOEFF_NORMED)
        for _ in range(2):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            box = (x + left, y + top, x + left + width, y + top + height)
            if evidence is not None and (evidence['score'] is None or score > evidence['score']):
                evidence.update(score=score, box=box)
            if score < threshold:
                break
            hits.append((score, box))
            scores[max(0, y-height//2):y+height//2+1, max(0, x-width//2):x+width//2+1] = -1
    if not hits:
        return None
    score, box = max(hits)
    x, y = (box[0]+box[2])/2, (box[1]+box[3])/2
    for other_score, other in hits:
        if other_score >= score - ambiguity_margin and not (
                abs(x - (other[0]+other[2])/2) <= (box[2]-box[0])/2 and
                abs(y - (other[1]+other[3])/2) <= (box[3]-box[1])/2):
            if evidence is not None:
                evidence['ambiguous'] = True
            return None
    if evidence is not None:
        evidence.update(score=score, box=box, accepted=True)
    return score, box


def normalized(image, size):
    if image.size == size:
        return image
    return image.resize(size, Image.Resampling.LANCZOS)
