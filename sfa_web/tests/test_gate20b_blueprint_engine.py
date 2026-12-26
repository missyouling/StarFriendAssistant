"""Gate 20B：24 格单帧蓝图引擎 v2（blueprint_engine + 灰度开关）。

覆盖全部地块组合与异常分支：
  1. 全成熟（20 熟 + 4 锁）→ 收 20 → 播 20 → 20 格全 growing，休眠 ≈ minutes*60；
  2. 全未熟（20 生长 + 4 锁）→ 0 收 0 播，1 次代表格读秒 + 关面板；
  3. 全空地（20 空 + 4 锁）→ 跳过收获，直接开栏播 20，落盘；
  4. 成熟 + 未熟（4 熟 + 16 苗 + 4 锁）→ 只收 4、只播 4，按 min(苗, 新播) 休眠；
  5. 未熟 + 空地：剩余 > 15 分立即补种；剩余 ≤ 15 分触发齐步收敛暂不补种；
  6. 三态混种（6 熟 + 10 苗 + 4 空 + 4 锁）→ 收 6 → 合并 10 空播 10 → 读 10 苗 → 20 growing；
  7. 视觉误判自纠：成熟候选点出倒计时面板 → 该群修正 growing、关面板、0 误收、不抛冲突；
  8. VLM 单帧结构化校核：混合群触发 1 次（max_tokens=600 / 硬超时 12s / 无备用慢通道），
     超时或异常无缝降级本地四分类并完成整轮；
  9. 蓝图持久化跨轮继承：第 2 轮继承未过期 maturity_at，不再重复点击读秒；
 10. 灰度隔离：farm_engine_mode=legacy（默认）不进入 BlueprintEngine；blueprint 才委托。
另含：策略键默认/校验/system_settings 持久化、设置页下拉静态契约、原子落盘无残留 tmp。
"""
from __future__ import annotations

import json
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from sfa_web import db
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]
LAYOUT = BoardLayout(520.0, 1127.0, 90.0, 42.0, manual=True)
GRID_20 = [(row, col) for row in range(5) for col in range(4)]
LOCKED_4 = [(5, col) for col in range(4)]
NOW = 1_800_000_000.0
MAPPED = 4 * 6


def _hsv_bgr(h, s, v):
    return tuple(int(x) for x in cv2.cvtColor(np.uint8([[[h, s, v]]]),
                                              cv2.COLOR_HSV2BGR)[0, 0])


SOIL = (15, 130, 130)
GOLD = (22, 220, 240)
RED = (2, 180, 110)
PURPLE = (140, 150, 130)


def _frame(states):
    """按 cell→state 合成一帧 852×1920 花园（裸土基底 + 各格特征色块）。"""
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = _hsv_bgr(*SOIL)
    for cell, state in states.items():
        x, y = LAYOUT.point(*cell)
        if state == "mature":
            frame[y - 30:y + 8, x - 18:x + 18] = _hsv_bgr(*GOLD)
        elif state == "growing":
            frame[y - 16:y + 2, x - 9:x + 9] = _hsv_bgr(*RED)
        elif state == "purple":
            frame[y - 16:y + 4, x - 10:x + 10] = _hsv_bgr(*PURPLE)
    return frame


def _image():
    return Image.new("RGB", (852, 1920), (30, 60, 30))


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
    """最小可观测假 runner：脚本化点击回执，记录全部点击/批次/清理动作。"""

    def __init__(self, tmp_path, frame, *, minutes=10, crop_name="黄色时光珀",
                 responses=None, unlocked=GRID_20, empty_cells=(),
                 fingerprint="fp-blueprint", user_id=7, cloud=None, settings=None,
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
        self.device = SimpleNamespace(device="dev-1",
                                      verified_fingerprint=fingerprint)
        self.vision = FakeVision(frame, unlocked)
        self.last_image = _image()
        self._last_probe_remaining = None
        self._responses = deque(responses or [])
        self.empty_cells = {tuple(cell) for cell in empty_cells}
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
        # Gate 20D：面板自终止 mock —— 收获篮/作物栏在触摸达阈值后自动消失
        self.harvest_close_after = harvest_close_after
        self.harvest_cells = tuple(harvest_cells)
        self.sow_close_after = sow_close_after
        self.harvest_sent = 0
        self.sow_sent = 0
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}
        if settings:
            self.settings.update(settings)

    # ---- 截图 / 等待
    def transition_screenshot(self, *args, **kwargs):
        self.screenshots += 1
        return self.last_image

    def screenshot(self, *args, **kwargs):
        self.screenshots += 1
        return self.last_image

    def wait(self, seconds):
        self.waits.append(seconds)

    # ---- 点击
    def _cell_near(self, point):
        for row in range(6):
            for col in range(4):
                if all(abs(a - b) <= 3 for a, b in
                       zip(LAYOUT.point(row, col), point, strict=True)):
                    return (row, col)
        return None

    def click(self, point, reference=None):
        point = tuple(point)
        self.clicks.append(point)
        # 与真机一致：只有播种阶段点击空地才会打开作物栏（收获/抽查点击不会）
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
                # 模拟批内最后一下收完后收获篮自动消失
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
        self.batches.append({"point": tuple(point), "count": count,
                             "harvest": False})
        return count

    # ---- 回执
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


@pytest.fixture()
def blueprint_policy(env):
    sample_registry.update_policy({"farm_engine_mode": "blueprint",
                                   "hetero_convergence_minutes": 15})
    yield


def _run(runner, *, now=NOW):
    engine = be.BlueprintEngine(runner, clock=lambda: now)
    result = engine.run_cycle(runner.last_image)
    return engine, result


def _all_cells():
    return [(row, col) for row in range(6) for col in range(4)]


def _seed_previous_blueprint(tmp_path, growing_maturity, *, unlocked=GRID_20,
                             identity="fp-blueprint", user_id=7, now=NOW):
    """写一份上一轮蓝图（供跨轮继承与齐步收敛场景）。"""
    cells = []
    for index, (row, col) in enumerate(_all_cells()):
        center = LAYOUT.point(row, col)
        cell = be.BlueprintCell(index=index, row=row, col=col, center=center)
        if (row, col) in growing_maturity:
            cell.state = "growing"
            cell.group_id = 1
            cell.crop = "黄色时光珀"
            cell.maturity_at = growing_maturity[(row, col)]
            cell.confidence = "receipt"
        elif (row, col) in unlocked:
            cell.state = "empty"
        else:
            cell.state = "locked"
        cells.append(cell)
    blueprint = be.Blueprint(cells=cells, identity=identity, updated_at=now)
    blueprint.save(be.blueprint_path(tmp_path, user_id, identity))
    return blueprint


# ================================================================ 1) 全成熟
def test_full_mature_harvest_20_then_sow_20(env, blueprint_policy, tmp_path):
    states = {cell: "mature" for cell in GRID_20}
    runner = FakeRunner(tmp_path, _frame(states), empty_cells=GRID_20,
                        responses=[("mature", None, (450, 1700))],
                        harvest_close_after=20, harvest_cells=GRID_20,
                        sow_close_after=20)
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (20, 20)
    blueprint = engine.blueprint
    assert len(blueprint.cells) == MAPPED
    assert len(blueprint.by_state("growing")) == 20
    assert len(blueprint.by_state("locked")) == 4
    assert all(cell.state == "growing" and cell.maturity_at == NOW + 600
               for cell in blueprint.by_state("growing"))
    # Gate 20E：满盘到期一次性连收 [20] + 确切空地一次性连播 [20]；末株齐熟 +10s 缓冲
    harvest = [b for b in runner.batches if b["harvest"]]
    assert [b["count"] for b in harvest] == [20]
    sow = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in sow] == [20]
    assert runner.observed_maturity_at == NOW + 610
    assert any("[蓝图引擎] 24格感知：未解锁 4 / 成熟 20 / 未成熟 0 / 空地 0" in line
               for line in runner.logs), runner.logs
    path = be.blueprint_path(tmp_path, 7, "fp-blueprint")
    assert path.is_file() and not list(path.parent.glob("*.tmp"))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert len(saved["cells"]) == MAPPED


# ================================================================ 2) 全未熟
def test_all_growing_only_probes_one_representative(env, blueprint_policy, tmp_path):
    states = {cell: "growing" for cell in GRID_20}
    runner = FakeRunner(tmp_path, _frame(states),
                        responses=[("growing", 900, None)])
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (0, 0)
    assert len(runner.clicks) == 1, f"1 群只读 1 次代表格倒计时：{runner.clicks}"
    assert runner.cleaned >= 1, "读完倒计时必须在 finally 关闭残留面板"
    blueprint = engine.blueprint
    assert all(cell.maturity_at == NOW + 900 for cell in blueprint.by_state("growing"))
    assert runner.observed_maturity_at == NOW + 910
    assert not runner.batches


# ================================================================ 3) 全空地
def test_all_empty_skips_harvest_and_sows_20(env, blueprint_policy, tmp_path):
    states = {cell: "empty" for cell in GRID_20}
    runner = FakeRunner(tmp_path, _frame(states), empty_cells=GRID_20,
                        sow_close_after=20)
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (0, 20)
    assert not [b for b in runner.batches if b["harvest"]], "全空地不得触发收获"
    assert [b["count"] for b in runner.batches] == [4, 4, 4, 4, 4]
    blueprint = engine.blueprint
    assert len(blueprint.by_state("growing")) == 20
    assert all(cell.crop == "黄色时光珀" and cell.maturity_at == NOW + 600
               for cell in blueprint.by_state("growing"))
    assert be.blueprint_path(tmp_path, 7, "fp-blueprint").is_file()
    # 只点过 1 个空地用于打开作物栏；不得对每块空地逐一点击（不点穿背包）
    assert len(runner.clicks) == 1


# ================================================================ 4) 成熟 + 未熟
def test_mature_plus_growing_harvests_only_4_and_sows_only_4(env, blueprint_policy,
                                                             tmp_path):
    mature = GRID_20[:4]
    seedlings = GRID_20[4:]
    states = {**{c: "mature" for c in mature}, **{c: "growing" for c in seedlings}}
    runner = FakeRunner(tmp_path, _frame(states), empty_cells=GRID_20,
                        responses=[("mature", None, (450, 1700)),
                                   ("growing", 1200, None)],
                        harvest_close_after=4, harvest_cells=mature,
                        sow_close_after=4)
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (4, 4)
    assert [b["count"] for b in runner.batches if b["harvest"]] == [4]
    assert [b["count"] for b in runner.batches if not b["harvest"]] == [4]
    blueprint = engine.blueprint
    assert len(blueprint.by_state("growing")) == 20
    assert len(blueprint.by_state("mature")) == 0
    assert len(blueprint.by_state("locked")) == 4
    seedling_centers = {LAYOUT.point(*cell) for cell in seedlings}
    seedling_clicks = [p for p in runner.clicks if p in seedling_centers]
    assert len(seedling_clicks) == 1, "16 株幼苗只允许 1 次同群代表格读秒"
    maturity = sorted(cell.maturity_at for cell in blueprint.by_state("growing"))
    assert maturity.count(NOW + 1200) == 16
    assert maturity.count(NOW + 600) == 4
    assert runner.observed_maturity_at == NOW + 610, "异构双批取 min(16 幼苗, 4 新播) + 10s 缓冲"


# ================================================================ 5) 未熟 + 空地：普通补种 vs 齐步收敛
def test_growing_plus_empty_sows_when_remaining_beyond_window(env, blueprint_policy,
                                                             tmp_path):
    growing = GRID_20[:16]
    empties = GRID_20[16:20]
    _seed_previous_blueprint(tmp_path, {c: NOW + 3600 for c in growing})
    states = {**{c: "growing" for c in growing}, **{c: "empty" for c in empties}}
    runner = FakeRunner(tmp_path, _frame(states), empty_cells=empties,
                        sow_close_after=4,
                        responses=[("growing", 3600, None)])  # Gate 20D-H: 最大花冠探针实测
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (0, 4), "剩余 > 15 分钟应立即补种空地"
    assert [b["count"] for b in runner.batches if not b["harvest"]] == [4]
    assert not any("触发齐步收敛" in line for line in runner.logs)
    # 已继承的幼苗倒计时保持原值（不再重复读秒）
    blueprint = engine.blueprint
    inherited = [c for c in blueprint.by_state("growing")
                 if (c.row, c.col) in set(growing)]
    assert all(c.maturity_at == NOW + 3600 for c in inherited)


def test_growing_plus_empty_defers_sow_within_convergence_window(env, blueprint_policy,
                                                                 tmp_path):
    growing = GRID_20[:16]
    empties = GRID_20[16:20]
    _seed_previous_blueprint(tmp_path, {c: NOW + 600 for c in growing})
    states = {**{c: "growing" for c in growing}, **{c: "empty" for c in empties}}
    runner = FakeRunner(tmp_path, _frame(states), empty_cells=empties,
                        responses=[("growing", 600, None)])  # Gate 20D-H: 最大花冠探针实测
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (0, 0), "剩余 ≤ 15 分钟必须齐步收敛、暂不补种"
    assert any("[蓝图引擎] 触发齐步收敛" in line for line in runner.logs), runner.logs
    # Gate 20D-Hotfix：即使已继承 future maturity，仍强制 1 次最大花冠探针（不播种、不批量）
    assert not runner.batches and len(runner.clicks) == 1
    assert runner.clicks[0] in {LAYOUT.point(*cell) for cell in growing}
    assert any("最大花冠探针命中倒计时" in line for line in runner.logs), runner.logs
    blueprint = engine.blueprint
    assert len(blueprint.by_state("empty")) == 4
    assert all(c.maturity_at == NOW + 600 for c in blueprint.by_state("growing"))


# ================================================================ 6) 三态混种
def test_three_state_mix_harvest_6_then_sow_10_then_read_10_seedlings(env,
                                                                     blueprint_policy,
                                                                     tmp_path):
    mature = GRID_20[:6]
    seedlings = GRID_20[6:16]
    empties = GRID_20[16:20]
    states = {**{c: "mature" for c in mature},
              **{c: "growing" for c in seedlings},
              **{c: "empty" for c in empties}}
    runner = FakeRunner(tmp_path, _frame(states), empty_cells=empties,
                        responses=[("mature", None, (450, 1700)),
                                   ("growing", 1500, None)],
                        harvest_close_after=6, harvest_cells=mature,
                        sow_close_after=10)
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (6, 10)
    assert [b["count"] for b in runner.batches if b["harvest"]] == [6]
    # Gate 20E：确切收获 6 格 → 先一次性 6 连播，作物栏仍开（还有 4 个视觉空地）→ 每次 1 下补尾到 10
    assert [b["count"] for b in runner.batches if not b["harvest"]] == [6, 1, 1, 1, 1]
    blueprint = engine.blueprint
    assert len(blueprint.by_state("growing")) == 20
    assert len(blueprint.by_state("empty")) == 0
    assert len(blueprint.by_state("locked")) == 4
    maturity = sorted(cell.maturity_at for cell in blueprint.by_state("growing"))
    assert maturity.count(NOW + 1500) == 10, "10 株幼苗由 1 次代表格读秒回填整群"
    assert maturity.count(NOW + 600) == 10, "合并 10 空地统一播种，同一成熟时间"
    assert runner.observed_maturity_at == NOW + 610
    assert be.blueprint_path(tmp_path, 7, "fp-blueprint").is_file()


# ================================================================ 7) 视觉误判自纠
def test_mature_false_positive_corrects_group_without_conflict(env, blueprint_policy,
                                                               tmp_path):
    misjudged = GRID_20[:6]
    seedlings = GRID_20[6:20]
    states = {**{c: "mature" for c in misjudged},
              **{c: "growing" for c in seedlings}}
    runner = FakeRunner(tmp_path, _frame(states),
                        responses=[("growing", 300, None),
                                   ("growing", 800, None)])
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (0, 0), "点出倒计时面板说明未成熟，不得误收获"
    assert not runner.batches, "零批量点击"
    assert len(runner.clicks) == 2
    assert runner.cleaned >= 1, "关闭倒计时面板"
    assert any("修正为未成熟" in line for line in runner.logs), runner.logs
    blueprint = engine.blueprint
    assert len(blueprint.by_state("mature")) == 0
    assert len(blueprint.by_state("growing")) == 20
    corrected = {(c.row, c.col): c for c in blueprint.by_state("growing")}
    assert all(corrected[cell].maturity_at == NOW + 300 for cell in misjudged)
    assert all(corrected[cell].maturity_at == NOW + 800 for cell in seedlings)


# ================================================================ 8) VLM 12s 硬超时与降级
VLM_CLOUD = {
    "base_url": "https://vlm.example.test/v1",
    "api_key": "test-key",
    "model": "glm-4v-flash",
    "timeout": 30,
    "fallback": {"base_url": "https://slow.example.test/v1", "api_key": "k2",
                 "model": "slow-vlm", "timeout": 74},
}


def test_vlm_not_called_for_single_growing_group(env, blueprint_policy, tmp_path,
                                                 monkeypatch):
    calls = []

    def fail_post(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("单群纯静态画面不得触发 VLM")

    monkeypatch.setattr(be, "_post_vlm_json", fail_post)
    states = {cell: "growing" for cell in GRID_20}
    runner = FakeRunner(tmp_path, _frame(states), cloud=VLM_CLOUD)
    blueprint, source, _elapsed = be.perceive_blueprint(
        runner, runner.last_image, now=NOW, log=runner.log, clock=lambda: NOW)
    assert calls == []
    assert source == "local"
    assert len(blueprint.by_state("growing")) == 20


def test_vlm_mixed_groups_single_json_request_and_protection(env, blueprint_policy,
                                                             tmp_path, monkeypatch):
    captured = {}

    def fake_post(url, api_key, payload, timeout):
        captured.update(url=url, api_key=api_key, payload=payload, timeout=timeout)
        cells = [{"i": index + 1, "state": "growing"} for index in range(MAPPED)]
        cells[0]["state"] = "mature"      # 第 1 格（红苗）改判成熟
        cells[16]["state"] = "growing"    # 第 17 格（强裸土空地）不得被推翻
        cells[23]["state"] = "empty"      # 第 24 格（未解锁）不得被推翻
        return {"choices": [{"message": {
            "content": json.dumps({"cells": cells})}}]}

    monkeypatch.setattr(be, "_post_vlm_json", fake_post)
    red = GRID_20[:10]
    purple = GRID_20[10:16]
    empties = GRID_20[16:20]
    states = {**{c: "growing" for c in red},
              **{c: "purple" for c in purple},
              **{c: "empty" for c in empties}}
    runner = FakeRunner(tmp_path, _frame(states), cloud=VLM_CLOUD)
    runner.settings["blueprint_vlm_enabled"] = True
    blueprint, source, _elapsed = be.perceive_blueprint(
        runner, runner.last_image, now=NOW, log=runner.log, clock=lambda: NOW)
    assert source == "local+vlm"
    # 单次请求 / 模型与上限 / 硬超时 ≤ 12 秒 / 无备用慢通道
    assert captured["url"] == "https://vlm.example.test/v1/chat/completions"
    assert captured["api_key"] == "test-key"
    assert captured["payload"]["model"] == "glm-4v-flash"
    assert captured["payload"]["max_tokens"] == 600
    assert captured["timeout"] <= 12.0
    content = captured["payload"]["messages"][0]["content"]
    assert content[0]["type"] == "image_url"
    assert str(content[0]["image_url"]["url"]).startswith("data:image/png;base64,")
    text = content[1]["text"]
    assert "1" in text and "24" in text and "locked" in text and "cells" in text
    # 应用 VLM：红苗第 1 格改判成熟；强裸土空地 / 未解锁格受保护不被推翻
    by_cell = {(cell.row, cell.col): cell for cell in blueprint.cells}
    assert by_cell[(0, 0)].state == "mature"
    assert by_cell[(0, 0)].confidence == "vlm"
    assert by_cell[(4, 0)].state == "empty", "本地强特征空地不得被 VLM 推翻"
    assert by_cell[(5, 3)].state == "locked", "未解锁格不得被 VLM 推翻"
    assert any("来源：local+vlm" in line for line in runner.logs), runner.logs


def test_vlm_timeout_degrades_to_local_and_never_uses_fallback(env, blueprint_policy,
                                                              tmp_path, monkeypatch):
    def boom(url, api_key, payload, timeout):
        assert timeout <= 12.0, f"硬超时 12 秒，实际 {timeout}"
        raise TimeoutError("vlm hard timeout")

    monkeypatch.setattr(be, "_post_vlm_json", boom)

    def forbidden_fallback(*args, **kwargs):
        raise AssertionError("严禁回退到备用慢通道")

    from sfa_web.farm_core import seedbar_calibration
    monkeypatch.setattr(seedbar_calibration, "propose_box", forbidden_fallback)
    red = GRID_20[:10]
    purple = GRID_20[10:20]
    states = {**{c: "growing" for c in red}, **{c: "purple" for c in purple}}
    runner = FakeRunner(tmp_path, _frame(states), cloud=VLM_CLOUD,
                        responses=[("growing", 700, None),
                                   ("growing", 700, None)])
    runner.settings["blueprint_vlm_enabled"] = True
    engine, (harvested, planted) = _run(runner)
    assert (harvested, planted) == (0, 0)
    assert len(engine.blueprint.by_state("growing")) == 20
    assert any("来源：local）" in line for line in runner.logs), runner.logs
    assert any("VLM" in line and "降级" in line for line in runner.logs), runner.logs
    # 本地四分类仍完成整轮：两群各 1 次读秒 + 回填 + 落盘
    assert len(runner.clicks) == 2
    assert all(cell.maturity_at == NOW + 700
               for cell in engine.blueprint.by_state("growing"))
    assert be.blueprint_path(tmp_path, 7, "fp-blueprint").is_file()


# ================================================================ 9) 跨轮继承
def test_blueprint_persisted_and_inherited_next_round(env, blueprint_policy, tmp_path):
    states = {cell: "growing" for cell in GRID_20}
    frame = _frame(states)
    first = FakeRunner(tmp_path, frame, responses=[("growing", 1800, None)])
    engine1, _ = _run(first, now=NOW)
    assert len(first.clicks) == 1
    saved_path = be.blueprint_path(tmp_path, 7, "fp-blueprint")
    assert saved_path.is_file()
    assert all(c.maturity_at == NOW + 1800
               for c in engine1.blueprint.by_state("growing"))

    # 第 2 轮（100 秒后）：Gate 20D-Hotfix 起即使已继承未来倒计时，仍必须做 1 次最大花冠探针
    # （防止上一轮过时/误标的 growing 倒计时静默压制真实成熟花），实测剩余 1700s 与继承值一致
    second = FakeRunner(tmp_path, frame, responses=[("growing", 1700, None)])
    engine2, (harvested, planted) = _run(second, now=NOW + 100)
    assert (harvested, planted) == (0, 0)
    assert len(second.clicks) == 1, "继承后仍必须执行 1 次最大花冠探针"
    assert second.cleaned >= 1
    assert all(c.maturity_at == NOW + 1800
               for c in engine2.blueprint.by_state("growing"))
    assert second.observed_maturity_at == NOW + 1810
    # 损坏文件自动重建，不抛异常
    saved_path.write_text("{broken json", encoding="utf-8")
    corrupted = be.Blueprint.load(saved_path)
    assert corrupted is None
    third = FakeRunner(tmp_path, frame, responses=[("growing", 500, None)])
    engine3, _ = _run(third, now=NOW + 200)
    assert len(third.clicks) == 1, "蓝图损坏后按本地视觉重建并正常读秒"
    assert all(c.maturity_at == NOW + 200 + 500
               for c in engine3.blueprint.by_state("growing"))


# ================================================================ 10) 灰度隔离
def test_farm_engine_mode_legacy_isolation_and_delegation(env, monkeypatch, tmp_path):
    # Gate 20G：默认引擎已切为 blueprint；显式选择 legacy 时仍 100% 走经典路径
    assert sample_registry.get_policy()["farm_engine_mode"] == "blueprint"
    sample_registry.update_policy({"farm_engine_mode": "legacy"})
    fake = SimpleNamespace()
    assert farm_mod.FarmRunner._blueprint_engine_mode(fake) is False

    sample_registry.update_policy({"farm_engine_mode": "blueprint"})
    assert farm_mod.FarmRunner._blueprint_engine_mode(fake) is True

    source = Path(farm_mod.__file__).read_text(encoding="utf-8")
    marker = source.index("if self._blueprint_engine_mode():")
    window = source[marker:marker + 400]
    assert "_run_blueprint_cycle(image)" in window, "legacy 分支不得触碰蓝图引擎"

    calls = []

    class SpyEngine:
        def __init__(self, runner):
            calls.append(("init", runner))

        def run_cycle(self, image):
            calls.append(("run", image))
            return (3, 4)

    monkeypatch.setattr(be, "BlueprintEngine", SpyEngine)
    sentinel = object()
    delegating = SimpleNamespace(
        log=lambda *_: None,
        detect_daily_grid=lambda image: image,
        _safe_observe_ledger=lambda image: None,
        _blueprint_engine_mode=lambda: True,
    )
    assert farm_mod.FarmRunner._run_blueprint_cycle(delegating, sentinel) == (3, 4)
    assert calls[0][0] == "init" and ("run", sentinel) in calls
    # 恢复默认，避免污染后续用例
    sample_registry.update_policy({"farm_engine_mode": "blueprint"})


# ================================================================ 策略键 / UI 静态契约
def _admin(client, helpers, email="g20b-admin@example.com"):
    helpers.register(client, email)
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", (email,))
    helpers.login_as(client, email)
    return client


def test_farm_engine_mode_policy_default_validation_and_system_settings(env, client,
                                                                        helpers):
    admin = _admin(client, helpers)
    policy = admin.get("/api/v1/admin/samples/policy").json()["policy"]
    assert policy["farm_engine_mode"] == "blueprint", "默认必须是 blueprint（异常自动降级经典引擎）"

    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"farm_engine_mode": "bogus"}).status_code == 400
    updated = admin.patch("/api/v1/admin/samples/policy",
                          json={"farm_engine_mode": "blueprint"}).json()
    assert updated["ok"] is True
    assert updated["policy"]["farm_engine_mode"] == "blueprint"
    row = db.q1("SELECT value FROM system_settings WHERE key='farm_engine_mode'")
    assert row is not None and row["value"] == "blueprint"
    assert db.q1("SELECT value FROM app_settings"
                 " WHERE key='sample_policy_farm_engine_mode'") is None
    again = admin.get("/api/v1/admin/samples/policy").json()["policy"]
    assert again["farm_engine_mode"] == "blueprint"
    restored = admin.patch("/api/v1/admin/samples/policy",
                           json={"farm_engine_mode": "legacy"}).json()
    assert restored["policy"]["farm_engine_mode"] == "legacy"


def test_blueprint_ui_dropdown_static_contract():
    template = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(
        encoding="utf-8")
    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")
    # 下拉框位于「自动种植识别与自进化配置」抽屉内，含经典/蓝图两个选项与 1 行说明
    drawer = template[template.index("samplePolicyCard"):template.index("sampleToolboxCard")]
    assert 'id="s-farm-engine-mode"' in drawer
    assert '<option value="legacy"' in drawer and "经典引擎（兜底兼容）" in drawer
    assert ('<option value="blueprint"' in drawer
            and "24 格蓝图引擎（默认，异常自动降级经典引擎）" in drawer)
    assert "自动种植执行引擎" in drawer
    assert "farm_engine_mode" in js and "s-farm-engine-mode" in js
    # 新样式只用设计令牌，不引入硬编码色值
    block = css[css.index("Gate 20B"):]
    assert "var(--" in block
    assert "#" not in block.split("}")[0], "Gate 20B 样式不得硬编码色值"


def test_blueprint_engine_module_public_api():
    for name in ("BlueprintCell", "Blueprint", "BlueprintEngine", "perceive_blueprint",
                 "blueprint_path", "classify_cell_feature"):
        assert hasattr(be, name), f"blueprint_engine 缺少 {name}"
    assert be.CELL_COUNT == 24 and be.HARVEST_SAFE_CHUNK == 6 and be.SOW_SAFE_CHUNK == 4
    assert be.VLM_MAX_TOKENS == 600 and be.VLM_TIMEOUT_SECONDS == 12.0
