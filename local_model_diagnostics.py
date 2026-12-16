"""Optional local evidence for one vision-model call. Never participates in recognition."""
import io
import json
import re
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageDraw


KEEP = 30
_entry = re.compile(r'\d{8}T\d{12}Z_(?:garden_board|seed_tray)_[a-f0-9]{12}')
_files = {'input.png', 'candidate.png', 'result.json', 'result.tmp'}
_lock = threading.Lock()


def _plain(path):
    return not (path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0)
                & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))


def _prune(root):
    entries = sorted(p for p in root.iterdir() if _entry.fullmatch(p.name) and _plain(p) and p.is_dir())
    for old in entries[:-KEEP]:
        items = list(old.iterdir())
        if all(item.name in _files and _plain(item) and item.is_file() for item in items):
            for item in items:
                item.unlink()
            old.rmdir()


class ModelTrace:
    """No directory until propose_box really sends a request. No prompts, tokens or raw replies."""

    def __init__(self, data, enabled, log, *, observer=None):
        self.observer = observer
        self.root = Path(data) / 'local_model_diagnostics' if enabled and data is not None else None
        self.enabled = enabled
        self.log = log
        self.folder = None
        self.info = {}

    def __enter__(self):
        return self

    def __exit__(self, exc, _value, _tb):
        if self.observer:
            self.observer.decision('error' if exc else 'rejected',
                                   '操作中断，未完成复核' if exc else '未发起请求或未完成复核')
        if self.folder and self.info.get('status') == 'pending':
            self.decision('error' if exc else 'rejected',
                          self.info.get('pending_reason', '操作中断，未完成复核') if exc else '未完成采纳')
        return False

    def options(self):
        return {'trace': self} if self.enabled or self.observer else {}

    def _save(self):
        tmp = self.folder / 'result.tmp'
        tmp.write_text(json.dumps(self.info, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(self.folder / 'result.json')

    def start(self, subject, png, size):
        if self.observer:
            self.observer.start(subject, png, size)
        if self.root is None or subject not in ('garden_board', 'seed_tray'):
            return
        try:
            with _lock:
                self.root.mkdir(parents=True, exist_ok=True)
                if not _plain(self.root):
                    return
                stamp = datetime.now(timezone.utc)
                folder = self.root / (stamp.strftime('%Y%m%dT%H%M%S%fZ') + '_' + subject + '_' + uuid4().hex[:12])
                folder.mkdir()
                self.folder = folder
                self.info = dict(subject=subject, utc=stamp.isoformat(), input_size=list(size),
                                 model_response='pending', box_0_1000=None, box_input_pixels=None,
                                 status='pending', reason='正在等待本机模型响应')
                (folder / 'input.png').write_bytes(png)
                # With no candidate, the marked copy explicitly contains no rectangle.
                self._mark(png, None, 'NO BOX')
                self._save()
                _prune(self.root)
            self.log(f'本地模型诊断：{folder}')
        except Exception:
            # A disk/permission/codec failure cannot change a model result or stop a task.
            self.folder = None

    def _mark(self, png, box, caption):
        with Image.open(io.BytesIO(png)) as source:
            marked = source.convert('RGB')
        draw = ImageDraw.Draw(marked)
        if box is not None:
            w, h = marked.size
            coords = [max(0, min(edge, (w if i % 2 == 0 else h)-1)) for i, edge in enumerate(box)]
            draw.rectangle(coords, outline=(255, 156, 0), width=3)
        draw.rectangle((0, 0, min(marked.width-1, 98), min(marked.height-1, 13)), fill='black')
        draw.text((2, 1), caption, fill='white')
        marked.save(self.folder / 'candidate.png')

    def response(self, png, kind, normalized=None, pixels=None):
        if self.observer:
            self.observer.response(png, kind, normalized, pixels)
        if self.folder is None:
            return
        try:
            self.info.update(model_response=kind, box_0_1000=normalized, box_input_pixels=pixels)
            if kind == 'box':
                self._mark(png, pixels, 'MODEL BOX')
                self.info.update(reason='已取得候选框，等待程序复核', pending_reason='候选框未完成程序复核')
            else:
                reasons = {'empty': '模型未给出候选框', 'invalid': '模型返回的框格式、范围或顺序无效',
                           'error': '本机模型请求失败或响应无法解析'}
                self.info.update(status='error' if kind == 'error' else 'rejected', reason=reasons[kind])
            self._save()
        except Exception:
            pass

    def decision(self, status, reason):
        if self.observer:
            self.observer.decision(status, reason)
        if self.folder is None or self.info.get('status') != 'pending':
            return
        try:
            self.info.update(status=status, reason=reason)
            if status == 'pending':
                self.info['pending_reason'] = reason
            else:
                self.info.pop('pending_reason', None)
            self._save()
        except Exception:
            pass
