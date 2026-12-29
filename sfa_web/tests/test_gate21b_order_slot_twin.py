"""Gate 21B：花园订单多槽位数字孪生（弹窗倒计时入库 + 后台时钟 + 合并唤醒 + 提交回读）。

覆盖：
  1. 槽位数量公式边界（0/2/4/6/8/10/11/12/13/15 → 0/1/2/3/4/5/5/5/6/6）；
  2. 真机 15:07 订单弹窗夹具：标题/关闭按钮/5 槽倒计时坐标与 01:49:01~04:07:12 精准解析；
  3. 后台时钟免开窗快路径（0 截图 / 0 OCR / 0 点击）与同批合并唤醒；
  4. 冷启动开窗逐槽入库、第 6 槽补扫、提交成功回读新倒计时、缺花 pending_crop 退避；
  5. 跨主题入口不依赖主界面订单气泡（雪景主页实测）；
  6. GET /api/v1/twin/orders 用户隔离/字段/槽位数动态变化 + Web 双主题卡片契约。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.adapter import runner as runner_module
from sfa_web.farm_core import garden_orders as go
from sfa_web.services import digital_twin

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
ORDER_ASSETS = WEB / "assets" / "orders"
MODAL_FIXTURE = FIXTURES / "order_modal_1507.jpg"
ENTRY_BOX = (100, 150, 220, 210)
CLOSE_BOX = (1000, 500, 1100, 600)
ENTRY_CENTER = (160, 180)
CLOSE_CENTER = (1050, 550)
SUBMIT_BOX = (600, 1120, 912, 1216)
SUBMIT_CENTER = (756, 1168)
LINES_5 = [
    {"box": (516, 852, 731, 896), "y": 874},
    {"box": (516, 1167, 739, 1211), "y": 1189},
    {"box": (516, 1481, 742, 1525), "y": 1503},
    {"box": (516, 1796, 739, 1839), "y": 1817},
    {"box": (516, 2110, 739, 2154), "y": 2132},
]
TIMES_5 = ["01:49:01", "01:49:02", "01:49:04", "04:11:53", "04:07:12"]
SECONDS_5 = [6541, 6542, 6544, 15113, 14832]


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


# ================================================================ 1) 公式与合并窗口
def test_unlocked_order_slot_count_boundaries():
    cases = {0: 0, 1: 0, 2: 1, 4: 2, 6: 3, 8: 4, 10: 5, 11: 5, 12: 5, 13: 6, 15: 6}
    for unlocked, expected in cases.items():
        assert digital_twin.unlocked_order_slot_count(unlocked) == expected, unlocked
        assert go.unlocked_order_slot_count(unlocked) == expected, unlocked
    try:
        digital_twin.unlocked_order_slot_count(True)
    except ValueError:
        pass
    else:
        raise AssertionError("bool 不应作为已解锁作物数")


def test_merged_wake_window_clusters_same_batch():
    now = 1_800_000_000
    # 01:49:01 / 01:49:02 / 01:49:04 与 04:07:12 / 04:11:53：前 3 个合并到 01:49:04 + 3 = 01:49:07
    times = [now + 6541, now + 6542, now + 6544, now + 14832, now + 15113]
    wake = digital_twin.merged_wake_at(times, now=now)
    assert wake == now + 6544 + 3 == now + 6547
    assert go.merged_wake_at(times, now=now) == wake
    # Gate 21M：90 秒窗口含边界：+100 恰好并入（+100+3），+101 不并入
    assert digital_twin.merged_wake_at([now + 10, now + 100], now=now) == now + 103
    assert digital_twin.merged_wake_at([now + 10, now + 101], now=now) == now + 13
    assert digital_twin.merged_wake_at([now - 5, now], now=now) is None


# ================================================================ 2) 真机 15:07 弹窗实测解析
class _OcrDevice:
    def __init__(self, texts):
        self.texts = list(texts)
        self.calls = []

    def recognize(self, image, name, **kwargs):
        self.calls.append((image, name, kwargs))
        if not self.texts:
            raise AssertionError("意外的 OCR 调用")
        return self.texts.pop(0)


def _orders_with_device(device):
    orders = go.GardenOrders.__new__(go.GardenOrders)
    orders.runner = SimpleNamespace(device=device, log=lambda text: None)
    orders.vision = None
    orders.cache = Path("/tmp/unused_orders_cache.json")
    orders.count = None
    orders.due = 0.0
    orders.order_deadlines = []
    orders.scroll_speed = 500
    return orders


def test_real_order_modal_fixture_layout_and_five_slot_timers():
    with Image.open(MODAL_FIXTURE) as source:
        frame = go.OrderVision.frame(source.convert("RGB"))
    vision = go.OrderVision(ORDER_ASSETS)
    layout = vision.panel_layout(frame)
    assert layout is not None
    title_center = ((layout.title[0] + layout.title[2]) // 2,
                    (layout.title[1] + layout.title[3]) // 2)
    assert abs(title_center[0] - 634) <= 4 and abs(title_center[1] - 532) <= 4, title_center
    assert layout.close is not None
    assert 1035 <= layout.close[0] <= 1045 and 548 <= layout.close[1] <= 558, layout.close

    lines = vision.timer_digit_lines(frame)
    assert len(lines) == 5, lines
    assert [line["box"][1] for line in lines] == [852, 1167, 1481, 1796, 2110]
    for left, top, right, bottom in (line["box"] for line in lines):
        assert 512 <= left <= 520 and 725 <= right <= 746
        assert 36 <= bottom - top <= 48
    mask = go.timer_digit_mask(frame[852:897, 516:732])
    assert int(mask.sum()) >= 1200, "亮青数字掩膜必须干净命中"

    device = _OcrDevice(list(TIMES_5))
    orders = _orders_with_device(device)
    parsed = [orders.read_slot_timer(frame, line["box"]) for line in lines]
    assert [seconds for seconds, _text in parsed] == SECONDS_5
    assert [text for _seconds, text in parsed] == TIMES_5
    assert len(device.calls) == 5
    for image, name, kwargs in device.calls:
        assert name == "garden_order_slot_timer"
        assert kwargs == {"psm": "7", "whitelist": "0123456789:"}
        assert image.mode == "L" and image.size[0] >= 60 and image.size[1] >= 50

    # 首次 OCR 失明时自动走 Otsu 兜底，仍能精准读回 01:49:01
    fallback_device = _OcrDevice(["not-a-time", "01:49:01"])
    fallback_orders = _orders_with_device(fallback_device)
    seconds, text = fallback_orders.read_slot_timer(frame, lines[0]["box"])
    assert (seconds, text) == (6541, "01:49:01") and len(fallback_device.calls) == 2
    # 连续两次失败按未确认处理，绝不猜值
    bad_orders = _orders_with_device(_OcrDevice(["99:99:99", "??"]))
    with pytest.raises(go.OrderViewUnavailable):
        bad_orders.read_slot_timer(frame, lines[0]["box"])


def test_garden_entry_cross_theme_without_bubble(monkeypatch):
    with Image.open(FIXTURES / "snow_garden_home_0815.jpg") as source:
        frame = go.OrderVision.frame(source.convert("RGB"))
    vision = go.OrderVision(ORDER_ASSETS)
    monkeypatch.setattr(vision, "bubble", lambda _frame: (_ for _ in ()).throw(
        AssertionError("Gate 21B 入口定位不得依赖主界面订单气泡")))
    box = vision.garden_entry(frame)
    assert box is not None
    center = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
    assert abs(center[0] - 828) <= 12 and abs(center[1] - 1228) <= 12, (box, center)


# ================================================================ 3) 流程测试桩
class _Layout:
    def point(self, x, y):
        return (x, y)


class _FlowVision:
    PANEL_VIEWS = {"modal", "after_submit", "after_submit_missing", "scrolled"}

    def __init__(self, *, lines, submits=None):
        self.lines = lines
        self.submits = submits or {}
        self.evidence = {}
        self.last_title = None

    def frame(self, image):
        return image

    def panel(self, key):
        return key in self.PANEL_VIEWS

    def panel_layout(self, key):
        return _Layout() if self.panel(key) else None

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


class _FlowRunner:
    def __init__(self, uid, data_dir, state, *, texts, on_click=None, on_swipe=None):
        self.owner_user_id = uid
        self.data = Path(data_dir)
        self.state = state
        self.texts = list(texts)
        self.ocr_calls = []
        self.logs = []
        self.clicks = []
        self.swipes = []
        self.waits = []
        self.screenshots = 0
        self.on_click = on_click
        self.on_swipe = on_swipe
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

    def swipe(self, start, end, speed, reference=None):
        self.swipes.append((tuple(start), tuple(end), speed))
        if self.on_swipe:
            self.on_swipe(start, end, self.state)

    def wait(self, seconds):
        self.waits.append(seconds)

    def screenshot(self):
        self.screenshots += 1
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


def _click_handler(after_view="after_submit"):
    def handle(point, _runner, state):
        if point == ENTRY_CENTER:
            state["view"] = "modal"
        elif point == CLOSE_CENTER:
            state["view"] = "home"
        elif point == SUBMIT_CENTER:
            state["view"] = after_view
    return handle


def _seed_slots(uid, entries):
    for slot_no, (status, ready_at) in entries.items():
        digital_twin.upsert_order_slot(uid, slot_no, {
            "status": status, "ready_at": ready_at, "slot_box_json": {"seed": True}})


# ================================================================ 4) 后台时钟免开窗
def test_background_clock_skips_modal_open_and_ocr(env):
    uid = _insert_user("g21b-clock@example.com")
    now = int(time.time())
    _seed_slots(uid, {
        1: ("refreshing", now + 100),
        2: ("refreshing", now + 101),
        3: ("refreshing", now + 103),
        4: ("refreshing", now + 2000),
        5: ("refreshing", now + 2100),
    })
    state = {"view": "home"}
    runner = _FlowRunner(uid, env, state, texts=[])

    def forbidden(*args, **kwargs):
        raise AssertionError("后台时钟未到期时严禁截图/点击/滑动")

    runner.click = forbidden
    runner.swipe = forbidden
    runner.screenshot = forbidden
    orders = _new_orders(runner, _FlowVision(lines={}))
    assert orders.step(None, None, manual=False, can_submit=lambda: True) is True
    assert runner.logs and any("跳过开窗与气泡识别" in line for line in runner.logs), runner.logs
    assert int(orders._twin_wake_wall) == now + 103 + 3
    remaining = orders.next_deadline_in()
    assert 95 <= remaining <= 110, remaining
    assert orders.due > time.monotonic() + 90
    # 未到期期间 runner 的 service_orders 直接按 due 返回，不再触发任何识别
    assert runner.clicks == [] and runner.ocr_calls == []


# ================================================================ 5) 冷启动开窗 5 槽入库
def test_twin_cold_start_opens_modal_and_persists_five_slots(env):
    uid = _insert_user("g21b-cold@example.com")
    state = {"view": "home"}
    runner = _FlowRunner(uid, env, state, texts=list(TIMES_5), on_click=_click_handler())
    vision = _FlowVision(lines={"modal": LINES_5})
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step(None, None, manual=False, can_submit=lambda: True) is True

    assert runner.clicks == [ENTRY_CENTER, CLOSE_CENTER]
    assert len(runner.ocr_calls) == 5
    assert runner.swipes == []
    slots = digital_twin.list_order_slots(uid)
    assert [row["slot_no"] for row in slots] == [1, 2, 3, 4, 5]
    assert all(row["status"] == "refreshing" for row in slots)
    base = slots[0]["ready_at"]
    for row, expected_delta in zip(slots, [0, 1, 3, 8572, 8291], strict=True):
        assert abs((row["ready_at"] - base) - expected_delta) <= 2, (row, base)
    for index, row in enumerate(slots):
        box = json.loads(row["slot_box_json"])
        assert box["ocr"] == TIMES_5[index]
        assert box["timer_box"] == list(LINES_5[index]["box"])
    assert any("订单槽位 1：刷新中，倒计时 01:49:01" in line for line in runner.logs), runner.logs
    # 01:49:01/02/04 三槽合并为单次唤醒 = 最晚 01:49:04 + 3 秒
    assert int(orders._twin_wake_wall) == max(row["ready_at"] for row in slots[:3]) + 3
    assert 6200 <= orders.next_deadline_in() <= 6600


def test_twin_sixth_slot_swipe_and_scan(env):
    uid = _insert_user("g21b-sixth@example.com")
    db.ex("UPDATE crop_catalog SET is_unlocked = 1 WHERE crop_code IN ('C12', 'C13')")
    assert digital_twin.order_slot_capacity() == 6
    state = {"view": "home"}
    times = list(TIMES_5) + ["02:00:00"]

    def on_swipe(_start, _end, state_obj):
        state_obj["view"] = "scrolled"

    runner = _FlowRunner(uid, env, state, texts=times, on_click=_click_handler(),
                         on_swipe=on_swipe)
    sixth_line = {"box": (516, 1880, 739, 1924), "y": 1902}
    vision = _FlowVision(lines={"modal": LINES_5, "scrolled": [sixth_line]})
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step(None, None, manual=False, can_submit=lambda: True) is True
    assert len(runner.swipes) == 1 and runner.swipes[0][2] == 500
    assert runner.clicks == [ENTRY_CENTER, CLOSE_CENTER]
    slots = digital_twin.list_order_slots(uid)
    assert len(slots) == 6 and slots[5]["status"] == "refreshing"
    box = json.loads(slots[5]["slot_box_json"])
    assert box["ocr"] == "02:00:00" and box["timer_box"] == list(sixth_line["box"])
    assert 655 <= slots[5]["ready_at"] - slots[0]["ready_at"] <= 663


# ================================================================ 6) 提交回读与缺花退避
def test_twin_submit_reads_back_new_countdown(env):
    uid = _insert_user("g21b-submit@example.com")
    now = int(time.time())
    _seed_slots(uid, {
        1: ("refreshing", now + 3600),
        2: ("ready", now),
        3: ("refreshing", now + 3601),
        4: ("refreshing", now + 7200),
        5: ("refreshing", now + 7300),
    })
    state = {"view": "modal"}
    texts = ["01:00:00", "00:10:00", "01:00:10", "01:00:20", "01:00:30"]
    runner = _FlowRunner(uid, env, state, texts=texts, on_click=_click_handler("after_submit"))
    submits = {"modal": [{"box": SUBMIT_BOX, "center": SUBMIT_CENTER, "score": 0.96}]}
    lines_ready = [line for line in LINES_5 if line["y"] != 1189]
    vision = _FlowVision(lines={"modal": lines_ready, "after_submit": LINES_5}, submits=submits)
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step(None, None, manual=False, can_submit=lambda: True) is True

    assert runner.clicks == [SUBMIT_CENTER, CLOSE_CENTER]
    assert orders.last_submitted == 1
    slots = digital_twin.list_order_slots(uid)
    assert slots[1]["status"] == "refreshing"
    assert abs(slots[1]["ready_at"] - (int(time.time()) + 600)) <= 8
    box = json.loads(slots[1]["slot_box_json"])
    assert box["submitted"] is True and box["ocr"] == "00:10:00"
    assert slots[0]["status"] == "refreshing"
    assert all(row["status"] == "refreshing" for row in slots)
    assert any("订单槽位 2：提交成功后回读到新倒计时 00:10:00" in line for line in runner.logs)


def test_twin_submit_without_crops_marks_pending_and_backs_off(env):
    uid = _insert_user("g21b-crop@example.com")
    now = int(time.time())
    _seed_slots(uid, {
        1: ("refreshing", now + 3600),
        2: ("ready", now),
        3: ("refreshing", now + 3601),
        4: ("refreshing", now + 7200),
        5: ("refreshing", now + 7300),
    })
    state = {"view": "modal"}
    texts = ["01:00:00", "01:00:10", "01:00:20", "01:00:30"]
    runner = _FlowRunner(uid, env, state, texts=texts,
                         on_click=_click_handler("after_submit_missing"))
    submits = {"modal": [{"box": SUBMIT_BOX, "center": SUBMIT_CENTER, "score": 0.96}]}
    lines_missing = [line for line in LINES_5 if line["y"] != 1189]
    vision = _FlowVision(lines={"modal": lines_missing, "after_submit_missing": lines_missing},
                         submits=submits)
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step(None, None, manual=False, can_submit=lambda: True) is True
    assert runner.clicks == [SUBMIT_CENTER, CLOSE_CENTER]
    slots = digital_twin.list_order_slots(uid)
    assert slots[1]["status"] == "pending_crop"
    assert abs(slots[1]["ready_at"] - (int(time.time()) + go.PENDING_CROP_BACKOFF_SECONDS)) <= 8
    box = json.loads(slots[1]["slot_box_json"])
    assert box["submitted"] is True and "回读" in box["retry_reason"]
    assert any("标记「等待作物」" in line and "15 分钟后重试" in line for line in runner.logs)
    # 退避 15 分钟而不是立刻重开窗：下一次 step 被后台时钟直判跳过
    clicks_before = list(runner.clicks)
    ocr_before = len(runner.ocr_calls)
    assert orders.step(None, None, manual=False, can_submit=lambda: True) is True
    assert runner.clicks == clicks_before and len(runner.ocr_calls) == ocr_before
    assert int(orders._twin_wake_wall) == slots[1]["ready_at"] + 3
    assert orders.next_deadline_in() > 850


# ================================================================ 7) 调度联动
def test_runner_postpone_and_twin_deadline_are_consistent():
    now_wall = time.time()
    orders = SimpleNamespace(due=0.0, order_deadlines=[time.monotonic() + 500],
                             _twin_wake_wall=now_wall + 50)
    runner_module.postpone_orders_due(orders, 30.0)
    assert orders._twin_wake_wall is None
    assert orders.due > time.monotonic() + 25
    # 仅有孪生时钟时 next_deadline_in 返回精确剩余
    twin_orders = go.GardenOrders.__new__(go.GardenOrders)
    twin_orders.order_deadlines = []
    twin_orders.due = 0.0
    twin_orders._twin_wake_wall = time.time() + 40
    assert 35 <= twin_orders.next_deadline_in() <= 41
    twin_orders._twin_wake_wall = None
    twin_orders.order_deadlines = [time.monotonic() + 20]
    assert 15 <= twin_orders.next_deadline_in() <= 21


# ================================================================ 8) API 与 Web 契约
def test_twin_orders_service_board_and_api_isolation(client):
    fixed_now = 1_800_000_000
    uid1 = _insert_user("g21b-api1@example.com")
    uid2 = _insert_user("g21b-api2@example.com")
    board = digital_twin.order_slot_board(uid1, now=fixed_now)
    assert board["expected_slots"] == 5 and board["unlocked_crop_count"] == 11
    assert len(board["slots"]) == 5
    assert all(slot["status"] == "unknown" and slot["status_label"] == "待同步"
               for slot in board["slots"])
    assert board["next_wake_at"] == fixed_now

    _seed_slots(uid1, {
        1: ("refreshing", fixed_now + 125),
        2: ("ready", fixed_now),
        3: ("pending_crop", fixed_now + 900),
        4: ("refreshing", fixed_now + 128),
        5: ("refreshing", fixed_now + 3000),
    })
    _seed_slots(uid2, {1: ("refreshing", fixed_now + 9999)})
    board = digital_twin.order_slot_board(uid1, now=fixed_now)
    by_no = {slot["slot_no"]: slot for slot in board["slots"]}
    assert by_no[1]["status_label"] == "刷新中" and by_no[1]["remaining_seconds"] == 125
    assert by_no[2]["status_label"] == "可提交" and by_no[2]["remaining_seconds"] == 0
    assert by_no[3]["status_label"] == "等待作物" and by_no[3]["remaining_seconds"] == 900
    assert board["next_wake_at"] == fixed_now  # ready 槽位立即到期
    # 槽位 2 转为刷新后：125/128 两槽同批合并 → 128 + 3
    digital_twin.upsert_order_slot(uid1, 2, {
        "status": "refreshing", "ready_at": fixed_now + 128})
    board = digital_twin.order_slot_board(uid1, now=fixed_now)
    assert board["next_wake_at"] == fixed_now + 128 + 3
    assert board["next_wake_in_seconds"] == 131
    assert board["slots"][0]["ready_at"] == fixed_now + 125
    assert all(slot["slot_no"] != 99 for slot in board["slots"])
    # 用户隔离：user1 的台账不受 user2 影响
    assert len(digital_twin.list_order_slots(uid2)) == 1

    login = _client_as(client.app, uid1)
    resp = login.get("/api/v1/twin/orders")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True and payload["user_id"] == uid1
    assert payload["expected_slots"] == 5 and len(payload["slots"]) == 5
    assert payload["slots"][1]["status"] == "refreshing"
    assert payload["slots"][1]["status_label"] == "刷新中"
    assert payload["slots"][1]["slot_no"] == 2
    assert "remaining_seconds" in payload["slots"][1] and "ready_at" in payload["slots"][1]
    assert payload["next_wake_at"] == fixed_now + 128 + 3
    assert payload["server_now"] > 0 and payload["merge_window_seconds"] == 90
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/twin/orders").status_code == 401

    # 13 种花解锁 → 6 槽位；API 自动补建第 6 槽
    db.ex("UPDATE crop_catalog SET is_unlocked = 1 WHERE crop_code IN ('C12', 'C13')")
    payload6 = login.get("/api/v1/twin/orders").json()
    assert payload6["unlocked_crop_count"] == 13 and payload6["expected_slots"] == 6
    assert [slot["slot_no"] for slot in payload6["slots"]] == [1, 2, 3, 4, 5, 6]
    assert payload6["slots"][5]["status"] == "unknown"


def test_order_twin_ui_card_dual_theme_and_no_native_dialogs(client):
    uid = _insert_user("g21b-ui@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    for marker in ('id="orderTwinCard"', 'id="orderTwinTitle"',
                   'id="orderTwinSlots"', 'id="orderTwinSummary"', "自动提交订单"):
        assert marker in html, f"自动种植页缺少订单槽位卡片标记 {marker}"
    # Gate 21I：顶栏槽位数量/订单总数冗余徽章与长说明已移除
    assert 'id="orderTwinBadge"' not in html and 'id="order-state"' not in html
    assert "order-twin-note" not in html
    js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    for token in ("/api/v1/twin/orders", "orderTwinSlots", "orderTwinSummary",
                  "orderSlotView", "fmtOrderSeconds", "可提交", "等待作物", "槽位"):
        assert token in js, f"farm.js 缺少订单槽位逻辑 {token}"
    for forbidden in ("window.prompt", "window.confirm", "window.alert", "prompt(", "confirm(", "alert("):
        assert forbidden not in js, f"farm.js 不得使用原生弹窗：{forbidden}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21B · 花园订单槽位卡片"):]
    for token in (".order-twin-slots", ".order-slot-tile", ".order-slot-pill.status-refreshing",
                  ".order-slot-pill.status-ready", ".order-slot-pill.status-pending_crop",
                  "var(--accent-soft)", "var(--ok-soft)", "var(--gold-soft)"):
        assert token in section, f"app.css 缺少订单槽位样式 {token}"
    assert "#" not in section.replace("# ", ""), "Gate 21B 样式段不得出现硬编码 hex"
    assert "rgb(" not in section and "rgba(" not in section
