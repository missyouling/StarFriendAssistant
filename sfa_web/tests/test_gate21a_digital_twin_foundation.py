"""Gate 21A：数据驱动数字孪生底座（SQLite v20 + 15 种作物档案 + 1~24 号地块编码 + 主题 UI 样本）。

覆盖：
  1. v19 → v20 幂等迁移：4 张新表、15 种花种子数据完整性、图标文件轻量有效、重复迁移不覆盖管理员修改；
  2. 1~24 号地块编码双射与等轴测几何：1 号最顶右（y 最小）、24 号左下最底格（y 最大）、20/21 分界；
  3. 管理员 API：作物目录 + 四阶段样本覆盖、编辑校验、RBAC（普通用户 403 / 未登录 401）、审计；
  4. 地块台账与多槽位订单底座 CRUD、雪花主题 UI 样本清单与校验；
  5. Web 管理界面契约：Apple 设计规范 token、无原生 prompt/alert/confirm、仅管理员可见。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, security
from sfa_web.farm_core import farm_board, plot_numbering
from sfa_web.services import digital_twin, sample_registry

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
TEMPLATES = WEB / "templates"
STATIC = WEB / "static"
CROPS_DIR = WEB / "assets" / "crops"

EXPECTED_CROPS = [
    ("C01", "黄色向日葵", 1, "地球", "解锁地球获取", 1),
    ("C02", "彩色向日葵", 3, "地球", "探索地球获取", 1),
    ("C03", "白色初心蕊", 15, "扶光星", "解锁扶光星获取", 1),
    ("C04", "粉色初心蕊", 15, "扶光星", "探索扶光星获取", 1),
    ("C05", "粉色筑梦花", 30, "千面星", "解锁千面星获取", 1),
    ("C06", "蓝色筑梦花", 30, "千面星", "探索千面星获取", 1),
    ("C07", "紫色听海铃", 60, "枕海星", "解锁枕海星获取", 1),
    ("C08", "蓝色听海铃", 60, "枕海星", "探索枕海星获取", 1),
    ("C09", "珊瑚星云球", 120, "棉云星", "解锁棉云星获取", 1),
    ("C10", "彩色星云球", 120, "棉云星", "探索棉云星获取", 1),
    ("C11", "黄色时光珀", 180, "凝珀星", "解锁凝珀星获取", 1),
    ("C12", "红色时光珀", 180, "凝珀星", "探索凝珀星获取", 0),
    ("C13", "草莓毛绒绒", 240, "织音茧", "解锁织音茧获取", 0),
    ("C14", "芋泥毛茸茸", 240, "织音茧", "探索织音茧获取", 0),
    ("C15", "霞汐水晶莲", 240, "碎晶山", "解锁碎晶山获取", 0),
    ("C16", "鎏金水晶莲", 240, "碎晶山", "探索碎晶山获取", 0),
    ("C17", "桃汐发条葵", 240, "积木星", "解锁积木星获取", 0),
    ("C18", "绮幻发条葵", 240, "积木星", "探索积木星获取", 0),
]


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


def _admin_and_normal(client):
    admin_id = _insert_user("g21a-admin@example.com", role="admin")
    normal_id = _insert_user("g21a-normal@example.com")
    return admin_id, normal_id, _client_as(client.app, admin_id), _client_as(client.app, normal_id)


# ================================================================ 1) DB v20 迁移与种子
def test_db_v19_to_v20_migration_idempotent_and_crop_catalog(env, client):
    user_id = _insert_user("g21a-migrate@example.com")
    raw = sqlite3.connect(config.get().db_path)
    for table in ("crop_catalog", "plot_twin_state", "order_slot_twin", "ui_theme_assets"):
        raw.execute(f"DROP TABLE IF EXISTS {table}")
    raw.execute("PRAGMA user_version = 19")
    raw.commit()
    raw.close()

    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 24
    for table in ("crop_catalog", "plot_twin_state", "order_slot_twin", "ui_theme_assets",
                  "user_planting_policy", "user_game_profile"):
        exists = check.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        assert exists is not None, f"缺少表 {table}"
    check.close()

    rows = db.q("SELECT * FROM crop_catalog ORDER BY sort_order, crop_code")
    assert len(rows) == 18
    assert [(row["crop_code"], row["name"], row["grow_minutes"], row["planet"],
             row["unlock_method"], row["is_unlocked"]) for row in rows] == EXPECTED_CROPS
    assert sum(1 for row in rows if row["is_unlocked"]) == 11
    assert sum(1 for row in rows if not row["is_unlocked"]) == 7
    by_code = {row["crop_code"]: row for row in rows}
    c01_tiers = json.loads(by_code["C01"]["stage_tiers_json"])
    assert [(item["tier"], item["need_qty"], item["exp"]) for item in c01_tiers] == [
        (1, 30, 5), (2, 90, 0), (3, 240, 9), (4, 600, 0), (5, 900, 0)]
    c03_tiers = json.loads(by_code["C03"]["stage_tiers_json"])
    assert [item["need_qty"] for item in c03_tiers] == [20, 40, 80, 200, 330, 450, 570, 690, 810]
    assert (c03_tiers[0]["exp"], c03_tiers[3]["exp"]) == (5, 16)
    c05_tiers = json.loads(by_code["C05"]["stage_tiers_json"])
    assert [item["need_qty"] for item in c05_tiers] == [20, 40, 80, 200, 400, 600, 800, 1000, 1200]
    assert c05_tiers[3]["exp"] == 25
    assert len(json.loads(by_code["C12"]["stage_tiers_json"])) == 9
    assert json.loads(by_code["C01"]["stage_ratios_json"]) == {
        "seedling": [0.0, 0.35], "bud": [0.35, 0.95], "mature": [0.95, 1.0]}
    assert by_code["C01"]["icon_path"] == "assets/crops/C01.png"
    assert by_code["C01"]["seed_sample_key"] == "yellow"
    assert by_code["C03"]["seed_sample_key"] == "white_chuxin"
    assert by_code["C15"]["seed_sample_key"] == ""

    # Gate 21E-Polish：18 张高清缩略图（C01~C18）：方形 128×128、透明底 PNG 且 ≤15KB/张
    for index in range(1, 19):
        path = CROPS_DIR / f"C{index:02d}.png"
        assert path.is_file(), f"缺少图标 {path.name}"
        assert path.stat().st_size <= 15 * 1024, f"{path.name} 超过 15KB"
        with Image.open(path) as icon:
            assert icon.format == "PNG"
            assert icon.size == (128, 128), icon.size
            alpha_hist = icon.convert("RGBA").getchannel("A").histogram()
            assert alpha_hist[0] > 0 and sum(alpha_hist[7:]) > 0, f"{path.name} 应为透明底"
    for index in range(16, 19):
        assert by_code[f"C{index:02d}"]["icon_path"] == f"assets/crops/C{index:02d}.png"

    # 双主题 8 控件 UI 样本已播种
    assert db.q1("SELECT count(*) AS n FROM ui_theme_assets")["n"] == 16

    # 地块台账为存量用户播种 24 行（1~20 解锁 / 21~24 未解锁）
    plots = db.q("SELECT * FROM plot_twin_state WHERE user_id = ? ORDER BY plot_no", (user_id,))
    assert len(plots) == 24
    assert [row["plot_no"] for row in plots] == list(range(1, 25))
    assert all(row["is_unlocked"] == 1 for row in plots[:20])
    assert all(row["is_unlocked"] == 0 for row in plots[20:])
    assert all(row["state"] == "locked" for row in plots[20:])
    assert plots[0]["row_idx"] == 0 and plots[0]["col_idx"] == 0
    assert plots[23]["row_idx"] == 5 and plots[23]["col_idx"] == 3

    # 幂等：管理员修改不被重复迁移覆盖、不产生重复行
    digital_twin.update_crop("C01", {"grow_minutes": 7, "harvested_qty": 88})
    db.init()
    db.init()
    assert db.q1("SELECT count(*) AS n FROM crop_catalog")["n"] == 18
    assert db.q1("SELECT count(*) AS n FROM ui_theme_assets")["n"] == 16
    assert db.q1("SELECT count(*) AS n FROM plot_twin_state WHERE user_id = ?", (user_id,))["n"] == 24
    c01 = digital_twin.get_crop("C01")
    assert c01 is not None and c01["grow_minutes"] == 7 and c01["harvested_qty"] == 88


# ================================================================ 2) 地块编码与几何
def test_plot_numbering_bijection_and_isometric_orientation():
    order = plot_numbering.canonical_plot_order()
    assert len(order) == 24
    assert order == tuple((row, col) for row in range(6) for col in range(4))
    for plot_no in range(1, 25):
        row, col = plot_numbering.plot_no_to_rc(plot_no)
        assert plot_numbering.rc_to_plot_no(row, col) == plot_no
    for bad in (0, 25, -1, "x", 1.5):
        try:
            plot_numbering.plot_no_to_rc(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法地块编号应被拒绝：{bad!r}")

    summary = plot_numbering.direction_summary()
    assert summary["top_right"] == {"plot_no": 1, "row": 0, "col": 0}
    assert summary["right"] == {"plot_no": 4, "row": 0, "col": 3}
    assert summary["unlocked_last"] == {"plot_no": 20, "row": 4, "col": 3}
    assert summary["locked_first"] == {"plot_no": 21, "row": 5, "col": 0}
    assert summary["bottom_left"] == {"plot_no": 24, "row": 5, "col": 3}
    assert all(plot_numbering.default_unlocked(no) for no in range(1, 21))
    assert not any(plot_numbering.default_unlocked(no) for no in range(21, 25))

    layout = farm_board.BoardLayout(515.0, 1050.0, 90.0, 42.0)
    centers = {no: plot_numbering.plot_center(layout, no) for no in range(1, 25)}
    ys = {no: point[1] for no, point in centers.items()}
    xs = {no: point[0] for no, point in centers.items()}
    assert centers[1] == (515, 1050) and ys[1] == min(ys.values())
    assert ys[1] < ys[2] == ys[5]  # 第 0 行向右下 / 第 0 列向左下；1 号唯一最高
    assert centers[4] == (785, 1176) and xs[4] == max(xs.values())  # 最右顶点
    assert centers[20] == (425, 1344)  # 已解锁区末端
    assert centers[21] == (65, 1260) and xs[21] == min(xs.values())  # 最左顶点（未解锁排首格）
    assert centers[24] == (335, 1386) and ys[24] == max(ys.values())  # 左下角最底格
    assert [plot_numbering.plot_no_to_rc(no)[0] for no in range(21, 25)] == [5, 5, 5, 5]
    assert centers[24][0] < centers[1][0] and centers[24][1] > centers[1][1]


# ================================================================ 3) 作物档案 API / RBAC
def test_admin_crops_api_coverage_update_validation_and_rbac(client):
    admin_id, normal_id, admin, normal = _admin_and_normal(client)
    sample_registry.sync_catalog()

    resp = admin.get("/api/v1/admin/crops")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["total"] == 18 and len(body["crops"]) == 18
    assert body["summary"] == {
        "total": 18, "unlocked": 11, "locked": 7,
        "coverage": {"seed": 13, "seedling": 1, "bud": 1, "mature": 1},
    }
    crops = {item["crop_code"]: item for item in body["crops"]}
    assert crops["C01"]["coverage"] == {"seed": True, "seedling": False, "bud": False, "mature": False}
    assert crops["C03"]["coverage"] == {"seed": True, "seedling": True, "bud": True, "mature": True}
    assert crops["C14"]["coverage"] == {"seed": False, "seedling": False, "bud": False, "mature": False}
    assert all(crops[f"C{no:02d}"]["icon_exists"] is True for no in range(1, 19))
    assert crops["C01"]["icon_url"] == "/api/v1/admin/crops/C01/icon"

    icon = admin.get("/api/v1/admin/crops/C01/icon")
    assert icon.status_code == 200 and icon.headers["content-type"] == "image/png"
    assert icon.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert admin.get("/api/v1/admin/crops/C99/icon").status_code == 404

    update = admin.put("/api/v1/admin/crops/c01", json={
        "grow_minutes": 5,
        "is_unlocked": False,
        "current_tier": 2,
        "harvested_qty": 30,
        "stage_tiers": [{"tier": 4, "need_qty": 300, "exp": 20},
                        {"tier": 2, "need_qty": 60, "exp": 10}],
    })
    assert update.status_code == 200, update.text
    crop = update.json()["crop"]
    assert crop["grow_minutes"] == 5 and crop["is_unlocked"] is False
    assert crop["current_tier"] == 2 and crop["harvested_qty"] == 30
    assert crop["stage_tiers"] == [{"tier": 2, "need_qty": 60, "exp": 10},
                                   {"tier": 4, "need_qty": 300, "exp": 20}]
    assert admin.get("/api/v1/admin/crops/C01").json()["crop"]["grow_minutes"] == 5
    audit = db.q("SELECT * FROM audit_log WHERE action = 'digital_twin.crop.update'")
    assert audit and audit[-1]["target"] == "C01"

    for payload in (
        {"grow_minutes": 0},
        {"grow_minutes": 1441},
        {"grow_minutes": "abc"},
        {"current_tier": 0},
        {"harvested_qty": -1},
        {"is_unlocked": "maybe"},
        {"stage_tiers": "not-json"},
        {"stage_tiers": [{"tier": 1, "need_qty": 10, "exp": 1}, {"tier": 1, "need_qty": 20, "exp": 2}]},
        {"stage_tiers": [{"tier": 1, "need_qty": 0, "exp": 1}]},
        {"stage_tiers": [{"tier": 1, "need_qty": 10, "exp": 1, "extra": 2}]},
        {"unknown_field": 1},
    ):
        bad = admin.put("/api/v1/admin/crops/C01", json=payload)
        assert bad.status_code == 400, (payload, bad.text)
    assert admin.put("/api/v1/admin/crops/C99", json={"grow_minutes": 5}).status_code == 404
    # 非法更新不污染已保存数据
    assert digital_twin.get_crop("C01")["grow_minutes"] == 5

    # 普通用户 403 / 未登录 401
    assert normal.get("/api/v1/admin/crops").status_code == 403
    assert normal.put("/api/v1/admin/crops/C01", json={"grow_minutes": 6}).status_code == 403
    assert normal.get("/api/v1/admin/crops/C01/icon").status_code == 403
    with TestClient(client.app) as anon:
        assert anon.get("/api/v1/admin/crops").status_code == 401
    assert normal_id != admin_id


# ================================================================ 4) 地块台账 / 订单槽位 / 主题 UI 样本
def test_plots_api_crud_and_theme_assets_and_order_slots(client):
    admin_id, normal_id, admin, normal = _admin_and_normal(client)

    plots_resp = admin.get(f"/api/v1/admin/twin/plots?user_id={admin_id}")
    assert plots_resp.status_code == 200
    data = plots_resp.json()
    assert data["ok"] is True and data["total"] == 24 and data["user_id"] == admin_id
    plots = data["plots"]
    assert [item["plot_no"] for item in plots] == list(range(1, 25))
    assert data["numbering"]["rows"] == 6 and data["numbering"]["cols"] == 4
    assert data["numbering"]["key_points"]["top_right"] == {"plot_no": 1, "row": 0, "col": 0}
    assert data["numbering"]["key_points"]["bottom_left"] == {"plot_no": 24, "row": 5, "col": 3}
    assert data["summary"] == {"unlocked": 20, "locked": 4}
    for item in plots:
        expected_row, expected_col = plot_numbering.plot_no_to_rc(item["plot_no"])
        assert item["row_idx"] == expected_row and item["col_idx"] == expected_col
    assert plots[20]["is_unlocked"] is False and plots[20]["state"] == "locked"
    assert plots[23]["is_unlocked"] is False and plots[23]["state"] == "locked"

    updated = admin.put("/api/v1/admin/twin/plots/21", json={
        "user_id": admin_id, "is_unlocked": True, "state": "growing", "crop_code": "C01",
        "planted_at": 1700000000, "mature_at": 1700000060, "data_source": "manual",
        "last_verified_at": 1700000100,
    })
    assert updated.status_code == 200, updated.text
    plot = updated.json()["plot"]
    assert plot["plot_no"] == 21 and plot["is_unlocked"] is True
    assert plot["state"] == "growing" and plot["crop_code"] == "C01"
    assert plot["planted_at"] == 1700000000 and plot["data_source"] == "manual"
    persisted = admin.get(f"/api/v1/admin/twin/plots?user_id={admin_id}").json()["plots"][20]
    assert persisted["is_unlocked"] is True and persisted["state"] == "growing"
    assert persisted["crop_code"] == "C01"

    for payload, expected in (
        ({"state": "bogus"}, 400),
        ({"crop_code": "C99"}, 400),
        ({"data_source": "guess"}, 400),
        ({"is_unlocked": "?"}, 400),
        ({"unknown_field": 1}, 400),
        ({"user_id": 999999, "is_unlocked": True}, 404),
    ):
        body_payload = {"user_id": admin_id, **payload}
        bad = admin.put("/api/v1/admin/twin/plots/21", json=body_payload)
        assert bad.status_code == expected, (payload, bad.status_code, bad.text)
    assert admin.put("/api/v1/admin/twin/plots/25", json={"is_unlocked": True}).status_code == 400

    # 普通用户 403
    assert normal.get(f"/api/v1/admin/twin/plots?user_id={admin_id}").status_code == 403
    assert normal.put("/api/v1/admin/twin/plots/21", json={"is_unlocked": True}).status_code == 403

    # 花园订单多槽位底座（服务层）
    assert digital_twin.ensure_order_slots(admin_id, 8) == 8
    slots = digital_twin.list_order_slots(admin_id)
    assert len(slots) == 8 and [item["slot_no"] for item in slots] == list(range(1, 9))
    assert all(item["status"] == "unknown" for item in slots)
    slot = digital_twin.upsert_order_slot(admin_id, 1, {
        "status": "ready", "ready_at": 1700001000,
        "slot_box_json": {"x": 10, "y": 20, "w": 30, "h": 40}, "last_synced_at": 1700000900,
    })
    assert slot["status"] == "ready" and slot["ready_at"] == 1700001000
    assert json.loads(slot["slot_box_json"]) == {"x": 10, "y": 20, "w": 30, "h": 40}
    refreshed = digital_twin.upsert_order_slot(admin_id, 1, {"status": "refreshing"})
    assert refreshed["status"] == "refreshing" and refreshed["slot_box_json"] == slot["slot_box_json"]
    for bad_slot in ({"status": "bogus"}, {"slot_box_json": "{bad"}, {"unknown": 1}):
        try:
            digital_twin.upsert_order_slot(admin_id, 1, bad_slot)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法槽位更新应被拒绝：{bad_slot}")

    # 双主题 UI 样本清单
    themes_resp = admin.get("/api/v1/admin/theme-ui-assets")
    assert themes_resp.status_code == 200
    themes_body = themes_resp.json()
    assert themes_body["total"] == 16 and len(themes_body["themes"]) == 2
    theme_map = {theme["theme_id"]: theme for theme in themes_body["themes"]}
    assert list(theme_map) == ["default_grass", "winter_snow"]
    for theme in theme_map.values():
        assert theme["total"] == 8 and theme["enabled_count"] == 8 and theme["covered_count"] == 8
        keys = [item["control_key"] for item in theme["controls"]]
        assert keys == ["go_space", "return_garden", "basket", "seedbar",
                        "order_entry", "order_submit", "countdown_icon", "harvest_label"]
        assert all(item["asset_exists"] is True and item["enabled"] is True for item in theme["controls"])
    grass = {item["control_key"]: item for item in theme_map["default_grass"]["controls"]}
    assert grass["go_space"]["core_inset"] == 18 and grass["go_space"]["match_threshold"] == 0.84
    assert grass["basket"]["core_inset"] == 22 and grass["basket"]["match_threshold"] == 0.80

    changed = digital_twin.update_ui_theme_asset(
        "winter_snow", "basket", {"core_inset": 25, "match_threshold": 0.9, "enabled": False})
    assert changed["core_inset"] == 25 and changed["match_threshold"] == 0.9 and changed["enabled"] is False
    for theme_id, control, payload, exc_type in (
        ("unknown_theme", "basket", {"core_inset": 20}, FileNotFoundError),
        ("winter_snow", "unknown_control", {"core_inset": 20}, FileNotFoundError),
        ("winter_snow", "basket", {"core_inset": 50}, ValueError),
        ("winter_snow", "basket", {"match_threshold": 1.5}, ValueError),
        ("winter_snow", "basket", {"asset_path": "../secret.png"}, ValueError),
    ):
        try:
            digital_twin.update_ui_theme_asset(theme_id, control, payload)
        except exc_type:
            pass
        else:
            raise AssertionError(f"非法主题样本更新应被拒绝：{theme_id}/{control}/{payload}")

    assert normal.get("/api/v1/admin/theme-ui-assets").status_code == 403
    with TestClient(client.app) as anon:
        assert anon.get(f"/api/v1/admin/twin/plots?user_id={admin_id}").status_code == 401
    assert normal_id != admin_id


# ================================================================ 5) Web 界面契约
def test_digital_twin_ui_contract_and_admin_only_visibility(client):
    admin_id, normal_id, admin, normal = _admin_and_normal(client)
    admin_html = admin.get("/app/settings").text
    normal_html = normal.get("/app/settings").text

    for marker in (
        'id="sampleArchivePane"', 'id="sampleTabCropArchive"', 'id="sampleTabPlotsThemes"',
        'id="dtCropGrid"', 'id="dtBoard"', 'id="dtThemeList"',
        'id="dtCropModal"', 'id="dtCropModalSave"', 'id="dtCropTiers"',
        "作物种子 / 作物档案", "地块编号与主题 UI 样本",
        "1 号 = 最上方右侧顶点", "24 号 = 左下角最底格",
    ):
        assert marker in admin_html, f"管理员样本页缺少 {marker}"
    assert 'id="digitalTwinCard"' not in admin_html
    assert 'id="digitalTwinCard"' not in normal_html
    assert 'id="sampleArchivePane"' not in normal_html
    assert 'id="dtCropModal"' not in normal_html
    assert "digitalTwinCard" not in normal_html
    assert "samples.js" not in normal_html

    tpl = (TEMPLATES / "_settings_samples.html").read_text(encoding="utf-8")
    for token in ("sampleTabCropArchive", "sampleTabPlotsThemes", "data-sample-view",
                  "role=\"tablist\"", "aria-modal=\"true\""):
        assert token in tpl, f"_settings_samples.html 缺少 {token}"
    assert 'id="digitalTwinCard"' not in tpl
    for forbidden in ("window.prompt", "window.confirm", "window.alert", "prompt(", "confirm(", "alert("):
        assert forbidden not in tpl, f"_settings_samples.html 不得使用原生弹窗：{forbidden}"

    js = (STATIC / "samples.js").read_text(encoding="utf-8")
    for token in (
        "/api/v1/admin/crops", "/api/v1/admin/twin/plots", "/api/v1/admin/theme-ui-assets",
        "loadDigitalTwin", "data-sample-view", "data-dt-edit", "renderCropMatrix", "renderPlotBoard",
        "renderThemeAssets", "openCropModal", "saveCropModal", "stage_tiers", "is_unlocked",
        "encodeURIComponent(code)",
    ):
        assert token in js, f"samples.js 缺少 {token}"
    for forbidden in ("window.prompt", "window.confirm", "window.alert", "prompt(", "confirm(", "alert("):
        assert forbidden not in js, f"samples.js 不得使用原生弹窗：{forbidden}"

    css = (STATIC / "app.css").read_text(encoding="utf-8")
    section = css[css.index("Gate 21A · 数字孪生底座"):]
    for token in (".dt-crop-grid", ".dt-board-row", ".dt-row-r0", ".dt-plot.locked",
                  ".dt-theme-card", ".dt-crop-modal"):
        assert token in section, f"app.css 缺少数字孪生样式 {token}"
    assert re.search(r"#[0-9a-fA-F]{3,8}\b", section) is None, "数字孪生样式不得硬编码 hex 色值"
    assert "rgb(" not in section and "rgba(" not in section
    focus_block = section[section.index(".dt-crop-modal input:focus"):]
    focus_block = focus_block[:focus_block.index("}")]
    for expected in ("border-color: var(--accent)", "outline: none", "box-shadow: none"):
        assert expected in focus_block, f"输入框聚焦缺少 {expected}"
    # 不新增抽屉 / Toggle，保持既有设置页结构计数稳定
    assert admin_html.count('class="drawer-toggle"') == 24
    assert admin_html.count('class="toggle"') == 28


def test_digital_twin_service_metadata_and_icon_paths(env):
    sample_registry.sync_catalog()
    crops = digital_twin.list_crops()
    assert [crop["crop_code"] for crop in crops] == [f"C{index:02d}" for index in range(1, 19)]
    assert all(crop["icon_exists"] for crop in crops)
    for code in ("C15", "C16", "C17", "C18"):
        payload, mime = digital_twin.serve_crop_icon(code)
        assert mime == "image/png" and payload.startswith(b"\x89PNG")
    try:
        digital_twin.serve_crop_icon("C99")
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("不存在作物图标应抛 FileNotFoundError")
    themes = digital_twin.list_ui_theme_assets()
    assert len(themes) == 2 and all(theme["total"] == 8 for theme in themes)
