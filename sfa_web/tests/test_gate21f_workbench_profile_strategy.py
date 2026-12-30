"""Gate 21F：自动种植工作台重构（个人资料每日采集 + 3 套系统推荐方案 + UI 精修）。

覆盖：
  1. v21→v22 幂等迁移与 user_game_profile 多用户严格隔离、保守合并写入、标记重采；
  2. 真机 1280×2832 截图 OCR 实测文本（含噪声）解析：昵称 / ID / 6 颗 / 13,317 朵 / 6 枚 / 651 / 徽章；
  3. 每日首次进园采集编排：点击头像→弹窗 OCR→点击 × 回园→落库；同日去重、跨日重采、标记重采重跑；
  4. 采集异常隔离（不影响主收种）与 FarmStopped / InterruptedError 透传；
  5. generate_recommended_plans 在空地=0（20 格全部生长中）时仍输出 3 套非零方案；
  6. GET /profile、POST /profile/refresh、PUT /crop-progress 权限与校验；
  7. Web 工作台（资料卡 / 合并订单卡 / 推荐方案 / 进度校准 / 无滚动条画笔栏 / 精修棋盘）契约。
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sfa_web import config, db, security
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.farm_core.farm import FarmStopped
from sfa_web.services import digital_twin
from sfa_web.services import game_profile as gp

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
NOW = 1_800_000_000.0
SH = ps.SHANGHAI_TZ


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


def _crop(code: str, name: str, minutes: int, *, unlocked: bool = True,
          tiers=None, current_tier: int = 1, harvested: int = 0) -> dict:
    return {
        "crop_code": code, "name": name, "grow_minutes": minutes,
        "planet": "地球", "is_unlocked": unlocked, "current_tier": current_tier,
        "harvested_qty": harvested,
        "stage_tiers": tiers if tiers is not None else [
            {"tier": 1, "need_qty": 10, "exp": 5}, {"tier": 2, "need_qty": 30, "exp": 8}],
    }


def _plot(no: int, state: str = "empty", *, unlocked: bool = True,
          crop_code: str = "") -> dict:
    return {"plot_no": no, "is_unlocked": unlocked, "state": state,
            "crop_code": crop_code}


# ================================================================ 1) 迁移、隔离与 CRUD
def test_v21_to_v22_migration_idempotent_and_profile_isolation(env):
    u1 = _insert_user("g21f-mig1@example.com")
    u2 = _insert_user("g21f-mig2@example.com")
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("DROP TABLE IF EXISTS user_game_profile")
    raw.execute("PRAGMA user_version = 21")
    raw.commit()
    raw.close()

    db.init()
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 31
    cols = [row[1] for row in check.execute("PRAGMA table_info(user_game_profile)")]
    assert cols == ["user_id", "game_nickname", "star_id", "explored_days", "points",
                    "planets_count", "total_flowers", "badges_count", "total_energy",
                    "active_badge", "collected_day", "updated_at", "share_to_plaza",
                    "backpack_synced_date", "stock_dirty", "stock_dirty_reason",
                    "profile_synced_at", "backpack_synced_at", "backpack_attempt_at"]
    check.close()

    empty = gp.get_profile(u1, now=NOW)
    assert empty["has_data"] is False and empty["collected_today"] is False
    assert empty["game_nickname"] == "" and empty["star_id"] == ""
    assert empty["points"] is None and empty["planets_count"] is None
    assert empty["status_label"] == "待首次采集"

    day1 = gp.game_day(NOW)
    day2 = gp.game_day(NOW + 86400)
    saved = gp.save_profile(u1, {
        "game_nickname": "抹嘴", "star_id": "1113838907", "explored_days": 21,
        "points": 3660, "planets_count": 6, "total_flowers": 13317,
        "badges_count": 6, "total_energy": 651, "active_badge": "点亮凝珀星",
    }, day=day1, now=NOW)
    assert saved["has_data"] is True and saved["collected_today"] is True
    assert saved["game_nickname"] == "抹嘴" and saved["total_flowers"] == 13317
    assert saved["active_badge"] == "点亮凝珀星"
    assert saved["status_label"] == "今日已同步"

    # 多用户严格隔离
    other = gp.get_profile(u2, now=NOW)
    assert other["has_data"] is False and other["star_id"] == ""

    # 保守合并：本次未识别出的字段保留旧值
    merged = gp.save_profile(u1, {
        "game_nickname": "", "star_id": "", "explored_days": None,
        "points": 4000, "planets_count": None, "total_flowers": None,
        "badges_count": None, "total_energy": None, "active_badge": "",
    }, day=day2, now=NOW + 86400)
    assert merged["game_nickname"] == "抹嘴" and merged["star_id"] == "1113838907"
    assert merged["points"] == 4000 and merged["total_flowers"] == 13317
    assert merged["collected_day"] == day2

    # 标记重采：collected_day 置空但保留旧资料
    refreshed = gp.request_refresh(u1, now=NOW + 86400)
    assert refreshed["has_data"] is True and refreshed["collected_day"] == ""
    assert refreshed["refresh_pending"] is True and refreshed["collected_today"] is False
    assert refreshed["game_nickname"] == "抹嘴"
    assert refreshed["status_label"] == "待重新采集"

    # 无资料用户标记重采也不报错
    pending = gp.request_refresh(u2, now=NOW)
    assert pending["has_data"] is False and pending["status_label"] == "待首次采集"


def test_game_day_timezone_boundary():
    # 2026-12-27 23:30 UTC = 东八区 2026-12-28 07:30
    utc_dt = datetime(2026, 12, 27, 23, 30, tzinfo=UTC)
    assert gp.game_day(utc_dt) == "2026-12-28"
    assert gp.game_day(datetime(2026, 12, 27, 23, 59, tzinfo=SH)) == "2026-12-27"
    assert gp.game_day(datetime(2026, 12, 28, 0, 1, tzinfo=SH)) == "2026-12-28"


# ================================================================ 2) 真机 OCR 文本解析
def test_gate21f_profile_parsers_real_device_ocr_samples():
    """以下均为真机 1280×2832 截图多预处理变体 OCR 实测原样输出（含噪声）。"""
    assert gp.parse_points("积分: $8 3,660") == 3660
    assert gp.parse_points("积分: 3,660") == 3660
    assert gp.parse_points("积分：3,660") == 3660
    assert gp.parse_explored_days("已探索21天") == 21
    assert gp.parse_explored_days("已探索 21 天") == 21
    assert gp.parse_nickname("抹嘴") == "抹嘴"
    assert gp.parse_nickname("个人资料\n抹嘴\n星空专属ID:1113838907") == "抹嘴"
    assert gp.parse_star_id("星空专属ID:1113838907") == "1113838907"
    assert gp.parse_star_id("星空专属|D:1113838907 图") == "1113838907"
    assert gp.parse_metric("6颗", "颗") == 6
    assert gp.parse_metric("13,317朵", "朵") == 13317
    assert gp.parse_metric("13.317采", "朵") == 13317
    assert gp.parse_metric("6枚", "枚") == 6
    assert gp.parse_metric("6权", "枚", allow_plain=False) is None
    assert gp.parse_metric("6权", "枚", allow_plain=True) == 6
    # OCR 截断噪声（13,31 TAR）不得误判为 13
    assert gp.parse_metric("13,31 TAR", "朵", allow_plain=False) is None
    assert gp.parse_int_text("651") == 651
    assert gp.parse_active_badge("| 点亮凝珀星 |") == "点亮凝珀星"
    assert gp.parse_active_badge("佩戴中\n点亮凝珀星\n恒久的力量") == "点亮凝珀星"

    combined = ("个人资料\n抹嘴\n星空专属ID:1113838907\n"
                "6颗\n13,317朵\n6枚\n651\n佩戴中\n点亮凝珀星\n恒久的力量")
    parsed = gp.parse_profile_lines(combined)
    assert parsed["game_nickname"] == "抹嘴"
    assert parsed["star_id"] == "1113838907"
    assert parsed["planets_count"] == 6
    assert parsed["total_flowers"] == 13317
    assert parsed["badges_count"] == 6
    assert parsed["active_badge"] == "点亮凝珀星"


# ================================================================ 3) 采集编排（假设备 + 合成帧）
OCR_FIXTURE = [
    ("gp_title_", "个人资料"),
    ("gp_points_", "积分: $8 3,660"),
    ("gp_explored_", "已探索 21 天"),
    ("gp_nick_", "抹嘴"),
    ("gp_id_", "星空专属ID:1113838907"),
    ("gp_planet_", "6颗"),
    ("gp_flowers_", "13,317朵"),
    ("gp_badges_", "6枚"),
    ("gp_energy_", "651"),
    ("gp_badge_", "| 点亮凝珀星 |"),
]


class _FakeDevice:
    def __init__(self, overrides=None, fail=None):
        self.calls: list[tuple] = []
        self.overrides = dict(overrides or {})
        self.fail = fail

    def recognize(self, image, name, language="eng", psm="6", whitelist=None, **kw):
        self.calls.append((name, psm, language, whitelist))
        if self.fail is not None:
            raise self.fail
        for prefix, text in self.overrides.items():
            if name.startswith(prefix):
                return text
        for prefix, text in OCR_FIXTURE:
            if name.startswith(prefix):
                return text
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


def _make_frames():
    garden = Image.new("RGB", (gp.REF_W, gp.REF_H), (30, 60, 40))
    popup = Image.new("RGB", (gp.REF_W, gp.REF_H), (60, 100, 160))
    draw = ImageDraw.Draw(popup)
    # 「佩戴中」蓝色标签带（y 1768~1819），用于定位徽章名称条
    draw.rectangle((810, 1768, 950, 1819), fill=(82, 163, 245))
    draw.rectangle((430, 470, 850, 590), fill=(210, 225, 245))
    return garden, popup


def _make_engine(uid: int, device, *, shots=None, logs=None):
    garden, popup = _make_frames()
    logs = logs if logs is not None else []
    runner = SimpleNamespace(owner_user_id=uid, device=device,
                             log=logs.append, wait=lambda seconds: None)
    engine = _FakeEngine(runner, shots or [popup, garden])
    return engine, garden, logs


def test_gate21f_collect_if_due_daily_dedupe_and_refresh(env):
    uid = _insert_user("g21f-collect@example.com")
    device = _FakeDevice()
    engine, garden, logs = _make_engine(uid, device)

    first = gp.collect_if_due(engine, garden, now=NOW)
    assert first is not None and first["collected"] is True
    assert first["returned_home"] is True
    assert len(engine.clicks) == 2
    # 点击坐标已映射到 852×1920 虚拟坐标系
    assert 0 <= engine.clicks[0][0] < 852 and 0 <= engine.clicks[0][1] < 1920
    assert 0 <= engine.clicks[1][0] < 852 and 0 <= engine.clicks[1][1] < 1920

    saved = gp.get_profile(uid, now=NOW)
    assert saved["game_nickname"] == "抹嘴" and saved["star_id"] == "1113838907"
    assert saved["explored_days"] == 21 and saved["points"] == 3660
    assert saved["planets_count"] == 6 and saved["total_flowers"] == 13317
    assert saved["badges_count"] == 6 and saved["total_energy"] == 651
    assert saved["active_badge"] == "点亮凝珀星"
    assert saved["collected_day"] == gp.game_day(NOW)
    assert saved["collected_today"] is True
    assert any("[个人资料]" in line for line in logs)

    # 同日第二次进园：跳过且不再触发 OCR / 点击
    calls_before = len(device.calls)
    clicks_before = len(engine.clicks)
    second = gp.collect_if_due(engine, garden, now=NOW + 600)
    assert second.get("skipped") is True and second.get("reason") == "synced_recently"
    assert len(device.calls) == calls_before
    assert len(engine.clicks) == clicks_before

    # 跨日自动重采
    engine.shot_calls = 0
    next_day = gp.collect_if_due(engine, garden, now=NOW + 86400)
    assert next_day is not None and next_day["collected"] is True
    assert len(device.calls) > calls_before
    assert gp.get_profile(uid, now=NOW + 86400)["collected_day"] == gp.game_day(NOW + 86400)

    # 标记重采（collected_day 置空）后同日也可再次采集
    gp.request_refresh(uid, now=NOW + 86400)
    engine.shot_calls = 0
    calls_pre = len(device.calls)
    again = gp.collect_if_due(engine, garden, now=NOW + 86500)
    assert again is not None and again["collected"] is True
    assert len(device.calls) > calls_pre


def test_gate21f_collect_isolation_across_users(env):
    u1 = _insert_user("g21f-iso1@example.com")
    u2 = _insert_user("g21f-iso2@example.com")
    d1 = _FakeDevice()
    e1, garden, _ = _make_engine(u1, d1)
    assert gp.collect_if_due(e1, garden, now=NOW)["collected"] is True

    d2 = _FakeDevice({"gp_nick_": "星海旅人", "gp_id_": "2222222222"})
    e2, garden2, _ = _make_engine(u2, d2)
    assert gp.collect_if_due(e2, garden2, now=NOW)["collected"] is True

    p1 = gp.get_profile(u1, now=NOW)
    p2 = gp.get_profile(u2, now=NOW)
    assert p1["game_nickname"] == "抹嘴" and p1["star_id"] == "1113838907"
    assert p2["game_nickname"] == "星海旅人" and p2["star_id"] == "2222222222"
    assert p2["planets_count"] == 6  # 其他字段来自同一份 OCR 夹具


def test_gate21f_collect_failure_isolation_and_stop_propagation(env):
    uid = _insert_user("g21f-fail@example.com")
    # OCR 抛普通异常：按未命中处理（弹窗标题识别失败），不中断主流程也不写库
    bad = _FakeDevice(fail=RuntimeError("tesseract crash"))
    engine, garden, _ = _make_engine(uid, bad)
    result = gp.collect_if_due(engine, garden, now=NOW)
    assert result is not None and result["collected"] is False
    assert result["reason"] == "popup_not_found"
    assert gp.get_profile(uid, now=NOW)["has_data"] is False

    # 点击阶段抛普通异常：隔离为失败结果，仍不影响主收种
    engine_boom, garden_boom, _ = _make_engine(uid, _FakeDevice())
    engine_boom._click = mock.Mock(side_effect=RuntimeError("hdc broken"))
    boom = gp.collect_if_due(engine_boom, garden_boom, now=NOW)
    assert boom is not None and boom["collected"] is False and boom["reason"] == "error"
    assert "hdc broken" in boom["error"]
    assert gp.get_profile(uid, now=NOW)["has_data"] is False

    # 弹窗标题未识别：判定弹窗未打开，不落库
    no_popup = _FakeDevice({"gp_title_": "风景"})
    engine2, garden2, logs2 = _make_engine(uid, no_popup)
    res2 = gp.collect_if_due(engine2, garden2, now=NOW)
    assert res2["collected"] is False and res2["reason"] == "popup_not_found"
    assert gp.get_profile(uid, now=NOW)["has_data"] is False
    assert any("未识别到" in line for line in logs2)

    # 暂停/中断信号必须原样透传
    stopped = _FakeDevice(fail=FarmStopped("已暂停。"))
    engine3, garden3, _ = _make_engine(uid, stopped)
    with pytest.raises(FarmStopped):
        gp.collect_if_due(engine3, garden3, now=NOW)
    interrupted = _FakeDevice(fail=InterruptedError("中断"))
    engine4, garden4, _ = _make_engine(uid, interrupted)
    with pytest.raises(InterruptedError):
        gp.collect_if_due(engine4, garden4, now=NOW)


def test_gate21f_blueprint_engine_hook_isolates_and_logs(env):
    uid = _insert_user("g21f-hook@example.com")
    device = _FakeDevice()
    engine, garden, logs = _make_engine(uid, device)
    hook = SimpleNamespace(
        _twin_uid=uid,
        runner=engine.runner,
        _twin_uid_of=lambda runner: uid,
        _say=lambda text: logs.append(text),
        _click=engine._click,
        _screenshot=engine._screenshot,
    )
    # 正常采集：输出 [个人资料] 日志
    be.BlueprintEngine._collect_game_profile_once(hook, garden, NOW)
    assert any("顺路同步完成" in line for line in logs)
    assert gp.get_profile(uid, now=NOW)["has_data"] is True

    # 服务层普通异常被吞掉，仅记录不影响收种
    logs2: list[str] = []
    hook2 = SimpleNamespace(
        _twin_uid=uid + 1000,
        runner=SimpleNamespace(owner_user_id=uid + 1000, log=lambda s: None),
        _twin_uid_of=lambda runner: uid + 1000,
        _say=lambda text: logs2.append(text),
    )
    with mock.patch.object(gp, "collect_if_due", side_effect=RuntimeError("boom")):
        be.BlueprintEngine._collect_game_profile_once(hook2, garden, NOW)
    assert any("采集失败" in line and "boom" in line for line in logs2)

    # FarmStopped 仍透传
    with (mock.patch.object(gp, "collect_if_due", side_effect=InterruptedError("stop")),
          pytest.raises(InterruptedError)):
        be.BlueprintEngine._collect_game_profile_once(hook2, garden, NOW)

    # Gate 22A-v3：个人资料/背包支线后置到本轮核心收种完成之后（严禁插队在收种前）
    source = (WEB / "farm_core" / "blueprint_engine.py").read_text(encoding="utf-8")
    assert "self._collect_game_profile_once(self._twin_last_image or image, now)" in source
    assert source.index("self._run_twin_cycle(image, rows, layout, now)") < \
        source.index("self._collect_game_profile_once(self._twin_last_image or image, now)")
    assert "self._collect_game_profile_once(image, now)" not in source


# ================================================================ 4) 3 套系统推荐方案
def _all_growing_plots() -> list[dict]:
    plots = []
    for no in range(1, 25):
        if no <= 20:
            code = "C01" if no <= 10 else "C05"
            plots.append(_plot(no, "growing", crop_code=code))
        else:
            plots.append(_plot(no, "locked", unlocked=False))
    return plots


def test_gate21f_recommended_plans_nonzero_when_no_empty_plots():
    crops = [
        _crop("C01", "黄色向日葵", 1,
              tiers=[{"tier": 1, "need_qty": 10, "exp": 5},
                     {"tier": 2, "need_qty": 30, "exp": 8}], harvested=4),
        _crop("C05", "粉色筑梦花", 180,
              tiers=[{"tier": 1, "need_qty": 8, "exp": 12},
                     {"tier": 2, "need_qty": 20, "exp": 15}]),
        _crop("C10", "霞汐水晶莲", 240,
              tiers=[{"tier": 1, "need_qty": 12, "exp": 20},
                     {"tier": 2, "need_qty": 24, "exp": 30}]),
    ]
    plots = _all_growing_plots()
    assert sum(1 for plot in plots if plot["state"] == "empty") == 0
    now_dt = datetime(2026, 12, 27, 14, 0, tzinfo=SH)
    plans = ps.generate_recommended_plans(
        crops, plots, {"planets_count": 6}, {"mode": "single_crop"}, now_dt)
    assert [plan.key for plan in plans] == ["fast_leveling", "day_night", "long_cycle"]
    assert [plan.title for plan in plans] == ["极速升阶", "昼夜平衡", "长效省电"]
    for plan in plans:
        assert plan.unlocked_plots == 20
        assert plan.primary_crop_name in {"黄色向日葵", "粉色筑梦花", "霞汐水晶莲"}
        assert plan.remaining_qty > 0, plan.key
        assert plan.rounds > 0, plan.key
        assert plan.total_minutes > 0, plan.key
        assert plan.total_label and plan.total_label != "0 分钟"
        assert plan.bullets and all(isinstance(line, str) and line for line in plan.bullets)
        assert plan.plan and len(plan.plan) == 20
        assert plan.policy_patch.get("mode") == plan.mode

    fast, day, long_plan = plans
    # 方案 1：极速升阶 → 1 分钟花 C01 主种，次选 C05，差 10-4=6 朵，1 轮 1 分钟
    assert fast.primary_crop_code == "C01" and fast.primary_crop_name == "黄色向日葵"
    assert fast.secondary_crop_code == "C05"
    assert fast.target_tier_from == 1 and fast.target_tier_to == 2
    assert fast.remaining_qty == 6 and fast.rounds == 1 and fast.total_minutes == 1
    assert fast.exp_reward == 5 and fast.wakeups_per_day == 1440
    assert "黄色向日葵" in fast.summary and "1阶→2阶" in fast.summary
    assert "防溢出次选" in " ".join(fast.bullets)
    # 缺口 6 < 满田 20：6 格主种 + 14 格次选
    assert list(fast.plan.values()).count("C01") == 6
    assert list(fast.plan.values()).count("C05") == 14

    # 方案 2：昼夜平衡 → 白天 ≥120 分钟选 C05（180），夜间 C01（1 分钟）
    assert day.primary_crop_code == "C05" and day.primary_crop_name == "粉色筑梦花"
    assert day.secondary_crop_code == "C01"
    assert day.policy_patch == {"mode": "day_night", "day_start": "08:30",
                                "day_end": "22:00", "day_min_minutes": 120}
    assert day.wakeups_per_day == (22 * 60 + 0 - (8 * 60 + 30)) // 180
    assert day.days_needed > 0
    assert "粉色筑梦花" in day.summary and "黄色向日葵" in day.summary

    # 方案 3：长效省电 → 优先 ≥180 分钟里最长的 C10（240 分钟），单日 6 次唤醒
    assert long_plan.primary_crop_code == "C10" and long_plan.primary_crop_name == "霞汐水晶莲"
    assert long_plan.primary_grow_minutes == 240 and long_plan.wakeups_per_day == 6
    assert long_plan.remaining_qty == 12 and long_plan.rounds == 1
    assert long_plan.total_minutes == 240 and long_plan.days_needed > 0
    assert "长效省电" in long_plan.summary


def test_gate21f_long_cycle_mode_selection():
    crops = [_crop("C01", "黄色向日葵", 1), _crop("C05", "粉色筑梦花", 180),
             _crop("C10", "霞汐水晶莲", 240)]
    plots = [_plot(1), _plot(2), _plot(3)]
    decision = ps.select_plot_crop_plan(
        {"mode": "long_cycle"}, crops, plots, "C01",
        datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert decision.mode == "long_cycle" and decision.active_phase == "long"
    assert decision.plot_crop_plan == {1: "C10", 2: "C10", 3: "C10"}
    assert "长效省电" in decision.summary_text and "240 分钟/轮" in decision.summary_text
    # 无空地时仍给出主种说明
    empty_decision = ps.select_plot_crop_plan(
        {"mode": "long_cycle"}, crops, [_plot(1, "growing", crop_code="C01")], "C01",
        datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert empty_decision.plot_crop_plan == {}
    assert "霞汐水晶莲" in empty_decision.summary_text


def test_gate21f_policy_api_returns_nonzero_recommendations_even_full_growing(env, client):
    uid = _insert_user("g21f-plans-api@example.com")
    login = _client_as(client.app, uid)
    body = login.get("/api/v1/twin/policy").json()
    assert body["ok"] is True
    plans = body["recommended_plans"]
    assert [plan["key"] for plan in plans] == ["fast_leveling", "day_night", "long_cycle"]
    for plan in plans:
        assert plan["remaining_qty"] > 0 and plan["rounds"] > 0 and plan["total_minutes"] > 0
        assert plan["primary_crop_name"] and plan["unlocked_plots"] == 20
    # 20 格全部设为生长中（空地 = 0）
    stamp = int(NOW)
    for no in range(1, 21):
        digital_twin.update_plot(uid, no, {
            "state": "growing", "crop_code": "C01", "planted_at": stamp,
            "mature_at": stamp + 60, "data_source": "server_planted"})
    body2 = login.get("/api/v1/twin/policy").json()
    assert body2["preview"]["empty_plot_nos"] == []
    plans2 = body2["recommended_plans"]
    assert len(plans2) == 3
    for plan in plans2:
        assert plan["remaining_qty"] > 0 and plan["rounds"] > 0 and plan["total_minutes"] > 0
    # 采用方案 3（long_cycle）→ 保存成功且回传推荐方案仍完整
    adopted = login.put("/api/v1/twin/policy", json={"mode": "long_cycle"})
    assert adopted.status_code == 200, adopted.text
    adopted_body = adopted.json()
    assert adopted_body["policy"]["mode"] == "long_cycle"
    assert len(adopted_body["recommended_plans"]) == 3


# ================================================================ 5) API 权限与校验
def test_gate21f_profile_refresh_and_crop_progress_api(env, client):
    u1 = _insert_user("g21f-api1@example.com")
    u2 = _insert_user("g21f-api2@example.com")
    c1 = _client_as(client.app, u1)
    c2 = _client_as(client.app, u2)

    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/twin/profile").status_code == 401
        assert anon.post("/api/v1/twin/profile/refresh", json={}).status_code == 401
        assert anon.put("/api/v1/twin/crop-progress",
                        json={"crop_code": "C01", "harvested_qty": 1}).status_code == 401

    # 空占位结构
    empty = c1.get("/api/v1/twin/profile").json()
    assert empty["ok"] is True and empty["has_data"] is False
    assert empty["status_label"] == "待首次采集" and empty["points"] is None
    assert empty["user_id"] == u1

    # 写入后 u1 可见、u2 仍为空（接口隔离）
    gp.save_profile(u1, {"game_nickname": "抹嘴", "star_id": "1113838907",
                         "points": 3660}, day=gp.game_day(), now=NOW)
    p1 = c1.get("/api/v1/twin/profile").json()
    assert p1["has_data"] is True and p1["game_nickname"] == "抹嘴"
    assert p1["collected_today"] is True
    p2 = c2.get("/api/v1/twin/profile").json()
    assert p2["has_data"] is False and p2["star_id"] == ""

    # 标记重采
    ref = c1.post("/api/v1/twin/profile/refresh", json={})
    assert ref.status_code == 200, ref.text
    ref_body = ref.json()
    assert ref_body["ok"] is True and ref_body["collected_day"] == ""
    assert ref_body["refresh_pending"] is True and ref_body["game_nickname"] == "抹嘴"
    assert ref_body["collected_today"] is False

    # 作物进度校准：正常更新并重置新阶进度
    ok_resp = c1.put("/api/v1/twin/crop-progress", json={
        "crop_code": "C01", "current_tier": 2, "harvested_qty": 7})
    assert ok_resp.status_code == 200, ok_resp.text
    crop = ok_resp.json()["crop"]
    assert crop["crop_code"] == "C01" and crop["current_tier"] == 2
    assert crop["harvested_qty"] == 7 and crop["max_tier"] >= 2
    row = db.q1("SELECT current_tier, harvested_qty FROM crop_catalog WHERE crop_code = 'C01'")
    assert row["current_tier"] == 2 and row["harvested_qty"] == 7

    # 只改阶数时已培育朵数自动归零
    tier_only = c1.put("/api/v1/twin/crop-progress", json={
        "crop_code": "C01", "current_tier": 1})
    assert tier_only.status_code == 200, tier_only.text
    assert tier_only.json()["crop"]["current_tier"] == 1
    assert tier_only.json()["crop"]["harvested_qty"] == 0

    # 再改回 2 阶并写 5 朵，策略 API 的缺口实时反映
    assert c1.put("/api/v1/twin/crop-progress", json={
        "crop_code": "C01", "current_tier": 2, "harvested_qty": 5}).status_code == 200
    state = c1.get("/api/v1/twin/policy").json()
    c01 = next(item for item in state["available_crops"] if item["crop_code"] == "C01")
    assert c01["current_tier"] == 2 and c01["harvested_qty"] == 5

    # 参数校验 400 / 404
    for payload in (
        {},
        {"crop_code": ""},
        {"crop_code": "C01"},
        {"crop_code": "C01", "current_tier": 0},
        {"crop_code": "C01", "current_tier": 99},
        {"crop_code": "C01", "current_tier": True},
        {"crop_code": "C01", "current_tier": "abc"},
        {"crop_code": "C01", "harvested_qty": -1},
        {"crop_code": "C01", "harvested_qty": 1.5},
        {"crop_code": "C18", "current_tier": 1},
        {"crop_code": "C01", "harvested_qty": 1, "hacked": 1},
    ):
        bad = c1.put("/api/v1/twin/crop-progress", json=payload)
        assert bad.status_code == 400, (payload, bad.status_code, bad.text)
    missing = c1.put("/api/v1/twin/crop-progress", json={"crop_code": "C99", "current_tier": 1})
    assert missing.status_code == 404


# ================================================================ 6) Web 工作台契约
def test_gate21f_web_workbench_contract(client):
    uid = _insert_user("g21f-web@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    for marker in (
        'id="gameProfileCard"', 'id="gameProfileBadge"', "data-avatar-seed=",
        'id="gameProfileBody"', "游戏个人资料",
        'id="orderAdvanced"', "高级参数", 'id="orderTwinSlots"',
        'id="strategyPlans"', 'id="strategyProgressList"', 'id="strategyCard"',
        'id="strategySingleToggle"', "推荐方案",
    ):
        assert marker in html, f"自动种植页缺少 Gate 21F 标记 {marker}"
    # Gate 21K：重采按钮移除，头像复用系统聊天头像
    assert 'id="gameProfileRefresh"' not in html and "重采" not in html
    js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    for token in (
        "/api/v1/twin/profile", "/api/v1/twin/crop-progress",
        "/api/v1/avatar/", "profile-avatar-img",
        "renderGameProfile", "loadGameProfile", "copyStarId",
        "renderStrategyPlans", "adoptStrategyPlan", "renderStrategyProgressList",
        "saveCropProgress", "plotProgressPct", "data-adopt-plan",
        "commitStrategyPolicy", "scheduleCustomAutoSave",
        "data-copy-star-id", "strategy-plan-card",
    ):
        assert token in js, f"farm.js 缺少 Gate 21F 逻辑 {token}"
    for removed_token in ("refreshGameProfile", "data-save-progress"):
        assert removed_token not in js, f"farm.js 不应再包含 {removed_token}"
    # Gate 21M：徽标改为展示精确最近同步时间
    assert "最近同步" in js and "sync_label" in js
    for forbidden in ("window.confirm", "window.alert", "window.prompt",
                      "prompt(", "confirm(", "alert("):
        assert forbidden not in js, f"farm.js 不得使用原生弹窗：{forbidden}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21F · 自动种植工作台重构"):]
    for token in (".profile-metrics", ".profile-chip", ".strategy-plans",
                  ".strategy-plan-card", ".strategy-plan-metric", ".strategy-progress-row",
                  ".order-adv", ".plot-tile-bar", ".strategy-brush",
                  "flex-wrap: wrap", "overflow-x: visible", "var(--accent-soft)",
                  "var(--surface-nested)", "var(--r-pill)"):
        assert token in section, f"app.css 缺少 Gate 21F 样式 {token}"
    assert "#" not in section, "Gate 21F 样式不得硬编码 hex"
    assert "rgb(" not in section and "rgba(" not in section
