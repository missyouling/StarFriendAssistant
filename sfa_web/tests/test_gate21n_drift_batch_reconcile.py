"""Gate 21N：人为介入两级数字孪生自愈（首尾探针 + 同轮全扫）+ 重启误睡与背包识别修复。

覆盖：
  1. 整批 20 格人为重种：首中尾 3 探针差 <=90s → 同轮一次性原子更新全部 20 格为 growing、
     置位 stock_dirty（manual_batch_replant）、不重复点击/不重复进园，唤醒按最新台账；
  2. 局部/混种人为介入：探针差 >90s 且出现空地 → 同轮一次性逐格扫完全部剩余格不退园不锁屏，
     单格回执失败不中断全盘扫描，准确写回台账并对成熟格收获、空地补种；
  3. 用户手动「同步地块」→ 下一轮进园强制同轮全盘逐格核对并清除待同步标记；
  4. 重启后 observed_maturity_at=None 不再误判「作物剩余 未知 > 60 秒」走仅订单快路径
     （回读地块台账：有到期/空地/待同步/未知或唤醒 <=60s 必须巡检）；
  5. 背包面板识别 OCR 兜底（我的背包 / 我的花朵）命中与失败诊断日志（入口坐标/OCR 摘要/帧差）；
  6. POST /api/v1/twin/plots/mark_sync 接口、DB v29 needs_sync 迁移与前端按钮渲染契约。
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
from sfa_web.adapter import runner as runner_module
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import plot_numbering
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin
from sfa_web.services import game_profile as gp

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
LAYOUT = BoardLayout(515.0, 1050.0, 90.0, 42.0, manual=True)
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
              *, mature_at: int | None = None, planted_at: int | None = None) -> None:
    fields: dict[str, object] = {
        "state": state, "crop_code": crop_code, "mature_at": mature_at,
        "data_source": "server_planted",
    }
    if planted_at is not None:
        fields["planted_at"] = planted_at
    digital_twin.update_plot(uid, plot_no, fields)


def _rows_by_no(uid: int) -> dict[int, dict]:
    rows = db.q("SELECT * FROM plot_twin_state WHERE user_id = ? ORDER BY plot_no", (uid,))
    return {int(row["plot_no"]): row for row in rows}


def _seed_twenty(uid: int, state: str, *, mature_at: int, crop_code: str = "C05") -> None:
    digital_twin.ensure_plots(uid)
    for no in range(1, 21):
        _set_plot(uid, no, state, crop_code, mature_at=mature_at,
                  planted_at=int(NOW) - 60)


def _plot_point(plot_no: int) -> tuple[int, int]:
    row, col = plot_numbering.plot_no_to_rc(plot_no)
    return LAYOUT.point(row, col)


class _Vision:
    def __init__(self) -> None:
        self.seedbar = False
        self.basket = False
        self.calibrated_board = SimpleNamespace(layout=LAYOUT)
        self.verified_garden_frame = None

    def seedbar_visible(self, image, normalized_frame=None) -> bool:
        return bool(self.seedbar)

    def basket_position(self, image, normalized_frame=None):
        return BASKET_POINT if self.basket else None

    def overlay_scores(self, image):
        return (0.9 if self.basket else 0.0, 0.9 if self.seedbar else 0.0)


class _FakeRunner:
    """Gate 21N 引擎假 runner：按显式回执队列驱动点击/探针/收种/播种。"""

    def __init__(self, tmp_path: Path, uid: int, *, crop_code: str = "C05",
                 crop_name: str = "粉色筑梦花", minutes: int = 30,
                 responses=None) -> None:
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
        self.device = SimpleNamespace(device="dev-21n", verified_fingerprint="fp-21n")
        self.clock_ref = {"t": NOW}
        self.clicks: list[tuple[int, int]] = []
        self.clicked_plots: list[int] = []
        self.batches: list[dict] = []
        self.waits: list[float] = []
        self.screenshots = 0
        self.dismiss_calls = 0
        self.responses = deque(responses or [])
        self.harvest_sent = 0
        self.sow_sent = 0
        self.seed_pos = SEED_POS
        self.select_crop_calls: list[str] = []
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}
        self.orders = None
        self._point_to_plot = {_plot_point(no): no for no in range(1, 25)}

    def live_setting(self, key, default=None):
        return self.settings.get(key, default)

    def _cloud_model_endpoint(self):
        return None

    def daily_grid_identity(self):
        return {"fingerprint": self.device.verified_fingerprint}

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
        plot_no = self._point_to_plot.get(point)
        if plot_no is not None:
            self.clicked_plots.append(plot_no)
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
        if state == "unconfirmed":
            raise farm_mod.PlotResponseUnconfirmed("点击回执未确认")
        basket = None
        if state == "empty":
            self.vision.seedbar = True
        elif state == "mature":
            self.vision.basket = True
            basket = BASKET_POINT
        self._last_probe_remaining = remaining
        return state, self._next_image(), basket

    def safe_batch_harvest_point(self, image, basket):
        return BASKET_POINT

    def confirm_seed(self, image):
        return None

    def crop_position(self, image):
        return self.seed_pos, image

    def select_plot_crop(self, crop_code, image):
        self.select_crop_calls.append(crop_code)
        return self.seed_pos, image

    def dismiss_overlay_no_grid(self, image=None, *, max_tries=2):
        self.dismiss_calls += 1
        self.vision.seedbar = False
        self.vision.basket = False
        return True


def _run_engine(runner: _FakeRunner):
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    result = engine.run_cycle(runner.last_image)
    return engine, result


# ================================================================ 1) 整批 20 格人为重种：首中尾探针秒级自愈
def test_gate21n_batch_replant_three_probes_atomic_self_heal(env, tmp_path):
    uid = _insert_user("g21n-batch@example.com")
    _seed_twenty(uid, "mature", mature_at=int(NOW))
    before = _rows_by_no(uid)
    # 实况：用户刚手动全部重种 → 第 1 格剩余 3600s、最末格 3612s、中间格 3605s（极差 12s <= 90s）
    runner = _FakeRunner(tmp_path, uid, responses=[
        ("growing", 3600),  # 首位锚点 1 号
        ("growing", 3612),  # 批次最后一格 20 号
        ("growing", 3605),  # 批次中间格 11 号（>=6 格）
    ])
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0), runner.logs
    assert engine.harvested == 0 and engine.planted == 0
    assert runner.batches == [], "整批重种误判不得发送任何批量收获/播种点击"
    # 同轮仅 3 个探针格：1 → 20 → 11，绝不再逐格空转/退出重进
    assert runner.clicked_plots == [1, 20, 11], runner.clicked_plots
    rows = _rows_by_no(uid)
    expected_mature = int(round(NOW + 3612))
    for no in range(1, 21):
        assert rows[no]["state"] == "growing", f"{no} 号地块应整批自愈为 growing"
        assert rows[no]["crop_code"] == "C05"
        assert rows[no]["mature_at"] == expected_mature
        assert rows[no]["data_source"] == "ocr_synced"
        assert int(rows[no]["needs_sync"]) == 0
    for no in range(21, 25):
        assert rows[no] == before[no], "未解锁排 21~24 号不得被触碰"
    dirty = digital_twin.stock_dirty_state(uid)
    assert dirty["dirty"] is True and dirty["reason"] == "manual_batch_replant"
    joined = "\n".join(runner.logs)
    assert "整批人为重种自愈" in joined and "探针格 1、11、20" in joined, runner.logs
    assert "极差" in joined and "≤90 秒" in joined and "manual_batch_replant" in joined
    assert "一次性将同批剩余 20 格" in joined
    # 按最新台账计算准确熄屏唤醒时间（同批同刻合并 +5 秒）
    assert runner.observed_maturity_at == expected_mature + 5
    assert float(runner._blueprint_remaining_seconds or 0) == 3617.0

    # 不重复进园：紧接着下一轮直接按台账 sleep，零点击零回执
    runner2 = _FakeRunner(tmp_path, uid)
    runner2.clock_ref["t"] = NOW
    _engine2, (h2, p2) = _run_engine(runner2)
    assert (h2, p2) == (0, 0) and runner2.clicks == [] and runner2.batches == []
    assert any("动作 sleep" in line for line in runner2.logs), runner2.logs
    assert runner2.observed_maturity_at == expected_mature + 5


# ================================================================ 2) 局部/混种人为介入：同轮全盘逐格核对
def test_gate21n_mixed_intervention_same_round_full_scan(env, tmp_path):
    uid = _insert_user("g21n-mixed@example.com")
    _seed_twenty(uid, "mature", mature_at=int(NOW))
    remaining_plot_order = [2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 13, 14, 15, 16, 17, 18, 19]
    responses = [
        ("growing", 3600),  # 锚点 1 号
        ("growing", 3000),  # 末位探针 20 号（与锚点差 600s > 90s → 进入第二级）
        ("empty", None),    # 中间探针 11 号（空地 → 混种人为介入）
    ]
    for plot_no in remaining_plot_order:
        if plot_no == 3:
            responses.append(("mature", None))
        elif plot_no == 4:
            responses.append(("growing", 1800))
        elif plot_no == 5:
            responses.append(("unconfirmed", None))  # 单格回执失败不得中断全盘扫描
        else:
            responses.append(("growing", 900))
    responses.append(("mature", None))  # 核对完成后重开 3 号成熟格批量收获
    runner = _FakeRunner(tmp_path, uid, responses=responses)
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert engine.harvested == 1 and harvested == 1, runner.logs
    assert planted == 2, runner.logs  # 3 号收获后空地 + 11 号确认空地同轮补种
    # 探针 3 次 + 剩余 17 格逐格点击 + 收获重开 3 号 + 补种点空地开栏 = 22 次点击，
    # 全程同一轮不退园不锁屏
    assert len(runner.clicks) == 22, runner.clicked_plots
    assert runner.clicked_plots[:3] == [1, 20, 11]
    assert runner.clicked_plots[3:20] == remaining_plot_order
    assert runner.clicked_plots[20:] == [3, 3]
    rows = _rows_by_no(uid)
    # 1/20/11 探针结果 + 其余写回
    assert rows[1]["state"] == "growing" and rows[1]["mature_at"] == int(NOW + 3600)
    assert rows[20]["state"] == "growing" and rows[20]["mature_at"] == int(NOW + 3000)
    assert rows[4]["state"] == "growing" and rows[4]["mature_at"] == int(NOW + 1800)
    assert rows[6]["state"] == "growing" and rows[6]["mature_at"] == int(NOW + 900)
    assert rows[19]["state"] == "growing" and rows[19]["mature_at"] == int(NOW + 900)
    # 5 号点击回执未确认：跳过继续全盘扫描，台账保留原 mature 待下轮重试
    assert rows[5]["state"] == "mature"
    # 3 号确认成熟并同轮收获置空后补种为 growing；11 号确认空地后同轮补种
    assert rows[3]["state"] == "growing" and rows[11]["state"] == "growing"
    assert runner.select_crop_calls, "同轮空地补种应调用作物选择/切花接口"
    assert len([b for b in runner.batches if b["harvest"]]) == 1
    assert [b["harvest"] for b in runner.batches].count(False) == 1
    dirty = digital_twin.stock_dirty_state(uid)
    assert dirty["dirty"] is True and dirty["reason"] == "manual_full_scan"
    assert all(int(rows[no]["needs_sync"]) == 0 for no in range(1, 21))
    joined = "\n".join(runner.logs)
    assert "同轮全盘逐格核对" in joined, runner.logs
    assert "未成熟 17 / 成熟 1 / 空地 1 / 未确认 1" in joined, runner.logs
    assert "5 号地块点击回执未确认" in joined and "继续下一格" in joined
    assert "全盘核对后精准收获 1 格（3）" in joined
    assert runner.dismiss_calls >= 1, "面板逐个关闭继续下一格，不退园不锁屏"


# ================================================================ 3) 手动同步地块 → 下轮强制全盘核对
def test_gate21n_manual_sync_forces_full_scan_next_cycle(env, tmp_path):
    uid = _insert_user("g21n-sync@example.com")
    digital_twin.ensure_plots(uid)
    for no in range(1, 21):
        _set_plot(uid, no, "growing", "C05", mature_at=int(NOW + 3600),
                  planted_at=int(NOW))
    marked = digital_twin.mark_plots_needs_sync(uid, now=int(NOW))
    assert marked["total"] == 20 and marked["plots"] == list(range(1, 21))
    assert digital_twin.plots_needing_sync(uid) == list(range(1, 21))
    responses = []
    for no in range(1, 21):
        if no == 2:
            responses.append(("empty", None))
        elif no == 3:
            responses.append(("mature", None))
        else:
            responses.append(("growing", 1200))
    responses.append(("mature", None))  # 重开 3 号收获
    runner = _FakeRunner(tmp_path, uid, responses=responses)
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert engine.harvested == 1 and planted == 2, runner.logs
    assert runner.clicked_plots[:20] == list(range(1, 21))
    assert runner.clicked_plots[20] == 3
    rows = _rows_by_no(uid)
    assert all(int(rows[no]["needs_sync"]) == 0 for no in range(1, 21))
    assert rows[1]["state"] == "growing" and rows[1]["mature_at"] == int(NOW + 1200)
    assert rows[2]["state"] == "growing" and rows[3]["state"] == "growing"
    joined = "\n".join(runner.logs)
    assert "用户手动同步地块触发全盘核对" in joined, runner.logs
    assert "逐格核对 20 格" in joined and "未成熟 18 / 成熟 1 / 空地 1" in joined
    assert digital_twin.stock_dirty_state(uid)["dirty"] is True


# ================================================================ 4) 重启后作物剩余未知不得误走仅订单快路径
def test_gate21n_unknown_crop_remaining_never_skips_patrol(env):
    uid = _insert_user("g21n-unknown@example.com")
    digital_twin.ensure_plots(uid)
    now = int(time.time())
    # a) 台账全 unknown（异常重启后）→ 不允许跳过巡检
    allowed, _left, source = runner_module.order_only_skip_decision(uid, None, now=now)
    assert allowed is False and source.startswith("ledger_"), source
    assert "unknown" in source or "patrol" in source
    # b) 台账全部生长中且唤醒 >60 秒 → 允许仅订单快路径（回读台账最新唤醒）
    for no in range(1, 21):
        _set_plot(uid, no, "growing", "C05", mature_at=now + 3600, planted_at=now)
    allowed, left, source = runner_module.order_only_skip_decision(uid, None, now=now)
    assert allowed is True and source == "ledger_growing" and left >= 3595, source
    # c) 台账存在到期 / 空地 / 待同步 / <=60 秒唤醒 → 均必须巡检
    _set_plot(uid, 2, "mature", "C05", mature_at=now)
    allowed, left, source = runner_module.order_only_skip_decision(uid, None, now=now)
    assert allowed is False and source == "ledger_due", source
    _set_plot(uid, 2, "empty")
    allowed, _left, source = runner_module.order_only_skip_decision(uid, None, now=now)
    assert allowed is False and source == "ledger_empty", source
    _set_plot(uid, 2, "growing", "C05", mature_at=now + 3600, planted_at=now)
    digital_twin.mark_plots_needs_sync(uid, now=now)
    allowed, _left, source = runner_module.order_only_skip_decision(uid, None, now=now)
    assert allowed is False and source == "ledger_needs_sync", source
    digital_twin.clear_plots_needs_sync(uid, now=now)
    _set_plot(uid, 5, "growing", "C05", mature_at=now + 30, planted_at=now)
    allowed, left, source = runner_module.order_only_skip_decision(uid, None, now=now)
    assert allowed is False and left is not None and left <= 60, source
    # d) observed_maturity_at 明确时保持旧行为：>60 允许、<=60 正常巡检
    assert runner_module.order_only_skip_decision(uid, now + 600, now=now)[0] is True
    assert runner_module.order_only_skip_decision(uid, now + 30, now=now)[0] is False
    # e) 用户不存在/无台账 → 保守不允许跳过（宁可巡检一轮，绝不误睡）
    allowed, _left, source = runner_module.order_only_skip_decision(999999, None, now=now)
    assert allowed is False and "ledger_" in source, source


# ================================================================ 5) 背包面板 OCR 兜底与失败诊断日志
class _FakeBackpackDevice:
    def __init__(self, replies: dict[str, str]):
        self.replies = dict(replies)
        self.calls: list[str] = []

    def recognize(self, image, name, language="chi_sim", psm="7", whitelist=None, **kw):
        self.calls.append(str(name))
        for prefix, text in self.replies.items():
            if str(name).startswith(prefix):
                return text
        return ""


class _FakeBackpackEngine:
    def __init__(self, runner, shots):
        self.runner = runner
        self.shots = list(shots)
        self.clicks: list[tuple[int, int]] = []
        self.shot_calls = 0

    def _click(self, point):
        self.clicks.append((int(point[0]), int(point[1])))

    def _screenshot(self):
        idx = min(self.shot_calls, len(self.shots) - 1)
        self.shot_calls += 1
        return self.shots[idx]


def test_gate21n_backpack_panel_ocr_fallback_and_diagnostic_log(env, monkeypatch):
    uid = _insert_user("g21n-backpack@example.com")
    panel = Image.new("RGB", (gp.REF_W, gp.REF_H), (235, 240, 248))
    garden = Image.new("RGB", (gp.REF_W, gp.REF_H), (30, 60, 40))
    logs: list[str] = []
    waits: list[float] = []
    runner = SimpleNamespace(owner_user_id=uid, log=logs.append, wait=waits.append)

    # a) 标题未命中，标签 OCR 命中「我的花朵」→ 兜底确认面板已打开
    dev_tab = _FakeBackpackDevice({"bp_title": "", "bp_tab": "我的花朵"})
    runner.device = dev_tab
    info = bp.inspect_backpack_panel(runner, panel)
    assert info["open"] is True and info["keyword"] == "我的花朵"
    assert info["region"] == "tabs" and info["source"].startswith("bp_tab_")
    # b) 标题 OCR「我的背包」直接命中
    dev_title = _FakeBackpackDevice({"bp_title": "我的背包"})
    runner.device = dev_title
    info2 = bp.inspect_backpack_panel(runner, panel)
    assert info2["open"] is True and info2["keyword"] == "我的背包"
    assert info2["region"] == "title"
    # c) 全部未命中 → open False 并保留 OCR 文本摘要（含区域/变体/psm 明细）
    dev_none = _FakeBackpackDevice({"bp_title": "花园", "bp_tab": "拥有"})
    runner.device = dev_none
    info3 = bp.inspect_backpack_panel(runner, panel)
    assert info3["open"] is False
    assert any("花园" in text for _src, text in info3["texts"])
    assert any("拥有" in text for _src, text in info3["texts"])

    # d) 面板未打开：点击后等待 1.4s + 补等 0.6s，日志打印入口坐标/OCR 摘要/帧差
    uid2 = _insert_user("g21n-backpack-fail@example.com")
    logs2: list[str] = []
    waits2: list[float] = []
    dev_blank = _FakeBackpackDevice({})
    runner2 = SimpleNamespace(owner_user_id=uid2, device=dev_blank,
                              log=logs2.append, wait=waits2.append)
    engine = _FakeBackpackEngine(runner2, [panel, garden])
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result["collected"] is False and result["reason"] == "panel_not_found"
    assert result["click_point"] == [960, 2549]
    assert result["click_source"] == "fallback"
    expected_click = tuple(gp.map_point((960, 2549), (gp.REF_W, gp.REF_H),
                                        gp.VIRTUAL_FRAME))
    assert engine.clicks == [expected_click], engine.clicks
    assert waits2 == [bp.BACKPACK_SETTLE_SECONDS, bp.BACKPACK_SETTLE_RETRY_SECONDS]
    assert bp.BACKPACK_SETTLE_SECONDS == 1.4
    joined = "\n".join(logs2)
    assert "未识别到「我的背包」面板" in joined
    assert "入口点击坐标=(960, 2549)" in joined and "定位来源=fallback" in joined
    assert "等待 1.4s" in joined
    assert "面板OCR摘要" in joined and "与花园帧差=" in joined

    # e) 「我的花朵」兜底命中时采集流程正常落库（4h 顺路校准不再连续跳过）
    uid3 = _insert_user("g21n-backpack-ok@example.com")
    logs3: list[str] = []
    runner3 = SimpleNamespace(owner_user_id=uid3,
                              device=_FakeBackpackDevice({"bp_title": "", "bp_tab": "我的花朵"}),
                              log=logs3.append, wait=lambda seconds: None)
    engine3 = _FakeBackpackEngine(runner3, [panel, garden])
    monkeypatch.setattr(bp, "unlocked_crop_codes", lambda: ["C01"])
    monkeypatch.setattr(bp, "_collect_grid", lambda *a, **k: ({"C01": 42}, [], {}))
    monkeypatch.setattr(bp, "_close_backpack", lambda *a, **k: True)
    ok = bp.collect_if_due(engine3, garden, now=NOW)
    assert ok is not None and ok["collected"] is True, logs3
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = 'C01'")["stock_qty"]) == 42
    assert bp.last_calibrated_at(uid3) == NOW
    assert any("库存校准完成" in line for line in logs3), logs3


# ================================================================ 6) 接口 + DB v29 + 前端按钮渲染
def test_gate21n_mark_sync_api_db29_and_ui_contract(env, client):
    uid = _insert_user("g21n-api@example.com")
    other = _insert_user("g21n-other@example.com")
    digital_twin.ensure_plots(uid)
    for no in range(1, 21):
        _set_plot(uid, no, "growing", "C05", mature_at=int(time.time()) + 3600)
    # DB v29：plot_twin_state 已含 needs_sync 列
    cols = {row["name"] for row in db.q("PRAGMA table_info(plot_twin_state)")}
    assert "needs_sync" in cols
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION == 33

    login = _client_as(client.app, uid)
    resp = login.post("/api/v1/twin/plots/mark_sync")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True and payload["total"] == 20
    assert payload["plots"] == list(range(1, 21)) and payload["sync_pending"] is True
    rows = _rows_by_no(uid)
    assert all(int(rows[no]["needs_sync"]) == 1 for no in range(1, 21))
    assert all(int(rows[no]["needs_sync"]) == 0 for no in range(21, 25))
    board = login.get("/api/v1/twin/plots").json()
    assert board["needs_sync_plots"] == list(range(1, 21))
    by_no = {plot["plot_no"]: plot for plot in board["plots"]}
    assert by_no[1]["needs_sync"] is True and by_no[21]["needs_sync"] is False
    # 用户隔离：其他用户地块不被标记
    assert digital_twin.plots_needing_sync(other) == []
    # 匿名未登录 401
    with TestClient(client.app) as anon:
        assert anon.post("/api/v1/twin/plots/mark_sync").status_code == 401

    # 前端按钮契约：胶囊按钮位于「20/24 已解锁」徽标左侧 + JS 调接口 + 吸顶 Toast 文案 + CSS 语义 Token
    html = login.get("/app/farm").text
    assert 'id="plotTwinSyncBtn"' in html and "同步地块" in html
    assert html.index('id="plotTwinSyncBtn"') < html.index('id="plotTwinBadge"')
    js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    for token in ("/api/v1/twin/plots/mark_sync", "markPlotSync", "plotTwinSyncBtn",
                  "showFarmToast", "已标记地块对账，下次进园将自动核对最新状态"):
        assert token in js, f"farm.js 缺少 Gate 21N 同步地块逻辑：{token}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    block_start = css.index(".plot-twin-sync {")
    block = css[block_start:block_start + 700]
    assert "border-radius: var(--r-pill)" in block
    assert "var(--label-secondary)" in block and "#" not in block[:520]
    assert ".plot-twin-sync:disabled" in css and ".plot-twin-sync:focus-visible" in css
