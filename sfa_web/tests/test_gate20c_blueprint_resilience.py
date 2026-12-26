"""Gate 20C：停用蓝图 24 格 VLM 误覆写 + Stage 3 点击回执全状态自适应。

真机日志（22:03–22:12）实锤：
  1. 满盘 20 株成熟白色初心蕊时 `glm-4v-flash` 连续 3 轮把整盘改写成「空地 20」，
     白等 3 轮；本地 21ms 视觉特征本已能稳定识别白花成熟；
  2. 蓝图误判 empty 进入 Stage 3 点空地开作物栏时，若实际弹出「收获篮」或「倒计时」，
     旧实现只报「未确认作物栏已打开」并休眠 67 秒，丢弃真实回执；
  3. 收完最后 1 格后作物栏未及时弹出时缺少 1 次重试，出现 67 秒播种断档。
"""
from __future__ import annotations

import math
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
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
ORANGE = (22, 230, 240)


def _draw_white_bloom(frame, x, y):
    """白色成熟大花：5 片白花瓣 + 深色瓣缝（低饱和高亮 + 明显边缘/冠幅）。"""
    cy = y - 11
    soil = _hsv_bgr(*SOIL)
    for index in range(5):
        angle = index * 72 * math.pi / 180
        px = int(round(x + 10 * math.cos(angle)))
        py = int(round(cy + 9 * math.sin(angle)))
        cv2.circle(frame, (px, py), 7, soil, -1)
        cv2.circle(frame, (px, py), 6, (250, 250, 250), -1)
    cv2.circle(frame, (x, cy), 4, _hsv_bgr(26, 170, 235), -1)


def _draw_orange_bud(frame, x, y):
    """橙黄花苞：高饱和暖橙但冠幅小（未达成熟阈值）。"""
    cv2.circle(frame, (x, y - 10), 9, _hsv_bgr(*ORANGE), -1)


def _frame(white=(), orange=(), locked=LOCKED_4):
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = _hsv_bgr(*SOIL)
    for cell in locked:
        x, y = LAYOUT.point(*cell)
        frame[y - 34:y + 12, x - 22:x + 22] = _hsv_bgr(*GRASS)
    for cell in white:
        x, y = LAYOUT.point(*cell)
        _draw_white_bloom(frame, x, y)
    for cell in orange:
        x, y = LAYOUT.point(*cell)
        _draw_orange_bud(frame, x, y)
    return frame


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
    """Stage 3 回执可控的假 runner：点空地默认不打开作物栏，回执由 responses 队列给出。"""

    def __init__(self, tmp_path, frame, *, responses=None, cloud=None, unlocked=GRID_20,
                 minutes=10, crop_name="黄色时光珀", fingerprint="fp-gate20c",
                 sow_opens_seedbar=False, harvest_expected=0, auto_seedbar_after_harvest=True,
                 sow_close_after=None):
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
        self.vision = FakeVision(frame, unlocked)
        self.last_image = Image.new("RGB", (852, 1920), (30, 60, 30))
        self._last_probe_remaining = None
        self._responses = deque(responses or [])
        self.clicks = []
        self.batches = []
        self.waits = []
        self.screenshots = 0
        self.cleaned = 0
        self.crop_position_calls = 0
        self.seed_pos = (430, 1700)
        self.seed_ready = False
        self.harvest_point = (450, 1700)
        self.cloud = cloud
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}
        self.sow_opens_seedbar = bool(sow_opens_seedbar)
        self.harvest_expected = int(harvest_expected)
        self.harvest_sent = 0
        self.sow_sent = 0
        self.sow_close_after = sow_close_after
        self.auto_seedbar_after_harvest = bool(auto_seedbar_after_harvest)

    def transition_screenshot(self, *args, **kwargs):
        self.screenshots += 1
        return self.last_image

    def screenshot(self, *args, **kwargs):
        self.screenshots += 1
        return self.last_image

    def wait(self, seconds):
        self.waits.append(seconds)

    def click(self, point, reference=None):
        self.clicks.append(tuple(point))
        if self.phase == "sow" and self.sow_opens_seedbar:
            self.vision.seedbar = True
            self.seed_ready = False

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        count = int(count)
        if harvest:
            self.harvest_sent += count
            self.last_image = Image.new("RGB", (852, 1920),
                                        (30, 60, (30 + self.harvest_sent) % 200))
            actual = count
            if self.harvest_expected and self.harvest_sent >= self.harvest_expected:
                actual = max(1, count - (self.harvest_sent - self.harvest_expected))
                self.harvest_sent = self.harvest_expected
                if self.auto_seedbar_after_harvest:
                    self.vision.basket = False
                    self.vision.seedbar = True
                    self.sow_opens_seedbar = True
            self.batches.append({"point": tuple(point), "count": actual, "harvest": True})
            return actual
        self.sow_sent += count
        self.last_image = Image.new("RGB", (852, 1920),
                                    (30, 60, (30 + self.sow_sent) % 200))
        if self.sow_close_after is not None and self.sow_sent >= self.sow_close_after:
            self.sow_sent = self.sow_close_after
            self.vision.seedbar = False
        self.batches.append({"point": tuple(point), "count": count, "harvest": False})
        return count

    def read_plot_response(self, *, max_frames=3):
        if self._responses:
            state, remaining, basket = self._responses.popleft()
        else:
            state, remaining, basket = ("growing", 600, None)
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
        return self.cloud

    def daily_grid_identity(self):
        return {"fingerprint": self.device.verified_fingerprint}


VLM_CLOUD = {
    "base_url": "https://vlm.example.test/v1",
    "api_key": "test-key",
    "model": "glm-4v-flash",
    "timeout": 30,
}


@pytest.fixture()
def blueprint_policy(env):
    sample_registry.update_policy({"farm_engine_mode": "blueprint",
                                   "hetero_convergence_minutes": 15})
    yield


def _cell_center(cell):
    return LAYOUT.point(*cell)


# ================================================================ 1) 默认不调 VLM 24 格覆写
def test_default_disables_vlm_and_keeps_local_mature_recognition(env, blueprint_policy,
                                                                 tmp_path, monkeypatch):
    """多群混合帧下默认不调用云端 VLM；20 株盛开白花纯本地识别为 mature。"""
    assert be.BLUEPRINT_VLM_ENABLED is False

    calls = []

    def fail_post(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("默认必须禁用蓝图 24 格 VLM 状态覆写")

    monkeypatch.setattr(be, "_post_vlm_json", fail_post)

    # 多群混合帧（4 白花成熟 + 16 橙花苞 + 4 未解锁）：即使配了云端模型也不得调 VLM
    white = GRID_20[:4]
    orange = GRID_20[4:20]
    frame = _frame(white=white, orange=orange)
    runner = FakeRunner(tmp_path / "mixed", frame, cloud=VLM_CLOUD)
    blueprint, source, _elapsed = be.perceive_blueprint(
        runner, runner.last_image, now=NOW, log=runner.log, clock=lambda: NOW)
    assert calls == [], "默认禁用 VLM 时不得发起任何云端请求"
    assert source == "local"
    assert not any("VLM 单帧校核" in line for line in runner.logs), runner.logs
    assert len(blueprint.by_state("mature")) == 4
    assert len(blueprint.by_state("growing")) == 16
    assert len(blueprint.by_state("locked")) == 4
    assert len(blueprint.by_state("empty")) == 0

    # 20 株盛开白花：纯本地直接稳定识别为 mature 20（不再出现 成熟 0 / 空地 20）
    white_frame = _frame(white=GRID_20)
    white_runner = FakeRunner(tmp_path / "white", white_frame, cloud=VLM_CLOUD)
    white_blueprint, white_source, _elapsed = be.perceive_blueprint(
        white_runner, white_runner.last_image, now=NOW,
        log=white_runner.log, clock=lambda: NOW)
    assert white_source == "local"
    assert len(white_blueprint.by_state("mature")) == 20
    assert len(white_blueprint.by_state("growing")) == 0
    assert len(white_blueprint.by_state("empty")) == 0
    assert len(white_blueprint.by_state("locked")) == 4
    assert any("未解锁 4 / 成熟 20 / 未成熟 0 / 空地 0" in line
               for line in white_runner.logs), white_runner.logs

    # 软白花（冠幅更小、边缘稍弱）也应本地判 mature；实心白花苞（边缘极弱）仍不误判
    soft_frame = np.zeros((1920, 852, 3), np.uint8)
    soft_frame[:, :] = _hsv_bgr(*SOIL)
    x, y = LAYOUT.point(0, 0)
    for index in range(5):
        angle = index * 72 * math.pi / 180
        px = int(round(x + 8 * math.cos(angle)))
        py = int(round(y - 11 + 7 * math.sin(angle)))
        cv2.circle(soft_frame, (px, py), 5, _hsv_bgr(*SOIL), -1)
        cv2.circle(soft_frame, (px, py), 4, (245, 245, 245), -1)
    soft_runner = FakeRunner(tmp_path / "soft", soft_frame, cloud=VLM_CLOUD)
    soft_blueprint, _source, _elapsed = be.perceive_blueprint(
        soft_runner, soft_runner.last_image, now=NOW,
        log=soft_runner.log, clock=lambda: NOW)
    assert (soft_blueprint.cell_at(0, 0).state) == "mature"
    # 本地强有作物格绝不被改成 empty
    assert all(cell.state != "empty" for cell in white_blueprint.by_state("mature"))


# ================================================================ 2) Stage 3 命中收获篮反手收种
def test_stage3_empty_click_returns_basket_harvests_and_sows_in_one_round(
        env, blueprint_policy, tmp_path):
    """蓝图初稿 empty=20、点第 1 格弹出收获篮 → 当场收 20 + 播 20，一轮完成。"""
    # 全裸土帧：本地感知 empty=20 + locked=4（模拟真机把白花误判为空地进入 Stage 3）
    frame = _frame()
    runner = FakeRunner(
        tmp_path, frame,
        responses=[("mature", None, (450, 1700))],
        harvest_expected=20,
        auto_seedbar_after_harvest=True,
        sow_close_after=20,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    # 一次点击回执即完成「反手收 20 → 紧接着播 20」
    assert (harvested, planted) == (20, 20), runner.logs
    assert engine.harvested == 20 and engine.planted == 20
    harvest_batches = [b for b in runner.batches if b["harvest"]]
    assert sum(b["count"] for b in harvest_batches) == 20
    assert [b["count"] for b in harvest_batches] == [20]  # Gate 20E 满盘一次性连收
    assert all(b["point"] == (450, 1700) for b in harvest_batches)
    sow_batches = [b for b in runner.batches if not b["harvest"]]
    assert sum(b["count"] for b in sow_batches) == 20
    assert [b["count"] for b in sow_batches] == [20]  # Gate 20E 确切空地一次性连播
    # 首次点击必须落在第 1 个空地（回执为收获篮）
    assert runner.clicks[0] == _cell_center((0, 0))
    # 蓝图固化：20 格全部转为 growing（播种默认周期 minutes*60），0 empty / 0 mature
    assert len(blueprint.by_state("empty")) == 0
    assert len(blueprint.by_state("mature")) == 0
    growing = blueprint.by_state("growing")
    assert len(growing) == 20
    assert all(abs(cell.maturity_at - (NOW + 600)) < 1 for cell in growing)
    assert len(blueprint.by_state("locked")) == 4
    assert any("空地点击回执命中收获篮" in line for line in runner.logs), runner.logs
    assert any("反手" in line or "立即" in line for line in runner.logs), runner.logs
    # 未产生任何额外的倒计时盲读（Stage 4 无未知 growing）
    assert runner.cleaned == 0
    assert len(runner.clicks) == 1, "收完后作物栏已自动打开，不应再点空地"


# ================================================================ 3) Stage 3 命中倒计时修正 growing
def test_stage3_empty_click_returns_countdown_corrects_growing_and_sleeps_measured(
        env, blueprint_policy, tmp_path):
    """点「空地」弹出倒计时 → 整群修正 growing、关残留面板、按实测 480s 休眠。"""
    frame = _frame()
    runner = FakeRunner(tmp_path, frame, responses=[("growing", 480, None)])
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    assert (harvested, planted) == (0, 0), runner.logs
    assert runner.clicks == [_cell_center((0, 0))]
    growing = blueprint.by_state("growing")
    assert len(growing) == 20
    assert all(abs(cell.maturity_at - (NOW + 480)) < 1 for cell in growing)
    assert all(cell.confidence == "receipt" for cell in growing)
    assert len(blueprint.by_state("empty")) == 0
    # 关闭残留倒计时面板（finally 必关）
    assert runner.cleaned >= 1
    assert runner.vision.seedbar is False
    # 按实测倒计时休眠（不再 90 秒盲醒）
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (NOW + 490)) < 1
    assert runner._blueprint_remaining_seconds == 490
    assert any("空地点击回执命中倒计时" in line for line in runner.logs), runner.logs
    assert any("空地点击回执命中倒计时" in line and "480 秒" in line
               for line in runner.logs), runner.logs
    assert any("下一轮唤醒：约 490 秒后" in line and "末株齐熟" in line
               for line in runner.logs), runner.logs
    # 不播种：没有非 harvest 的 click_batch
    assert [b for b in runner.batches if not b["harvest"]] == []


# ================================================================ 4) 开栏失败重试 1 次（0.5s）
def test_stage3_seedbar_open_retries_once_after_unknown_receipt(env, blueprint_policy,
                                                                tmp_path):
    frame = _frame()
    runner = FakeRunner(tmp_path, frame, responses=[("unknown", None, None)],
                        sow_close_after=20)
    # 第 1 次点空地未开栏；unknown 回执后间隔 0.5s 重试 1 次，第 2 次打开作物栏
    original_click = runner.click
    click_count = {"n": 0}

    def click_with_second_open(point, reference=None):
        original_click(point, reference)
        click_count["n"] += 1
        if click_count["n"] >= 2 and runner.phase == "sow":
            runner.vision.seedbar = True
            runner.seed_ready = False

    runner.click = click_with_second_open
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    assert (harvested, planted) == (0, 20), runner.logs
    assert 0.5 in runner.waits
    assert click_count["n"] == 2
    assert len(engine.blueprint.by_state("growing")) == 20


# ================================================================ 5) Gate 20C-Hotfix：最裸土优先选点
def _paint_sprout(frame, cell, *, radius=4):
    """画一株很小的两叶嫩芽（体积小到仍被本地判为 empty，但 crop_ratio 高于纯裸土）。"""
    x, y = LAYOUT.point(*cell)
    color = _hsv_bgr(60, 140, 120)
    cv2.circle(frame, (x, y - 9), radius, color, -1)
    cv2.rectangle(frame, (x - 1, y - 9), (x + 1, y + 2), color, -1)


def _write_previous_blueprint(tmp_path, growing_maturity, *, empty=(), fingerprint="fp-gate20c"):
    cells = []
    for index, (row, col) in enumerate([(r, c) for r in range(6) for c in range(4)]):
        center = tuple(int(round(v)) for v in LAYOUT.point(row, col))
        cell = be.BlueprintCell(index=index, row=row, col=col, center=center)
        if (row, col) in growing_maturity:
            cell.state = "growing"
            cell.group_id = 1
            cell.crop = "黄色时光珀"
            cell.maturity_at = growing_maturity[(row, col)]
            cell.confidence = "receipt"
        elif (row, col) in empty:
            cell.state = "empty"
        else:
            cell.state = "locked"
        cells.append(cell)
    blueprint = be.Blueprint(cells=cells, identity=fingerprint, updated_at=NOW, source="local")
    blueprint.save(be.blueprint_path(tmp_path, 7, fingerprint))
    return blueprint


def test_sow_picks_lowest_crop_ratio_bare_soil_first(env, blueprint_policy, tmp_path):
    """4 格高 crop_ratio 伪空地（嫩芽）+ 16 格低 crop_ratio 纯裸土 → 首点必须落在纯裸土。"""
    sprouts = GRID_20[:4]
    bare = GRID_20[4:20]
    frame = _frame()
    for cell in sprouts:
        _paint_sprout(frame, cell, radius=4)
    # 先确认合成帧本地感知确实把 20 格都判 empty（嫩芽因体积极小被误判为空地）
    perception_runner = FakeRunner(tmp_path / "perceive", frame)
    blueprint, source, _elapsed = be.perceive_blueprint(
        perception_runner, perception_runner.last_image, now=NOW,
        log=perception_runner.log, clock=lambda: NOW)
    assert source == "local"
    assert len(blueprint.by_state("empty")) == 20, [
        (c.row, c.col, c.state) for c in blueprint.cells]
    assert len(blueprint.by_state("locked")) == 4

    runner = FakeRunner(tmp_path, frame, sow_opens_seedbar=True, sow_close_after=20)
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    assert harvested == 0
    assert planted == 20
    assert len(runner.clicks) == 1, "纯裸土首点即打开作物栏，无需重试"
    first_click = runner.clicks[0]
    bare_centers = {_cell_center(cell) for cell in bare}
    sprout_centers = {_cell_center(cell) for cell in sprouts}
    assert first_click in bare_centers, f"首点必须落在纯裸土，实际 {first_click}"
    assert first_click not in sprout_centers
    assert any("最小" in line or "纯裸土" in line or "crop" in line.lower()
               for line in runner.logs), runner.logs


# ================================================================ 6) 首群倒计时 → 跨群续播
def test_sow_continues_to_next_empty_group_after_countdown_receipt(
        env, blueprint_policy, tmp_path):
    """第 1 个空地群命中倒计时 813s → 修正该群 growing 后继续点击第 2 群并播满 16 格。"""
    group_a = GRID_20[:4]     # 纯裸土群（crop_ratio 最低，先被点）
    group_b = GRID_20[4:20]   # 带微小纹理的空地群（crop_ratio 略高，次之）
    frame = _frame()
    for cell in group_b:
        _paint_sprout(frame, cell, radius=3)
    perception_runner = FakeRunner(tmp_path / "perceive", frame)
    blueprint, _source, _elapsed = be.perceive_blueprint(
        perception_runner, perception_runner.last_image, now=NOW,
        log=perception_runner.log, clock=lambda: NOW)
    assert len(blueprint.by_state("empty")) == 20
    groups = {cell.group_id for cell in blueprint.by_state("empty")}
    assert len(groups) == 2, f"纯裸土与带纹理空地必须是 2 个视觉群：{groups}"

    runner = FakeRunner(tmp_path, frame, responses=[("growing", 813, None)],
                        sow_opens_seedbar=False, sow_close_after=16)
    original_click = runner.click
    click_count = {"n": 0}

    def click_second_opens_seedbar(point, reference=None):
        original_click(point, reference)
        click_count["n"] += 1
        if click_count["n"] == 2 and runner.phase == "sow":
            runner.vision.seedbar = True
            runner.seed_ready = False

    runner.click = click_second_opens_seedbar
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    final = engine.blueprint

    assert harvested == 0
    assert planted == 16, runner.logs
    assert len(runner.clicks) == 2, f"应先后点击 2 个空集群各一次：{runner.clicks}"
    assert runner.clicks[0] in {_cell_center(cell) for cell in group_a}
    assert runner.clicks[1] in {_cell_center(cell) for cell in group_b}
    # 第 1 群整群修正为 growing(now+813) 且关闭倒计时面板
    corrected = {(c.row, c.col): c for c in final.by_state("growing")}
    assert runner.cleaned >= 1, "命中倒计时后必须关闭残留面板"
    for cell in group_a:
        assert cell in corrected
        assert abs(corrected[cell].maturity_at - (NOW + 813)) < 1
    # 第 2 群 16 格完成分段播种（SOW_SAFE_CHUNK=4 → 4×4）
    sow_batches = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in sow_batches] == [4, 4, 4, 4], runner.batches
    for cell in group_b:
        assert cell in corrected
        assert abs(corrected[cell].maturity_at - (NOW + 600)) < 1
    assert any("空地点击回执命中倒计时" in line for line in runner.logs), runner.logs
    assert any("续播" in line or "下一" in line for line in runner.logs), runner.logs


# ================================================================ 7) 齐步收敛多数空地保护
def test_convergence_skipped_when_empty_majority_and_kept_when_growing_majority(
        env, blueprint_policy, tmp_path):
    # (a) 4 株 growing（剩余 813s ≤ 15 分钟窗口）+ 16 格空地 → 空地占多数，不暂缓直接补种
    growing_cells = GRID_20[:4]
    empty_cells = GRID_20[4:20]
    frame_a = _frame(orange=growing_cells)
    _write_previous_blueprint(
        tmp_path / "majority_empty",
        {cell: NOW + 813 for cell in growing_cells},
        empty=empty_cells,
    )
    runner_a = FakeRunner(tmp_path / "majority_empty", frame_a,
                          responses=[("growing", 813, None)],
                          fingerprint="fp-gate20c", sow_opens_seedbar=True,
                          sow_close_after=16)
    engine_a = be.BlueprintEngine(runner_a, clock=lambda: NOW)
    _harvested_a, planted_a = engine_a.run_cycle(runner_a.last_image)
    assert planted_a == 16, runner_a.logs
    assert any("空地占多数" in line and "跳过齐步收敛" in line
               for line in runner_a.logs), runner_a.logs
    assert any("触发齐步收敛" not in line for line in runner_a.logs), runner_a.logs
    final_a = engine_a.blueprint
    grows = {(c.row, c.col): c for c in final_a.by_state("growing")}
    assert all(abs(grows[cell].maturity_at - (NOW + 600)) < 1 for cell in empty_cells)
    assert all(abs(grows[cell].maturity_at - (NOW + 813)) < 1 for cell in growing_cells)

    # (b) 16 株 growing（剩余 200s ≤ 15 分钟窗口）+ 4 格空地 → 保持齐步收敛，暂缓补种
    growing_b = GRID_20[:16]
    empty_b = GRID_20[16:20]
    frame_b = _frame(orange=growing_b)
    _write_previous_blueprint(
        tmp_path / "majority_growing",
        {cell: NOW + 200 for cell in growing_b},
        empty=empty_b,
        fingerprint="fp-gate20c",
    )
    runner_b = FakeRunner(tmp_path / "majority_growing", frame_b,
                          responses=[("growing", 200, None)],
                          fingerprint="fp-gate20c", sow_opens_seedbar=True)
    engine_b = be.BlueprintEngine(runner_b, clock=lambda: NOW)
    _harvested_b, planted_b = engine_b.run_cycle(runner_b.last_image)
    assert planted_b == 0
    assert [b for b in runner_b.batches if not b["harvest"]] == [], "齐步收敛不得播种"
    assert any("触发齐步收敛" in line for line in runner_b.logs), runner_b.logs
    final_b = engine_b.blueprint
    assert len(final_b.by_state("growing")) == 16
    assert len(final_b.by_state("empty")) == 4, "齐步收敛：4 格空地暂缓补种保留 empty"
    assert all(abs(c.maturity_at - (NOW + 200)) < 1 for c in final_b.by_state("growing"))
