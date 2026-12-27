"""Gate 21D：数据驱动自动采样闭环（三阶段真值花朵 + 多主题 UI）+ 18 种花全档位规则补齐。

覆盖：
  1. crop_rules 三套曲线总朵数（1860 / 3190 / 4340）、9 星球地块数、图鉴三段奖励公式；
  2. crop_catalog 幂等补齐 18 种花与完整档位，不覆盖管理员已改解锁/阶数/累计收获；
  3. detect_garden_theme 绿草 / 雪景（亮白+淡粉）/ 其他皮肤识别；
  4. capture_twin_crop_stages 按进度 0.15/0.60/1.05 精准采三阶段候选、非 server_planted
     与进度空档不误采、同 (crop_code, stage, theme_id) 严格去重、跨主题可分别采；
  5. capture_theme_ui_candidate 雪景控件候选 + 审核转正同步激活 ui_theme_assets；
  6. 采样异常隔离（写盘异常与引擎主链路抛错均不影响正常收种）；
  7. GET /api/v1/admin/crops 返回 18 种花与 active / candidate / missing 三态覆盖；
  8. Web 矩阵三态圆点 / 主题标签 / 点击待审直达 / 无硬编码色值契约。
"""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import crop_rules
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import digital_twin, sample_registry, twin_auto_sampler

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
LAYOUT = BoardLayout(515.0, 1050.0, 90.0, 42.0, manual=True)
NOW = 1_800_000_000.0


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


def _png_data_url(color=(200, 120, 60), size=(40, 40)) -> str:
    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


# ================================================================ 1) 客观规则纯函数
def test_crop_rules_three_curves_planets_and_almanac():
    assert crop_rules.EARTH_TIER_NEEDS == (30, 90, 240, 600, 900)
    assert crop_rules.FUGUANG_TIER_NEEDS == (20, 40, 80, 200, 330, 450, 570, 690, 810)
    assert crop_rules.QIANMIAN_TIER_NEEDS == (20, 40, 80, 200, 400, 600, 800, 1000, 1200)
    assert crop_rules.tier_total_for_planet("地球") == 1860
    assert crop_rules.tier_total_for_planet("扶光星") == 3190
    for planet in ("千面星", "枕海星", "棉云星", "凝珀星", "织音茧", "碎晶山", "积木星"):
        assert crop_rules.tier_total_for_planet(planet) == 4340, planet
    assert crop_rules.tier_curve_for_planet("地球") == crop_rules.EARTH_TIER_NEEDS
    assert crop_rules.tier_curve_for_planet("扶光星") == crop_rules.FUGUANG_TIER_NEEDS
    assert crop_rules.tier_curve_for_planet("积木星") == crop_rules.QIANMIAN_TIER_NEEDS

    expected_plots = {
        "地球": 6, "扶光星": 8, "千面星": 10, "枕海星": 12, "棉云星": 16,
        "凝珀星": 20, "织音茧": 24, "碎晶山": 24, "积木星": 24,
    }
    assert expected_plots == crop_rules.PLANET_PLOT_COUNTS
    assert {planet: crop_rules.planet_plot_count(planet) for planet in expected_plots} == expected_plots

    assert crop_rules.almanac_level_requirement(1) == (15, 300)
    assert crop_rules.almanac_level_requirement(9) == (15, 300)
    assert crop_rules.almanac_level_requirement(10) == (20, 500)
    assert crop_rules.almanac_level_requirement(39) == (20, 500)
    assert crop_rules.almanac_level_requirement(40) == (30, 1000)
    assert crop_rules.almanac_level_requirement(300) == (30, 1000)
    for bad in (0, 301, -1, True, 1.5, "x"):
        try:
            crop_rules.almanac_level_requirement(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法图鉴等级应被拒绝：{bad!r}")
    for bad_planet in ("", "月球", None):
        try:
            crop_rules.tier_total_for_planet(bad_planet)
        except ValueError:
            pass
        else:
            raise AssertionError(f"未知星球应被拒绝：{bad_planet!r}")


def test_crop_catalog_eighteen_crops_full_tiers_and_idempotent_backfill(env):
    rows = db.q("SELECT * FROM crop_catalog ORDER BY sort_order, crop_code")
    assert len(rows) == 18
    assert [row["crop_code"] for row in rows] == [f"C{index:02d}" for index in range(1, 19)]
    by_code = {row["crop_code"]: row for row in rows}
    assert (by_code["C16"]["name"], by_code["C16"]["grow_minutes"], by_code["C16"]["planet"],
            by_code["C16"]["unlock_method"], by_code["C16"]["is_unlocked"]) == (
        "鎏金水晶莲", 240, "碎晶山", "探索碎晶山获取", 0)
    assert (by_code["C17"]["name"], by_code["C17"]["planet"], by_code["C17"]["unlock_method"],
            by_code["C17"]["is_unlocked"]) == ("桃汐发条葵", "积木星", "解锁积木星获取", 0)
    assert (by_code["C18"]["name"], by_code["C18"]["planet"], by_code["C18"]["unlock_method"],
            by_code["C18"]["is_unlocked"]) == ("绮幻发条葵", "积木星", "探索积木星获取", 0)
    assert sum(1 for row in rows if row["is_unlocked"]) == 11
    assert sum(1 for row in rows if not row["is_unlocked"]) == 7

    for row in rows:
        curve = crop_rules.tier_curve_for_planet(row["planet"])
        tiers = json.loads(row["stage_tiers_json"])
        assert len(tiers) == len(curve), row["crop_code"]
        assert [item["tier"] for item in tiers] == list(range(1, len(curve) + 1))
        assert [item["need_qty"] for item in tiers] == list(curve)
    # 社区经验 exp 按原档位保留
    c01 = json.loads(by_code["C01"]["stage_tiers_json"])
    assert (c01[0]["exp"], c01[2]["exp"]) == (5, 9)
    c03 = json.loads(by_code["C03"]["stage_tiers_json"])
    assert (c03[0]["exp"], c03[3]["exp"]) == (5, 16)
    c05 = json.loads(by_code["C05"]["stage_tiers_json"])
    assert c05[3]["exp"] == 25
    c06 = json.loads(by_code["C06"]["stage_tiers_json"])
    assert c06[2]["exp"] == 20
    assert all(item["exp"] == 0 for item in json.loads(by_code["C09"]["stage_tiers_json"]))

    # 模拟旧 v20 库：仅 15 种花 + C01 残缺档位 + 管理员已改字段；db.init 幂等补齐
    digital_twin.update_crop("C01", {
        "is_unlocked": 0, "current_tier": 4, "harvested_qty": 77,
        "stage_tiers": [{"tier": 1, "need_qty": 30, "exp": 5},
                        {"tier": 3, "need_qty": 240, "exp": 9}],
    })
    db.ex("DELETE FROM crop_catalog WHERE crop_code IN ('C16', 'C17', 'C18')")
    assert db.q1("SELECT count(*) AS n FROM crop_catalog")["n"] == 15
    db.init()
    db.init()
    rows = db.q("SELECT * FROM crop_catalog ORDER BY sort_order, crop_code")
    assert len(rows) == 18
    c01_row = digital_twin.get_crop("C01")
    assert c01_row["is_unlocked"] is False
    assert c01_row["current_tier"] == 4 and c01_row["harvested_qty"] == 77
    assert [item["tier"] for item in c01_row["stage_tiers"]] == [1, 2, 3, 4, 5]
    assert [item["need_qty"] for item in c01_row["stage_tiers"]] == [30, 90, 240, 600, 900]
    assert (c01_row["stage_tiers"][0]["exp"], c01_row["stage_tiers"][2]["exp"]) == (5, 9)
    assert db.q1("SELECT name FROM crop_catalog WHERE crop_code = 'C16'")["name"] == "鎏金水晶莲"

    # 管理员已保存的完整自定义档位不被下一次 db.init 覆盖
    custom = [{"tier": tier, "need_qty": 10 * tier, "exp": tier} for tier in range(1, 6)]
    digital_twin.update_crop("C02", {"stage_tiers": custom})
    db.init()
    assert digital_twin.get_crop("C02")["stage_tiers"] == custom


# ================================================================ 2) 主题识别
def _flat_frame(bgr) -> np.ndarray:
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = tuple(int(value) for value in bgr)
    return frame


def test_detect_garden_theme_grass_snow_and_custom():
    assert twin_auto_sampler.detect_garden_theme(_flat_frame((54, 120, 54)), LAYOUT) == "default_grass"
    assert twin_auto_sampler.detect_garden_theme(_flat_frame((240, 240, 240)), LAYOUT) == "winter_snow"
    assert twin_auto_sampler.detect_garden_theme(_flat_frame((234, 216, 243)), LAYOUT) == "winter_snow"
    assert twin_auto_sampler.detect_garden_theme(_flat_frame((212, 184, 240)), LAYOUT) == "theme_custom"
    assert twin_auto_sampler.detect_garden_theme(_flat_frame((70, 33, 15)), LAYOUT) == "theme_custom"
    assert twin_auto_sampler.detect_garden_theme(None, LAYOUT) == "theme_custom"


# ================================================================ 3) 三阶段真值采样
def _sampler_fixture(env):
    uid = _insert_user("g21d-stage@example.com")
    digital_twin.ensure_plots(uid)
    digital_twin.mark_plots_planted(uid, [
        {"plot_no": 1, "crop_code": "C05", "planted_at": int(NOW - 150),
         "mature_at": int(NOW + 850)},   # p=0.15 seedling
        {"plot_no": 2, "crop_code": "C05", "planted_at": int(NOW - 600),
         "mature_at": int(NOW + 400)},   # p=0.60 bud
        {"plot_no": 3, "crop_code": "C01", "planted_at": int(NOW - 1050),
         "mature_at": int(NOW - 50)},    # p=1.05 mature
        {"plot_no": 4, "crop_code": "C05", "planted_at": int(NOW - 150),
         "mature_at": int(NOW + 850)},   # manual → 不误采
        {"plot_no": 5, "crop_code": "C05", "planted_at": int(NOW - 400),
         "mature_at": int(NOW + 600)},   # p=0.40 进度空档
        {"plot_no": 7, "crop_code": "C05", "planted_at": int(NOW - 200),
         "mature_at": int(NOW + 800)},   # p=0.20 与 1 号同 key → 去重
    ], now=int(NOW))
    digital_twin.mark_plot_drift(
        uid, 4, state="growing", crop_code="C05", data_source="manual",
        planted_at=int(NOW - 150), mature_at=int(NOW + 850), now=int(NOW))
    digital_twin.mark_plot_drift(
        uid, 6, state="growing", crop_code="C05", planted_at=None, mature_at=None,
        data_source="server_planted", now=int(NOW))
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = (54, 120, 54)
    for plot_no, color in ((1, (60, 200, 80)), (2, (40, 160, 220)),
                           (3, (30, 190, 240)), (7, (70, 210, 90))):
        row, col = (plot_no - 1) // 4, (plot_no - 1) % 4
        x, y = LAYOUT.point(row, col)
        frame[max(0, y - 70):y + 18, max(0, x - 42):x + 42] = color
    rows = digital_twin.plot_twins(uid)
    crops = digital_twin.crop_catalog_map()
    return uid, frame, rows, crops


def test_capture_twin_crop_stages_progress_labels_and_dedupe(env):
    uid, frame, rows, crops = _sampler_fixture(env)
    result = twin_auto_sampler.capture_twin_crop_stages(
        frame, LAYOUT, rows, crops, "default_grass", NOW, user_id=uid)
    assert result["captured_count"] == 3, result
    assert result["errors"] == []
    captured = result["captured"]
    assert [item["name"] for item in captured] == [
        "粉色筑梦花 · 幼苗 · 草地",
        "粉色筑梦花 · 花苞 · 草地",
        "黄色向日葵 · 成熟 · 草地",
    ]
    rows_db = db.q(
        "SELECT * FROM sample_assets WHERE category = 'crop_stage' AND status = 'candidate'"
        " ORDER BY id")
    assert len(rows_db) == 3
    expected = [
        ("C05", "seedling", 1, 0.15, "粉色筑梦花"),
        ("C05", "bud", 2, 0.60, "粉色筑梦花"),
        ("C01", "mature", 3, 1.05, "黄色向日葵"),
    ]
    for row, (code, stage, plot_no, ratio, crop_name) in zip(rows_db, expected, strict=True):
        assert row["scope"] == "user" and row["owner_user_id"] == uid
        assert row["source"] == "capture"
        params = json.loads(row["params_json"])
        assert params["crop_code"] == code and params["crop_name"] == crop_name
        assert params["stage"] == stage and params["theme_id"] == "default_grass"
        assert params["plot_no"] == plot_no and params["source"] == "twin_auto"
        assert params["progress_ratio"] == pytest.approx(ratio, abs=1e-4)
        assert params["color_summary"]["samples"] > 0
        assert params["color_summary"]["mean_rgb"]
        assert row["width"] > 0 and row["height"] > 0
        path = sample_registry.resolve_file_path(row["file_path"])
        assert path.is_file()
        with Image.open(path) as image:
            assert image.format == "PNG" and image.size == (row["width"], row["height"])
    # 非 server_planted（4 号 manual）不采、进度空档（5 号 0.40）与缺时间戳（6 号）不采
    captured_plots = {json.loads(row["params_json"])["plot_no"] for row in rows_db}
    assert captured_plots == {1, 2, 3}
    reasons = {item["plot_no"]: item["reason"] for item in result["skipped"]}
    assert reasons[5] == "progress_gap" and reasons[6] == "missing_timestamps"

    # 第二次同主题调用：严格去重（1/2/3 与 7 号同 key 全部跳过）
    again = twin_auto_sampler.capture_twin_crop_stages(
        frame, LAYOUT, rows, crops, "default_grass", NOW, user_id=uid)
    assert again["captured_count"] == 0 and again["skipped_existing"] == 4
    assert db.q1("SELECT count(*) AS n FROM sample_assets WHERE category='crop_stage'"
                 " AND status='candidate'")["n"] == 3

    # 不同主题（雪景）同作物/阶段可再采 3 条
    snow = twin_auto_sampler.capture_twin_crop_stages(
        frame, LAYOUT, rows, crops, "winter_snow", NOW, user_id=uid)
    assert snow["captured_count"] == 3, snow
    names = [item["name"] for item in snow["captured"]]
    assert names == ["粉色筑梦花 · 幼苗 · 雪景", "粉色筑梦花 · 花苞 · 雪景",
                     "黄色向日葵 · 成熟 · 雪景"]
    assert db.q1("SELECT count(*) AS n FROM sample_assets WHERE category='crop_stage'"
                 " AND status='candidate'")["n"] == 6

    # 弹窗遮挡 / 关闭自动采集开关：跳过且零入库
    overlay = twin_auto_sampler.capture_twin_crop_stages(
        frame, LAYOUT, rows, crops, "theme_custom", NOW, user_id=uid, overlay=True)
    assert overlay["captured_count"] == 0 and overlay["skipped"][0]["reason"] == "overlay"
    sample_registry.update_policy({"sample_auto_collect_enabled": False})
    disabled = twin_auto_sampler.capture_twin_crop_stages(
        frame, LAYOUT, rows, crops, "theme_custom", NOW, user_id=uid)
    assert disabled["enabled"] is False and disabled["captured_count"] == 0
    assert db.q1("SELECT count(*) AS n FROM sample_assets WHERE category='crop_stage'")["n"] == 6


def test_capture_twin_crop_stages_write_failure_is_isolated(env, monkeypatch):
    uid, frame, rows, crops = _sampler_fixture(env)

    def boom(**kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(sample_registry, "register_auto_candidate", boom)
    result = twin_auto_sampler.capture_twin_crop_stages(
        frame, LAYOUT, rows, crops, "default_grass", NOW, user_id=uid)
    assert result["captured_count"] == 0
    assert any("disk full" in item for item in result["errors"])
    assert db.q1("SELECT count(*) AS n FROM sample_assets WHERE category='crop_stage'")["n"] == 0


# ================================================================ 4) 多主题 UI 候选 + 审核转正激活
def test_theme_ui_candidate_and_review_promote_activates_ui_asset(env, client):
    uid = _insert_user("g21d-ui-candidate@example.com")
    admin_id = _insert_user("g21d-ui-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    updated = digital_twin.update_ui_theme_asset("winter_snow", "basket", {"enabled": False})
    assert updated["enabled"] is False
    frame = _flat_frame((234, 216, 243))
    cv2.rectangle(frame, (120, 160), (260, 220), (80, 120, 210), -1)

    result = twin_auto_sampler.capture_theme_ui_candidate(
        frame, "winter_snow", "basket", (120, 160, 260, 220), 0.93, user_id=uid)
    assert result["captured"] is True and result["reason"] == "captured", result
    sample_id = result["sample_id"]
    assert sample_id > 0
    record = sample_registry.get_sample(sample_id)
    assert record["category"] == "global_ui" and record["status"] == "candidate"
    assert record["scope"] == "user" and int(record["owner_user_id"]) == uid
    assert record["name"] == "雪景 · 收获篮"
    params = record["params"]
    assert params["theme_id"] == "winter_snow" and params["control_key"] == "basket"
    assert params["source"] == "twin_auto"
    assert record["threshold"] == pytest.approx(0.93)
    assert sample_registry.resolve_file_path(record["file_path"]).is_file()
    assert len(record["roi"]) == 4

    # 同 (theme, control) 已存在候选 → 去重不重复入库
    again = twin_auto_sampler.capture_theme_ui_candidate(
        frame, "winter_snow", "basket", (120, 160, 260, 220), 0.94, user_id=uid)
    assert again["captured"] is False and again["reason"] == "already_exists"
    assert db.q1("SELECT count(*) AS n FROM sample_assets WHERE category='global_ui'"
                 " AND status='candidate'")["n"] == 1
    # 默认主题不采；未确认回执不采
    assert twin_auto_sampler.capture_theme_ui_candidate(
        frame, "default_grass", "basket", (120, 160, 260, 220), 0.9,
        user_id=uid)["reason"] == "default_theme"
    assert twin_auto_sampler.capture_theme_ui_candidate(
        frame, "winter_snow", "go_space", (120, 160, 260, 220), 0.9,
        user_id=uid, confirmed=False)["reason"] == "receipt_not_confirmed"

    # 管理员审核转正：global_ui 样本同步激活 ui_theme_assets(theme, control)
    resp = admin.post(f"/api/v1/admin/samples/{sample_id}/review", json={"action": "promote"})
    assert resp.status_code == 200, resp.text
    promoted = resp.json()["sample"]
    assert promoted["scope"] == "global" and promoted["status"] == "active"
    assert sample_registry.get_sample(sample_id)["status"] == "promoted"
    asset = digital_twin.get_ui_theme_asset("winter_snow", "basket")
    assert asset["enabled"] is True
    assert asset["match_threshold"] == pytest.approx(0.93)
    # 转正后再次尝试同 key 补采 → 已存在跳过
    after = twin_auto_sampler.capture_theme_ui_candidate(
        frame, "winter_snow", "basket", (120, 160, 260, 220), 0.95, user_id=uid)
    assert after["captured"] is False and after["reason"] == "already_exists"


# ================================================================ 5) 引擎异常隔离
def test_blueprint_engine_sampling_failure_does_not_break_cycle(env, tmp_path, monkeypatch):
    import test_gate21c_plot_twin_engine as g21c

    uid = g21c._insert_user("g21d-engine@example.com")
    g21c._seed_complete(uid)
    g21c._set_plot(uid, 2, "mature", "C02", mature_at=int(g21c.NOW),
                   planted_at=int(g21c.NOW - 180))
    runner = g21c._FakeRunner(tmp_path, uid, crop_code="C01", minutes=1,
                              responses=[("mature", None)])
    runner.clock_ref["t"] = g21c.NOW
    frame = _flat_frame((54, 120, 54))
    runner.vision.bgr = lambda image: frame

    def boom(*args, **kwargs):
        raise RuntimeError("sampler explode")

    monkeypatch.setattr(twin_auto_sampler, "capture_twin_crop_stages", boom)
    _engine, result = g21c._run_engine(runner)
    assert result == (1, 1), runner.logs
    rows = g21c._rows_by_no(uid)
    assert rows[2]["state"] == "growing" and rows[2]["crop_code"] == "C01"
    assert any("自动采样失败（忽略，不影响本轮收种）" in line for line in runner.logs)


# ================================================================ 6) API 三态覆盖与 Web 契约
def test_admin_crops_api_three_state_coverage_and_theme_lists(env, client):
    admin_id = _insert_user("g21d-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    sample_registry.sync_catalog()
    sample_registry.create_or_replace_sample(
        category="crop_stage", name="粉色筑梦花 · 幼苗 · 草地",
        image_base64=_png_data_url(), scope="global", status="active", source="capture",
        params={"crop_code": "C05", "crop_name": "粉色筑梦花", "stage": "seedling",
                "theme_id": "default_grass", "source": "twin_auto"})
    sample_registry.register_auto_candidate(
        category="crop_stage", name="粉色筑梦花 · 花苞 · 雪景",
        image_base64=_png_data_url((40, 60, 200)), source="capture", user_id=admin_id,
        params={"crop_code": "C05", "crop_name": "粉色筑梦花", "stage": "bud",
                "theme_id": "winter_snow", "source": "twin_auto"})
    sample_registry.register_auto_candidate(
        category="crop_stage", name="粉色筑梦花 · 成熟 · 草地",
        image_base64=_png_data_url((40, 200, 60)), source="capture", user_id=admin_id,
        params={"crop_code": "C05", "crop_name": "粉色筑梦花", "stage": "mature",
                "theme_id": "default_grass", "source": "twin_auto"})

    resp = admin.get("/api/v1/admin/crops")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["total"] == 18 and len(body["crops"]) == 18
    assert [item["crop_code"] for item in body["crops"]] == [f"C{i:02d}" for i in range(1, 19)]
    assert body["summary"]["total"] == 18
    assert body["summary"]["unlocked"] == 11 and body["summary"]["locked"] == 7
    crops = {item["crop_code"]: item for item in body["crops"]}
    c05 = crops["C05"]
    assert len(c05["stage_tiers"]) == 9 and c05["tier_count"] == 9
    assert c05["coverage"] == {"seed": True, "seedling": True, "bud": False, "mature": False}
    states = c05["coverage_states"]
    assert states["seedling"]["status"] == "active"
    assert states["seedling"]["themes"] == ["草地"]
    assert states["bud"]["status"] == "candidate"
    assert states["bud"]["themes"] == ["雪景"]
    assert states["mature"]["status"] == "candidate"
    assert states["mature"]["themes"] == ["草地"]
    assert c05["coverage_themes"] == ["草地", "雪景"]
    # 17、18 号新作物 9 档、四态均缺失
    for code in ("C16", "C17", "C18"):
        crop = crops[code]
        assert len(crop["stage_tiers"]) == 9
        assert all(crop["coverage_states"][stage]["status"] == "missing"
                   for stage in ("seed", "seedling", "bud", "mature"))
        assert crop["coverage_themes"] == []


def test_gate21d_web_matrix_three_state_dots_and_click_contract(client):
    admin_id = _insert_user("g21d-web-admin@example.com", role="admin")
    admin = _client_as(client.app, admin_id)
    html = admin.get("/app/settings").text
    for marker in ('id="dtCoverageLegend"', "点击「待审候选」黄点直达上方待审列表审核",
                   "待审候选"):
        assert marker in html, f"样本页缺少 Gate 21D 标记 {marker}"
    js = (WEB / "static" / "samples.js").read_text(encoding="utf-8")
    for token in ("coverage_states", "data-dt-review-stage", "jumpToCandidateReview",
                  "COVERAGE_STATUS_LABELS", "dt-crop-tier-count", "dt-theme-tag",
                  "覆盖主题", "待审候选", "升阶 "):
        assert token in js, f"samples.js 缺少 Gate 21D 逻辑 {token}"
    for forbidden in ("window.prompt", "window.confirm", "window.alert",
                      "prompt(", "confirm(", "alert("):
        assert forbidden not in js, f"samples.js 不得使用原生弹窗：{forbidden}"
    css = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21D · 样本矩阵三态覆盖"):]
    for token in (".dt-cov.candidate", ".dt-cov-btn", ".dt-crop-themes", ".dt-theme-tag",
                  ".dt-crop-tier-count", "var(--gold-soft)", "var(--accent-soft)",
                  "var(--surface-nested)"):
        assert token in section, f"app.css 缺少 Gate 21D 样式 {token}"
    assert "#" not in section, "Gate 21D 样式段不得出现硬编码 hex"
    assert "rgb(" not in section and "rgba(" not in section
