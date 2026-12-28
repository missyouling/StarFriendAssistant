"""Gate 21E：智能种植策略引擎（昼夜分时 + 极速冲级防溢出配额 + 拼积木配田画板）。

覆盖：
  1. v20→v21 幂等迁移、user_planting_policy CRUD 与用户隔离；
  2. next_tier_gap 档位缺口 / 轮数 / 耗时 / 满阶；
  3. single_crop 100% 向后兼容；
  4. fast_leveling 防溢出配额（扣除 in_flight 正在生长中的同种花）；
  5. day_night 白天严格过滤 <day_min_minutes、跨午夜窗口、夜间切极速冲级；
  6. custom_blocks 20 格 3 种花 → BlueprintEngine 端到端 3 组精准播种与独立成熟时间；
  7. GET/PUT/POST /api/v1/twin/policy 权限、校验 400/422 与实时预览；
  8. Web 4 段策略面板 / 拼积木画板双主题契约与无原生弹窗。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import config, db, security
from sfa_web.farm_core import planting_strategy as ps
from sfa_web.services import digital_twin, planting_policy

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
            {"tier": 1, "need_qty": 30, "exp": 5}, {"tier": 2, "need_qty": 90, "exp": 8}],
    }


def _plot(no: int, state: str = "empty", *, unlocked: bool = True,
          crop_code: str = "") -> dict:
    return {"plot_no": no, "is_unlocked": unlocked, "state": state,
            "crop_code": crop_code}


# ================================================================ 1) 迁移与 CRUD
def test_v20_to_v21_migration_idempotent_and_policy_table(env):
    uid = _insert_user("g21e-migrate@example.com")
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("DROP TABLE IF EXISTS user_planting_policy")
    raw.execute("PRAGMA user_version = 20")
    raw.commit()
    raw.close()

    db.init()
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    cols = [row[1] for row in check.execute("PRAGMA table_info(user_planting_policy)")]
    assert cols == ["user_id", "mode", "day_start", "day_end", "day_min_minutes",
                    "custom_plan_json", "updated_at", "low_stock_action",
                    "batch_align_enabled", "batch_align_max_wait_min"]
    check.close()
    policy = planting_policy.get_policy(uid)
    assert policy["mode"] == "single_crop"
    assert policy["day_start"] == "08:30" and policy["day_end"] == "22:00"
    assert policy["day_min_minutes"] == 120 and policy["custom_plan"] == {}
    # 重复初始化不覆盖已有策略
    planting_policy.update_policy(uid, {"mode": "day_night", "day_start": "07:00"})
    db.init()
    after = planting_policy.get_policy(uid)
    assert after["mode"] == "day_night" and after["day_start"] == "07:00"


def test_policy_crud_isolation_and_api_validation(env, client):
    u1 = _insert_user("g21e-u1@example.com")
    u2 = _insert_user("g21e-u2@example.com")
    c1 = _client_as(client.app, u1)
    c2 = _client_as(client.app, u2)

    resp = c1.get("/api/v1/twin/policy")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["policy"]["mode"] == "single_crop"
    assert len(body["available_crops"]) == 11
    assert all(item["crop_code"].startswith("C") for item in body["available_crops"])
    assert body["preview"]["mode"] == "single_crop"
    assert body["preview"]["active_phase"] == "single"
    assert "单作物循环" in body["preview"]["summary_text"]
    assert len(body["preview"]["plot_crop_plan"]) == 20
    assert set(body["preview"]["plot_crop_plan"].values()) == {"C01"}
    assert body["timezone"] == "Asia/Shanghai"
    assert body["day_min_choices"] == [30, 60, 120, 180, 240]

    saved = c1.put("/api/v1/twin/policy", json={
        "mode": "day_night", "day_start": "22:00", "day_end": "08:30",
        "day_min_minutes": 180, "custom_plan": {"1": "C01", "20": "C11"},
    })
    assert saved.status_code == 200, saved.text
    saved_body = saved.json()
    assert saved_body["policy"]["mode"] == "day_night"
    assert saved_body["policy"]["day_start"] == "22:00"
    assert saved_body["policy"]["day_end"] == "08:30"
    assert saved_body["policy"]["day_min_minutes"] == 180
    assert saved_body["policy"]["custom_plan"] == {"1": "C01", "20": "C11"}
    assert saved_body["preview"]["mode"] == "day_night"
    # 用户 2 完全隔离
    other = c2.get("/api/v1/twin/policy").json()
    assert other["policy"]["mode"] == "single_crop"
    assert other["policy"]["custom_plan"] == {}
    # 未登录 401
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/twin/policy").status_code == 401
        assert anon.put("/api/v1/twin/policy", json={"mode": "fast_leveling"}).status_code == 401

    # 校验失败 400 且不污染已保存策略
    for payload in (
        {"mode": "bogus"},
        {"day_start": "25:00"},
        {"day_start": "8:30"},
        {"day_end": "08:60"},
        {"day_end": "ab:cd"},
        {"day_min_minutes": 45},
        {"day_min_minutes": True},
        {"custom_plan": {"0": "C01"}},
        {"custom_plan": {"25": "C01"}},
        {"custom_plan": {"abc": "C01"}},
        {"custom_plan": {"1": "C99"}},
        {"custom_plan": ["C01"]},
        {"custom_plan_json": "not-json"},
        {"unknown_key": 1},
    ):
        bad = c1.put("/api/v1/twin/policy", json=payload)
        assert bad.status_code == 400, (payload, bad.status_code, bad.text)
    malformed = c1.put("/api/v1/twin/policy", content='{"mode":',
                       headers={"Content-Type": "application/json"})
    assert malformed.status_code == 422
    assert planting_policy.get_policy(u1)["mode"] == "day_night"

    # 预览接口不落库
    preview = c1.post("/api/v1/twin/policy/preview", json={
        "mode": "fast_leveling", "custom_plan": {"1": "C05"},
    })
    assert preview.status_code == 200
    assert preview.json()["preview"]["mode"] == "fast_leveling"
    assert planting_policy.get_policy(u1)["mode"] == "day_night"

    # 登录用户作物缩略图可读
    icon = c1.get("/api/v1/twin/crops/C01/icon")
    assert icon.status_code == 200 and icon.content.startswith(b"\x89PNG")
    assert c1.get("/api/v1/twin/crops/C99/icon").status_code == 404
    audit = db.q("SELECT * FROM audit_log WHERE action = 'digital_twin.planting_policy.update'")
    assert audit and audit[-1]["target"] == str(u1)


# ================================================================ 2) 纯算法：缺口 / 兼容 / 配额
def test_next_tier_gap_remaining_rounds_and_maxed():
    crop = _crop("C01", "黄色向日葵", 10, tiers=[
        {"tier": 1, "need_qty": 30, "exp": 5},
        {"tier": 2, "need_qty": 90, "exp": 8},
    ], current_tier=1, harvested=24)
    gap = ps.next_tier_gap(crop, unlocked_plots=10)
    assert gap["remaining_qty"] == 6
    assert gap["exp"] == 5 and gap["exp_reward"] == 5
    assert gap["rounds"] == 1 and gap["total_minutes"] == 10
    assert gap["is_maxed"] is False and gap["tier_need_qty"] == 30
    gap0 = ps.next_tier_gap(_crop("C01", "黄色向日葵", 10, harvested=0), 20)
    assert gap0["remaining_qty"] == 30 and gap0["rounds"] == 2
    assert gap0["total_minutes"] == 20
    maxed = ps.next_tier_gap(_crop("C01", "黄色向日葵", 10, current_tier=2), 20)
    assert maxed["is_maxed"] is True and maxed["remaining_qty"] == 0
    assert maxed["rounds"] == 0 and maxed["total_minutes"] == 0
    # 无 stage_tiers 时按星球标准曲线兜底
    fallback = ps.next_tier_gap({"crop_code": "C09", "name": "珊瑚星云球",
                                 "grow_minutes": 120, "planet": "地球",
                                 "current_tier": 1, "harvested_qty": 0,
                                 "stage_tiers": []}, 20)
    assert fallback["tier_need_qty"] == 30 and fallback["remaining_qty"] == 30


def test_single_crop_fully_backward_compatible():
    crops = [_crop("C01", "黄色向日葵", 1), _crop("C02", "彩色向日葵", 3)]
    plots = [_plot(no) for no in range(1, 21)] + [
        _plot(no, "locked", unlocked=False) for no in range(21, 25)]
    decision = ps.select_plot_crop_plan(
        {"mode": "single_crop"}, crops, plots, "C02", datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert decision.active_phase == "single"
    assert decision.plot_crop_plan == {no: "C02" for no in range(1, 21)}
    assert "单作物循环" in decision.summary_text and "20 格" in decision.summary_text
    assert "彩色向日葵" in decision.summary_text


def test_fast_leveling_quota_deducts_in_flight_and_avoids_overflow():
    # 差 10 朵（need 30 - harvested 20），地里已种 4 朵 A，空地 20 块，共 24 解锁
    crops = [
        _crop("C01", "黄色向日葵", 1, current_tier=1, harvested=20),
        _crop("C02", "彩色向日葵", 3, current_tier=1, harvested=0),
    ]
    plots = [_plot(no, "growing", crop_code="C01") for no in range(1, 5)]
    plots += [_plot(no, "empty") for no in range(5, 25)]
    decision = ps.select_plot_crop_plan(
        {"mode": "fast_leveling"}, crops, plots, "C01", datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert decision.active_phase == "fast"
    plan = decision.plot_crop_plan
    assert len(plan) == 20
    assert sum(1 for code in plan.values() if code == "C01") == 6
    assert sum(1 for code in plan.values() if code == "C02") == 14
    assert [plan[no] for no in range(5, 11)] == ["C01"] * 6
    assert [plan[no] for no in range(11, 25)] == ["C02"] * 14
    assert decision.in_flight == {"C01": 4}
    assert decision.allocated_counts == {"C01": 6, "C02": 14}
    assert decision.ranked_crops[0]["crop_code"] == "C01"
    assert decision.ranked_crops[0]["remaining_qty"] == 10
    assert decision.ranked_crops[0]["in_flight"] == 4
    assert decision.ranked_crops[0]["allocated_qty"] == 6
    assert "极速冲级" in decision.summary_text
    assert "6 格 黄色向日葵（差 10 朵升阶）" in decision.summary_text
    assert "14 格 彩色向日葵" in decision.summary_text

    # in_flight 已覆盖需求 → need=0 跳过该作物，不重复种
    plots2 = [_plot(no, "growing", crop_code="C01") for no in range(1, 13)]
    plots2 += [_plot(no, "empty") for no in range(13, 25)]
    dec2 = ps.select_plot_crop_plan(
        {"mode": "fast_leveling"}, crops, plots2, "C01",
        datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert "C01" not in dec2.plot_crop_plan.values()
    assert set(dec2.plot_crop_plan.values()) == {"C02"}

    # 全部满阶 → 按 fallback 兜底分配，不报错
    maxed_crops = [
        _crop("C01", "黄色向日葵", 1, current_tier=2),
        _crop("C02", "彩色向日葵", 3, current_tier=2),
    ]
    dec3 = ps.select_plot_crop_plan(
        {"mode": "fast_leveling"}, maxed_crops, [_plot(no) for no in range(1, 6)],
        "C02", datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert dec3.plot_crop_plan == {no: "C02" for no in range(1, 6)}
    assert "全部满阶" in dec3.summary_text or "满阶" in dec3.summary_text


# ================================================================ 3) 昼夜分时
def test_day_night_day_filter_night_fast_and_midnight_window():
    crops = [
        _crop("C01", "黄色向日葵", 1),
        _crop("C09", "珊瑚星云球", 120,
              tiers=[{"tier": 1, "need_qty": 20, "exp": 0}, {"tier": 2, "need_qty": 40, "exp": 0}]),
        _crop("C11", "黄色时光珀", 180,
              tiers=[{"tier": 1, "need_qty": 20, "exp": 0}, {"tier": 2, "need_qty": 40, "exp": 0}]),
    ]
    plots = [_plot(no) for no in range(1, 21)] + [
        _plot(no, "locked", unlocked=False) for no in range(21, 25)]
    policy = {"mode": "day_night", "day_start": "08:30", "day_end": "22:00",
              "day_min_minutes": 120}

    day = ps.select_plot_crop_plan(policy, crops, plots, "C01",
                                   datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert day.active_phase == "day" and day.is_daytime is True
    assert all(code != "C01" for code in day.plot_crop_plan.values())
    assert set(day.plot_crop_plan.values()) == {"C09"}
    assert len(day.plot_crop_plan) == 20
    assert [entry["crop_code"] for entry in day.ranked_crops] == ["C09", "C11"]
    assert day.summary_text == "白天防打扰（≥120分）：分配 20 格 珊瑚星云球"

    night = ps.select_plot_crop_plan(policy, crops, plots, "C01",
                                     datetime(2026, 12, 27, 23, 30, tzinfo=SH))
    assert night.active_phase == "night" and night.is_daytime is False
    # 夜间不限制长周期：最短耗时 C01 排前并分配
    assert set(night.plot_crop_plan.values()) == {"C01"}
    assert night.ranked_crops[0]["crop_code"] == "C01"
    assert "夜间极速冲级" in night.summary_text

    # 白天无长周期满足 → 退回到已解锁作物中 grow_minutes 最长者
    short_only = [_crop("C01", "黄色向日葵", 1), _crop("C04", "粉色初心蕊", 15)]
    day_fallback = ps.select_plot_crop_plan(
        policy, short_only, [_plot(no) for no in range(1, 5)], "C01",
        datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert set(day_fallback.plot_crop_plan.values()) == {"C04"}

    # 跨午夜窗口 22:00~08:30：23:30 属于白天，14:00 属于夜间；边界 22:00 含、08:30 不含
    cross = {"mode": "day_night", "day_start": "22:00", "day_end": "08:30",
             "day_min_minutes": 120}
    assert ps.is_in_day_window(datetime(2026, 12, 27, 23, 30, tzinfo=SH), "22:00", "08:30")
    assert ps.is_in_day_window(datetime(2026, 12, 27, 22, 0, tzinfo=SH), "22:00", "08:30")
    assert ps.is_in_day_window(datetime(2026, 12, 27, 8, 29, tzinfo=SH), "22:00", "08:30")
    assert not ps.is_in_day_window(datetime(2026, 12, 27, 8, 30, tzinfo=SH), "22:00", "08:30")
    assert not ps.is_in_day_window(datetime(2026, 12, 27, 14, 0, tzinfo=SH), "22:00", "08:30")
    cross_night = ps.select_plot_crop_plan(
        cross, crops, plots, "C01", datetime(2026, 12, 27, 23, 30, tzinfo=SH))
    assert cross_night.active_phase == "day" and cross_night.is_daytime is True
    cross_day_out = ps.select_plot_crop_plan(
        cross, crops, plots, "C01", datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert cross_day_out.active_phase == "night" and cross_day_out.is_daytime is False


# ================================================================ 4) 拼积木配田端到端
def test_custom_blocks_engine_end_to_end_three_crop_groups(env, tmp_path):
    import test_gate21c_plot_twin_engine as g21c

    uid = g21c._insert_user("g21e-custom@example.com")
    digital_twin.ensure_plots(uid)
    for plot_no in range(1, 21):
        digital_twin.mark_plot_drift(uid, plot_no, state="empty", crop_code="",
                                     now=int(g21c.NOW))
    custom_plan = {}
    for no in range(1, 7):
        custom_plan[str(no)] = "C05"
    for no in range(7, 14):
        custom_plan[str(no)] = "C01"
    for no in range(14, 21):
        custom_plan[str(no)] = "C04"
    planting_policy.update_policy(uid, {"mode": "custom_blocks", "custom_plan": custom_plan})

    runner = g21c._FakeRunner(tmp_path, uid, crop_code="C01", crop_name="黄色向日葵",
                              minutes=1, responses=[])
    runner.clock_ref["t"] = g21c.NOW
    _engine, result = g21c._run_engine(runner)
    assert result == (0, 20), runner.logs
    assert runner.select_crop_calls == ["C01", "C04", "C05"]
    assert [batch["count"] for batch in runner.batches] == [7, 7, 6]
    assert all(not batch["harvest"] for batch in runner.batches)
    rows = g21c._rows_by_no(uid)
    # 7..13 C01(1m)、14..20 C04(15m)、1..6 C05(30m)
    for no in range(7, 14):
        assert rows[no]["state"] == "growing" and rows[no]["crop_code"] == "C01"
        assert rows[no]["mature_at"] == int(g21c.NOW + 60)
    for no in range(14, 21):
        assert rows[no]["state"] == "growing" and rows[no]["crop_code"] == "C04"
        assert rows[no]["mature_at"] == int(g21c.NOW + 15 * 60)
    for no in range(1, 7):
        assert rows[no]["state"] == "growing" and rows[no]["crop_code"] == "C05"
        assert rows[no]["mature_at"] == int(g21c.NOW + 30 * 60)
    for no in range(21, 25):
        assert rows[no]["state"] == "locked"
    assert any("[蓝图引擎] 策略规划（custom）：拼积木配田" in line for line in runner.logs)
    assert sum(1 for line in runner.logs if "精准补种" in line) == 3


def test_custom_blocks_fallback_for_unconfigured_plot():
    crops = [_crop("C01", "黄色向日葵", 1), _crop("C05", "粉色筑梦花", 30)]
    plots = [_plot(1), _plot(2), _plot(3)]
    decision = ps.select_plot_crop_plan(
        {"mode": "custom_blocks", "custom_plan": {"1": "C05"}},
        crops, plots, "C01", datetime(2026, 12, 27, 14, 0, tzinfo=SH))
    assert decision.plot_crop_plan == {1: "C05", 2: "C01", 3: "C01"}
    assert decision.active_phase == "custom"
    assert "拼积木配田" in decision.summary_text


# ================================================================ 5) Web 契约
def test_gate21e_web_strategy_panel_and_board_contract(client):
    uid = _insert_user("g21e-web@example.com")
    login = _client_as(client.app, uid)
    html = login.get("/app/farm").text
    # Gate 21G：移除与上方「种植参数 · 循环作物」重复的「单作物循环」Tab，保留 4 段
    for marker in (
        'id="strategyCard"', 'id="strategyModeSeg"', 'data-strategy-mode="recommended"',
        'data-strategy-mode="day_night"', 'data-strategy-mode="fast_leveling"',
        'data-strategy-mode="custom_blocks"', 'id="strategyDayStart"',
        'id="strategyDayEnd"', 'id="strategyDayMin"', 'id="strategyDayPhase"',
        'id="strategyFastRank"', 'id="strategyBrushBar"', 'id="strategyBoard"',
        'id="strategyFillAll"', 'id="strategyClearPlan"', 'id="strategySave"',
        "系统推荐方案", "昼夜分时", "极速冲级", "拼积木配田",
        "用当前画笔一键填满", "清空方案",
    ):
        assert marker in html, f"自动种植页缺少策略面板标记 {marker}"
    assert 'data-strategy-mode="single_crop"' not in html
    assert "单作物循环" not in html
    assert "samples.js" not in html
    js = (WEB / "static" / "farm.js").read_text(encoding="utf-8")
    for token in (
        "/api/v1/twin/policy", "/api/v1/twin/policy/preview", "/api/v1/twin/crops/",
        "loadStrategy", "renderStrategy", "renderStrategyBoard", "renderStrategyFast",
        "bindStrategyEvents", "saveStrategy", "data-strategy-mode", "data-brush-crop",
        "custom_plan", "day_min_minutes", "strategyDayStart", "strategyBoard",
    ):
        assert token in js, f"farm.js 缺少策略面板逻辑 {token}"
    for forbidden in ("window.confirm", "window.alert", "window.prompt",
                      "prompt(", "confirm(", "alert("):
        assert forbidden not in js, f"farm.js 不得使用原生弹窗：{forbidden}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21E · 智能种植策略"):]
    for token in (".strategy-seg", ".strategy-seg-btn", ".strategy-day-grid",
                  ".strategy-field input:focus", ".strategy-fast-row", ".strategy-brush",
                  ".strategy-board", ".strategy-cell", ".strategy-cell.locked",
                  "direction: rtl", "var(--seg-track)", "var(--seg-thumb)",
                  "var(--field-bg)", "var(--r-field)", "var(--r-pill)",
                  "border-color: var(--accent)", "outline: none", "box-shadow: none"):
        assert token in section, f"app.css 缺少 Gate 21E 样式 {token}"
    assert "#" not in section, "Gate 21E 样式不得硬编码 hex"
    assert "rgb(" not in section and "rgba(" not in section


# ================================================================ 6) Gate 21E-Polish：C01~C18 高清图标
def test_gate21ep_crop_icons_files_backfill_and_api(client):
    """C01~C18 全部 18 个图标文件存在（128×128 轻量透明 PNG）、接口 200、icon_path 幂等补齐。"""
    icon_dir = WEB / "assets" / "crops"
    for no in range(1, 19):
        code = f"C{no:02d}"
        path = icon_dir / f"{code}.png"
        assert path.is_file(), f"缺少作物图标文件 {path.name}"
        data = path.read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n"), f"{code}.png 不是合法 PNG"
        assert len(data) <= 15 * 1024, f"{code}.png 体积过大：{len(data)} 字节"
        assert int.from_bytes(data[16:20], "big") == 128, f"{code}.png 宽度应为 128"
        assert int.from_bytes(data[20:24], "big") == 128, f"{code}.png 高度应为 128"

    uid = _insert_user("g21ep-icons@example.com")
    login = _client_as(client.app, uid)
    for no in range(1, 19):
        code = f"C{no:02d}"
        resp = login.get(f"/api/v1/twin/crops/{code}/icon")
        assert resp.status_code == 200, (code, resp.status_code)
        assert resp.headers["content-type"] == "image/png"
        assert resp.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert login.get("/api/v1/twin/crops/C99/icon").status_code == 404
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/twin/crops/C18/icon").status_code == 401

    admin_id = _insert_user("g21ep-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    crops = {item["crop_code"]: item for item in admin.get("/api/v1/admin/crops").json()["crops"]}
    assert all(crops[f"C{no:02d}"]["icon_exists"] is True for no in range(1, 19))
    for no in (16, 17, 18):
        code = f"C{no:02d}"
        assert crops[code]["icon_path"] == f"assets/crops/{code}.png"
        assert admin.get(f"/api/v1/admin/crops/{code}/icon").status_code == 200

    # icon_path 幂等补齐：清空 C16~C18 后 db.init() 自动补回；已有自定义值不被覆盖
    for code in ("C16", "C17", "C18"):
        db.ex("UPDATE crop_catalog SET icon_path = '' WHERE crop_code = ?", (code,))
    db.ex("UPDATE crop_catalog SET icon_path = 'assets/crops/C17.png' WHERE crop_code = 'C15'")
    db.init()
    db.init()
    paths = {row["crop_code"]: row["icon_path"]
             for row in db.q("SELECT crop_code, icon_path FROM crop_catalog")}
    for code in ("C16", "C17", "C18"):
        assert paths[code] == f"assets/crops/{code}.png"
    assert paths["C15"] == "assets/crops/C17.png"
