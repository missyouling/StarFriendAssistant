"""Gate 21M：订单顶格排空 + 库存实时流水与人为介入校准 + 4h 顺路同步 + 自动种植页精简。

覆盖：
  1. 订单顶格循环排空：优先最上方、灰态行跳过后继续提交下方、补位 1.5s 等待、10 次安全上限、缺货不死循环；
  2. 同批 90s 合并唤醒 + 订单台账人为介入（ready→冷却 / 到期时间后跳 >180s）置位 stock_dirty；
  3. 提交前花种图标 + 数量 OCR 识别成功扣减库存、置信不足置位脏标记、库存下限不为负；
  4. 自家收获 / 好友采集 / 订单提交三路库存增减；地块漂移、订单介入、等待窗用户打开星空三类脏信号；
  5. 背包 4 小时顺路 + 脏标记 15 分钟重试 + OCR 千分位/空值不覆写 0 + 校准摘要；个人资料 4 小时与精确时间徽标；
  6. 保底接管前强制背包真值复核；订单巡检后统一唤醒重算忽略过期 <=0 旧值；OrderViewUnavailable 600/900 退避阶梯；
  7. 前端策略卡文案精简、单作物行顺序、花式种植间距 CSS 与同步时间/库存校准展示。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image
from sfa_web import config, db, device_guard, security
from sfa_web.adapter import runner as runner_module
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import garden_orders as go
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin, planting_policy
from sfa_web.services import game_profile as gp

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
NOW = 1_800_000_000
CLOSE_CENTER = (1050, 550)
STAR_BUNDLE = "com.atomicservice.6917586830203553346"


def _insert_user(email: str, *, role: str = "user") -> int:
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, ?, 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, role, "星海管理员" if role == "admin" else f"用户-{email[:6]}",
         version, stamp, stamp, stamp)))


# ================================================================ 订单假引擎
class _OrderLayout:
    def point(self, x, y):
        return (x, y)


class _OrderVision:
    PANEL_VIEWS = {"stageA", "stageB", "stageG"}

    def __init__(self, *, lines, submits):
        self.lines = lines
        self.submits = submits
        self.evidence = {}
        self.last_title = None

    def frame(self, image):
        return image

    def panel(self, key):
        return key in self.PANEL_VIEWS

    def panel_layout(self, key):
        return _OrderLayout() if self.panel(key) else None

    def close(self, key):
        return (1000, 500, 1100, 600) if self.panel(key) else None

    def home_layout(self, key):
        return ((0, 0, 10, 10), (20, 20, 30, 30)) if key == "home" else None

    def garden_entry(self, key):
        return None

    def entry(self, key):
        return None

    def timer_digit_lines(self, key):
        return list(self.lines.get(key, []))

    def submit_buttons(self, key):
        return list(self.submits.get(key, []))

    def bubble(self, frame):
        return (None, None)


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
    orders._twin_stalled_observations = []
    orders.cache = runner.data / "garden_orders_cache.json"
    return orders


def _line(y: int) -> dict:
    return {"box": (516, y - 22, 739, y + 22), "y": y}


def _submit_item(y: int) -> dict:
    box = (600, y - 48, 912, y + 48)
    return {"box": box, "center": (756, y), "score": 0.96}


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


def _seed_slots(uid, entries):
    for slot_no, (status, ready_at) in entries.items():
        digital_twin.upsert_order_slot(uid, slot_no, {
            "status": status, "ready_at": ready_at, "slot_box_json": {"seed": True}})


# ================================================================ 1) 订单顶格排空 / 灰态跳过
def test_gate21m_order_top_down_drain_skips_gray_and_submits_shifted(env):
    uid = _insert_user("g21m-order-drain@example.com")
    now = int(time.time())
    _seed_slots(uid, {
        1: ("ready", now), 2: ("ready", now), 3: ("refreshing", now + 3600),
        4: ("refreshing", now + 3601), 5: ("refreshing", now + 3602),
    })
    state = {"view": "stageA"}
    texts = ["00:10:00", "00:20:00", "00:30:00"]
    gray = (756, 874)
    good = (756, 1189)

    def on_click(point, _runner, state_obj):
        if point == CLOSE_CENTER:
            state_obj["view"] = "home"
        elif state_obj["view"] == "stageA" and point == gray:
            # 灰态/缺货行：点击后没有任何新倒计时，仍停留 stageA
            pass
        elif state_obj["view"] == "stageA" and point == good:
            # 下方可提交行提交成功：该行转为刷新中，顶部灰态行仍在
            state_obj["view"] = "stageB"

    runner = _OrderRunner(uid, env, state, texts=texts, on_click=on_click)
    lines = {
        "stageA": [_line(1503)],
        "stageB": [_line(1189), _line(1503), _line(1817)],
    }
    submits = {
        "stageA": [_submit_item(874), _submit_item(1189)],
        "stageB": [_submit_item(874)],
    }
    vision = _OrderVision(lines=lines, submits=submits)
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step("stageA", None, manual=False, can_submit=lambda: True) is True
    # 优先最上方：先点 874（灰态）→ 跳过并继续检查下方 → 点 1189 成功
    assert runner.clicks[:2] == [gray, good], runner.clicks
    assert any("跳过该行继续检查下方" in line for line in runner.logs), runner.logs
    assert any("安全上限 10 次" in line for line in runner.logs), runner.logs
    assert go.ORDER_SUBMIT_SAFETY_CAP == 10
    assert any(abs(wait - 1.5) < 1e-6 for wait in runner.waits), runner.waits
    assert orders.last_submitted == 1
    slots = {row["slot_no"]: row for row in digital_twin.list_order_slots(uid)}
    assert slots[1]["status"] == "pending_crop", slots
    assert slots[2]["status"] == "refreshing", slots
    assert not any("误判缺货" in line for line in runner.logs)


def test_gate21m_order_all_gray_rows_skipped_without_infinite_loop(env):
    uid = _insert_user("g21m-order-gray@example.com")
    now = int(time.time())
    _seed_slots(uid, {
        1: ("ready", now), 2: ("refreshing", now + 3600),
        3: ("refreshing", now + 3601), 4: ("refreshing", now + 3602),
        5: ("refreshing", now + 3603),
    })
    state = {"view": "stageG"}
    texts = ["00:10:00"]
    gray = (756, 874)

    def on_click(point, _runner, state_obj):
        if point == CLOSE_CENTER:
            state_obj["view"] = "home"

    runner = _OrderRunner(uid, env, state, texts=texts, on_click=on_click)
    vision = _OrderVision(lines={"stageG": [_line(1503)]},
                          submits={"stageG": [_submit_item(874)]})
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step("stageG", None, manual=False, can_submit=lambda: True) is True
    # 同一灰态坐标只点一次，绝不原地死循环重复点击
    assert runner.clicks.count(gray) == 1, runner.clicks
    assert any("跳过该行继续检查下方" in line for line in runner.logs), runner.logs
    slots = {row["slot_no"]: row for row in digital_twin.list_order_slots(uid)}
    assert slots[1]["status"] == "pending_crop", slots


# ================================================================ 2) 合并唤醒 + 人为介入脏信号
def test_gate21m_order_merged_wake_90s_and_intervention_dirty(env):
    fixed = NOW
    assert digital_twin.merged_wake_at(
        [fixed + 10, fixed + 99, fixed + 101], now=fixed) == fixed + 99 + 3
    assert digital_twin.merged_wake_at(
        [fixed + 10, fixed + 100], now=fixed) == fixed + 100 + 3

    uid = _insert_user("g21m-order-dirty@example.com")
    now = int(time.time())
    _seed_slots(uid, {1: ("ready", now), 2: ("refreshing", now + 100)})
    logs: list[str] = []
    runner = SimpleNamespace(log=logs.append)
    orders = go.GardenOrders.__new__(go.GardenOrders)
    orders.runner = runner
    orders.read_slot_timer = lambda _frame, _box: (600, "00:10:00")

    digital_twin.clear_stock_dirty(uid)
    obs1 = {"status": "refreshing", "y": 874, "timer_box": (1, 1, 2, 2)}
    orders._twin_process_slot(uid, digital_twin, 1, obs1, None, allow_submit=False)
    state = digital_twin.stock_dirty_state(uid)
    assert state["dirty"] is True and state["reason"] == "order_ready_to_cooldown", state

    digital_twin.clear_stock_dirty(uid)
    # 槽位 2 原到期 now+100，新读到 600 秒后（now+600）→ 后跳 >180 秒 → 人为介入
    obs2 = {"status": "refreshing", "y": 1189, "timer_box": (1, 1, 2, 2)}
    orders._twin_process_slot(uid, digital_twin, 2, obs2, None, allow_submit=False)
    state = digital_twin.stock_dirty_state(uid)
    assert state["dirty"] is True and state["reason"] == "order_time_jump", state
    assert any("人为介入" in line for line in logs), logs


# ================================================================ 3) 提交前识别花种+数量并扣减
def _real_orders(tmp_path):
    logs: list[str] = []
    texts = {"value": "7549/9"}
    device = SimpleNamespace(device="fake-order-device", screen_size=(1280, 2832),
                             recognize=lambda image, name, **kw: texts["value"])
    runner = SimpleNamespace(data=Path(tmp_path), device=device, log=logs.append,
                             owner_user_id=0)
    vision = go.OrderVision(WEB / "assets" / "orders",
                            icons=SimpleNamespace(device=device))
    orders = go.GardenOrders.__new__(go.GardenOrders)
    orders.runner = runner
    orders.vision = vision
    orders.publish = logs.append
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
    orders.cache = Path(tmp_path) / "orders_cache.json"
    return orders, texts, logs


def _frame_with_icons(codes, boxes):
    frame = np.zeros((2832, 1280, 3), dtype=np.uint8)
    frame[:, :] = (120, 160, 200)
    for code, (x, y) in zip(codes, boxes, strict=True):
        icon = np.asarray(Image.open(WEB / "assets" / "crops" / f"{code}.png").convert("RGB"))
        frame[y:y + icon.shape[0], x:x + icon.shape[1]] = icon
    return frame


def test_gate21m_order_submit_recognizes_crop_qty_and_deducts_stock(env, tmp_path):
    uid = _insert_user("g21m-order-deduct@example.com")
    orders, texts, logs = _real_orders(tmp_path)
    db.ex("UPDATE crop_catalog SET stock_qty = 20 WHERE crop_code IN ('C01','C05')")
    frame = _frame_with_icons(["C01"], [(220, 780)])
    texts["value"] = "7549/9"
    req = orders._recognize_order_requirements(frame, 874)
    assert req["confident"] is True, req
    assert req["requirements"] == [{"crop_code": "C01", "qty": 9}], req
    orders._apply_order_stock_deduction(uid, 1, req)
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C01'")["stock_qty"]) == 11
    assert any("已扣减 C01×9" in line for line in logs), logs

    # 多花种 + 多数量按从左到右配对
    frame2 = _frame_with_icons(["C01", "C05"], [(200, 780), (400, 780)])
    texts["value"] = "7549/9 3656/2"
    req2 = orders._recognize_order_requirements(frame2, 874)
    assert req2["confident"] is True, req2
    assert req2["requirements"] == [
        {"crop_code": "C01", "qty": 9}, {"crop_code": "C05", "qty": 2}], req2

    # 识别置信不足（无图标/无数字）→ 不扣减，仅置位 stock_dirty
    digital_twin.clear_stock_dirty(uid)
    blank = np.zeros((2832, 1280, 3), dtype=np.uint8)
    texts["value"] = ""
    low = orders._recognize_order_requirements(blank, 874)
    assert low["confident"] is False
    before = int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C01'")["stock_qty"])
    orders._apply_order_stock_deduction(uid, 2, low)
    after = int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C01'")["stock_qty"])
    assert after == before
    state = digital_twin.stock_dirty_state(uid)
    assert state["dirty"] is True and state["reason"] == "order_submit_unknown"
    assert any("置信度不足" in line for line in logs), logs

    # 库存下限不为负：qty > stock 时扣到 0
    db.ex("UPDATE crop_catalog SET stock_qty = 2 WHERE crop_code='C05'")
    hook = digital_twin.on_order_submitted(uid, 3, crop_code="C05", qty=5)
    assert hook["deducted"] == 5 and hook["stock_qty"] == 0
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C05'")["stock_qty"]) == 0


# ================================================================ 4) 三路库存增减 + 三类人为介入
def test_gate21m_stock_flows_and_intervention_dirty_signals(env, monkeypatch):
    uid = _insert_user("g21m-stock-flows@example.com")
    digital_twin.ensure_plots(uid)
    db.ex("UPDATE crop_catalog SET stock_qty = 5 WHERE crop_code='C05'")
    digital_twin.update_plot(uid, 1, {"state": "growing", "crop_code": "C05",
                                      "data_source": "server_planted"})
    # 自家收获：只累加一次，重复调用不重复加
    first = digital_twin.mark_plots_harvested(uid, [1], now=NOW)
    assert first["harvested_by_crop"] == {"C05": 1}
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C05'")["stock_qty"]) == 6
    second = digital_twin.mark_plots_harvested(uid, [1], now=NOW + 1)
    assert second["harvested_total"] == 0
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C05'")["stock_qty"]) == 6

    # 好友采集：已知花种原子加库存，未知花种置位脏标记
    digital_twin.clear_stock_dirty(uid)
    added = digital_twin.apply_friend_harvest(uid, 3, "C05")
    assert added["added"] == 3
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code='C05'")["stock_qty"]) == 9
    unknown = digital_twin.apply_friend_harvest(uid, 2)
    assert unknown["stock_dirty"] is True
    state = digital_twin.stock_dirty_state(uid)
    assert state["dirty"] is True and state["reason"] == "friend_harvest_unknown_crop"
    source = (WEB / "farm_core" / "friend_harvest.py").read_text(encoding="utf-8")
    assert "apply_friend_harvest" in source

    # 信号 a：地块漂移自愈
    digital_twin.clear_stock_dirty(uid)
    digital_twin.mark_plot_drift(uid, 2, state="growing", crop_code="C05", now=int(time.time()))
    state = digital_twin.stock_dirty_state(uid)
    assert state["dirty"] is True and state["reason"] == "plot_drift"

    # 信号 c：等待窗（已关星空）探测到用户亲自打开鸿蒙星空
    uid2 = _insert_user("g21m-wait-star@example.com")
    digital_twin.clear_stock_dirty(uid2)
    logs: list[str] = []
    session = SimpleNamespace(waiting_star_closed=True, waiting_star_dirty_noted=False,
                              log=logs.append, phase="waiting", message="", wake_at=0,
                              stop=SimpleNamespace(is_set=lambda: False))
    monkeypatch.setattr(device_guard, "probe_device",
                        lambda device, star_bundle="": ("star", star_bundle))
    monkeypatch.setattr(device_guard, "wake_defer", lambda *a, **k: None)
    assert device_guard.wait_for_turn(SimpleNamespace(), uid2, STAR_BUNDLE, session) is True
    state2 = digital_twin.stock_dirty_state(uid2)
    assert state2["dirty"] is True and state2["reason"] == "wait_user_star"
    assert any("用户亲自打开过鸿蒙星空" in line for line in logs), logs


# ================================================================ 5) 背包 4h / 脏标记 15min / OCR 加固
class _FakeDevice:
    def __init__(self, overrides=None):
        self.calls: list[tuple] = []
        self.overrides = dict(overrides or {})

    def recognize(self, image, name, language="eng", psm="6", whitelist=None, **kw):
        self.calls.append((name, psm, language, whitelist, getattr(image, "size", None)))
        for prefix, text in self.overrides.items():
            if name.startswith(prefix):
                return text
        if name.startswith("bp_title"):
            return "我的背包"
        return ""


class _FakeEngine:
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


def _make_backpack_engine(uid, device, logs):
    garden = Image.new("RGB", (gp.REF_W, gp.REF_H), (30, 60, 40))
    panel = Image.new("RGB", (gp.REF_W, gp.REF_H), (235, 240, 248))
    runner = SimpleNamespace(owner_user_id=uid, device=device,
                             log=logs.append, wait=lambda seconds: None)
    return _FakeEngine(runner, [panel, garden]), garden, logs


def test_gate21m_backpack_4h_dirty_ocr_hardening_and_summary(env):
    uid = _insert_user("g21m-backpack@example.com")
    codes = bp.unlocked_crop_codes()
    assert len(codes) >= 3
    db.ex("UPDATE crop_catalog SET stock_qty = 77 WHERE crop_code = ?", (codes[0],))
    db.ex("UPDATE crop_catalog SET stock_qty = 5 WHERE crop_code = ?", (codes[1],))
    # 第 1 格空（不得覆写为 0），第 2 格千分位逗号
    device = _FakeDevice({
        "bp_stock_0_0": "", "bp_stock_0_1": "2,409",
        "bp_stock_0_2": "1,039",
    })
    logs: list[str] = []
    engine, garden, _ = _make_backpack_engine(uid, device, logs)
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result is not None and result["collected"] is True
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?",
                     (codes[0],))["stock_qty"]) == 77, "空识别不得覆写为 0"
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?",
                     (codes[1],))["stock_qty"]) == 2409
    assert result["skipped"] >= 1 and result["max_diff"] >= 2404
    assert bp.last_calibrated_at(uid) == NOW
    assert digital_twin.stock_dirty_state(uid)["dirty"] is False
    assert any("库存校准完成" in line and "最大差值" in line for line in logs), logs
    # 裁剪放大 2× 预处理尺寸明显大于原始 ROI
    assert bp.prepare_stock_number_image(Image.new("RGB", (40, 20), (255, 255, 255))).size[0] > 80

    # 4 小时内例行不重复；4 小时后自动重校准
    calls_before = len(device.calls)
    too_soon = bp.collect_if_due(engine, garden, now=NOW + 600)
    assert too_soon.get("skipped") is True and too_soon.get("reason") == "backpack_not_due"
    assert len(device.calls) == calls_before
    engine.shot_calls = 0
    device.overrides["bp_stock_0_1"] = "3,000"
    later = bp.collect_if_due(engine, garden, now=NOW + 4 * 3600 + 1)
    assert later["collected"] is True
    assert int(db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?",
                     (codes[1],))["stock_qty"]) == 3000
    last_ok = int(db.q1("SELECT backpack_synced_at FROM user_game_profile WHERE user_id = ?",
                        (uid,))["backpack_synced_at"])
    assert last_ok == NOW + 4 * 3600 + 1

    # 脏标记：15 分钟内（距上次成功）不触发；>=15 分钟自动顺路重校准
    digital_twin.mark_stock_dirty(uid, reason="test")
    dirty_soon = bp.collect_if_due(engine, garden, now=last_ok + 300)
    assert dirty_soon.get("skipped") is True
    engine.shot_calls = 0
    dirty_due = bp.collect_if_due(engine, garden, now=last_ok + 15 * 60 + 1)
    assert dirty_due["collected"] is True
    assert digital_twin.stock_dirty_state(uid)["dirty"] is False

    # 失败后 15 分钟节流，不每轮重复打扰
    uid2 = _insert_user("g21m-backpack-fail@example.com")
    bad = SimpleNamespace(calls=[], recognize=None)

    def _boom(image, name, **kw):
        raise RuntimeError("ocr crash")

    bad.recognize = _boom
    engine2, garden2, logs2 = _make_backpack_engine(uid2, bad, [])
    fail1 = bp.collect_if_due(engine2, garden2, now=NOW)
    assert fail1["collected"] is False
    calls_fail = len(bad.calls)
    fail2 = bp.collect_if_due(engine2, garden2, now=NOW + 300)
    assert fail2.get("skipped") is True and len(bad.calls) == calls_fail
    assert bp.last_calibrated_at(uid2) == 0


def test_gate21m_profile_4h_sync_and_exact_sync_label(env):
    uid = _insert_user("g21m-profile@example.com")
    logs: list[str] = []
    runner = SimpleNamespace(owner_user_id=uid, log=logs.append, wait=lambda s: None,
                             device=SimpleNamespace(recognize=lambda *a, **k: "ok"))
    engine = SimpleNamespace(runner=runner)
    image = Image.new("RGB", (gp.REF_W, gp.REF_H), (30, 60, 40))
    fields = {"game_nickname": "抹嘴", "star_id": "1113838907", "points": 3660}
    with (mock.patch.object(gp, "_open_profile_popup",
                            return_value=Image.new("RGB", (gp.REF_W, gp.REF_H))),
          mock.patch.object(gp, "_collect_fields", return_value=fields),
          mock.patch.object(gp, "_close_profile_popup", return_value=True)):
        first = gp.collect_if_due(engine, image, now=NOW)
        assert first is not None and first["collected"] is True
        saved = gp.get_profile(uid, now=NOW)
        assert saved["profile_synced_at"] == NOW
        assert re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}", saved["sync_label"]), saved["sync_label"]
        # 4 小时内跳过
        second = gp.collect_if_due(engine, image, now=NOW + 600)
        assert second.get("skipped") is True and second.get("reason") == "synced_recently"
        # 满 4 小时再次顺路同步
        third = gp.collect_if_due(engine, image, now=NOW + 4 * 3600 + 1)
        assert third is not None and third["collected"] is True
        assert gp.get_profile(uid, now=NOW + 4 * 3600 + 1)["profile_synced_at"] == NOW + 4 * 3600 + 1
    # 换年徽标补全年份
    cross = gp.get_profile(uid, now=NOW + 370 * 86400)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", cross["sync_label"]), cross["sync_label"]


# ================================================================ 6) 保底前真值复核 / 唤醒重算 / 退避阶梯
def test_gate21m_reserve_recheck_before_override_and_engine_hook(env, monkeypatch):
    uid = _insert_user("g21m-reserve-recheck@example.com")
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C08", "stock_qty": 0, "reserve_min_qty": 2,
        "reserve_action": "plant"})
    # 清掉 API 保存时立即写入的临时接管快照，模拟「准备切入接管前」状态
    db.ex("UPDATE user_planting_policy SET reserve_override_json = '{}' WHERE user_id = ?", (uid,))
    assert planting_policy.reserve_recheck_needed(uid) is True

    calls: list[str] = []

    def _recheck_fixes_stock():
        calls.append("recheck")
        planting_policy.update_crop_progress(uid, {"crop_code": "C08", "stock_qty": 10})
        return {"collected": True}

    res = planting_policy.reconcile_reserve_override(
        uid, trigger="test", backpack_recheck=_recheck_fixes_stock)
    assert res["active"] is False and res["entered"] is False
    assert calls == ["recheck"]
    assert planting_policy.get_policy(uid)["reserve_override"] == {}
    assert planting_policy.reserve_recheck_needed(uid) is False

    # 真值复核后仍不足 → 正常进入保底接管
    uid2 = _insert_user("g21m-reserve-recheck2@example.com")
    planting_policy.update_crop_progress(uid2, {
        "crop_code": "C08", "stock_qty": 0, "reserve_min_qty": 2,
        "reserve_action": "plant"})
    db.ex("UPDATE user_planting_policy SET reserve_override_json = '{}' WHERE user_id = ?", (uid2,))
    res2 = planting_policy.reconcile_reserve_override(
        uid2, trigger="test", backpack_recheck=lambda: {"collected": True})
    assert res2["active"] is True and res2["entered"] is True
    assert planting_policy.get_policy(uid2)["reserve_override"]["active"] is True

    # 蓝图引擎策略规划前调用背包真值复核（保底接管前强制复核）
    assert planting_policy.reserve_recheck_needed(uid2) is False  # 已接管不再重复扫描
    uid3 = _insert_user("g21m-reserve-recheck3@example.com")
    planting_policy.update_crop_progress(uid3, {
        "crop_code": "C08", "stock_qty": 0, "reserve_min_qty": 2,
        "reserve_action": "plant"})
    db.ex("UPDATE user_planting_policy SET reserve_override_json = '{}' WHERE user_id = ?", (uid3,))
    rechecked: list[str] = []

    def fake_collect_now(engine, image, *, now=None, reason="force"):
        rechecked.append(reason)
        return {"collected": True, "summary": "C08=5"}

    monkeypatch.setattr(bp, "collect_now", fake_collect_now)

    class _FakeTwin:
        _twin_uid = uid3
        runner = SimpleNamespace(owner_user_id=uid3)
        _twin_last_image = Image.new("RGB", (gp.REF_W, gp.REF_H))

        def _say(self, text):
            pass

        def _default_twin_crop_code(self):
            return "C01"

    fake = _FakeTwin()
    fake._backpack_truth_recheck = (
        lambda image, now, reason="": be.BlueprintEngine._backpack_truth_recheck(
            fake, image, now, reason=reason))
    be.BlueprintEngine._plan_strategy_for_rows(fake, [], NOW)
    assert rechecked == ["reserve_recheck"]
    source = (WEB / "farm_core" / "blueprint_engine.py").read_text(encoding="utf-8")
    assert "reserve_recheck_needed" in source and "backpack_recheck=" in source


def test_gate21m_unified_wake_after_order_and_backoff_ladder():
    now = 1_900_000_000.0

    def runner(observed):
        return SimpleNamespace(observed_maturity_at=observed)

    orders = SimpleNamespace(_twin_wake_wall=now + 120)
    # 过期 <=0 的旧 observed_maturity_at 不得导致立即再进园，应取订单未来唤醒
    wait, reason = runner_module.recompute_unified_wait(runner(0), orders, 3600, now=now)
    assert reason == "order" and 119 <= wait <= 121, (wait, reason)
    wait, reason = runner_module.recompute_unified_wait(
        runner(now - 30), SimpleNamespace(_twin_wake_wall=None,
                                          next_deadline_in=lambda: 120.0),
        3600, now=now)
    assert reason == "order" and 119 <= wait <= 121, (wait, reason)
    # 地块更早则取地块
    wait, reason = runner_module.recompute_unified_wait(
        runner(now + 50), orders, 3600, now=now)
    assert reason == "crop" and 49 <= wait <= 51, (wait, reason)
    # 两者都无有效未来时间 → 回退 fallback
    wait, reason = runner_module.recompute_unified_wait(
        runner(None), SimpleNamespace(_twin_wake_wall=None, next_deadline_in=lambda: None),
        3600, now=now)
    assert reason == "crop" and wait == 3600

    # 退避阶梯：连续 >=3 次拉长 600 → 900，且不超过作物成熟唤醒
    assert runner_module.order_view_backoff_seconds(2, None) == 300.0
    assert runner_module.order_view_backoff_seconds(3, None) == 600.0
    assert runner_module.order_view_backoff_seconds(4, None) == 900.0
    assert runner_module.order_view_backoff_seconds(5, None) == 900.0
    assert runner_module.order_view_backoff_seconds(4, 3600.0) == 900.0
    capped = runner_module.order_view_backoff_seconds(4, 120.0)
    assert 60.0 < capped <= 120.0


# ================================================================ 7) 前端文案 / 间距 / 展示
def test_gate21m_farm_ui_copy_layout_spacing_and_sync_display(env, client):
    uid = _insert_user("g21m-ui@example.com")
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    from fastapi.testclient import TestClient

    login = TestClient(client.app)
    login.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    html = login.get("/app/farm").text
    js = (STATIC / "farm.js").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")

    # 单作物行顺序：循环作物 | 成熟时间 | 单作物种植开关（行尾）
    single = html[html.index('id="strategySingleRow"'):html.index('id="strategyPlans"')]
    assert single.index('id="f-crop"') < single.index('id="f-minutes"') < \
        single.index('id="strategySingleToggle"')
    assert "单作物种植" in single
    # 推荐方案小标题仅保留「推荐方案」，无旧提示与右侧作物徽标
    rec_head = html[html.index('class="strategy-recommend-head"'):html.index('id="strategyPlanGrid"')]
    assert "推荐方案" in rec_head
    assert "点击方案卡即生效" not in rec_head and "seed-state" not in html
    assert 'id="strategyRecommendHint"' not in html
    # 实时排行标题与副标题精简
    assert "极速升阶实时排行（已过滤满阶作物）" not in html
    assert "极速升阶实时排行" in html
    assert "本次分配" not in js
    # 进度区域头部展示库存校准时间
    assert 'id="strategyStockSync"' in html
    assert "库存已校准" in js and "renderStockSyncLabel" in js
    # 个人资料徽标展示精确同步时间
    assert "最近同步" in js and "sync_label" in js
    # 手风琴/顶栏简称
    for token in ("fast_leveling: '极速升阶'", "day_night: '昼夜平衡'",
                  "long_cycle: '长效省电'"):
        assert token in js, f"farm.js 缺少简称 {token}"

    # 后端推荐方案标题与要点精简
    crops = planting_policy.crop_strategy_catalog()
    plots = [{"plot_no": no, "is_unlocked": no <= 20, "state": "empty", "crop_code": ""}
             for no in range(1, 25)]
    plans = ps.generate_recommended_plans(
        crops, plots, {"unlocked_plots": 20}, {},
        now_dt=ps.coerce_now_dt(NOW))
    by_key = {plan.key: plan for plan in plans}
    assert [by_key[key].title for key in ("fast_leveling", "day_night", "long_cycle")] == \
        ["极速升阶", "昼夜平衡", "长效省电"]
    fast_text = " ".join(by_key["fast_leveling"].bullets)
    for removed in ("分钟/轮", "主种满田后自动接续，零溢出", "24 小时全速冲级"):
        assert removed not in fast_text, f"极速升阶要点仍含 {removed}"
    day_text = " ".join(by_key["day_night"].bullets)
    for removed in ("次唤醒）", "每晚约", "分钟/轮"):
        assert removed not in day_text, f"昼夜平衡要点仍含 {removed}"
    assert "白天：" in day_text and "夜间：" in day_text

    # 花式种植垂直间距 CSS（工具行-画板 13px，画板-花篮 / 花篮-操作 15px，花篮 gap 8px）
    section = css[css.index("Gate 21M · 自动种植页精简与花式间距修复"):]
    assert ".farm-j .strategy-fancy-head { margin-bottom: 13px; }" in section
    assert ".farm-j .strategy-board-wrap { margin-bottom: 15px; }" in section
    assert "margin: 15px 0;" in section and "gap: 8px;" in section
    assert ".farm-j .strategy-single-toggle" in section
    assert "justify-content: flex-end" in section
