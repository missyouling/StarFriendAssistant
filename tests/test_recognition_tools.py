"""Offline regression: synthetic reskins on real scene crops; never connect a phone."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import tkinter as tk
from tkinter import ttk

import cv2
import numpy as np
from PIL import Image
import pytest

import app
from device_preflight import PreflightFailure, check_device_preflight
from farm import FarmVision, GardenPositionUnavailable, STAR_BUNDLE
from friend_harvest import FriendHarvester
from friend_icons import (EXTRA, FARM_SIZE, FRIEND_SIZE, IconError, IconLibrary,
                          center, preview, project, reference)
from garden_orders import OrderVision
from page_positions import PagePositions, REFERENCE_SIZE
from recognition_tools import Check, Report, inspect_device, inspect_page, TOOLS

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT/'assets'
FIXTURES = ROOT/'tests/fixtures'


@pytest.fixture
def helper(tmp_path):
    device = SimpleNamespace(device='phone', screen_size=REFERENCE_SIZE, fingerprint='a'*64)
    device.farm_view_identity = lambda: (device.fingerprint, device.screen_size)
    device.page_positions = lambda key: PagePositions(tmp_path, 'p', device.screen_size, key)
    vision = FarmVision(ASSETS/'farm')
    vision.icons = IconLibrary(tmp_path, device)
    return FriendHarvester(SimpleNamespace(device=device, data=tmp_path, log=Mock(), vision=vision))


def patch_image(w, h, seed=12):
    rng = np.random.default_rng(seed)
    return cv2.resize(rng.integers(0, 256, (max(2,h//4), w//4, 3), dtype=np.uint8), (w, h))


def install(helper, name, frame, box):
    store = helper.icon_store(name)
    sample, _ = preview(helper, (frame, frame.copy()), name, box, store.load())
    store.replace([sample])
    return store


def test_shared_farm_friend_and_order_icons_reload_and_isolate(helper):
    scene = np.zeros((*REFERENCE_SIZE[::-1], 3), np.uint8)
    boxes = {'friends_button': (530, 1240, 577, 1310), 'backpack': (440, 1240, 505, 1309),
             'go_space': (196, 480, 344, 518)}
    for i, (key, box) in enumerate(boxes.items()):
        l,t,r,b = project(box, reference(key), REFERENCE_SIZE)
        scene[t:b, l:r] = patch_image(r-l,b-t,seed=103+i)
    friends = cv2.resize(scene, FRIEND_SIZE, interpolation=cv2.INTER_AREA)
    farm = cv2.resize(scene, FARM_SIZE, interpolation=cv2.INTER_AREA)
    # Simulate an already validated backpack to avoid a bootstrapping dependency.
    helper.icon_store('backpack').replace([friends[1240:1309,440:505].copy()])
    store = install(helper, 'friends_button', friends, boxes['friends_button'])
    install(helper, 'go_space', farm, boxes['go_space'])
    assert helper.match(friends, 'friends_button')[1] == center(boxes['friends_button'])
    vision = helper.runner.vision
    assert vision.navigation(farm, 'go_space', *vision.match(farm, vision.go_space))[1] == (270,499)
    orders = OrderVision(ASSETS/'orders', icons=vision.icons)
    order_frame = cv2.cvtColor(scene, cv2.COLOR_BGR2RGB)
    assert orders.home_layout(order_frame) is not None
    for key in ('go_space', 'friends_button'):
        assert orders.evidence[key][-1]['source'] == '自定义 1'
    no_top = order_frame.copy()
    no_top[:1000] = 0
    assert orders.home_layout(no_top)[0] is None
    assert orders.evidence['backpack'][-1]['source'] == '自定义 1'
    device = helper.runner.device
    device.fingerprint = 'b'*64
    assert not vision.icons.versions('go_space')
    device.fingerprint = 'a'*64
    device.screen_size = (1316,2832)
    assert not vision.icons.versions('friends_button')
    device.screen_size = REFERENCE_SIZE
    store.replace([])
    assert orders.home_control(order_frame.copy(),'friends_button',(756,1990,1260,2844)) is None


@pytest.mark.parametrize('key', ['panel','close'])
def test_order_custom_still_requires_both_anchors(helper, key):
    screen = Image.new('RGB', REFERENCE_SIZE)
    with Image.open(FIXTURES/'garden_orders_top.jpg') as crop:
        screen.paste(crop, (130,484))
    orders = OrderVision(ASSETS/'orders', icons=helper.icons)
    layout = orders.detect_panel(orders.frame(screen))
    assert layout
    box = layout.title if key == 'panel' else layout.close
    frame = cv2.cvtColor(np.asarray(screen), cv2.COLOR_RGB2BGR)
    x,y,r,b = box
    frame[y:b, x:r] = patch_image(r-x,b-y)
    install(helper, key, frame, box)
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    assert orders.panel_layout(rgb)
    assert orders.evidence[key][-1]['source'] == '自定义 1'
    other = layout.close if key == 'panel' else layout.title
    l,t,r,b = other
    missing = rgb.copy()
    missing[t:b,l:r] = 0
    assert orders.panel_layout(missing) is None
    report = inspect_page(helper.runner.device, Image.fromarray(missing), ASSETS, helper.runner.data,'花园订单')
    assert report.target == ('close' if key == 'panel' else 'panel')


@pytest.mark.parametrize('name,file,box', [
    ('basket','reset_basket.png',(380,1680,480,1780)),
    ('harvest_label','reset_basket.png',(300,1076,378,1107)),
    ('return_garden','reset_space.png',(310,1660,540,1736)),
    ('countdown_clock','countdown_popup.png',None),
])
def test_farm_reskin_live_detection_and_duplicate_rejection(helper, name,file,box):
    vision = helper.runner.vision
    image = Image.open(FIXTURES/file).convert('RGB')
    if name == 'countdown_clock':
        screen = Image.new('RGB', FARM_SIZE)
        screen.paste(image.resize((220,135),Image.Resampling.LANCZOS),(260,920))
        image = screen
        vision.locate_countdown(vision.bgr(image))
        box = vision.icon_evidence[name]['box']
    frame = vision.bgr(image)
    x,y,r,b = box
    patch_ = patch_image(r-x,b-y)
    if name in ('countdown_clock','harvest_label'):
        patch_[patch_[:,:,1]>76] = (194,231,249)
    frame[y:b,x:r] = patch_
    install(helper, name, frame, box)
    if name == 'return_garden':
        assert vision.navigation(frame,name,*vision.match(frame, vision.return_garden))[1] == center(box)
    elif name == 'countdown_clock':
        _,score,pos = vision.locate_countdown(frame)
        assert score >= .88 and pos == (2*(x-80),2*(y-800))
    else:
        assert vision.overlay_icon(frame,name)[1] == box
    assert vision.icon_evidence[name]['source'] == '自定义 1'
    if name == 'basket':
        frame[y:b, x+120:r+120] = patch_
        with pytest.raises(GardenPositionUnavailable, match='多个候选'):
            vision.overlay_icon(frame, name)


def test_two_capture_and_bad_store_conflicts(helper):
    with Image.open(FIXTURES/'reset_shifted_empty.png') as image:
        frame = helper.image_frame(image)
    box = (440,1253,505,1322)
    frame[1253:1322,440:505] = patch_image(65,69)
    with pytest.raises(IconError, match='独立截图'):
        preview(helper, (frame, np.zeros_like(frame)), 'backpack', box, [])
    install(helper,'backpack',frame,box)
    misplaced = frame.copy()
    misplaced[1253:1322,320:385] = frame[1253:1322,440:505]
    with pytest.raises(IconError,match='多个候选'):
        preview(helper,(frame,misplaced),'backpack',box,[])
    store = helper.icon_store('basket')
    store.path.write_text('broken')
    with pytest.raises(GardenPositionUnavailable, match='损坏'):
        helper.runner.vision.overlay_icon(np.zeros((1920,852,3), np.uint8),'basket')


def test_readonly_probe_reports_only_current_scene(tmp_path):
    device = Mock()
    device.foreground_bundles.return_value = {STAR_BUNDLE}
    image = Image.open(FIXTURES/'reset_basket.png').convert('RGB')
    device.screen_size = image.size
    device.screenshot.return_value = image
    report = inspect_device(device, ASSETS, tmp_path, '自动判断')
    assert report.page == '收获面板' and report.target is None
    assert [c.key for c in report.checks] == ['basket','harvest_label']
    device.screenshot.assert_called_once()
    device.click.assert_not_called()
    device.command.assert_not_called()
    device.garden_input.assert_not_called()
    device.page_positions.return_value.save.assert_not_called()
    assert not list(tmp_path.rglob('*'))
    device.foreground_bundles.return_value = {'other'}
    assert inspect_device(device, ASSETS, tmp_path,'我的花园').target == 'page'
    device.screenshot.assert_called_once()


@pytest.mark.parametrize('kind,target',[('unknown','go_space'),('space','page'),('garden','grid')])
def test_failed_preflight_routes_without_gesture(kind,target):
    device,runner = Mock(),Mock()
    device.screenshot.return_value = Image.new('RGB',(852,1920))
    device.foreground_bundles.return_value = {STAR_BUNDLE}
    runner.garden_page.return_value = (kind,0,None)
    runner.vision.detect_grid.return_value = ([],[(0,0)])
    with pytest.raises(PreflightFailure) as error:
        check_device_preflight(device,runner,Mock())
    assert error.value.target == target
    device.click.assert_not_called()


def test_inspection_reads_calibration_without_replacing_it(helper):
    device = helper.runner.device
    positions = device.page_positions('farm_seedbar')
    positions.save(tray=(30,1500,800,1730))
    before = positions.path.read_bytes()
    vision = helper.runner.vision
    vision.use_preview_positions(device)
    assert vision.seedbar_positions.box('tray') == (30,1500,800,1730)
    vision.seedbar_positions.save(tray=(1,2,3,4))
    assert positions.path.read_bytes() == before


def test_ui_routes_to_the_existing_calibration(helper):
    root = tk.Tk()
    root.withdraw()
    try:
        controller = app.App.__new__(app.App)
        controller.root = root
        controller.capture_friend_icon = Mock()
        for key in TOOLS:
            fn = TOOLS[key][2]
            with patch.object(controller, fn) as existing:
                win = controller.show_friend_icons(Report('新设备体检',(Check(key,False,'请校准'),)))
                panel, = win.winfo_children()
                button = next(w for w in panel.winfo_children() if isinstance(w,ttk.Button))
                existing.assert_not_called()
                button.invoke()
                existing.assert_called_once_with()
                win.destroy()
        controller.capture_friend_icon.assert_not_called()
        with patch.object(controller, 'clear_runtime_tray') as clear:
            win = controller.show_friend_icons()
            panel, = win.winfo_children()
            button = next(w for w in panel.winfo_children() if isinstance(w, ttk.Button)
                          and w.cget('text') == '清除当前设备作物栏缓存')
            clear.assert_not_called()
            button.invoke()
            clear.assert_called_once_with()
            win.destroy()
        assert len(EXTRA) == 8
        win = controller.show_friend_icons(Report('新设备体检',(Check('page',False,'关闭面板'),)))
        panel, = win.winfo_children()
        action = next(w for w in panel.winfo_children() if isinstance(w,ttk.Button))
        assert action.instate(['disabled'])
        win.destroy()
    finally:
        root.destroy()
