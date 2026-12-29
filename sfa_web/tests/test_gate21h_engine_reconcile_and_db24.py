"""Gate 21H：蓝图/订单引擎稳定性与 E2E 闭环 + DB v24。

覆盖：
  1. 播种两帧确认收起后不触发轮末 BACK（原子清零残留标记）+ 关闭后前台丢失立即中止重试；
  2. 蓝图/孪生跨作物切花与多作物分组混种 + 切花失败退避（无 0 秒死循环）；
  3. 花园订单提交后列表重排连续提交不误判缺货 + 主页气泡绿勾兜底触发；
  4. 人为操作失步的 4 种纠偏分支（预期成熟→空地/生长中；预期空地→成熟/生长中）；
  5. 批次进度对齐（低于阈值停种等待、超出阈值分批种植、全空地不等待）纯函数 + 引擎接线；
  6. DB v23→v24 幂等迁移、reserve_action（auto/plant/friend_harvest）、share_to_plaza、
     批次对齐策略字段与日志条数上限管理员鉴权（非管理员 403）。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import garden_orders as go
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import digital_twin, game_profile, planting_policy

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
NOW = 1_800_000_000.0
SH = ps.SHANGHAI_TZ
LAYOUT = BoardLayout(515.0, 1050.0, 90.0, 42.0, manual=True)
STAR_BUNDLE = "com.atomicservice.6917586830203553346"
ENTRY_BOX = (100, 150, 220, 210)
CLOSE_BOX = (1000, 500, 1100, 600)
ENTRY_CENTER = (160, 180)
CLOSE_CENTER = (1050, 550)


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


def _seed_growing(uid: int, nos, crop_code: str = "C05") -> None:
    digital_twin.ensure_plots(uid)
    for no in nos:
        _set_plot(uid, no, "growing", crop_code,
                  planted_at=int(NOW - 60), mature_at=int(NOW + 1800))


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
    def __init__(self, tmp_path: Path, uid: int, *, crop_code: str = "C05",
                 crop_name: str = "粉色筑梦花", minutes: int = 30,
                 responses=None, close_after: int = 0,
                 select_mode: str = "ok", dismiss_foreground_mode: str = "keep") -> None:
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
        self.device = SimpleNamespace(device="dev-21h", verified_fingerprint="fp-21h")
        self.clock_ref = {"t": NOW}
        self.clicks: list[tuple[int, int]] = []
        self.batches: list[dict[str, Any]] = []
        self.waits: list[float] = []
        self.screenshots = 0
        self.dismiss_calls = 0
        self.back_calls = 0
        self.responses = deque(responses or [])
        self.harvest_sent = 0
        self.sow_sent = 0
        self.seed_pos = (430, 1700)
        self.harvest_point = (450, 1700)
        self.select_crop_calls: list[str] = []
        self.select_positions = {"C01": (300, 1700), "C02": (500, 1700),
                                 "C05": (430, 1700)}
        self.select_mode = select_mode
        self.settings = {"cloud_vlm_assist": True, "grid_model_beta": False,
                         "slow_mode": False}
        self.orders = None
        self.close_after = int(close_after or 0)
        self.foreground_star = True
        self.dismiss_foreground_mode = dismiss_foreground_mode

    def live_setting(self, key, default=None):
        return self.settings.get(key, default)

    def _cloud_model_endpoint(self):
        return None

    def daily_grid_identity(self):
        return {"fingerprint": self.device.verified_fingerprint}

    def foreground_bundles(self):
        return {STAR_BUNDLE} if self.foreground_star else {"com.ohos.sceneboard.desktop"}

    def garden_input(self, *args, **kwargs):
        if args and "Back" in [str(item) for item in args]:
            self.back_calls += 1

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
        self.clicks.append((int(point[0]), int(point[1])))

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
        if self.select_mode == "fail":
            return None, image
        return self.select_positions.get(crop_code, self.seed_pos), image

    def dismiss_overlay_no_grid(self, image=None, *, max_tries=2):
        self.dismiss_calls += 1
        self.vision.seedbar = False
        self.vision.basket = False
        if self.dismiss_foreground_mode == "lose_after":
            self.foreground_star = False
        return True


def _run_engine(runner: _TwinRunner):
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    result = engine.run_cycle(runner.last_image)
    return engine, result


# ================================================================ 1) 轮末强关防误退
def test_gate21h_two_frame_closed_skips_cycle_end_back(env, tmp_path):
    uid = _insert_user("g21h-twoframe@example.com")
    for no in range(1, 6):
        _set_plot(uid, no, "empty")
    _seed_growing(uid, range(6, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("empty", None)], close_after=5)
    runner.clock_ref["t"] = NOW
    _engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 5), runner.logs
    assert any("两帧确认作物栏已收起，停手" in line for line in runner.logs), runner.logs
    assert any("跳过轮末返回键" in line for line in runner.logs), runner.logs
    assert not any("轮末检测到作物栏仍打开" in line for line in runner.logs), runner.logs
    assert runner.back_calls == 0 and runner.dismiss_calls == 0
    rows = _rows_by_no(uid)
    grow = int(digital_twin.crop_grow_minutes("C05") or 0)
    for no in range(1, 6):
        assert rows[no]["state"] == "growing" and rows[no]["crop_code"] == "C05", no
        assert rows[no]["mature_at"] == int(round(NOW)) + grow * 60
    assert runner.vision.seedbar is False


def test_gate21h_force_close_aborts_when_foreground_lost(env, tmp_path):
    uid = _insert_user("g21h-fg-lost@example.com")
    for no in range(1, 6):
        _set_plot(uid, no, "empty")
    _seed_growing(uid, range(6, 21))
    # 作物栏永不自动收起 → 轮末强制收起；首次关闭后前台不再是鸿蒙星空 → 立即中止，绝不二次盲发 BACK
    runner = _TwinRunner(tmp_path, uid, responses=[("empty", None)], close_after=999,
                         dismiss_foreground_mode="lose_after")
    runner.clock_ref["t"] = NOW
    _engine, (_harvested, planted) = _run_engine(runner)
    assert planted == 20
    assert runner.dismiss_calls == 1 and runner.back_calls == 0
    assert any("轮末检测到作物栏仍打开" in line for line in runner.logs), runner.logs
    assert any("立即中止重试" in line and "杜绝盲发 BACK" in line
               for line in runner.logs), runner.logs


def test_gate21h_force_close_does_not_send_back_when_foreground_unknown(env, tmp_path):
    uid = _insert_user("g21h-fg-unknown@example.com")
    for no in range(1, 6):
        _set_plot(uid, no, "empty")
    _seed_growing(uid, range(6, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("empty", None)], close_after=999)
    runner.foreground_star = False
    runner.clock_ref["t"] = NOW
    _engine, (_harvested, planted) = _run_engine(runner)
    assert planted == 20
    assert runner.dismiss_calls == 0 and runner.back_calls == 0
    assert any("未确认鸿蒙星空独占前台，跳过轮末返回键动作" in line
               for line in runner.logs), runner.logs


# ================================================================ 2) 混种切花 + 失败退避
def test_gate21h_multi_crop_group_switching_and_seeding(env, tmp_path):
    uid = _insert_user("g21h-mixed@example.com")
    for no in range(1, 5):
        _set_plot(uid, no, "empty")
    _seed_growing(uid, range(5, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("empty", None)], close_after=4)
    runner.plot_crop_plan = {1: "C01", 2: "C02", 3: "C01", 4: "C02"}
    runner.clock_ref["t"] = NOW
    _engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 4), runner.logs
    # 按作物分组依次切花：C01 → C02，各组在各自图标坐标批量补种
    assert runner.select_crop_calls == ["C01", "C02"], runner.select_crop_calls
    sow_batches = [item for item in runner.batches if not item["harvest"]]
    assert [tuple(item["point"]) for item in sow_batches] == [
        runner.select_positions["C01"], runner.select_positions["C02"]], sow_batches
    assert [item["count"] for item in sow_batches] == [2, 2], sow_batches
    rows = _rows_by_no(uid)
    for no, code in ((1, "C01"), (2, "C02"), (3, "C01"), (4, "C02")):
        assert rows[no]["state"] == "growing" and rows[no]["crop_code"] == code, (no, rows[no])
        grow = int(digital_twin.crop_grow_minutes(code) or 0)
        assert rows[no]["mature_at"] == int(round(NOW)) + grow * 60
    assert any("精准补种" in line for line in runner.logs), runner.logs


def test_gate21h_crop_switch_failure_backs_off_no_zero_second_wake(env, tmp_path):
    uid = _insert_user("g21h-switch-fail@example.com")
    for no in range(1, 4):
        _set_plot(uid, no, "empty")
    _seed_growing(uid, range(4, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("empty", None)], select_mode="fail")
    runner.plot_crop_plan = {1: "C02", 2: "C02", 3: "C02"}
    runner.clock_ref["t"] = NOW
    _engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0), runner.logs
    assert runner.select_crop_calls == ["C02"]
    assert any("混种切花失败" in line and "退避 60 秒" in line for line in runner.logs), runner.logs
    assert any("严禁 0 秒唤醒" in line for line in runner.logs), runner.logs
    assert runner.observed_maturity_at is not None
    assert float(runner.observed_maturity_at) >= NOW + 55, runner.observed_maturity_at
    assert float(runner._blueprint_remaining_seconds or 0) >= 55
    rows = _rows_by_no(uid)
    for no in range(1, 4):
        assert rows[no]["state"] == "empty", no


# ================================================================ 3) 订单重排 + 气泡兜底
class _OrderLayout:
    def point(self, x, y):
        return (x, y)


class _OrderVision:
    PANEL_VIEWS = {"stage1", "stage2", "stage3"}

    def __init__(self, *, lines, submits, bubbles=None):
        self.lines = lines
        self.submits = submits
        self.bubbles = bubbles or {}
        self.evidence = {}
        self.last_title = None

    def frame(self, image):
        return image

    def panel(self, key):
        return key in self.PANEL_VIEWS

    def panel_layout(self, key):
        return _OrderLayout() if self.panel(key) else None

    def close(self, key):
        return CLOSE_BOX if self.panel(key) else None

    def home_layout(self, key):
        return ((0, 0, 10, 10), (20, 20, 30, 30)) if key == "home" else None

    def garden_entry(self, key):
        return ENTRY_BOX if key == "home" else None

    def entry(self, key):
        return None

    def timer_digit_lines(self, key):
        return list(self.lines.get(key, []))

    def submit_buttons(self, key):
        return list(self.submits.get(key, []))

    def bubble(self, frame):
        return self.bubbles.get(frame, (None, None))


class _OrderRunner:
    def __init__(self, uid, data_dir, state, *, texts, on_click=None):
        self.owner_user_id = uid
        self.data = Path(data_dir)
        self.state = state
        self.texts = list(texts)
        self.ocr_calls = []
        self.logs = []
        self.clicks = []
        self.waits = []
        self.on_click = on_click
        self.device = SimpleNamespace(screen_size=None, recognize=self._recognize)

    def _recognize(self, image, name, **kwargs):
        self.ocr_calls.append((name, kwargs, getattr(image, "size", None)))
        if not self.texts:
            raise AssertionError("意外的真实 OCR 调用")
        return self.texts.pop(0)

    def log(self, text):
        self.logs.append(str(text))

    def click(self, pos, reference=None):
        point = (int(pos[0]), int(pos[1]))
        self.clicks.append(point)
        if self.on_click:
            self.on_click(point, self, self.state)

    def wait(self, seconds):
        self.waits.append(seconds)

    def screenshot(self):
        return self.state["view"]


def _new_orders(runner, vision):
    orders = go.GardenOrders.__new__(go.GardenOrders)
    orders.runner = runner
    orders.vision = vision
    orders.publish = runner.log
    orders.scroll_speed = 500
    orders.count = None
    orders.due = 0.0
    orders.order_deadlines = []
    orders.uncertain_submission = False
    orders.last_image = None
    orders.last_frame = None
    orders.scroll_failure = None
    orders._twin_wake_wall = None
    orders.last_submitted = 0
    orders.cache = runner.data / "garden_orders_cache.json"
    return orders


def _attach_timer_stub(orders, runner):
    def fake_read(_frame, box):
        text = runner.texts.pop(0)
        runner.ocr_calls.append(("stub", tuple(box)))
        match = go.parse_order_timer(text)
        if match is None:
            raise go.OrderViewUnavailable(f"倒计时读不清：{text!r}")
        hours, minutes, seconds = match
        return hours * 3600 + minutes * 60 + seconds, f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    orders.read_slot_timer = fake_read


def _line(y: int) -> dict[str, Any]:
    box = (516, y - 22, 739, y + 22)
    return {"box": box, "y": y}


def _submit_item(y: int) -> dict[str, Any]:
    box = (600, y - 48, 912, y + 48)
    return {"box": box, "center": (756, y), "score": 0.96}


def _seed_slots(uid, entries):
    for slot_no, (status, ready_at) in entries.items():
        digital_twin.upsert_order_slot(uid, slot_no, {
            "status": status, "ready_at": ready_at, "slot_box_json": {"seed": True}})


def test_gate21h_order_reorder_loop_submits_all_without_false_shortage(env):
    uid = _insert_user("g21h-order-reorder@example.com")
    now = int(time.time())
    _seed_slots(uid, {
        1: ("ready", now), 2: ("ready", now), 3: ("refreshing", now + 3600),
        4: ("refreshing", now + 3601), 5: ("refreshing", now + 3602),
    })
    state = {"view": "stage1"}
    texts = ["00:10:00", "00:20:00", "00:30:00", "00:40:00", "00:50:00"]
    first_ready = (756, 874)
    second_ready = (756, 1189)

    def on_click(point, _runner, state_obj):
        if point == CLOSE_CENTER:
            state_obj["view"] = "home"
        elif state_obj["view"] == "stage1" and point == first_ready:
            # 提交第一个后列表重排：原位置浮出下一条绿色可提交按钮 + 新倒计时
            state_obj["view"] = "stage2"
        elif state_obj["view"] == "stage2" and point == second_ready:
            state_obj["view"] = "stage3"

    runner = _OrderRunner(uid, env, state, texts=texts, on_click=on_click)
    lines = {
        "stage1": [_line(1503), _line(1817), _line(2132)],
        "stage2": [_line(874), _line(1503), _line(1817), _line(2132)],
        "stage3": [_line(874), _line(1189), _line(1503), _line(1817), _line(2132)],
    }
    submits = {
        "stage1": [_submit_item(874), _submit_item(1189)],
        "stage2": [_submit_item(1189)],
        "stage3": [],
    }
    vision = _OrderVision(lines=lines, submits=submits)
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step("stage1", None, manual=False, can_submit=lambda: True) is True
    assert runner.clicks == [first_ready, second_ready, CLOSE_CENTER], runner.clicks
    assert orders.last_submitted == 2, orders.last_submitted
    slots = digital_twin.list_order_slots(uid)
    assert all(row["status"] == "refreshing" for row in slots), slots
    assert not any(row["status"] == "pending_crop" for row in slots)
    assert not any("等待作物" in line or "灰态" in line for line in runner.logs), runner.logs
    assert len(runner.ocr_calls) == 5
    assert any("安全上限" in line for line in runner.logs), runner.logs


def test_gate21h_home_bubble_green_check_triggers_patrol_when_ledger_cooling(env):
    uid = _insert_user("g21h-bubble@example.com")
    now = int(time.time())
    _seed_slots(uid, {
        1: ("refreshing", now + 3600), 2: ("refreshing", now + 3601),
        3: ("refreshing", now + 3602), 4: ("refreshing", now + 3603),
        5: ("refreshing", now + 3604),
    })
    state = {"view": "home_ready"}
    runner = _OrderRunner(uid, env, state, texts=[])
    vision = _OrderVision(lines={}, submits={}, bubbles={
        "home_ready": ("ready", (756, 1168)),
        "home_timer": ("timer", object()),
    })
    orders = _new_orders(runner, vision)
    assert orders.twin_bubble_ready("home_ready") is True
    assert orders.twin_bubble_ready("home_timer") is False
    assert orders.twin_bubble_ready(None) is False
    # 台账认为全在冷却，但主页气泡绿勾可提交 → 跳过时钟直判，立即进入巡检与提交
    assert orders._twin_clock_gate(uid, digital_twin, manual=False,
                                   now_wall=now, frame="home_ready") is False
    assert any("主页气泡显示绿勾可提交" in line and "立即触发订单巡检与提交" in line
               for line in runner.logs), runner.logs
    # 无绿勾时仍走后台时钟直判跳过开窗
    runner.logs.clear()
    assert orders._twin_clock_gate(uid, digital_twin, manual=False,
                                   now_wall=now, frame="home_timer") is True
    assert any("跳过开窗与气泡识别" in line for line in runner.logs), runner.logs


# ================================================================ 4) 人为失步 4 种纠偏分支
def test_gate21h_reconcile_expected_mature_actual_empty(env, tmp_path):
    uid = _insert_user("g21h-drift-empty@example.com")
    _set_plot(uid, 1, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    _seed_growing(uid, range(2, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("empty", None)], close_after=1)
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 1), runner.logs
    rows = _rows_by_no(uid)
    grow = int(digital_twin.crop_grow_minutes("C05") or 0)
    assert rows[1]["state"] == "growing" and rows[1]["crop_code"] == "C05"
    assert rows[1]["mature_at"] == int(round(NOW)) + grow * 60
    assert any("实际为空地" in line for line in runner.logs), runner.logs
    assert any("漂移自愈批量补种" in line for line in runner.logs), runner.logs
    assert engine.planted == 1


def test_gate21h_reconcile_expected_mature_actual_growing(env, tmp_path):
    uid = _insert_user("g21h-drift-growing@example.com")
    _set_plot(uid, 1, "mature", "C05", planted_at=int(NOW - 2000), mature_at=int(NOW))
    _seed_growing(uid, range(2, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("growing", 300)])
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0), runner.logs
    rows = _rows_by_no(uid)
    assert rows[1]["state"] == "growing" and rows[1]["mature_at"] == int(NOW + 300)
    assert rows[1]["data_source"] == "ocr_synced"
    assert any("漂移自愈" in line and "实际未成熟" in line for line in runner.logs), runner.logs
    assert not any("PlotResponseUnconfirmed" in line for line in runner.logs)
    assert float(runner.observed_maturity_at or 0) >= NOW + 295
    assert engine.planted == 0


def test_gate21h_reconcile_expected_empty_actual_mature(env, tmp_path):
    uid = _insert_user("g21h-sow-mature@example.com")
    _set_plot(uid, 1, "empty")
    _seed_growing(uid, range(2, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("mature", None), ("empty", None)],
                         close_after=1)
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (1, 1), runner.logs
    rows = _rows_by_no(uid)
    grow = int(digital_twin.crop_grow_minutes("C05") or 0)
    assert rows[1]["state"] == "growing" and rows[1]["crop_code"] == "C05"
    assert rows[1]["mature_at"] == int(round(NOW)) + grow * 60
    assert any("立即收获 1 次并置空" in line for line in runner.logs), runner.logs
    assert engine.harvested == 1 and engine.planted == 1
    assert runner.harvest_sent == 1 and runner.sow_sent == 1


def test_gate21h_reconcile_expected_empty_actual_growing(env, tmp_path):
    uid = _insert_user("g21h-sow-growing@example.com")
    _set_plot(uid, 1, "empty")
    _seed_growing(uid, range(2, 21))
    runner = _TwinRunner(tmp_path, uid, responses=[("growing", 420)])
    runner.clock_ref["t"] = NOW
    engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0), runner.logs
    rows = _rows_by_no(uid)
    assert rows[1]["state"] == "growing" and rows[1]["mature_at"] == int(NOW + 420)
    assert rows[1]["data_source"] == "ocr_synced"
    assert any("空地选点第 1 号地块实际未成熟" in line and "移出空地队列" in line
               for line in runner.logs), runner.logs
    assert not any("本轮不播种" in line for line in runner.logs), runner.logs
    assert float(runner.observed_maturity_at or 0) >= NOW + 415
    assert float(runner._blueprint_remaining_seconds or 0) >= 400
    assert engine.planted == 0 and runner.sow_sent == 0


# ================================================================ 5) 批次进度对齐
def _plots(*, empty_nos, growing=None):
    plots: list[dict[str, Any]] = []
    for no in empty_nos:
        plots.append({"plot_no": no, "is_unlocked": True, "state": "empty",
                      "crop_code": "", "mature_at": None})
    for no, mature_at in (growing or {}).items():
        plots.append({"plot_no": no, "is_unlocked": True, "state": "growing",
                      "crop_code": "C05", "mature_at": mature_at})
    return plots


def test_gate21h_batch_align_decision_thresholds():
    now = 1_800_000_000.0
    policy = {"batch_align_enabled": 1, "batch_align_max_wait_min": 15}
    # 低于阈值 → 停种等待，唤醒对齐到该批成熟时刻
    below = ps.batch_align_decision(policy, _plots(empty_nos=[1, 2, 3, 4],
                                                   growing={5: now + 300}), now)
    assert below["enabled"] is True and below["wait"] is True
    assert below["reason"] == "waiting_batch"
    assert below["wake_at"] == int(now + 300)
    assert below["delta_min"] == 5.0 and below["batch_plots"] == [5]
    assert below["max_wait_min"] == 15
    # 超出阈值 → 正常分批立即补种，不浪费空置时间
    above = ps.batch_align_decision(policy, _plots(empty_nos=[1, 2, 3, 4],
                                                   growing={5: now + 1200}), now)
    assert above["wait"] is False and above["reason"] == "exceeds_max_wait"
    assert above["delta_min"] == 20.0 and above["wake_at"] == int(now + 1200)
    # 边界：恰好等于阈值 → 等待
    edge = ps.batch_align_decision(policy, _plots(empty_nos=[1], growing={2: now + 900}), now)
    assert edge["wait"] is True and edge["delta_min"] == 15.0
    # 全部已解锁地块均为空地 → 永不等待，立即补种
    all_empty = ps.batch_align_decision(policy, _plots(empty_nos=[1, 2, 3]), now)
    assert all_empty["wait"] is False and all_empty["reason"] == "all_empty"
    # 开关关闭 / 最大等待为 0 → 不等待
    off = ps.batch_align_decision({"batch_align_enabled": 0}, _plots(
        empty_nos=[1], growing={2: now + 60}), now)
    assert off["wait"] is False and off["reason"] == "disabled"
    # Gate 21L：等待间隔固定 15 分钟（忽略传入 0，仍按 15 分钟判定等待）
    fixed = ps.batch_align_decision({"batch_align_enabled": 1,
                                     "batch_align_max_wait_min": 0},
                                    _plots(empty_nos=[1], growing={2: now + 60}), now)
    assert fixed["wait"] is True and fixed["max_wait_min"] == 15
    # 无空地 / 无生长中 → 不等待
    assert ps.batch_align_decision(policy, _plots(empty_nos=[]), now)["reason"] == "no_empty"
    assert ps.batch_align_decision(
        policy, _plots(empty_nos=[1], growing={2: now - 10}), now)["reason"] == "no_growing"


def test_gate21h_batch_align_engine_waits_or_sows(env, tmp_path):
    uid = _insert_user("g21h-align-wait@example.com")
    for no in range(1, 5):
        _set_plot(uid, no, "empty")
    _seed_growing(uid, range(5, 21))
    _set_plot(uid, 5, "growing", "C05", planted_at=int(NOW - 60), mature_at=int(NOW + 300))
    planting_policy.update_policy(uid, {"batch_align_enabled": True,
                                       "batch_align_max_wait_min": 15})
    policy = planting_policy.get_policy(uid)
    assert policy["batch_align_enabled"] is True and policy["batch_align_max_wait_min"] == 15
    runner = _TwinRunner(tmp_path, uid, responses=[])
    runner.clock_ref["t"] = NOW
    _engine, (harvested, planted) = _run_engine(runner)
    assert (harvested, planted) == (0, 0), runner.logs
    assert runner.clicks == [] and runner.batches == []
    assert any("批次对齐" in line and "停种等待" in line for line in runner.logs), runner.logs
    assert runner.observed_maturity_at is not None
    assert NOW + 295 <= float(runner.observed_maturity_at) <= NOW + 305
    assert float(runner._blueprint_remaining_seconds or 0) >= 290
    rows = _rows_by_no(uid)
    for no in range(1, 5):
        assert rows[no]["state"] == "empty", no

    # 超出最大等待间隔 → 正常分批立即补种
    uid2 = _insert_user("g21h-align-sow@example.com")
    for no in range(1, 5):
        _set_plot(uid2, no, "empty")
    _seed_growing(uid2, range(5, 21))
    _set_plot(uid2, 5, "growing", "C05", planted_at=int(NOW - 60), mature_at=int(NOW + 1200))
    planting_policy.update_policy(uid2, {"batch_align_enabled": True,
                                        "batch_align_max_wait_min": 15})
    runner2 = _TwinRunner(tmp_path, uid2, responses=[("empty", None)], close_after=4)
    runner2.clock_ref["t"] = NOW
    _engine2, (_h2, planted2) = _run_engine(runner2)
    assert planted2 == 4, runner2.logs
    assert not any("停种等待" in line for line in runner2.logs), runner2.logs
    rows2 = _rows_by_no(uid2)
    for no in range(1, 5):
        assert rows2[no]["state"] == "growing" and rows2[no]["crop_code"] == "C05"


# ================================================================ 6) DB v24 + reserve_action + API
def _crop(code: str, name: str, minutes: int, *, unlocked: bool = True,
          current_tier: int = 1, harvested: int = 0, stock: int = 0,
          reserve: int = 0, reserve_action: str = "auto") -> dict[str, Any]:
    return {
        "crop_code": code, "name": name, "grow_minutes": minutes,
        "planet": "地球", "is_unlocked": unlocked, "current_tier": current_tier,
        "harvested_qty": harvested, "stock_qty": stock, "reserve_min_qty": reserve,
        "reserve_action": reserve_action,
        "stage_tiers": [{"tier": 1, "need_qty": 10, "exp": 5},
                        {"tier": 2, "need_qty": 30, "exp": 8}],
    }


def test_gate21h_v23_to_v24_migration_idempotent_and_compatible(env):
    uid = _insert_user("g21h-migrate@example.com")
    planting_policy.update_policy(uid, {"low_stock_action": "friend_harvest_first"})
    game_profile.update_profile_settings(uid, {"share_to_plaza": True})
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("ALTER TABLE crop_catalog DROP COLUMN reserve_action")
    raw.execute("ALTER TABLE user_game_profile DROP COLUMN share_to_plaza")
    raw.execute("ALTER TABLE user_planting_policy DROP COLUMN batch_align_enabled")
    raw.execute("ALTER TABLE user_planting_policy DROP COLUMN batch_align_max_wait_min")
    raw.execute("PRAGMA user_version = 23")
    raw.commit()
    raw.close()
    db.init()
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 28
    crop_cols = [row[1] for row in check.execute("PRAGMA table_info(crop_catalog)")]
    assert "reserve_action" in crop_cols and "stock_qty" in crop_cols and "reserve_min_qty" in crop_cols
    profile_cols = [row[1] for row in check.execute("PRAGMA table_info(user_game_profile)")]
    assert "share_to_plaza" in profile_cols
    policy_cols = [row[1] for row in check.execute("PRAGMA table_info(user_planting_policy)")]
    assert {"low_stock_action", "batch_align_enabled", "batch_align_max_wait_min"} <= set(policy_cols)
    assert check.execute(
        "SELECT reserve_action FROM crop_catalog WHERE crop_code='C01'").fetchone()[0] == "auto"
    assert check.execute(
        "SELECT share_to_plaza FROM user_game_profile WHERE user_id=?", (uid,)).fetchone()[0] == 0
    check.close()
    # 既有 low_stock_action 数据不丢；新字段默认值正确
    policy = planting_policy.get_policy(uid)
    assert policy["low_stock_action"] == "friend_harvest_first"
    assert policy["batch_align_enabled"] is False and policy["batch_align_max_wait_min"] == 15
    crops = digital_twin.list_crops()
    assert len(crops) == 18 and all(item["reserve_action"] == "auto" for item in crops)
    # 幂等再迁移不覆盖已保存值
    planting_policy.update_policy(uid, {"batch_align_enabled": True,
                                       "batch_align_max_wait_min": 30})
    planting_policy.update_crop_progress(uid, {"crop_code": "C01",
                                               "reserve_action": "friend_harvest"})
    db.init()
    policy2 = planting_policy.get_policy(uid)
    assert policy2["batch_align_enabled"] is True and policy2["batch_align_max_wait_min"] == 15
    assert next(item for item in planting_policy.crop_strategy_catalog()
                if item["crop_code"] == "C01")["reserve_action"] == "friend_harvest"


def test_gate21h_reserve_action_semantics_auto_plant_friend_harvest():
    crops = [
        _crop("C01", "黄色向日葵", 1, current_tier=2, stock=0, reserve=1,
              reserve_action="plant"),
        _crop("C02", "彩色向日葵", 3, current_tier=1, stock=0, reserve=1,
              reserve_action="friend_harvest"),
        _crop("C03", "白色初心蕊", 5, current_tier=1, stock=5, reserve=1,
              reserve_action="plant"),
    ]
    plots = [{"plot_no": 1, "is_unlocked": True, "state": "empty"},
             {"plot_no": 2, "is_unlocked": True, "state": "empty"},
             {"plot_no": 3, "is_unlocked": True, "state": "empty"}]
    now_dt = datetime(2026, 12, 28, 14, 0, tzinfo=SH)
    # 显式 plant / friend_harvest 覆盖全局 low_stock_action
    decision = ps.select_plot_crop_plan(
        {"mode": "single_crop", "low_stock_action": "none"}, crops, plots, "C03", now_dt)
    assert decision.reserve_counts == {"C01": 1}
    assert decision.plot_crop_plan[1] == "C01"
    assert all(decision.plot_crop_plan[no] == "C03" for no in (2, 3))
    friend = {item["crop_code"]: item for item in decision.friend_harvest_targets}
    assert set(friend) == {"C02"} and friend["C02"]["gap"] == 1
    assert decision.reserve_actions == {"C01": "plant", "C02": "friend_harvest"}
    targets = {item["crop_code"]: item for item in decision.low_stock_targets}
    assert targets["C02"]["reserve_action"] == "friend_harvest"
    # auto + 兼容旧 low_stock_action='plant_first' → 回落补种
    auto = [_crop("C01", "黄色向日葵", 1, current_tier=2, stock=0, reserve=1,
                  reserve_action="auto"),
            _crop("C03", "白色初心蕊", 5, current_tier=1)]
    legacy_plant = ps.select_plot_crop_plan(
        {"mode": "single_crop", "low_stock_action": "plant_first"},
        auto, plots[:1], "C03", now_dt)
    assert legacy_plant.reserve_counts == {"C01": 1}
    assert legacy_plant.friend_harvest_targets == ()
    # auto + 旧 low_stock_action='friend_harvest_first' → 仅入好友队列不占空地
    legacy_friend = ps.select_plot_crop_plan(
        {"mode": "single_crop", "low_stock_action": "friend_harvest_first"},
        [_crop("C01", "黄色向日葵", 1, current_tier=2, stock=0, reserve=1,
               reserve_action="auto"),
         _crop("C03", "白色初心蕊", 5, current_tier=1)],
        plots[:1], "C03", now_dt)
    assert legacy_friend.reserve_counts == {}
    assert legacy_friend.plot_crop_plan == {1: "C03"}
    assert [item["crop_code"] for item in legacy_friend.friend_harvest_targets] == ["C01"]
    # 预留好友采集探测钩子：available=True 时 auto 优先好友采集不占空地
    probe = ps.select_plot_crop_plan(
        {"mode": "single_crop", "low_stock_action": "plant_first",
         "friend_harvest_probe": {"available": True, "remaining": 3, "targets": ["C01"]}},
        [_crop("C01", "黄色向日葵", 1, current_tier=2, stock=0, reserve=1,
               reserve_action="auto"),
         _crop("C03", "白色初心蕊", 5, current_tier=1)],
        plots[:1], "C03", now_dt)
    assert probe.reserve_counts == {} and probe.plot_crop_plan == {1: "C03"}
    assert [item["crop_code"] for item in probe.friend_harvest_targets] == ["C01"]


def test_gate21h_db24_apis_and_log_limit_admin_only(env, client):
    uid = _insert_user("g21h-api@example.com")
    admin_uid = _insert_user("g21h-admin@example.com", role="admin")
    login = _client_as(client.app, uid)
    admin = _client_as(client.app, admin_uid)
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/twin/profile").status_code == 401
        assert anon.put("/api/v1/twin/crop-progress",
                        json={"crop_code": "C01", "reserve_action": "plant"}).status_code == 401

    # reserve_action：GET 列表 + PUT 校准（progress / crops/{code}）
    crops = login.get("/api/v1/twin/crops").json()
    assert crops["ok"] is True
    assert all(item["reserve_action"] == "auto" for item in crops["crops"])
    resp = login.put("/api/v1/twin/crop-progress", json={
        "crop_code": "C01", "reserve_action": "friend_harvest"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["crop"]["reserve_action"] == "friend_harvest"
    resp2 = login.put("/api/v1/twin/crops/C02", json={"reserve_action": "plant"})
    assert resp2.status_code == 200 and resp2.json()["crop"]["reserve_action"] == "plant"
    for bad in ("bogus", "", None, 1):
        bad_resp = login.put("/api/v1/twin/crop-progress",
                             json={"crop_code": "C01", "reserve_action": bad})
        assert bad_resp.status_code == 400, (bad, bad_resp.status_code)
    catalog = login.get("/api/v1/twin/crops").json()["crops"]
    by_code = {item["crop_code"]: item for item in catalog}
    assert by_code["C01"]["reserve_action"] == "friend_harvest"
    assert by_code["C02"]["reserve_action"] == "plant"

    # 策略接口：batch_align_enabled / batch_align_max_wait_min 读写与校验
    policy = login.get("/api/v1/twin/policy").json()["policy"]
    assert policy["batch_align_enabled"] is False and policy["batch_align_max_wait_min"] == 15
    saved = login.put("/api/v1/twin/policy", json={
        "batch_align_enabled": True, "batch_align_max_wait_min": 30})
    assert saved.status_code == 200, saved.text
    assert saved.json()["policy"]["batch_align_enabled"] is True
    assert saved.json()["policy"]["batch_align_max_wait_min"] == 15
    preview = login.post("/api/v1/twin/policy/preview", json={
        "batch_align_enabled": False, "batch_align_max_wait_min": 0}).json()
    assert preview["policy"]["batch_align_enabled"] is False
    assert preview["policy"]["batch_align_max_wait_min"] == 15
    for bad_payload in ({"batch_align_max_wait_min": -1},
                        {"batch_align_max_wait_min": 181},
                        {"batch_align_max_wait_min": True},
                        {"batch_align_max_wait_min": 1.5},
                        {"batch_align_max_wait_min": "abc"},
                        {"batch_align_enabled": "maybe"}):
        assert login.put("/api/v1/twin/policy", json=bad_payload).status_code == 400, bad_payload

    # 个人资料 share_to_plaza 读写
    profile = login.get("/api/v1/twin/profile").json()
    assert profile["share_to_plaza"] is False
    updated = login.put("/api/v1/twin/profile", json={"share_to_plaza": True})
    assert updated.status_code == 200, updated.text
    assert updated.json()["share_to_plaza"] is True
    assert login.get("/api/v1/twin/profile").json()["share_to_plaza"] is True
    patched = login.patch("/api/v1/twin/profile", json={"share_to_plaza": False})
    assert patched.status_code == 200 and patched.json()["share_to_plaza"] is False
    assert login.put("/api/v1/twin/profile",
                     json={"share_to_plaza": "maybe"}).status_code == 400
    assert login.put("/api/v1/twin/profile",
                     json={"unknown_field": 1}).status_code == 400

    # 日志条数上限：普通用户只读可查询，修改返回 403；管理员可改
    settings = login.get("/api/v1/settings/user").json()["settings"]
    assert settings["log_lines_limit"] == 500
    denied = login.patch("/api/v1/settings/user", json={"log_lines_limit": 1000})
    assert denied.status_code == 403, denied.text
    assert login.get("/api/v1/settings/user").json()["settings"]["log_lines_limit"] == 500
    logs = login.get("/api/v1/logs?cursor=0")
    assert logs.status_code == 200 and logs.json()["ok"] is True
    allowed = admin.patch("/api/v1/settings/user", json={"log_lines_limit": 1000})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["settings"]["log_lines_limit"] == 1000
    assert admin.patch("/api/v1/settings/user",
                       json={"log_lines_limit": 99}).status_code == 400
