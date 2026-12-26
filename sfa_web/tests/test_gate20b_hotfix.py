"""Gate 20B-Hotfix：白花/浅色成熟花冠识别与颜色分群 + Stage 4 命中成熟反手收种 + 僵尸时间戳清理。

真机首轮（20:53–20:55）暴露的 3 个问题：
  1. 4 株白色成熟花（白色初心蕊）+ 16 株橙黄花苞 + 4 格未解锁被糊成 1 群 20 格（成熟 0），
     只读了第 1 格橙花苞 3061s 而漏收 4 株白花；
  2. Stage 4 代表格续读命中「收获篮（mature）」只标记不衔接收种，全新未知品种仍会漏收；
  3. 旧 plot_ledger 残留 -20355s 僵尸时间戳与 25+ 批次膨胀，0 收 0 播仍 2 秒空转。
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import plot_ledger as pl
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
PINK = (150, 110, 205)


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
    """橙黄花苞：高饱和暖橙但冠幅小（未达成熟花冠阈值）。"""
    cv2.circle(frame, (x, y - 10), 9, _hsv_bgr(*ORANGE), -1)


def _draw_pink_bloom(frame, x, y):
    """未知新品种（粉紫大花）：本地只判 growing，靠 Stage 4 代表格点击真值识别成熟。"""
    cy = y - 11
    for index in range(5):
        angle = index * 72 * math.pi / 180
        px = int(round(x + 11 * math.cos(angle)))
        py = int(round(cy + 10 * math.sin(angle)))
        cv2.circle(frame, (px, py), 8, _hsv_bgr(*PINK), -1)


def _frame(white=(), orange=(), pink=(), locked=LOCKED_4):
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = _hsv_bgr(*SOIL)
    for cell in locked:
        x, y = LAYOUT.point(*cell)
        frame[y - 34:y + 12, x - 22:x + 22] = _hsv_bgr(*GRASS)
    for cell in white:
        x, y = LAYOUT.point(*cell)
        _draw_white_bloom(frame, x, y)
    for cell in pink:
        x, y = LAYOUT.point(*cell)
        _draw_pink_bloom(frame, x, y)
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
    def __init__(self, tmp_path, frame, *, responses=None, cloud=None, unlocked=GRID_20,
                 minutes=10, crop_name="黄色时光珀", fingerprint="fp-hotfix", user_id=7,
                 harvest_close_after=None, harvest_cells=(), sow_close_after=None):
        self.data = Path(tmp_path)
        self.owner_user_id = user_id
        self.logs = []
        self.log = self.logs.append
        self.crop_name = crop_name
        self.minutes = minutes
        self.stop = threading.Event()
        self.phase = "idle"
        self.retry_soon = False
        self.observed_maturity_at = None
        self.maturity_placeholder = False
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
        self.harvest_close_after = harvest_close_after
        self.harvest_cells = tuple(harvest_cells)
        self.sow_close_after = sow_close_after
        self.harvest_sent = 0
        self.sow_sent = 0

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
        if self.phase == "sow":
            self.vision.seedbar = True
            self.seed_ready = False

    def _paint_empty(self, cell):
        x, y = LAYOUT.point(*cell)
        self.vision.frame[y - 34:y + 12, x - 22:x + 22] = _hsv_bgr(*SOIL)

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        count = int(count)
        if harvest:
            self.harvest_sent += count
            self.last_image = Image.new("RGB", (852, 1920),
                                        (30, 60, (30 + self.harvest_sent) % 200))
            actual = count
            if self.harvest_close_after is not None \
                    and self.harvest_sent >= self.harvest_close_after:
                actual = max(1, count - (self.harvest_sent - self.harvest_close_after))
                self.harvest_sent = self.harvest_close_after
                self.vision.basket = False
                for cell in self.harvest_cells:
                    self._paint_empty(cell)
            self.batches.append({"point": tuple(point), "count": actual,
                                 "harvest": True})
            return actual
        self.sow_sent += count
        self.last_image = Image.new("RGB", (852, 1920),
                                    (30, 60, (30 + self.sow_sent) % 200))
        if self.sow_close_after is not None and self.sow_sent >= self.sow_close_after:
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


# ================================================================ 1) 白花成熟 + 橙花苞分群
def test_white_mature_and_orange_buds_split_into_two_groups_and_harvest_white(
        env, blueprint_policy, tmp_path):
    white = GRID_20[:4]
    orange = GRID_20[4:20]
    frame = _frame(white=white, orange=orange)

    # 1) 感知：4 白花 → mature，16 橙花苞 → growing，4 绿草 → locked（隔离验证，不经收种）
    perception_runner = FakeRunner(tmp_path / "perceive", frame)
    blueprint, source, _elapsed = be.perceive_blueprint(
        perception_runner, perception_runner.last_image, now=NOW,
        log=perception_runner.log, clock=lambda: NOW)
    assert len(blueprint.by_state("mature")) == 4
    assert {(c.row, c.col) for c in blueprint.by_state("mature")} == set(white)
    assert len(blueprint.by_state("growing")) == 16
    assert {(c.row, c.col) for c in blueprint.by_state("growing")} == set(orange)
    assert len(blueprint.by_state("locked")) == 4
    assert source == "local"
    assert any("[蓝图引擎] 24格感知：未解锁 4 / 成熟 4 / 未成熟 16 / 空地 0" in line
               for line in perception_runner.logs), perception_runner.logs

    # 2) 分群：白花 4 格与橙花苞 16 格必须是两个独立视觉群，绝不合并成 1 群 20 格
    crop_cells = blueprint.by_state("mature") + blueprint.by_state("growing")
    group_sizes = {}
    for cell in crop_cells:
        group_sizes.setdefault(cell.group_id, []).append((cell.row, cell.col))
    assert len(group_sizes) == 2, f"必须拆成 2 个视觉群，实际 {group_sizes}"
    sizes = sorted(len(cells) for cells in group_sizes.values())
    assert sizes == [4, 16], f"两群应为 4 格白花 + 16 格橙花苞，实际 {sizes}"
    for cells in group_sizes.values():
        assert all(cell in white for cell in cells) or all(cell in orange for cell in cells)

    # 3) 4 格白花进入成熟收获路径（按 4 格定向收、再补种 4 格，不碰 16 格橙花苞）
    runner = FakeRunner(tmp_path, frame, responses=[
        ("mature", None, (450, 1700)),
        ("growing", 3061, None),
    ], harvest_close_after=4, harvest_cells=white, sow_close_after=4)
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    final = engine.blueprint
    assert (harvested, planted) == (4, 4), runner.logs[-12:]
    harvest = [b for b in runner.batches if b["harvest"]]
    assert [b["count"] for b in harvest] == [4]
    probe_click = runner.clicks[0]
    assert probe_click in {_cell_center(cell) for cell in white}, "首个核验点击必须落在白花群"
    # 16 格橙花苞由 Stage 4 一次代表格读秒（1 群 1 次）
    assert any("代表格续读" in line for line in runner.logs), runner.logs
    # 收获后的 4 格已补种为新一批（minutes*60），16 格橙花苞保留 3061s
    cell_map = {(c.row, c.col): c for c in final.cells}
    for cell in white:
        assert cell_map[cell].state == "growing"
        assert abs(cell_map[cell].maturity_at - (NOW + 600)) < 1
    for cell in orange:
        assert cell_map[cell].state == "growing"
        assert abs(cell_map[cell].maturity_at - (NOW + 3061)) < 1
    assert len(final.by_state("locked")) == 4

    # 4) 有主 VLM 时触发多群单帧校核（1 次请求，本地强特征 locked 不被推翻）
    calls = []

    def fake_post(url, api_key, payload, timeout):
        calls.append((url, payload, timeout))
        cells = []
        for index in range(24):
            if index < 4:
                state = "mature"
            elif index < 20:
                state = "growing"
            else:
                state = "locked"
            cells.append({"i": index + 1, "state": state})
        return {"choices": [{"message": {"content": json.dumps({"cells": cells})}}]}

    monkeypatch_target = be
    original_post = monkeypatch_target._post_vlm_json
    monkeypatch_target._post_vlm_json = fake_post
    try:
        vlm_runner = FakeRunner(tmp_path / "vlm", frame, cloud=VLM_CLOUD)
        vlm_runner.settings["blueprint_vlm_enabled"] = True
        vlm_blueprint, source, _elapsed = be.perceive_blueprint(
            vlm_runner, vlm_runner.last_image, now=NOW, log=vlm_runner.log, clock=lambda: NOW)
    finally:
        monkeypatch_target._post_vlm_json = original_post
    assert len(calls) == 1, f"多群应触发且仅触发 1 次 VLM 单帧校核：{len(calls)}"
    assert calls[0][2] <= 12.0
    assert source == "local+vlm"
    assert len(vlm_blueprint.by_state("locked")) == 4
    assert len(vlm_blueprint.by_state("mature")) == 4


# ================================================================ 2) Stage 4 命中 mature 反手收种
def test_stage4_mature_receipt_reverses_into_harvest_and_sow(env, blueprint_policy,
                                                             tmp_path):
    orange = GRID_20[:16]         # 16 株橙花苞（先被抽查 → 3061s）
    unknown = GRID_20[16:20]      # 4 株未知粉色大花（本地只判 growing）
    frame = _frame(orange=orange, pink=unknown)
    runner = FakeRunner(tmp_path, frame, responses=[
        ("growing", 3061, None),      # 第 1 群（16 株）代表格读秒
        ("mature", None, (450, 1700)),  # 第 2 群（4 株）代表格弹出收获篮
    ], harvest_close_after=4, harvest_cells=unknown, sow_close_after=4)
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    # 初始两群均为 growing：本地不预判 mature，靠 Stage 4 点击真值触发
    assert len(blueprint.by_state("growing")) == 20
    assert not blueprint.by_state("mature")
    # Stage 4 先查 16 株橙花苞得 3061s
    orange_maturity = {(c.row, c.col): c.maturity_at for c in blueprint.cells
                       if (c.row, c.col) in set(orange)}
    assert set(orange_maturity) == set(orange)
    assert all(abs(value - (NOW + 3061)) < 1 for value in orange_maturity.values())
    # 4 株未知品种命中成熟 → 当场定向收 4 → 定向播 4
    assert (harvested, planted) == (4, 4), runner.logs[-12:]
    harvest = [b for b in runner.batches if b["harvest"]]
    sow = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in harvest] == [4], "只收 4 株未知成熟群"
    assert [b["count"] for b in sow] == [4], "只补种刚收掉的 4 格"
    assert runner.harvest_point == (450, 1700)
    assert harvest[0]["point"] == runner.harvest_point, "收获落点必须是底部收获篮安全坐标"
    # 16 株橙花苞完全未被动过（未收获、未播种、成熟时间保留）
    final = {(c.row, c.col): c for c in blueprint.cells}
    for cell in orange:
        assert final[cell].state == "growing"
        assert abs(final[cell].maturity_at - (NOW + 3061)) < 1
    for cell in unknown:
        assert final[cell].state == "growing"
        assert abs(final[cell].maturity_at - (NOW + 600)) < 1
    assert len(blueprint.by_state("growing")) == 20
    assert len(blueprint.by_state("mature")) == 0
    assert len(blueprint.by_state("empty")) == 0
    # 蓝图固化：20 格 growing
    saved_path = be.blueprint_path(tmp_path, 7, "fp-hotfix")
    assert saved_path.is_file()
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert sum(1 for cell in saved["cells"] if cell["state"] == "growing") == 20
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (NOW + 610)) < 1
    assert runner.cleaned >= 1, "读完代表格必须在 finally 关闭残留面板"


# ================================================================ 3) 僵尸时间戳与批次归并
def test_zombie_timestamps_filtered_and_batches_consolidated(env, tmp_path):
    now = int(time.time())
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 5, "zombie"), "zombie", now=now)
    cells = [(0, col) for col in range(4)] + [(1, col) for col in range(2)]
    ledger.ensure_grid(cells, now=now)

    # 僵尸槽位/批次：maturity_at = now - 20000（画面上的 -20355s）
    ledger.set_slot((0, 0), "growing", crop="花", planted_at=0,
                    maturity_at=now - 20000, batch_id="zombie", now=now)
    ledger.upsert_batch("zombie", crop="花", cells=["0,0"], planted_at=0,
                        maturity_at=now - 20000, state="growing", now=now)
    assert ledger.next_maturity_deadline(now=now) is None, "过期僵尸时间戳绝不能被当成有效期"

    # 本轮实测 480s：必须覆盖僵尸值，返回 now + 480（非负数、非 2 秒）
    batch = ledger.observe_probe((0, 0), state="growing", remaining_seconds=480,
                                 crop="花", total_minutes=10,
                                 group_cells=[(0, 0), (0, 1)], now=now)
    assert batch["maturity_at"] == now + 480
    deadline = ledger.next_maturity_deadline(now=now)
    assert deadline == now + 480 and deadline > now
    assert ledger.slots["0,0"]["maturity_at"] == now + 480
    # 僵尸批次被清空清理，不残留重复占用
    assert all(b["batch_id"] != "zombie" for b in ledger.batches)

    # 连续多轮读数（±120 秒窗口内）复用既有 batch_id，不产生重复膨胀批次
    for delta, remaining in ((30, 470), (60, 455), (90, 460)):
        ledger.observe_probe((0, 2), state="growing", remaining_seconds=remaining,
                             crop="花", total_minutes=10, group_cells=[(0, 2)],
                             now=now + delta)
    active = ledger.active_batches()
    assert len(active) == 1, f"±120 秒窗口内读数应复用同一 batch，实际 {len(active)} 批"
    assert len(ledger.batches) <= 2, f"批次不得膨胀：{ledger.batches}"

    # 过期槽位批量清理：maturity_at <= now 一律清为 None
    ledger.set_slot((1, 0), "growing", crop="花", maturity_at=now - 100,
                    batch_id="old", now=now)
    ledger.upsert_batch("old", crop="花", cells=["1,0"], planted_at=0,
                        maturity_at=now - 100, state="growing", now=now)
    cleared = ledger.prune_expired_timestamps(now=now)
    assert "1,0" in cleared["slots"]
    assert ledger.slots["1,0"]["maturity_at"] is None
    assert all(b["batch_id"] != "old" for b in ledger.batches)

    # farm.sync_ledger_deadline 同步清理：绝不让僵尸值覆盖本轮实测 480s
    logs: list[str] = []
    runner = object.__new__(farm_mod.FarmRunner)
    runner.log = logs.append
    runner.logs = logs
    runner._ledger = ledger
    runner._ledger_plan = {"next_deadline": now - 20355}
    runner.observed_maturity_at = None
    runner.pending_phase = None
    synced = farm_mod.FarmRunner.sync_ledger_deadline(runner)
    assert synced is not None and synced > now
    assert runner.observed_maturity_at is not None and runner.observed_maturity_at > now
    # 合并的是本轮实测（480s 起、每次 ±10s 抖动）而非 -20355s 僵尸值
    assert abs(runner.observed_maturity_at - synced) < 1
    assert now + 400 <= synced <= now + 600


# ================================================================ 4) 空转熔断 + 蓝图过期时间戳清理
def test_idle_fuse_and_blueprint_expired_timestamps_cleared(env, blueprint_policy,
                                                             tmp_path):
    logs: list[str] = []
    runner = object.__new__(farm_mod.FarmRunner)
    runner.log = logs.append
    runner.logs = logs
    runner.observed_maturity_at = None
    runner.maturity_placeholder = False
    runner._last_probe_remaining = None
    runner._blueprint_remaining_seconds = 3061
    assert farm_mod.FarmRunner.idle_fuse_seconds(runner, 2, 0, 0) == 3061
    assert any("空转熔断" in line for line in logs), logs
    # 保底 ≥30 秒
    runner._blueprint_remaining_seconds = 12
    assert farm_mod.FarmRunner.idle_fuse_seconds(runner, 2, 0, 0) == 30
    # 有收获/播种不熔断；无实测剩余保持原间隔
    runner._blueprint_remaining_seconds = 3061
    assert farm_mod.FarmRunner.idle_fuse_seconds(runner, 2, 2, 0) == 2
    assert farm_mod.FarmRunner.idle_fuse_seconds(runner, 2, 0, 2) == 2
    runner._blueprint_remaining_seconds = None
    assert farm_mod.FarmRunner.idle_fuse_seconds(runner, 2, 0, 0) == 2

    # 蓝图过期时间戳清理：上一轮 growing 的 maturity 已过期 → 清空并重新读秒，不产生负数调度
    stale = {cell: NOW - 20355 for cell in GRID_20}
    cells = []
    for index in range(24):
        row, col = divmod(index, 4)
        cell = be.BlueprintCell(index=index, row=row, col=col,
                                center=tuple(int(v) for v in LAYOUT.point(row, col)))
        if (row, col) in stale:
            cell.state = "growing"
            cell.group_id = 1
            cell.crop = "黄色时光珀"
            cell.maturity_at = stale[(row, col)]
            cell.confidence = "receipt"
        elif (row, col) in GRID_20:
            cell.state = "empty"
        else:
            cell.state = "locked"
        cells.append(cell)
    be.Blueprint(cells=cells, identity="fp-hotfix", updated_at=NOW).save(
        be.blueprint_path(tmp_path, 7, "fp-hotfix"))
    # Gate 20D-Hotfix：Stage 2 无成熟候选时先做 1 次最大花冠探针（橙花苞 crown 最高）
    # 探针命中倒计时 480s 回填橙花苞群；过期粉花在 Stage 4 未获倒计时后由过期清理置空
    orange = GRID_20[:16]
    pink = GRID_20[16:20]
    frame = _frame(orange=orange, pink=pink)
    fresh = FakeRunner(tmp_path, frame, responses=[
        ("growing", 480, None),
        ("unknown", None, None),   # Gate 20F：empty 回执现表示「作物栏打开=空地」，此处用未确认回执
    ])
    engine = be.BlueprintEngine(fresh, clock=lambda: NOW)
    engine.run_cycle(fresh.last_image)
    blueprint = engine.blueprint
    cell_states = {(c.row, c.col): c for c in blueprint.by_state("growing")}
    # 探针实测 480s 覆盖僵尸值；另一群未获倒计时仍带 -20355s → 过期清理置空
    assert all(abs(cell_states[cell].maturity_at - (NOW + 480)) < 1 for cell in orange)
    assert all(cell_states[cell].maturity_at is None for cell in pink)
    assert fresh.observed_maturity_at == pytest.approx(NOW + 490, abs=2)
    assert all(value is None or value > NOW
               for value in (c.maturity_at for c in blueprint.by_state("growing")))
    assert any("过期倒计时" in line for line in fresh.logs), fresh.logs
