"""Gate 22A-v2：好友采集融合进自动种植页 + 手动/自动互斥模式 + 好友资料入库与广场共享（DB v28）。

覆盖：
  1. DB v27→v28 幂等迁移（friend_collect_config 新列、user_friend_roster、plaza_friends 与唯一索引）；
  2. /app/collect 302 重定向至 /app/farm#collect，侧边栏无独立「好友采集」链接；
  3. 手动单种/混合多目标与 4 种自动策略互斥校验、配置自动保存；
  4. record_friend_profile=0 联动关闭 share_friend_to_plaza；
  5. 好友资料卡采集写入 user_friend_roster、7 天节流、share_friend_to_plaza=1 同步 plaza_friends；
  6. 4 格 KPI（含 today_crop_kinds）准确统计。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sfa_web import config, db, security
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.services import friend_collect as fc
from sfa_web.services import friend_collect_runner as fcr
from sfa_web.services import friend_roster as fr
from sfa_web.services import game_profile

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
ASSETS = WEB / "assets" / "friend"


@pytest.fixture(autouse=True)
def reset_collect_runtime():
    fcr.reset_runtime()
    yield
    fcr.reset_runtime()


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


def _unique_index_columns(conn: sqlite3.Connection, table: str) -> list[tuple[str, ...]]:
    out: list[tuple[str, ...]] = []
    for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
        if not int(index[2]):
            continue
        name = str(index[1])
        cols = tuple(str(row[2]) for row in conn.execute(f"PRAGMA index_info('{name}')"))
        out.append(cols)
    return out


# ================================================================ 1) DB v28 幂等迁移
def test_gate22a_v2_db_v28_migration_idempotent(env):
    uid = _insert_user("g22av2-mig@example.com")
    # 构造 v27 旧库：friend_collect_config 无新列，无 user_friend_roster / plaza_friends
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("DROP TABLE IF EXISTS user_friend_roster")
    raw.execute("DROP TABLE IF EXISTS plaza_friends")
    raw.execute("DROP TABLE IF EXISTS friend_collect_config")
    raw.execute(
        "CREATE TABLE friend_collect_config ("
        "user_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,"
        "daily_cap INTEGER NOT NULL DEFAULT 200,"
        "allow_waiting_window INTEGER NOT NULL DEFAULT 1,"
        "priority_mode TEXT NOT NULL DEFAULT 'balanced',"
        "max_visits_per_run INTEGER NOT NULL DEFAULT 15,"
        "scroll_speed INTEGER NOT NULL DEFAULT 600,"
        "click_interval_ms INTEGER NOT NULL DEFAULT 250,"
        "updated_at TEXT NOT NULL DEFAULT '')")
    raw.execute(
        "INSERT INTO friend_collect_config(user_id, enabled, daily_cap, updated_at)"
        " VALUES (?, 1, 150, '2026-12-29T09:00:00+08:00')", (uid,))
    raw.execute("PRAGMA user_version = 27")
    raw.commit()
    raw.close()

    db.init()
    db.init()  # 幂等
    check = sqlite3.connect(config.get().db_path)
    check.row_factory = sqlite3.Row
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 33
    tables = {row[0] for row in check.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"friend_collect_config", "user_friend_roster", "plaza_friends"} <= tables
    fc_cols = {row[1] for row in check.execute("PRAGMA table_info(friend_collect_config)")}
    assert {"mode_type", "auto_strategy", "manual_targets_json",
            "record_friend_profile", "share_friend_to_plaza",
            "prefer_pure_easy_theme", "mixed_garden_strategy", "profile_refresh_days",
            "profile_build_limit", "max_harvest_per_friend", "bottom_bar_max_pages",
            "total_friends_observed", "schedule_mode", "window_start", "window_end"} <= fc_cols
    roster_cols = {row[1] for row in check.execute("PRAGMA table_info(user_friend_roster)")}
    # Gate 22A-fix4 v30：好友库新增地块主题与纯种画像 4 列
    assert {"id", "user_id", "star_id", "nickname", "star_level", "planet_count",
            "flower_count", "energy_count", "badge_count", "last_profiled_at",
            "last_visited_at", "visit_count", "total_harvested", "shared_to_plaza",
            "updated_at", "garden_theme", "crop_variety_count", "is_pure_garden",
            "recent_crop_code", "star_domain", "has_scissors"} == roster_cols
    plaza_cols = {row[1] for row in check.execute("PRAGMA table_info(plaza_friends)")}
    assert {"id", "star_id", "nickname", "star_level", "planet_count", "flower_count",
            "energy_count", "badge_count", "source", "contributor_user_id",
            "updated_at"} == plaza_cols
    # 唯一索引：user_friend_roster(user_id, star_id) / plaza_friends(star_id)
    assert ("user_id", "star_id") in _unique_index_columns(check, "user_friend_roster")
    assert ("star_id",) in _unique_index_columns(check, "plaza_friends")
    # 存量行保留，新列取默认值
    row = dict(check.execute(
        "SELECT * FROM friend_collect_config WHERE user_id = ?", (uid,)).fetchone())
    assert row["daily_cap"] == 150
    assert row["mode_type"] == "auto" and row["auto_strategy"] == "high_star"
    assert row["manual_targets_json"] == "[]"
    assert row["record_friend_profile"] == 0 and row["share_friend_to_plaza"] == 0
    check.close()
    cfg = fc.get_config(uid)
    assert cfg["daily_cap"] == 150
    assert cfg["mode_type"] == "auto" and cfg["auto_strategy"] == "high_star"
    assert cfg["manual_targets"] == []
    assert cfg["record_friend_profile"] is False and cfg["share_friend_to_plaza"] is False


# ================================================================ 2) 重定向与侧边栏
def test_gate22a_v2_collect_redirect_and_sidebar(client):
    """Gate 22A-fix2：/app/collect 恢复独立页；侧边栏恢复好友采集入口；farm 不含采集卡片。"""
    uid = _insert_user("g22av2-nav@example.com")
    login = _client_as(client.app, uid)
    raw = login.get("/app/collect", follow_redirects=False)
    assert raw.status_code == 200
    page = login.get("/app/collect").text
    assert 'id="collectSummary"' in page
    assert 'id="collectSection"' not in page
    rail = page[page.index('<aside class="rail"'):page.index("</aside>")]
    assert 'href="/app/collect"' in rail
    assert "好友采集" in rail
    assert 'href="/app/farm"' in rail and "自动种植" in rail
    assert 'href="/app/friends"' in rail
    # 自动种植页不再包含融合卡片
    farm = login.get("/app/farm").text
    assert 'id="collectSection"' not in farm


# ================================================================ 3) 配置校验与互斥
def test_gate22a_v2_config_manual_and_auto_strategies(client):
    uid = _insert_user("g22av2-cfg@example.com")
    login = _client_as(client.app, uid)

    # 手动混合多目标：单种 + 多作物混合
    mixed = [{"crop_code": "C01", "crop_name": "黄色向日葵", "target_qty": 10},
             {"crop_code": "C07", "crop_name": "紫色听海铃", "target_qty": 10}]
    resp = login.patch("/api/v1/collect/config", json={
        "mode_type": "manual", "manual_targets": mixed})
    assert resp.status_code == 200, resp.text
    cfg = resp.json()["config"]
    assert cfg["mode_type"] == "manual" and cfg["mode_type_label"] == "手动模式"
    assert cfg["manual_targets"] == mixed
    # 手动模式与自动策略严格互斥：改 auto_strategy 不改变 mode_type
    resp = login.patch("/api/v1/collect/config", json={
        "mode_type": "manual", "auto_strategy": "fast_cap"})
    assert resp.status_code == 200
    assert resp.json()["config"]["mode_type"] == "manual"
    assert resp.json()["config"]["auto_strategy"] == "fast_cap"

    # 4 种自动策略单选互斥
    for strategy in ("high_star", "low_stock", "long_cycle", "fast_cap"):
        resp = login.patch("/api/v1/collect/config", json={
            "mode_type": "auto", "auto_strategy": strategy})
        assert resp.status_code == 200, (strategy, resp.text)
        cfg = resp.json()["config"]
        assert cfg["mode_type"] == "auto" and cfg["auto_strategy"] == strategy
    # 单种手动目标
    resp = login.patch("/api/v1/collect/config", json={
        "mode_type": "manual",
        "manual_targets": [{"crop_code": "C01", "target_qty": 5}]})
    assert resp.status_code == 200
    target = resp.json()["config"]["manual_targets"][0]
    assert target["crop_code"] == "C01" and target["crop_name"] == "黄色向日葵"
    assert target["target_qty"] == 5

    # 非法配置全部 400
    bad_payloads = [
        {"mode_type": "bogus"},
        {"auto_strategy": "bogus"},
        {"manual_targets": "not-json"},
        {"manual_targets": {"crop_code": "C01"}},
        {"manual_targets": [{"crop_code": "", "target_qty": 5}]},
        {"manual_targets": [{"crop_code": "C01", "target_qty": 0}]},
        {"manual_targets": [{"crop_code": "C01", "target_qty": 201}]},
        {"manual_targets": [{"crop_code": "C01", "target_qty": "x"}]},
        {"manual_targets": [{"crop_code": "C01", "target_qty": 5},
                            {"crop_code": "C01", "target_qty": 6}]},
        {"manual_targets": [{"crop_code": f"C{i:02d}", "target_qty": 1} for i in range(1, 18)]},
    ]
    for bad in bad_payloads:
        resp = login.patch("/api/v1/collect/config", json=bad)
        assert resp.status_code == 400, (bad, resp.status_code, resp.text)

    # 配置自动保存落库 + status 返回新字段
    status = login.get("/api/v1/collect/status").json()
    assert status["ok"] is True
    for key in ("mode_type", "mode_type_label", "auto_strategy", "auto_strategy_label",
                "manual_targets", "record_friend_profile", "share_friend_to_plaza",
                "today_harvested", "daily_cap", "today_visits", "today_crop_kinds",
                "today_crops", "roster_count", "mode_types", "auto_strategies"):
        assert key in status, key
    assert [item["value"] for item in status["auto_strategies"]] == [
        "high_star", "low_stock", "long_cycle", "fast_cap"]
    assert [item["value"] for item in status["mode_types"]] == ["auto", "manual"]


# ================================================================ 4) 联动关闭分享
def test_gate22a_v2_record_profile_disables_share(client):
    uid = _insert_user("g22av2-link@example.com")
    login = _client_as(client.app, uid)
    resp = login.patch("/api/v1/collect/config", json={
        "record_friend_profile": 1, "share_friend_to_plaza": 1})
    assert resp.status_code == 200
    cfg = resp.json()["config"]
    assert cfg["record_friend_profile"] is True and cfg["share_friend_to_plaza"] is True

    # record=0 未显式传 share → 自动联动关闭
    resp = login.patch("/api/v1/collect/config", json={"record_friend_profile": 0})
    assert resp.status_code == 200
    cfg = resp.json()["config"]
    assert cfg["record_friend_profile"] is False and cfg["share_friend_to_plaza"] is False

    # record=0 同时要求 share=1 → 仍强制关闭
    resp = login.patch("/api/v1/collect/config", json={
        "record_friend_profile": 0, "share_friend_to_plaza": 1})
    assert resp.status_code == 200
    assert resp.json()["config"]["share_friend_to_plaza"] is False

    # record 关闭状态下单独打开 share → 仍关闭
    resp = login.patch("/api/v1/collect/config", json={"share_friend_to_plaza": 1})
    assert resp.status_code == 200
    assert resp.json()["config"]["share_friend_to_plaza"] is False


# ================================================================ 5) 好友资料入库 / 7 天节流 / 广场
class _FakeEngine:
    def __init__(self, frame=None):
        self.frame = frame if frame is not None else np.zeros((1422, 630, 3), dtype=np.uint8)
        self.runner = SimpleNamespace(device=SimpleNamespace(
            recognize=lambda *a, **k: "", _input=lambda *a: ""))

    def _screenshot(self):
        return self.frame

    def _click(self, point):
        return None

    def _wait(self, seconds):
        return None


def test_gate22a_v2_roster_service_throttle_and_plaza(env):
    uid = _insert_user("g22av2-roster@example.com")
    base = 1_800_000_000
    fields = {"star_id": "1113838907", "game_nickname": "小星", "planets_count": 6,
              "total_flowers": 13317, "total_energy": 88, "badges_count": 3}
    assert fr.profile_capture_due(uid, nickname="小星", now=base) is True
    saved = fr.save_friend_profile(uid, fields, share_to_plaza=True, star_level=12,
                                   now=base)
    assert saved["saved"] is True and saved["shared_to_plaza"] is True
    entry = fr.get_roster_entry(uid, star_id="1113838907")
    assert entry["nickname"] == "小星" and entry["star_level"] == 12
    assert entry["planet_count"] == 6 and entry["flower_count"] == 13317
    assert entry["energy_count"] == 88 and entry["badge_count"] == 3
    assert entry["last_profiled_at"] == base
    assert fr.roster_count(uid) == 1

    # 7 天节流：6 天内不重复采集，满 7 天重新采集
    assert fr.profile_capture_due(uid, nickname="小星", now=base + 6 * 86400) is False
    assert fr.profile_capture_due(uid, star_id="1113838907", now=base + 7 * 86400) is True
    # 从未记录的好友始终需要采集
    assert fr.profile_capture_due(uid, nickname="陌生人", now=base) is True

    # 广场池写入公开展示字段
    plaza = fr.list_plaza(limit=10)
    assert len(plaza) == 1
    assert plaza[0]["star_id"] == "1113838907" and plaza[0]["nickname"] == "小星"
    assert plaza[0]["source"] == "friend_collect"
    assert plaza[0]["contributor_user_id"] == uid
    assert plaza[0]["flower_count"] == 13317

    # 重复 upsert 不产生重复行；空字段保留旧值
    fr.save_friend_profile(uid, {"star_id": "1113838907", "game_nickname": "",
                                 "total_energy": 120}, share_to_plaza=False,
                           now=base + 8 * 86400)
    assert fr.roster_count(uid) == 1 and fr.plaza_count() == 1
    entry = fr.get_roster_entry(uid, star_id="1113838907")
    assert entry["nickname"] == "小星" and entry["energy_count"] == 120
    assert entry["flower_count"] == 13317
    assert entry["last_profiled_at"] == base + 8 * 86400

    # 无有效 star_id 不写入
    assert fr.save_friend_profile(uid, {"game_nickname": "无ID"})["saved"] is False
    # 拜访统计累加
    fr.record_friend_visit(uid, star_id="1113838907", nickname="小星", star_level=12,
                           harvested=4, now=base + 9 * 86400)
    fr.record_friend_visit(uid, nickname="小星", harvested=2, now=base + 10 * 86400)
    entry = fr.get_roster_entry(uid, star_id="1113838907")
    assert entry["visit_count"] == 2 and entry["total_harvested"] == 6
    assert entry["last_visited_at"] == base + 10 * 86400


def test_gate22a_v2_engine_captures_friend_profile_and_throttles(env, monkeypatch):
    uid = _insert_user("g22av2-capture@example.com")
    fc.update_config(uid, {"record_friend_profile": True, "share_friend_to_plaza": True})
    calls: list[str] = []

    def fake_capture(engine, runner, frame, *, allow_back_fallback=True):
        calls.append("capture")
        return {"star_id": "2223334445", "game_nickname": "阿星", "planets_count": 4,
                "total_flowers": 520, "total_energy": 60, "badges_count": 2}

    monkeypatch.setattr(game_profile, "capture_profile_card", fake_capture)
    engine = _FakeEngine()
    harvester = fh.FriendHarvester(
        engine, engine.runner, uid, config=fc.get_config(uid), assets_dir=ASSETS)
    frame = harvester._maybe_capture_profile(engine.frame, "阿星", 9)
    assert frame is not None
    assert calls == ["capture"]
    entry = fr.get_roster_entry(uid, star_id="2223334445")
    assert entry["nickname"] == "阿星" and entry["star_level"] == 9
    assert fr.roster_count(uid) == 1 and fr.plaza_count() == 1
    assert fr.list_plaza(limit=5)[0]["contributor_user_id"] == uid

    # 7 天内再次拜访同一好友：不再点击资料卡（节流）
    harvester2 = fh.FriendHarvester(
        engine, engine.runner, uid, config=fc.get_config(uid), assets_dir=ASSETS)
    harvester2._maybe_capture_profile(engine.frame, "阿星", 9)
    assert calls == ["capture"]

    # 拜访统计累加（开启记录好友信息时）
    harvester2._record_roster_visit("阿星", 9, 5)
    entry = fr.get_roster_entry(uid, star_id="2223334445")
    assert entry["visit_count"] == 1 and entry["total_harvested"] == 5


def test_gate22a_v2_engine_profile_failure_never_blocks(env, monkeypatch):
    uid = _insert_user("g22av2-capture-fail@example.com")
    fc.update_config(uid, {"record_friend_profile": True, "share_friend_to_plaza": True})

    def broken_capture(engine, runner, frame):
        raise RuntimeError("ocr boom")

    monkeypatch.setattr(game_profile, "capture_profile_card", broken_capture)
    engine = _FakeEngine()
    harvester = fh.FriendHarvester(
        engine, engine.runner, uid, config=fc.get_config(uid), assets_dir=ASSETS)
    frame = harvester._maybe_capture_profile(engine.frame, "坏资料", 3)
    assert frame is not None
    assert fr.roster_count(uid) == 0 and fr.plaza_count() == 0
    assert any("好友资料记录失败" in line for line in harvester.logs)

    # 未开启记录好友信息时完全不触发资料卡采集
    uid2 = _insert_user("g22av2-capture-off@example.com")
    calls: list[str] = []
    monkeypatch.setattr(game_profile, "capture_profile_card",
                        lambda e, r, f: calls.append("x") or {})
    engine2 = _FakeEngine()
    harvester_off = fh.FriendHarvester(
        engine2, engine2.runner, uid2, config=fc.get_config(uid2), assets_dir=ASSETS)
    harvester_off._maybe_capture_profile(engine2.frame, "阿星", 9)
    assert calls == []


# ================================================================ 6) 手动/自动策略纯函数与 KPI
def test_gate22a_v2_manual_and_auto_strategy_helpers(env):
    uid = _insert_user("g22av2-strategy@example.com")
    rows = db.q(
        "SELECT crop_code, name, grow_minutes, stock_qty, reserve_min_qty, is_unlocked"
        " FROM crop_catalog ORDER BY sort_order, crop_code")
    unlocked_names = {str(row["name"]) for row in rows if row.get("is_unlocked")}

    # 高星优先：优先采生长时间最长的花种
    high = fh.auto_crop_priority("high_star", rows)
    assert high[0] == "黄色时光珀"
    assert high.index("黄色时光珀") < high.index("紫色听海铃") < high.index("黄色向日葵")

    # 高耗时优先：仅 ≥120 分钟的长周期花种
    long_cycle = fh.auto_crop_priority("long_cycle", rows)
    long_names = {str(row["name"]) for row in rows
                  if int(row["grow_minutes"] or 0) >= 120 and row.get("is_unlocked")}
    assert set(long_cycle) == long_names
    assert all(int(next(r["grow_minutes"] for r in rows if r["name"] == name)) >= 120
               for name in long_cycle)

    # 库存优先：优先低库存/保底目标花种
    low_targets = [{"crop_code": "C07", "name": "紫色听海铃", "stock_qty": 0,
                    "reserve_min_qty": 10, "gap": 10}]
    assert fh.auto_crop_priority("low_stock", rows, low_targets) == ["紫色听海铃"]
    low_plain = fh.auto_crop_priority("low_stock", rows, [])
    assert set(low_plain) == unlocked_names

    # 极速满额：不限制花种
    assert fh.auto_crop_priority("fast_cap", rows) == []

    # 手动混合目标：逐项比对今日已采朵数，未达标才计入剩余
    targets = [{"crop_code": "C01", "crop_name": "黄色向日葵", "target_qty": 3},
               {"crop_code": "C07", "crop_name": "紫色听海铃", "target_qty": 2}]
    assert fh.manual_remaining(targets, {}) == [
        {"crop_code": "C01", "crop_name": "黄色向日葵", "target_qty": 3,
         "harvested": 0, "remaining": 3},
        {"crop_code": "C07", "crop_name": "紫色听海铃", "target_qty": 2,
         "harvested": 0, "remaining": 2},
    ]
    pending = fh.manual_remaining(targets, {"黄色向日葵": 2, "紫色听海铃": 2})
    assert pending == [{"crop_code": "C01", "crop_name": "黄色向日葵", "target_qty": 3,
                        "harvested": 2, "remaining": 1}]
    assert fh.manual_remaining(targets, {"黄色向日葵": 3, "紫色听海铃": 2}) == []
    # 分配不超额：先补满向日葵再补听海铃
    assert fh.allocate_manual_harvest(4, fh.manual_remaining(targets, {"黄色向日葵": 2})) == {
        "黄色向日葵": 1, "紫色听海铃": 2}
    assert fh.allocate_manual_harvest(10, fh.manual_remaining(
        targets, {"黄色向日葵": 2})) == {"黄色向日葵": 1, "紫色听海铃": 2}
    # 自动模式按优先顺位轮流记入；无优先列表记 mixed
    assert fh.allocate_auto_harvest(3, ["A", "B"]) == {"A": 2, "B": 1}
    assert fh.allocate_auto_harvest(2, []) == {"mixed": 2}

    # 引擎准备手动计划：初始化今日进度 + 剩余目标总数
    fc.record_visit(uid, friend_name="A", harvested=1, crops=["黄色向日葵"])
    cfg = fc.update_config(uid, {"mode_type": "manual", "manual_targets": targets})
    engine = _FakeEngine()
    harvester = fh.FriendHarvester(engine, engine.runner, uid, config=cfg,
                                   assets_dir=ASSETS)
    harvester._prepare_plan()
    assert harvester.mode_type == "manual"
    assert harvester.priority_crops == ["黄色向日葵", "紫色听海铃"]
    assert harvester.manual_done.get("黄色向日葵") == 1
    assert harvester._manual_remaining_total() == 4


def test_gate22a_v2_kpi_four_grid_and_crop_kinds(env):
    uid = _insert_user("g22av2-kpi@example.com")
    fc.update_config(uid, {"daily_cap": 200})
    fc.record_visit(uid, friend_name="甲", harvested=3,
                    crops=["黄色向日葵", "黄色向日葵", "紫色听海铃"])
    fc.record_visit(uid, friend_name="乙", harvested=1, crops=["黄色向日葵"])
    fc.record_visit(uid, friend_name="丙", harvested=2, crops=["mixed"])

    st = fc.status(uid)
    assert st["today_harvested"] == 6
    assert st["daily_cap"] == 200
    assert st["today_visits"] == 3
    assert st["today_crop_kinds"] == 2
    assert st["today_crops"] == [
        {"name": "黄色向日葵", "count": 3},
        {"name": "紫色听海铃", "count": 1},
    ]
    assert st["quota"] == {"harvested_count": 6, "daily_cap": 200,
                           "remaining": 194, "visits_count": 3}

    # 仅混合花种（旧流水）→ 种类记 1 种「混合花种」
    uid2 = _insert_user("g22av2-kpi2@example.com")
    fc.record_visit(uid2, friend_name="丁", harvested=5, crops=["mixed"])
    st2 = fc.status(uid2)
    assert st2["today_crop_kinds"] == 1
    assert st2["today_crops"] == [{"name": "混合花种", "count": 5}]

    # 今日无记录 → 0 种
    uid3 = _insert_user("g22av2-kpi3@example.com")
    st3 = fc.status(uid3)
    assert st3["today_harvested"] == 0 and st3["today_visits"] == 0
    assert st3["today_crop_kinds"] == 0 and st3["today_crops"] == []


def test_gate22a_v2_status_includes_roster_count_and_manual_probe(env):
    uid = _insert_user("g22av2-probe@example.com")
    fc.update_config(uid, {
        "mode_type": "manual",
        "manual_targets": [{"crop_code": "C01", "crop_name": "黄色向日葵",
                            "target_qty": 2}]})
    # 未采时手动目标未达标 → 探针可用且指向目标
    probe = fc.probe_for_user(uid)
    assert probe["available"] is True
    assert probe["targets"] == ["C01"]
    assert probe["mode_type"] == "manual"
    # 今日已采满目标 → 不可用（回落单作物补种）
    fc.record_visit(uid, friend_name="甲", harvested=2,
                    crops=["黄色向日葵", "黄色向日葵"])
    probe = fc.probe_for_user(uid)
    assert probe["available"] is False and probe["reason"] == "no_targets"
    # 好友库收录数同步到 status
    fr.save_friend_profile(uid, {"star_id": "3334445556", "game_nickname": "星友"})
    assert fc.status(uid)["roster_count"] == 1
