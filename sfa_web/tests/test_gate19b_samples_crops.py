"""Gate 19B：样本字典驱动全站循环作物与成熟时间 + 删样本同步删文件防复活 + 隐藏滚动条。

覆盖：
  1. 上传/编辑 crop_seed 样本保存 params_json.minutes（缺失/非法补 60，越界夹紧 1~1440），
     列表与详情接口正确返回，列表卡片参数摘要展示「成熟 X 分钟」；
  2. 管理员上传新全局 crop_seed（如 芋泥毛绒绒，minutes=240）后 /api/v1/farm/schema 与
     all_crop_choices() 立刻包含该作物与 minutes=240，且不再包含「自定义作物」；
     同级重名 global 覆盖 builtin；
  3. 删除存量目录扫描导入的用户私有样本时，磁盘源文件同步物理删除，再次 sync_catalog() 不复活；
     尝试删除 builtin 样本被拒绝且包内 assets 文件毫发无损；data_dir 之外 / builtin: 路径不被误删；
  4. 样本字典列表滚动容器隐藏原生滚动条；上传/详情弹窗含「成熟时间（分钟）」输入框。
"""
from __future__ import annotations

import base64
import io
from pathlib import Path

from PIL import Image
from sfa_web import db, farm_config
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]


def _png_b64(size=(80, 90), color=(210, 130, 60, 255)) -> str:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _admin(client, helpers, email="g19b-admin@example.com"):
    helpers.register(client, email)
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", (email,))
    helpers.login_as(client, email)
    return email


def _device_token(client, helpers, email="g19b-crop@example.com") -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


# ================================================================ 1) crop_seed 的 minutes 参数
def test_upload_and_patch_crop_seed_persists_minutes(env, client, helpers):
    _admin(client, helpers)
    created = client.post("/api/v1/admin/samples", json={
        "category": "crop_seed", "name": "芋泥毛绒绒", "scope": "global",
        "image_base64": _png_b64(), "source": "manual", "params": {"minutes": 240},
    }).json()
    assert created["ok"] is True, created
    sample = created["sample"]
    assert sample["params"]["minutes"] == 240
    row = db.q1("SELECT params_json FROM sample_assets WHERE id = ?", (sample["id"],))
    assert '"minutes": 240' in row["params_json"]

    # 列表与详情均返回 minutes
    listed = client.get("/api/v1/admin/samples", params={"category": "crop_seed"}).json()
    hit = next(item for item in listed["samples"] if item["name"] == "芋泥毛绒绒")
    assert hit["params"]["minutes"] == 240
    detail = client.get(f"/api/v1/admin/samples/{sample['id']}").json()["sample"]
    assert detail["params"]["minutes"] == 240

    # 编辑成熟时间
    patched = client.patch(f"/api/v1/admin/samples/{sample['id']}",
                           json={"params": {"minutes": 180}}).json()
    assert patched["ok"] is True
    assert patched["sample"]["params"]["minutes"] == 180

    # 缺省 / 非法 → 默认 60；越界 → 夹紧 1~1440
    default = sample_registry.create_or_replace_sample(
        category="crop_seed", name="默认分钟花", image_base64=_png_b64((60, 70)),
        scope="global", source="manual")
    assert default["params"]["minutes"] == 60
    invalid = sample_registry.create_or_replace_sample(
        category="crop_seed", name="非法分钟花", image_base64=_png_b64((61, 71)),
        scope="global", source="manual", params={"minutes": "abc"})
    assert invalid["params"]["minutes"] == 60
    zero = sample_registry.create_or_replace_sample(
        category="crop_seed", name="零分钟花", image_base64=_png_b64((62, 72)),
        scope="global", source="manual", params={"minutes": 0})
    assert zero["params"]["minutes"] == 60
    huge = sample_registry.create_or_replace_sample(
        category="crop_seed", name="超界花", image_base64=_png_b64((63, 73)),
        scope="global", source="manual", params={"minutes": 9999})
    assert huge["params"]["minutes"] == 1440


def test_sync_catalog_preserves_custom_builtin_minutes(env):
    sample_registry.sync_catalog()
    row = db.q1("SELECT id, params_json FROM sample_assets WHERE scope = 'builtin'"
                " AND category = 'crop_seed' AND name = '紫色听海铃'")
    assert row is not None
    sample_registry.update_sample(int(row["id"]), {"params": {"minutes": 77}})
    # 重启同步（内置目录自带标准分钟 60）不得覆盖管理员自定义值
    sample_registry.sync_catalog()
    again = db.q1("SELECT params_json FROM sample_assets WHERE id = ?", (int(row["id"]),))
    assert '"minutes": 77' in again["params_json"]
    # 其余内置预设已写入标准成熟时间
    assert '"minutes": 1' in db.q1(
        "SELECT params_json FROM sample_assets WHERE scope='builtin' AND name='黄色向日葵'"
    )["params_json"]


# ================================================================ 2) 样本字典 = 循环作物唯一数据源
def test_schema_and_all_crop_choices_follow_sample_dictionary(env, client, helpers):
    token = _device_token(client, helpers)
    sample_registry.sync_catalog()
    record = sample_registry.create_or_replace_sample(
        category="crop_seed", name="芋泥毛绒绒", image_base64=_png_b64(),
        scope="global", status="active", source="manual", params={"minutes": 240})
    # 同名 global 覆盖 builtin（紫色听海铃 被覆盖为 99 分钟）
    override = sample_registry.create_or_replace_sample(
        category="crop_seed", name="紫色听海铃", image_base64=_png_b64((81, 91)),
        scope="global", status="active", source="manual", params={"minutes": 99})
    # 未生效 / 用户私有 / 非种子样本不得进入列表
    sample_registry.create_or_replace_sample(
        category="crop_seed", name="待审花", image_base64=_png_b64((82, 92)),
        scope="global", status="candidate", source="ocr")
    sample_registry.create_or_replace_sample(
        category="crop_seed", name="私有花", image_base64=_png_b64((83, 93)),
        scope="user", owner_user_id=1, status="active", source="manual")
    sample_registry.create_or_replace_sample(
        category="crop_stage", name="芋泥毛绒绒", image_base64=_png_b64((84, 94)),
        scope="global", status="active", source="manual")

    choices = farm_config.all_crop_choices()
    names = [item["name"] for item in choices]
    assert "芋泥毛绒绒" in names and "待审花" not in names and "私有花" not in names
    assert "自定义作物" not in names and len(names) == len(set(names))
    # 排序：minutes 升序 + 名称
    assert [item["minutes"] for item in choices] == sorted(item["minutes"] for item in choices)
    extra = next(item for item in choices if item["name"] == "芋泥毛绒绒")
    assert extra["minutes"] == 240 and extra["source"] == "global"
    assert extra["sample_id"] == record["id"] and extra.get("extra") is True
    overridden = next(item for item in choices if item["name"] == "紫色听海铃")
    assert overridden["minutes"] == 99 and overridden["sample_id"] == override["id"]
    assert len([item for item in choices if item["name"] == "紫色听海铃"]) == 1

    schema_resp = client.get("/api/v1/farm/schema")
    assert schema_resp.status_code == 200
    assert schema_resp.headers.get("cache-control") == "no-store"
    schema = schema_resp.json()
    assert "custom" not in schema
    assert [item["name"] for item in schema["crops"]] == names

    cfg_resp = client.get("/api/v1/config/farm",
                          headers={"Authorization": f"Bearer {token}"})
    assert cfg_resp.headers.get("cache-control") == "no-store"
    body = cfg_resp.json()
    assert "芋泥毛绒绒" in [item["name"] for item in body["crops"]]
    assert body["crop_minutes"]["芋泥毛绒绒"] == 240
    assert "自定义作物" not in [item["name"] for item in body["crops"]]


def test_normalize_migrates_legacy_custom_crop_without_error(env):
    legacy = farm_config.normalize({"crop": "自定义作物", "custom_name": "芋泥毛绒绒",
                                    "minutes": 0})
    assert legacy["crop"] == "芋泥毛绒绒" and legacy["custom_name"] == ""
    assert legacy["minutes"] == 60
    # 预设作物 + 残留 custom_name → 仍以 crop 为准
    preset = farm_config.normalize({"crop": "紫色听海铃", "custom_name": "芋泥毛绒绒"})
    assert preset["crop"] == "紫色听海铃" and preset["custom_name"] == ""
    assert preset["minutes"] == 60
    # 任意新增全局作物名（样本字典未来扩展）无需改代码即可保存
    future = farm_config.normalize({"crop": "未来的新作物", "minutes": 30})
    assert future["crop"] == "未来的新作物" and future["minutes"] == 30
    # 空配置不报错
    assert farm_config.normalize(None)["crop"] == ""


# ================================================================ 3) 删除样本同步物理删除文件（防复活）
def test_delete_legacy_scanned_user_sample_removes_file_and_never_resurrects(env):
    named_dir = env / "users" / "1" / "farm_crop_templates" / "named"
    named_dir.mkdir(parents=True, exist_ok=True)
    legacy = named_dir / "crop-芋泥毛绒绒.png"
    legacy.write_bytes(base64.b64decode(_png_b64().split(",", 1)[1]))

    sample_registry.sync_catalog()
    row = db.q1("SELECT id, file_path, scope FROM sample_assets WHERE name = '芋泥毛绒绒'"
                " AND scope = 'user'")
    assert row is not None and row["scope"] == "user"
    assert legacy.is_file()

    deleted = sample_registry.delete_sample(int(row["id"]))
    assert deleted["name"] == "芋泥毛绒绒"
    assert not legacy.exists(), "删除样本必须同步物理删除磁盘源文件"
    assert db.q1("SELECT id FROM sample_assets WHERE id = ?", (int(row["id"]),)) is None

    # 再次同步 / 重启：旧文件已删，绝不会被重新导入（僵尸样本不复活）
    sample_registry.sync_catalog()
    assert db.q("SELECT id FROM sample_assets WHERE name = '芋泥毛绒绒' AND scope = 'user'") == []
    assert not legacy.exists()


def test_delete_managed_sample_file_and_builtin_protection(env):
    sample_registry.sync_catalog()
    # 1) 托管目录（samples/users/...）里的用户样本：文件随行删除
    record = sample_registry.create_or_replace_sample(
        category="crop_seed", name="托管样本花", image_base64=_png_b64(),
        scope="user", owner_user_id=1, status="active", source="manual")
    path = sample_registry.resolve_file_path(db.q1(
        "SELECT file_path FROM sample_assets WHERE id = ?", (record["id"],))["file_path"])
    assert path.is_file() and path.is_relative_to(env / "samples")
    sample_registry.delete_sample(int(record["id"]))
    assert not path.exists()

    # 2) Gate 18C：builtin 样本可隐藏/删除字典记录（记入抑制列表），包内 assets 文件毫发无损
    builtin = db.q1("SELECT id, file_path FROM sample_assets WHERE scope = 'builtin'"
                    " AND category = 'crop_seed' AND name = '紫色听海铃'")
    assert builtin is not None
    builtin_path = sample_registry.resolve_file_path(builtin["file_path"])
    assert builtin_path.is_file()
    deleted_builtin = sample_registry.delete_sample(int(builtin["id"]))
    assert deleted_builtin["name"] == "紫色听海铃"
    assert builtin_path.is_file(), "内置样本包内文件绝不能被删除"
    assert db.q1("SELECT id FROM sample_assets WHERE id = ?", (int(builtin["id"]),)) is None
    assert sample_registry.deleted_builtin_keys(), "删除内置记录必须记入抑制列表"
    # 再次同步不复活该内置记录
    sample_registry.sync_catalog()
    assert db.q("SELECT id FROM sample_assets WHERE scope='builtin'"
                " AND category='crop_seed' AND name='紫色听海铃'") == []
    assert builtin_path.is_file()
    # 恢复默认内置样本后重新出现
    sample_registry.restore_builtin_defaults()
    assert db.q1("SELECT id FROM sample_assets WHERE scope='builtin'"
                 " AND category='crop_seed' AND name='紫色听海铃'") is not None


def test_delete_never_touches_files_outside_data_dir_or_builtin_assets(env):
    sample_registry.sync_catalog()
    # 目录外文件：伪造一条 file_path 指向 data_dir 之外（路径穿越）的用户样本
    outside = env.parent / "outside-sample.png"
    outside.write_bytes(b"OUTSIDE")
    row = sample_registry.create_or_replace_sample(
        category="crop_seed", name="越界样本花", image_base64=_png_b64(),
        scope="user", owner_user_id=1, status="active", source="manual")
    db.ex("UPDATE sample_assets SET file_path = ? WHERE id = ?",
          ("data:../outside-sample.png", int(row["id"])))
    sample_registry.delete_sample(int(row["id"]))
    assert outside.is_file(), "data_dir 之外的文件严禁删除"

    # 包内 builtin 资源路径：非内置作用域的行也不得触碰 assets
    asset = sample_registry.assets_root() / "farm" / "white_chuxin.png"
    assert asset.is_file()
    row2 = sample_registry.create_or_replace_sample(
        category="crop_seed", name="冒牌内置花", image_base64=_png_b64((85, 95)),
        scope="user", owner_user_id=1, status="active", source="manual")
    db.ex("UPDATE sample_assets SET file_path = ? WHERE id = ?",
          ("builtin:assets/farm/white_chuxin.png", int(row2["id"])))
    sample_registry.delete_sample(int(row2["id"]))
    assert asset.is_file(), "内置 assets 目录文件严禁删除"


# ================================================================ 4) 前端：滚动条隐藏 + 成熟时间字段
def test_samples_ui_hides_scrollbar_and_exposes_minutes_field():
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")
    assert ".sample-cards {\n  scrollbar-width: none;" in css
    assert "-ms-overflow-style: none;" in css
    assert ".sample-cards::-webkit-scrollbar {\n  display: none;\n}" in css
    assert ".settings-field[hidden]" in css
    # 列表容器仍可滚动
    assert "overflow-y: auto;" in css

    tpl = (ROOT / "sfa_web" / "templates" / "_settings_samples.html").read_text(encoding="utf-8")
    for token in ('id="sampleDetailMinutesField"', 'id="sampleDetailMinutes"',
                  'id="sampleUploadMinutesField"', 'id="sampleUploadMinutes"',
                  "成熟时间（分钟）"):
        assert token in tpl, f"样本弹窗缺少成熟时间字段：{token}"

    js = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    for token in ("toggleMinutesFields", "readMinutes(", "params.minutes",
                  "成熟 ' + params.minutes + ' 分钟", "payload.params = merged"):
        assert token in js, f"samples.js 缺少成熟时间逻辑：{token}"

    farm_js = (ROOT / "sfa_web" / "static" / "farm.js").read_text(encoding="utf-8")
    # 不再渲染「自定义作物」option，且列表来自样本字典并联动 minutes
    assert "co.value = customLabel" not in farm_js
    assert "cache: 'no-store'" in farm_js
    assert "o.dataset.minutes = c.minutes;" in farm_js
    assert "sel.options[i].value === current" in farm_js
