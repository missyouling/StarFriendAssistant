"""Gate 20E：蓝图引擎「末株齐熟唤醒」+「一次性连收连播（5 图极速闭环）」+ 蓝图全盘回写。

真机通宵证据：
  1. 外层提前 ~24 秒早醒，进园首点「剩余 1 秒」，白耗 20 秒 + 3 张图；
  2. 满盘 20/20 收获按 6+6+6+2、播种按 4×5 拆得太碎，整轮 13 张图 ~63 秒；
  3. 播满 20 格后蓝图只回写 6 格 growing，多跑 80 秒无效 Stage 4 抽查。
"""
from __future__ import annotations

import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from sfa_web.adapter import power
from sfa_web.adapter.runner import wake_lead_seconds
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import sample_registry

LAYOUT = BoardLayout(520.0, 1127.0, 90.0, 42.0, manual=True)
GRID_20 = [(row, col) for row in range(5) for col in range(4)]
LOCKED_4 = [(5, col) for col in range(4)]
NOW = 1_800_000_000.0


def _hsv_bgr(h, s, v):
    return tuple(int(x) for x in cv2.cvtColor(np.uint8([[[h, s, v]]]),
                                              cv2.COLOR_HSV2BGR)[0, 0])


SOIL = (15, 130, 130)
GRASS = (60, 140, 120)
GOLD = (22, 220, 240)
RED = (2, 180, 110)


def _frame(states, locked=LOCKED_4):
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = _hsv_bgr(*SOIL)
    for cell in locked:
        x, y = LAYOUT.point(*cell)
        frame[y - 34:y + 12, x - 22:x + 22] = _hsv_bgr(*GRASS)
    for cell, state in states.items():
        x, y = LAYOUT.point(*cell)
        if state == "mature":
            frame[y - 30:y + 8, x - 18:x + 18] = _hsv_bgr(*GOLD)
        elif state == "growing":
            frame[y - 16:y + 2, x - 9:x + 9] = _hsv_bgr(*RED)
    return frame


class PlotResponseUnconfirmed(Exception):
    """与 farm.PlotResponseUnconfirmed 同名，供蓝图引擎按类名快速止损识别。"""


PlotResponseUnconfirmed.__name__ = "PlotResponseUnconfirmed"


class FakeVision:
    def __init__(self, frame, unlocked=GRID_20):
        self.frame = frame.copy() if hasattr(frame, "copy") else frame
        self.grid = [tuple(cell) for cell in unlocked]
        self.calibrated_board = SimpleNamespace(layout=LAYOUT)
        self.verified_garden_frame = None
        self.seedbar = False
        self.basket = True

    def bgr(self, image):
        return self.frame

    def seedbar_visible(self, image, normalized_frame=None):
        return bool(self.seedbar)

    def basket_position(self, image, normalized_frame=None):
        return (450, 1700) if self.basket else None


class FakeRunner:
    """Gate 20E 面板自终止 mock：面板按真实触摸序号消失，支持吞点击与时钟推进。"""

    def __init__(self, tmp_path, frame, *, responses=None, harvest_close_after=None,
                 harvest_cells=(), sow_close_after=None, sow_opens_seedbar=False,
                 auto_seedbar_after_harvest=False, advance_on_sow=0.0,
                 fingerprint="fp-gate20e", minutes=10, crop_name="黄色时光珀"):
        self.data = Path(tmp_path)
        self.owner_user_id = 7
        self.logs = []
        self.log = self.logs.append
        self.crop_name = crop_name
        self.minutes = minutes
        self.stop = threading.Event()
        self.phase = "idle"
        self.retry_soon = False
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self._blueprint_remaining_seconds = None
        self.device = SimpleNamespace(device="dev-1", verified_fingerprint=fingerprint)
        self.vision = FakeVision(frame)
        self.last_image = Image.new("RGB", (852, 1920), (30, 60, 30))
        self._last_probe_remaining = None
        self._responses = deque(responses or [])
        self.clicks = []
        self.click_phases = []
        self.batches = []
        self.waits = []
        self.screenshots = 0
        self.cleaned = 0
        self.crop_position_calls = 0
        self.seed_pos = (430, 1700)
        self.seed_ready = False
        self.harvest_point = (450, 1700)
        self.harvest_close_after = harvest_close_after
        self.harvest_cells = tuple(harvest_cells)
        self.sow_close_after = sow_close_after
        self.sow_opens_seedbar = bool(sow_opens_seedbar)
        self.auto_seedbar_after_harvest = bool(auto_seedbar_after_harvest)
        self.advance_on_sow = float(advance_on_sow)
        self.clock_ref = {"t": NOW}
        self.harvest_sent = 0
        self.sow_sent = 0
        self._seq = 0
        self.raise_unconfirmed = False
        self.unconfirmed_cells = set()
        self._last_click_cell = None
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}

    def _paint_empty(self, cell):
        x, y = LAYOUT.point(*cell)
        self.vision.frame[y - 34:y + 12, x - 22:x + 22] = _hsv_bgr(*SOIL)

    def _next_image(self):
        self._seq += 1
        self.last_image = Image.new("RGB", (852, 1920),
                                    (30, 60, (30 + self._seq) % 220))
        return self.last_image

    def transition_screenshot(self, *args, **kwargs):
        self.screenshots += 1
        return self.last_image

    def screenshot(self, *args, **kwargs):
        self.screenshots += 1
        return self.last_image

    def wait(self, seconds):
        self.waits.append(seconds)

    @staticmethod
    def _cell_of(point):
        point = tuple(point)
        for row in range(6):
            for col in range(4):
                if all(abs(a - b) <= 3 for a, b in zip(LAYOUT.point(row, col), point, strict=True)):
                    return (row, col)
        return None

    def click(self, point, reference=None):
        self.clicks.append(tuple(point))
        self.click_phases.append(self.phase)
        self._last_click_cell = self._cell_of(point)
        if self.phase == "sow" and self.sow_opens_seedbar:
            self.vision.seedbar = True
            self.seed_ready = False

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        count = int(count)
        if harvest:
            self.harvest_sent += count
            self._next_image()
            actual = count
            if self.harvest_close_after is not None \
                    and self.harvest_sent >= self.harvest_close_after:
                actual = max(1, count - (self.harvest_sent - self.harvest_close_after))
                self.harvest_sent = self.harvest_close_after
                self.vision.basket = False
                for cell in self.harvest_cells:
                    self._paint_empty(cell)
                if self.auto_seedbar_after_harvest:
                    self.vision.seedbar = True
                    self.sow_opens_seedbar = True
            self.batches.append({"point": tuple(point), "count": actual,
                                 "harvest": True, "chunk": chunk_size})
            return actual
        self.sow_sent += count
        self._next_image()
        if self.advance_on_sow:
            self.clock_ref["t"] += self.advance_on_sow
        actual = count
        if self.sow_close_after is not None and self.sow_sent >= self.sow_close_after:
            actual = max(1, count - (self.sow_sent - self.sow_close_after))
            self.sow_sent = self.sow_close_after
            self.vision.seedbar = False
        self.batches.append({"point": tuple(point), "count": actual,
                             "harvest": False, "chunk": chunk_size})
        return actual

    def read_plot_response(self, *, max_frames=3):
        if getattr(self, "raise_unconfirmed", False):
            raise PlotResponseUnconfirmed("点击地块后无法确认倒计时、收获篮或作物栏（3/3）")
        if self._last_click_cell in self.unconfirmed_cells:
            raise PlotResponseUnconfirmed(
                f"点击第 {self._last_click_cell} 格后无法确认倒计时、收获篮或作物栏（3/3）")
        if self._responses:
            state, remaining, basket = self._responses.popleft()
        else:
            state, remaining, basket = ("growing", 600, None)
        if state == "empty":
            # Gate 20F：游戏语义 —— 点开作物栏即 state=empty，作物栏进入打开态
            self.vision.seedbar = True
            self.seed_ready = False
        self._last_probe_remaining = remaining
        return state, self.last_image, basket

    def safe_batch_harvest_point(self, image, basket):
        return self.harvest_point

    def confirm_seed(self, image):
        if self.vision.seedbar and self.seed_ready:
            return self.seed_pos
        return None

    def crop_position(self, image):
        self.crop_position_calls += 1
        self.seed_ready = True
        return self.seed_pos, image

    def _supplement_panel_cleanup(self, frame=None, label=""):
        self.cleaned += 1
        self.vision.seedbar = False
        self.vision.basket = True
        return True

    def dismiss_garden_overlay(self, **kwargs):
        self.cleaned += 1
        self.vision.seedbar = False
        return self.last_image

    def live_setting(self, key, default=None):
        return self.settings.get(key, default)

    def _cloud_model_endpoint(self):
        return None

    def daily_grid_identity(self):
        return {"fingerprint": self.device.verified_fingerprint}


@pytest.fixture()
def blueprint_policy(env):
    sample_registry.update_policy({"farm_engine_mode": "blueprint",
                                   "hetero_convergence_minutes": 15})
    yield


def _inspect_clicks(runner):
    return [p for p, phase in zip(runner.clicks, runner.click_phases, strict=True)
            if phase == "inspect"]


# ================================================================ 1) 满盘一次性 20 连收 + 20 连播
def test_full_garden_burst_harvest_20_and_burst_sow_20_reusing_closing_frame(
        env, blueprint_policy, tmp_path):
    frame = _frame({cell: "mature" for cell in GRID_20})
    runner = FakeRunner(
        tmp_path, frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=20, harvest_cells=GRID_20, sow_close_after=20,
        sow_opens_seedbar=True,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    harvest = [b for b in runner.batches if b["harvest"]]
    sow = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in harvest] == [20], "满盘到期应 1 条批量指令 20 连收"
    assert [b["count"] for b in sow] == [20], "确切空地应 1 条批量指令 20 连播"
    assert len(runner.batches) == 2, f"全轮核心仅 2 条批量触摸指令：{runner.batches}"
    assert (harvested, planted) == (20, 20)
    # 复用收获篮关闭帧：收获1张 + 开栏1张 + 播种复查1张 = 3 张（不再额外多截）
    assert runner.screenshots == 3, f"应复用收获关闭帧，实际截图 {runner.screenshots} 张"
    # 蓝图：20 格全部 growing（落种结束时刻 + minutes*60），0 空/0 熟，跳过 Stage 4
    assert len(blueprint.by_state("growing")) == 20
    assert len(blueprint.by_state("empty")) == 0
    assert len(blueprint.by_state("mature")) == 0
    assert all(abs(c.maturity_at - (NOW + 600)) < 1
               for c in blueprint.by_state("growing"))
    assert _inspect_clicks(runner) == []
    assert any("全盘收获完成：共触摸 20 次" in line for line in runner.logs), runner.logs
    assert any("全盘播种完成：共触摸 20 次" in line for line in runner.logs), runner.logs
    assert any("跳过 Stage 4" in line for line in runner.logs), runner.logs
    # 末株齐熟缓冲：observed = max(maturity) + 10s
    assert abs(runner.observed_maturity_at - (NOW + 610)) < 1


# ================================================================ 2) 吞点击自动安全补尾
def test_burst_swallowed_taps_auto_safe_tail_and_hard_cap(env, blueprint_policy,
                                                           tmp_path):
    frame = _frame({cell: "mature" for cell in GRID_20})
    # 20 击连收后吞 2 击（第 22 下才关闭）；20 击连播后吞 1 击（第 21 下才关闭）
    runner = FakeRunner(
        tmp_path / "swallow", frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=22, harvest_cells=GRID_20, sow_close_after=21,
        sow_opens_seedbar=True,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)

    harvest = [b for b in runner.batches if b["harvest"]]
    sow = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in harvest] == [20, 2], runner.batches
    assert harvested == 22
    assert runner.harvest_sent == 22
    assert runner.vision.basket is False
    assert [b["count"] for b in sow] == [20, 1], runner.batches
    assert planted == 21
    assert runner.sow_sent == 21
    assert runner.vision.seedbar is False
    assert any("全盘播种完成" in line for line in runner.logs), runner.logs
    assert len(engine.blueprint.by_state("growing")) == 20

    # 作物栏卡死永不关闭：20 连播 + 每次 1 下安全补尾，硬上限 = unlocked+4 = 24
    runner2 = FakeRunner(
        tmp_path / "cap", frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=20, harvest_cells=GRID_20, sow_close_after=None,
        sow_opens_seedbar=True,
    )
    engine2 = be.BlueprintEngine(runner2, clock=lambda: runner2.clock_ref["t"])
    engine2.run_cycle(runner2.last_image)
    sow2 = [b for b in runner2.batches if not b["harvest"]]
    assert [b["count"] for b in sow2] == [20, 1, 1, 1, 1], runner2.batches
    assert sum(b["count"] for b in sow2) == 24, "硬上限 len(unlocked)+4 = 24"
    assert engine2.planted == 24


# ================================================================ 3) 纯视觉空地仍保守 4 击分段
def test_visual_estimated_empties_stay_conservative_4_tap_chunks(
        env, blueprint_policy, tmp_path):
    empty = GRID_20[:12]
    growing = GRID_20[12:20]
    states = {**{c: "empty" for c in empty}, **{c: "growing" for c in growing}}
    frame = _frame(states)
    runner = FakeRunner(tmp_path, frame,
                        responses=[("growing", 600, None)],
                        sow_opens_seedbar=True, sow_close_after=12)
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)
    sow = [b for b in runner.batches if not b["harvest"]]
    assert (harvested, planted) == (0, 12)
    assert [b["count"] for b in sow] == [4, 4, 4], "纯视觉估算空地必须保守 4 击分段"
    assert not any("一次性连播" in line for line in runner.logs), runner.logs


# ================================================================ 4) 播满 20 格全盘蓝图回写
def test_stage3_harvest_then_full_sow_writes_back_all_20_growing(env, blueprint_policy,
                                                                 tmp_path):
    # 初始全空地被误判为「空地」，点第 1 格却弹出收获篮 → 反手收清 20 → 播满 20
    frame = _frame({cell: "empty" for cell in GRID_20})
    runner = FakeRunner(
        tmp_path, frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=20, harvest_cells=GRID_20,
        auto_seedbar_after_harvest=True, sow_close_after=20,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    assert (harvested, planted) == (20, 20)
    assert [b["count"] for b in runner.batches if b["harvest"]] == [20]
    assert [b["count"] for b in runner.batches if not b["harvest"]] == [20]
    # 关键：全部 20 个已解锁格均写为 growing（不留 6 growing / 14 empty）
    growing = blueprint.by_state("growing")
    assert len(growing) == 20
    assert len(blueprint.by_state("empty")) == 0
    assert len(blueprint.by_state("mature")) == 0
    assert len(blueprint.by_state("locked")) == 4
    assert all(abs(c.maturity_at - (NOW + 600)) < 1 for c in growing)
    assert all(c.confidence == "receipt" and c.crop == "黄色时光珀" for c in growing)
    assert _inspect_clicks(runner) == [], "播满 20 格不得再触发 Stage 4 空点"
    assert any("全盘播种完成：共触摸 20 次" in line for line in runner.logs), runner.logs


# ================================================================ 5) 末株齐熟对齐 + 落种结束锚定
def _growing_blueprint(maturities):
    cells = []
    for index in range(24):
        row, col = divmod(index, 4)
        cell = be.BlueprintCell(index=index, row=row, col=col,
                                center=tuple(int(round(v)) for v in LAYOUT.point(row, col)))
        if (row, col) in GRID_20:
            cell.state = "growing"
            cell.group_id = 1
            cell.crop = "黄色时光珀"
            cell.maturity_at = maturities.get((row, col), NOW + 1000)
            cell.confidence = "receipt"
        else:
            cell.state = "locked"
        cells.append(cell)
    return be.Blueprint(cells=cells, identity="fp-gate20e", updated_at=NOW)


def test_last_plant_alignment_and_sow_end_time_anchor(env, blueprint_policy, tmp_path):
    frame = _frame({cell: "empty" for cell in GRID_20})
    # (a) 同轮跨度 25 秒 → 按最晚成熟 +10s 对齐
    runner_a = FakeRunner(tmp_path / "a", frame)
    engine_a = be.BlueprintEngine(runner_a, clock=lambda: NOW)
    maturities_a = {cell: NOW + 1000 + (i * 25 // 19)
                    for i, cell in enumerate(GRID_20)}  # 1000..1025（跨度 25 秒）
    engine_a._schedule(_growing_blueprint(maturities_a))
    assert abs(runner_a.observed_maturity_at - (NOW + 1025 + 10)) < 1
    assert abs(runner_a._blueprint_remaining_seconds - 1035) < 1
    assert any("按末株齐熟对齐（最晚成熟 +10s 缓冲）" in line
               for line in runner_a.logs), runner_a.logs

    # (b) 异构双批跨度 300 秒 → 只对先熟批次 min +10s 唤醒
    runner_b = FakeRunner(tmp_path / "b", frame)
    engine_b = be.BlueprintEngine(runner_b, clock=lambda: NOW)
    maturities_b = {cell: (NOW + 200 if i < 4 else NOW + 500)
                    for i, cell in enumerate(GRID_20)}
    engine_b._schedule(_growing_blueprint(maturities_b))
    assert abs(runner_b.observed_maturity_at - (NOW + 200 + 10)) < 1
    assert any("最早成熟 +10s 缓冲" in line for line in runner_b.logs), runner_b.logs

    # (c) 落种结束时刻锚定：播种过程推进 100 秒，maturity 必须基于 t_sow_end 而非开播前
    runner_c = FakeRunner(tmp_path / "c", frame, sow_close_after=20,
                          sow_opens_seedbar=True,
                          advance_on_sow=20.0)  # 5 批 × 20s = +100s
    engine_c = be.BlueprintEngine(runner_c, clock=lambda: runner_c.clock_ref["t"])
    harvested, planted = engine_c.run_cycle(runner_c.last_image)
    assert (harvested, planted) == (0, 20)
    assert runner_c.clock_ref["t"] == NOW + 100
    growing = engine_c.blueprint.by_state("growing")
    assert len(growing) == 20
    assert all(abs(c.maturity_at - (NOW + 100 + 600)) < 1 for c in growing), \
        "maturity_at 必须锚定作物栏收起后的落种结束时刻 t_sow_end"


# ================================================================ 6) 唤醒提前量校准
def test_blueprint_wake_lead_is_12_seconds_not_24(env, blueprint_policy):
    blueprint_runner = SimpleNamespace(_blueprint_engine_mode=lambda: True)
    legacy_runner = SimpleNamespace(_blueprint_engine_mode=lambda: False)
    assert power.BLUEPRINT_WAKE_LEAD_SECONDS == 12.0
    lead = wake_lead_seconds(blueprint_runner)
    assert lead == 12.0 and lead <= 12.0, f"蓝图模式提前量必须 ≤12 秒，实际 {lead}"
    assert wake_lead_seconds(legacy_runner) == power.WAKE_LEAD_SECONDS
    # 蓝图模式不再提前 22-24 秒早醒：120 秒倒计时下提前量应恰为 12 秒而非 24 秒
    next_wait = 120.0
    wake_lead = max(2.0, next_wait - wake_lead_seconds(blueprint_runner))
    assert next_wait - wake_lead == 12.0
    assert next_wait - wake_lead < 22.0


# ================================================================ Gate 20E-Hotfix
def _seed_previous_mixed_maturity(tmp_path, maturities, *, identity="fp-gate20e"):
    cells = []
    for index, (row, col) in enumerate([(r, c) for r in range(6) for c in range(4)]):
        center = tuple(int(round(v)) for v in LAYOUT.point(row, col))
        cell = be.BlueprintCell(index=index, row=row, col=col, center=center)
        if (row, col) in GRID_20:
            cell.state = "growing"
            cell.group_id = 1
            cell.crop = "黄色时光珀"
            cell.maturity_at = maturities.get((row, col))
            cell.confidence = "receipt" if cell.maturity_at else "visual"
        else:
            cell.state = "locked"
        cells.append(cell)
    blueprint = be.Blueprint(cells=cells, identity=identity, updated_at=NOW, source="local")
    blueprint.save(be.blueprint_path(tmp_path, 7, identity))
    return blueprint


def test_040434_scene_mature1_growing18_empty1_still_burst_sow_20(
        env, blueprint_policy, tmp_path):
    """复现 08:04:34 真机场景：感知 成熟1/未成熟18/空地1，全盘收清后播种必须单批 [20]。"""
    mature = GRID_20[:1]
    growing = GRID_20[1:19]
    empty = GRID_20[19:20]
    states = {**{c: "mature" for c in mature},
              **{c: "growing" for c in growing},
              **{c: "empty" for c in empty}}
    frame = _frame(states)
    runner = FakeRunner(
        tmp_path / "scene", frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=20, harvest_cells=GRID_20, sow_close_after=20,
        sow_opens_seedbar=True,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)
    assert any("未解锁 4 / 成熟 1 / 未成熟 18 / 空地 1" in line
               for line in runner.logs), runner.logs
    harvest = [b for b in runner.batches if b["harvest"]]
    sow = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in harvest] == [20]
    assert [b["count"] for b in sow] == [20], f"全盘收清后必须一次性 20 连播：{sow}"
    assert (harvested, planted) == (20, 20)
    assert any("播种模式：确切空地 20 格，首轮一次性连播 20 次。" in line
               for line in runner.logs), runner.logs

    # 根因回归：Stage 4 定向 only_cells 触发全盘收清时，也必须忽略局部子集走 20 连播
    frame2 = _frame({cell: "empty" for cell in GRID_20})
    runner2 = FakeRunner(tmp_path / "only_scope", frame2, sow_close_after=20,
                         sow_opens_seedbar=True)
    blueprint2, _src, _el = be.perceive_blueprint(
        runner2, runner2.last_image, now=NOW, log=runner2.log, clock=lambda: NOW)
    engine2 = be.BlueprintEngine(runner2, clock=lambda: runner2.clock_ref["t"])
    engine2._recent_harvested = 20  # 模拟 Stage 4 内 harvest_mature 已全盘收清
    engine2.sow_empty(runner2.last_image, blueprint2,
                      only_cells=blueprint2.by_state("empty")[:3])
    sow2 = [b for b in runner2.batches if not b["harvest"]]
    assert [b["count"] for b in sow2] == [20], f"only_cells 不得让全盘收清退回 4 格分段：{sow2}"


def test_calibrated_board_click_mapping_on_1280x2832_and_cold_start_retake():
    """1280×2832 分辨率下，回退已校准网格的 24/20 格点击坐标必须落在花园地块区域。"""
    from sfa_web.adapter import grid_guard
    from sfa_web.farm_core import farm as farm_mod
    from sfa_web.farm_core.farm_board import BoardLayout

    board = grid_guard.read_confirmed_board(
        SimpleNamespace(values={"confirmed_board": [520.0, 1127.0, 90.0, 42.0]}))
    assert board == [520.0, 1127.0, 90.0, 42.0]
    layout = BoardLayout(*board, manual=True)
    runner = object.__new__(farm_mod.FarmRunner)
    runner.device = SimpleNamespace(screen_size=(1280, 2832))

    mapped = []
    for row in range(6):
        for col in range(4):
            virtual = layout.point(row, col)
            px, py = farm_mod.FarmRunner.phone_point(runner, virtual)
            mapped.append((px, py))
    assert len(mapped) == 24 and len(set(mapped)) == 24
    # 花园地块在 1280×2832 屏幕上的合理区域：x 105..1187、y 1663..2158（留边距断言）
    for px, py in mapped:
        assert 60 <= px <= 1220, f"x 偏出花园：{px}"
        assert 1200 <= py <= 2450, f"y 偏到屏幕上方/外部空处：{py}"
    # 20 个已解锁格（前 5 行）全部落在花园中央可视区域
    unlocked_mapped = mapped[:20]
    assert all(80 <= px <= 1200 and 1300 <= py <= 2400 for px, py in unlocked_mapped)

    # 冷启动首帧未稳定判据：确认 0 格/原生出屏需等待 1.5~2.0 秒重截
    assert 1.5 <= grid_guard.COLD_START_SETTLE_SECONDS <= 2.0
    assert grid_guard.needs_cold_start_resettle(0, 20) is True
    assert grid_guard.needs_cold_start_resettle(20, 0) is False
    assert grid_guard.needs_cold_start_resettle(20, 0, native_out=True) is True


def test_unconfirmed_click_stops_round_within_two_and_keeps_future_schedule(
        env, blueprint_policy, tmp_path):
    """点击连续 PlotResponseUnconfirmed：不瞎点 3 轮，最多 2 次即安全收尾并保留未来倒计时。"""
    frame = _frame({cell: "growing" for cell in GRID_20})
    known_future = {cell: NOW + 500 for cell in GRID_20[:6]}
    _seed_previous_mixed_maturity(tmp_path, known_future)
    runner = FakeRunner(tmp_path, frame, fingerprint="fp-gate20e")
    runner.raise_unconfirmed = True
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)

    assert (harvested, planted) == (0, 0)
    assert len(runner.clicks) <= 2, f"连续无面板响应必须快速止损（≤2 次点击）：{runner.clicks}"
    assert any("无面板响应" in line for line in runner.logs), runner.logs
    assert any("安全收尾本轮" in line for line in runner.logs), runner.logs
    # 日志透明：打印点击地块号与屏幕坐标
    assert any("最大花冠探针点击第" in line and "屏幕坐标 (" in line
               for line in runner.logs), runner.logs
    # 既有未来倒计时调度保留：前 6 格 500s 未被破坏，休眠 = 500 + 10s 缓冲
    cells = {(c.row, c.col): c for c in engine.blueprint.cells}
    for cell in known_future:
        assert abs(cells[cell].maturity_at - (NOW + 500)) < 1
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (NOW + 510)) < 1


def test_manual_early_harvest_six_bare_soil_caps_burst_to_14(env, blueprint_policy,
                                                             tmp_path):
    """用户手动先收 6 株（6 格纯裸土 + 14 株花）：首轮收获连点 14 次而非盲打 20 次。"""
    bare = GRID_20[:6]
    flowers = GRID_20[6:20]
    states = {**{c: "empty" for c in bare}, **{c: "mature" for c in flowers}}
    frame = _frame(states)
    runner = FakeRunner(
        tmp_path, frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=14, harvest_cells=flowers,
        sow_close_after=20, sow_opens_seedbar=True,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, _planted = engine.run_cycle(runner.last_image)
    harvest = [b for b in runner.batches if b["harvest"]]
    assert harvest and harvest[0]["count"] == 14, f"首轮应连点 14 次而非 20 次：{harvest}"
    assert harvested == 14
    # 6 格裸土在同步复检后统一为 20 空地：确切收获 14 格 → 先 14 连播，再 1 下/次补尾到 20
    sow = [b for b in runner.batches if not b["harvest"]]
    assert sow[0]["count"] == 14, runner.batches
    assert sum(b["count"] for b in sow) == 20


# ================================================================ Gate 20E-Hotfix2
def _paint_sprout(frame, cell, *, radius=3):
    """画极小两叶嫩芽：体积小到本地仍判 empty，但 crop_ratio 高于纯裸土。"""
    x, y = LAYOUT.point(*cell)
    color = _hsv_bgr(60, 140, 120)
    cv2.circle(frame, (x, y - 9), radius, color, -1)
    cv2.rectangle(frame, (x - 1, y - 9), (x + 1, y + 2), color, -1)


def test_farm_click_batch_chunk_size_reaches_single_device_batch():
    """集成级：穿透真实 FarmRunner.click_batch —— chunk_size=20 只发 1 次 count=20 的设备批量指令。"""
    from sfa_web.farm_core import farm as farm_mod

    def build_runner(phase="sow"):
        runner = object.__new__(farm_mod.FarmRunner)
        runner.stop = threading.Event()
        runner.phase = phase
        runner.device_batch = True
        runner.vision = None
        runner.device = SimpleNamespace(screen_size=(1280, 2832))
        runner.calls = []
        runner.screenshots = 0
        runner.clicks = []
        runner.logs = []
        runner.log = runner.logs.append
        runner.is_safe_harvest_point = lambda pos: True
        runner.live_setting = lambda key, default=None: default
        runner.confirm_seed = lambda image: (430, 1700)

        def _shot(*a, **k):
            runner.screenshots += 1
            return "frame"

        runner.screenshot = _shot
        runner.click_batch_on_device = (
            lambda pos, step, on_attempt=None, **kw: runner.calls.append(step))
        return runner

    # 1) 确切空地 20 格一次性连播：1 次 count=20（不再 4×5）
    runner = build_runner()
    assert farm_mod.FarmRunner.click_batch(runner, (430, 1700), 20, chunk_size=20) == 20
    assert runner.calls == [20], f"必须只发 1 条 20 次触摸的批量指令：{runner.calls}"
    assert runner.screenshots == 0, "单批内不得插入中途截图"

    # 2) 旧路径（未传 chunk_size）仍保守 4 格切分 + 段间复查
    runner2 = build_runner()
    assert farm_mod.FarmRunner.click_batch(runner2, (430, 1700), 20) == 20
    assert runner2.calls == [4, 4, 4, 4, 4], runner2.calls
    assert runner2.screenshots >= 4

    # 3) 安全补尾每次 1 下
    runner3 = build_runner()
    assert farm_mod.FarmRunner.click_batch(runner3, (430, 1700), 2, chunk_size=1) == 2
    assert runner3.calls == [1, 1]

    # 4) 硬上限保护：单次不超过 MAX_DEVICE_BATCH
    runner4 = build_runner()
    farm_mod.FarmRunner.click_batch(runner4, (430, 1700), 30, chunk_size=30)
    assert all(step <= farm_mod.MAX_DEVICE_BATCH for step in runner4.calls)
    assert sum(runner4.calls) == 30


def test_engine_passes_chunk_size_to_click_batch_for_burst_harvest_and_sow(
        env, blueprint_policy, tmp_path):
    """引擎层：满盘 20 连收 + 20 连播都必须把 chunk_size=20 透传给 runner.click_batch。"""
    frame = _frame({cell: "mature" for cell in GRID_20})
    runner = FakeRunner(
        tmp_path, frame, responses=[("mature", None, (450, 1700))],
        harvest_close_after=20, harvest_cells=GRID_20, sow_close_after=20,
        sow_opens_seedbar=True,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    assert (harvested, planted) == (20, 20)
    harvest = [b for b in runner.batches if b["harvest"]]
    sow = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in harvest] == [20]
    assert [b["chunk"] for b in harvest] == [20], harvest
    assert [b["count"] for b in sow] == [20]
    assert [b["chunk"] for b in sow] == [20], sow


def test_resolve_layout_prefers_current_frame_layout_over_stale_verified_frame():
    """根因②：verified_garden_frame 属于旧帧时，不得拿旧布局点击；必须按当前帧重新定位。"""
    stale = BoardLayout(520.0, 1127.0, 90.0, 42.0, manual=True)
    fresh = BoardLayout(430.0, 1160.0, 90.0, 42.0, manual=True)

    class _Vision:
        verified_garden_frame = (object(), stale)
        calibrated_board = SimpleNamespace(layout=stale)
        calls = 0

        def board_layout(self, image):
            self.calls += 1
            return fresh

    vision = _Vision()
    runner = SimpleNamespace(vision=vision)
    current = object()
    assert be.resolve_layout(runner, current) == fresh
    assert vision.calls == 1
    # 同一帧的 verified proof 直接采用，不重复定位
    vision.verified_garden_frame = (current, fresh)
    vision.calls = 0
    assert be.resolve_layout(runner, current) == fresh
    assert vision.calls == 0


def test_grid_guard_native_success_writes_back_verified_frame(monkeypatch):
    """原生定位成功时必须把 (当前帧, 新布局) 写回 verified_garden_frame。"""
    from sfa_web.adapter import grid_guard
    from sfa_web.farm_core import farm_board

    board = [520.0, 1127.0, 90.0, 42.0]
    layout = farm_board.BoardLayout(*board, manual=True)
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)

    class _Vision:
        verified_garden_frame = None

        def bgr(self, img):
            return frame

        def board_layout(self, img, force=False, normalized_frame=None):
            return layout

        def track_confirmed_layout(self, fr, prev):
            return None

        def remember_verified_frame(self, img, chosen):
            self.verified_garden_frame = (img, chosen)

    vision = _Vision()
    runner = SimpleNamespace(vision=vision)
    logs = []
    monkeypatch.setattr(grid_guard, "_board_module", lambda: SimpleNamespace(
        BoardLayout=farm_board.BoardLayout,
        board_centers_are_safe=farm_board.board_centers_are_safe,
        verify_open_layout=lambda fr, lay, confirmed=False: False,
    ))
    positions = SimpleNamespace(values={"confirmed_board": list(board)})
    assert grid_guard.apply(runner, positions, logs.append) is True
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    assert vision.board_layout(image) == layout
    proof = vision.verified_garden_frame
    assert proof is not None and proof[0] is image and proof[1] == layout


def test_probe_skips_unresponsive_cell_then_tries_next_candidate(
        env, blueprint_policy, tmp_path):
    """最大花冠探针首格 3/3 落空 → 标记跳过并改试次高花冠格，命中收获篮一把收清。"""
    frame = _frame({cell: "growing" for cell in GRID_20})
    runner = FakeRunner(
        tmp_path, frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=20, harvest_cells=GRID_20, sow_close_after=20,
        sow_opens_seedbar=True,
    )
    first_cell = GRID_20[0]
    runner.unconfirmed_cells = {first_cell}
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, _planted = engine.run_cycle(runner.last_image)

    assert len(runner.clicks) >= 2
    assert runner.clicks[0] == LAYOUT.point(*first_cell)
    assert runner.clicks[1] != LAYOUT.point(*first_cell), "首格落空后必须换下一候选格，绝不反复点同一格"
    assert harvested == 20, f"换格命中收获篮后应一把收清：{runner.logs}"
    assert any("最大花冠探针点击第 1 格" in line and "第 1/2 次候选" in line
               for line in runner.logs), runner.logs
    assert any("最大花冠探针点击第 2 格" in line and "第 2/2 次候选" in line
               for line in runner.logs), runner.logs
    assert any("标记该格本轮跳过" in line for line in runner.logs), runner.logs


def test_sow_skips_dead_empty_cell_and_plants_next_group(env, blueprint_policy, tmp_path):
    """空地选点首群 3/3 落空 → 标记该格跳过，改试下一视觉群并播满该群。"""
    sprouts = GRID_20[:4]
    frame = _frame({cell: "empty" for cell in GRID_20})
    for cell in sprouts:
        _paint_sprout(frame, cell)
    perception = FakeRunner(tmp_path / "perceive", frame)
    blueprint, _src, _el = be.perceive_blueprint(
        perception, perception.last_image, now=NOW, log=perception.log, clock=lambda: NOW)
    assert len(blueprint.by_state("empty")) == 20
    empty_groups = {cell.group_id for cell in blueprint.by_state("empty")}
    assert len(empty_groups) == 2, f"需 2 个空地视觉群：{empty_groups}"
    # 最像裸土的是 16 格纯裸土群，其代表格取 (0,0)（不在 sprouts 里）
    plans = be.BlueprintEngine(FakeRunner(tmp_path / "plan", frame))._empty_group_plan(
        frame, blueprint.by_state("empty"))
    first_rep = plans[0][4]
    second_group_rep = plans[1][4]

    runner = FakeRunner(tmp_path, frame, responses=[("empty", None, None)],
                        sow_close_after=4, sow_opens_seedbar=False)
    runner.unconfirmed_cells = {(first_rep.row, first_rep.col)}
    original_click = runner.click

    def click_second_opens_seedbar(point, reference=None):
        if runner.phase == "sow" and tuple(point) == LAYOUT.point(second_group_rep.row,
                                                                 second_group_rep.col):
            original_click(point, reference)
            runner.vision.seedbar = True
            runner.seed_ready = False
            return
        original_click(point, reference)

    runner.click = click_second_opens_seedbar
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    _harvested, planted = engine.run_cycle(runner.last_image)

    assert planted >= 4, runner.logs
    assert runner.clicks[0] == LAYOUT.point(first_rep.row, first_rep.col)
    assert runner.clicks[1] == LAYOUT.point(second_group_rep.row, second_group_rep.col)
    assert any("空地选点：优先点击第" in line and "屏幕坐标 (" in line
               for line in runner.logs), runner.logs
    assert any("3/3 无面板响应" in line and "标记该格本轮跳过" in line
               for line in runner.logs), runner.logs
