"""Gate 17D：farm_core 固化 16 格修复（每轮动态识别真实已解锁地块、动态统计与空地补种）。

覆盖：
  1. 锚点 16 格时，新进园严格检测出现 20 格已解锁土地（16 有作物 + 第 5 排 4 块空土，
     第 6 排 4 格绿草/未解锁木牌）→ 自动扩展并刷新锚点，日志 `检测到已解锁地块数变化：16 → 20`；
     绿草/未解锁不确定格绝不升格为已解锁；
  2. 20 格全空 / 16 收获后 20 空地的播种点击次数为 20（而非 16）；
  3. 16 格生长中 + 4 格新解锁空地的混合场景：统计准确、只对 4 块空地补种、保留最早成熟时间；
  4. 同一轮内部的收后/播后抽查仍命中已校准网格快路径（不破坏 Gate 17B P0-2 提速）。
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image
from sfa_web.adapter import grid_anchor, grid_guard
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import farm_board

ROWS_16 = [(row, col) for row in range(4) for col in range(4)]
ROW5_NEW = [(4, col) for col in range(4)]
ROW6_GRASS = [(5, col) for col in range(4)]
GRID_20 = sorted(ROWS_16 + ROW5_NEW)
GRID_24 = sorted(GRID_20 + ROW6_GRASS)


def _write_anchor(tmp_path: Path, plots) -> None:
    (tmp_path / grid_anchor.ANCHOR_FILE).write_text(
        json.dumps({"confirmed_plots": [list(p) for p in plots], "source": "test"},
                   ensure_ascii=False), encoding="utf-8")


# ================================================================ 1) 锚点动态扩展 16 → 20
def test_anchor_tracker_expands_16_to_20_and_excludes_locked_grass(tmp_path):
    _write_anchor(tmp_path, ROWS_16)
    logs: list[str] = []
    tracker = grid_anchor.AnchorTracker(tmp_path, logs.append)
    assert tracker.count == 16
    assert any("16 块已确认" in line for line in logs)

    # 第 5 排 4 块是裸露新解锁空土（严格土壤证据），第 6 排是带木牌的绿草地（落入待补证）
    strict = list(GRID_20)
    uncertain = list(ROW6_GRASS) + [(0, 0), (2, 2)]
    # Gate 18C-Hotfix：新解锁扩增需连续 ≥2 帧严格证据，单帧只累计不落盘
    first_strict, _first_uncertain, first_new = tracker.update_from_detection(
        strict, uncertain, allow_expand=True, frame=object())
    assert first_new == [] and tracker.count == 16
    assert all(cell not in first_strict for cell in ROW5_NEW)
    merged_strict, merged_uncertain, new_cells = tracker.update_from_detection(
        strict, uncertain, allow_expand=True, frame=object())

    assert new_cells == ROW5_NEW
    assert merged_strict == GRID_20
    assert all(cell not in merged_uncertain for cell in ROW6_GRASS), "绿草/未解锁格绝不能进入已确认"
    assert merged_uncertain == [], "已有严格证据的格不再重复列在待补证"
    assert any("检测到已解锁地块数变化：16 → 20，已自动更新地块网格" in line for line in logs)
    assert tracker.count == 20
    assert grid_anchor.read(tmp_path) == GRID_20, "锚点文件必须立即刷新为 20 格"

    # 同一轮后续/下一轮再次严格检测：已是最新，不重复记录变更日志
    logs.clear()
    merged_strict2, _uncertain2, new_cells2 = tracker.update_from_detection(
        list(GRID_20), list(ROW6_GRASS), allow_expand=True)
    assert new_cells2 == [] and merged_strict2 == GRID_20
    assert not any("检测到已解锁地块数变化" in line for line in logs)


def test_anchor_reconcile_never_expands_from_uncertain_or_shrinks_known(tmp_path):
    _write_anchor(tmp_path, GRID_20)
    tracker = grid_anchor.AnchorTracker(tmp_path, lambda *_: None)
    # 宽松/诊断检测（allow_expand=False）只收窄不扩增：即便严格列表误带第 6 排也不接受
    merged_strict, merged_uncertain, new_cells = tracker.update_from_detection(
        list(GRID_24), list(ROW6_GRASS), allow_expand=False)
    assert new_cells == []
    assert all(cell not in merged_strict for cell in ROW6_GRASS)
    assert all(cell not in merged_uncertain for cell in ROW6_GRASS)
    assert tracker.count == 20

    # 满作物遮挡：严格列表缺失若干锚点内格子，但它们在 uncertain → 仍保留为已解锁
    strict_partial = [(0, 0), (0, 1)]
    uncertain_rest = [cell for cell in GRID_20 if cell not in strict_partial]
    merged_strict2, merged_uncertain2, new_cells2 = tracker.update_from_detection(
        strict_partial, uncertain_rest, allow_expand=True)
    assert new_cells2 == []
    assert merged_strict2 == [(0, 0), (0, 1)]
    assert sorted(merged_strict2 + merged_uncertain2) == GRID_20


def test_anchor_expansion_requires_adjacency(tmp_path):
    _write_anchor(tmp_path, ROWS_16)
    tracker = grid_anchor.AnchorTracker(tmp_path, lambda *_: None)
    # 远隔一行之外的土壤证据（非紧邻锚点）不升格，杜绝偏移误判把未解锁草地算进来
    far = [(4, 0), (4, 1)]      # 与第 3 排相邻 → 可升格
    isolated = [(6, 0)]         # 越界且不相邻 → 不接受
    strict = list(ROWS_16) + far + isolated
    # Gate 18C-Hotfix：扩增需连续 ≥2 帧严格证据
    _s, _u, first_new = tracker.update_from_detection(strict, [], allow_expand=True)
    assert first_new == [] and tracker.count == 16
    _s, _u, new_cells = tracker.update_from_detection(strict, [], allow_expand=True)
    assert new_cells == far
    assert tracker.count == 18


# ================================================================ 1b) farm_core 认扩展刷新今日记录
class _ExpansionVision:
    def __init__(self, detected, *, approve=True):
        self.grid = None
        self.detected = detected
        self._grid_expansion_approved = approve

    def detect_grid(self, image, *args, **kwargs):
        return list(self.detected)


def _daily_runner(tmp_path: Path, vision, saved: list):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.device = SimpleNamespace(device="test-device")
    logs: list[str] = []
    runner.log = logs.append
    runner.vision = vision

    def save_detected_grid(image, plots, layout=None):
        saved.append([tuple(p) for p in plots])
        return [list(p) for p in plots]

    runner.save_detected_grid = save_detected_grid
    runner.slow_mode_enabled = lambda: False
    runner.record_decision = lambda *a, **k: None
    runner._grid_expansion_approved_unused = True
    return runner, logs


def _write_daily_grid(tmp_path: Path, plots) -> None:
    identity = {"device": "test-device"}
    (tmp_path / "farm_grid.json").write_text(json.dumps(
        {"date": date.today().isoformat(), **identity, "plots": [list(p) for p in plots]},
        ensure_ascii=False), encoding="utf-8")


def test_detect_daily_grid_accepts_approved_expansion_and_refreshes_cache(tmp_path):
    _write_daily_grid(tmp_path, ROWS_16)
    saved: list = []
    vision = _ExpansionVision(GRID_20, approve=True)
    runner, logs = _daily_runner(tmp_path, vision, saved)
    image = Image.new("RGB", (852, 1920), (10, 20, 30))

    runner.detect_daily_grid(image)

    assert any("已按最新已解锁地块数刷新今日网格记录：16 → 20 块" in line for line in logs), logs
    assert saved and len(saved[0]) == 20, "今日网格缓存必须刷新为 20 格"
    assert [tuple(p) for p in vision.grid] == GRID_20
    assert vision._grid_expansion_approved is False, "扩展标记只消费一次"


def test_detect_daily_grid_still_rejects_unapproved_mismatch(tmp_path):
    _write_daily_grid(tmp_path, ROWS_16)
    saved: list = []
    vision = _ExpansionVision(GRID_20, approve=False)
    runner, _logs = _daily_runner(tmp_path, vision, saved)
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    try:
        runner.detect_daily_grid(image)
    except farm_mod.FarmStopped as exc:
        assert "不一致" in str(exc)
    else:  # pragma: no cover - 旧行为必须保持
        raise AssertionError("未获严格证据批准的网格变化必须仍然中止，不得静默刷新")
    assert not saved


# ================================================================ 3) 统计与计数
def _vision20():
    vision = farm_mod.FarmVision.__new__(farm_mod.FarmVision)
    vision.grid = list(GRID_20)
    vision.bgr = lambda image: np.zeros((1920, 852, 3), dtype=np.uint8)
    vision.plot_points = lambda image, grid=None: [(10, 10)] * len(grid or vision.grid)
    return vision


def _classifier(cells_state):
    def classify(frame, points):
        out = []
        for cell, point in zip(GRID_20, points, strict=True):
            out.append((cells_state.get(cell, 'unknown'), point))
        return out
    return classify


def test_plot_census_distinguishes_growing_and_empty_without_counting_locked_grass():
    vision = _vision20()
    states = {cell: 'plant' for cell in ROWS_16}
    states.update({cell: 'empty' for cell in ROW5_NEW})
    vision.classify_plots = _classifier(states)
    runner = SimpleNamespace(vision=vision, log=lambda *_: None)
    image = Image.new("RGB", (852, 1920), (0, 0, 0))

    census = farm_mod.FarmRunner.plot_census(runner, image)
    assert census["total"] == 20, "只统计已解锁地块，第 6 排未解锁绿草不在网格内"
    assert census["growing"] == 16 and census["empty"] == 4 and census["unknown"] == 0
    assert census["empty_cells"] == ROW5_NEW
    assert all(cell not in census["empty_cells"] for cell in ROW6_GRASS)

    logs: list[str] = []
    runner.log = logs.append
    farm_mod.FarmRunner.log_plot_census(runner, census)
    assert any("已解锁 20 格（生长中 16 格、空地 4 格）" in line for line in logs), logs


def test_visual_counts_drive_harvest_and_sow_click_numbers():
    # 20 格全空（含 16 收后 + 4 新解锁）：播种点击次数必须是 20，而非旧缓存 16
    all_empty = {"total": 20, "growing": 0, "empty": 20, "unknown": 0}
    assert farm_mod.sow_click_count(all_empty, 20) == 20
    # 混合（16 生长中 + 4 空地）：只补空地 4 次
    mixed = {"total": 20, "growing": 16, "empty": 4, "unknown": 0}
    assert farm_mod.sow_click_count(mixed, 20) == 4
    # 未确认格占比过高时安全回退全部盘点数，不擅自杀少
    unsure = {"total": 20, "growing": 4, "empty": 4, "unknown": 12}
    assert farm_mod.sow_click_count(unsure, 20) == 20

    # 收获：16 块成熟 + 4 块未成熟空地 → 只按实际可收获数 16 点击收获篮
    assert farm_mod.harvest_click_count(mixed, 20) == 16
    all_plant = {"total": 20, "growing": 20, "empty": 0, "unknown": 0}
    assert farm_mod.harvest_click_count(all_plant, 20) == 20


# ================================================================ 3b) 空地补种
def _supplement_runner(tmp_path: Path, census, *, first_state='empty'):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.log_server = None
    logs: list[str] = []
    runner.log = logs.append
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    vision = SimpleNamespace(
        grid=list(GRID_20),
        bgr=lambda image: frame,
        clear_garden_frame=lambda image, frame_, anchor_confirmed=False: True,
        seedbar_positions=None,
    )
    runner.vision = vision
    runner.seed_template = object()       # 已内置种子模板
    runner.crop_name = "黄色向日葵"
    runner.phase = "inspect"
    runner.observed_maturity_at = 1000.0  # 旧 16 块的最早成熟时间
    runner._plot_census = census
    runner.plot_census = lambda image: census
    runner.transition_screenshot = lambda *a, **k: Image.new("RGB", (852, 1920), (12, 34, 56))
    runner.garden_page = lambda image, normalized_frame=None: ("garden", 1.0, None)
    runner.is_reward_popup = lambda image: False
    runner.refresh_live_crop = lambda before_sow=False: None
    runner.device_seed_path = lambda: None
    runner.crop_position = lambda image: ((400, 1700), image)
    runner.confirm_seed = lambda image: (400, 1700)
    runner.finish_countdown = lambda image: None
    runner.record_planting = lambda confirmed: None
    runner.probe_points = lambda image: [(10, 10)] * 20
    state = {"probe": 0}
    probes: list[int] = []
    clicks: list[tuple] = []

    def probe_plot(points, index, label, phase, **kw):
        probes.append(index)
        state["probe"] += 1
        if state["probe"] == 1:
            return first_state, Image.new("RGB", (852, 1920), (20, 20, 20)), None
        # 补种后回查：读到新作物倒计时（更晚成熟），验证不会被覆盖为唯一调度
        runner.observed_maturity_at = 5000.0
        runner.confirmed_countdown_frame = points
        return "growing", Image.new("RGB", (852, 1920), (30, 30, 30)), None

    def click_batch(position, count, on_attempt=None, *, harvest=False):
        clicks.append((position, count, harvest))
        return count

    runner.probe_plot = probe_plot
    runner.click_batch = click_batch
    return runner, logs, probes, clicks


def test_supplement_plants_only_empty_plots_and_keeps_earliest_maturity(tmp_path):
    mixed = {"total": 20, "growing": 16, "empty": 4, "unknown": 0, "empty_cells": list(ROW5_NEW)}
    runner, logs, probes, clicks = _supplement_runner(tmp_path, mixed)
    image = Image.new("RGB", (852, 1920), (0, 0, 0))

    planted = farm_mod.FarmRunner.supplement_empty_plots(runner, image)

    assert planted == 4, "补种数量必须等于实际空地数 4，而不是已解锁总数 20"
    assert probes and probes[0] in [GRID_20.index(c) for c in ROW5_NEW], "应优先检查第 5 排新解锁空地之一"
    assert len(clicks) == 1 and clicks[0][1] == 4 and clicks[0][2] is False
    assert any("按实际空地数 4 块补种" in line for line in logs), logs
    assert any("空地补种完成：4 块" in line for line in logs), logs
    assert runner.observed_maturity_at == 1000.0, "新作物更晚成熟，不能覆盖旧批次更早的成熟调度"


def test_supplement_aborts_when_probe_is_not_empty(tmp_path):
    mixed = {"total": 20, "growing": 16, "empty": 4, "unknown": 0, "empty_cells": list(ROW5_NEW)}
    runner, logs, _probes, clicks = _supplement_runner(tmp_path, mixed, first_state="growing")
    image = Image.new("RGB", (852, 1920), (0, 0, 0))

    planted = farm_mod.FarmRunner.supplement_empty_plots(runner, image)

    assert planted == 0
    assert clicks == [], "回执不是空地时绝不点击种子、绝不碰已种地块"
    assert any("本轮不补种" in line for line in logs), logs


def test_supplement_noop_when_no_empty_cells(tmp_path):
    only_growing = {"total": 20, "growing": 20, "empty": 0, "unknown": 0, "empty_cells": []}
    runner, logs, probes, clicks = _supplement_runner(tmp_path, only_growing)
    planted = farm_mod.FarmRunner.supplement_empty_plots(
        runner, Image.new("RGB", (852, 1920), (0, 0, 0)))
    assert planted == 0 and probes == [] and clicks == []


# ================================================================ 4) 同轮抽查仍走已校准网格快路径
def test_calibrated_fast_path_still_skips_native_relayout(monkeypatch):
    board = [520.0, 1127.0, 90.0, 42.0]
    layout = farm_board.BoardLayout(*board, manual=True)
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    native = {"n": 0}

    class _Vision:
        verified_garden_frame = None

        def bgr(self, img):
            return frame

        def board_layout(self, img, force=False, normalized_frame=None):
            native["n"] += 1
            return layout

        def track_confirmed_layout(self, fr, prev):
            return None

        def remember_verified_frame(self, img, chosen):
            self.verified_garden_frame = (img, chosen)

    vision = _Vision()
    runner = SimpleNamespace(vision=vision)
    logs: list[str] = []
    monkeypatch.setattr(grid_guard, "_board_module", lambda: SimpleNamespace(
        BoardLayout=farm_board.BoardLayout,
        board_centers_are_safe=farm_board.board_centers_are_safe,
        verify_open_layout=lambda fr, lay, confirmed=False: True,
    ))
    assert grid_guard.apply(runner, SimpleNamespace(values={"confirmed_board": board}), logs.append)
    assert vision.board_layout(image) == layout
    assert native["n"] == 0, "同一轮内部抽查仍必须命中已校准网格快路径（不调用原生全量重排）"
    assert any("静态对齐校验通过" in line for line in logs)
