"""Local rotating logs and timestamped troubleshooting screenshots."""
import logging
import os
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path
import uuid

from PIL import ImageFont


def diagnostic_chinese_font(size):
    fonts = Path(os.environ.get('WINDIR') or r'C:\Windows') / 'Fonts'
    for name in ('msyh.ttc', 'simhei.ttf', 'simsun.ttc'):
        try:
            return ImageFont.truetype(str(fonts / name), size)
        except OSError:
            continue
    return None


def draw_match_label(draw, xy, label, font, image_width, color):
    x, y = xy
    left, top, right, bottom = draw.textbbox((0, 0), label, font=font, stroke_width=1)
    x = max(-left, min(x, image_width - right))
    y = max(-top, y - bottom - 2)
    draw.text((x, y), label, font=font, fill=color, stroke_width=1, stroke_fill='black')

class AuditLog:
    def __init__(self, folder):
        folder = Path(folder); folder.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger('star-assistant.' + str(folder.resolve()))
        self.logger.setLevel(logging.INFO); self.logger.propagate = False
        if not self.logger.handlers:
            handler = RotatingFileHandler(folder / 'assistant.log', maxBytes=5_000_000,
                                          backupCount=3, encoding='utf-8', delay=True)
            handler.setFormatter(logging.Formatter('%(asctime)s.%(msecs)03d %(message)s', '%Y-%m-%d %H:%M:%S'))
            self.logger.addHandler(handler)

    def write(self, message):
        self.logger.info(message)

    def close(self):
        for handler in list(self.logger.handlers):
            handler.close()
            self.logger.removeHandler(handler)

def prune_diagnostics(folder):
    """Gate 7D：诊断图滚动清理（每用户最多 15 张 / 超过 7 天删除）。"""
    try:
        from .. import storage
        return storage.prune_diagnostics(Path(folder) / 'farm_diagnostics')
    except Exception:
        return 0


def save_diagnostic(image, folder, label='pause'):
    folder = Path(folder) / 'farm_diagnostics'; folder.mkdir(parents=True, exist_ok=True)
    name = datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_' + label + '_' + uuid.uuid4().hex[:6] + '.jpg'
    path = folder / name
    # Gate 7D：统一转存 JPEG 质量 75（原 90 体积约减半）
    image.convert('RGB').save(path, 'JPEG', quality=75)
    prune_diagnostics(Path(folder).parent)
    return path
