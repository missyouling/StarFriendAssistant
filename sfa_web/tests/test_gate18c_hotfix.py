"""Gate 18C-Hotfix：根治 22 格锚点污染 + 成熟金花误判空地（点穿背包）+ 异构收种抽查闭环。

覆盖 5 项修复：
  1. AnchorTracker 扩增准入（网格对齐 + 土面复核 + 连续 ≥2 帧）与 22→20 自动收缩纠偏；
  2. 16 成熟金花 + 4 暗红幼苗合成帧：plot_census() 与 plot_ledger.classify_visual_feature()
     的 empty 数均为 0，group_features 准确分为 2 群；
  3. 16 成熟 + 2 幼苗 + 2 空地：播种仅对 2 块空地发 2 次点击（绝不 19/20 次点穿背包）；
  4. 收获后抽查（inspect_batch_samples）只从本次操作的 target_cells 选点，绝不点未收获幼苗；
  5. 完整异构端到端闭环（16 成熟 + 4 幼苗）：主抽查幼苗（剩 10500s）+ 次代表格命中 mature
     → 立即收种 16 格成熟子批、不动 4 格幼苗、更新台账并按最早成熟时间休眠。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image
from sfa_web.adapter import grid_anchor
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import plot_ledger as pl
from sfa_web.services import sample_registry

GRID_20 = [(row, col) for row in range(4) for col in range(5)]


def _hsv_bgr(h, s, v):
    return cv2.cvtColor(np.uint8([[[h, s, v]]]), cv2.COLOR_HSV2BGR)[0, 0]


def _points(cells=GRID_20):
    return {cell: (110 + cell[1] * 180, 380 + cell[0] * 190) for cell in cells}


def _hetero_frame(*, golden_cells, red_cells, cells=GRID_20):
    """合成 852×1920 花园帧：暗褐裸土底 + 高亮金黄成熟花冠 + 暗红幼苗 + 纯裸土空地。"""
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    frame[:, :] = _hsv_bgr(15, 130, 130)
    points = _points(cells)
    golden = _hsv_bgr(22, 220, 240)
    red = _hsv_bgr(2, 180, 110)
    for cell, (x, y) in points.items():
        if cell in golden_cells:
            frame[y - 26:y + 10, x - 18:x + 18] = golden
        elif cell in red_cells:
            frame[y - 12:y + 8, x - 10:x + 10] = red
    return frame, points


def _vision(frame, points, cells=GRID_20, classify=None):
    vision = farm_mod.FarmVision.__new__(farm_mod.FarmVision)
    vision.grid = list(cells)
    vision.bgr = lambda image: frame
    vision.plot_points = lambda image, grid=None: [points[cell] for cell in (grid or cells)]
    vision.classify_plots = classify or (lambda fr, pts: [("empty", pt) for pt in pts])
    return vision


# ================================================================ 1) 锚点防污染 + 22→20 收缩
def test_anchor_expand_requires_two_frames_aligned_soil(tmp_path):
    grid_anchor.write(tmp_path, GRID_20, source="test")
    anchor = grid_anchor.AnchorTracker(tmp_path)
    assert anchor.count == 20
    # 4 个紧邻且网格对齐的新格（第 5 行），第 1 帧不得扩增
    new_row = [(4, col) for col in range(5)]
    strict = sorted(set(GRID_20) | set(new_row))
    soil_ok = lambda cell: True  # noqa: E731
    merged, _, new_cells = anchor.update_from_detection(strict, [], allow_expand=True,
                                                        soil_check=soil_ok, frame=object())
    assert new_cells == [] and anchor.count == 20
    assert all(cell not in merged for cell in new_row), "单帧新格不得进入本轮网格"
    assert len(grid_anchor.read(tmp_path)) == 20
    # 第 2 帧严格确认后才扩增
    _, _, new_cells = anchor.update_from_detection(strict, [], allow_expand=True,
                                                   soil_check=soil_ok, frame=object())
    assert sorted(new_cells) == new_row
    assert anchor.count == 25 and len(grid_anchor.read(tmp_path)) == 25

    # 同一帧重复调用不重复计数
    other = tmp_path / "b"
    grid_anchor.write(other, GRID_20, source="test")
    anchor2 = grid_anchor.AnchorTracker(other)
    frame = object()
    anchor2.update_from_detection(strict, [], allow_expand=True, soil_check=soil_ok, frame=frame)
    anchor2.update_from_detection(strict, [], allow_expand=True, soil_check=soil_ok, frame=frame)
    assert anchor2.count == 20, "同一帧重复调用不得凑满 2 帧门槛"


def test_anchor_rejects_grass_and_misaligned_cells(tmp_path):
    grid_anchor.write(tmp_path, GRID_20, source="test")
    anchor = grid_anchor.AnchorTracker(tmp_path)
    # 绿色草皮格（土面复核不通过）连续多帧都不得扩增
    grass = [(0, 5), (1, 5)]
    strict = sorted(set(GRID_20) | set(grass))
    for _ in range(4):
        _, _, new_cells = anchor.update_from_detection(
            strict, [], allow_expand=True, soil_check=lambda cell: cell not in grass,
            frame=object())
        assert new_cells == []
    assert anchor.count == 20
    # 与锚点不相邻/未对齐的远处格永不扩增
    far = [(5, 5), (5, 0)]
    strict_far = sorted(set(GRID_20) | set(far))
    for _ in range(3):
        _, _, new_cells = anchor.update_from_detection(
            strict_far, [], allow_expand=True, soil_check=lambda cell: True, frame=object())
        assert new_cells == []
    assert anchor.count == 20


def test_anchor_auto_shrinks_22_ghost_anchor_to_20(tmp_path):
    ghosts = [(4, 5), (4, 6)]
    polluted = sorted(set(GRID_20) | set(ghosts))
    grid_anchor.write(tmp_path, polluted, source="polluted")
    logs: list[str] = []
    anchor = grid_anchor.AnchorTracker(tmp_path, logs.append)
    assert anchor.count == 22

    # 前 2 次仅累计，不提前收缩
    for _ in range(2):
        merged, _, _ = anchor.update_from_detection(GRID_20, [], allow_expand=False,
                                                    frame=object())
        assert anchor.count == 22 and len(merged) == 20
        assert not any("[锚点纠偏]" in line for line in logs)
    # 第 3 次稳定检出 20 格且待补证 0 → 自动收缩
    anchor.update_from_detection(GRID_20, [], allow_expand=False, frame=object())
    assert anchor.count == 20
    assert sorted(anchor.last_shrunk) == ghosts
    assert sorted(grid_anchor.read(tmp_path)) == sorted(GRID_20)
    assert any("[锚点纠偏] 连续 3 次稳定检出 20 格，已清除 2 个幽灵锚点" in line
               for line in logs), logs

    # 待补证非空（满作物遮挡）时不收缩
    keep_dir = tmp_path / "c"
    grid_anchor.write(keep_dir, polluted, source="polluted")
    keep = grid_anchor.AnchorTracker(keep_dir)
    for _ in range(4):
        keep.update_from_detection(GRID_20, [(4, 0)], allow_expand=False, frame=object())
    assert keep.count == 22, "存在待补证格（遮挡）时不得误收缩"
    # 多余格土面复核成立（真土）时不收缩
    real_dir = tmp_path / "d"
    grid_anchor.write(real_dir, polluted, source="polluted")
    real = grid_anchor.AnchorTracker(real_dir)
    for _ in range(4):
        real.update_from_detection(GRID_20, [], allow_expand=False,
                                   soil_check=lambda cell: True, frame=object())
    assert real.count == 22, "多余锚点土面复核成立（真土）时不得收缩"


def test_ledger_prunes_ghost_slots_after_anchor_shrink(tmp_path):
    path = pl.ledger_path(tmp_path, 7, "fp")
    ledger = pl.PlotLedger(path, "fp", now=100)
    ledger.ensure_grid(GRID_20 + [(5, 0), (5, 2)], now=100)
    assert len(ledger.slots) == 22
    removed = ledger.prune_to_grid(GRID_20)
    assert sorted(removed) == ["5,0", "5,2"]
    assert len(ledger.slots) == 20


# ================================================================ 2) 成熟金花 + 幼苗双算法不误判空地
def test_mature_golden_flowers_and_red_seedlings_never_counted_empty(env):
    golden = set(GRID_20[:16])
    red = set(GRID_20[16:])
    frame, points = _hetero_frame(golden_cells=golden, red_cells=red)
    vision = _vision(frame, points)
    census = farm_mod.FarmRunner.plot_census(
        SimpleNamespace(vision=vision, log=lambda *_: None), Image.new("RGB", (852, 1920)))
    assert census["total"] == 20
    assert census["empty"] == 0 and census["empty_cells"] == [], census
    assert census["growing"] == 20, census

    # classify_plots 回报 unknown（成熟金花常落入 unknown）也必须补判为有作物
    vision_unknown = _vision(frame, points,
                             classify=lambda fr, pts: [("unknown", pt) for pt in pts])
    census2 = farm_mod.FarmRunner.plot_census(
        SimpleNamespace(vision=vision_unknown, log=lambda *_: None),
        Image.new("RGB", (852, 1920)))
    assert census2["empty"] == 0 and census2["growing"] == 20, census2

    # plot_ledger.classify_visual_feature：逐格绝对特征 empty 数 = 0，且准确分为 2 群
    features = {}
    for cell, point in points.items():
        features[f"{cell[0]},{cell[1]}"] = farm_mod.plot_visual_feature(frame, point)
    states = [pl.classify_visual_feature(features[f"{r},{c}"]) for r, c in GRID_20]
    assert states.count("empty") == 0, states
    groups = pl.group_features(GRID_20, features)
    assert len(groups) == 2, groups
    by_state = {group["state"]: group["cells"] for group in groups}
    assert "mature" in by_state, groups
    mature_cells = {tuple(int(part) for part in key.split(",")) for key in by_state["mature"]}
    assert golden <= mature_cells
    assert all(cell not in mature_cells for cell in red)
    others = [group for group in groups if group["state"] != "mature"]
    other_cells = {tuple(int(part) for part in key.split(","))
                   for key in others[0]["cells"]}
    assert other_cells == red


# ================================================================ 3) 防点穿背包：精确空地数
def _supplement_context(tmp_path, census, empty_cells):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.log_server = None
    logs: list[str] = []
    runner.log = logs.append
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    points = _points()
    runner.vision = SimpleNamespace(
        grid=list(GRID_20),
        bgr=lambda image: frame,
        plot_points=lambda image, grid=None: [points[cell] for cell in (grid or GRID_20)],
        clear_garden_frame=lambda image, frame_, anchor_confirmed=False: True,
        seedbar_positions=None)
    runner.seed_template = object()
    runner.crop_name = "黄色时光珀"
    runner.phase = "inspect"
    runner.observed_maturity_at = 1000.0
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
    runner.probe_points = lambda image: [points[cell] for cell in GRID_20]
    response_image = Image.new("RGB", (852, 1920), (77, 88, 99))
    state = {"probes": 0}
    probes: list[int] = []
    clicks: list[tuple] = []

    def probe_plot(ppoints, index, label, phase, **kwargs):
        probes.append(index)
        state["probes"] += 1
        if state["probes"] == 1:
            return "empty", response_image, None
        runner.observed_maturity_at = 5000.0
        return "growing", response_image, None

    def click_batch(position, count, on_attempt=None, *, harvest=False):
        clicks.append((position, count, harvest))
        return count

    runner.probe_plot = probe_plot
    runner.click_batch = click_batch
    runner.close_overlay = lambda image, force=False, page_only=False: image
    runner.dismiss_garden_overlay = lambda **kwargs: None
    return SimpleNamespace(runner=runner, logs=logs, probes=probes, clicks=clicks)


def test_sow_uses_exact_empty_cells_not_mature_or_seedlings(env, tmp_path):
    golden = set(GRID_20[:16])
    red = set(GRID_20[16:18])
    empty_cells = set(GRID_20[18:])
    frame, points = _hetero_frame(golden_cells=golden, red_cells=red)
    vision = _vision(frame, points)
    census = farm_mod.FarmRunner.plot_census(
        SimpleNamespace(vision=vision, log=lambda *_: None), Image.new("RGB", (852, 1920)))
    assert census["empty"] == 2 and sorted(census["empty_cells"]) == sorted(empty_cells), census
    assert census["growing"] == 18

    # supplement_empty_plots 只对 2 块空地发 2 次点击（绝不对 19/20 格盲点）
    ctx = _supplement_context(tmp_path, census, empty_cells)
    planted = farm_mod.FarmRunner.supplement_empty_plots(
        ctx.runner, Image.new("RGB", (852, 1920)))
    assert planted == 2, ctx.logs
    assert len(ctx.clicks) == 1 and ctx.clicks[0][1] == 2, ctx.clicks
    assert all(GRID_20[index] in empty_cells for index in ctx.probes), ctx.probes


# ================================================================ 4) 抽查只点目标子集
def test_post_harvest_probe_only_targets_operated_cells(tmp_path):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.log_server = None
    logs: list[str] = []
    runner.log = logs.append
    runner.vision = SimpleNamespace(grid=list(GRID_20))
    runner.phase = "inspect"
    runner.observed_maturity_at = None
    runner.maturity_placeholder = False
    runner.crop_name = "黄色时光珀"
    runner.minutes = 10
    runner._last_probe_remaining = None
    runner._last_probe_cell = None
    # 本次只收获 16 格成熟（GRID_20[0..15]）；plot #10（索引 9）未参与收获
    target_cells = [cell for index, cell in enumerate(GRID_20) if index < 16 and index != 9]
    seedling = GRID_20[9]
    runner._probe_target_cells = list(target_cells)
    runner.prepare_batch_probe = lambda image, label, expected, **kw: [
        (100 + cell[1] * 10, 100 + cell[0] * 10) for cell in expected]
    probed: list[int] = []

    def probe_plot(points, index, label, phase, **kwargs):
        probed.append(index)
        return "empty", Image.new("RGB", (852, 1920), (1, 2, 3)), None

    runner.probe_plot = probe_plot
    state, _image, _basket = farm_mod.FarmRunner.inspect_batch_samples(
        runner, Image.new("RGB", (852, 1920)), "收获", sample_limit=2)
    assert state == "empty"
    assert probed, "必须执行收获后抽查"
    allowed = {GRID_20.index(cell) for cell in target_cells}
    assert all(index in allowed for index in probed), (probed, allowed)
    assert GRID_20.index(seedling) not in probed, "绝不抽查未参与收获的幼苗格（plot #10）"

    # 无目标子集时保持旧行为（全盘中心优先）
    runner._probe_target_cells = None
    probed.clear()
    farm_mod.FarmRunner.inspect_batch_samples(
        runner, Image.new("RGB", (852, 1920)), "收获", sample_limit=1)
    assert probed and probed[0] == GRID_20.index((1, 2))


# ================================================================ 5) 完整异构端到端闭环
def test_hetero_end_to_end_harvests_only_mature_group_and_waits_earliest(env, tmp_path):
    golden = set(GRID_20[:16])
    red = set(GRID_20[16:])
    frame, points = _hetero_frame(golden_cells=golden, red_cells=red)
    sample_registry.update_policy({"farm_engine_mode": "legacy",
                                   "hetero_ledger_mode": "active",
                                   "hetero_convergence_minutes": 15})
    image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    runner = _hetero_cycle_runner(tmp_path, frame, points, image)

    harvested, planted = farm_mod.FarmRunner._run_cycle(runner)
    assert (harvested, planted) == (16, 16), runner.logs[-10:]
    assert runner.harvest_clicks and runner.harvest_clicks[0] == 16
    assert runner.sow_clicks and runner.sow_clicks[0] == 16
    # 4 格幼苗绝不被收获也不被补种覆盖
    seedling_keys = {f"{r},{c}" for r, c in red}
    assert runner.harvested_keys and not (set(runner.harvested_keys) & seedling_keys)
    assert runner.sown_keys and not (set(runner.sown_keys) & seedling_keys)
    for key in seedling_keys:
        slot = runner._ledger.slots[key]
        assert slot["state"] == "growing", slot
        assert slot["maturity_at"] >= runner.now + 10000
    # 台账按最早成熟时间休眠（新补种 10 分钟批次比 10500 秒的幼苗更早）
    deadline = runner._ledger.next_maturity_deadline()
    assert deadline is not None and deadline <= runner.now + 10 * 60 + 5
    assert runner.observed_maturity_at <= runner.now + 10 * 60 + 5
    assert any("异构核查闭环" in line or "代表格复核" in line for line in runner.logs), runner.logs[-12:]


def _hetero_cycle_runner(tmp_path, frame, points, image):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.owner_user_id = 31
    runner.log_server = None
    logs: list[str] = []
    runner.logs = logs
    runner.log = logs.append
    runner.stop = threading.Event()
    runner.crop_name = "黄色时光珀"
    runner.minutes = 10
    runner.device = SimpleNamespace(verified_fingerprint="f" * 16)
    runner.vision = _vision(frame, points)
    runner.vision.remember_seedbar = lambda img: None
    runner.last_image = image
    runner.retry_soon = False
    runner.batch_retry_seconds = None
    runner.observed_maturity_at = None
    runner.maturity_placeholder = False
    runner.confirmed_countdown_frame = None
    runner.confirmed_harvest_frame = None
    runner.seedbar_before_slide = None
    runner.deferred_countdown_frame = None
    runner.seed_template = object()
    runner.device_seed_path = lambda: None
    runner.pending_phase = None
    runner.verify_pending_after_reconnect = False
    runner._last_probe_remaining = None
    runner._last_probe_cell = None
    runner._fast_timer_expected = False
    runner.now = int(time.time())

    runner.refresh_live_crop = lambda before_sow=False: None
    runner.prepare_garden = lambda: image
    runner.detect_daily_grid = lambda img, force=False: img
    runner.daily_grid_identity = lambda: {"fingerprint": "fp-hetero"}
    runner.transition_screenshot = lambda *a, **k: image
    runner.screenshot = lambda *a, **k: image
    runner.garden_page = lambda img, normalized_frame=None: ("garden", 1.0, None)
    runner.is_reward_popup = lambda img: False

    # 主抽查命中幼苗（剩余 10500 秒）；代表格复核命中 mature（收获篮）
    probe_calls = {"n": 0}

    def probe_plot(ppoints, index, label, phase, **kwargs):
        probe_calls["n"] += 1
        runner._last_probe_cell = tuple(GRID_20[index])
        if probe_calls["n"] == 1:
            runner._last_probe_remaining = 10500
            runner.observed_maturity_at = time.time() + 10500
            return "growing", image, None
        runner._last_probe_remaining = None
        runner.observed_maturity_at = time.time() + 10500
        return "mature", image, (450, 1700)

    runner.probe_plot = probe_plot
    runner.probe_points = lambda img: [points[cell] for cell in GRID_20]
    runner.inspect_plot = lambda img, phase: probe_plot([], 16, "检查本批状态", "inspect")
    runner.finish_countdown = lambda img: None
    runner.safe_batch_harvest_point = lambda img, basket: (450, 1700)
    runner.confirm_ui_heal = lambda *a, **k: None
    runner.heal_ui_control = lambda *a, **k: None
    runner.mark_pending = lambda phase: {"phase": phase}
    runner.save_pending = lambda record: None
    runner.clear_pending = lambda: None
    runner.record_decision = lambda *a, **k: None
    runner.record_planting = lambda confirmed: None
    runner.cancel_uproot_confirm = lambda img: False

    runner.harvest_clicks = []
    runner.sow_clicks = []
    runner.harvested_keys = []
    runner.sown_keys = []

    def click_batch(pos, count, on_attempt=None, *, harvest=False):
        if harvest:
            runner.harvest_clicks.append(count)
            runner.harvested_keys = [f"{r},{c}" for r, c in (runner._hetero_target_cells or [])]
        else:
            runner.sow_clicks.append(count)
            runner.sown_keys = [f"{r},{c}" for r, c in (runner._replant_target_cells or [])]
        return count

    runner.click_batch = click_batch
    runner.verify_dispatched_batch = lambda img, batch, count, sent: img
    runner.crop_position = lambda img: ((400, 1700), img)
    runner.confirm_seed = lambda img: (400, 1700)
    runner._ledger_identity = lambda: "fp-hetero"
    return runner
