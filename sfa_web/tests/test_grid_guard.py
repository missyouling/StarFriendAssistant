"""grid_guard 精简后的行为契约。

精简原则（Gate 2 决策）：
  · 上游 v0.2.55 已原生提供：confirmed_outfit_layout / track_confirmed_layout /
    reset_garden 复位链路 / checked_probe_point 换格（仅 phase=inspect）
  · 适配层只保留上游覆盖不到的两件事：
      1. apply()  —— 标定布局兜底（上游 track_confirmed_layout 在
         manual=True 且 verify_open_layout 失败时返回 None，此时无布局可用）
      2. guard_probe() —— 抽查落点分级放行（上游换格只在 phase=inspect 生效）
  · 不修改 farm_core 任何阈值与算法。
"""
from __future__ import annotations

import pytest

from sfa_web.adapter import grid_guard


class FakePositions:
    def __init__(self, values):
        self.values = values


def test_read_confirmed_board_accepts_valid_values():
    board = grid_guard.read_confirmed_board(
        FakePositions({"confirmed_board": [520.0, 1127.0, 90.0, 42.0]}))
    assert board == [520.0, 1127.0, 90.0, 42.0]


@pytest.mark.parametrize("raw", [
    None,
    "not-a-list",
    [520.0, 1127.0, 90.0],                    # 长度不对
    [520.0, 1127.0, 90.0, 42.0, 1.0],         # 长度不对
    [-1.0, 1127.0, 90.0, 42.0],               # x 越界
    [520.0, 50.0, 90.0, 42.0],                # y 太小
    [520.0, 1127.0, 30.0, 42.0],              # dx 太小
    [520.0, 1127.0, 90.0, 90.0],              # dy 与 dx 比例不对
])
def test_read_confirmed_board_rejects_invalid_values(raw):
    assert grid_guard.read_confirmed_board(FakePositions({"confirmed_board": raw})) is None


def test_read_confirmed_board_allows_y_below_700():
    """真机视角偏移后实测 y=697，比 main 的 700 下限只小 3 像素。

    早期实现照抄 main 的 y>700，导致护栏静默失效（apply 返回 False）。
    这里明确锁定放宽后的下限（600）。
    """
    board = grid_guard.read_confirmed_board(
        FakePositions({"confirmed_board": [470.0, 697.0, 90.0, 42.0]}))
    assert board == [470.0, 697.0, 90.0, 42.0]


def test_dead_helpers_removed():
    """精简后不应再暴露这些无人调用的辅助函数。"""
    for name in ("detect_grid_for", "rim_from_layout"):
        assert not hasattr(grid_guard, name), f"{name} 应已删除（无任何调用方）"
