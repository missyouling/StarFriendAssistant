"""Keep a single controller while switching the visible desktop window."""
import ctypes
import faulthandler
import json
import logging
import os
import sys
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
import tkinter as tk
from tkinter import messagebox


MODES = ('classic', 'modern')


def prepare_windows_dpi():
    if sys.platform == 'win32':
        set_context = getattr(ctypes.windll.user32, 'SetProcessDpiAwarenessContext', None)
        if set_context is not None:
            # Establish a process default before creating any Tk windows.
            set_context(ctypes.c_void_p(-4))  # Per-monitor aware V2


def qt_platform_args():
    if sys.platform != 'win32' or os.environ.get('QT_QPA_PLATFORM'):
        return ()
    user32 = ctypes.windll.user32
    get_context = getattr(user32, 'GetThreadDpiAwarenessContext', None)
    same_context = getattr(user32, 'AreDpiAwarenessContextsEqual', None)
    if get_context is None or same_context is None:
        return ()
    get_context.restype = ctypes.c_void_p
    current = ctypes.c_void_p(get_context())
    # A manifest or host may have set a different default. Request the active
    # Windows context so Qt does not try to change an already configured process.
    for context, awareness in ((-1, 0), (-2, 1), (-3, 2)):
        if same_context(current, ctypes.c_void_p(context)):
            return ('-platform', f'windows:dpiawareness={awareness}')
    return ()


@contextmanager
def desktop_crash_log(directory):
    stream = None
    enabled = False
    try:
        folder = Path(directory) / 'logs'
        folder.mkdir(parents=True, exist_ok=True)
        stream = (folder / 'desktop-crash.log').open('a', encoding='utf-8')
        stamp = datetime.now().isoformat(timespec='milliseconds')
        stream.write(f'\n{stamp} desktop startup pid={os.getpid()}\n')
        stream.flush()
        faulthandler.enable(file=stream)
        enabled = True
    except (OSError, RuntimeError, ValueError):
        pass  # Crash logging must not add a hard requirement for startup.
    try:
        yield
    finally:
        if enabled:
            faulthandler.disable()
        if stream is not None:
            stream.close()


def load_mode(directory):
    try:
        value = json.loads((Path(directory) / 'desktop_ui.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 'classic'
    mode = value.get('mode') if isinstance(value, dict) else None
    return mode if mode in MODES else 'classic'


def store_mode(directory, mode):
    directory = Path(directory)
    target = directory / 'desktop_ui.json'
    staged = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False) as stream:
            staged = Path(stream.name)
            json.dump({'mode': mode}, stream)
        staged.replace(target)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


class DesktopSession:
    def __init__(self, controller, directory):
        self.controller = controller
        self.root = controller.root
        self.directory = directory
        self.mode = 'classic'
        self.window = None
        self.qt = None
        self.closed = False
        self.close_requested = False
        self.ticks = 0
        self.pending = deque()
        self.draining = False
        self.timers = set()
        self.switch_button = controller.ui_switch_button
        self.switch_button.configure(command=lambda: self.switch('modern'))
        self.switch_button.pack(side='right', padx=(5, 0))
        self.root.bind('<Destroy>', self.destroyed, add='+')

    def start(self):
        if load_mode(self.directory) == 'modern' and self.switch('modern', persist=False):
            return
        self.root.deiconify()
        self.later(150, self.update_classic_button)

    def update_classic_button(self):
        self.switch_button.state(['!disabled'] if self.can_switch() else ['disabled'])
        self.later(150, self.update_classic_button)

    def can_switch(self):
        c = self.controller
        return not (self.close_requested or c.close_when_done
                    or any(isinstance(child, tk.Toplevel) and child.winfo_exists()
                           for child in self.root.winfo_children()))

    def ensure_modern(self):
        if self.window is None:
            from desktop_style import qt_application
            from desktop_ui import DesktopWindow
            self.qt = qt_application(platform_args=qt_platform_args())
            self.qt.setQuitOnLastWindowClosed(False)
            self.window = DesktopWindow(self.controller, self)
            self.later(15, self.pump_qt)
        return self.window

    def pump_qt(self):
        if self.closed:
            return
        self.qt.processEvents()
        if self.closed:
            return
        self.later(15, self.pump_qt)
        if self.draining:  # A Tk dialog can run a nested event loop.
            return
        self.ticks += 1
        had_callbacks = bool(self.pending)
        self.draining = True
        try:
            while self.pending and not (self.closed or self.close_requested):
                callback = self.pending.popleft()
                try:
                    callback()
                except Exception:
                    self.root.report_callback_exception(*sys.exc_info())
        finally:
            self.draining = False
        if not self.closed and self.mode == 'modern' and (had_callbacks or self.ticks % 8 == 0):
            self.window.refresh(allow_switch=self.can_switch())

    def later(self, delay, callback):
        def run():
            self.timers.discard(token)
            callback()

        token = self.root.after(delay, run)
        self.timers.add(token)
        return token

    def enqueue(self, callback):
        # Win32 can dispatch Qt signals while Tcl has released Python's
        # thread state. Even Tk.after_idle() is unsafe from those signals.
        if not (self.closed or self.close_requested):
            self.pending.append(callback)

    def invoke(self, method, *args):
        self.enqueue(lambda: getattr(self.controller, method)(*args))

    def request_mode(self, mode):
        focused = self.qt.focusWidget()
        if focused is not None:
            focused.clearFocus()
        self.enqueue(lambda: self.switch(mode))

    def switch(self, mode, *, persist=True):
        if mode not in MODES:
            raise ValueError(f'Unknown desktop mode: {mode}')
        if self.mode == mode:
            return True
        transition = f'界面切换 {self.mode} → {mode}（进程 {os.getpid()}）'
        if not self.can_switch():
            self.controller.audit.write(f'{transition} 未执行，当前有对话框或正在关闭。')
            return False
        self.controller.audit.write(f'{transition} 开始')
        if mode == 'modern':
            try:
                self.ensure_modern()
                self.window.refresh(allow_switch=True)
            except Exception as exc:
                logging.getLogger(__name__).exception('Could not initialize the new desktop window')
                self.controller.audit.write(f'{transition} 失败，无法初始化新版窗口：{exc}')
                if persist:
                    messagebox.showerror('新版界面无法启动', str(exc), parent=self.root)
                return False
        if persist:
            try:
                store_mode(self.directory, mode)
            except OSError as exc:
                self.controller.audit.write(f'{transition} 失败，无法保存界面选择：{exc}')
                messagebox.showerror('无法保存界面选择', str(exc))
                return False
        self.mode = mode
        if mode == 'modern':
            self.root.withdraw()
            self.window.show()
            self.window.raise_()
            self.window.activateWindow()
        else:
            self.window.hide()
            self.root.deiconify()
            self.root.lift()
        self.controller.audit.write(f'{transition} 完成')
        return True

    def request_close(self):
        if self.closed or self.close_requested:
            return
        focused = self.qt.focusWidget()
        if focused is not None:
            focused.clearFocus()
        self.enqueue(self.begin_close)

    def begin_close(self):
        if self.closed or self.close_requested:
            return
        self.close_requested = True
        self.controller.on_close()

    def destroyed(self, event):
        if event.widget is self.root:
            self.closed = True
            self.pending.clear()
            for timer in self.timers:
                self.root.after_cancel(timer)
            self.timers.clear()
            if self.window is not None:
                self.window.hide()
                self.window.deleteLater()
