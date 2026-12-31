"""Gate 23C：背包只同步库存不解锁 + 星球上限 + 订单 5 槽位/上移补位 + /app/collect 今日口径与配额校准。"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.farm_core import garden_orders as go
from sfa_web.services import backpack_inventory as bp
from sfa_web.services import digital_twin, planting_policy
from sfa_web.services import friend_collect as fc

NOW = 1_800_000_000
CLOSE_CENTER = (1050, 550)


def _insert_user(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    if row:
        return int(row["id"])
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES (?, 'user', 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, email.split("@")[0], version, stamp, stamp, stamp)))


def _client_as(app, uid: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return client


class _BackpackDevice:
    def __init__(self, table: dict[str, str]):
        self.table = dict(table)

    def recognize_detailed(self, image, name, language="chi_sim", psm="7",
                           whitelist=None, *, tsv=False, single_line=False, timeout=30):
        for prefix, text in self.table.items():
            if name.startswith(prefix):
                return {"text": text, "confidence": 0.97,
                        "lines": [{"text": text, "confidence": 0.97}],
                        "engine": "rapidocr", "elapsed_ms": 5.0, "fallback_reason": ""}
        return {"text": "", "confidence": 0.0, "lines": [], "engine": "rapidocr",
                "elapsed_ms": 5.0, "fallback_reason": ""}


class _BackpackEngine:
    def __init__(self, dev, frame, uid=0):
        self._frame = frame
        self.logs: list[str] = []
        self.runner = SimpleNamespace(owner_user_id=uid, device=dev,
                                      log=self.logs.append,
                                      wait=lambda seconds: None)

    def _screenshot(self):
        return self._frame

    def _click(self, point):
        return None

    def _swipe(self, start, end):
        return None


# ================================================================ 1) 背包只同步库存 + 星球上限
def test_gate23c_backpack_syncs_locked_high_crops_stock_without_unlocking(env, monkeypatch):
    uid = _insert_user("g23c-bp-locked@example.com")
    # 模拟线上：已解锁 12 种（C01–C12），C13/C14/C15 由好友采集有正库存但未解锁
    db.ex("UPDATE crop_catalog SET is_unlocked = 1 WHERE crop_code = 'C12'")
    panel = Image.new("RGB", (1280, 2832), (235, 240, 248))
    # 格位顺序：C01..C12 占前 12 格，C13=index12(row3 col0) 672, C14=index13(row3 col1) 779,
    # C15=index14(row3 col2) 1152；全部高置信正库存
    dev = _BackpackDevice({
        "bp_stock_3_0": "672",
        "bp_stock_3_1": "779",
        "bp_stock_3_2": "1,152",
    })
    engine = _BackpackEngine(dev, panel, uid=uid)
    monkeypatch.setattr(bp, "inspect_backpack_panel",
                        lambda *a, **k: {"open": True, "texts": [], "white_texts": []})
    monkeypatch.setattr(bp, "_close_backpack", lambda *a, **k: True)
    monkeypatch.setattr(bp, "locate_backpack_entry",
                        lambda *a, **k: {"point": (960, 2549), "source": "fallback"})
    garden = Image.new("RGB", (1280, 2832), (30, 60, 40))
    result = bp.collect_if_due(engine, garden, now=NOW)
    assert result is not None and result["collected"] is True, result
    assert result["stocks"]["C13"] == 672
    assert result["stocks"]["C14"] == 779
    assert result["stocks"]["C15"] == 1152
    assert result["newly_unlocked"] == []
    assert {item["crop_code"] for item in result["locked_occupied"]} == {"C13", "C14", "C15"}
    assert any("仅同步库存，不自动解锁" in line for line in engine.logs)
    assert not any("新解锁作物自动入库" in line for line in engine.logs)
    rows = {r["crop_code"]: r for r in db.q(
        "SELECT crop_code, is_unlocked, stock_qty FROM crop_catalog"
        " WHERE crop_code IN ('C12','C13','C14','C15')")}
    assert int(rows["C12"]["is_unlocked"]) == 1
    for code, qty in (("C13", 672), ("C14", 779), ("C15", 1152)):
        assert int(rows[code]["is_unlocked"]) == 0 and int(rows[code]["stock_qty"]) == qty
    state = planting_policy.policy_state(uid, now=NOW)
    codes = [item["crop_code"] for item in state["available_crops"]]
    locked = [item["crop_code"] for item in state["locked_crops"]]
    assert len(codes) == 12 and "C13" not in codes and "C13" in locked
    assert len(digital_twin.list_order_slots(uid)) == 0


def test_gate23c_auto_unlock_source_and_planet_limit(env):
    uid = _insert_user("g23c-planets@example.com")
    stamp = db.now()
    db.ex(
        "INSERT OR REPLACE INTO user_game_profile(user_id, game_nickname, star_id,"
        " planets_count, collected_day, updated_at) VALUES (?, '测试', 'S1', 6, '2026-12-31', ?)",
        (uid, stamp))
    # 背包等非允许来源：不能自动解锁
    bad = digital_twin.ensure_crop_unlocked(
        "C12", source="背包同步", now=NOW, user_id=uid)
    assert bad["newly_unlocked"] is False and bad["blocked"] == "source_not_allowed"
    assert int(db.q1("SELECT is_unlocked FROM crop_catalog WHERE crop_code='C12'")[
        "is_unlocked"]) == 0
    # 地块弹窗允许解锁第 12 种（11 → 12，正好 ≤ 6 星球 * 2）
    ok12 = digital_twin.ensure_crop_unlocked(
        "C12", source="地块弹窗", now=NOW, user_id=uid)
    assert ok12["newly_unlocked"] is True and ok12["blocked"] == ""
    assert int(ok12["planet_limit"]) == 12 and int(ok12["unlocked_count"]) == 12
    # 第 13 种触达星球上限，保持未解锁
    blocked = digital_twin.ensure_crop_unlocked(
        "C13", source="地块弹窗", now=NOW, user_id=uid)
    assert blocked["newly_unlocked"] is False and blocked["blocked"] == "planet_limit"
    assert int(db.q1("SELECT is_unlocked FROM crop_catalog WHERE crop_code='C13'")[
        "is_unlocked"]) == 0
    # 手动勾选兜底不受星球上限限制
    manual = planting_policy.update_crop_progress(
        uid, {"crop_code": "C13", "is_unlocked": True})
    assert manual["is_unlocked"] is True and manual["unlocked_changed"] is True


# ================================================================ 2) 订单槽位与多单上移补位
class _OrderLayout:
    def point(self, x, y):
        return (x, y)


class _OrderVision:
    PANEL_VIEWS = {"A", "B", "C", "D", "E", "G", "H", "stage"}

    def __init__(self, *, lines, submits):
        self.lines = lines
        self.submits = submits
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
        self.logs: list[str] = []
        self.clicks: list[tuple[int, int]] = []
        self.waits: list[float] = []
        self.swipes: list[tuple] = []
        self.on_click = on_click
        self.device = SimpleNamespace(screen_size=None, recognize=self._recognize)

    def _recognize(self, image, name, **kwargs):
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

    def swipe(self, start, end, speed=None, reference=None):
        self.swipes.append((start, end, speed))

    def screenshot(self):
        return self.state["view"]


def _line(y: int) -> dict:
    return {"box": (516, y - 22, 739, y + 22), "y": y}


def _submit_item(y: int) -> dict:
    box = (600, y - 48, 912, y + 48)
    return {"box": box, "center": (756, y), "score": 0.96}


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


def _attach_timer_stub(orders, runner):
    def fake_read(_frame, box):
        text = runner.texts.pop(0)
        match = go.parse_order_timer(text)
        if match is None:
            raise go.OrderViewUnavailable(f"倒计时读不清：{text!r}")
        hours, minutes, seconds = match
        return hours * 3600 + minutes * 60 + seconds, f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    orders.read_slot_timer = fake_read


def test_gate23c_order_multi_submit_shifted_up_to_same_top_reclicks(env):
    uid = _insert_user("g23c-orders-shift@example.com")
    now = int(time.time())
    digital_twin.ensure_order_slots(uid, 5)
    digital_twin.upsert_order_slot(uid, 1, {
        "status": "ready", "ready_at": now, "slot_box_json": {"seed": True}})
    digital_twin.upsert_order_slot(uid, 2, {
        "status": "ready", "ready_at": now, "slot_box_json": {"seed": True}})
    state = {"view": "A"}
    texts = ["00:10:00", "00:20:00"]

    def on_click(point, runner, st):
        if point == CLOSE_CENTER:
            st["view"] = "home"
        elif st["view"] == "A" and point == (756, 874):
            st["view"] = "B"
        elif st["view"] == "B" and point == (756, 874):
            st["view"] = "C"

    runner = _OrderRunner(uid, env, state, texts=texts, on_click=on_click)
    lines = {
        "A": [],
        "B": [_line(1503)],
        "C": [_line(1189), _line(1503)],
        "home": [],
    }
    submits = {
        "A": [_submit_item(874), _submit_item(1189)],
        "B": [_submit_item(874)],   # 下一单上移补位到槽位 1 同一坐标
        "C": [],
    }
    vision = _OrderVision(lines=lines, submits=submits)
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step("A", None, manual=False, can_submit=lambda: True) is True
    assert runner.clicks.count((756, 874)) == 2, runner.clicks
    assert orders.last_submitted == 2
    assert runner.waits.count(1.5) >= 2
    assert not any("未出现新倒计时" in line for line in runner.logs)


def test_gate23c_order_gray_slot1_does_not_stop_lower_ready_slots(env):
    uid = _insert_user("g23c-orders-lower@example.com")
    digital_twin.ensure_order_slots(uid, 5)
    state = {"view": "A"}
    texts = ["00:15:00", "00:25:00", "00:35:00"]

    def on_click(point, runner, st):
        if point == CLOSE_CENTER:
            st["view"] = "home"
        elif st["view"] == "A" and point == (756, 1189):
            st["view"] = "B"
        elif st["view"] == "B" and point == (756, 1504):
            st["view"] = "C"

    runner = _OrderRunner(uid, env, state, texts=texts, on_click=on_click)
    lines = {
        "A": [_line(874)],                      # 槽位 1 灰态倒计时，无绿态提交按钮
        "B": [_line(874), _line(1189)],
        "C": [_line(874), _line(1189), _line(1504)],
        "home": [],
    }
    submits = {
        "A": [_submit_item(1189), _submit_item(1504)],
        "B": [_submit_item(1504)],
        "C": [],
    }
    vision = _OrderVision(lines=lines, submits=submits)
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step("A", None, manual=False, can_submit=lambda: True) is True
    assert (756, 874) not in runner.clicks
    assert runner.clicks.count((756, 1189)) == 1
    assert runner.clicks.count((756, 1504)) == 1
    assert orders.last_submitted == 2


def test_gate23c_order_repeated_click_no_change_stops_without_loop(env):
    uid = _insert_user("g23c-orders-loop@example.com")
    digital_twin.ensure_order_slots(uid, 5)
    state = {"view": "G"}
    texts = ["00:10:00"]

    def on_click(point, runner, st):
        if point == CLOSE_CENTER:
            st["view"] = "home"

    runner = _OrderRunner(uid, env, state, texts=texts, on_click=on_click)
    vision = _OrderVision(lines={"G": [_line(1503)], "home": []},
                          submits={"G": [_submit_item(874)], "home": []})
    orders = _new_orders(runner, vision)
    _attach_timer_stub(orders, runner)
    assert orders.step("G", None, manual=False, can_submit=lambda: True) is True
    assert runner.clicks.count((756, 874)) <= 2
    assert any("跳过该行继续检查下方" in line for line in runner.logs)


def test_gate23c_order_slots_cleanup_ghost_six_and_no_sixth_scan(env):
    uid = _insert_user("g23c-orders-clean@example.com")
    # C12 通过允许来源解锁后共 12 种 → 严格 5 槽位
    digital_twin.ensure_crop_unlocked("C12", source="地块弹窗", now=NOW, user_id=uid)
    assert digital_twin.unlocked_crop_count() == 12
    assert digital_twin.order_slot_capacity() == 5
    digital_twin.ensure_order_slots(uid, 6)
    digital_twin.upsert_order_slot(uid, 6, {"status": "refreshing", "ready_at": NOW + 600})
    board = digital_twin.order_slot_board(uid, now=NOW)
    assert [slot["slot_no"] for slot in board["slots"]] == [1, 2, 3, 4, 5]
    assert db.q1("SELECT COUNT(*) AS n FROM order_slot_twin"
                 " WHERE user_id = ? AND slot_no > 5", (uid,))["n"] == 0
    pruned = digital_twin.prune_excess_order_slots(uid, 5)
    assert pruned["deleted"] == 0
    # 走完整 step：expected=5 绝不调用第 6 槽补扫/下滑
    state = {"view": "A"}
    runner = _OrderRunner(uid, env, state, texts=[], on_click=lambda p, r, s: s.update(
        {"view": "home"}) if p == CLOSE_CENTER else None)
    vision = _OrderVision(lines={"A": [], "home": []},
                          submits={"A": [], "home": []})
    orders = _new_orders(runner, vision)

    def _boom(_frame):
        raise AssertionError("5 槽位时不应补扫第 6 槽")

    orders._twin_scan_sixth = _boom
    assert orders.step("A", None, manual=True, can_submit=lambda: True) is True
    assert runner.swipes == []


# ================================================================ 3) /app/collect 今日口径与配额校准
def test_gate23c_collect_today_filter_and_game_quota_sync(env, client):
    uid = _insert_user("g23c-collect@example.com")
    today_dt = datetime.now(fc.GAME_TZ)
    today_ts = today_dt.replace(hour=0, minute=10, second=0, microsecond=0).timestamp()
    yest_dt = today_dt - timedelta(days=1)
    yest_ts = yest_dt.replace(hour=23, minute=30, second=0, microsecond=0).timestamp()
    yesterday = yest_dt.strftime("%Y-%m-%d")
    today = today_dt.strftime("%Y-%m-%d")
    fc.record_visit(uid, friend_name="昨日好友", harvested=5, crops=["粉色筑梦花"],
                    duration_sec=2.0, status="ok", now=yest_ts)
    fc.record_visit(uid, friend_name="今日好友", harvested=3, crops=["蓝色筑梦花"],
                    duration_sec=1.5, status="ok", now=today_ts)
    login = _client_as(client.app, uid)
    res = login.get("/api/v1/collect/logs?page=1&page_size=24").json()
    assert res["ok"] is True and res["total"] == 1 and res["date"] == today
    assert [item["friend_name"] for item in res["logs"]] == ["今日好友"]
    assert all(item["biz_date"] == today for item in res["logs"])
    res_y = login.get(f"/api/v1/collect/logs?page=1&page_size=24&date={yesterday}").json()
    assert res_y["total"] == 1 and res_y["logs"][0]["friend_name"] == "昨日好友"
    status_resp = login.get("/api/v1/collect/status").json()
    assert status_resp["ok"] is True
    assert status_resp["today_harvested"] == 3
    assert status_resp["today_visits"] == 1
    assert status_resp["today_crop_kinds"] == 1
    assert status_resp["quota"]["harvested_count"] == 3
    assert status_resp["quota"]["daily_cap"] == 200
    assert status_resp["daily"]["biz_date"] == today
    # 真机修剪次数校准：used 口径 77/200 → 今日配额优先显示 77/200，剩余 123
    fc.set_game_quota(uid, 77, 200, mode="used", now=today_dt.timestamp())
    status_game = login.get("/api/v1/collect/status").json()
    assert status_game["quota"]["harvested_count"] == 77
    assert status_game["quota"]["daily_cap"] == 200
    assert status_game["quota"]["remaining"] == 123
    assert status_game["quota_source"] == "game"
    assert status_game["daily"]["quota_source"] == "game"
    assert status_game["today_harvested"] == 77
    assert status_game["game_quota"]["raw"] == 77
    assert status_game["game_quota"]["used"] == 77 and status_game["game_quota"]["mode"] == "used"
    # remaining 口径（历史兼容换算）：30/200 → 已用 170，剩余 30（max 本地 77 不回退）
    fc.set_game_quota(uid, 30, 200, mode="remaining", now=today_dt.timestamp())
    daily = fc.get_daily(uid, now=today_dt.timestamp())
    assert daily["harvested_count"] == 170 and daily["remaining"] == 30
    assert daily["quota_source"] == "game"
    # Gate 23E：mode 空（差值未校准）不再悬置——游戏读数已证实为已用口径，
    # 立即按已用参与计算：max(本地 170, 30) = 170，quota_source=game
    fc.set_game_quota(uid, 30, 200, mode="", now=today_dt.timestamp())
    daily_raw = fc.get_daily(uid, now=today_dt.timestamp())
    assert daily_raw["quota_source"] == "game" and daily_raw["harvested_count"] == 170
    # 跨日隔离：昨日配额不会被今日使用
    assert fc.get_daily(uid, now=yest_ts)["harvested_count"] == 5


def test_gate23c_harvester_persists_game_quota_with_mode(env):
    class _Svc:
        def __init__(self):
            self.calls = []

        def record_game_quota(self, user_id, raw_value, cap, *, mode="", now=None):
            self.calls.append((user_id, raw_value, cap, mode))
            used = (raw_value if mode == "used"
                    else cap - raw_value if mode == "remaining" else None)
            return {"user_id": user_id, "raw": raw_value, "cap": cap,
                    "mode": mode, "used": used}

    logs: list[str] = []
    svc = _Svc()
    h = fh.FriendHarvester(SimpleNamespace(), SimpleNamespace(), 7,
                           config={"enabled": True}, service=svc, log=logs.append)
    h._persist_game_quota((70, 200), mode="used")
    h._persist_game_quota((30, 200), mode="remaining")
    h._persist_game_quota((30, 200), mode="")
    # Gate 23E：游戏读数已证实为已用口径——无论传入什么 mode，统一按 used 落库
    assert svc.calls == [
        (7, 70, 200, "used"),
        (7, 30, 200, "used"),
        (7, 30, 200, "used"),
    ]
    joined = "\n".join(logs)
    assert "已按已用口径" in joined and "70/200" in joined and "30/200" in joined
    assert "口径待差分校准" not in joined
