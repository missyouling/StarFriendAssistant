"""Gate 22A：好友采集核心引擎 + 200/天配额台账（DB v26）+ 单设备互斥 + /app/collect 工作台。

覆盖：
  1. DB v25→v26 幂等迁移（3 张新表与索引）；
  2. 每日 200 朵配额累加 / 达上限截断 / 跨日归零 / 自定义上限；
  3. 单设备互斥与等待窗调度边界（空闲直跑、>180s 穿插、≤90s 主动让出、90~180s 不启动、锁不可并发）；
  4. friend_harvest_probe 真实联通（有配额可用 / 满 200 朵自动回落单作物补种 / 连续空访 no_targets）；
  5. 跨主题模板匹配兜底（原色失配 → 中心裁剪灰度/边缘兜底命中）；
  6. 引擎闭环（真实模板合成帧：好友入口 → 列表 → 好友花园剪刀 → 流水/配额写库 → 退回）；
  7. /api/v1/collect/* 鉴权、配置校验、流水分页与 /app/collect 页面 / JS / CSS 契约。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import friend_harvest as fh
from sfa_web.services import digital_twin, planting_policy
from sfa_web.services import friend_collect as fc
from sfa_web.services import friend_collect_runner as fcr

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


# ================================================================ 1) DB v26
def test_gate22a_db_v26_migration_idempotent(env):
    uid = _insert_user("g22a-mig@example.com")
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("DROP TABLE IF EXISTS friend_collect_logs")
    raw.execute("DROP TABLE IF EXISTS friend_collect_daily")
    raw.execute("DROP TABLE IF EXISTS friend_collect_config")
    raw.execute("PRAGMA user_version = 25")
    raw.commit()
    raw.close()

    db.init()
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 33
    tables = {row[0] for row in check.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"friend_collect_config", "friend_collect_daily", "friend_collect_logs"} <= tables
    indexes = {row[0] for row in check.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "ix_friend_collect_logs_user_date" in indexes
    assert "ix_friend_collect_daily_user_date" in indexes
    config_cols = {row[1] for row in check.execute("PRAGMA table_info(friend_collect_config)")}
    assert {"user_id", "enabled", "daily_cap", "allow_waiting_window", "priority_mode",
            "max_visits_per_run", "scroll_speed", "click_interval_ms", "updated_at"} <= config_cols
    # Gate 22A-v2 v28：新增模式/策略/手动目标/好友资料与广场分享列
    assert {"mode_type", "auto_strategy", "manual_targets_json",
            "record_friend_profile", "share_friend_to_plaza"} <= config_cols
    daily_cols = {row[1] for row in check.execute("PRAGMA table_info(friend_collect_daily)")}
    assert {"id", "user_id", "biz_date", "harvested_count", "visits_count",
            "last_run_at", "status", "game_quota_used", "game_quota_cap",
            "game_quota_raw", "game_quota_mode", "game_quota_at"} == daily_cols
    log_cols = {row[1] for row in check.execute("PRAGMA table_info(friend_collect_logs)")}
    # Gate 23E v33：流水新增资料关联 6 列（star_id/nickname/planets/total_flowers/energy/harvested_crop_name）
    assert {"id", "user_id", "biz_date", "friend_name", "friend_star", "harvested_count",
            "crops_json", "duration_sec", "status", "note", "created_at",
            "star_id", "nickname", "planets", "total_flowers", "energy",
            "harvested_crop_name"} == log_cols
    # 默认配置
    cfg = fc.get_config(uid)
    assert cfg["enabled"] is True and cfg["daily_cap"] == 200
    assert cfg["allow_waiting_window"] is True and cfg["priority_mode"] == "balanced"
    assert cfg["max_visits_per_run"] == 15 and cfg["scroll_speed"] == 600
    assert cfg["click_interval_ms"] == 250 and cfg["updated_at"]
    check.close()


# ================================================================ 2) 配额与流水
def test_gate22a_daily_quota_accumulate_cap_and_rollover(env):
    uid = _insert_user("g22a-quota@example.com")
    day1 = 1_800_000_000
    first = fc.add_harvest(uid, 150, now=day1)
    assert first["applied"] == 150 and first["harvested_count"] == 150
    assert first["remaining"] == 50 and first["daily_cap"] == 200
    second = fc.add_harvest(uid, 120, now=day1 + 60)
    assert second["applied"] == 50 and second["capped"] == 70
    assert second["harvested_count"] == 200 and second["remaining"] == 0
    daily = fc.get_daily(uid, now=day1 + 60)
    assert daily["harvested_count"] == 200 and daily["remaining"] == 0
    assert daily["status_label"] == "今日已达上限"
    # 达上限后继续累加保持 200，不溢出
    third = fc.add_harvest(uid, 10, now=day1 + 120)
    assert third["applied"] == 0 and third["harvested_count"] == 200
    # 跨日归零
    next_day = fc.get_daily(uid, now=day1 + 86400)
    assert next_day["harvested_count"] == 0 and next_day["remaining"] == 200
    assert next_day["visits_count"] == 0
    # 自定义每日上限 1~200
    fc.update_config(uid, {"daily_cap": 80}, now=day1 + 86400)
    capped = fc.add_harvest(uid, 100, now=day1 + 86410)
    assert capped["daily_cap"] == 80 and capped["applied"] == 80
    assert capped["remaining"] == 0 and capped["harvested_count"] == 80
    for bad in (0, 201, -5, True, "abc", 1.5):
        try:
            fc.update_config(uid, {"daily_cap": bad})
            raise AssertionError(f"非法 daily_cap 应被拒绝: {bad!r}")
        except ValueError:
            pass


def test_gate22a_record_visit_caps_and_logs_pagination(client):
    uid = _insert_user("g22a-logs@example.com")
    other = _insert_user("g22a-logs-other@example.com")
    login = _client_as(client.app, uid)
    now = time.time()
    fc.update_config(uid, {"daily_cap": 5}, now=now)
    first = fc.record_visit(uid, friend_name="星海旅人", friend_star=12, harvested=3,
                            crops=["粉色筑梦花"], duration_sec=2.4, status="ok",
                            note="测试", now=now)
    assert first["harvested"] == 3 and first["remaining"] == 2
    second = fc.record_visit(uid, friend_name="星海旅人", friend_star=12, harvested=4,
                             crops=["粉色筑梦花"], duration_sec=1.5, status="ok", now=now)
    assert second["harvested"] == 2 and second["capped"] == 2
    assert second["remaining"] == 0 and second["harvested_count"] == 5
    third = fc.record_visit(uid, friend_name="月光旅人", friend_star=None, harvested=0,
                            crops=[], duration_sec=0.6, status="empty", now=now)
    assert third["harvested"] == 0 and third["visits_count"] == 3
    # 严格用户隔离
    assert fc.list_logs(other, now=now)["total"] == 0
    data = fc.list_logs(uid, now=now)
    assert data["total"] == 3 and data["total_pages"] == 1
    assert len(data["logs"]) == 3
    by_name = {item["friend_name"]: item for item in data["summary"]}
    assert by_name["星海旅人"]["harvested"] == 5 and by_name["星海旅人"]["visits"] == 2
    assert by_name["月光旅人"]["harvested"] == 0

    # 造 30 条日志验证分页每页 24 条
    uid2 = _insert_user("g22a-page@example.com")
    login2 = _client_as(client.app, uid2)
    for idx in range(30):
        fc.record_visit(uid2, friend_name=f"好友{idx % 6}", friend_star=(idx % 5) + 1,
                        harvested=1, crops=["蓝色听海铃"], duration_sec=1.1,
                        status="ok", now=now + idx)
    page1 = login2.get("/api/v1/collect/logs?page=1&page_size=24").json()
    assert page1["ok"] is True and page1["total"] == 30
    assert page1["page"] == 1 and page1["page_size"] == 24 and page1["total_pages"] == 2
    assert len(page1["logs"]) == 24
    page2 = login2.get("/api/v1/collect/logs?page=2&page_size=24").json()
    assert len(page2["logs"]) == 6 and page2["page"] == 2
    assert len(page2["summary"]) == 6
    # 日志带完整字段
    sample = page1["logs"][0]
    for key in ("time", "friend_name", "friend_star", "harvested_count", "duration_sec",
                "status", "crops"):
        if key == "time":
            assert sample["created_at"]
        else:
            assert key in sample
    # 登录用户直接调用接口也可读
    status_resp = login.get("/api/v1/collect/status").json()
    assert status_resp["ok"] is True
    assert status_resp["quota"]["daily_cap"] == 5
    assert status_resp["quota"]["harvested_count"] == 5
    assert status_resp["status_label"] == "今日已达上限"


# ================================================================ 3) 单设备互斥与调度
def test_gate22a_decide_insertion_boundaries():
    idle = fcr.decide_insertion(farm_running=False, waiting=False, wake_in=None, remaining=10)
    assert idle["should_run"] is True and idle["mode"] == "direct"
    busy = fcr.decide_insertion(farm_running=True, waiting=False, wake_in=300, remaining=10)
    assert busy["should_run"] is False and busy["reason"] == "farm_busy"
    win = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=250.0, remaining=10)
    assert win["should_run"] is True and win["mode"] == "waiting_window"
    assert win["budget_seconds"] == 160.0
    edge = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=181.0, remaining=10)
    assert edge["should_run"] is True and edge["budget_seconds"] == 91.0
    too_short = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=180.0, remaining=10)
    assert too_short["should_run"] is False and too_short["reason"] == "window_too_short"
    mid = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=120.0, remaining=10)
    assert mid["should_run"] is False and mid["reason"] == "window_too_short"
    near = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=90.0, remaining=10)
    assert near["should_run"] is False and near["reason"] == "near_wake"
    near2 = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=45.0, remaining=10)
    assert near2["should_run"] is False and near2["reason"] == "near_wake"
    noquota = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=400, remaining=0)
    assert noquota["should_run"] is False and noquota["reason"] == "daily_limit"
    disabled = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=400, remaining=10,
                                    allow_waiting_window=False)
    assert disabled["should_run"] is False and disabled["reason"] == "waiting_window_disabled"
    unknown = fcr.decide_insertion(farm_running=True, waiting=True, wake_in=None, remaining=10)
    assert unknown["should_run"] is False and unknown["reason"] == "wake_unknown"


def test_gate22a_device_mutex_and_request_start_modes(env, monkeypatch):
    uid = _insert_user("g22a-sched@example.com")
    fcr.reset_runtime(uid)
    assert fcr.try_acquire_device(uid, "direct") is True
    assert fcr.try_acquire_device(uid, "collect") is False
    assert fcr.device_lease_snapshot(uid) == {"busy": True, "owner": "direct"}
    fcr.release_device(uid, "direct")
    assert fcr.try_acquire_device(uid, "collect") is True
    fcr.release_device(uid, "collect")
    assert fcr.device_lease_snapshot(uid) == {"busy": False, "owner": ""}

    called = {"worker": 0}
    def _fake_worker(manager, user_id, stop_event):
        called["worker"] = 1
        fcr.release_device(user_id, "direct")

    monkeypatch.setattr(fcr, "_direct_worker", _fake_worker)
    fake_manager = SimpleNamespace(get=lambda user_id: None)
    result = fcr.request_start(fake_manager, uid)
    assert result["started"] is True and result["mode"] == "direct"
    deadline = time.time() + 2
    while called["worker"] == 0 and time.time() < deadline:
        time.sleep(0.02)
    assert called["worker"] == 1
    # 锁被占用时拒绝并发（同一设备严禁两个 HDC 控制线程）
    assert fcr.try_acquire_device(uid, "direct") is True
    busy = fcr.request_start(fake_manager, uid)
    assert busy["started"] is False and busy["reason"] == "device_busy"
    fcr.release_device(uid, "direct")
    fcr.reset_runtime(uid)

    # 等待窗 >180s：排入穿插队列
    session = SimpleNamespace(
        snapshot=lambda: {"running": True}, phase="waiting",
        wake_at=int(time.time() + 250), collect_requested=threading.Event(),
        collect_cancel=threading.Event())
    manager2 = SimpleNamespace(get=lambda user_id: session)
    queued = fcr.request_start(manager2, uid)
    assert queued["started"] is True and queued["queued"] is True
    assert queued["mode"] == "waiting_window" and session.collect_requested.is_set()
    # 距唤醒 ≤90s：主动让出
    session.collect_requested.clear()
    session.wake_at = int(time.time() + 45)
    near = fcr.request_start(manager2, uid)
    assert near["started"] is False and near["reason"] == "near_wake"
    assert not session.collect_requested.is_set()
    # 90~180s：窗口不足不启动
    session.wake_at = int(time.time() + 130)
    short = fcr.request_start(manager2, uid)
    assert short["started"] is False and short["reason"] == "window_too_short"
    # 种植执行中：排队待本轮结束
    session.phase = "running"
    queued2 = fcr.request_start(manager2, uid)
    assert queued2["started"] is True and queued2["mode"] == "queued_after_round"
    assert session.collect_requested.is_set()
    stopped = fcr.request_stop(manager2, uid)
    assert stopped["stopped"] is True and not session.collect_requested.is_set()
    assert session.collect_cancel.is_set()
    fcr.reset_runtime(uid)


# ================================================================ 4) probe 钩子联通低库存策略
def test_gate22a_probe_available_and_fallback_to_single_crop(env):
    uid = _insert_user("g22a-probe@example.com")
    digital_twin.ensure_plots(uid)
    # 默认配置启用 + 200 配额；蓝色听海铃低库存且 auto
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C08", "stock_qty": 0, "reserve_min_qty": 4,
        "reserve_action": "auto"})
    planting_policy.update_policy(uid, {"mode": "fast_leveling",
                                        "low_stock_action": "plant_first"})
    probe = fc.probe_for_user(uid)
    assert probe["available"] is True and probe["remaining"] == 200
    assert "C08" in probe["targets"]
    # Gate 23A：低库存必保底（plant_first + auto）——即使好友采集有配额也优先接管补种
    state = planting_policy.policy_state(uid)
    assert state["reserve_override"]["active"] is True
    assert state["reserve_override"]["crop_code"] == "C08"
    decision = planting_policy.decision_for_cycle(uid, "C05", plots=[
        {"plot_no": no, "is_unlocked": True, "state": "empty", "crop_code": ""}
        for no in range(1, 21)], now=1_800_000_000)
    assert decision.mode == "single_crop"
    assert decision.reserve_counts.get("C08", 0) > 0
    assert set(decision.plot_crop_plan.values()) == {"C08"}
    # 用完 200 配额 → 钩子不可用 → 依然保持单作物补种接管
    fc.add_harvest(uid, 200)
    exhausted = fc.probe_for_user(uid)
    assert exhausted["available"] is False and exhausted["remaining"] == 0
    assert exhausted["reason"] == "quota_exhausted"
    state2 = planting_policy.policy_state(uid)
    assert state2["reserve_override"]["active"] is True
    assert state2["reserve_override"]["crop_code"] == "C08"
    assert state2["active_strategy"]["display"].startswith("保底补种 · 蓝色听海铃")
    decision2 = planting_policy.decision_for_cycle(uid, "C05", plots=[
        {"plot_no": no, "is_unlocked": True, "state": "empty", "crop_code": ""}
        for no in range(1, 21)], now=1_800_000_100)
    assert decision2.mode == "single_crop"
    assert set(decision2.plot_crop_plan.values()) == {"C08"}
    # 主策略配置未被破坏
    assert planting_policy.get_policy(uid)["mode"] == "fast_leveling"


def test_gate22a_probe_disabled_empty_streak_and_low_stock_only(env):
    uid = _insert_user("g22a-probe2@example.com")
    planting_policy.update_crop_progress(uid, {
        "crop_code": "C05", "stock_qty": 0, "reserve_min_qty": 2,
        "reserve_action": "auto"})
    fc.update_config(uid, {"enabled": False})
    off = fc.probe_for_user(uid)
    assert off["available"] is False and off["reason"] == "disabled"
    assert off["remaining"] == 0
    fc.update_config(uid, {"enabled": True, "priority_mode": "low_stock_only"})
    # 有低库存目标可用
    assert fc.probe_for_user(uid)["available"] is True
    # 连续 5 次空访 → no_targets
    for idx in range(fc.EMPTY_VISIT_MISS_LIMIT):
        fc.record_visit(uid, friend_name="空手好友", harvested=0, status="empty",
                        now=1_800_000_000 + idx)
    streak = fc.probe_for_user(uid, now=1_800_000_010)
    assert streak["available"] is False and streak["reason"] == "no_targets"
    assert streak["remaining"] == 200
    # 仅采低库存且无缺口 → no_targets（先清空全局作物保底缺口）
    db.ex("UPDATE crop_catalog SET reserve_min_qty = 0")
    uid2 = _insert_user("g22a-probe3@example.com")
    fc.update_config(uid2, {"priority_mode": "low_stock_only"})
    no_target = fc.probe_for_user(uid2)
    assert no_target["available"] is False and no_target["reason"] == "no_targets"
    # balanced 无目标仍可用（按策略巡采）
    fc.update_config(uid2, {"priority_mode": "balanced"})
    assert fc.probe_for_user(uid2)["available"] is True


# ================================================================ 5) 跨主题模板兜底
def _template(name: str) -> np.ndarray:
    return fh.load_template(ASSETS, name)


def _blank(color=(235, 240, 248), w: int = 630, h: int = 1422) -> np.ndarray:
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    frame[:, :] = color
    return frame


def _paste(frame: np.ndarray, template: np.ndarray, x: int, y: int) -> None:
    th, tw = template.shape[:2]
    frame[y:y + th, x:x + tw] = template


def test_gate22a_cross_theme_template_fallback(env):
    template = _template("friends_button")
    frame = _blank()
    # 构造换肤/变色版本：仅保留中心区域原色，外圈整体染成高饱和主题色
    themed = template.copy()
    h, w = themed.shape[:2]
    border_y = max(2, int(h * 0.12))
    border_x = max(2, int(w * 0.12))
    themed[:border_y, :] = (32, 196, 255)
    themed[h - border_y:, :] = (32, 196, 255)
    themed[:, :border_x] = (32, 196, 255)
    themed[:, w - border_x:] = (32, 196, 255)
    _paste(frame, themed, 520, 1280)
    strict = fh.match_template_cross_theme(
        frame, template, assets_dir=ASSETS, region=fh.ENTRY_REGION,
        threshold=0.90, use_fallback=False)
    assert strict["ok"] is False, f"变色模板不应被原色高分命中：{strict}"
    hit = fh.match_template_cross_theme(
        frame, template, assets_dir=ASSETS, region=fh.ENTRY_REGION,
        threshold=0.90, use_fallback=True)
    assert hit["ok"] is True
    assert hit["fallback_used"] is True
    assert hit["method"] in ("center_gray", "center_edge")
    cx, cy = hit["center"]
    assert abs(cx - (520 + template.shape[1] // 2)) <= 12
    assert abs(cy - (1280 + template.shape[0] // 2)) <= 12
    # 正常原色模板走原色快速路径
    normal = _blank()
    _paste(normal, template, 520, 1280)
    plain = fh.match_template_cross_theme(
        normal, template, assets_dir=ASSETS, region=fh.ENTRY_REGION, threshold=0.84)
    assert plain["ok"] is True and plain["method"] == "color" and plain["fallback_used"] is False
    # 不存在的图标不误报
    miss = fh.match_template_cross_theme(
        _blank(), template, assets_dir=ASSETS, region=fh.ENTRY_REGION, threshold=0.84)
    assert miss["ok"] is False and miss["center"] is None
    # 剪刀类多实例匹配同样支持跨主题兜底
    scissors = _template("small_scissors")
    sh, sw = scissors.shape[:2]
    themed_s = scissors.copy()
    sy, sx = max(2, int(sh * 0.12)), max(2, int(sw * 0.12))
    themed_s[:sy, :] = (32, 196, 255)
    themed_s[sh - sy:, :] = (32, 196, 255)
    themed_s[:, :sx] = (32, 196, 255)
    themed_s[:, sw - sx:] = (32, 196, 255)
    garden = _blank((230, 240, 228))
    _paste(garden, themed_s, 380, 700)
    hits = fh.find_instances(garden, scissors, region=fh.SCISSORS_REGION,
                             threshold=0.84, max_count=4)
    assert len(hits) == 1
    assert abs(hits[0]["center"][0] - (380 + sw // 2)) <= 12
    assert abs(hits[0]["center"][1] - (700 + sh // 2)) <= 12
    # 剪刀类多实例匹配同样支持跨主题兜底
    scissors = _template("small_scissors")
    sh, sw = scissors.shape[:2]
    themed_s = scissors.copy()
    sy, sx = max(2, int(sh * 0.12)), max(2, int(sw * 0.12))
    themed_s[:sy, :] = (32, 196, 255)
    themed_s[sh - sy:, :] = (32, 196, 255)
    themed_s[:, :sx] = (32, 196, 255)
    themed_s[:, sw - sx:] = (32, 196, 255)
    garden = _blank((230, 240, 228))
    _paste(garden, themed_s, 380, 700)
    hits = fh.find_instances(garden, scissors, region=fh.SCISSORS_REGION,
                             threshold=0.84, max_count=4)
    assert len(hits) == 1
    assert abs(hits[0]["center"][0] - (380 + sw // 2)) <= 12
    assert abs(hits[0]["center"][1] - (700 + sh // 2)) <= 12


# ================================================================ 6) 引擎闭环（真实模板合成帧）
class _FakeEngine:
    def __init__(self, frames, ocr=None):
        self.frames = list(frames)
        self.index = 0
        self.clicks: list[tuple[int, int]] = []
        self.back_calls = 0
        self.ocr = dict(ocr or {})
        self.runner = SimpleNamespace(device=SimpleNamespace(
            recognize=self._recognize, _input=self._input))

    def _screenshot(self):
        idx = min(self.index, len(self.frames) - 1)
        self.index += 1
        return Image.fromarray(cv2.cvtColor(self.frames[idx], cv2.COLOR_BGR2RGB))

    def _click(self, point):
        self.clicks.append((int(point[0]), int(point[1])))

    def _wait(self, seconds):
        return None

    def _back(self):
        self.back_calls += 1

    def _recognize(self, image, name, language="chi_sim+eng", psm="6", **kw):
        for key, value in self.ocr.items():
            if name.startswith(key):
                return value
        return ""

    def _input(self, *args):
        return ""


def _own_garden_frame() -> np.ndarray:
    frame = _blank((230, 240, 230))
    _paste(frame, _template("friends_button"), 540, 1300)
    return frame


def _list_frame(with_scissors: bool = True) -> np.ndarray:
    """Gate 22A-v3：合成好友列表页（标题模板 + 右侧橙色「拜访」按钮 + 行内 ✂️ 像素）。"""
    frame = _blank((240, 236, 228))
    _paste(frame, _template("list_title"), 40, 160)
    if with_scissors:
        _paste(frame, _template("list_scissors"), 90, 420)
        # 橙色「拜访」按钮（x 0.78~0.88W, 中心 y=0.5H）与头像右下角橙色 ✂️ 手柄像素
        h, w = frame.shape[:2]
        by = int(h * 0.5)
        cv2.rectangle(frame, (int(w * 0.78), by - 19), (int(w * 0.88), by + 19),
                      (60, 140, 240), -1)
        cv2.circle(frame, (int(w * 0.23), by + int(h * 0.011)), 12, (60, 120, 220), -1)
    return frame


def _friend_garden_frame() -> np.ndarray:
    frame = _blank((228, 242, 232))
    # Gate 22A-v3：先铺饱和花色块（粉紫，让纯种判定识别到明确花种色相），再贴剪刀模板
    cv2.rectangle(frame, (160, 640), (520, 900), (190, 80, 230), -1)
    _paste(frame, _template("large_scissors"), 200, 600)
    _paste(frame, _template("small_scissors"), 380, 700)
    return frame


def test_gate22a_harvester_engine_full_flow_and_quota(env):
    uid = _insert_user("g22a-engine@example.com")
    fc.update_config(uid, {"daily_cap": 200, "max_visits_per_run": 1,
                           "click_interval_ms": 50})
    logs: list[str] = []
    frames = [_own_garden_frame(), _list_frame(), _friend_garden_frame(),
              _list_frame(), _own_garden_frame()]
    engine = _FakeEngine(frames, ocr={"friend_header_name": "抹嘴",
                                      "friend_header_star": "星 12",
                                      "friend_list_row_name": "抹嘴",
                                      "friend_list_row_domain": "凝珀星",
                                      "friend_total": "好友数量(296/500)"})
    config_data = fc.get_config(uid)
    harvester = fh.FriendHarvester(
        engine, engine.runner, uid, config=config_data,
        service=SimpleNamespace(remaining_for=fc.remaining_for,
                                record_visit=fc.record_visit),
        assets_dir=ASSETS, log=logs.append,
        should_stop=lambda: False)
    result = harvester.run()
    assert result.visits == 1
    assert result.harvested == 2, logs
    assert result.stop_reason == "max_visits"
    # 点击：好友入口 + 列表剪刀 + 大/小剪刀各一次
    assert len(engine.clicks) >= 4
    # Gate 22A-v3：进入好友花园后不再返回列表（改用底部好友条切换），无需 Back
    assert any("本次巡采结束" in line for line in logs)
    daily = fc.get_daily(uid)
    assert daily["harvested_count"] == 2 and daily["visits_count"] == 1
    data = fc.list_logs(uid)
    assert data["total"] == 1
    log = data["logs"][0]
    assert log["friend_name"] == "抹嘴" and log["friend_star"] == 12
    assert log["harvested_count"] == 2 and log["status"] == "ok"
    # Gate 22A-v2：自动模式按策略优先花种归因（高星优先按生长时长最长花种轮流记入）
    assert isinstance(log["crops"], list) and len(log["crops"]) == 2
    assert any("好友采集" in line for line in logs)


def test_gate22a_harvester_respects_daily_quota_cap(env):
    uid = _insert_user("g22a-engine-cap@example.com")
    fc.update_config(uid, {"daily_cap": 1, "max_visits_per_run": 5})
    fc.add_harvest(uid, 0)
    frames = [_own_garden_frame(), _list_frame(), _friend_garden_frame(),
              _list_frame(), _own_garden_frame()]
    engine = _FakeEngine(frames, ocr={"friend_header_name": "抹嘴",
                                      "friend_list_row_name": "抹嘴",
                                      "friend_list_row_domain": "凝珀星"})
    harvester = fh.FriendHarvester(
        engine, engine.runner, uid, config=fc.get_config(uid),
        service=SimpleNamespace(remaining_for=fc.remaining_for,
                                record_visit=fc.record_visit),
        assets_dir=ASSETS, log=lambda text: None)
    result = harvester.run()
    # 每日上限 1 朵：只点击一次并截断，不再进入第二位好友（Gate 23E：满额即停 quota_full）
    assert result.harvested == 1
    assert result.visits == 1
    assert result.stop_reason == "quota_full"
    daily = fc.get_daily(uid)
    assert daily["harvested_count"] == 1 and daily["remaining"] == 0
    assert fc.list_logs(uid)["logs"][0]["harvested_count"] == 1


def test_gate22a_harvester_empty_when_no_entry(env):
    uid = _insert_user("g22a-engine-none@example.com")
    engine = _FakeEngine([_blank()])
    harvester = fh.FriendHarvester(
        engine, engine.runner, uid, config=fc.get_config(uid),
        service=SimpleNamespace(remaining_for=fc.remaining_for,
                                record_visit=fc.record_visit),
        assets_dir=ASSETS)
    result = harvester.run()
    assert result.visits == 0 and result.harvested == 0
    assert result.stop_reason == "entry_not_found"
    assert fc.get_daily(uid)["harvested_count"] == 0


# ================================================================ 7) REST API + 页面契约
def test_gate22a_collect_api_auth_config_and_start_stop(client, monkeypatch):
    uid = _insert_user("g22a-api@example.com")
    login = _client_as(client.app, uid)
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/collect/status").status_code == 401
        assert anon.patch("/api/v1/collect/config", json={"daily_cap": 100}).status_code == 401
        assert anon.post("/api/v1/collect/start").status_code == 401
        assert anon.post("/api/v1/collect/stop").status_code == 401
        assert anon.get("/api/v1/collect/logs").status_code == 401

    status = login.get("/api/v1/collect/status").json()
    assert status["ok"] is True
    assert status["quota"] == {"harvested_count": 0, "daily_cap": 200,
                               "remaining": 200, "visits_count": 0}
    assert status["config"]["priority_mode"] == "balanced"
    assert status["status_label"] == "空闲"
    assert status["device_busy"] is False
    assert isinstance(status["low_stock_targets"], list)

    patched = login.patch("/api/v1/collect/config", json={
        "daily_cap": 150, "priority_mode": "low_stock_only",
        "enabled": True, "allow_waiting_window": False,
        "max_visits_per_run": 8, "scroll_speed": 700, "click_interval_ms": 300})
    assert patched.status_code == 200
    cfg = patched.json()["config"]
    assert cfg["daily_cap"] == 150 and cfg["priority_mode"] == "low_stock_only"
    assert cfg["allow_waiting_window"] is False and cfg["max_visits_per_run"] == 8
    assert cfg["scroll_speed"] == 700 and cfg["click_interval_ms"] == 300

    for bad in ({"daily_cap": 0}, {"daily_cap": 201}, {"daily_cap": "x"},
                {"priority_mode": "bogus"}, {"max_visits_per_run": 0},
                {"max_visits_per_run": 101}, {"scroll_speed": 50},
                {"click_interval_ms": 10}, {"enabled": "maybe"}, {"unknown": 1}):
        resp = login.patch("/api/v1/collect/config", json=bad)
        assert resp.status_code == 400, (bad, resp.status_code, resp.text)

    # start/stop 路由契约（mock 调度器，避免真实设备）
    monkeypatch.setattr(fcr, "request_start", lambda manager, user_id: {
        "started": True, "queued": False, "mode": "direct",
        "reason": "farm_idle", "message": "已开始好友采集"})
    started = login.post("/api/v1/collect/start", json={})
    assert started.status_code == 200
    assert started.json()["ok"] is True and started.json()["started"] is True
    assert started.json()["mode"] == "direct"
    monkeypatch.setattr(fcr, "request_stop", lambda manager, user_id: {
        "stopped": True, "queued_cancelled": False})
    stopped = login.post("/api/v1/collect/stop", json={})
    assert stopped.status_code == 200 and stopped.json()["stopped"] is True


def test_gate22a_collect_page_and_assets_contract(client):
    """Gate 22A-fix2：/app/collect 独立页面 + collect.js 契约；farm 页面不再含采集卡片。"""
    uid = _insert_user("g22a-web@example.com")
    login = _client_as(client.app, uid)
    raw = login.get("/app/collect", follow_redirects=False)
    assert raw.status_code == 200
    html = login.get("/app/collect").text
    farm_html = login.get("/app/farm").text
    js = (STATIC / "collect.js").read_text(encoding="utf-8")
    farm_js = (STATIC / "farm.js").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")

    # 侧边栏：好友采集位于自动种植正下方、添加好友上方，无 P2 徽标
    rail = html[html.index('<aside class="rail"'):html.index("</aside>")]
    assert rail.index('href="/app/farm"') < rail.index('href="/app/collect"') \
        < rail.index('href="/app/friends"')
    assert "好友采集<span" not in rail

    # 页面结构：顶栏仅开关（无开始采集按钮）、KPI 4 格、模式区、流水、底部高级设置
    for marker in (
        'id="collectSummary"', 'id="collectEnabled"', 'id="collectKpiQuota"',
        'id="collectKpiVisits"', 'id="collectKpiHarvested"', 'id="collectKpiKinds"',
        'id="collectQuotaFill"', 'id="collectKpiQuotaBar"',
        'id="collectModeTypeSeg"', 'data-collect-mode-type="auto"',
        'data-collect-mode-type="manual"', "自动模式", "手动模式",
        'id="collectAutoStrategies"', 'data-collect-strategy="high_star"',
        'data-collect-strategy="low_stock"', 'data-collect-strategy="long_cycle"',
        'data-collect-strategy="fast_cap"', "高星优先", "库存优先", "高耗时优先", "极速满额",
        "生效中", 'id="collectManualEditor"', 'id="collectManualCrop"',
        'id="collectManualQty"', 'id="collectManualAdd"', 'id="collectManualList"',
        'id="collectLogsBody"', 'id="collectPager"',
        'id="collectAdvanced"', "高级设置", 'id="collectAllowWindow"',
        'id="collectRecordProfile"', 'id="collectSharePlaza"', 'id="collectDailyCap"',
        'id="collectMaxVisits"', 'id="collectScrollSpeed"', 'id="collectClickInterval"',
        "好友采集", "今日配额", "拜访好友", "采集花朵", "采集种类",
    ):
        assert marker in html, f"/app/collect 缺少标记 {marker}"
    # 顶栏无开始采集按钮；冗余提示语已删除
    assert 'id="collectToggle"' not in html
    assert "开始采集" not in html
    assert "自动策略单选生效，手动与自动严格互斥" not in html
    # 高级设置位于流水之后（页面最底部）
    assert html.index('id="collectPager"') < html.index('id="collectAdvanced"')
    # 自动种植页不再包含采集卡片
    assert 'id="collectSection"' not in farm_html
    for forbidden in ("onclick=", "window.alert", "window.confirm", "window.prompt"):
        assert forbidden not in html
    assert "<h1" not in html

    # collect.js 契约：无开始采集逻辑；farm.js 不再包含采集逻辑
    for token in (
        "/api/v1/collect/status", "/api/v1/collect/config", "/api/v1/collect/logs",
        "已自动保存", "data-collect-mode-type", "data-collect-strategy",
        "renderStatus", "renderLogs", "renderManual", "loadStatus", "loadLogs",
        "commitConfig", "page_size", "今日尚无采集记录", "collectPager",
    ):
        assert token in js, f"collect.js 缺少逻辑 {token}"
    for forbidden in ("window.confirm", "window.alert", "window.prompt",
                      "collectToggle", "/api/v1/collect/start"):
        assert forbidden not in js, f"collect.js 不应包含 {forbidden}"
    for forbidden in ("loadCollectStatus", "bindCollectEvents", "collectToggle",
                      "/api/v1/collect/status"):
        assert forbidden not in farm_js, f"farm.js 不应再包含 {forbidden}"

    # CSS：独立页样式段，无硬编码色值
    section = css[css.index("Gate 22A-fix2 · 好友采集独立页"):]
    for token in (".collect-kpi-grid", "repeat(4, minmax(0, 1fr))",
                  ".collect-kpi-card", ".collect-kpi-bar", "height: 3px",
                  ".collect-strategy-card", "border-color: var(--accent)",
                  ".collect-manual-editor", ".collect-adv-fold",
                  "outline: none", "box-shadow: none"):
        assert token in section, f"Gate 22A-fix2 CSS 缺少 {token}"
    assert "#" not in section and "rgb(" not in section and "rgba(" not in section
