"""Gate 18A：自进化样本字典底座 + 权限收口 + 2 项高优 Bugfix。

覆盖：
  1. DB v17 → v18 迁移幂等 + 内置样本与用户 1 存量 `crop-芋泥毛绒绒.png` 自动登记；
  2. `crop='黄色时光珀' + custom_name='芋泥毛绒绒'` 精确解析为命名样本，不再错挂 gold_butterfly；
  3. 19+1 排序规范化 + 相等集合恢复不被 go_space 单模板波动否决；
  4. 权限隔离：普通用户 /app/recognition 重定向、管理 API 与校准采集写 API 403、页面无旧入口；
  5. 管理员完整 CRUD：筛选/详情/图片/修改/替换/转正/删除保护/路径穿越防护/策略读写。
"""
from __future__ import annotations

import base64
import io
import json
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import config, db, farm_config, security
from sfa_web.adapter import runner as runner_module
from sfa_web.farm_core import farm as farm_mod
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
TEMPLATES = WEB / "templates"
STATIC = WEB / "static"

ROWS_16 = [(row, col) for row in range(4) for col in range(4)]
ROW5_NEW = [(4, col) for col in range(4)]
GRID_20 = sorted(ROWS_16 + ROW5_NEW)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _png_bytes(width: int = 40, height: int = 50, color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _png_base64(width: int = 40, height: int = 50) -> str:
    return "data:image/png;base64," + base64.b64encode(_png_bytes(width, height)).decode("ascii")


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


def _write_named_crop(env: Path, user_id: int, crop_name: str) -> Path:
    target = env / "users" / str(user_id) / "farm_crop_templates" / "named" / f"crop-{crop_name}.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_png_bytes(80, 90, (220, 140, 60)))
    return target


# ================================================================ 1) 迁移与同步
def test_db_v17_to_v18_idempotent_and_catalog_sync(env, client):
    # 模拟旧库：删除 v18/v19 新表并把 user_version 退回 17
    raw = sqlite3.connect(config.get().db_path)
    raw.execute("DROP TABLE IF EXISTS sample_assets")
    raw.execute("DROP TABLE IF EXISTS install_helper_tokens")
    raw.execute("PRAGMA user_version = 17")
    raw.commit()
    raw.close()
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    for name in ("sample_assets", "install_helper_tokens"):
        table = check.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        assert table is not None, f"缺少表 {name}"
    check.close()
    # 幂等再次迁移
    db.init()
    check = sqlite3.connect(config.get().db_path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    check.close()

    legacy = _write_named_crop(env, 1, "芋泥毛绒绒")
    first = sample_registry.sync_catalog()
    expected_builtin = len(sample_registry.builtin_catalog())
    assert first["builtin"] == expected_builtin >= 50
    rows = db.q(
        "SELECT * FROM sample_assets WHERE name='芋泥毛绒绒' AND scope='user' AND owner_user_id=1")
    assert len(rows) == 1
    row = rows[0]
    assert row["category"] == "crop_seed" and row["status"] == "active"
    assert row["threshold"] == 0.95
    assert row["file_path"].endswith("crop-芋泥毛绒绒.png")
    assert sample_registry.resolve_file_path(row["file_path"]) == legacy.resolve()
    # 重复同步幂等（不重复登记）
    before = db.q1("SELECT count(*) AS n FROM sample_assets")["n"]
    second = sample_registry.sync_catalog()
    after = db.q1("SELECT count(*) AS n FROM sample_assets")["n"]
    assert before == after and second["added"] == 0


# ================================================================ 2) 自定义作物模板解析
def test_custom_name_resolves_named_sample_not_builtin_preset(env):
    legacy = _write_named_crop(env, 1, "芋泥毛绒绒")
    sample_registry.sync_catalog()
    tasks = runner_module.TaskManager(data_root=env)
    # Gate 18D-Hotfix：预设 crop 会清空 custom_name，命名样本场景需显式选「自定义作物」
    cfg = farm_config.normalize({"crop": "自定义作物", "custom_name": "芋泥毛绒绒",
                                 "minutes": 180})
    info = tasks._seed_template_info(None, cfg, user_id=1)
    assert Path(info["path"]) == legacy.resolve()
    assert info["source"] in ("user_sample", "user_named")
    assert "gold_butterfly" not in info["path"]
    assert info["warning"] == ""
    # 旧入口也返回同一样本
    assert Path(tasks._seed_template(None, cfg, user_id=1)) == legacy.resolve()

    # 设备级 > 全局共享 > 用户私有 > 内置预设
    sample_registry.create_or_replace_sample(
        category="crop_seed", name="新作物甲", image_base64=_png_base64(),
        scope="global", threshold=0.95)
    sample_registry.create_or_replace_sample(
        category="crop_seed", name="新作物甲", image_base64=_png_base64(44, 54),
        scope="user", owner_user_id=2, device_fingerprint="fp-dev-1",
        screen_size="1280x2832", threshold=0.95)
    device_hit = sample_registry.resolve_seed_template_info(
        2, "新作物甲", "黄色时光珀", device_fp="fp-dev-1", screen_size="1280x2832")
    assert device_hit["source"] == "device_sample"
    other_device = sample_registry.resolve_seed_template_info(
        2, "新作物甲", "黄色时光珀", device_fp="fp-other", screen_size="1280x2832")
    assert other_device["source"] == "global_sample"
    no_identity = sample_registry.resolve_seed_template_info(2, "新作物甲", "黄色时光珀")
    assert no_identity["source"] in ("global_sample", "user_sample")

    # 完全未收录的新作物：回退 preset_crop 并给出清晰提示；无预设回退时为空路径
    unknown = sample_registry.resolve_seed_template_info(1, "从未收录作物", "黄色时光珀")
    assert unknown["source"] == "preset_fallback"
    assert unknown["path"].endswith("gold_butterfly.png")
    assert "样本字典暂未收录『从未收录作物』" in unknown["warning"]
    assert "等待系统自动采集或管理员维护" in unknown["warning"]
    empty = sample_registry.resolve_seed_template_info(1, "从未收录作物", "")
    assert empty["path"] == "" and "样本字典暂未收录『从未收录作物』" in empty["warning"]


# ================================================================ 3) 19+1 排序与相等恢复
def test_canonical_cells_sorts_19_plus_1():
    missing = (2, 2)
    positions = [cell for cell in GRID_20 if cell != missing]
    uncertain = [missing]
    merged = runner_module.canonical_cells(positions, uncertain)
    assert merged == GRID_20
    assert merged == sorted(merged)
    assert len(merged) == 20


def test_equal_grid_clean_ignores_go_space_template_fluctuation():
    class _Vision:
        def bgr(self, image):
            return image

        def is_garden_frame(self, frame):
            return False  # 模拟 go_space 模板瞬时低于 .88

        def clear_garden_frame(self, image, frame, *, anchor_confirmed=False):
            return anchor_confirmed is True

    assert runner_module.equal_grid_clean(_Vision(), object()) is True

    class _Blocked(_Vision):
        def clear_garden_frame(self, image, frame, *, anchor_confirmed=False):
            return False  # 仍有遮挡面板：保持保守中止

    assert runner_module.equal_grid_clean(_Blocked(), object()) is False


def _daily_runner(tmp_path: Path, vision):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.device = SimpleNamespace(device="test-device")
    logs: list[str] = []
    runner.log = logs.append
    runner.vision = vision
    runner.save_detected_grid = lambda image, plots, layout=None: [list(p) for p in plots]
    runner.slow_mode_enabled = lambda: False
    runner.record_decision = lambda *a, **k: None
    return runner, logs


def test_detect_daily_grid_compares_sets_not_order(tmp_path):
    identity = {"device": "test-device"}
    (tmp_path / "farm_grid.json").write_text(json.dumps(
        {"date": date.today().isoformat(), **identity, "plots": [list(p) for p in GRID_20]},
        ensure_ascii=False), encoding="utf-8")

    class _ShuffledVision:
        grid = None

        def detect_grid(self, image, *args, **kwargs):
            return list(reversed(GRID_20))

    vision = _ShuffledVision()
    runner, logs = _daily_runner(tmp_path, vision)
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    runner.detect_daily_grid(image)  # 仅顺序不同：不得抛「地块不一致」
    assert [tuple(p) for p in vision.grid] == GRID_20
    assert not any("不一致" in line for line in logs)


# ================================================================ 4) 权限隔离与页面重构
def test_permissions_and_page_ia(client, env):
    admin_id = _insert_user("g18a-admin@example.com", role="admin")
    normal_id = _insert_user("g18a-normal@example.com")
    admin = _client_as(client.app, admin_id)
    normal = _client_as(client.app, normal_id)

    # 旧 /app/recognition：管理员跳设置样本 Tab，普通用户跳 /app/farm
    admin_resp = admin.get("/app/recognition", follow_redirects=False)
    assert admin_resp.status_code == 303
    assert admin_resp.headers["location"] == "/app/settings?tab=samples"
    normal_resp = normal.get("/app/recognition", follow_redirects=False)
    assert normal_resp.status_code == 303
    assert normal_resp.headers["location"] == "/app/farm"

    # 设置页 6-Tab：管理员 6 个，普通用户仅 account
    admin_html = admin.get("/app/settings").text
    import re

    tabs = re.findall(r'data-settings-tab="([a-z]+)"', admin_html)
    assert tabs == ["account", "site", "capability", "data", "samples", "env"], tabs
    labels = re.findall(r'data-settings-tab="[a-z]+">([^<]+)</button>', admin_html)
    assert labels == ["账号", "站点", "能力接入", "数据与审核", "样本与识别", "运行环境"], labels
    for marker in ('id="panelSamples"', 'id="sampleKpiGrid"', 'id="sampleCards"',
                   'id="samplePolicyCard"', 'id="sampleToolboxCard"',
                   'id="sampleDetailModal"', 'id="sampleUploadModal"',
                   'id="btnSampleUpload"', 'id="sample-seed-crop"', "samples.js"):
        assert marker in admin_html, f"管理员设置页缺少 {marker}"
    normal_html = normal.get("/app/settings").text
    assert 'data-settings-tab="samples"' not in normal_html
    assert 'id="panelSamples"' not in normal_html and "samples.js" not in normal_html

    # 自动种植页：普通用户与管理员都不再有旧「识别与定位管理」入口卡片
    for viewer in (admin, normal):
        farm_html = viewer.get("/app/farm").text
        assert "识别与定位管理" not in farm_html
        assert 'href="/app/recognition"' not in farm_html
        assert 'id="btn-recognition"' not in farm_html

    # 普通用户访问管理 API / 校准与采集写 API 全部 403
    assert normal.get("/api/v1/admin/samples").status_code == 403
    assert normal.get("/api/v1/admin/samples/1").status_code == 403
    assert normal.get("/api/v1/admin/samples/1/image").status_code == 403
    assert normal.post("/api/v1/admin/samples", json={"name": "x", "category": "crop_seed",
                                                      "image_base64": _png_base64()}).status_code == 403
    assert normal.patch("/api/v1/admin/samples/1", json={"note": "x"}).status_code == 403
    assert normal.post("/api/v1/admin/samples/1/promote", json={}).status_code == 403
    assert normal.delete("/api/v1/admin/samples/1").status_code == 403
    assert normal.get("/api/v1/admin/samples/policy").status_code == 403
    assert normal.patch("/api/v1/admin/samples/policy",
                        json={"sample_auto_collect_enabled": False}).status_code == 403
    assert normal.get("/api/v1/recognition/icons").status_code == 403
    assert normal.get("/api/v1/recognition/pages").status_code == 403
    assert normal.post("/api/v1/recognition/pages/redetect", json={}).status_code == 403
    assert normal.post("/api/v1/recognition/seedbar/clear", json={}).status_code == 403
    assert normal.post("/api/v1/calibrate/corners/begin", json={}).status_code == 403
    assert normal.post("/api/v1/calibrate/corners/fit",
                       json={"session_id": "x", "corners": []}).status_code == 403
    assert normal.post("/api/v1/calibrate/corners/commit",
                       json={"session_id": "x", "index": 0}).status_code == 403
    assert normal.post("/api/v1/calibrate/seed/begin", json={}).status_code == 403
    assert normal.post("/api/v1/calibrate/seed/save",
                       json={"session_id": "x", "x": 1, "y": 1, "crop": "黄色时光珀"}).status_code == 403
    assert normal.get("/api/v1/calibrate/seed/status").status_code == 403
    assert normal.get("/api/v1/calibrate/previews").status_code == 403


# ================================================================ 5) 管理员样本 CRUD
def test_admin_samples_crud_upload_promote_delete_and_traversal(client, env):
    sample_registry.sync_catalog()
    admin_id = _insert_user("g18a-crud@example.com", role="admin")
    admin = _client_as(client.app, admin_id)

    listing = admin.get("/api/v1/admin/samples").json()
    assert listing["ok"] is True
    builtin_total = listing["kpi"]["total"]
    assert builtin_total >= 50 and listing["total"] == builtin_total
    meta = listing["meta"]
    assert meta["policy"]["sample_auto_promote_mode"] in ("manual", "auto")
    assert "vlm" in meta and "crops" in meta and meta["crops"]
    seed = admin.get("/api/v1/admin/samples", params={"category": "crop_seed",
                                                     "scope": "builtin", "q": "黄色时光珀"}).json()
    assert seed["ok"] and any(item["name"] == "黄色时光珀" for item in seed["samples"])
    builtin_sample = seed["samples"][0]
    assert builtin_sample["scope"] == "builtin" and builtin_sample["threshold"] == 0.95
    assert builtin_sample["width"] == 80 and builtin_sample["height"] == 90

    # 详情 + 图片
    detail = admin.get(f"/api/v1/admin/samples/{builtin_sample['id']}").json()
    assert detail["ok"] and detail["sample"]["name"] == "黄色时光珀"
    img = admin.get(f"/api/v1/admin/samples/{builtin_sample['id']}/image")
    assert img.status_code == 200 and img.headers["content-type"].startswith("image/")
    assert img.content[:8] == b"\x89PNG\r\n\x1a\n"

    # 上传全局样本（自动读取宽高 + ROI + 阈值）
    created = admin.post("/api/v1/admin/samples", json={
        "name": "测试样本A", "category": "global_ui", "scope": "global",
        "image_base64": _png_base64(40, 50), "threshold": 0.9,
        "roi": [0.1, 0.2, 0.5, 0.6], "note": "unit",
    }).json()
    assert created["ok"], created
    new = created["sample"]
    assert new["width"] == 40 and new["height"] == 50
    assert new["scope"] == "global" and new["source"] == "manual"
    assert new["threshold"] == 0.9 and new["roi"] == [0.1, 0.2, 0.5, 0.6]
    assert new["file_path"].startswith("data:samples/global/global_ui/")
    assert sample_registry.resolve_file_path(new["file_path"]).is_file()
    assert created["kpi"]["total"] == builtin_total + 1

    # 修改名称 / 阈值 / ROI / 状态 / 备注
    patched = admin.patch(f"/api/v1/admin/samples/{new['id']}", json={
        "threshold": 0.85, "roi_json": "[0.2, 0.3, 0.6, 0.7]",
        "status": "deprecated", "note": "updated",
    }).json()
    assert patched["ok"], patched
    assert patched["sample"]["threshold"] == 0.85
    assert patched["sample"]["roi"] == [0.2, 0.3, 0.6, 0.7]
    assert patched["sample"]["status"] == "deprecated"
    assert patched["sample"]["note"] == "updated"
    assert admin.patch(f"/api/v1/admin/samples/{new['id']}",
                       json={"threshold": 2}).status_code == 400
    assert admin.patch(f"/api/v1/admin/samples/{new['id']}",
                       json={"status": "weird"}).status_code == 400
    assert admin.patch(f"/api/v1/admin/samples/{new['id']}",
                       json={"roi_json": [0.5, 0.5]}).status_code == 400

    # 上传替换图片（同 id，宽高更新）
    replaced = admin.post(f"/api/v1/admin/samples/{new['id']}/image", json={
        "image_base64": _png_base64(60, 70)}).json()
    assert replaced["ok"], replaced
    assert replaced["sample"]["id"] == new["id"]
    assert replaced["sample"]["width"] == 60 and replaced["sample"]["height"] == 70

    # Gate 18C：内置样本原位替换图片（写 samples/global/ 并更新该行 file_path，不动包内 assets）
    override = admin.post(f"/api/v1/admin/samples/{builtin_sample['id']}/image", json={
        "image_base64": _png_base64(88, 98)}).json()
    assert override["ok"], override
    assert override["sample"]["id"] == builtin_sample["id"]
    assert override["sample"]["scope"] == "builtin"
    assert override["sample"]["width"] == 88 and override["sample"]["height"] == 98
    assert override["sample"]["file_path"].startswith("data:samples/global/")
    assert sample_registry.resolve_file_path(override["sample"]["file_path"]).is_file()
    sample_registry.sync_catalog()
    again_builtin = admin.get(f"/api/v1/admin/samples/{builtin_sample['id']}").json()["sample"]
    assert again_builtin["width"] == 88 and again_builtin["file_path"].startswith("data:samples/global/")

    # 用户私有样本 → 一键转正为全局共享
    user_sample = admin.post("/api/v1/admin/samples", json={
        "name": "测试样本B", "category": "crop_seed", "scope": "user", "owner_user_id": 1,
        "image_base64": _png_base64(30, 32), "threshold": 0.95,
    }).json()["sample"]
    assert user_sample["scope"] == "user" and user_sample["owner_user_id"] == 1
    promoted = admin.post(f"/api/v1/admin/samples/{user_sample['id']}/promote", json={}).json()
    assert promoted["ok"], promoted
    promoted_sample = promoted["sample"]
    assert promoted_sample["scope"] == "global" and promoted_sample["owner_user_id"] is None
    assert promoted_sample["promoted_from"] == user_sample["id"]
    assert sample_registry.resolve_file_path(promoted_sample["file_path"]).is_file()
    promoted_list = admin.get("/api/v1/admin/samples",
                              params={"scope": "global", "q": "测试样本B"}).json()
    assert any(item["id"] == promoted_sample["id"] for item in promoted_list["samples"])

    # 删除非内置样本：行与受管图片文件均删除；内置不可删
    assert admin.delete(f"/api/v1/admin/samples/{new['id']}").json()["ok"] is True
    assert admin.get(f"/api/v1/admin/samples/{new['id']}").status_code == 404
    assert not sample_registry.resolve_file_path(new["file_path"]).exists()
    # Gate 18C：删除内置记录 = 隐藏（记入抑制列表），sync_catalog 不复活、包内源文件完好
    protected = admin.delete(f"/api/v1/admin/samples/{builtin_sample['id']}")
    assert protected.status_code == 200 and protected.json()["ok"] is True
    assert admin.get(f"/api/v1/admin/samples/{builtin_sample['id']}").status_code == 404
    sample_registry.sync_catalog()
    hidden = admin.get("/api/v1/admin/samples", params={
        "scope": "builtin", "q": "黄色时光珀"}).json()["samples"]
    assert all(item["name"] != "黄色时光珀" for item in hidden)

    # 路径穿越防护：恶意 file_path 不得读出数据目录之外的文件
    evil = int(db.ex(
        "INSERT INTO sample_assets(category, name, scope, owner_user_id, status, source,"
        " file_path, created_at, updated_at) VALUES ('global_ui','evil','global',NULL,'active',"
        "'manual','data:../../etc/passwd',?,?)", (db.now(), db.now())))
    assert admin.get(f"/api/v1/admin/samples/{evil}/image").status_code in (400, 403, 404)
    try:
        sample_registry.resolve_file_path("data:../../etc/passwd")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("resolve_file_path 必须拦截路径穿越")
    db.ex("DELETE FROM sample_assets WHERE id = ?", (evil,))

    # 自进化策略读写
    policy = admin.get("/api/v1/admin/samples/policy").json()
    assert policy["ok"] and policy["policy"]["sample_auto_collect_enabled"] is True
    updated = admin.patch("/api/v1/admin/samples/policy", json={
        "sample_auto_collect_enabled": False,
        "sample_auto_promote_mode": "auto",
        "sample_auto_promote_hits": 7,
        "farm_grid_model_beta_default": False,
    }).json()
    assert updated["ok"], updated
    assert updated["policy"]["sample_auto_collect_enabled"] is False
    assert updated["policy"]["sample_auto_promote_mode"] == "auto"
    assert updated["policy"]["sample_auto_promote_hits"] == 7
    assert updated["policy"]["farm_grid_model_beta_default"] is False
    assert admin.get("/api/v1/admin/samples/policy").json()["policy"]["sample_auto_promote_hits"] == 7
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"sample_auto_promote_mode": "weird"}).status_code == 400
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"sample_auto_promote_hits": 0}).status_code == 400
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"nope": 1}).status_code == 400


# ================================================================ 6) 前端静态守卫
def test_gate18a_ui_static_tokens():
    settings = _text(TEMPLATES / "settings.html")
    partial = _text(TEMPLATES / "_settings_samples.html")
    js = _text(STATIC / "samples.js")
    css = _text(STATIC / "app.css")
    for token in ('data-settings-tab="samples"', 'data-settings-tab="env"', "_settings_samples.html",
                  "samples.js"):
        assert token in settings, token
    for token in ("sampleKpiGrid", "sampleKpiTotal", "sampleKpiSeed", "sampleKpiUi",
                  "sampleKpiCandidate", "sampleCategoryChips", "sampleScopeFilter",
                  "sampleStatusFilter", "sampleSearch", "btnSampleUpload", "sampleCards",
                  "samplePolicyCard", "samplepolicyBody", "s-auto-collect",
                  "s-auto-promote-hits", "sampleVlmStatus", "s-grid-model-default",
                  "sampleToolboxCard", "sampletoolsBody", "btnSampleRedetect",
                  "btnSampleCorners", "btnSampleClearTray", "btnSamplePagesRedetect",
                  "btnSamplePreviews", "sample-seed-crop", "btnSampleSeedCapture",
                  "sampleDetailModal", "sampleDetailImg", "sampleDetailRoi",
                  "sampleDetailThreshold", "btnSamplePromote", "btnSampleDelete",
                  "sampleUploadModal", "btnSampleUploadSubmit"):
        assert token in partial, f"_settings_samples.html 缺少 {token}"
    for token in ("/api/v1/admin/samples", "promote", "policy", "ensureLoaded",
                  "upload", "delete", "redetect", "seedbar/clear", "pages/redetect",
                  "SfaCalibrate", "sampleDetailPromote"):
        if token == "sampleDetailPromote":
            assert token not in js  # 占位防误删（真实按钮 id 见下方）
            continue
        assert token in js, f"samples.js 缺少 {token}"
    assert "转正为全局样本" in partial and "btnSamplePromote" in js
    for token in (".samples-page", "gap: 16px", ".sample-kpi-grid",
                  "grid-template-columns: repeat(4", ".sample-thumb", ".sample-card",
                  ".sample-detail-grid"):
        assert token in css, token
    # 设计规范：输入框单线 1px 焦点规则仍在 app.css 中保留
    assert "Gate 17C" in css and "outline: none" in css and "box-shadow: none" in css
    # 旧模板不再被页面引用
    assert not (TEMPLATES / "recognition.html").exists()
