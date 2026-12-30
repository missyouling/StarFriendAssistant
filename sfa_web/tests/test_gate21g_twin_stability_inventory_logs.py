"""Gate 21G：数字孪生引擎稳定性急救 + 作物库存保底与策略校准 + 日志条数上限可配置。

覆盖：
  1. 漂移自愈命中空地（作物栏已开）批量补种至收起并统一写回 mature_at；
  2. 播种安全补尾真正循环试探（上限 unlocked_count），轮末强制收起残留作物栏；
  3. 连续 2 轮漂移把其余过期 mature 降级 unknown；经典引擎兜底同步台账；
  4. DB v22→v23 幂等迁移（stock_qty / reserve_min_qty / low_stock_action）；
  5. 已满阶作物不参与极速升阶 / 昼夜冲级 / 系统推荐升阶；
  6. 低库存 plant_first 优先补种（含已满阶保底）、friend_harvest_first / none 不打断冲级并输出 low_stock_targets；
  7. 昼夜平衡方案白天/夜间阶数缺口与校准值 100% 一致；
  8. 日志条数上限可配置（默认 500 / 1000 时真实返回 >500 条 / 100~5000 校验 / 三处同步）；
  9. Web 契约：4 段策略 Tab（无单作物循环）、进度校准行（select / 已满阶 / 库存 / 保底 / 处理方式）、日志页上限设置。
"""
from __future__ import annotations

import sqlite3
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, log_ring, security, user_settings
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.farm_core.farm import FarmRunner
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import digital_twin, planting_policy

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
NOW = 1_800_000_000.0
SH = ps.SHANGHAI_TZ
LAYOUT = BoardLayout(515.0, 1050.0, 90.0, 42.0, manual=True)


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
              *, planted_at: int | None = None,
              mature_at: int | None = None) -> None:
    fields: dict[str, Any] = {"state": state, "crop_code": crop_code,
                              "data_source": "server_planted"}
    if planted_at is not None:
        fields["planted_at"] = planted_at
    if mature_at is not None:
        fields["mature_at"] = mature_at
    digital_twin.update_plot(uid, plot_no, fields)


def _rows_by_no(uid: int) -> dict[int, dict[str, Any]]:
    rows = db.q("SELECT * FROM plot_twin_state WHERE user_id = ? ORDER BY plot_no", (uid,))
    return {int(row["plot_no"]): row for row in rows}


def _crop(code: str, name: str, minutes: int, *, unlocked: bool = True,
          tiers=None, current_tier: int = 1, harvested: int = 0,
          stock: int = 0, reserve: int = 0) -> dict[str, Any]:
    return {
        "crop_code": code, "name": name, "grow_minutes": minutes,
        "planet": "地球", "is_unlocked": unlocked, "current_tier": current_tier,
        "harvested_qty": harvested, "stock_qty": stock, "reserve_min_qty": reserve,
        "stage_tiers": tiers if tiers is not None else [
            {"tier": 1, "need_qty": 10, "exp": 5}, {"tier": 2, "need_qty": 30, "exp": 8}],
    }


def _plot(no: int, state: str = "empty", *, unlocked: bool = True,
          crop_code: str = "") -> dict[str, Any]:
    return {"plot_no": no, "is_unlocked": unlocked, "state": state,
            "crop_code": crop_code}


# ================================================================ 0) 引擎假 runner
class _Vision:
    def __init__(self) -> None:
        self.seedbar = False
        self.basket = False
        self.calibrated_board = SimpleNamespace(layout=LAYOUT)
        self.verified_garden_frame = None

    def seedbar_visible(self, image, normalized_frame=None) -> bool:
        return bool(self.seedbar)

    def basket_position(self, image, normalized_frame=None):
        return (450, 1700) if self.basket else None

    def overlay_scores(self, image):
        return (0.9 if self.basket else 0.0, 0.9 if self.seedbar else 0.0)


class _TwinRunner:
    """Gate 21G 引擎假 runner：可控作物栏关闭节奏（close_after 次点击后自动收起）。"""

    def __init__(self, tmp_path: Path, uid: int, *, crop_code: str = "C05",
                 crop_name: str = "粉色筑梦花", minutes: int = 30,
                 responses=None, close_after: int = 0,
                 dismiss_closes: bool = True) -> None:
        self.data = Path(tmp_path)
        self.owner_user_id = uid
        self.crop_code = crop_code
        self.crop_name = crop_name
        self.minutes = minutes
        self.plot_crop_plan: dict[int, str] = {}
        self.logs: list[str] = []
        self.log = self.logs.append
        self.phase = "idle"
        self.stop = threading.Event()
        self.retry_soon = False
        self.observed_maturity_at = None
        self._blueprint_remaining_seconds = None
        self._last_probe_remaining = None
        self.last_image = Image.new("RGB", (852, 1920), (20, 40, 20))
        self.vision = _Vision()
        self.device = SimpleNamespace(device="dev-21g", verified_fingerprint="fp-21g")
        self.clock_ref = {"t": NOW}
        self.clicks: list[tuple[int, int]] = []
        self.click_cells: list[tuple[int, int] | None] = []
        self.batches: list[dict[str, Any]] = []
        self.waits: list[float] = []
        self.screenshots = 0
        self.cleaned = 0
        self.responses = deque(responses or [])
        self.harvest_sent = 0
        self.sow_sent = 0
        self.seed_pos = (430, 1700)
        self.harvest_point = (450, 1700)
        self.select_crop_calls: list[str] = []
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}
        self.orders = None
        self.close_after = int(close_after or 0)
        self.dismiss_closes = bool(dismiss_closes)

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

    def click_batch(self, point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        count = int(count)
        self.batches.append({"point": tuple(point), "count": count,
                             "harvest": harvest, "chunk": chunk_size})
        if harvest:
            self.harvest_sent += count
            self.vision.basket = False
        else:
            self.sow_sent += count
            if self.close_after > 0:
                self.vision.seedbar = self.sow_sent < self.close_after
            else:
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
        return self.seed_pos, image

    def select_plot_crop(self, crop_code, image):
        self.select_crop_calls.append(crop_code)
        return self.seed_pos, image

    def foreground_bundles(self):
        return {"com.atomicservice.6917586830203553346"}

    def dismiss_overlay_no_grid(self, image=None, *, max_tries=2):
        self.cleaned += 1
        if self.dismiss_closes:
            self.vision.seedbar = False
            self.vision.basket = False
            return True
        return False


def _run_engine(runner: _TwinRunner):
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    result = engine.run_cycle(runner.last_image)
    return engine, result


def _seed_growing(uid: int, nos, crop_code: str = "C05") -> None:
    digital_twin.ensure_plots(uid)
    for no in nos:
        _set_plot(uid, no, "growing", crop_code,
                  planted_at=int(NOW - 60), mature_at=int(NOW + 1800))


# ================================================================ 1) 任务一：引擎稳定性
def test_gate21g_drift_seedbar_batch_replants_batch_with_unified_maturity(env, tmp_path):
    uid = _insert_user("g21g-drift-batch@example.com")
    _seed_growing(uid, range(1, 14))
    for no in range(14, 21):
        _set_plot(uid, no, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    grow = int(digital_twin.crop_grow_minutes("C05") or 0)
    assert grow >= 1
    before = _rows_by_no(uid)
    runner = _TwinRunner(tmp_path, uid, crop_code="C05", crop_name="粉色筑梦花",
                         responses=[("empty", None), ("growing", grow * 60)], close_after=7)
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 7), runner.logs
    # 一次批量连播 7 下后作物栏自动收起，不再拆成 7 轮单格
    sow_batches = [b["count"] for b in runner.batches if not b["harvest"]]
    assert sow_batches == [7], runner.batches
    # Gate 23A-fix：漂移补种收起作物栏后抽查尾格 20 号一次点击，回执周期一致才写回台账
    assert runner.click_cells == [(3, 1), (4, 3)], runner.click_cells
    rows = _rows_by_no(uid)
    expected_mature = int(round(NOW)) + grow * 60
    for no in range(14, 21):
        assert rows[no]["state"] == "growing" and rows[no]["crop_code"] == "C05", no
        assert rows[no]["mature_at"] == expected_mature, (no, rows[no]["mature_at"])
    for no in range(1, 14):
        assert rows[no] == before[no], f"第 {no} 号地块不应被漂移补种污染"
    assert any("漂移自愈批量补种：连续补种 7 下，实际落种 7 格" in line
               for line in runner.logs), runner.logs
    assert any("作物栏已自动收起" in line for line in runner.logs), runner.logs
    assert any("抽查第 20 号地块" in line and "确认整盘已同步落种并写入台账" in line
               for line in runner.logs), runner.logs


def test_gate21g_sow_safe_tail_really_probes_and_caps_at_unlocked_count(env, tmp_path):
    uid = _insert_user("g21g-safe-tail@example.com")
    digital_twin.ensure_plots(uid)
    for no in range(1, 6):
        _set_plot(uid, no, "empty")
    _seed_growing(uid, range(6, 21))
    grow = int(digital_twin.crop_grow_minutes("C05") or 0)
    # 预估 5 格，实际第 7 下才自动收起（安全补尾必须真的 1+1 试探）
    runner = _TwinRunner(tmp_path, uid, crop_code="C05", crop_name="粉色筑梦花",
                         responses=[("empty", None)], close_after=7)
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert harvested == 0 and planted == 7, runner.logs
    batches = [b["count"] for b in runner.batches if not b["harvest"]]
    assert batches == [5, 1, 1], batches
    assert runner.sow_sent == 7 and engine.planted == 7
    assert any("播种安全补尾" in line and "上限 20 下" in line for line in runner.logs), runner.logs
    rows = _rows_by_no(uid)
    expected_mature = int(round(NOW)) + grow * 60
    for no in range(1, 6):
        assert rows[no]["state"] == "growing" and rows[no]["mature_at"] == expected_mature
    for no in range(6, 21):
        assert rows[no]["state"] == "growing" and rows[no]["mature_at"] == int(NOW + 1800)


def test_gate21g_cycle_end_force_closes_residual_seedbar(env, tmp_path):
    uid = _insert_user("g21g-force-close@example.com")
    _seed_growing(uid, range(1, 14))
    for no in range(14, 21):
        _set_plot(uid, no, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    # 作物栏永远不自动收起：安全补尾必须封顶 unlocked_count(20) 下，轮末强制返回键收起
    runner = _TwinRunner(tmp_path, uid, crop_code="C05", crop_name="粉色筑梦花",
                         responses=[("empty", None)], close_after=999,
                         dismiss_closes=True)
    runner.clock_ref["t"] = NOW
    engine, (_harvested, planted) = _run_engine(runner)
    sow_batches = [b["count"] for b in runner.batches if not b["harvest"]]
    assert sow_batches[0] == 7 and set(sow_batches[1:]) == {1}, sow_batches
    assert len(sow_batches) == 14 and sum(sow_batches) == 20, sow_batches
    assert runner.sow_sent == 20
    assert any("轮末检测到作物栏仍打开" in line for line in runner.logs), runner.logs
    assert any("轮末作物栏已收起" in line for line in runner.logs), runner.logs
    assert runner.vision.seedbar is False and runner.cleaned >= 1
    # 已写回 7 个候选格同一成熟时刻
    grow = int(digital_twin.crop_grow_minutes("C05") or 0)
    rows = _rows_by_no(uid)
    for no in range(14, 21):
        assert rows[no]["state"] == "growing" and rows[no]["mature_at"] == int(round(NOW)) + grow * 60


def test_gate21g_consecutive_drift_downgrades_stale_mature_to_unknown(env, tmp_path):
    """Gate 21N 后 >=3 到期格同轮走首中尾探针 + 全盘核对；此处直接驱动连续漂移计数，
    验证连续 2 轮漂移仍会把其余未核验的过期 mature 格统一降级为 unknown。"""
    uid = _insert_user("g21g-drift-streak@example.com")
    _seed_growing(uid, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 17, 18, 19, 20])
    for no in (14, 15, 16):
        _set_plot(uid, no, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    runner = _TwinRunner(tmp_path, uid, crop_code="C05", crop_name="粉色筑梦花")
    runner.clock_ref["t"] = NOW
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    engine._twin_uid = uid
    rows = digital_twin.plot_twins(uid)
    blueprint = engine._blueprint_from_twin(
        rows, be.resolve_layout(runner, runner.last_image), NOW)
    streak1 = engine._note_twin_drift(True, anchor_no=14, rows=rows,
                                      blueprint=blueprint, now=NOW)
    assert streak1 == 1
    assert getattr(runner, "_twin_drift_streak", 0) == 1
    rows1 = _rows_by_no(uid)
    assert rows1[14]["state"] == "mature" and rows1[15]["state"] == "mature"
    assert rows1[16]["state"] == "mature"
    # 第 1 轮已把 14 号修正为 growing；第 2 轮仍失配 → 其余未核验 16 号降级 unknown
    _set_plot(uid, 14, "growing", "C05", planted_at=int(NOW - 60), mature_at=int(NOW + 600))
    rows = digital_twin.plot_twins(uid)
    blueprint = engine._blueprint_from_twin(
        rows, be.resolve_layout(runner, runner.last_image), NOW)
    streak2 = engine._note_twin_drift(True, anchor_no=15, rows=rows,
                                      blueprint=blueprint, now=NOW)
    assert streak2 == 2
    rows2 = _rows_by_no(uid)
    assert rows2[14]["state"] == "growing" and rows2[14]["mature_at"] == int(NOW + 600)
    assert rows2[15]["state"] == "mature"
    assert rows2[16]["state"] == "unknown", "连续 2 轮漂移后其余过期 mature 必须降级 unknown"
    assert rows2[16]["mature_at"] is None and rows2[16]["planted_at"] is None
    assert getattr(runner, "_twin_drift_streak", 0) == 2
    assert any("连续 2 轮漂移" in line and "16" in line for line in runner.logs), runner.logs
    assert any("统一降级为 unknown" in line for line in runner.logs), runner.logs


def test_gate21g_legacy_fallback_syncs_twin_ledger(env):
    uid = _insert_user("g21g-legacy-sync@example.com")
    _seed_growing(uid, range(1, 21))
    _set_plot(uid, 3, "mature", "C05", planted_at=int(NOW - 1000), mature_at=int(NOW))
    now_ts = int(NOW + 50)
    # 经典引擎兜底完成收种 + 可信未来成熟时刻 → 全部已解锁格统一 growing 同一时刻
    fake = SimpleNamespace(owner_user_id=uid, observed_maturity_at=NOW + 1800,
                           _engine_mode_override="legacy", logs=[], log=None)
    fake.log = fake.logs.append
    FarmRunner._sync_twin_after_legacy_cycle(fake, 2, 3)
    rows = _rows_by_no(uid)
    for no in range(1, 21):
        assert rows[no]["state"] == "growing", no
        assert rows[no]["mature_at"] == int(round(NOW + 1800)), no
    assert rows[21]["is_unlocked"] == 0
    assert any("经典引擎兜底完成收种" in line and "growing" in line for line in fake.logs)
    # 无 observed_maturity_at → 全部置 unknown，清除过期 mature 时间戳
    _set_plot(uid, 4, "mature", "C05", planted_at=int(NOW - 1000), mature_at=int(NOW))
    fake.observed_maturity_at = None
    FarmRunner._sync_twin_after_legacy_cycle(fake, 1, 0)
    rows2 = _rows_by_no(uid)
    for no in range(1, 21):
        assert rows2[no]["state"] == "unknown", no
        assert rows2[no]["mature_at"] is None and rows2[no]["planted_at"] is None
    assert any("unknown" in line for line in fake.logs)
    _ = now_ts
    source = (WEB / "farm_core" / "farm.py").read_text(encoding="utf-8")
    assert "self._sync_twin_after_legacy_cycle(harvested, planted)" in source
    assert "not getattr(self, '_last_cycle_was_blueprint', False)" in source


# ================================================================ 2) 任务二：DB v23 + 库存/保底
def test_gate21g_v22_to_v23_migration_idempotent(env):
    uid = _insert_user("g21g-migrate@example.com")
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("ALTER TABLE crop_catalog DROP COLUMN stock_qty")
    raw.execute("ALTER TABLE crop_catalog DROP COLUMN reserve_min_qty")
    raw.execute("ALTER TABLE user_planting_policy DROP COLUMN low_stock_action")
    raw.execute("PRAGMA user_version = 22")
    raw.commit()
    raw.close()
    db.init()
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 31
    crop_cols = [row[1] for row in check.execute("PRAGMA table_info(crop_catalog)")]
    assert "stock_qty" in crop_cols and "reserve_min_qty" in crop_cols
    policy_cols = [row[1] for row in check.execute("PRAGMA table_info(user_planting_policy)")]
    assert "low_stock_action" in policy_cols
    defaults = check.execute(
        "SELECT stock_qty, reserve_min_qty, current_tier FROM crop_catalog WHERE crop_code='C01'"
    ).fetchone()
    assert tuple(defaults)[:2] == (0, 0)
    check.close()
    # 存量数据不丢：作物仍 18 行、策略默认 plant_first
    assert len(db.q("SELECT crop_code FROM crop_catalog")) == 18
    policy = planting_policy.get_policy(uid)
    assert policy["low_stock_action"] == "plant_first" and policy["mode"] == "single_crop"
    # 幂等再初始化不覆盖已保存值
    planting_policy.update_policy(uid, {"low_stock_action": "none"})
    db.init()
    assert planting_policy.get_policy(uid)["low_stock_action"] == "none"


def test_gate21g_maxed_crops_excluded_from_leveling_and_recommendations():
    crops = [
        _crop("C01", "黄色向日葵", 1, current_tier=2),          # 已满阶
        _crop("C02", "彩色向日葵", 3, current_tier=1),          # 未满阶
        _crop("C03", "白色初心蕊", 120, current_tier=2),        # 已满阶长周期
        _crop("C04", "粉色初心蕊", 120, current_tier=1),        # 未满阶长周期
    ]
    plots = [_plot(no) for no in range(1, 6)]
    fast = ps.select_plot_crop_plan(
        {"mode": "fast_leveling"}, crops, plots, "C01",
        datetime(2026, 12, 28, 14, 0, tzinfo=SH))
    assert set(fast.plot_crop_plan.values()) == {"C02"}
    assert all(entry["crop_code"] != "C01" for entry in fast.ranked_crops)
    # 未满阶剩余缺口不足时兜底也不回落到已满阶作物
    crops2 = [_crop("C01", "黄色向日葵", 1, current_tier=2),
              _crop("C02", "彩色向日葵", 3, current_tier=1, harvested=9)]
    fast2 = ps.select_plot_crop_plan(
        {"mode": "fast_leveling"}, crops2, plots, "C01",
        datetime(2026, 12, 28, 14, 0, tzinfo=SH))
    assert set(fast2.plot_crop_plan.values()) == {"C02"}
    # 昼夜冲级：白天长周期池排除已满阶 C03 → 选 C04
    day = ps.select_plot_crop_plan(
        {"mode": "day_night", "day_start": "08:30", "day_end": "22:00",
         "day_min_minutes": 120}, crops, plots, "C01",
        datetime(2026, 12, 28, 14, 0, tzinfo=SH))
    assert set(day.plot_crop_plan.values()) == {"C04"}
    assert [entry["crop_code"] for entry in day.ranked_crops] == ["C04"]
    # 系统推荐：主种/次选/昼夜/长效全部排除已满阶作物
    plans = ps.generate_recommended_plans(
        crops, [_plot(no, "growing", crop_code="C02") for no in range(1, 21)],
        {"planets_count": 6}, {"mode": "single_crop"},
        datetime(2026, 12, 28, 14, 0, tzinfo=SH))
    fast_plan, day_plan, long_plan = plans
    assert fast_plan.primary_crop_code == "C02" and fast_plan.secondary_crop_code == "C04"
    assert day_plan.day_crop_code == "C04" and day_plan.night_crop_code == "C02"
    assert long_plan.primary_crop_code == "C04"
    for plan in plans:
        assert plan.primary_crop_code not in {"C01", "C03"}
        assert "黄色向日葵" not in plan.primary_crop_name


def test_gate21g_low_stock_plant_first_reserve_then_resume_strategy():
    crops = [
        _crop("C01", "黄色向日葵", 1, current_tier=2, stock=0, reserve=1),  # 满阶但保底缺 1
        _crop("C02", "彩色向日葵", 3, current_tier=1, stock=5, reserve=5),  # 库存充足不干预
        _crop("C03", "白色初心蕊", 5, current_tier=1, stock=0, reserve=0),
    ]
    plots = [_plot(no) for no in range(1, 4)]
    decision = ps.select_plot_crop_plan(
        {"mode": "single_crop", "low_stock_action": "plant_first"},
        crops, plots, "C03", datetime(2026, 12, 28, 14, 0, tzinfo=SH))
    targets = decision.low_stock_targets
    assert len(targets) == 1 and targets[0]["crop_code"] == "C01"
    assert targets[0]["stock_qty"] == 0 and targets[0]["reserve_min_qty"] == 1
    assert targets[0]["gap"] == 1
    assert decision.reserve_counts == {"C01": 1}
    # 第 1 号空地保底优先给已满阶 C01，其余 2 格回归单作物循环 C03
    assert decision.plot_crop_plan == {1: "C01", 2: "C03", 3: "C03"}
    assert decision.allocated_counts == {"C01": 1, "C03": 2}
    assert "低库存保底补种：1 格 黄色向日葵" in decision.summary_text
    assert "单作物循环：2 格" in decision.summary_text
    # plant_first 在极速冲级模式下同样先保底、补足后回归冲级
    crops_fast = [
        _crop("C01", "黄色向日葵", 1, current_tier=2, stock=1, reserve=2),  # 缺 1
        _crop("C02", "彩色向日葵", 3, current_tier=1),
    ]
    fast = ps.select_plot_crop_plan(
        {"mode": "fast_leveling", "low_stock_action": "plant_first"},
        crops_fast, plots, "C02", datetime(2026, 12, 28, 14, 0, tzinfo=SH))
    assert fast.plot_crop_plan[1] == "C01"
    assert {fast.plot_crop_plan[no] for no in (2, 3)} == {"C02"}
    assert fast.reserve_counts == {"C01": 1}


def test_gate21g_friend_harvest_first_and_none_keep_leveling_and_emit_targets():
    crops = [
        _crop("C01", "黄色向日葵", 1, current_tier=1, stock=1, reserve=3),
        _crop("C02", "彩色向日葵", 3, current_tier=1, stock=0, reserve=2),
    ]
    plots = [_plot(no) for no in range(1, 4)]
    for action in ("friend_harvest_first", "none"):
        decision = ps.select_plot_crop_plan(
            {"mode": "fast_leveling", "low_stock_action": action},
            crops, plots, "C01", datetime(2026, 12, 28, 14, 0, tzinfo=SH))
        # 不打断自家冲级节奏：仍按极速冲级分配 C01（1 分钟最快），保底不占用地块
        assert decision.reserve_counts == {}
        assert decision.low_stock_action == action
        assert set(decision.plot_crop_plan.values()) == {"C01"}
        targets = {t["crop_code"]: t for t in decision.low_stock_targets}
        assert targets["C01"]["gap"] == 2 and targets["C02"]["gap"] == 2
        assert targets["C01"]["stock_qty"] == 1 and targets["C01"]["reserve_min_qty"] == 3


def test_gate21g_day_night_plan_explicit_day_night_tiers_match_calibration():
    c11_tiers = [{"tier": i, "need_qty": q, "exp": 0}
                 for i, q in enumerate((30, 60, 100, 200, 300), 1)]
    c01_tiers = [{"tier": i, "need_qty": q, "exp": 0}
                 for i, q in enumerate((10, 20, 30, 50, 100, 200, 400), 1)]
    crops = [
        _crop("C11", "黄色时光珀", 180, tiers=c11_tiers, current_tier=4, harvested=24),
        _crop("C01", "粉色筑梦花", 1, tiers=c01_tiers, current_tier=6, harvested=53),
    ]
    plots = [_plot(no, "growing", crop_code="C01") for no in range(1, 21)]
    plans = ps.generate_recommended_plans(
        crops, plots, {"planets_count": 6},
        {"mode": "day_night", "day_start": "08:30", "day_end": "22:00",
         "day_min_minutes": 120}, datetime(2026, 12, 28, 14, 0, tzinfo=SH))
    day_plan = next(plan for plan in plans if plan.key == "day_night")
    day_gap = ps.next_tier_gap(crops[0], 20)
    night_gap = ps.next_tier_gap(crops[1], 20)
    assert day_gap["remaining_qty"] == 176 and night_gap["remaining_qty"] == 147
    assert day_plan.day_crop_code == "C11" and day_plan.day_crop_name == "黄色时光珀"
    assert (day_plan.day_tier_from, day_plan.day_tier_to) == (4, 5)
    assert day_plan.day_remaining_qty == 176
    assert day_plan.day_rounds == day_gap["rounds"]
    assert day_plan.day_total_minutes == day_gap["total_minutes"]
    assert day_plan.night_crop_code == "C01" and day_plan.night_crop_name == "粉色筑梦花"
    assert (day_plan.night_tier_from, day_plan.night_tier_to) == (6, 7)
    assert day_plan.night_remaining_qty == 147
    assert day_plan.night_rounds == night_gap["rounds"]
    assert day_plan.night_total_minutes == night_gap["total_minutes"]
    bullets = "\n".join(day_plan.bullets)
    assert "白天：黄色时光珀 4阶→5阶 · 差 176 朵" in bullets
    assert "夜间：粉色筑梦花 6阶→7阶 · 差 147 朵" in bullets
    # 无经验数值时不输出孤立的 +0 经验文案
    assert "+0 经验" not in bullets and "None" not in bullets


def test_gate21g_inventory_api_and_stock_accumulation(env, client):
    uid = _insert_user("g21g-api@example.com")
    login = _client_as(client.app, uid)
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/twin/crops").status_code == 401
        assert anon.put("/api/v1/twin/crops/C01", json={"stock_qty": 1}).status_code == 401

    crops = login.get("/api/v1/twin/crops").json()
    assert crops["ok"] is True and crops["total"] == 18
    assert crops["low_stock_action"] == "plant_first"
    assert crops["low_stock_targets"] == []
    c01 = next(item for item in crops["crops"] if item["crop_code"] == "C01")
    assert c01["stock_qty"] == 0 and c01["reserve_min_qty"] == 0

    # 校准实时库存 / 保底数量（两种等价入口）
    resp = login.put("/api/v1/twin/crop-progress", json={
        "crop_code": "C01", "current_tier": 5, "harvested_qty": 0,
        "stock_qty": 2, "reserve_min_qty": 5})
    assert resp.status_code == 200, resp.text
    crop = resp.json()["crop"]
    assert crop["stock_qty"] == 2 and crop["reserve_min_qty"] == 5
    assert crop["current_tier"] == 5  # 地球 5 档 = 已满阶
    resp2 = login.put("/api/v1/twin/crops/C02", json={
        "stock_qty": 4, "reserve_min_qty": 1})
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["crop"]["stock_qty"] == 4

    state = login.get("/api/v1/twin/policy").json()
    assert state["low_stock_action"] == "plant_first"
    targets = state["low_stock_targets"]
    assert [t["crop_code"] for t in targets] == ["C01"]
    assert targets[0]["gap"] == 3 and targets[0]["stock_qty"] == 2
    # 保存低库存处理方式（PUT policy / preview 同步返回）
    saved = login.put("/api/v1/twin/policy", json={"low_stock_action": "friend_harvest_first"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["policy"]["low_stock_action"] == "friend_harvest_first"
    assert saved.json()["low_stock_targets"][0]["crop_code"] == "C01"
    preview = login.post("/api/v1/twin/policy/preview",
                         json={"low_stock_action": "none"}).json()
    assert preview["low_stock_action"] == "none"
    assert preview["low_stock_targets"][0]["gap"] == 3
    bad = login.put("/api/v1/twin/policy", json={"low_stock_action": "bogus"})
    assert bad.status_code == 400
    for payload in ({"crop_code": "C01", "stock_qty": -1},
                    {"crop_code": "C01", "reserve_min_qty": 1.5},
                    {"crop_code": "C01", "stock_qty": True}):
        assert login.put("/api/v1/twin/crop-progress", json=payload).status_code == 400

    # 精准收获累加实时库存；订单钩子按作物扣减（不为负）
    _set_plot(uid, 1, "growing", "C01", planted_at=int(NOW - 60), mature_at=int(NOW))
    before_stock = int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C01'")["stock_qty"])
    result = digital_twin.mark_plots_harvested(uid, [1], now=int(NOW))
    assert result["harvested_by_crop"] == {"C01": 1}
    after_stock = int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C01'")["stock_qty"])
    assert after_stock == before_stock + 1
    hook = digital_twin.on_order_submitted(uid, 1, crop_code="C01", now=int(NOW))
    assert hook["deducted"] == 1
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C01'")["stock_qty"]) == before_stock
    no_crop = digital_twin.on_order_submitted(uid, 2)
    assert no_crop["deducted"] == 0
    # 库存扣到 0 后不再变负
    db.ex("UPDATE crop_catalog SET stock_qty = 0 WHERE crop_code = 'C03'")
    floor = digital_twin.on_order_submitted(uid, 3, crop_code="C03")
    assert floor["deducted"] == 1 and floor["stock_qty"] == 0


# ================================================================ 3) 任务三：日志条数上限
def test_gate21g_log_line_limit_settings_validation_and_api(env, client, helpers):
    # Gate 21H：日志条数上限修改已收口为管理员权限，本用例用管理员账号验证上限读写
    uid = _insert_user("g21g-logs@example.com", role="admin")
    login = _client_as(client.app, uid)
    settings = login.get("/api/v1/settings/user").json()["settings"]
    assert settings["log_lines_limit"] == 500

    # 默认上限 500：写入 520 条 → 返回最新 500 条（不再卡在 200）
    tasks = client.app.state.tasks
    aux = tasks.aux_logger(uid)
    for i in range(1, 521):
        aux.log(f"g21g-default-{i}")
    default_payload = login.get("/api/v1/logs?cursor=0").json()
    assert default_payload["limit"] == 500
    assert len(default_payload["lines"]) == 500
    assert default_payload["lines"][0]["text"] == "g21g-default-21"
    assert default_payload["lines"][-1]["text"] == "g21g-default-520"

    # 校验：范围 100~5000 整数
    for bad in (99, 5001, "abc", True, 0, -100):
        res = login.patch("/api/v1/settings/user", json={"log_lines_limit": bad})
        assert res.status_code == 400, (bad, res.status_code)
    ok_resp = login.patch("/api/v1/settings/user", json={"log_lines_limit": 1000})
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["settings"]["log_lines_limit"] == 1000
    assert user_settings.get(uid)["settings"]["log_lines_limit"] == 1000

    # 设为 1000：写入 900 条（>500）→ API 真实返回 1000 条（缓冲 1000），不再被 200/500 截断
    for i in range(1, 901):
        aux.log(f"g21g-large-{i}")
    big = login.get("/api/v1/logs?cursor=0").json()
    assert big["limit"] == 1000
    texts = [line["text"] for line in big["lines"]]
    assert len(texts) > 500 and len(texts) == 1000
    assert texts[0] == "g21g-default-421" and texts[-1] == "g21g-large-900"
    assert "g21g-large-1" in texts
    # 显式传入超过上限的 limit 仍按用户配置上限封顶
    capped = login.get("/api/v1/logs?cursor=0&limit=5000").json()
    assert len(capped["lines"]) == 1000
    # 增量游标不重复
    inc = login.get(f"/api/v1/logs?cursor={big['cursor']}&limit=1000").json()
    assert inc["lines"] == []

    # 调小到 200：后端缓冲立即裁剪为最新 200 条
    login.patch("/api/v1/settings/user", json={"log_lines_limit": 200})
    small = login.get("/api/v1/logs?cursor=0").json()
    assert small["limit"] == 200 and len(small["lines"]) == 200
    assert small["lines"][-1]["text"] == "g21g-large-900"
    assert small["lines"][0]["text"] == "g21g-large-701"
    # 再放大回 1000：新日志可继续累计到 1000
    login.patch("/api/v1/settings/user", json={"log_lines_limit": 1000})
    for i in range(1, 51):
        aux.log(f"g21g-regrow-{i}")
    regrown = login.get("/api/v1/logs?cursor=0").json()
    assert regrown["limit"] == 1000 and len(regrown["lines"]) == 250
    assert regrown["lines"][-1]["text"] == "g21g-regrow-50"
    # 直接构造环形缓冲验证 set_max_lines 伸缩语义
    ring = log_ring.UserLogRing(Path(env) / "ring_test.json", max_lines=1000)
    for i in range(1, 701):
        ring.append(f"line-{i}", at=100 + i)
    payload = ring.tail(0)
    assert len(payload["lines"]) == 700 and payload["lines"][0]["text"] == "line-1"
    ring.set_max_lines(150)
    trimmed = ring.tail(0)
    assert len(trimmed["lines"]) == 150 and trimmed["lines"][-1]["text"] == "line-700"
    assert trimmed["lines"][0]["text"] == "line-551"


def test_gate21g_log_limit_web_contract(client):
    # Gate 21I：日志页移除条数上限编辑入口，迁入管理员系统设置；普通用户只读跟随
    uid = _insert_user("g21g-logs-web@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/logs").text
    assert 'id="logs"' in html
    for removed in ('id="logLinesLimit"', 'id="logLinesLimitCustom"', "条数上限"):
        assert removed not in html, f"日志页不应再渲染 {removed}"
    for keep in ('id="btn-log-pause"', 'id="btn-log-copy"', 'id="btn-log-clear"'):
        assert keep in html, f"日志页缺少日志操作按钮 {keep}"
    js = (WEB / "static" / "logs.js").read_text(encoding="utf-8")
    for token in ("lineLimit", "/api/v1/settings/user", "log_lines_limit",
                  "&limit=' + lineLimit", "buffer.length > lineLimit",
                  "slice(-lineLimit)", "normalizeLineLimit", "loadLineLimit"):
        assert token in js, f"logs.js 缺少只读跟随逻辑 {token}"
    for removed_token in ("LINE_PRESETS", "logLinesLimit", "logLinesLimitCustom", "saveLineLimit"):
        assert removed_token not in js, f"logs.js 不应再包含条数上限编辑逻辑 {removed_token}"
    admin_uid = _insert_user("g21g-logs-web-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_uid)
    admin_html = admin.get("/app/settings").text
    for marker in ('id="a-log-lines-limit"', 'id="btn-save-log-limit"', "运行日志条数上限"):
        assert marker in admin_html, f"管理员系统设置缺少 {marker}"
    normal_html = login.get("/app/settings").text
    assert 'id="a-log-lines-limit"' not in normal_html
    assert "运行日志条数上限" not in normal_html
    settings_js = (WEB / "static" / "settings.js").read_text(encoding="utf-8")
    for token in ("saveLogLimit", "loadLogLimit", "a-log-lines-limit", "log_lines_limit"):
        assert token in settings_js, f"settings.js 缺少管理员日志上限保存逻辑 {token}"


# ================================================================ 4) Web 契约（策略 / 进度校准）
def test_gate21g_web_strategy_tabs_and_progress_calibration_contract(client):
    # Gate 21I：全局低库存横条移除，改为作物进度行内 reserve_action 下拉 + 批次对齐
    uid = _insert_user("g21g-web-plant@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    for removed in ('id="strategyLowStockSeg"', 'id="strategyLowStockBanner"',
                    'id="strategyLowStockHint"', 'data-low-stock-action="plant_first"',
                    'data-low-stock-action="friend_harvest_first"',
                    'data-low-stock-action="none"', "低于保底处理方式"):
        assert removed not in html, f"自动种植页不应再渲染旧低库存横条 {removed}"
    for marker in ('id="strategyAccordionToggle"', 'id="strategySingleToggle"',
                   'id="strategyProgressList"', 'id="strategyBatchAlign"',
                   'id="fancyAccordionToggle"', 'id="optionsAccordionToggle"'):
        assert marker in html, f"自动种植页缺少 Gate 21L 标记 {marker}"
    assert 'data-strategy-mode' not in html
    assert 'id="strategyBatchWait"' not in html
    assert "单作物循环" not in html
    assert 'id="strategyPaneSingle"' not in html
    js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    for token in ("data-progress-tier", "data-progress-stock", "data-progress-reserve",
                  "data-progress-reserve-action", "reserve_action", "RESERVE_ACTION_LABELS",
                  "data-progress-maxed", "data-progress-qty-field", "已满阶",
                  "batch_align_enabled", "saveStrategyBatchAlign",
                  "syncProgressRowMaxed", "low_stock_action",
                  "day_tier_from", "night_tier_from", "night_remaining_qty",
                  "day_crop_name", "night_crop_name", "stock_qty", "reserve_min_qty"):
        assert token in js, f"farm.js 缺少 Gate 21G/21I 逻辑 {token}"
    for removed_token in ("data-low-stock-action", "saveLowStockAction", "renderLowStockState"):
        assert removed_token not in js, f"farm.js 不应再包含旧全局低库存逻辑 {removed_token}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21I · 自动种植页重组瘦身"):]
    for token in (".strategy-progress-field", "data-progress-reserve-action",
                  ".strategy-align-row", ".strategy-pixel", ".strategy-pixel-preview",
                  ".plot-tile-bar", "height: 3px", "--twin-progress-fill",
                  "--twin-progress-track", "border-color: var(--accent)",
                  "outline: none", "box-shadow: none"):
        assert token in section, f"app.css 缺少 Gate 21I 样式 {token}"
    assert "#" not in section and "rgb(" not in section and "rgba(" not in section
