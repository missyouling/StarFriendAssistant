from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import tkinter as tk
from unittest.mock import Mock, patch

import cv2
import numpy as np
import pytest
from PIL import Image

import app
from friend_icon_dialog import IconEditor
from friend_icons import IconError, IconStore, preview
from friend_harvest import FriendHarvester
from page_positions import PagePositions


ASSETS = Path(__file__).resolve().parents[1] / 'assets'
IDENTITY = ('a'*64, (1260, 2844))
RETURN = (510, 1030, 570, 1110)


@pytest.fixture
def helper(tmp_path):
    device = SimpleNamespace(device='phone', screen_size=IDENTITY[1], farm_view_identity=lambda: IDENTITY,
                             page_positions=lambda page: PagePositions(tmp_path, 'phone', IDENTITY[1], page))
    return FriendHarvester(SimpleNamespace(device=device, data=tmp_path, log=Mock(),
                                           vision=SimpleNamespace(assets=ASSETS/'farm')))


def sample(seed=1, w=60, h=80):
    rng = np.random.default_rng(seed)
    return cv2.resize(rng.integers(0, 256, (h//4, w//4, 3), dtype=np.uint8), (w, h))


def garden():
    frame = np.zeros((1422, 630, 3), dtype=np.uint8)
    for x in (104, 249, 394):
        frame[1210:1384, x:x+134] = (252, 239, 218)
    frame[1030:1110, 510:570] = sample()
    return frame


def test_new_style_moves_and_scales_then_restores_builtin(helper):
    frame = garden()
    assert helper.match(frame, 'return_home')[0] < .84
    store = helper.icon_store('return_home')
    patch, hit = preview(helper, (frame, frame.copy()), 'return_home', RETURN, [])
    assert hit[0] > .99 and not store.path.exists()
    store.replace([patch, sample(2)])
    assert helper.match(frame, 'return_home')[1] == (540, 1070)
    frame[1030:1110, 510:570] = 0
    frame[1080:1168, 410:476] = cv2.resize(sample(2), (66, 88))
    assert helper.match(frame, 'return_home')[1] == (443, 1124)
    store.replace([])
    assert helper.match(frame, 'return_home')[0] < .84
    frame[1042:1143, 530:590] = helper.templates['return_home_v2']
    assert helper.match(frame, 'return_home')[0] >= .84


@pytest.mark.parametrize('case', ['wrong_page', 'covered', 'duplicate', 'other_version', 'builtin', 'moved'])
def test_unsafe_preview_does_not_change_cache(helper, case):
    first = garden()
    second = first.copy()
    if case == 'wrong_page':
        second[1200:] = 0
    elif case == 'covered':
        second[1030:1100, 510:570] = 0
    elif case == 'builtin':
        second[1030:1131, 395:455] = helper.templates['return_home_v2']
    else:
        second[1030:1110, 395:455] = sample(2 if case == 'other_version' else 1)
        if case == 'moved':
            second[1030:1110, 510:570] = 0
    versions = [sample(2)]
    with pytest.raises(IconError):
        preview(helper, (first, second), 'return_home', RETURN, versions)
    if case != 'moved':
        store = helper.icon_store('return_home')
        store.replace([sample(), *versions])
        helper.match(first, 'return_home')
        cached = helper.positions['return_home'].box('return_home')
        assert helper.match(second, 'return_home')[0] < .84
        assert helper.positions['return_home'].box('return_home') == cached


def test_device_size_control_isolation_and_damage(tmp_path):
    store = IconStore(tmp_path, IDENTITY, 'return_home')
    store.replace([sample()])
    assert IconStore(tmp_path, IDENTITY, 'return_home').load()[0].shape == (80, 60, 3)
    for identity in [('b'*64, IDENTITY[1]), ('a'*64, (1316, 2832))]:
        assert not IconStore(tmp_path, identity, 'return_home').load()
    assert not IconStore(tmp_path, IDENTITY, 'friends_button').load()
    store.path.write_text('broken', encoding='utf8')
    with pytest.raises(IconError):
        store.load()
    store.replace([])
    assert not store.load()


def test_own_garden_requires_backpack(helper):
    frame = np.zeros_like(garden())
    frame[1250:1330, 535:595] = sample()
    helper.icon_store('friends_button').replace([sample()])
    assert helper.match(frame, 'friends_button')[0] < .78
    with Image.open(ASSETS/'orders/backpack.png') as img:
        frame[1253:1322, 440:505] = np.asarray(img)[:, :, ::-1]
    assert helper.match(frame, 'friends_button')[1] == (565, 1290)


def test_list_offset_requires_aligned_rows(helper):
    frame = np.zeros_like(garden())
    title = sample(3, 150, 42)
    frame[382:424, 244:394] = title
    helper.icon_store('list_title').replace([title])
    assert helper.match(frame, 'list_title')[0] < .84
    for top in (590, 710):
        frame[top:top+108, 45:595] = (210, 230, 243)
        frame[top+55:top+90, 470:580] = (90, 160, 220)
    assert helper.match(frame, 'list_title')[1] == (319, 403)
    assert helper.list_offset == (5, 10)


def test_dialog_draw_preview_save_delete_and_reset(helper):
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(str(exc))
    root.withdraw()
    try:
        controller = SimpleNamespace(dialog_window=lambda title: tk.Toplevel(root),
                                     save_garden_selection=lambda source: nullcontext(), log=Mock())
        store = helper.icon_store('return_home')
        editor = IconEditor(controller, helper, store, (garden(), garden()), ('phone', IDENTITY[1]))
        def point(x, y):
            return SimpleNamespace(x=round((x-editor.area[0])*editor.scale),
                                   y=round((y-editor.area[1])*editor.scale))
        editor.press(point(570, 1110))
        editor.release(point(510, 1030))
        assert editor.pending is not None
        assert not store.path.exists()
        editor.save.invoke()
        assert len(store.load()) == 1
        assert helper.match(garden(), 'return_home')[0] >= .88
        with patch('friend_icon_dialog.messagebox.askyesno', return_value=True):
            editor.delete.invoke()
            assert not store.load()
            store.replace([sample(), sample(2)])
            editor.remove(True)
            assert len(store.load()) == 2
            assert '版本已变化' in editor.status.cget('text')
            editor.refresh()
            editor.remove(True)
            assert not store.load()
    finally:
        root.destroy()


def test_auto_redetect_failure_opens_editor_without_clicks(helper, monkeypatch):
    controller = app.App.__new__(app.App)
    controller.log = Mock()
    controller.events = Mock()
    device = helper.runner.device
    device.screenshot = Mock(side_effect=[Image.fromarray(garden()[:, :, ::-1]).resize(IDENTITY[1])
                                          for _ in range(2)])
    monkeypatch.setattr(app, 'DATA', helper.runner.data)
    controller.launch_garden_tool = lambda title, work, **kwargs: work(device)
    controller.redetect_page('好友花园')
    event, payload = controller.events.put.call_args.args[0]
    assert event == 'friend_icon_editor' and payload[1].name == 'return_home'
    assert not payload[1].path.exists()
    assert device.screenshot.call_count == 2


def test_old_versions_cannot_substitute_for_unconfirmed_new_patch(helper):
    first, second = garden(), garden()
    second[1030:1110, 510:570] = sample(2)
    with pytest.raises(IconError):
        preview(helper, (first, second), 'return_home', RETURN, [sample(2)])


def test_no_write_if_second_capture_has_changed_size(helper, monkeypatch):
    controller = app.App.__new__(app.App)
    controller.log = Mock()
    controller.events = Mock()
    device = helper.runner.device
    device.screenshot = Mock(return_value=Image.new('RGB', (1316, 2832)))
    monkeypatch.setattr(app, 'DATA', helper.runner.data)
    with pytest.raises(app.FarmStopped):
        controller.queue_icon_editor(device, 'return_home', Image.new('RGB', IDENTITY[1]))
    controller.events.put.assert_not_called()
    assert not helper.icon_store('return_home').path.exists()
