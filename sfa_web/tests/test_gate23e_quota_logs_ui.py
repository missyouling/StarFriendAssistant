"""Gate 23E：配额「已用」口径与 200/200 满额即停 + 流水真实昵称与资料字段 + KPI 联动。

已证实事实（Gate 22A-v3 真机实测）：游戏内「修剪次数：X/200」固定为已采数量/每日上限，
即已用口径。读到合法读数立即以已用口径原子写库（today_used = max(本地累计, X)），
满额立即停机回家；流水必须带出 friend_roster 真实昵称与完整资料字段，严禁 好友N/残字。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
from fastapi.testclient import TestClient
from sfa_web import config, db, security
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.services import friend_collect as fc
from sfa_web.services import friend_collect_runner as fcr
from sfa_web.services import friend_roster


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


def _make_harvester(uid, *, service=None, config=None):
    logs: list[str] = []
    engine = SimpleNamespace(_screenshot=lambda: None, _click=lambda point: None,
                             _wait=lambda seconds: None,
                             _swipe=lambda start, end: None)
    h = fh.FriendHarvester(
        engine, engine, uid,
        config={"enabled": True, "record_friend_profile": True,
                "profile_build_limit": 5, "profile_refresh_days": 7,
                "mode_type": "auto", "auto_strategy": "fast_cap",
                **(config or {})},
        service=service, log=logs.append)
    h._stopped = lambda: False
    h._near_deadline = lambda: False
    return h, logs


# ================================================================ 1) 配额「已用」口径（取消悬置）
def test_gate23e_set_game_quota_used_semantics_and_local_max(env):
    uid = _insert_user("g23e-quota@example.com")
    # 本地先累计 40 朵（正常拜访流水）
    fc.record_visit(uid, friend_name="甲", harvested=40)
    # 读到 130/200（已用口径）→ used = max(40, 130) = 130，本地台账同步为 130
    result = fc.set_game_quota(uid, 130, 200, mode="used")
    assert result["used"] == 130 and result["mode"] == "used"
    daily = fc.get_daily(uid)
    assert daily["quota_source"] == "game" and daily["harvested_count"] == 130
    # 再次读到 110（OCR 抖动/回看旧帧）→ max(本地 130, 110) = 130，绝不回退
    result = fc.set_game_quota(uid, 110, 200, mode="used")
    assert result["used"] == 130, "已用口径必须取 max(本地累计, 游戏读数)，绝不回退"
    # mode=""（差值未校准）不再悬置：游戏读数固定已用口径，直接参与计算
    result = fc.set_game_quota(uid, 150, 200, mode="")
    assert result["used"] == 150 and result["mode"] == "used"
    daily = fc.get_daily(uid)
    assert daily["harvested_count"] == 150 and daily["remaining"] == 50
    assert daily["status"] == "active"
    # 游戏配额权威：本地继续采只能补足到 200（remaining=50 内截断）；
    # 对外展示仍以游戏读数为准（150/200），直到下次读到更高读数
    fc.record_visit(uid, friend_name="乙", harvested=110)
    daily = fc.get_daily(uid)
    assert daily["recorded_harvested_count"] == 200
    assert daily["harvested_count"] == 150 and daily["remaining"] == 50
    # 读到 200/200 → 满额
    fc.set_game_quota(uid, 200, 200, mode="used")
    daily = fc.get_daily(uid)
    assert daily["harvested_count"] == 200 and daily["remaining"] == 0
    assert daily["status"] == "done"


def test_gate23e_persist_quota_full_flags_and_stops(env):
    uid = _insert_user("g23e-full@example.com")
    # service 剩余 50，但游戏读数 200/200 → 必须立即满额熔断
    service = SimpleNamespace(remaining_for=lambda _uid: 50)
    h, logs = _make_harvester(uid, service=service)
    assert h._quota_full is False
    result = h._persist_game_quota((200, 200), mode="used")
    assert result is not None and result.get("quota_full") is True
    assert h._quota_full is True
    assert h._can_continue_harvest(15) is False, "满额后不得继续切换/拜访"
    assert any("今日配额已满" in ln and "200/200" in ln and "回家" in ln for ln in logs), logs
    # 重复读数不重复打印满额日志（去重）
    h._persist_game_quota((200, 200), mode="used")
    full_lines = [ln for ln in logs if "今日配额已满" in ln]
    assert len(full_lines) == 1
    # 未满读数不置位（新的一天/本地无累计时）
    uid2 = _insert_user("g23e-full2@example.com")
    h2, _logs2 = _make_harvester(uid2, service=service)
    result2 = h2._persist_game_quota((130, 200), mode="used")
    assert result2 is not None and result2.get("quota_full") is False
    assert h2._quota_full is False
    # 同日已满后即便读到更小值（OCR 抖动），满额状态保持（max 本地累计不回退）
    result3 = h._persist_game_quota((130, 200), mode="used")
    assert result3 is not None and result3.get("quota_full") is True
    assert h._quota_full is True


def test_gate23e_bottom_bar_walk_stops_immediately_when_full(env):
    uid = _insert_user("g23e-walk@example.com")
    clicks: list[tuple] = []
    engine = SimpleNamespace(_screenshot=lambda: None,
                             _click=lambda point: clicks.append(tuple(point)),
                             _wait=lambda seconds: None,
                             _swipe=lambda start, end: None)
    h = fh.FriendHarvester(engine, engine, uid, config={"enabled": True}, log=lambda *_: None)
    h._quota_full = True
    h._bottom_bar_walk(15)
    assert clicks == [], "满额后底条连续切换必须立即停止（0 点击）"


def test_gate23e_big_scissors_loop_breaks_and_persists_full_quota(env, monkeypatch):
    uid = _insert_user("g23e-scissors@example.com")
    h, logs = _make_harvester(uid)
    probe = np.full((1422, 630, 3), (92, 78, 64), dtype=np.uint8)
    h._screenshot = lambda: probe
    h._find_big_scissors_button = lambda frame: {"center": (315, 1234)}
    h._read_prune_quota = lambda frame: (200, 200)
    monkeypatch.setattr(fh, "BIG_SCISSORS_RECHECK_EVERY", 1)
    gained, last = h._harvest_with_big_scissors(
        {"center": (1, 1)}, remaining=50, max_clicks=None, per_friend_cap=0, already=0)
    assert gained == 1, "复检读到满额后必须立即停止连点"
    assert h._quota_full is True
    daily = fc.get_daily(uid)
    assert daily["harvested_count"] == 200 and daily["quota_source"] == "game"
    assert any("今日配额已满" in ln for ln in logs)


def test_gate23e_run_returns_quota_full_when_already_full(env):
    uid = _insert_user("g23e-run@example.com")
    service = SimpleNamespace(remaining_for=lambda _uid: 0)
    h, _logs = _make_harvester(uid, service=service)
    result = h.run()
    assert result.stop_reason == "quota_full"
    assert result.visits == 0 and result.harvested == 0


def test_gate23e_scheduler_skips_when_quota_full(env):
    uid = _insert_user("g23e-sched@example.com")
    fc.update_config(uid, {"enabled": True})
    fc.set_game_quota(uid, 200, 200, mode="used")
    # 手动触发（auto=False）与自动调度在满额时一律拒绝
    result = fcr.request_start(None, uid)
    assert result["started"] is False
    assert result["reason"] == "quota_full"
    assert "今日配额已满" in result["message"] and "200/200" in result["message"]
    # 穿插决策纯函数保持 daily_limit 拒绝（adapter 层单行日志文案已同步）
    decision = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=600.0,
                                    allow_waiting_window=True, remaining=0)
    assert decision["should_run"] is False and decision["reason"] == "daily_limit"


# ================================================================ 2) 流水真实昵称与资料字段
def test_gate23e_resolve_visit_name_prefers_roster_and_rejects_garbage():
    assert fh.resolve_visit_name("O", "行家小七") == "行家小七"
    assert fh.resolve_visit_name("好友3", "韩某某") == "韩某某"
    assert fh.resolve_visit_name("O", "") == ""
    assert fh.resolve_visit_name("个", "") == ""
    assert fh.resolve_visit_name("好友3", "") == ""
    assert fh.resolve_visit_name("好友15", "") == ""
    assert fh.resolve_visit_name("O", "O") == "", "资料昵称同样非法时不放行"
    assert fh.resolve_visit_name("行家小七", "") == "行家小七"
    assert fh.resolve_visit_name("", "") == ""
    assert fh.resolve_visit_name("星星上的旅人", "行家小七") == "行家小七"


def test_gate23e_analyze_garden_carries_roster_profile_to_record_visit(env, monkeypatch):
    uid = _insert_user("g23e-visit@example.com")
    captured: dict[str, Any] = {}

    def _record_visit(user_id, **kwargs):
        captured.update(kwargs)
        return {"id": 1, "harvested": int(kwargs.get("harvested") or 0)}

    service = SimpleNamespace(record_visit=_record_visit,
                              remaining_for=lambda _uid: 50)
    h, logs = _make_harvester(uid, service=service)
    frame = np.full((1422, 630, 3), (88, 72, 60), dtype=np.uint8)

    def _fake_capture_profile(fr, friend_name, friends_star):
        # 模拟资料卡顺路采集：好友不在建库 → 读取并回写 roster
        friend_roster.save_friend_profile(uid, {
            "star_id": "7000000123", "game_nickname": "行家小七",
            "planet_count": 6, "flower_count": 345, "energy_count": 88})
        h._last_captured_star_id = "7000000123"
        return fr

    h._maybe_capture_profile = _fake_capture_profile
    h._read_prune_quota = lambda frame: None
    h._return_own_garden = lambda: True
    monkeypatch.setattr(fh, "classify_garden_theme", lambda frame: "standard")
    monkeypatch.setattr(fh, "find_instances", lambda *a, **k: [])
    monkeypatch.setattr(fh, "evaluate_frame_purity",
                        lambda frame, hits: {"crop_variety_count": 1,
                                             "major_ratio": 1.0, "is_pure_garden": True})
    ok = h._analyze_garden(frame, "O", None, h.clock(), return_to_list=False)
    assert ok is True
    assert captured["friend_name"] == "行家小七", "严禁把花园顶部残字 O 写入流水"
    assert captured["nickname"] == "行家小七"
    assert captured["star_id"] == "7000000123"
    assert captured["planets"] == 6
    assert captured["total_flowers"] == 345
    assert captured["energy"] == 88
    assert captured["harvested_crop_name"] == ""  # 本轮未采集（empty）
    assert captured["status"] == "empty"


def test_gate23e_record_visit_profile_fields_and_logs_join_roster(env):
    uid = _insert_user("g23e-logs@example.com")
    fc.record_visit(uid, friend_name="O", nickname="行家小七", star_id="7000000123",
                    planets=6, total_flowers=345, energy=88,
                    harvested=5, crops=["玫瑰花"] * 5,
                    harvested_crop_name="玫瑰花", duration_sec=12.5)
    data = fc.list_logs(uid)
    row = data["logs"][0]
    assert row["nickname"] == "行家小七"
    assert row["star_id"] == "7000000123"
    assert row["planets"] == 6
    assert row["total_flowers"] == 345
    assert row["energy"] == 88
    assert row["harvested_crop_name"] == "玫瑰花"
    assert row["collected_at"] == row["created_at"]
    assert row["duration_sec"] == 12.5
    # 历史记录（无资料字段）→ JOIN friend_roster 按昵称补全
    fc.record_visit(uid, friend_name="行家小七", harvested=3, crops=["雏菊"] * 3)
    friend_roster.save_friend_profile(uid, {
        "star_id": "7000000123", "game_nickname": "行家小七",
        "planet_count": 6, "flower_count": 345, "energy_count": 88})
    data = fc.list_logs(uid)
    legacy = next(item for item in data["logs"] if item["harvested_crop_name"] == "")
    assert legacy["nickname"] == "行家小七"
    assert legacy["star_id"] == "7000000123"
    assert legacy["planets"] == 6 and legacy["total_flowers"] == 345 and legacy["energy"] == 88
    # API 返回完整字段
    from sfa_web.app import create_app

    app = create_app()
    client = _client_as(app, uid)
    resp = client.get("/api/v1/collect/logs?page=1&page_size=10")
    assert resp.status_code == 200
    body = resp.json()
    item = body["logs"][0]
    for key in ("collected_at", "nickname", "star_id", "planets", "total_flowers",
                "energy", "harvested_crop_name", "harvested_count", "duration_sec",
                "status"):
        assert key in item, f"API 流水缺少字段 {key}"


def test_gate23e_primary_crop_name_prefers_named_crop(env):
    assert fh.primary_crop_name({"玫瑰花": 3, "mixed": 2}) == "玫瑰花"
    assert fh.primary_crop_name({"mixed": 2}) == ""
    assert fh.primary_crop_name({}) == ""
    assert fh.primary_crop_name({"雏菊": 1, "玫瑰花": 2}) in ("雏菊", "玫瑰花")


def test_gate23e_db_schema_v33_logs_columns(env):
    assert db.SCHEMA_VERSION == 33
    cols = {row["name"] for row in db.q("PRAGMA table_info(friend_collect_logs)")}
    assert {"star_id", "nickname", "planets", "total_flowers", "energy",
            "harvested_crop_name"}.issubset(cols)
    check = db.q("PRAGMA user_version")
    assert int(check[0]["user_version"]) == 33
