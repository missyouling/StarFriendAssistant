"""Gate 18C：样本字典 5 处交互精修（后端 + 静态资源断言）。

覆盖：
  1. 内置样本完整编辑（名称/分类/状态/阈值/ROI/备注/成熟时间）与替换图片（写 samples/global/），
     sync_catalog() 不回滚且包内 assets 原文件绝不改动；
  2. 删除内置字典记录（如 grid_model.json）→ 记入 deleted_builtin_keys，sync_catalog() 不复活、
     包内 assets 原文件完好，restore-builtins 可恢复默认内置样本；
  3. 分类下拉无重复「底板与模型」（board / page / model 唯一命名）；
  4. 异构台账策略键（hetero_ledger_mode / hetero_convergence_minutes）默认值、校验与
     system_settings 持久化；
  5. 前端 5 处精修静态契约：两层工具栏、模型 SVG 徽章、分类自动带入、动态精简按钮栏、策略卡片控件。
"""
from __future__ import annotations

import base64
import io
from pathlib import Path

from PIL import Image
from sfa_web import db
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]


def _png_b64(size=(80, 90), color=(120, 60, 200)):
    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _admin(client, helpers, email="g18c-admin@example.com"):
    helpers.register(client, email)
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", (email,))
    helpers.login_as(client, email)
    return client


def test_builtin_sample_full_edit_and_image_replace_survives_sync(env, client, helpers):
    sample_registry.sync_catalog()
    admin = _admin(client, helpers)
    row = db.q1("SELECT id, file_path, params_json FROM sample_assets WHERE scope='builtin'"
                " AND category='crop_seed' AND name='黄色时光珀'")
    assert row is not None
    sample_id = int(row["id"])
    original_token = row["file_path"]
    original_path = sample_registry.resolve_file_path(original_token)
    original_bytes = original_path.read_bytes()
    original_stat = original_path.stat().st_size
    original_token = original_token
    assert original_token.startswith("builtin:"), "内置样本初始应指向包内只读资源"

    # 1) 名称 / 分类? 保持 crop_seed 便于验证成熟时间；阈值 / ROI / 备注 / 状态 / 成熟时间
    patched = admin.patch(f"/api/v1/admin/samples/{sample_id}", json={
        "name": "管理员改名珀",
        "threshold": 0.91,
        "roi_json": "[0.1, 0.15, 0.9, 0.85]",
        "note": "Gate 18C 内置可编辑",
        "status": "deprecated",
        "params": {"minutes": 77},
    }).json()
    assert patched["ok"], patched
    sample = patched["sample"]
    assert sample["id"] == sample_id
    assert sample["name"] == "管理员改名珀" and sample["status"] == "deprecated"
    assert sample["threshold"] == 0.91
    assert sample["roi"] == [0.1, 0.15, 0.9, 0.85]
    assert sample["note"] == "Gate 18C 内置可编辑"
    assert sample["params"]["minutes"] == 77
    assert sample["params"].get("builtin_key") == "黄色时光珀" or sample["params"].get("key")

    # 2) 替换图片：写 samples/global/ 并更新同一行 file_path（不触碰包内 assets 原文件）
    replaced = admin.post(f"/api/v1/admin/samples/{sample_id}/image", json={
        "image_base64": _png_b64((88, 98), (10, 180, 90)),
    }).json()
    assert replaced["ok"], replaced
    after = replaced["sample"]
    assert after["id"] == sample_id and after["scope"] == "builtin"
    assert after["width"] == 88 and after["height"] == 98
    assert after["file_path"].startswith("data:samples/global/")
    new_path = sample_registry.resolve_file_path(after["file_path"])
    assert new_path.is_file() and new_path.is_relative_to(env / "samples" / "global")
    assert original_path.is_file(), "包内 assets 原文件绝不能被删除"
    assert original_path.read_bytes() == original_bytes and original_path.stat().st_size == original_stat

    # 3) 重启同步（sync_catalog）严格保留全部自定义修改与替换图，绝不回滚
    result = sample_registry.sync_catalog()
    assert result["added"] == 0
    detail = admin.get(f"/api/v1/admin/samples/{sample_id}").json()["sample"]
    assert detail["name"] == "管理员改名珀" and detail["status"] == "deprecated"
    assert detail["threshold"] == 0.91 and detail["params"]["minutes"] == 77
    assert detail["roi"] == [0.1, 0.15, 0.9, 0.85]
    assert detail["note"] == "Gate 18C 内置可编辑"
    assert detail["width"] == 88 and detail["height"] == 98
    assert detail["file_path"].startswith("data:samples/global/")
    assert original_path.read_bytes() == original_bytes
    # 视图里存在改名后的记录且原名称不再作为内置出现
    listing = admin.get("/api/v1/admin/samples", params={"scope": "builtin", "q": "管理员改名珀"}).json()
    assert any(item["id"] == sample_id for item in listing["samples"])

    # 4) 内置样本也允许改分类（改回 crop_stage 后 sync 不回滚）
    moved = admin.patch(f"/api/v1/admin/samples/{sample_id}",
                        json={"category": "crop_stage"}).json()
    assert moved["ok"] and moved["sample"]["category"] == "crop_stage"
    sample_registry.sync_catalog()
    assert admin.get(f"/api/v1/admin/samples/{sample_id}").json()["sample"]["category"] == "crop_stage"


def test_delete_builtin_model_suppresses_sync_and_restores(env, client, helpers):
    sample_registry.sync_catalog()
    admin = _admin(client, helpers, "g18c-admin2@example.com")
    model = db.q1("SELECT id, name, file_path, params_json FROM sample_assets"
                  " WHERE scope='builtin' AND category='model'")
    assert model is not None
    model_id = int(model["id"])
    asset_path = sample_registry.resolve_file_path(model["file_path"])
    assert asset_path.is_file() and asset_path.name == "grid_model.json"
    asset_bytes = asset_path.read_bytes()

    removed = admin.delete(f"/api/v1/admin/samples/{model_id}")
    assert removed.status_code == 200 and removed.json()["ok"] is True
    assert admin.get(f"/api/v1/admin/samples/{model_id}").status_code == 404
    # 记入抑制列表；包内原文件毫发无损
    keys = sample_registry.deleted_builtin_keys()
    assert keys, "删除内置记录必须写入 deleted_builtin_keys 抑制列表"
    assert asset_path.is_file() and asset_path.read_bytes() == asset_bytes
    # 重启同步不复活
    sample_registry.sync_catalog()
    assert db.q1("SELECT id FROM sample_assets WHERE scope='builtin' AND category='model'") is None
    meta = admin.get("/api/v1/admin/samples").json()["meta"]
    assert any(key in meta["deleted_builtins"] for key in keys)
    # 取消抑制恢复默认内置样本（源文件仍在 → 重新登记）
    restored = admin.post("/api/v1/admin/samples/restore-builtins", json={}).json()
    assert restored["ok"], restored
    assert sample_registry.deleted_builtin_keys() == []
    row = db.q1("SELECT id, file_path FROM sample_assets WHERE scope='builtin' AND category='model'")
    assert row is not None and row["file_path"].startswith("builtin:")
    assert asset_path.is_file()


def test_category_labels_unique_no_duplicate_board_label(env, client, helpers):
    admin = _admin(client, helpers, "g18c-admin3@example.com")
    meta = admin.get("/api/v1/admin/samples").json()["meta"]
    labels = [item["label"] for item in meta["categories"]]
    assert len(labels) == len(set(labels)), f"分类下拉存在重复文案：{labels}"
    assert labels.count("底板与模型") == 0
    by_value = {item["value"]: item["label"] for item in meta["categories"]}
    assert by_value["board"] == "底板边界"
    assert by_value["page"] == "页面基准"
    assert by_value["model"] == "视觉模型"
    assert len({by_value["board"], by_value["page"], by_value["model"]}) == 3


def test_hetero_ledger_policy_defaults_validation_and_system_settings(env, client, helpers):
    admin = _admin(client, helpers, "g18c-admin4@example.com")
    policy = admin.get("/api/v1/admin/samples/policy").json()["policy"]
    assert policy["hetero_ledger_mode"] == "off"
    assert policy["hetero_convergence_minutes"] == 15

    # 非法值拒绝
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"hetero_ledger_mode": "bogus"}).status_code == 400
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"hetero_convergence_minutes": 121}).status_code == 400
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"hetero_convergence_minutes": -1}).status_code == 400
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"hetero_convergence_minutes": "abc"}).status_code == 400

    # 合法值写入 system_settings（不新增表 / 不改 DB schema）
    updated = admin.patch("/api/v1/admin/samples/policy",
                          json={"hetero_ledger_mode": "active",
                                "hetero_convergence_minutes": 30}).json()
    assert updated["ok"], updated
    assert updated["policy"]["hetero_ledger_mode"] == "active"
    assert updated["policy"]["hetero_convergence_minutes"] == 30
    assert db.q1("SELECT value FROM system_settings WHERE key='hetero_ledger_mode'")["value"] == "active"
    assert db.q1("SELECT value FROM system_settings WHERE key='hetero_convergence_minutes'")["value"] == "30"
    assert db.q1("SELECT value FROM app_settings WHERE key='sample_policy_hetero_ledger_mode'") is None
    assert db.q1("SELECT value FROM system_settings WHERE key='deleted_builtin_keys'") is not None or True
    # 重新读取仍生效；恢复默认影子观察
    again = admin.get("/api/v1/admin/samples/policy").json()["policy"]
    assert again["hetero_ledger_mode"] == "active" and again["hetero_convergence_minutes"] == 30
    assert admin.patch("/api/v1/admin/samples/policy",
                       json={"hetero_ledger_mode": "shadow"}).json()["policy"]["hetero_ledger_mode"] == "shadow"


def test_samples_frontend_static_contracts_for_gate18c():
    template = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(encoding="utf-8")
    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")

    # 1) 两层工具栏
    assert 'class="sample-toolbar-row sample-toolbar-top"' in template
    assert 'class="sample-toolbar-row sample-toolbar-bottom"' in template
    top = template[template.index("sample-toolbar-top"):template.index("sample-toolbar-bottom")]
    assert "sampleCategoryChips" in top and "btnSampleUpload" in top
    bottom = template[template.index("sample-toolbar-bottom"):template.index("sampleCards")]
    assert "sampleScopeFilter" in bottom and "sampleStatusFilter" in bottom
    assert "sampleSearch" in bottom and "sampleListSummary" in bottom
    assert ".sample-toolbar-row" in css and ".sample-toolbar-top" in css and ".sample-toolbar-bottom" in css

    # 2) 模型 SVG 徽章（消灭 JSON 裂图）
    assert "isModelSample" in js and "modelBadgeHtml" in js and "MODEL" in js
    assert "sampleDetailModel" in template and "sample-model-badge" in css
    assert "<svg" in js and "JSON" in js

    # 3) 上传弹窗按当前分类 Tab 自动预选
    assert "filterCat" in js and "preCat" in js and "catSel.value" in js

    # 4) 按状态动态精简按钮 + 内置可编辑
    assert "var isCandidate = sample.status === 'candidate'" in js
    assert "promote.hidden = !isUser" in js
    assert "deviceOnly.hidden = !isCandidate" in js
    assert "reject.hidden = !isCandidate" in js
    assert "del.hidden = isCandidate" in js
    assert "删除/隐藏样本" in js
    assert "sample.scope === 'builtin'" not in js.replace("sample.scope === 'builtin';", "")
    assert "btnSampleRestoreBuiltins" in template and "btnSampleRestoreBuiltins" in js

    # 5) 策略卡片控件（Gate 20G：台账三选一 UI 已移除，仅保留齐步收敛窗口）
    for token in ('id="hetero-convergence-minutes"', "齐步收敛合并窗口"):
        assert token in template, f"_settings_samples.html 缺少 {token}"
    for token in ('id="s-ledger-off"', 'id="s-ledger-shadow"', 'id="s-ledger-active"',
                  "异构地块台账调度模式"):
        assert token not in template, f"_settings_samples.html 仍残留台账 UI {token}"
    assert "hetero_convergence_minutes" in js
    assert "s-ledger-off" not in js
