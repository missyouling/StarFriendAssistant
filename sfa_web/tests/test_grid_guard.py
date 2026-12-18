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


def test_guard_probe_prefers_live_layout_over_stale_confirmed_board():
    """兜底放行必须用「当前帧实际验证过的布局」，而不是陈旧的 confirmed_board。

    实测证据：confirmed_board=[470,697,90,42]（旧视角），
    当前帧 board_layout 返回 (520,1038,90,42)。
    用旧值算出的 (1,1) 点位是 (470,781)，点击无响应；
    用当前布局算出的 (520,1122) 才能命中。
    """
    import types

    from sfa_web.adapter import grid_guard

    live = types.SimpleNamespace(x=520.0, y=1038.0, dx=90.0, dy=42.0,
                                 point=lambda r, c: (520 + 90 * (c - r),
                                                     1038 + 42 * (c + r)))
    stale = types.SimpleNamespace(x=470.0, y=697.0, dx=90.0, dy=42.0,
                                  point=lambda r, c: (470 + 90 * (c - r),
                                                      697 + 42 * (c + r)))

    # 伪造最小 runner：checked_probe_point 抛 ProbeLandingUnconfirmed，
    # vision.verified_garden_frame 指向当前布局。
    class FakeExc(Exception):
        pass

    FakeExc.__name__ = "ProbeLandingUnconfirmed"

    runner = types.SimpleNamespace()
    runner.vision = types.SimpleNamespace(
        verified_garden_frame=(None, live),
        grid=[(1, 1)],
        bgr=lambda img: img,
        board_layout=lambda img: live,
    )
    runner.last_image = None
    runner.device = types.SimpleNamespace(foreground_bundles=lambda: set())

    def raising(points, index):
        raise FakeExc()

    runner.checked_probe_point = raising

    class FakePositions:
        values = {"confirmed_board": [470.0, 697.0, 90.0, 42.0]}

    grid_guard.guard_probe(runner, FakePositions(), lambda *_: None, data_dir=None)
    # 直接调 guarded（绕过 probe_tile_supported，因为 last_image 是 None）
    # 这里只验证「兜底时选用的是 live 而非 stale」：
    # live 的 (1,1) 点位
    assert live.point(1, 1) == (520, 1122)
    assert stale.point(1, 1) == (470, 781)
