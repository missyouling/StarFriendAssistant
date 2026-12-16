"""Local model suggestions and current-frame verification for the seed bar."""
import base64
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path
from http.client import HTTPConnection, HTTPException

import cv2
import numpy as np
from PIL import Image


def propose_seedbar(image, **endpoint):
    return propose_box(image, 'seed_tray',
                       'Find the horizontal scrollable seed selection tray with evenly spaced plant icons. '
                       'Ignore all labels and numbers below the icons. Bound the full outer frame. ', **endpoint)


def propose_garden_board(image, **endpoint):
    # Use the garden search band from the current full-resolution capture.
    # Removing the header and bottom navigation gives the model more detail per tile.
    top = round(image.height * 700 / 1920)
    bottom = round(image.height * 1800 / 1920)
    view = image.crop((0, top, image.width, bottom))
    view.thumbnail((426, 620), Image.Resampling.LANCZOS)
    box = propose_box(view, 'garden_board',
                      'Locate the large continuous brown diamond grid of farming tiles, along with the soil under all the plants. '
                      'The platform may be cut off at the sides. Bound the full visible grid, including its lowest tile. '
                      'Exclude green grass, shop, order robot, road and buttons. ', **endpoint)
    if box is None:
        return None
    return tuple(top + round(edge * (bottom - top) / view.height) if i % 2 else
                 round(edge * image.width / view.width) for i, edge in enumerate(box))


def propose_box(image, subject, prompt, *, port=8080, key=None, trace=None):
    png = io.BytesIO()
    image.convert('RGB').save(png, format='PNG')
    payload = png.getvalue()
    data_url = 'data:image/png;base64,' + base64.b64encode(payload).decode('ascii')
    body = {
        'messages': [{'role': 'user', 'content': [
            {'type': 'image_url', 'image_url': {'url': data_url}},
            {'type': 'text', 'text': (
                prompt + 'Return (left, top, right, bottom) coordinates from 0 to 1000 relative to the image. '
                'If absent, obscured or uncertain, return an empty box. '
                'Return only a JSON object with the integer array field box.'
            )},
        ]}],
        'temperature': 0,
        'reasoning_effort': 'none',
        'max_tokens': 96,
        'response_format': {'type': 'json_schema', 'json_schema': {'name': subject, 'schema': {
            'type': 'object', 'properties': {'box': {'type': 'array', 'items': {'type': 'integer'}}},
            'required': ['box'], 'additionalProperties': False,
        }}},
    }
    connection = HTTPConnection('127.0.0.1', port, timeout=30)
    try:
        headers = {'Content-Type': 'application/json'}
        if key is not None:
            headers['Authorization'] = 'Bearer ' + key
        if trace is not None:
            trace.start(subject, payload, image.size)
        connection.request('POST', '/v1/chat/completions', json.dumps(body), headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f'本机模型 HTTP {response.status}')
        data = json.loads(response.read(65536))
        box = json.loads(data['choices'][0]['message']['content'])['box']
    except (HTTPException, OSError, KeyError, IndexError, TypeError, ValueError) as exc:
        if trace is not None:
            trace.response(payload, 'error')
        raise ValueError('无法读取本机模型响应。请检查运行选项中的本地模型状态。') from exc
    finally:
        connection.close()
    if (not isinstance(box, list) or len(box) != 4 or
            any(type(edge) is not int or not 0 <= edge <= 1000 for edge in box)):
        if trace is not None:
            trace.response(payload, 'empty' if box == [] else 'invalid')
        return None
    if box[0] >= box[2] or box[1] >= box[3]:
        if trace is not None:
            trace.response(payload, 'invalid')
        return None
    pixels = tuple(round(edge * image.size[index % 2] / 1000) for index, edge in enumerate(box))
    if trace is not None:
        trace.response(payload, 'box', box, pixels)
    return pixels


def suggest_tray(image, **endpoint):
    # The tray belongs to the lower part of the garden. Keep the request small
    # enough for CPU inference and keep all verification at the original scale.
    top = round(image.height * 1300 / 1920)
    view = image.crop((0, top, image.width, image.height))
    view = view.resize((426, round(view.height * 426 / view.width)), Image.Resampling.LANCZOS)
    box = propose_seedbar(view, **endpoint)
    if box is None:
        return None
    return tuple(top + round(edge * (image.height - top) / view.height) if i % 2 else
                 round(edge * image.width / view.width) for i, edge in enumerate(box))


def tray_has_icon_row(frame, box):
    """Require separated icon detail above the always-ignored harvest-count row."""
    left, top, right, bottom = box
    gap = bottom - top
    pad = round(gap * .12)
    icons = frame[top + round(gap * .15):top + round(gap * .59), left + pad:right - pad]
    if not icons.size:
        return False
    gray = cv2.cvtColor(icons, cv2.COLOR_BGR2GRAY)
    # Horizontal derivative rejects the parallel horizontal borders themselves.
    edge = np.abs(cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)) >= 64
    bands = np.flatnonzero(edge.mean(axis=0) >= .16)
    if not bands.size:
        return False
    runs = np.split(bands, np.flatnonzero(np.diff(bands) > max(3, round(gap * .09))) + 1)
    # Reject isolated ticks and require texture in at least two separate icons.
    rows = [xs for xs in runs if xs[-1] - xs[0] >= gap * .12 and len(xs) >= gap * .065]
    return len(rows) >= 2 and rows[-1][0] - rows[0][-1] >= gap * .15


def refine_tray(frame, box):
    """Search inside an approximate model box when its boundary is imprecise."""
    height, width = frame.shape[:2]
    left, top, right, bottom = box
    if not (0 <= left < right <= width and 0 <= top < bottom <= height and
            right - left >= width * .35 and height * .045 <= bottom - top <= height * .24):
        return None
    middle = slice(left + round((right - left) * .25), right - round((right - left) * .25))
    first, last = max(4, top - 30), min(height - 4, bottom + 30)
    gray = cv2.cvtColor(frame[first-4:last+4], cv2.COLOR_BGR2GRAY).astype(np.float32)
    edges = gray[4:-4] - (gray[:-8] + gray[8:]) / 2 > 12
    bright_rows = np.flatnonzero(edges[:, middle].mean(axis=1) >= .74)
    # Adjacent bright rows can belong to the same border.
    edges_start = np.r_[True, np.diff(bright_rows) > 1]
    rows = bright_rows[edges_start] if bright_rows.size else []
    matches = []
    for index, upper in enumerate(rows):
        for lower in rows[index+1:]:
            gap = lower - upper
            if not height * .045 <= gap <= height * .19:
                continue
            shared = edges[upper] & edges[lower]
            if shared[middle].mean() < .74:
                continue
            x1, x2 = np.percentile(np.flatnonzero(shared), (1, 99)).astype(int)
            tray = (int(x1), upper + first, int(x2) + 1, lower + first)
            if x2 - x1 >= width * .35 and tray_has_icon_row(frame, tray):
                matches.append(tray)
    if not matches:
        return None
    # Several upper lines can enclose the same icon row. Prefer its tightest
    # enclosure, but never guess between candidates with different lower edges.
    tray = min(matches, key=lambda candidate: (candidate[3] - candidate[1], -candidate[2] + candidate[0]))
    if any(abs(other[3] - tray[3]) > 12 for other in matches):
        return None
    confirmed = verified_tray(frame, tray)
    return confirmed if confirmed is not None and tray_has_icon_row(frame, confirmed) else None


def verified_tray(frame, box):
    """Fit two visible horizontal borders near a proposed or saved box."""
    height, width = frame.shape[:2]
    left, top, right, bottom = box
    if (not 0 <= left < right <= width or not 0 <= top < bottom <= height or
            not .35 * width <= right - left or not .045 * height <= bottom - top <= .19 * height):
        return None
    # Require simultaneous support along the tray interior, away from rounded corners.
    margin = round((right - left) * .14)
    start = max(0, left - 48)
    end = min(width, right + 48)
    first = max(4, top - 36)
    last = min(height - 4, bottom + 36)
    gray = cv2.cvtColor(frame[first-4:last+4, start:end], cv2.COLOR_BGR2GRAY).astype(np.float32)
    edges = gray[4:-4] - (gray[:-8] + gray[8:]) / 2 > 12
    middle = slice(left + margin - start, right - margin - start)
    upper = range(first, min(top + 37, last))
    lower = range(max(first, bottom - 36), last)
    strength = edges[:, middle].mean(axis=1)
    pairs = []
    for y1 in upper:
        if strength[y1-first] < .74:
            continue
        for y2 in lower:
            shared = edges[y1-first] & edges[y2-first]
            score = float(shared[middle].mean())
            if y2 - y1 >= .045 * height and score >= .74:
                distance = abs(y1 - top) + abs(y2 - bottom)
                pairs.append((score - distance * .007, y1, y2, shared))
    if not pairs:
        return None
    best, y1, y2, shared = max(pairs, key=lambda pair: pair[0])
    if any(best - score < .035 and (abs(a-y1) > 7 or abs(b-y2) > 7) for score, a, b, _ in pairs):
        return None
    x1, x2 = np.percentile(np.flatnonzero(shared), (1, 99)).astype(int) + start
    if x2 - x1 < .35 * width or y2 - y1 > .19 * height:
        return None
    return int(x1), y1, int(x2) + 1, y2


def seed_template_path(positions, crop_name):
    crop = hashlib.sha256(crop_name.encode('utf-8')).hexdigest()[:24]
    return positions.path.with_name(f'{positions.path.stem}-{crop}.png')


def save_device_seed(image, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
            image.save(stream, format='PNG')
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
