"""Local rotating logs and timestamped troubleshooting screenshots."""
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path
import uuid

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

def save_diagnostic(image, folder, label='pause'):
    folder = Path(folder) / 'farm_diagnostics'; folder.mkdir(parents=True, exist_ok=True)
    name = datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_' + label + '_' + uuid.uuid4().hex[:6] + '.jpg'
    path = folder / name
    image.convert('RGB').save(path, 'JPEG', quality=90)
    return path
