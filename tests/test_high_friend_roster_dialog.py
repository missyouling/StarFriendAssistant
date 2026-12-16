"""The shared classic/modern roster entrypoint, without device access."""
from types import SimpleNamespace
from unittest.mock import Mock
import tkinter as tk
from tkinter import ttk
import pytest
import app
from high_friend_status import FriendAvailability


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def test_existing_dialog_updates_local_runtime_only(monkeypatch, tmp_path):
    monkeypatch.setattr(app, 'DATA', tmp_path)
    import high_friend_status
    monkeypatch.setattr(high_friend_status, 'friend_availability',
                        lambda *a, **k: [FriendAvailability('0123456789', '测试', 'ready')])
    root = tk.Tk()
    root.withdraw()
    windows = []
    def dialog(*a, **k):
        window = tk.Toplevel(root)
        windows.append(window)
        return window
    runtime = Mock(return_value=dict(state='running', round_active=True,
                                     current_id='', ordered_pending_ids=('0123456789',)))
    controller = SimpleNamespace(dialog_window=dialog, farm_friend_crop=tk.StringVar(root, value='测试作物'),
                 high_friend_status_phone=lambda: ('a' * 64, '当前任务手机'),
                 garden_control=SimpleNamespace(high_friend_runtime_snapshot=runtime),
                 capture_friend_growth=Mock(), show_saved_previews=Mock(), log=Mock())
    try:
        app.App.show_high_friends(controller)
        root.update()
        widgets = list(descendants(windows[0]))
        tree = next(w for w in widgets if isinstance(w, ttk.Treeview))
        assert tree.get_children() == ('0123456789',)
        assert tree.item('0123456789')['values'][2] == '本轮 #1 · 待访问'
        radio = next(w for w in widgets if isinstance(w, ttk.Radiobutton)
                     and w.cget('text') == '本轮实际队列')
        radio.invoke()
        assert tree.get_children() == ('0123456789',)
        runtime.return_value = dict(state='stopped', round_active=False)
        radio.invoke()
        assert not tree.get_children()
        assert runtime.call_count >= 3
        controller.capture_friend_growth.assert_not_called()
    finally:
        for window in windows:
            window.destroy()
        root.destroy()
