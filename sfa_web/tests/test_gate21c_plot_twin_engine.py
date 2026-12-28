"""Gate 21C：单格异构种植数字孪生引擎（1~24 号地块台账主控 + 异构混种按格收种 + Web 24 格实时孪生面板）。

覆盖：
  1. twin_scheduler 纯函数：到期/空地/未知分类、每格独立作物分组、免巡检休眠与合并唤醒窗口；
  2. 异构 3 作物混种全流程：t=1m 仅收 3 号地并补种 C04(15m) 更新台账，1/2 号不动；
     t=3m 仅收 2 号地并补种，crop_catalog.harvested_qty 精确递增；
  3. 合并唤醒窗口：2/3 号地相差 40 秒在 120 秒窗口内合并为单次唤醒，窗口 0 按最早单格；
  4. 全盘 20 格齐熟快路径：单次 HDC 批量 20 连收/连播，零退化；
  5. 单格漂移自愈：台账以为成熟实际弹出倒计时/作物栏 → 仅修正该格，不污染其他格；
  6. 双孪生统一唤醒：地块 30 分钟后熟 vs 订单 5 分钟后熟 → 唤醒取 5 分钟；
  7. GET /api/v1/twin/plots 用户隔离与字段完整性；Web 24 格面板双主题契约。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import plot_numbering
from sfa_web.farm_core import twin_scheduler as ts
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import digital_twin

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
LAYOUT = BoardLayout(515.0, 1050.0, 90.0, 42.0, manual=True)
GRID_20 = [(row, col) for row in range(5) for col in range(4)]
LOCKED_4 = [(5, col) for col in range(4)]
NOW = 1_800_000_000.0
BASKET_POINT = (450, 1700)
SEED_POS = (430, 1700)


def _insert_user(email: str, *, role: str = "user") -> int:
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, role, "星海管理员" if role == "admin" else f"用户-{email[:6]}",
         version, stamp, stamp, stamp)))


def _client_as(app, user_id: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    assert row
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return client


def _set_plot(uid: int, plot_no: int, state: str, crop_code: str = "",
              *, mature_at: int | None = None, planted_at: int | None = None,
              data_source: str = "server_planted") -> None:
    fields: dict[str, object] = {
        "state": state, "crop_code": crop_code, "mature_at": mature_at,
        "data_source": data_source,
    }
    if planted_at is not None:
        fields["planted_at"] = planted_at
    digital_twin.update_plot(uid, plot_no, fields)


class _FakeVision:
    def __init__(self, unlocked=GRID_20):
        self.grid = [tuple(cell) for cell in unlocked]
        self.calibrated_board = SimpleNamespace(layout=LAYOUT)
        self.verified_garden_frame = None
        self.seedbar = False
        self.basket = False

    def seedbar_visible(self, image, normalized_frame=None):
        return bool(self.seedbar)

    def basket_position(self, image, normalized_frame=None):
        return BASKET_POINT if self.basket else None


class _FakeRunner:
    """Gate 21C 蓝图引擎假 runner：按台账回执驱动精准收种、漂移与批量统计。"""

    def __init__(self, tmp_path: Path, uid: int, *, crop_code: str = "C01",
                 crop_name: str = "黄色向日葵", minutes: int = 1,
                 responses=None, plot_crop_plan=None):
        self.data = Path(tmp_path)
        self.owner_user_id = uid
        self.crop_code = crop_code
        self.crop_name = crop_name
        self.minutes = minutes
        self.plot_crop_plan = dict(plot_crop_plan or {})
        self.logs: list[str] = []
        self.log = self.logs.append
        self.phase = "idle"
        self.stop = threading.Event()
        self.retry_soon = False
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self._blueprint_remaining_seconds = None
        self._last_probe_remaining = None
        self.last_image = Image.new("RGB", (852, 1920), (20, 40, 20))
        self.vision = _FakeVision()
        self.device = SimpleNamespace(device="dev-21c", verified_fingerprint="fp-21c")
        self.clock_ref = {"t": NOW}
        self.clicks: list[tuple[int, int]] = []
        self.click_cells: list[tuple[int, int] | None] = []
        self.batches: list[dict] = []
        self.waits: list[float] = []
        self.screenshots = 0
        self.cleaned = 0
        self.responses = deque(responses or [])
        self.harvest_sent = 0
        self.sow_sent = 0
        self.seed_pos = SEED_POS
        self.harvest_point = BASKET_POINT
        self.select_crop_calls: list[str] = []
        self.crop_position_calls = 0
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}
        self.orders = None

    def live_setting(self, key, default=None):
        return self.settings.get(key, default)

    def _cloud_model_endpoint(self):
        return None

    def daily_grid_identity(self):
        return {"fingerprint": self.device.verified_fingerprint}

    @staticmethod
    def _cell_of(point):
        point = (int(point[0]), int(point[1]))
        for row in range(6):
            for col in range(4):
                if all(abs(a - b) <= 3 for a, b in zip(LAYOUT.point(row, col), point, strict=True)):
                    return (row, col)
        return None

    def _next_image(self):
        self.screenshots += 1
        self.last_image = Image.new(
            "RGB", (852, 1920), (20, 40, (20 + self.screenshots) % 200))
        return self.last_image

    def transition_screenshot(self, *args, **kwargs):
        return self._next_image()

    def screenshot(self, *args, **kwargs):
        return self._next_image()

    def wait(self, seconds):
        self.waits.append(seconds)

    def click(self, point, reference=None):
        point = (int(point[0]), int(point[1]))
        self.clicks.append(point)
        self.click_cells.append(self._cell_of(point))
        if self.phase == "sow":
            self.vision.seedbar = True

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        count = int(count)
        self.batches.append({"point": tuple(point), "count": count,
                             "harvest": harvest, "chunk": chunk_size})
        if harvest:
            self.harvest_sent += count
            self.vision.basket = False
        else:
            self.sow_sent += count
            self.vision.seedbar = False
        self._next_image()
        return count

    def read_plot_response(self, *, max_frames=3):
        if not self.responses:
            raise AssertionError("意外的 read_plot_response 调用：测试应显式提供回执")
        state, remaining = self.responses.popleft()
        basket = None
        if state == "empty":
            self.vision.seedbar = True
        elif state == "mature":
            self.vision.basket = True
            basket = self.harvest_point
        self._last_probe_remaining = remaining
        return state, self._next_image(), basket

    def safe_batch_harvest_point(self, image, basket):
        return self.harvest_point

    def confirm_seed(self, image):
        return None

    def crop_position(self, image):
        self.crop_position_calls += 1
        return self.seed_pos, image

    def select_plot_crop(self, crop_code, image):
        self.select_crop_calls.append(crop_code)
        return self.seed_pos, image

    def _supplement_panel_cleanup(self, frame=None, label=""):
        self.cleaned += 1
        self.vision.seedbar = False
        self.vision.basket = False
        return True

    def dismiss_garden_overlay(self, **kwargs):
        self.cleaned += 1
        self.vision.seedbar = False
        self.vision.basket = False
        return self.last_image


def _run_engine(runner: _FakeRunner):
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    result = engine.run_cycle(runner.last_image)
    return engine, result


def _seed_complete(uid: int, *, default_crop: str = "C05", mature_at: int = NOW + 1800):
    digital_twin.ensure_plots(uid)
    for plot_no in range(1, 21):
        _set_plot(uid, plot_no, "growing", default_crop, mature_at=mature_at)


def _rows_by_no(uid: int) -> dict[int, dict]:
    rows = db.q("SELECT * FROM plot_twin_state WHERE user_id = ? ORDER BY plot_no", (uid,))
    return {int(row["plot_no"]): row for row in rows}


# ================================================================ 1) 纯调度算法
def _twin(no: int, state: str, *, crop: str = "", mature=None, grow: int = 0,
          unlocked: bool = True) -> ts.PlotTwin:
    row, col = plot_numbering.plot_no_to_rc(no)
    return ts.PlotTwin(
        plot_no=no, row=row, col=col, is_unlocked=unlocked, state=state,
        crop_code=crop, grow_minutes=grow, planted_at=None, mature_at=mature,
        data_source="server_planted")


def test_twin_scheduler_due_empty_unknown_and_crop_groups():
    plots = [
        _twin(1, "growing", crop="C05", mature=NOW + 1800, grow=30),
        _twin(2, "mature", crop="C02", grow=3),
        _twin(3, "growing", crop="C01", mature=NOW - 1, grow=1),
        _twin(4, "empty"),
        _twin(5, "empty"),
        _twin(6, "unknown"),
        _twin(21, "locked", unlocked=False),
    ]
    plan = ts.plan_plot_actions(
        plots, NOW, merge_window_sec=120,
        plot_crop_plan={5: "C02"}, default_crop_code="C01")
    assert plan.action == "harvest"
    assert plan.due_plots == (2, 3)
    assert plan.empty_plots == (4, 5)
    assert plan.unknown_plots == (6,)
    assert plan.locked_plots == (21,)
    assert plan.growing_plots == (1,)
    assert plan.sow_groups == (
        ts.SowGroup(crop_code="C01", plot_nos=(4,)),
        ts.SowGroup(crop_code="C02", plot_nos=(5,)),
    )
    assert plan.next_wakeup_at == int(NOW) and plan.wakeup_reason == "harvest_now"
    assert ts.complete_for_dispatch(plots) is False
    complete = [_twin(no, "empty") for no in range(1, 21)] + [
        _twin(21, "locked", unlocked=False)]
    assert ts.complete_for_dispatch(complete) is True


def test_twin_scheduler_sleep_fast_path_and_merge_window():
    plots = [
        _twin(1, "growing", crop="C05", mature=NOW + 1800, grow=30),
        _twin(2, "growing", crop="C02", mature=NOW + 600, grow=3),
        _twin(3, "growing", crop="C01", mature=NOW + 640, grow=1),
        _twin(21, "locked", unlocked=False),
    ]
    merged = ts.plan_plot_actions(plots, NOW, merge_window_sec=120)
    assert merged.action == "sleep"
    assert merged.due_plots == () and merged.empty_plots == () and merged.unknown_plots == ()
    # 2 号 600s、3 号 640s 相差 40s <= 120s → 合并对齐到 640 + 5
    assert merged.next_wakeup_at == int(NOW + 640 + 5)
    assert merged.wakeup_reason == "growing_maturity"
    strict = ts.plan_plot_actions(plots, NOW, merge_window_sec=0)
    assert strict.next_wakeup_at == int(NOW + 600 + 5), "窗口 0 必须严格按最早单格触发"
    assert strict.wakeup_reason == "growing_maturity"


def test_unified_wakeup_takes_earliest_of_plot_and_order_twins():
    wake, reason = ts.unified_wakeup_at(NOW + 1800, NOW + 300, now=NOW)
    assert (wake, reason) == (int(NOW + 300), "order")
    wake, reason = ts.unified_wakeup_at(NOW + 120, NOW + 300, now=NOW)
    assert (wake, reason) == (int(NOW + 120), "plot")
    wake, reason = ts.unified_wakeup_at(NOW + 300, NOW + 300, now=NOW)
    assert (wake, reason) == (int(NOW + 300), "plot")
    assert ts.unified_wakeup_at(None, None, now=NOW) == (None, "none")
    assert ts.unified_wakeup_at(NOW + 100, None, now=NOW) == (int(NOW + 100), "plot")


# ================================================================ 2) 异构混种全流程
def test_heterogeneous_three_crop_mix_sows_and_harvests_per_plot(env, tmp_path):
    uid = _insert_user("g21c-mix@example.com")
    _seed_complete(uid)
    # t0：1 号地 C05(30m)、2 号地 C02(3m)、3 号地 C01(1m)，4~20 号地 C05(30m) 背景
    _set_plot(uid, 1, "growing", "C05", mature_at=int(NOW + 1800), planted_at=int(NOW))
    _set_plot(uid, 2, "growing", "C02", mature_at=int(NOW + 180), planted_at=int(NOW))
    _set_plot(uid, 3, "growing", "C01", mature_at=int(NOW + 60), planted_at=int(NOW))
    before_qty = {row["crop_code"]: int(row["harvested_qty"])
                  for row in db.q("SELECT crop_code, harvested_qty FROM crop_catalog")}

    # t=1m：仅 3 号地到期 → 仅收 3 号地，补种 C04(15m)，1/2 号地台账原样不动
    runner1 = _FakeRunner(tmp_path, uid, crop_code="C01", crop_name="黄色向日葵",
                          minutes=1, responses=[("mature", None)],
                          plot_crop_plan={3: "C04"})
    runner1.clock_ref["t"] = NOW + 60
    engine1, (harvested1, planted1) = _run_engine(runner1)
    assert (harvested1, planted1) == (1, 1), runner1.logs
    assert runner1.select_crop_calls == ["C04"]
    assert len([b for b in runner1.batches if b["harvest"]]) == 1
    assert runner1.batches[0]["count"] == 1
    rows = _rows_by_no(uid)
    assert rows[3]["state"] == "growing" and rows[3]["crop_code"] == "C04"
    assert rows[3]["mature_at"] == int(NOW + 60 + 15 * 60)
    assert rows[3]["data_source"] == "server_planted"
    assert rows[2]["state"] == "growing" and rows[2]["crop_code"] == "C02"
    assert rows[2]["mature_at"] == int(NOW + 180)
    assert rows[1]["state"] == "growing" and rows[1]["crop_code"] == "C05"
    assert rows[1]["mature_at"] == int(NOW + 1800)
    qty = {row["crop_code"]: int(row["harvested_qty"])
           for row in db.q("SELECT crop_code, harvested_qty FROM crop_catalog")}
    assert qty["C01"] == before_qty["C01"] + 1
    assert qty["C02"] == before_qty["C02"]
    assert qty["C04"] == before_qty["C04"]
    assert qty["C05"] == before_qty["C05"]

    # t=3m：1 号地仍 30m、3 号地 C04 15m 未熟；仅 2 号地到期 → 仅收 2 号地并补种默认 C01(1m)
    runner2 = _FakeRunner(tmp_path, uid, crop_code="C01", crop_name="黄色向日葵",
                          minutes=1, responses=[("mature", None)],
                          plot_crop_plan={3: "C04"})
    runner2.clock_ref["t"] = NOW + 180
    engine2, (harvested2, planted2) = _run_engine(runner2)
    assert (harvested2, planted2) == (1, 1), runner2.logs
    assert runner2.select_crop_calls == ["C01"]
    rows = _rows_by_no(uid)
    assert rows[2]["crop_code"] == "C01"
    assert rows[2]["state"] == "growing"
    assert rows[2]["mature_at"] == int(NOW + 180 + 60)
    assert rows[3]["crop_code"] == "C04"
    assert rows[3]["mature_at"] == int(NOW + 60 + 15 * 60)
    assert rows[1]["mature_at"] == int(NOW + 1800)
    assert rows[1]["crop_code"] == "C05"
    qty = {row["crop_code"]: int(row["harvested_qty"])
           for row in db.q("SELECT crop_code, harvested_qty FROM crop_catalog")}
    assert qty["C01"] == before_qty["C01"] + 1
    assert qty["C02"] == before_qty["C02"] + 1
    assert qty["C04"] == before_qty["C04"]
    assert qty["C05"] == before_qty["C05"]
    assert any("精准收获" in line for line in runner1.logs + runner2.logs)
    assert any("精准补种" in line for line in runner1.logs + runner2.logs)
    # 1、2、3 号以外背景格全程未受影响
    for plot_no in range(4, 21):
        assert rows[plot_no]["crop_code"] == "C05"
        assert rows[plot_no]["mature_at"] == int(NOW + 1800)


def test_twin_engine_merge_window_sleep_sets_single_merged_wakeup(env, tmp_path):
    uid = _insert_user("g21c-merge@example.com")
    _seed_complete(uid)
    _set_plot(uid, 2, "growing", "C02", mature_at=int(NOW + 600), planted_at=int(NOW))
    _set_plot(uid, 3, "growing", "C01", mature_at=int(NOW + 640), planted_at=int(NOW))
    runner = _FakeRunner(tmp_path, uid, crop_code="C01")
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0)
    assert runner.clicks == [] and runner.batches == []
    assert runner.observed_maturity_at == NOW + 645
    assert any("台账驱动调度" in line and "动作 sleep" in line for line in runner.logs)
    assert any("下一轮唤醒" in line for line in runner.logs)


# ================================================================ 3) 全盘 20 格齐熟快路径
def test_full_disk_twenty_mature_single_batch_fast_path(env, tmp_path):
    uid = _insert_user("g21c-full@example.com")
    digital_twin.ensure_plots(uid)
    for plot_no in range(1, 21):
        _set_plot(uid, plot_no, "mature", "C01", mature_at=int(NOW), planted_at=int(NOW - 60))
    before_qty = int(db.q1("SELECT harvested_qty FROM crop_catalog WHERE crop_code='C01'")["harvested_qty"])
    runner = _FakeRunner(tmp_path, uid, crop_code="C01", crop_name="黄色向日葵",
                         minutes=1, responses=[("mature", None)])
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (20, 20), runner.logs
    harvest_batches = [b for b in runner.batches if b["harvest"]]
    sow_batches = [b for b in runner.batches if not b["harvest"]]
    assert len(harvest_batches) == 1 and harvest_batches[0]["count"] == 20
    assert harvest_batches[0]["chunk"] == 20
    assert len(sow_batches) == 1 and sow_batches[0]["count"] == 20
    assert sow_batches[0]["chunk"] == 20
    rows = _rows_by_no(uid)
    assert all(rows[no]["state"] == "growing" and rows[no]["crop_code"] == "C01"
               for no in range(1, 21))
    assert all(rows[no]["mature_at"] == int(NOW + 60) for no in range(1, 21))
    assert all(rows[no]["state"] == "locked" for no in range(21, 25))
    after_qty = int(db.q1("SELECT harvested_qty FROM crop_catalog WHERE crop_code='C01'")["harvested_qty"])
    assert after_qty == before_qty + 20
    assert runner.observed_maturity_at == NOW + 65  # 单格簇合并 = 最早成熟 +5


# ================================================================ 4) 漂移自愈
def test_drift_countdown_fixes_only_clicked_plot(env, tmp_path):
    uid = _insert_user("g21c-drift-countdown@example.com")
    _seed_complete(uid)
    _set_plot(uid, 2, "mature", "C02", mature_at=int(NOW), planted_at=int(NOW - 180))
    before = _rows_by_no(uid)
    runner = _FakeRunner(tmp_path, uid, crop_code="C01",
                         responses=[("growing", 600)])
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0)
    assert engine.harvested == 0
    later = _rows_by_no(uid)
    assert later[2]["state"] == "growing"
    assert later[2]["crop_code"] == "C02"
    assert later[2]["mature_at"] == int(NOW + 600)
    assert later[2]["data_source"] == "ocr_synced"
    for plot_no in range(1, 25):
        if plot_no == 2:
            continue
        assert later[plot_no] == before[plot_no], f"第 {plot_no} 号地块不应被漂移修正污染"
    assert runner.batches == [], "误判成熟时不得发送批量收获点击"
    assert any("漂移自愈" in line and "第 2 号地块" in line for line in runner.logs)


def test_drift_seedbar_on_due_plot_marks_empty_and_replants(env, tmp_path):
    uid = _insert_user("g21c-drift-seedbar@example.com")
    _seed_complete(uid)
    _set_plot(uid, 2, "mature", "C02", mature_at=int(NOW), planted_at=int(NOW - 180))
    runner = _FakeRunner(tmp_path, uid, crop_code="C01", minutes=1,
                         responses=[("empty", None)])
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 1), runner.logs
    rows = _rows_by_no(uid)
    assert rows[2]["state"] == "growing" and rows[2]["crop_code"] == "C01"
    assert rows[2]["mature_at"] == int(NOW + 60)
    # 点击到期格弹出作物栏后复用该面板直接补种，不再重复点第 2 格开栏
    assert runner.clicks == [LAYOUT.point(0, 1)]
    assert len([b for b in runner.batches if not b["harvest"]]) == 1
    assert any("实际为空地（作物栏已打开）" in line for line in runner.logs)


# ================================================================ 5) 双孪生统一唤醒
def test_dual_twin_unified_wake_prefers_earlier_order(env, tmp_path):
    uid = _insert_user("g21c-unified@example.com")
    _seed_complete(uid)
    _set_plot(uid, 2, "growing", "C05", mature_at=int(NOW + 1800), planted_at=int(NOW))
    runner = _FakeRunner(tmp_path, uid, crop_code="C01")
    runner.clock_ref["t"] = NOW
    runner.orders = SimpleNamespace(_twin_wake_wall=NOW + 300)
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0)
    assert runner.observed_maturity_at == NOW + 300, "订单 5 分钟应早于地块 30 分钟"
    assert any("统一取最早：订单孪生" in line for line in runner.logs)


# ================================================================ 6) API 与 Web 契约
def test_twin_plots_board_and_api_isolation(env, client):
    fixed_now = 1_800_000_000
    uid1 = _insert_user("g21c-api1@example.com")
    uid2 = _insert_user("g21c-api2@example.com")
    digital_twin.ensure_plots(uid1)
    digital_twin.ensure_plots(uid2)
    for no in range(1, 21):
        _set_plot(uid1, no, "growing", "C05", mature_at=fixed_now + 1800,
                  planted_at=fixed_now - 60)
    _set_plot(uid1, 1, "growing", "C05", mature_at=fixed_now + 1800, planted_at=fixed_now - 60)
    _set_plot(uid1, 2, "mature", "C01", mature_at=fixed_now, planted_at=fixed_now - 60)
    _set_plot(uid1, 3, "empty")
    board = digital_twin.plot_board(uid1, now=fixed_now)
    assert board["user_id"] == uid1 and board["total"] == 24
    assert board["summary"] == {
        "unlocked_total": 20, "locked": 4, "growing": 18,
        "mature": 1, "empty": 1, "unknown": 0,
    }
    by_no = {plot["plot_no"]: plot for plot in board["plots"]}
    assert [plot["plot_no"] for plot in board["plots"]] == list(range(1, 25))
    assert by_no[2]["state"] == "mature" and by_no[2]["is_due"] is True
    assert by_no[2]["remaining_seconds"] == 0 and by_no[2]["status_label"] == "可收获"
    assert by_no[1]["state"] == "growing" and by_no[1]["remaining_seconds"] == 1800
    assert by_no[1]["crop_code"] == "C05" and by_no[1]["crop_name"] == "粉色筑梦花"
    assert by_no[1]["grow_minutes"] == 30 and by_no[1]["is_due"] is False
    assert by_no[3]["state"] == "empty" and by_no[3]["display_state"] == "empty"
    assert by_no[22]["is_unlocked"] is False and by_no[22]["display_state"] == "locked"
    assert board["action"] == "harvest" and board["due_plots"] == [2]
    assert board["next_wake_at"] == fixed_now
    assert board["merge_window_seconds"] == 120
    assert all(field in by_no[1] for field in (
        "plot_no", "state", "crop_code", "crop_name", "grow_minutes", "planted_at",
        "mature_at", "remaining_seconds", "is_unlocked", "data_source", "is_due"))

    # 真实时钟 API：用户隔离与字段完整
    base = int(time.time())
    for no in range(1, 21):
        _set_plot(uid1, no, "growing", "C05", mature_at=base + 1800, planted_at=base)
    _set_plot(uid1, 3, "empty")
    login1 = _client_as(client.app, uid1)
    resp = login1.get("/api/v1/twin/plots")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True and payload["user_id"] == uid1
    assert payload["total"] == 24 and len(payload["plots"]) == 24
    assert payload["summary"]["unlocked_total"] == 20
    assert payload["summary"]["empty"] == 1 and payload["summary"]["growing"] == 19
    assert payload["server_now"] > 0 and payload["next_wake_at"] is not None
    p3 = next(plot for plot in payload["plots"] if plot["plot_no"] == 3)
    assert p3["state"] == "empty" and p3["is_unlocked"] is True
    assert payload["numbering"]["plot_count"] == 24

    login2 = _client_as(client.app, uid2)
    payload2 = login2.get("/api/v1/twin/plots").json()
    assert payload2["user_id"] == uid2
    assert all(plot["state"] == "unknown" and plot["is_unlocked"] for plot in payload2["plots"][:20])
    assert all(plot["state"] == "locked" and not plot["is_unlocked"]
               for plot in payload2["plots"][20:])
    assert payload2["summary"] == {
        "unlocked_total": 20, "locked": 4, "growing": 0,
        "mature": 0, "empty": 0, "unknown": 20,
    }
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/twin/plots").status_code == 401


def test_plot_twin_web_panel_dual_theme_contract(env, client):
    uid = _insert_user("g21c-ui@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    for marker in ('id="plotTwinCard"', 'id="plotTwinTitle"', 'id="plotTwinBadge"',
                   'id="plotTwinGrid"', "24 格花园数字孪生"):
        assert marker in html, f"自动种植页缺少地块孪生面板标记 {marker}"
    # Gate 21I：副标题统计行与底部脚注已移除；第二层布局为「24 格数字孪生 + 花园订单」并排
    assert 'id="plotTwinSummary"' not in html and "plot-twin-note" not in html
    assert html.index('id="plotTwinCard"') < html.index('id="orderTwinCard"'), \
        "第二层左侧为 24 格数字孪生面板，右侧为花园订单卡片"
    js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    for token in ("/api/v1/twin/plots", "plotTwinGrid", "renderPlotTwin",
                  "plotTwinView", "pollPlotTwin", "未解锁", "可收获", "空地"):
        assert token in js, f"farm.js 缺少地块孪生逻辑 {token}"
    for forbidden in ("window.prompt", "window.confirm", "window.alert",
                      "prompt(", "confirm(", "alert("):
        assert forbidden not in js, f"farm.js 不得使用原生弹窗：{forbidden}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21C · 24 格花园数字孪生面板"):]
    for token in (".plot-twin-grid", ".plot-tile", ".plot-tile.state-growing",
                  ".plot-tile.state-ready", ".plot-tile.state-locked",
                  "direction: rtl", "var(--ok-soft)", "var(--accent-soft)",
                  "var(--surface-sunken)", "var(--label-tertiary)"):
        assert token in section, f"app.css 缺少地块孪生样式 {token}"
    assert "#" not in section, "Gate 21C 样式段不得出现硬编码 hex"
    assert "rgb(" not in section and "rgba(" not in section
