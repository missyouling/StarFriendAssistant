"""Opt-in, bounded observer for farm frames. No Tk, HDC or persistence here."""
from collections import Counter, deque
from dataclasses import dataclass, replace
from functools import wraps
from io import BytesIO
from threading import Event, Lock
import time
import weakref

from PIL import Image, ImageDraw

from .friend_icons import FARM_SIZE


GOOD = '#39e39a'
BAD = '#ff647c'
CACHED = '#ffd454'
SEARCH = '#4fb8ff'
PROPOSED = '#c088ff'
PENDING = '#ffad58'
INPUT = '#ff72bb'
SUBJECT = {'garden_board': '地块', 'seed_tray': '作物栏'}
_active = None


def observing():
    return _active is not None


def observe(callback):
    """Fail open for the phone task, even if an optional preview breaks."""
    @wraps(callback)
    def emit(*args, **kwargs):
        try:
            feed = _active
            if feed is not None:
                return callback(feed, *args, **kwargs)
        except Exception:
            return None
    return emit


@dataclass(frozen=True)
class Mark:
    kind: str
    coords: tuple
    color: str
    number: int = 0


@dataclass(frozen=True)
class Frame:
    number: int
    image: Image.Image
    captured: float
    caption: str
    marks: tuple = ()
    details: tuple = ()


@dataclass(frozen=True)
class ModelResult:
    frame: int
    label: str
    began: float
    png: bytes = b''
    box: tuple = ()
    reason: str = '正在启动本地模型'
    elapsed: float = 0
    status: str = 'pending'


class Feed:
    """One active session; no queues of screenshots and no locks held during rendering."""

    def __init__(self):
        self.lock = Lock()
        self.closed = Event()
        self.frames = 0
        self.current = self.model = None
        self.original = self.layout = None
        self.timeline = deque(maxlen=36)
        self.arrivals = deque(maxlen=10)
        self.stats = Counter()
        self.revision = 0
        self.seen = set()

    def start(self):
        global _active
        _active = self

    def close(self):
        global _active
        if _active is self:
            _active = None
        self.closed.set()
        with self.lock:
            self.original = self.current = self.model = None
            self.timeline.clear()

    def note(self, message):
        self.revision += 1
        self.timeline.appendleft(time.strftime('%H:%M:%S') + '  ' + message)

    def read(self):
        with self.lock:
            age = time.monotonic() - self.arrivals[-1] if self.arrivals else 0
            span = self.arrivals[-1] - self.arrivals[0] if self.arrivals else 0
            fps = (len(self.arrivals)-1)/span if span > 0 and age < 3 else 0.
            return self.current, self.model, self.stats.copy(), tuple(self.timeline), fps

    def push(self, image, caption):
        # FarmRunner treats captures as immutable. A copy isolates both Tk and offline workers.
        now = time.monotonic()
        private = image.copy()
        with self.lock:
            if self.closed.is_set():
                return
            self.frames += 1
            self.seen.clear()
            self.layout = None
            self.arrivals.append(now)
            self.original = weakref.ref(image)
            self.current = Frame(self.frames, private, now, caption)
            self.revision += 1
            return self.current

    def matches(self, image):
        return self.original is not None and self.original() is image and image is not None

    def add(self, image, message, marks=(), key=None, source='', success=False):
        with self.lock:
            if self.closed.is_set():
                return
            if not self.matches(image):
                # A completed batch can refer back to its initial target, not the new screenshot.
                if key and key[0] == 'action':
                    self.note('前帧 · ' + message)
                return
            frame = self.current
            if key is not None and key not in self.seen:
                self.seen.add(key)
                if key[0] != 'action':
                    self.stats['decisions'] += 1
                if success and source != 'model_confirmation':
                    self.stats['cache' if source.endswith('_cache') else 'normal'] += 1
            self.current = replace(frame, marks=tuple(dict.fromkeys(frame.marks + tuple(marks)))[-100:],
                                   details=(frame.details + (message,))[-6:])
            self.note(f'#{frame.number}  {message}')


@observe
def capture(feed, image, phase, elapsed):
    from .farm import PHASE_LABELS
    feed.push(image, f'{PHASE_LABELS.get(phase, phase)} · 取帧 {elapsed * 1000:.0f} ms')


@observe
def track_layout(feed, image, layout):
    with feed.lock:
        if feed.matches(image):
            feed.layout = layout


@observe
def anchor(feed, image, vision, name, status):
    if status == 'unknown':
        return
    info = vision.icon_evidence.get(name)
    if info and info.get('accepted') and info.get('box'):
        from .friend_icons import LABELS
        feed.add(image, f"OpenCV · {LABELS[name]} · {info['source']} {info['score']:.3f}",
                 [Mark('box', tuple(info['box']), GOOD)])


@observe
def tap(feed, image, point, count=1, reference=FARM_SIZE):
    if reference != FARM_SIZE:
        from .page_positions import map_point
        point = map_point(point, reference, FARM_SIZE)
    feed.add(image, f'触摸回执 ×{count}', [Mark('tap', tuple(point), INPUT)])


@observe
def ocr_box(feed, image, box):
    feed.add(image, 'OCR · 读取倒计时数字', [Mark('box', box, SEARCH)])


@observe
def problem(feed, image, reason):
    feed.add(image, '未通过 · ' + str(reason).split('\n')[0][:100])


def diamonds(points, pitch, color):
    return tuple(Mark('grid', (*point, *pitch), n) for n, point in enumerate(points, 1))


@observe
def decision(feed, image, entry, elapsed=None):
    from .farm import decision_line
    status, stage = entry['status'], entry['stage']
    source = entry.get('source', '')
    failed = status in ('unknown', 'not_found', 'overlay_conflict', 'blocked')
    color = BAD if failed else CACHED if source.endswith('_cache') else GOOD
    if status in ('dispatching', 'sent'):
        color = PENDING
    label = ('OCR' if status == 'growing' else 'HDC' if stage == 'action' else
             '本地模型' if source == 'model_confirmation' else '视觉')
    detail = f'{label} · {decision_line(entry)}'
    if entry.get('batch'):
        detail += ' · ' + entry['batch']
    if elapsed is not None:
        detail += f' · {elapsed:.0f} ms'
    if entry.get('crop'):
        detail += ' · ' + entry['crop']
    if entry.get('remaining_seconds') is not None:
        h, rem = divmod(int(entry['remaining_seconds']), 3600)
        detail += f' · {h:02}:{rem//60:02}:{rem%60:02}'
    if entry.get('ambiguous'):
        detail += ' · 多处候选'
    if entry.get('detail'):
        detail += ' · ' + entry['detail']
    if entry.get('cache_rejected'):
        detail += ' · 缓存排除：' + entry['cache_rejected']['reason']
    if status == 'not_found' and not entry.get('ambiguous'):
        detail += ' · 未达到匹配条件'
    if status == 'unknown':
        detail += ' · 页面锚点不唯一或未命中' if stage == 'page' else ' · 未确认唯一面板'
    marks = []
    if entry.get('roi'):
        marks.append(Mark('box', tuple(entry['roi']), SEARCH))
    if entry.get('box'):
        marks.append(Mark('box', tuple(entry['box']), BAD if source == 'timer_recheck' else color))
    if entry.get('point') is not None and status not in ('verified', 'sent'):
        marks.append(Mark('point', tuple(entry['point']), color))
    if status == 'grid':
        points = entry.get('points', ())
        detail += f" · {len(points or entry.get('cells', ()))} 块"
        with feed.lock:
            layout = feed.layout if feed.matches(image) else None
        if layout:
            points = points or [layout.point(*cell) for cell in entry.get('cells', ())]
            marks.extend(diamonds(points, (layout.dx, layout.dy), color))
        elif points:
            marks.extend(Mark('point', tuple(point), color) for point in points)
    feed.add(image, detail, marks, (stage, status), source, not failed and stage != 'action')


@observe
def model_observer(feed, image, subject, fallback):
    with feed.lock:
        if not feed.matches(image):
            return None
        number = feed.current.number

    def publish(result, event):
        with feed.lock:
            if feed.closed.is_set():
                return
            if event == 'start':
                feed.stats['requests'] += 1
            elif event == 'response':
                feed.stats['responses'] += 1
                feed.stats['candidates'] += int(bool(result.box))
                feed.stats['ms'] += result.elapsed
            elif event == 'decision' and result.status == 'accepted' and result.box:
                feed.stats['accepted'] += 1
                feed.stats['rescued'] += int(fallback)
            if not feed.model or result.frame >= feed.model.frame:
                feed.model = result
            feed.note(f'#{result.frame}  模型 · {result.label} · {result.reason}')

    return Observer(number, subject, publish)


class Observer:
    """The exact encoded crop and coordinates used by propose_box. Never stores keys or prompts."""

    def __init__(self, number, subject, publish):
        self.publish = publish
        self.result = ModelResult(number, SUBJECT[subject], time.monotonic())
        self.emit('loading')

    def emit(self, event, **updates):
        self.result = replace(self.result, **updates)
        try:
            self.publish(self.result, event)
        except Exception:
            pass

    def start(self, subject, png, size):
        self.emit('start', png=png, began=time.monotonic(), reason='请求已发起，等待模型')

    def response(self, png, kind, normalized=None, pixels=None):
        reason = {'box': '已返回候选框，等待结构复核', 'error': '模型请求失败', 'empty': '未返回候选框',
                  'invalid': '候选框无效'}.get(kind, '响应异常')
        self.emit('response', box=tuple(pixels or ()), elapsed=1000*(time.monotonic()-self.result.began),
                  status='pending' if kind == 'box' else 'rejected', reason=reason)

    def decision(self, status, reason):
        if self.result.status == 'pending':
            self.emit('decision', status=status, reason=reason)


def render(frame, width, height):
    """Project the same virtual coordinates used by FarmRunner onto this frame, never another."""
    image = frame.image.copy()
    image.thumbnail((max(width, 1), max(height, 1)), Image.Resampling.BILINEAR)
    sx, sy = image.width/FARM_SIZE[0], image.height/FARM_SIZE[1]
    draw = ImageDraw.Draw(image)
    for mark in frame.marks:
        coords = [round(x*(sy if i % 2 else sx)) for i, x in enumerate(mark.coords)]
        x, y = coords[:2]
        if mark.kind == 'grid':
            a, b = coords[2:]
            draw.polygon([(x-a, y), (x, y-b), (x+a, y), (x, y+b)], outline=mark.color, width=2)
            draw.text((x, y), str(mark.number), fill='white', anchor='mm', stroke_width=1, stroke_fill='black')
        elif mark.kind == 'box':
            draw.rectangle(coords, outline=mark.color, width=2)
        elif mark.kind == 'tap':
            draw.line((x-10, y, x+10, y), fill=mark.color, width=3)
            draw.line((x, y-10, x, y+10), fill=mark.color, width=3)
        else:
            draw.ellipse((x-6, y-6, x+6, y+6), outline=mark.color, width=3)
    return image


def render_crop(result, width, height):
    with Image.open(BytesIO(result.png)) as original:
        image = original.convert('RGB')
    if result.box:
        ImageDraw.Draw(image).rectangle(result.box, outline=PROPOSED, width=4)
    image.thumbnail((max(1, width), max(1, height)), Image.Resampling.BILINEAR)
    return image


def baseline(frame, assets, subject):
    """Built-in paths only, with new per-image vision and no positions or device."""
    from .farm import FarmVision, FarmStopped
    start = time.monotonic()
    vision = FarmVision(assets)
    image = frame.image
    if image.height <= image.width:
        raise ValueError('请选择竖屏游戏截图。')
    marks, passed = (), False
    try:
        pixels = vision.bgr(image)
        if subject == 'seed_tray':
            score = vision.seedbar_score(pixels, use_cache=False)
            area = vision.seedbar_box(image)
            passed = bool(area and score >= .72)
            detail = f'作物栏 {score:.3f} / 0.72 · ' + ('图标行已定位' if passed else '未确认边界和图标行')
            box = area or vision.seedbar_evidence.get('box')
            if box:
                marks = (Mark('box', box, GOOD if passed else BAD),)
        else:
            if not vision.is_garden_frame(pixels):
                raise ValueError('未确认自家花园，请关闭遮挡后再试')
            layout = vision.board_layout(image)
            plots, unclear = vision.detect_grid(image, allow_uncertain=True, layout=layout)
            passed = bool(plots) and not unclear
            detail = f'确认 {len(plots)} 块 · 待复核 {len(unclear)} 块'
            for cells, color in ((plots, GOOD), (unclear, PENDING)):
                marks += diamonds([layout.point(*cell) for cell in cells], (layout.dx, layout.dy), color)
    except (FarmStopped, ValueError) as exc:
        detail = str(exc)
    ms = (time.monotonic()-start)*1000
    return replace(frame, marks=marks, details=(f'常规 · {ms:.0f} ms · {detail}',),
                   caption='单帧 · 内置常规识别（无缓存）'), passed


def compare(frame, assets, data, subject, stop, publish):
    """Separate, user-requested analysis. No fallback to an unverified local port."""
    from .farm import FarmVision, FarmStopped
    from .local_model_install import installed, model_endpoint
    from .seedbar_calibration import suggest_tray, propose_garden_board, refine_tray, verified_tray, tray_has_icon_row
    if not installed(data):
        raise ValueError('本地模型未安装。请先在运行选项下载；不会自动下载。')
    image = frame.image
    if stop.is_set():
        return
    observer = Observer(frame.number, subject, publish)
    try:
        with model_endpoint(data, stop, lambda _: None, preview=True) as (port, key):
            if not key or stop.is_set():
                raise ValueError('本地模型不可用或已取消。')
            options = dict(port=port, key=key, trace=observer)
            if subject == 'seed_tray':
                view = image.convert('RGB').resize(FARM_SIZE, Image.Resampling.LANCZOS)
                box = suggest_tray(view, **options)
            else:
                box = propose_garden_board(image, **options)
        if stop.is_set() or not box:
            return
        vision = FarmVision(assets)
        if subject == 'seed_tray':
            pixels = vision.bgr(image)
            tray = verified_tray(pixels, box)
            if tray is None or not tray_has_icon_row(pixels, tray):
                tray = refine_tray(pixels, box)
            if tray is None:
                reason = '边框或多图标行未通过'
            elif vision.basket_position(image) is not None or vision.countdown_popup_score(image) >= .80:
                reason = '收获篮或倒计时遮挡'
            else:
                reason = '单帧结构通过，仍需新截图复核'
        else:
            choices, narrowed = vision.preview_layouts(image, box)
            reason = (f'缩小到 {len(choices)} 组网格，仍需人工和新帧复核' if narrowed else
                      '候选没有缩小网格范围' if choices else '无可靠网格')
        observer.decision('compared', reason + ' · 不写校准')
    except FarmStopped as exc:
        observer.decision('rejected', str(exc))
    except (OSError, ValueError) as exc:
        observer.decision('error', str(exc))
        raise
