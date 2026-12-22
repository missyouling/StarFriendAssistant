"""Local model suggestions and current-frame verification for the seed bar."""
import base64
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path
from http.client import HTTPConnection, HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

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


def _parse_model_box(content):
    """容错解析视觉模型输出：标准 JSON / 代码块 / 夹带文字中的 {box:[...]}。"""
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get('text') or ''))
            else:
                parts.append(str(part))
        content = ''.join(parts)
    if not isinstance(content, str):
        raise ValueError('模型消息内容为空')
    text = content.strip()
    candidates = [text]
    fenced = re.search(r'```(?:json)?\s*([\s\S]*?)```', text, re.I)
    if fenced:
        candidates.insert(0, fenced.group(1).strip())
    candidates.extend(match.group(0) for match in re.finditer(r'\{[\s\S]*?\}', text))
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict) and 'box' in data:
            return _normalize_box(data['box'])
        if isinstance(data, list):
            return _normalize_box(data)
    match = re.search(r'"box"\s*:\s*(\[[^\]]*\])', text)
    if match:
        try:
            return _normalize_box(json.loads(match.group(1)))
        except (TypeError, ValueError):
            pass
    match = re.search(r'\[\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\]', text)
    if match:
        try:
            return _normalize_box(json.loads(match.group(0)))
        except (TypeError, ValueError):
            pass
    raise ValueError('模型响应中没有可解析的 box JSON')


def _normalize_box(box):
    if isinstance(box, list):
        out = []
        for edge in box:
            if isinstance(edge, bool):
                out.append(edge)
            elif isinstance(edge, int):
                out.append(edge)
            elif isinstance(edge, float) and edge.is_integer():
                out.append(int(edge))
            else:
                out.append(edge)
        return out
    return box


def _cloud_completion(base_url, api_key, model, data_url, prompt, subject, timeout):
    """标准 OpenAI 兼容 POST <base_url>/chat/completions，附 json_schema 降级。"""
    url = str(base_url).rstrip('/') + '/chat/completions'
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'Authorization': 'Bearer ' + str(api_key or ''),
    }
    standard_prompt = (
        prompt + 'Return (left, top, right, bottom) coordinates from 0 to 1000 relative to the image. '
        'If absent, obscured or uncertain, return an empty box. '
        'Return only a JSON object with the integer array field box.'
    )
    fallback_prompt = (
        prompt + 'Locate the requested region and output ONLY a JSON object like '
        '{"box":[left,top,right,bottom]} using integers from 0 to 1000 relative to the image. '
        'If absent, obscured or uncertain, output {"box":[]}. Do not output any explanation or markdown.'
    )

    def messages(text):
        return [{'role': 'user', 'content': [
            {'type': 'image_url', 'image_url': {'url': data_url}},
            {'type': 'text', 'text': text},
        ]}]

    base_body = {'model': str(model or ''), 'temperature': 0, 'max_tokens': 96, 'stream': False}
    schema_body = {
        **base_body,
        'messages': messages(standard_prompt),
        'response_format': {'type': 'json_schema', 'json_schema': {'name': subject, 'schema': {
            'type': 'object', 'properties': {'box': {'type': 'array', 'items': {'type': 'integer'}}},
            'required': ['box'], 'additionalProperties': False,
        }}},
    }
    fallback_body = {**base_body, 'messages': messages(fallback_prompt)}

    def post(body):
        payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
        request = Request(url, data=payload, method='POST', headers=headers)
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - 用户配置的模型地址
            raw = response.read(512 * 1024)
            status = int(getattr(response, 'status', 200) or 200)
        if status != 200:
            raise ValueError(f'云端模型 HTTP {status}')
        data = json.loads(raw.decode('utf-8', 'replace'))
        if not isinstance(data, dict):
            raise ValueError('云端模型响应格式异常')
        return data

    def content_of(data):
        choices = data.get('choices') if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            message = data.get('error') if isinstance(data, dict) else None
            raise ValueError(f'云端模型响应缺少 choices：{str(message)[:120]}')
        message = choices[0].get('message') if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise ValueError('云端模型响应缺少 message')
        return message.get('content')

    try:
        content = content_of(post(schema_body))
        # 部分兼容站忽略 response_format 返回自由文本：无法提取 box 时同样降级重试
        _parse_model_box(content)
        return content
    except HTTPError as exc:
        # 兼容站不支持 response_format / json_schema：降级严格 JSON 提示重试一次
        if exc.code in (401, 403):
            raise
    except ValueError:
        # 200 但内容不是标准 chat 结构或无法解析出 box：降级重试
        pass
    return content_of(post(fallback_body))


def propose_box(image, subject, prompt, *, port=8080, key=None, trace=None,
                base_url=None, api_key=None, model=None, timeout=None,
                fallback=None, fallbacks=None, log=None):
    """返回视觉模型候选框像素坐标；云端（base_url）或本机 llama.cpp 均兼容。

    云端：标准 OpenAI 兼容 POST <base_url>/chat/completions，附 json_schema 降级与
    容错 JSON 提取；超时/网络/解析错误统一抛 ValueError（上层安全降级，不采纳任何补救）。
    """
    png = io.BytesIO()
    image.convert('RGB').save(png, format='PNG')
    payload = png.getvalue()
    data_url = 'data:image/png;base64,' + base64.b64encode(payload).decode('ascii')
    cloud = bool(base_url)
    if trace is not None:
        trace.start(subject, payload, image.size)
    try:
        if cloud:
            wait = max(1.0, min(180.0, float(timeout or 30)))

            # Gate 14J：1 主 + N 备顺序兜底（兼容旧单 fallback 入参；不触碰种植/识别逻辑）
            chain = []

            def _push(entry, is_primary):
                if isinstance(entry, dict) and entry.get('base_url') and entry.get('api_key') \
                        and entry.get('model'):
                    chain.append({
                        'base_url': str(entry.get('base_url')),
                        'api_key': str(entry.get('api_key')),
                        'model': str(entry.get('model')),
                        'timeout': max(1.0, min(180.0, float(entry.get('timeout') or wait))),
                        'primary': is_primary,
                    })

            _push({'base_url': base_url, 'api_key': api_key, 'model': model, 'timeout': wait}, True)
            _push(fallback, False)
            if isinstance(fallbacks, (list, tuple)):
                for item in fallbacks:
                    _push(item, False)

            if not chain:
                raise ValueError('云端视觉模型配置不完整（Base URL / API Key / Model）')

            def _call(entry):
                return _parse_model_box(_cloud_completion(
                    entry['base_url'], entry['api_key'], entry['model'],
                    data_url, prompt, subject, entry['timeout']))

            box = None
            for idx, entry in enumerate(chain):
                try:
                    box = _call(entry)
                    if box == [] and len(chain) > 1:
                        raise ValueError('云端视觉模型返回空结果')
                except Exception as exc:  # noqa: BLE001 - Gate 14H/14J：主模型失败按顺序兜底
                    if idx + 1 >= len(chain):
                        raise
                    reason = str(exc)[:100] or type(exc).__name__
                    nxt = chain[idx + 1]
                    if log is not None:
                        try:
                            if entry['primary']:
                                log(f'主视觉模型调用失败（{reason}），已切换备用模型兜底：{nxt["model"]}')
                            else:
                                log(f'备用模型（{entry["model"]}）调用失败（{reason}），'
                                    f'已切换下一个备用模型兜底：{nxt["model"]}')
                        except Exception:  # noqa: BLE001 - 日志失败不影响兜底
                            pass
                    continue
                break
        else:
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
                connection.request('POST', '/v1/chat/completions', json.dumps(body), headers)
                response = connection.getresponse()
                if response.status != 200:
                    raise ValueError(f'本机模型 HTTP {response.status}')
                data = json.loads(response.read(65536))
                box = _parse_model_box(data['choices'][0]['message']['content'])
            finally:
                connection.close()
    except (HTTPError, URLError, HTTPException, OSError, KeyError, IndexError,
            TypeError, ValueError, TimeoutError) as exc:
        if trace is not None:
            trace.response(payload, 'error')
        if cloud:
            raise ValueError('无法读取云端视觉模型响应，请检查系统设置中的 Base URL / API Key / Model。') from exc
        raise ValueError('无法读取本机模型响应。请检查运行选项中的本地模型状态。') from exc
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
