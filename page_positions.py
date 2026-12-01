"""Device coordinate conversion and per-page visual anchor storage."""
import hashlib
import json
import os
import tempfile
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

REFERENCE_SIZE = (1260, 2844)


def map_point(point, source, target):
    x, y = point
    width, height = source
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError(f'坐标 {point} 超出识别画面 {source}。')
    return (min(target[0] - 1, round(x * target[0] / width)),
            min(target[1] - 1, round(y * target[1] / height)))


class PagePositions:
    def __init__(self, directory, device, size, page):
        key = hashlib.sha256(f'{device}|{size}|{page}'.encode()).hexdigest()
        self.path = Path(directory) / 'page_positions' / (key + '.json')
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
        updated.update({name: list(box) for name, box in boxes.items()})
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
        self.values = updated


def around(box, padding, size):
    left, top, right, bottom = box
    return (max(0, left - padding), max(0, top - padding),
            min(size[0], right + padding), min(size[1], bottom + padding))


def locate_template(frame, template, region, threshold, scales=(1.,)):
    """Find a distinct match within a bounded search region."""
    left, top, right, bottom = region
    roi = frame[top:bottom, left:right]
    if not roi.size:
        return None
    hits = []
    for scale in scales:
        candidate = template if scale == 1 else cv2.resize(
            template, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
        height, width = candidate.shape[:2]
        if height > roi.shape[0] or width > roi.shape[1]:
            continue
        scores = cv2.matchTemplate(roi, candidate, cv2.TM_CCOEFF_NORMED)
        for _ in range(2):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < threshold:
                break
            hits.append((score, (x + left, y + top, x + left + width, y + top + height)))
            scores[max(0, y-height//2):y+height//2+1, max(0, x-width//2):x+width//2+1] = -1
    if not hits:
        return None
    score, box = max(hits)
    x, y = (box[0]+box[2])/2, (box[1]+box[3])/2
    for other_score, other in hits:
        if other_score >= score - .035 and not (
                abs(x - (other[0]+other[2])/2) <= (box[2]-box[0])/2 and
                abs(y - (other[1]+other[3])/2) <= (box[3]-box[1])/2):
            return None
    return score, box


def normalized(image, size):
    if image.size == size:
        return image
    return image.resize(size, Image.Resampling.LANCZOS)
