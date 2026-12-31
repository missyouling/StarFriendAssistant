"""Gate 22A-v3：主干极速隔离 + 好友采集深夜时段/先建库后定向 + 订单 600s 复查。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import db, security
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.farm_core import garden_orders
from sfa_web.services import friend_collect as fc
from sfa_web.services import friend_roster as fr

WEB = Path(__file__).resolve().parent.parent


def _insert_user(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    if row:
        return int(row["id"])
    from sfa_web import config

    stamp = db.now()
    version = config.get().disclaimer_version
    uid = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES (?, 'user', 0, 'active', ?, ?, ?, ?, '', 'any', '', ?)",
        (email, email.split("@")[0], version, stamp, stamp, stamp)))
    return uid


def _client_as(app, uid: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (uid,))
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(
        int(row["id"]), int(row["session_ver"])))
    return client


# ================================================================ 1) 执行时段
def test_gate22av3_schedule_window_cross_midnight_and_manual():
    cfg_night = {"schedule_mode": "night_window", "window_start": "00:30", "window_end": "06:00"}
    assert fc.in_schedule_window(cfg_night, now=datetime(2026, 12, 30, 1, 0, tzinfo=fc.GAME_TZ))
    assert not fc.in_schedule_window(cfg_night, now=datetime(2026, 12, 30, 12, 0, tzinfo=fc.GAME_TZ))
    cfg_cross = {"schedule_mode": "night_window", "window_start": "23:00", "window_end": "06:00"}
    assert fc.in_schedule_window(cfg_cross, now=datetime(2026, 12, 30, 23, 30, tzinfo=fc.GAME_TZ))
    assert fc.in_schedule_window(cfg_cross, now=datetime(2026, 12, 30, 5, 59, tzinfo=fc.GAME_TZ))
    assert not fc.in_schedule_window(cfg_cross, now=datetime(2026, 12, 30, 12, 0, tzinfo=fc.GAME_TZ))
    assert not fc.in_schedule_window({"schedule_mode": "manual"})
    assert fc.in_schedule_window({"schedule_mode": "always"})
    gate = fc.schedule_gate(cfg_night, now=datetime(2026, 12, 30, 12, 0, tzinfo=fc.GAME_TZ))
    assert gate["allowed"] is False and "00:30–06:00" in gate["message"]
    gate_manual = fc.schedule_gate({"schedule_mode": "manual"})
    assert gate_manual["reason"] == "schedule_manual"


def test_gate22av3_schedule_config_roundtrip_and_validation(client):
    uid = _insert_user("g22av3-sched@example.com")
    c = _client_as(client.app, uid)
    r = c.patch("/api/v1/collect/config", json={
        "schedule_mode": "night_window", "window_start": "23:00", "window_end": "05:30"})
    assert r.status_code == 200
    cfg = r.json()["config"]
    assert cfg["schedule_mode"] == "night_window"
    assert cfg["window_start"] == "23:00" and cfg["window_end"] == "05:30"
    assert cfg["schedule_window_text"] == "23:00–05:30"
    bad = c.patch("/api/v1/collect/config", json={"window_start": "25:00"})
    assert bad.status_code == 400
    same = c.patch("/api/v1/collect/config", json={
        "schedule_mode": "night_window", "window_start": "06:00", "window_end": "06:00"})
    assert same.status_code == 400
    st = c.get("/api/v1/collect/status").json()
    assert st.get("schedule_mode") == "night_window" and "in_schedule_window" in st


def test_gate22av3_collect_page_schedule_controls_contract(client):
    uid = _insert_user("g22av3-ui@example.com")
    c = _client_as(client.app, uid)
    html = c.get("/app/collect").text
    for marker in ("collectScheduleCard", "collectScheduleMode", "collectWindowStart",
                   "collectWindowEnd", "night_window", "always", "manual",
                   "深夜时段", "全天等待窗", "仅手动触发",
                   "collectProfilePhase", "先建库后定向"):
        assert marker in html, marker
    js = (WEB / "static" / "collect.js").read_text(encoding="utf-8")
    assert "schedule_mode" in js and "window_start" in js and "in_schedule_window" in js
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    seg = css[css.index(".collect-schedule-card"):]
    assert "border-color: var(--accent)" in seg and "box-shadow: none" in seg


def test_gate22av3_runner_schedule_gate_and_bubble_cooldown_source():
    src = (WEB / "adapter" / "runner.py").read_text(encoding="utf-8")
    assert "friend_collect.schedule_gate(fc_cfg)" in src
    assert "[好友采集] 熄屏前跳过：{_fc_sched.get('message')}" in src
    assert "order_bubble_cooldown_until = time.monotonic() + 300.0" in src
    assert "主页绿勾触发处于 5 分钟冷却内" in src


# ================================================================ 2) 主干极速隔离
def test_gate22av3_cold_start_unconditional_soil_wait_source():
    src = (WEB / "adapter" / "runner.py").read_text(encoding="utf-8")
    assert "_soil_support_count" in src
    assert "while _boot_retries < 3 and _soil_support_count(image) == 0:" in src
    # 不再依赖 OCR 命中特定文案才等待
    assert "_loading_kws" not in src


def test_gate22av3_side_tasks_after_core_and_cleanup_source():
    src = (WEB / "farm_core" / "blueprint_engine.py").read_text(encoding="utf-8")
    cycle = src[src.index("def _twin_cycle("):src.index("def _collect_game_profile_once(")]
    assert cycle.index("self._run_twin_cycle(") < cycle.index("self._collect_game_profile_once(")
    assert "_plan_strategy_for_rows(rows, now, image=image,\n                                     allow_backpack_recheck=False)" in cycle
    assert "def _ensure_garden_after_side_task" in src
    assert "[{label}] 已确认弹窗关闭并回到自家花园" in src
    assert 'game_profile._engine_click(self, self.runner, game_profile.PROFILE_CLOSE)' in src
    assert 'sender("keyEvent", "Back")' in src


def test_gate22av3_order_slot_unreadable_wake_uses_600(env):
    uid = _insert_user("g22av3-order@example.com")
    now = 1_800_000_000
    db.ex(
        "INSERT INTO order_slot_twin(user_id, slot_no, status, ready_at, slot_box_json,"
        " last_synced_at, updated_at) VALUES (?, 1, 'unknown', ?, '{}', ?, ?)",
        (uid, now + 600, now, now))
    applied: list[int] = []
    orders = garden_orders.GardenOrders.__new__(garden_orders.GardenOrders)
    orders.runner = SimpleNamespace(log=lambda text: None)
    orders.count = None
    orders.last_submitted = 0
    orders._twin_apply_wake = lambda wall: applied.append(int(wall))
    orders.status = lambda text: None
    from sfa_web.services import digital_twin

    digital_twin.ensure_plots(uid)
    orders._twin_schedule(uid, digital_twin, expected=1, now_wall=now)
    assert applied and now + 600 <= applied[0] <= now + 610, applied


# ================================================================ 3) 列表建库 + 宁缺毋滥
def test_gate22av3_parse_list_row_and_domain_rank():
    row = fh.parse_list_row_text("星河旅人\n📍织音茧\n✂️ 1 拜访")
    assert row["nickname"] == "星河旅人"
    assert row["domain"] == "织音茧"
    assert row["has_scissors"] is True
    assert fh.domain_rank("织音茧") == 0
    assert fh.domain_rank("未知域") == len(fh.STAR_DOMAINS_KNOWN)


def test_gate22av3_roster_upsert_list_entry_and_profile_merge(env):
    uid = _insert_user("g22av3-roster@example.com")
    res = fr.upsert_list_entry(uid, "列表好友甲", "凝珀星", True)
    assert res["saved"] is True and res["star_id"].startswith("list:")
    entry = fr.get_roster_entry(uid, nickname="列表好友甲")
    assert entry["star_domain"] == "凝珀星" and int(entry["has_scissors"]) == 1
    saved = fr.save_friend_profile(uid, {"star_id": "9000001", "game_nickname": "列表好友甲",
                                         "star_level": 12})
    assert saved["saved"] is True
    rows = db.q("SELECT star_id FROM user_friend_roster WHERE user_id = ?", (uid,))
    assert [r["star_id"] for r in rows] == ["9000001"]


def test_gate22av3_unknown_crop_never_blind_harvest(env):
    _insert_user("g22av3-noblind@example.com")
    # 纯色无彩色花相帧：evaluate_frame_purity 返回 0 种花 → 必须跳过不盲剪
    frame = np.full((fh.FRIEND_SIZE[1], fh.FRIEND_SIZE[0], 3), 180, dtype=np.uint8)
    assert fh.evaluate_frame_purity(frame, [{"center": (300, 700)}])["crop_variety_count"] == 0
    src = (WEB / "farm_core" / "friend_harvest.py").read_text(encoding="utf-8")
    assert "unknown_crop = int(purity.get(\"crop_variety_count\") or 0) == 0" in src
    assert "宁缺毋滥跳过不盲剪" in src
    assert "bottom_bar_end" in src and "_bottom_bar_walk" in src

def test_gate22av3_db_v31_migration(env):
    with db.tx() as conn:
        fc_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(friend_collect_config)").fetchall()}
        fr_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(user_friend_roster)").fetchall()}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert {"schedule_mode", "window_start", "window_end"} <= fc_cols
    assert {"star_domain", "has_scissors"} <= fr_cols
    assert int(version) == db.SCHEMA_VERSION == 32


# ================================================================ 4) 真机实测固化的 ROI / 解析
class _FakeDev:
    def __init__(self, table: dict | None = None):
        self.table = dict(table or {})
        self.calls: list[tuple] = []

    def recognize(self, image, name, language="", psm="6", whitelist=None):
        self.calls.append((name, psm, whitelist))
        for key, value in self.table.items():
            if name.startswith(key):
                return value
        return ""

    def _input(self, *args):
        return ""


class _FakeEngine:
    def __init__(self, frames: list[np.ndarray], dev: _FakeDev):
        self.frames = list(frames)
        self.i = 0
        self.clicks: list[tuple[int, int]] = []
        self.runner = SimpleNamespace(device=dev)

    def _screenshot(self):
        frame = self.frames[min(self.i, len(self.frames) - 1)]
        self.i += 1
        return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

    def _click(self, point):
        self.clicks.append((int(point[0]), int(point[1])))

    def _wait(self, seconds):
        return None


def _synth_list_frame(*, scissors: bool = True, big_block: bool = False,
                      extra_bottom: bool = True) -> np.ndarray:
    frame = np.full((1422, 630, 3), (228, 236, 240), dtype=np.uint8)
    h, w = frame.shape[:2]
    by = int(h * 0.5)
    # 真机行布局：橙色「拜访」按钮中心 x≈0.83W / y≈0.5H、宽 0.10W 高 0.027H
    cv2.rectangle(frame, (int(w * 0.78), by - 19), (int(w * 0.88), by + 19),
                  (60, 140, 240), -1)
    if scissors:
        cv2.circle(frame, (int(w * 0.23), by + int(h * 0.011)), 12, (60, 120, 220), -1)
    if big_block:
        # 超宽橙色块（底部「添加好友」类大按钮，必须排除）
        cv2.rectangle(frame, (int(w * 0.70), int(h * 0.55)), (int(w * 0.99), int(h * 0.62)),
                      (60, 140, 240), -1)
    if extra_bottom:
        cv2.rectangle(frame, (int(w * 0.70), int(h * 0.93)), (int(w * 0.92), int(h * 0.97)),
                      (60, 140, 240), -1)
    return frame


def test_gate22av3_list_scan_rows_real_layout_roi_scissors_and_domain():
    frame = _synth_list_frame(big_block=True)
    dev = _FakeDev({"friend_list_row_name": "刘强", "friend_list_row_domain": "织音茧"})
    engine = _FakeEngine([frame], dev)
    h = fh.FriendHarvester(engine, engine.runner, 1, config={"enabled": True})
    buttons = h._find_list_visit_buttons(frame)
    assert len(buttons) == 1
    bx, by = buttons[0]
    assert abs(bx - 0.83 * 630) <= 4 and abs(by - 0.5 * 1422) <= 4
    assert h._list_scissors_present(frame, by) is True
    # 无 ✂️ 像素的行不得误报
    assert h._list_scissors_present(_synth_list_frame(scissors=False), by) is False
    rows = h._scan_list_rows(frame)
    assert len(rows) == 1
    row = rows[0]
    assert row["nickname"] == "刘强" and row["domain"] == "织音茧"
    assert row["has_scissors"] is True
    assert row["visit_center"] == (bx, by) and row["center"] == (bx, by)


def test_gate22av3_rank_candidates_domain_pure_theme_and_scissors(env):
    _insert_user("g22av3-rank@example.com")
    dev = _FakeDev()
    engine = _FakeEngine([], dev)
    h = fh.FriendHarvester(engine, engine.runner, 1, config={"enabled": True})
    rows = [
        {"nickname": "白雪混种", "domain": "织音茧", "has_scissors": True, "visit_center": (1, 1)},
        {"nickname": "标准纯种", "domain": "织音茧", "has_scissors": True, "visit_center": (2, 2)},
        {"nickname": "无剪刀", "domain": "织音茧", "has_scissors": False, "visit_center": (3, 3)},
        {"nickname": "低阶", "domain": "棉云星", "has_scissors": True, "visit_center": (4, 4)},
        {"nickname": "无坐标", "domain": "织音茧", "has_scissors": True, "visit_center": None},
    ]
    h._roster_traits = {
        "白雪混种": {"garden_theme": "snow", "is_pure_garden": 0, "star_level": 5},
        "标准纯种": {"garden_theme": "standard", "is_pure_garden": 1, "star_level": 2},
    }
    names = [row["nickname"] for row in h._rank_list_candidates(rows)]
    assert names[0] == "标准纯种"
    assert names[-1] == "低阶"
    assert "无剪刀" not in names and "无坐标" not in names
    assert names.index("白雪混种") < names.index("低阶")


def test_gate22av3_prune_quota_number_cleanup_and_fallback():
    frame = np.zeros((1422, 630, 3), dtype=np.uint8)
    dev = _FakeDev({"friend_prune_number": "1 20/ 200", "friend_prune_quota": ""})
    engine = _FakeEngine([frame], dev)
    h = fh.FriendHarvester(engine, engine.runner, 1, config={"enabled": True})
    assert h._read_prune_quota(frame) == (120, 200)
    # 数字专用框无斜杠 → 回退整条文案彩色 OCR
    dev2 = _FakeDev({"friend_prune_number": "00200", "friend_prune_quota": "修剪次数: 120/200"})
    engine2 = _FakeEngine([frame], dev2)
    h2 = fh.FriendHarvester(engine2, engine2.runner, 1, config={"enabled": True})
    assert h2._read_prune_quota(frame) == (120, 200)
    assert fh.QUOTA_NUMBER_BOX_NORM[0] >= 0.55 and fh.QUOTA_NUMBER_BOX_NORM[2] <= 0.72


def test_gate22av3_big_scissors_loop_takes_final_probe_after_cap():
    frame = np.full((1422, 630, 3), 30, dtype=np.uint8)
    dev = _FakeDev()
    button = {"center": (315, 1270)}
    engine = _FakeEngine([frame, frame, frame], dev)
    h = fh.FriendHarvester(engine, engine.runner, 1,
                           config={"enabled": True, "click_interval_ms": 1})
    gained, last = h._harvest_with_big_scissors(button, 10, None, 2, 0)
    assert gained == 2 and last is not None and engine.i == 1
    # 第 6 次复检发现按钮消失 → 循环结束后再补拍 1 帧最新画面（共 2 帧）
    engine2 = _FakeEngine([frame, frame, frame], dev)
    h2 = fh.FriendHarvester(engine2, engine2.runner, 1,
                            config={"enabled": True, "click_interval_ms": 1})
    h2._find_big_scissors_button = lambda f: None
    h2._read_prune_quota = lambda f: (120, 200)
    gained2, last2 = h2._harvest_with_big_scissors(button, 100, None, 0, 0)
    assert gained2 == 6 and last2 is not None and engine2.i == 2
    assert fh.BOTTOM_BAR_CARD_Y == 0.91 and fh.BOTTOM_BAR_CARD_XS[0] < 0.1


def test_gate22av3_side_task_cleanup_uses_runner_vision_garden_check(env):
    _insert_user("g22av3-sideclean@example.com")

    class _Vision:
        def __init__(self):
            self.calls = 0

        def bgr(self, frame):
            return frame

        def is_garden_frame(self, frame):
            self.calls += 1
            return True

    class _Runner:
        def __init__(self):
            self.vision = _Vision()
            self.clicks: list = []
            self.sends: list = []
            self.phase = ""
            self.device = SimpleNamespace(_input=lambda *a: self.sends.append(a))

        def transition_screenshot(self):
            return "FRAME"

        def click(self, point):
            self.clicks.append(point)

        def wait(self, seconds):
            return None

        def log(self, text):
            return None

    from sfa_web.farm_core import blueprint_engine as be

    runner = _Runner()
    engine = be.BlueprintEngine(runner, clock=lambda: 100.0)
    # 生产 FarmRunner 的 vision.is_garden_frame 判定为花园 → 不得再点 × / 发送 Back
    assert engine._ensure_garden_after_side_task("个人资料") is True
    assert runner.vision.calls == 1 and runner.clicks == [] and runner.sends == []
