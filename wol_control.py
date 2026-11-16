"""Cross-process exclusion between placement monitoring and legacy WOL toggles."""
from pathlib import Path
import os


class WolControlLock:
    def __init__(self, folder):
        self.path = Path(folder) / 'wol_control.lock'
        self.file = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open('a+b')
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError('WOL 正由其他任务控制；移动监听期间暂停种植悬浮窗开关，请先停止监听。') from exc
        self.file = handle
        return self

    def close(self):
        if self.file:
            # Closing the descriptor also releases the OS lock after a crash.
            self.file.close()
            self.file = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.close()
