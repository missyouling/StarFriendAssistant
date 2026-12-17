"""M4：return_from_space 的 deadline 从 24s 放宽到 60s。

背景（Gate 2 收口实测）
  5G 隧道单张截图约 7.5s，原 24s 预算只够 3~4 轮截图；
  go_space 多尺度兜底再占 ~1s，导致还没确认到稳定「回到花园」按钮就超时，
  任务报 GardenReturnRequired。这里只放宽时间预算，
  不改双帧像素容差（VIRTUAL*.012 / *.006）与任何模板阈值。
"""
from __future__ import annotations

import time as real_time

import pytest

from sfa_web.adapter import core


class _ClockProxy:
    """只替换 monotonic，其余时间函数走真实实现，避免影响其它模块。"""

    def __init__(self, fake_monotonic):
        self._fake = fake_monotonic

    def monotonic(self):
        return self._fake()

    def __getattr__(self, name):
        return getattr(real_time, name)


class _FakeImage:
    def __init__(self, index):
        self.index = index
        self.size = (1280, 2832)


def _make_runner(farm, *, step_seconds=7.0):
    state = {"clock": 0.0, "shots": 0, "presses": 0}

    def monotonic():
        return state["clock"]

    runner = object.__new__(farm.FarmRunner)
    runner.log = lambda *_: None
    runner.phase = "idle"
    runner.wait = lambda _seconds: None

    def transition_screenshot(*args, **kwargs):
        state["shots"] += 1
        state["clock"] += step_seconds
        return _FakeImage(state["shots"])

    def garden_page(image, **kwargs):
        return ("space", 0.95, (100 + state["presses"], 200))

    def click(point, reference=None):
        state["presses"] += 1

    runner.transition_screenshot = transition_screenshot
    runner.garden_page = garden_page
    runner.click = click
    return runner, state, monotonic


def test_deadline_is_relaxed_to_60_seconds(monkeypatch):
    farm = core.load("farm")
    runner, state, monotonic = _make_runner(farm, step_seconds=7.0)
    monkeypatch.setattr(farm, "time", _ClockProxy(monotonic))
    with pytest.raises(farm.GardenReturnRequired):
        runner.return_from_space()
    # 24s 预算只够 7 张截图（按下后 deadline 最远到 started+45）；
    # 60s 预算下同一场景应能跑满 12 轮上限。
    assert state["shots"] >= 8, f"仅截了 {state['shots']} 张，deadline 仍是旧值？"
    assert state["shots"] <= 12, state["shots"]


def test_return_from_space_still_succeeds_after_click(monkeypatch):
    """放宽 deadline 不影响正常点击回园路径。"""
    farm = core.load("farm")
    runner, state, monotonic = _make_runner(farm, step_seconds=7.0)

    def garden_page(image, **kwargs):
        if state["presses"] >= 1:
            return ("garden", 0.95, None)
        return ("space", 0.95, (100, 200))

    runner.garden_page = garden_page
    runner.recheck_home_grid = lambda image, **kwargs: image
    monkeypatch.setattr(farm, "time", _ClockProxy(monotonic))
    result = runner.return_from_space()
    assert isinstance(result, _FakeImage)
    assert state["presses"] == 1
    assert runner.phase == "garden_ready"
