"""Gate 20A：底座止血与提速（会话互斥 / 拔掉慢算子 / 封死越界换格）。

四组不变量（全部来自 Gate 20-Audit 现场根因）：
  1. `Device` 会话级互斥：`command()` 全程持锁，唤醒线程遇主命令在途或刚活跃直接让路，
     连续失败按 10→20→30 秒退避，绝不并发执行 `hdc start`；
  2. `connect()` 原子更新：失败时保留旧 `target` / `screen_size` / `_page_positions`，
     只有尺寸真的变了才清空页面位置缓存；
  3. `grid_guard.guard_probe` 严禁越界换格：verify 阶段或存在 pending 批次时，
     换格候选只允许落在 `_probe_target_cells` 内部，否则原样抛出由上层恢复；
  4. 缓存命中：同一帧 `bgr()` 不重复 LANCZOS 缩放，已校准网格 + 无遮挡时
     `garden_page` 短路不再跑 62 次全屏模板匹配，`foreground_bundles()` 短周期复用。
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from sfa_web.adapter import grid_guard
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.core import farm_assets
from sfa_web.adapter.core import load as core_load
from sfa_web.adapter.device import Device

STAR = "com.atomicservice.6917586830203553346"


# ================================================================ 公共夹具
def _make_device(tmp_path: Path, log=None) -> Device:
    """构造真实 Device（hdc/ocr 路径必须是存在的文件，避免 find_hdc 抛错）。"""
    hdc = tmp_path / "fake-hdc"
    hdc.write_text("", encoding="utf-8")
    ocr = tmp_path / "fake-ocr"
    ocr.write_text("", encoding="utf-8")
    return Device(str(hdc), str(ocr), "", tmp_path, log=log or (lambda *_: None))


def _portable_command_args(code: str) -> tuple[str, ...]:
    return ("-c", code)


def _wait_children(device: Device, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not device._children and time.monotonic() < deadline:
        time.sleep(0.005)


class _CountingDevice:
    """最小假设备：统计 foreground_bundles 调用次数。"""

    device = "127.0.0.1:10002"
    screen_size = (852, 1920)
    last_screenshot_timing = None
    user_id = 0

    def __init__(self, image=None):
        self.image = image
        self.foreground_calls = 0

    def screenshot(self, *args, **kwargs):
        return self.image

    def foreground_bundles(self):
        self.foreground_calls += 1
        return {STAR}

    def page_positions(self, page):
        return SimpleNamespace(values={})

    def farm_outfit_positions(self):
        return None


def _runner(tmp_path: Path, device, image=None):
    farm = core_load("farm")
    logs: list[str] = []
    runner = farm.FarmRunner(
        device, farm_assets(), tmp_path, "黄色向日葵", 1, "", threading.Event(),
        logs.append, click_interval=0.6, auto_open=False, device_batch=True,
        settings_provider=lambda: {"slow_mode": False, "grid_model_beta": False},
    )
    if image is not None:
        runner.last_image = image
        runner.vision._normalization_image = image
    return runner, logs


# ================================================================ 1. 会话互斥与唤醒让路
def test_session_lock_covers_command_and_wakeup_yields(tmp_path):
    """主线程在途命令占锁期间：唤醒立即让路（不阻塞、不并发 hdc start）。"""
    logs: list[str] = []
    device = _make_device(tmp_path, log=logs.append)
    results = {}

    def slow_command():
        results["out"] = device.command(
            *_portable_command_args("import time; time.sleep(0.6); print('ok')"),
            timeout=10, executable=sys.executable)

    worker = threading.Thread(target=slow_command)
    worker.start()
    _wait_children(device)
    assert device._children, "主命令未进入执行期"

    started = time.monotonic()
    status = device.try_wakeup_command(timeout=5)
    elapsed = time.monotonic() - started
    assert status == "busy"
    assert elapsed < 0.3, f"唤醒让路不应阻塞主线程（实际 {elapsed:.3f}s）"
    assert results.get("out") is None, "主命令仍在执行期"

    # `_ensure_hdc_server` 同样不得在有在途命令时执行 hdc start
    started = time.monotonic()
    device._ensure_hdc_server("测试在途命令")
    assert time.monotonic() - started < 0.3
    assert any("跳过 hdc start" in line for line in logs), logs

    worker.join(5)
    assert results["out"] == "ok"


def test_try_wakeup_command_skips_when_device_just_active(tmp_path):
    """距上次成功命令不足 2.5 秒：设备正在活跃通信，唤醒直接跳过。"""
    device = _make_device(tmp_path)
    device.command(*_portable_command_args("print('ok')"), timeout=10,
                   executable=sys.executable)
    assert device.last_activity_at > 0
    assert time.monotonic() - device.last_activity_at < 2.5
    assert device.try_wakeup_command(timeout=5) == "recent"


def test_wake_sender_yields_while_session_busy(tmp_path):
    """runner 的唤醒发送器：主命令在途时返回 None（让路）且不报失败。"""
    logs: list[str] = []
    device = _make_device(tmp_path, log=logs.append)
    wake = runner_module.build_wake_sender(device, threading.Event(), logs.append)
    worker = threading.Thread(target=lambda: device.command(
        *_portable_command_args("import time; time.sleep(0.5)"),
        timeout=10, executable=sys.executable))
    worker.start()
    _wait_children(device)
    started = time.monotonic()
    assert wake() is None
    assert time.monotonic() - started < 0.3
    worker.join(5)
    assert not any("屏幕唤醒失败" in line for line in logs), logs


def test_wake_sender_backs_off_and_resets_on_success():
    """连续失败退避 10 → 20 → 30 秒（封顶），成功后重置回 10 秒。"""
    outcomes = [RuntimeError("boom"), TimeoutError("slow"), TimeoutError("slow"), "sent",
                RuntimeError("boom")]

    class FlakyDevice:
        def try_wakeup_command(self, timeout=5):
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    logs: list[str] = []
    wake = runner_module.build_wake_sender(FlakyDevice(), threading.Event(), logs.append)
    assert wake() == 10.0
    assert wake() == 20.0
    assert wake() == 30.0
    assert wake() is None          # 成功 → 重置
    assert wake() == 10.0          # 重新从 10 秒开始
    assert any("屏幕唤醒失败" in line for line in logs), logs


def test_wake_sender_stops_when_task_stopped(tmp_path):
    device = _make_device(tmp_path)
    stop = threading.Event()
    stop.set()
    wake = runner_module.build_wake_sender(device, stop, lambda *_: None)
    assert wake() is None


# ================================================================ 2. connect() 原子更新
def test_connect_failure_preserves_existing_state(tmp_path):
    device = _make_device(tmp_path)
    device.address = "127.0.0.1:15555"
    device.target = "127.0.0.1:15555"
    device.screen_size = (852, 1920)
    positions = {"farm": object()}
    device._page_positions = positions

    device._connect_tunnel = lambda: None
    device._wait_channel_ready = lambda *args, **kwargs: None

    def boom(*args, **kwargs):
        raise RuntimeError("list targets failed")

    device.command = boom
    with pytest.raises(RuntimeError):
        device.connect(verify_screenshot=False)
    assert device.target == "127.0.0.1:15555"
    assert device.screen_size == (852, 1920)
    assert device._page_positions is positions


def test_connect_success_updates_atomically_and_clears_positions_only_on_size_change(tmp_path):
    device = _make_device(tmp_path)
    device.address = "127.0.0.1:15556"
    device.target = "127.0.0.1:15555"
    device.screen_size = (1280, 2832)
    device._page_positions = {"farm": object()}

    device._connect_tunnel = lambda: None
    device._wait_channel_ready = lambda *args, **kwargs: None
    device.command = lambda *args, **kwargs: "127.0.0.1:15556"

    def fake_screenshot(*args, **kwargs):
        device.set_screen_size((852, 1920))
        return Image.new("RGB", (852, 1920))

    device.screenshot = fake_screenshot
    assert device.connect() == "127.0.0.1:15556"
    assert device.target == "127.0.0.1:15556"
    assert device.screen_size == (852, 1920)
    assert device._page_positions == {}, "画面尺寸变化后应清空页面位置缓存"


def test_connect_same_screen_size_keeps_page_positions(tmp_path):
    device = _make_device(tmp_path)
    device.address = "127.0.0.1:15556"
    device.target = "127.0.0.1:15555"
    device.screen_size = (852, 1920)
    positions = {"farm": object()}
    device._page_positions = positions

    device._connect_tunnel = lambda: None
    device._wait_channel_ready = lambda *args, **kwargs: None
    device.command = lambda *args, **kwargs: "127.0.0.1:15556"

    def fake_screenshot(*args, **kwargs):
        device.set_screen_size((852, 1920))
        return Image.new("RGB", (852, 1920))

    device.screenshot = fake_screenshot
    assert device.connect() == "127.0.0.1:15556"
    assert device.target == "127.0.0.1:15556"
    assert device._page_positions is positions, "屏幕尺寸未变时不得清空页面位置缓存"


def test_set_screen_size_still_rejects_mid_session_change(tmp_path):
    """非 connect 流程中画面尺寸变化仍必须报错，不降低既有安全判据。"""
    device = _make_device(tmp_path)
    device.screen_size = (852, 1920)
    with pytest.raises(Exception) as excinfo:
        device.set_screen_size((1080, 2400))
    assert "画面尺寸" in str(excinfo.value)


# ================================================================ 3. guard_probe 严禁越界换格
def _probe_runner(tmp_path: Path, *, phase: str, targets, grid, supported):
    farm = core_load("farm")
    farm_board = core_load("farm_board")
    layout = farm_board.BoardLayout(520.0, 1127.0, 90.0, 42.0)
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    checked: list[tuple] = []

    class _Vision:
        verified_garden_frame = (None, layout)

        def __init__(self):
            self.grid = list(grid)

        def bgr(self, image):
            return frame

        def board_layout(self, image):
            return layout

    class _FakeBoard:
        BoardLayout = staticmethod(farm_board.BoardLayout)

        @staticmethod
        def soil_pixels(fr):
            return np.zeros(fr.shape[:2], dtype=bool)

        @staticmethod
        def probe_tile_supported(fr, lay, cell, soil=None):
            checked.append(tuple(cell))
            return tuple(cell) in supported

    runner = SimpleNamespace(
        vision=_Vision(),
        last_image=object(),
        phase=phase,
        data=tmp_path,
        _probe_target_cells=list(targets) if targets is not None else None,
        _probe_selected_index=0,
        device=SimpleNamespace(foreground_bundles=lambda: {STAR}),
        log=lambda *_: None,
    )
    runner.foreground_bundles = lambda: {STAR}

    def raising(points, index):
        raise farm.ProbeLandingUnconfirmed([])

    runner.checked_probe_point = raising
    positions = SimpleNamespace(values={"confirmed_board": [520.0, 1127.0, 90.0, 42.0]})
    original_board_module = grid_guard._board_module
    grid_guard._board_module = lambda: _FakeBoard
    try:
        assert grid_guard.guard_probe(runner, positions, lambda *_: None, data_dir=None)
    finally:
        grid_guard._board_module = original_board_module
    return runner, checked, layout, farm


def test_guard_probe_never_switches_outside_target_subset(tmp_path):
    """verify_harvest 阶段：第 8 格(0,0)不可验、第 5 格(4,1)幼苗可验 → 绝不换到第 5 格。"""
    runner, checked, layout, farm = _probe_runner(
        tmp_path, phase="verify_harvest", targets=[(0, 0)],
        grid=[(0, 0), (4, 1)], supported={(4, 1)})
    with pytest.raises(farm.ProbeLandingUnconfirmed):
        runner.checked_probe_point([(0, 0), (4, 1)], 0)
    assert checked == [(0, 0)], f"只允许在目标子集内试格，实际试了 {checked}"
    assert (4, 1) not in checked
    assert runner._probe_selected_index == 0


def test_guard_probe_switches_within_target_subset(tmp_path):
    """verify 阶段可在本次操作子集内部改选可验格，但绝不越界。"""
    runner, checked, layout, farm = _probe_runner(
        tmp_path, phase="verify_harvest", targets=[(0, 0), (1, 1)],
        grid=[(0, 0), (1, 1)], supported={(1, 1)})
    point = runner.checked_probe_point([(0, 0), (1, 1)], 0)
    assert point == layout.point(1, 1)
    assert runner._probe_selected_index == 1
    assert set(checked) <= {(0, 0), (1, 1)}


def test_guard_probe_strict_when_pending_batch_exists(tmp_path):
    """inspect 阶段但存在待确认批次：同样禁止越界换格。"""
    (tmp_path / "farm_pending.json").write_text("{}", encoding="utf-8")
    runner, checked, layout, farm = _probe_runner(
        tmp_path, phase="inspect", targets=None,
        grid=[(0, 0), (4, 1)], supported={(4, 1)})
    with pytest.raises(farm.ProbeLandingUnconfirmed):
        runner.checked_probe_point([(0, 0), (4, 1)], 0)
    assert checked == []
    assert runner._probe_selected_index == 0


def test_guard_probe_inspect_without_pending_keeps_legacy_switch(tmp_path):
    """常规 inspect 且无待确认批次：保留原有换格行为（不降低既有容错）。"""
    runner, checked, layout, farm = _probe_runner(
        tmp_path, phase="inspect", targets=None,
        grid=[(0, 0), (4, 1)], supported={(4, 1)})
    point = runner.checked_probe_point([(0, 0), (4, 1)], 0)
    assert point == layout.point(4, 1)
    assert runner._probe_selected_index == 1


# ================================================================ 4. 缓存命中与短路
def test_bgr_cache_reuses_resize_and_protects_cached_frame(monkeypatch, tmp_path):
    farm = core_load("farm")
    vision = farm.FarmVision(farm_assets())
    image = Image.new("RGB", (852, 1920), (12, 34, 56))
    calls = {"resize": 0}
    original_resize = Image.Image.resize

    def counted(self, *args, **kwargs):
        calls["resize"] += 1
        return original_resize(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "resize", counted)
    first = vision.bgr(image)
    second = vision.bgr(image)
    assert calls["resize"] == 1, "同一张截图不应重复做 LANCZOS 缩放"
    assert first is not second, "必须返回独立副本，防止调用方原地修改污染缓存"
    assert np.array_equal(first, second)
    first[:] = 0
    third = vision.bgr(image)
    assert np.array_equal(third, second)
    assert not np.array_equal(third, first)


def test_bgr_cache_keeps_only_recent_frames(monkeypatch, tmp_path):
    farm = core_load("farm")
    vision = farm.FarmVision(farm_assets())
    images = [Image.new("RGB", (852, 1920), (i, i, i)) for i in range(5)]
    calls = {"resize": 0}
    original_resize = Image.Image.resize

    def counted(self, *args, **kwargs):
        calls["resize"] += 1
        return original_resize(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "resize", counted)
    for item in images:
        vision.bgr(item)
    assert calls["resize"] == 5
    vision.bgr(images[4])
    assert calls["resize"] == 5, "最近一帧必须命中缓存"
    vision.bgr(images[0])
    assert calls["resize"] == 6, "容量 4：最旧帧应已被淘汰"


def test_foreground_bundles_ttl_cache_and_invalidation(tmp_path):
    device = _CountingDevice()
    runner, logs = _runner(tmp_path, device)
    assert runner.foreground_bundles() == {STAR}
    assert runner.foreground_bundles() == {STAR}
    assert device.foreground_calls == 1
    runner.invalidate_foreground_cache()
    assert runner.foreground_bundles() == {STAR}
    assert device.foreground_calls == 2


def test_probe_foreground_pin_avoids_repeated_dumplayout(tmp_path):
    device = _CountingDevice()
    runner, logs = _runner(tmp_path, device)
    runner.foreground_bundles()
    assert device.foreground_calls == 1
    value, _at, ttl, error = runner._foreground_cache
    runner._foreground_cache = (value, time.monotonic() - 60, ttl, error)
    with runner.foreground_cache_pin():
        for _ in range(4):
            assert runner.foreground_bundles() == {STAR}
    assert device.foreground_calls == 1, "同一抽查流程内不得反复触发 dumpLayout"
    assert runner.foreground_bundles() == {STAR}
    assert device.foreground_calls == 2, "退出流程后过期缓存应重新查询"


def _shortcut_runner(tmp_path: Path, monkeypatch, *, overlay=(-0.0, -0.0)):
    farm_mod = core_load("farm")
    farm_board = core_load("farm_board")
    image = Image.new("RGB", (852, 1920), (12, 34, 56))
    device = _CountingDevice(image)
    runner, logs = _runner(tmp_path, device, image)
    layout = farm_board.BoardLayout(520.0, 1127.0, 90.0, 42.0)
    runner.vision.verified_garden_frame = (image, layout)
    runner.vision.overlay_scores = lambda *args, **kwargs: overlay
    runner.vision.countdown_popup_score = lambda *args, **kwargs: 0.0
    monkeypatch.setattr(farm_mod, "verify_open_layout", lambda *args, **kwargs: True)
    return runner, image, farm_mod


def _count_match_template(monkeypatch):
    import cv2

    counter = {"n": 0}
    original = cv2.matchTemplate

    def counted(*args, **kwargs):
        counter["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(cv2, "matchTemplate", counted)
    return counter


def test_garden_page_shortcut_skips_full_frame_template_match(monkeypatch, tmp_path):
    runner, image, farm_mod = _shortcut_runner(tmp_path, monkeypatch)
    counter = _count_match_template(monkeypatch)
    nav_calls: list[str] = []
    original_nav = runner.navigation

    def counting_nav(frame, name):
        nav_calls.append(name)
        return original_nav(frame, name)

    runner.navigation = counting_nav
    page, score, point = runner.garden_page(image)
    assert page == "garden" and score == 1.0 and point is None
    assert nav_calls == [], "已校准布局通过且无遮挡时不得退化到全屏导航模板匹配"
    assert counter["n"] <= 12, f"短路路径不应跑全屏多尺度模板（实际 {counter['n']} 次）"


def test_garden_page_shortcut_blocked_by_overlay_panel(monkeypatch, tmp_path):
    runner, image, farm_mod = _shortcut_runner(tmp_path, monkeypatch, overlay=(0.95, 0.10))
    nav_calls: list[str] = []

    def fake_nav(frame, name):
        nav_calls.append(name)
        return (0.93, (10, 10)) if name == "go_space" else (0.10, None)

    runner.navigation = fake_nav
    page, score, point = runner.garden_page(image)
    assert nav_calls == ["go_space", "return_garden"], "收获篮/作物栏遮挡时不得短路返回花园"
    assert page == "garden"
