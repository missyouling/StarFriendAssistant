"""Gate 20D：蓝图引擎「面板自终止」收清再播闭环 + Web 日志重复刷屏修复。

真机 23:11–23:14 现场：
  1. 20 朵全熟被本地视觉猜成「成熟 6 / 未成熟 13 / 空地 1」，旧引擎按猜数只点 6 下收获篮
     就停手并切去播种，最终漏收 2 朵；
  2. Web 控制台同一批时间戳日志被整段重复追加 5~10 次（慢响应并发轮询用同一 cursor 回放）。
"""
from __future__ import annotations

import re
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from sfa_web import log_ring
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]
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
    """面板自终止 mock：收获篮在 harvest_close_after 次触摸后消失，作物栏在 sow_close_after 后收起。"""

    def __init__(self, tmp_path, frame, *, responses=None, harvest_close_after=None,
                 harvest_cells=(), sow_close_after=None, fingerprint="fp-gate20d",
                 minutes=10, crop_name="黄色时光珀"):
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
        self.cleaned = 0
        self.crop_position_calls = 0
        self.seed_pos = (430, 1700)
        self.seed_ready = False
        self.harvest_point = (450, 1700)
        self.harvest_close_after = harvest_close_after
        self.harvest_cells = tuple(harvest_cells)
        self.sow_close_after = sow_close_after
        self.harvest_sent = 0
        self.sow_sent = 0
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}

    def _paint_empty(self, cell):
        x, y = LAYOUT.point(*cell)
        self.vision.frame[y - 34:y + 12, x - 22:x + 22] = _hsv_bgr(*SOIL)

    def transition_screenshot(self, *args, **kwargs):
        return self.last_image

    def screenshot(self, *args, **kwargs):
        return self.last_image

    def wait(self, seconds):
        self.waits.append(seconds)

    def click(self, point, reference=None):
        self.clicks.append(tuple(point))
        self.click_phases.append(self.phase)
        if self.phase == "sow":
            self.vision.seedbar = True
            self.seed_ready = False

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        count = int(count)
        if harvest:
            self.harvest_sent += count
            # 每批画面都变化（模拟收获推进），避免触发「连续 2 批无变化」安全退出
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


# ================================================================ 1) 视觉只猜 6 朵，实际 20 朵全熟
def test_visual_guess_6_but_actually_20_mature_harvests_all_then_sows_20(
        env, blueprint_policy, tmp_path):
    mature_guess = GRID_20[:6]
    growing_guess = GRID_20[6:19]
    empty_guess = GRID_20[19:20]
    states = {**{c: "mature" for c in mature_guess},
              **{c: "growing" for c in growing_guess},
              **{c: "empty" for c in empty_guess}}
    frame = _frame(states)
    runner = FakeRunner(
        tmp_path, frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=20, harvest_cells=GRID_20, sow_close_after=20,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    # 1) 感知初稿确实是视觉猜测（成熟 6 / 未成熟 13 / 空地 1）
    assert any("未解锁 4 / 成熟 6 / 未成熟 13 / 空地 1" in line
               for line in runner.logs), runner.logs

    # 2) 满盘到期一次性 20 连收一把收清，不提前停在 6
    harvest = [b for b in runner.batches if b["harvest"]]
    assert [b["count"] for b in harvest] == [20], runner.batches
    assert harvested == 20
    assert any("全盘收获完成：共触摸 20 次（收获篮已自动关闭）" in line
               for line in runner.logs), runner.logs
    # 收清后才播种（不得收播交错乒乓）
    first_sow = next(i for i, b in enumerate(runner.batches) if not b["harvest"])
    last_harvest = max(i for i, b in enumerate(runner.batches) if b["harvest"])
    assert last_harvest < first_sow, runner.batches
    sow = [b for b in runner.batches if not b["harvest"]]
    assert [b["count"] for b in sow] == [20], runner.batches
    assert planted == 20
    # 3) 蓝图无残花：20 格全部 growing（按作物周期休眠），0 成熟 / 0 空地
    assert len(blueprint.by_state("mature")) == 0
    assert len(blueprint.by_state("empty")) == 0
    growing = blueprint.by_state("growing")
    assert len(growing) == 20
    assert all(abs(c.maturity_at - (NOW + 600)) < 1 for c in growing)
    assert len(blueprint.by_state("locked")) == 4
    # 全部种满已精确知道成熟时间 → 跳过 Stage 4 无意义读秒点击
    assert _inspect_clicks(runner) == []
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (NOW + 610)) < 1


# ================================================================ 2) 安全硬上限保护
def test_harvest_stops_at_max_taps_when_basket_never_closes(env, blueprint_policy,
                                                            tmp_path):
    frame = _frame({cell: "mature" for cell in GRID_20})
    # 收获篮永不关闭（harvest_close_after=None）：满盘一次性 20 连收 + 安全补尾，
    # Gate 20E 硬上限 max_taps = unlocked+4 = 24 强停
    runner = FakeRunner(tmp_path, frame,
                        responses=[("mature", None, (450, 1700))],
                        harvest_close_after=None)
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    harvest = [b for b in runner.batches if b["harvest"]]
    assert sum(b["count"] for b in harvest) == 24
    assert [b["count"] for b in harvest] == [20, 4]
    assert len(harvest) == 2, "硬上限 24 次后必须停止，不得无限循环"
    assert harvested == 24
    assert any("安全退出" in line and "硬上限 24" in line for line in runner.logs), runner.logs
    # 收获篮仍开着 → 严禁切去播种/关面板
    assert planted == 0
    assert [b for b in runner.batches if not b["harvest"]] == []


# ================================================================ 3) 播种安全补尾
def test_sow_safe_tail_when_seedbar_stays_open_past_estimate(env, blueprint_policy,
                                                              tmp_path):
    empties = GRID_20[:5]
    growing = GRID_20[5:20]
    states = {**{c: "empty" for c in empties}, **{c: "growing" for c in growing}}
    frame = _frame(states)
    runner = FakeRunner(tmp_path, frame, sow_close_after=7)
    blueprint, _source, _elapsed = be.perceive_blueprint(
        runner, runner.last_image, now=NOW, log=runner.log, clock=lambda: NOW)
    assert len(blueprint.by_state("empty")) == 5
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    engine.sow_empty(runner.last_image, blueprint)

    sow = [b for b in runner.batches if not b["harvest"]]
    # 预估 5 格：先 4 下批量，再 1 下（第 5 格），作物栏仍开着 → 1+1 安全补尾直到第 7 下关闭
    assert [b["count"] for b in sow] == [4, 1, 1, 1], runner.batches
    assert runner.sow_sent == 7
    assert engine.planted == 7
    assert any("安全补尾" in line for line in runner.logs), runner.logs


# ================================================================ 4) 全盘播满跳过 Stage 4 冗余点击
def test_full_sow_skips_stage4_probe_and_sleeps_crop_minutes(env, blueprint_policy,
                                                              tmp_path):
    frame = _frame({cell: "empty" for cell in GRID_20})
    runner = FakeRunner(tmp_path, frame, sow_close_after=20)
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    assert (harvested, planted) == (0, 20)
    assert _inspect_clicks(runner) == [], "全盘播满后不得再有点击抽查"
    assert len(runner.clicks) == 1, "只应有一次点空地开作物栏"
    assert any("跳过 Stage 4" in line for line in runner.logs), runner.logs
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (NOW + 610)) < 1
    blueprint = engine.blueprint
    assert len(blueprint.by_state("growing")) == 20
    assert all(abs(c.maturity_at - (NOW + 600)) < 1
               for c in blueprint.by_state("growing"))


# ================================================================ 5) 日志游标/去重
def test_web_log_cursor_and_frontend_dedupe_contract(tmp_path):
    ring = log_ring.UserLogRing(tmp_path / "logs_ring.json")
    ring.append("第一行", at=100)
    ring.append("第二行", at=101)
    ring.append("第三行", at=102)
    first = ring.tail(0, 200)
    assert [line["seq"] for line in first["lines"]] == [1, 2, 3]
    assert first["cursor"] == 3
    # 顺序轮询推进 cursor 后不再回放旧行
    assert ring.tail(first["cursor"], 200)["lines"] == []
    # 并发慢响应重放同一 cursor 会拿到同一批旧行 → 前端必须按 seq 去重
    replay = ring.tail(0, 200)
    assert [line["seq"] for line in replay["lines"]] == [1, 2, 3]
    ring.append("第四行", at=103)
    delta = ring.tail(first["cursor"], 200)
    assert [line["seq"] for line in delta["lines"]] == [4]
    assert delta["cursor"] == 4

    js = (ROOT / "sfa_web" / "static" / "logs.js").read_text(encoding="utf-8")
    # 单飞闸门：并发轮询不得用同一 cursor 并行回放
    assert "var polling = false" in js
    assert "if (polling) { pendingPoll = true; return; }" in js
    assert "pendingPoll = false" in js
    # 严格 seq 游标去重：已渲染过的 seq 绝不重复追加
    assert "var lastSeq = 0" in js
    assert "if (seq && seq <= lastSeq) { return; }" in js
    assert "if (seq > lastSeq) { lastSeq = seq; }" in js
    # 单实例初始化 + 单一轮询定时器（不重复绑定）
    assert "var started = false" in js
    assert "if (started) { return; }" in js
    assert js.count("setInterval(pollLogs") == 1
    assert js.count("addEventListener('DOMContentLoaded'") == 1
    assert "EventSource" not in js


# ================================================================ Gate 20D-Hotfix
PINK = (150, 200, 220)


def _draw_pink_bloom(frame, cell, radius):
    """颜色无关最大花冠：高饱和粉紫大/小花（crown_area 明显但 flower<0.55 → 本地判 growing）。"""
    x, y = LAYOUT.point(*cell)
    cv2.circle(frame, (x, y - 10), radius, _hsv_bgr(*PINK), -1)


def _pink_frame(big_cells=(), bud_cells=(), big_radius=11, bud_radius=8):
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = _hsv_bgr(*SOIL)
    for cell in LOCKED_4:
        x, y = LAYOUT.point(*cell)
        frame[y - 34:y + 12, x - 22:x + 22] = _hsv_bgr(*GRASS)
    for cell in bud_cells:
        _draw_pink_bloom(frame, cell, bud_radius)
    for cell in big_cells:
        _draw_pink_bloom(frame, cell, big_radius)
    return frame


def _seed_growing_blueprint(tmp_path, maturity, *, identity="fp-gate20d"):
    cells = []
    for index, (row, col) in enumerate([(r, c) for r in range(6) for c in range(4)]):
        center = tuple(int(round(v)) for v in LAYOUT.point(row, col))
        cell = be.BlueprintCell(index=index, row=row, col=col, center=center)
        if (row, col) in GRID_20:
            cell.state = "growing"
            cell.group_id = 1
            cell.crop = "粉色初心蕊"
            cell.maturity_at = maturity
            cell.confidence = "receipt"
        else:
            cell.state = "locked"
        cells.append(cell)
    blueprint = be.Blueprint(cells=cells, identity=identity, updated_at=NOW, source="local")
    blueprint.save(be.blueprint_path(tmp_path, 7, identity))
    return blueprint


def test_color_agnostic_largest_crown_probe_hits_basket_despite_future_maturity(
        env, blueprint_policy, tmp_path):
    """6 朵高 crown 成熟粉花 + 14 朵低 crown 粉花苞：即使蓝图 growing 全是未来 219s，
    仍必须点击最大花冠格，命中收获篮后一把收清 6 朵。"""
    big = GRID_20[:6]
    buds = GRID_20[6:20]
    frame = _pink_frame(big, buds)
    # 上一轮误标：全部 growing 且带未来 maturity_at=NOW+219
    _seed_growing_blueprint(tmp_path, NOW + 219)

    runner = FakeRunner(
        tmp_path, frame,
        responses=[("mature", None, (450, 1700))],
        harvest_close_after=6, harvest_cells=big,
    )
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    # 感知初稿全部为 growing（颜色无关：成熟粉花不靠颜色阈值）
    assert any("成熟 0" in line for line in runner.logs), runner.logs
    # 必须仍执行最大花冠探针并点中 6 朵大粉花之一
    assert len(runner.clicks) >= 1
    first_click = runner.clicks[0]
    big_centers = {LAYOUT.point(*cell) for cell in big}
    assert first_click in big_centers, f"首次探针必须落在最大花冠格，实际 {first_click}"
    # 命中收获篮 → 一把收清 6 朵
    harvest = [b for b in runner.batches if b["harvest"]]
    assert sum(b["count"] for b in harvest) == 6, runner.batches
    assert harvested == 6
    assert any("最大花冠探针命中收获篮" in line for line in runner.logs), runner.logs
    assert any("收获篮已自动关闭" in line for line in runner.logs), runner.logs
    # 6 格收后变空（齐步收敛 6<14 且剩余 219s≤15 分钟，暂缓补种），14 花苞保留倒计时
    assert len(blueprint.by_state("mature")) == 0
    assert len(blueprint.by_state("empty")) == 6
    growing = blueprint.by_state("growing")
    assert {(c.row, c.col) for c in growing} == set(buds)
    assert all(abs(c.maturity_at - (NOW + 219)) < 1 for c in growing)


def test_truly_unripe_garden_takes_one_probe_countdown_then_stops(
        env, blueprint_policy, tmp_path):
    """20 格全是未熟粉色花苞：只点 1 次最大花冠格拿 219s 倒计时，关面板，不误收不反复抽检。"""
    frame = _pink_frame((), GRID_20)
    runner = FakeRunner(tmp_path, frame, responses=[("growing", 219, None)])
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    assert (harvested, planted) == (0, 0)
    assert len(runner.clicks) == 1, f"全未熟只允许 1 次最大花冠探针：{runner.clicks}"
    assert runner.batches == []
    assert runner.cleaned >= 1, "命中倒计时后必须关闭面板"
    assert any("最大花冠探针命中倒计时" in line for line in runner.logs), runner.logs
    growing = blueprint.by_state("growing")
    assert len(growing) == 20
    assert all(abs(c.maturity_at - (NOW + 219)) < 1 for c in growing)
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (NOW + 229)) < 1
    # Stage 4 不再重复抽查（倒计时已知）
    inspect_clicks = _inspect_clicks(runner)
    assert len(inspect_clicks) == 1, "只应有探针这 1 次点击，无 Stage 4 重复抽检"


def test_logs_js_template_has_non_empty_version_query(client, helpers):
    helpers.register(client, "g20dh-logs@example.com")
    html = client.get("/app/logs").text
    match = re.search(r'<script src="/static/logs\.js\?v=([^"]+)"', html)
    assert match is not None, f"logs.js 引用缺少 ?v= 版本参数：{html[-400:]}"
    version = match.group(1)
    assert version.strip() not in ("", "{{ asset_ver }}")
    assert "20d2" in version or len(version) >= 6
