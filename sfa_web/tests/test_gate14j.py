"""Gate 14J：设置页极简去噪（说明收进 ? 悬浮提示）+ 视觉模型多模型列表（1 主 + N 备）。

覆盖：
  1. 存量主/备配置无感迁移（首次读取自动迁入列表前 2 项，API Key enc:v1: 加密保留，含 .env 回退）；
  2. 多模型列表校验：主模型互斥、留空/掩码回传保留原密钥、超限与非法 URL 拒绝；
  3. 1 主 + 2 备顺序兜底：主挂 → 备 1 挂 → 备 2 成功；全挂报错；空结果触发切换；状态灯元数据回写；
  4. farm_core 视觉客户端多备用链顺序兜底（不触碰种植/识别逻辑）；
  5. POST /api/v1/admin/vision/models 代理拉取模型列表（异常降级、密钥不出后端、匿名 401）；
  6. /api/v1/admin/settings/vlm/test 按条目 id 测试并写回状态灯；草稿探测不落状态；
  7. 设置页折叠头无长摘要、无字段下方灰色副文案、? Tooltip 存在且可键盘聚焦。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sfa_web import cloud_vlm, config, db, nicknames, security, system_settings

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _client_as(app, email: str) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


def _insert_user(email: str, *, role: str = "user") -> int:
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}
    nick = nicknames.ADMIN_NICKNAME if role == "admin" else nicknames.pick_nickname(email, taken)
    stamp = db.now()
    version = config.get().disclaimer_version
    return int(db.ex(
        "INSERT INTO users(email, role, status, nickname, disclaimer_version, disclaimer_at,"
        " disclaimer_accepted_at, active_channel, allowed_channel, created_at)"
        " VALUES (?, ?, 'active', ?, ?, ?, ?, '', 'any', ?)",
        (email, role, nick, version, stamp, stamp, stamp)))


def _model(mid: str, base: str, model: str, key: str = "sk-test", *, primary: bool = False,
           enabled: bool = True) -> dict:
    return {
        "id": mid, "name": model, "provider": "openai", "base_url": base, "model": model,
        "api_key": key, "timeout": 15, "enabled": enabled, "is_primary": primary,
        "last_status": "untested", "last_latency_ms": 0, "last_error": "", "last_tested_at": 0,
    }


def _save_models(models: list[dict]) -> dict:
    return system_settings.update({"vision_models_json": json.dumps(models, ensure_ascii=False)})


# ================================================================ 1) 存量迁移与加密保留
def test_legacy_primary_and_fallback_migrate_losslessly(env, monkeypatch):
    monkeypatch.delenv("SFA_VLM_BASE_URL", raising=False)
    monkeypatch.delenv("SFA_VLM_API_KEY", raising=False)
    monkeypatch.delenv("SFA_VLM_MODEL", raising=False)
    # 存量配置：智谱主模型 + OpenAI 兼容备用模型（Gate 14H 的两个字段组）
    system_settings.update({
        "vlm_enabled": True,
        "vlm_provider": "zhipu",
        "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "vlm_model": "glm-4v-flash",
        "vlm_api_key": "sk-primary-legacy-key-1234",
        "vlm_timeout": 25,
        "vision_fallback_enabled": True,
        "vision_fallback_provider": "openai",
        "vision_fallback_base_url": "https://api.openai.com/v1",
        "vision_fallback_model": "gpt-4o-mini",
        "vision_fallback_api_key": "sk-fallback-legacy-key-5678",
        "vision_fallback_timeout": 40,
    })
    assert not db.q1("SELECT 1 FROM system_settings WHERE key = 'vision_models_json'")

    models = system_settings.vision_models()
    assert len(models) == 2
    primary, backup = models
    assert primary["id"] == "m-primary" and primary["is_primary"] is True
    assert primary["enabled"] is True
    assert primary["base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert primary["model"] == "glm-4v-flash"
    assert primary["api_key"] == "sk-primary-legacy-key-1234"
    assert primary["timeout"] == 25
    assert backup["id"] == "m-fallback" and backup["is_primary"] is False
    assert backup["enabled"] is True
    assert backup["model"] == "gpt-4o-mini"
    assert backup["api_key"] == "sk-fallback-legacy-key-5678"
    assert backup["timeout"] == 40

    # 首次读取已写回列表：API Key 逐条 enc:v1: 加密，明文不落盘
    row = db.q1("SELECT value FROM system_settings WHERE key = 'vision_models_json'")
    assert row is not None
    blob = json.loads(str(row["value"]))
    assert blob["source"] == "legacy" and len(blob["models"]) == 2
    for item in blob["models"]:
        assert item["api_key"].startswith("enc:v1:")
    assert "sk-primary-legacy-key-1234" not in str(row["value"])
    assert "sk-fallback-legacy-key-5678" not in str(row["value"])

    # 对外视图只返回掩码；public_safe 不透出原始 JSON
    public = system_settings.vision_models_public()
    assert [m["id"] for m in public] == ["m-primary", "m-fallback"]
    assert public[0]["has_api_key"] is True and public[0]["api_key_masked"] == "sk-****1234"
    assert "sk-primary-legacy-key-1234" not in json.dumps(public, ensure_ascii=False)
    safe = system_settings.public_safe()
    assert "vision_models_json" not in safe
    assert len(safe["vision_models"]) == 2
    assert "sk-primary-legacy-key-1234" not in json.dumps(safe, ensure_ascii=False)
    assert safe["vlm_ready"] is True
    assert safe["vision_fallback_ready"] is True

    # 存量字段热更新：旧字段变化会立即反映到列表（source=legacy 派生）
    system_settings.update({"vlm_model": "glm-4v-plus", "vision_fallback_enabled": False})
    refreshed = system_settings.vision_models()
    assert refreshed[0]["model"] == "glm-4v-plus"
    assert refreshed[1]["enabled"] is False
    assert system_settings.cloud_model_endpoint().get("fallback") is None


def test_legacy_env_fallback_still_supported(env, monkeypatch):
    monkeypatch.setenv("SFA_VLM_BASE_URL", "https://env.example.com/v1")
    monkeypatch.setenv("SFA_VLM_API_KEY", "sk-env-key-0001")
    monkeypatch.setenv("SFA_VLM_MODEL", "env-vision")
    endpoint = system_settings.cloud_model_endpoint()
    assert endpoint is not None
    assert endpoint["base_url"] == "https://env.example.com/v1"
    assert endpoint["model"] == "env-vision"
    assert endpoint["api_key"] == "sk-env-key-0001"
    assert "fallback" not in endpoint


# ================================================================ 2) 多模型列表校验
def test_vision_models_validation_primary_mutex_and_key_keep(env):
    # 主模型互斥：两条都标 is_primary → 只保留第一条
    system_settings.update({"vision_models_json": json.dumps([
        _model("mA", "https://a.example/v1", "a-model", "sk-key-a-1111", primary=True),
        _model("mB", "https://b.example/v1", "b-model", "sk-key-b-2222", primary=True),
        _model("mC", "https://c.example/v1", "c-model", "sk-key-c-3333"),
    ])})
    models = system_settings.vision_models()
    assert [m["id"] for m in models] == ["mA", "mB", "mC"]
    assert [m["is_primary"] for m in models] == [True, False, False]

    # 无人标记主模型 → 第一条自动成为主模型
    system_settings.update({"vision_models_json": json.dumps([
        _model("mX", "https://x.example/v1", "x-model", "sk-key-x-4444"),
        _model("mY", "https://y.example/v1", "y-model", "sk-key-y-5555"),
    ])})
    assert system_settings.vision_models()[0]["is_primary"] is True

    # 留空 / 掩码回传保留原密钥；新密钥加密落盘
    public = system_settings.vision_models_public()
    payload = []
    for item in public:
        payload.append({
            "id": item["id"], "name": item["name"], "provider": item["provider"],
            "base_url": item["base_url"], "model": item["model"], "timeout": item["timeout"],
            "enabled": item["enabled"], "is_primary": item["is_primary"],
            "api_key": item["api_key_masked"] if item["id"] == "mX" else "",
        })
    payload[0]["model"] = "x-model-v2"
    system_settings.update({"vision_models_json": json.dumps(payload)})
    kept = system_settings.vision_models()
    assert kept[0]["model"] == "x-model-v2"
    assert kept[0]["api_key"] == "sk-key-x-4444"
    assert kept[1]["api_key"] == "sk-key-y-5555"
    raw = str(db.q1("SELECT value FROM system_settings WHERE key = 'vision_models_json'")["value"])
    assert "enc:v1:" in raw and "sk-key-x-4444" not in raw

    # 非法输入拒绝
    with pytest.raises(ValueError):
        system_settings.update({"vision_models_json": "{not-json"})
    with pytest.raises(ValueError):
        system_settings.update({"vision_models_json": json.dumps([
            _model("bad", "ftp://bad.example", "m", "sk-1")])})
    with pytest.raises(ValueError):
        system_settings.update({"vision_models_json": json.dumps(
            [_model(f"m{i}", "https://x.example/v1", "same", "sk-1") for i in range(21)])})


def test_multi_saved_primary_overrides_legacy_readers(env):
    system_settings.update({"vlm_enabled": True})
    system_settings.update({"vision_models_json": json.dumps([
        _model("p1", "https://p1.example/v4", "p1-model", "sk-p1-key-0001", primary=True),
        _model("b1", "https://b1.example/v1", "b1-model", "sk-b1-key-0001"),
        _model("b2", "https://b2.example/v1", "b2-model", "sk-b2-key-0001"),
    ])})
    endpoint = system_settings.cloud_model_endpoint()
    assert endpoint["base_url"] == "https://p1.example/v4"
    assert endpoint["model"] == "p1-model"
    assert endpoint["fallback"]["model"] == "b1-model"
    assert [f["model"] for f in endpoint["fallbacks"]] == ["b1-model", "b2-model"]
    safe = system_settings.public_safe()
    assert safe["vlm_model"] == "p1-model"
    assert safe["vlm_api_key_masked"] == "sk-****0001"
    assert safe["vision_models_ready"] is True
    assert len(safe["vision_models"]) == 3


# ================================================================ 3) 1 主 + 2 备顺序兜底
def test_complete_fails_over_in_order_primary_then_backup1_then_backup2(env, monkeypatch):
    system_settings.update({"vlm_enabled": True})
    system_settings.update({"vision_models_json": json.dumps([
        _model("p1", "https://p1.example/v4", "p1-model", "sk-p1-key-0001", primary=True),
        _model("b1", "https://b1.example/v1", "b1-model", "sk-b1-key-0001"),
        _model("b2", "https://b2.example/v1", "b2-model", "sk-b2-key-0001"),
        _model("off", "https://off.example/v1", "off-model", "sk-off-key-0001", enabled=False),
    ])})
    endpoint = system_settings.cloud_model_endpoint()
    calls: list[str] = []

    def fake_completion(ep, body, *, timeout=None):
        calls.append(ep["model"])
        if ep["model"] == "p1-model":
            raise cloud_vlm.CloudVlmError("HTTP 500 upstream error")
        if ep["model"] == "b1-model":
            raise cloud_vlm.CloudVlmError("HTTP 429 rate limited")
        return {"choices": [{"message": {"content": "ok"}}], "model": ep["model"]}

    monkeypatch.setattr(cloud_vlm, "chat_completion", fake_completion)
    logs: list[str] = []
    data = cloud_vlm.complete(endpoint, {"messages": []}, log=logs.append)
    assert calls == ["p1-model", "b1-model", "b2-model"]
    assert data["_fallback_used"] is True and data["model"] == "b2-model"
    assert len(logs) == 2
    assert "主视觉模型调用失败" in logs[0] and "已切换备用模型兜底：b1-model" in logs[0]
    assert "备用模型（b1-model）调用失败" in logs[1] and "已切换下一个备用模型兜底：b2-model" in logs[1]

    # 状态灯元数据回写：主/备 1 失败、备 2 成功；未启用模型不被触碰
    after = {m["id"]: m for m in system_settings.vision_models()}
    assert after["p1"]["last_status"] == "error" and "HTTP 500" in after["p1"]["last_error"]
    assert after["b1"]["last_status"] == "error"
    assert after["b2"]["last_status"] == "ok" and after["b2"]["last_latency_ms"] >= 0
    assert after["off"]["last_status"] == "untested"

    # 主模型成功时不触碰任何备用模型
    calls.clear()

    def ok_primary(ep, body, *, timeout=None):
        calls.append(ep["model"])
        return {"choices": [{"message": {"content": "ok"}}], "model": ep["model"]}

    monkeypatch.setattr(cloud_vlm, "chat_completion", ok_primary)
    logs.clear()
    first = cloud_vlm.complete(endpoint, {"messages": []}, log=logs.append)
    assert calls == ["p1-model"]
    assert "_fallback_used" not in first
    assert logs == []


def test_complete_all_fail_and_empty_result_validation(env, monkeypatch):
    system_settings.update({"vlm_enabled": True})
    system_settings.update({"vision_models_json": json.dumps([
        _model("p1", "https://p1.example/v4", "p1-model", "sk-p1-key-0001", primary=True),
        _model("b1", "https://b1.example/v1", "b1-model", "sk-b1-key-0001"),
    ])})
    endpoint = system_settings.cloud_model_endpoint()

    def all_fail(ep, body, *, timeout=None):
        raise cloud_vlm.CloudVlmError("网络请求失败：TimeoutError")

    monkeypatch.setattr(cloud_vlm, "chat_completion", all_fail)
    with pytest.raises(cloud_vlm.CloudVlmError) as err:
        cloud_vlm.complete(endpoint, {"messages": []})
    assert "主备模型均失败" in str(err.value)

    # 主模型返回空结果（validate 不通过）→ 自动切换备用
    calls: list[str] = []

    def empty_then_ok(ep, body, *, timeout=None):
        calls.append(ep["model"])
        if ep["model"] == "p1-model":
            return {"choices": []}
        return {"choices": [{"message": {"content": "solid"}}], "model": ep["model"]}

    def validate(resp: object) -> bool:
        if not isinstance(resp, dict):
            return False
        choices = resp.get("choices")
        return isinstance(choices, list) and bool(choices)

    monkeypatch.setattr(cloud_vlm, "chat_completion", empty_then_ok)
    data = cloud_vlm.complete(endpoint, {"messages": []}, validate=validate)
    assert calls == ["p1-model", "b1-model"]
    assert data["_fallback_used"] is True


def test_farm_core_vision_client_fails_over_across_multiple_backups(monkeypatch):
    from sfa_web import farm_core
    from sfa_web.farm_core import seedbar_calibration

    calls: list[str] = []

    def fake_completion(base_url, api_key, model, data_url, prompt, subject, timeout):
        calls.append(model)
        if model == "p-model":
            raise ValueError("HTTP 503 unavailable")
        if model == "b1-model":
            raise ValueError("timed out")
        return '{"box":[100,100,900,900]}'

    monkeypatch.setattr(seedbar_calibration, "_cloud_completion", fake_completion)
    logs: list[str] = []
    image = Image.new("RGB", (64, 64), (20, 20, 20))
    box = seedbar_calibration.propose_box(
        image, "seed_tray", "find tray",
        base_url="https://p.example/v4", api_key="sk-p", model="p-model", timeout=10,
        fallbacks=[
            {"base_url": "https://b1.example/v1", "api_key": "sk-b1", "model": "b1-model",
             "timeout": 11},
            {"base_url": "https://b2.example/v1", "api_key": "sk-b2", "model": "b2-model",
             "timeout": 12},
        ],
        log=logs.append)
    assert calls == ["p-model", "b1-model", "b2-model"]
    assert box == (6, 6, 58, 58)
    assert len(logs) == 2 and "已切换备用模型兜底：b1-model" in logs[0]
    assert "已切换下一个备用模型兜底：b2-model" in logs[1]
    # 仅 1 主 1 备（旧 fallback 入参）依旧兼容
    calls.clear()
    box2 = seedbar_calibration.propose_box(
        image, "seed_tray", "find tray",
        base_url="https://p.example/v4", api_key="sk-p", model="p-model", timeout=10,
        fallback={"base_url": "https://b2.example/v1", "api_key": "sk-b2", "model": "b2-model",
                  "timeout": 12},
        log=logs.append)
    assert calls == ["p-model", "b2-model"] and box2 is not None
    # 种植核心模块仍可正常导入（本轮仅适配视觉调用层兜底）
    from sfa_web.farm_core import farm as farm_module

    assert farm_module is not None and farm_core is not None


# ================================================================ 4) 代理拉取模型列表
def test_admin_vision_models_proxy_and_degrade(client, env, monkeypatch):
    _insert_user("g14j-admin@example.com", role="admin")
    admin = _client_as(client.app, "g14j-admin@example.com")
    anon = TestClient(client.app)
    assert anon.post("/api/v1/admin/vision/models", json={}).status_code in (401, 403)

    captured: list[tuple[str, str]] = []

    def fake_list(base_url, api_key, *, timeout=12.0):
        captured.append((base_url, api_key))
        return ["glm-4v-flash", "glm-4v-plus", "glm-4-air"]

    monkeypatch.setattr(cloud_vlm, "list_models", fake_list)
    ok_resp = admin.post("/api/v1/admin/vision/models", json={
        "base_url": "https://open.bigmodel.cn/api/paas/v4/", "api_key": "sk-live-secret-9999"})
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["ok"] is True
    assert body["models"] == ["glm-4v-flash", "glm-4v-plus", "glm-4-air"]
    assert body["total"] == 3
    assert captured[0] == ("https://open.bigmodel.cn/api/paas/v4", "sk-live-secret-9999")
    # 密钥绝不出现在响应中
    assert "sk-live-secret-9999" not in ok_resp.text

    # 上游异常降级：返回 400 且给出可读原因 + 空 models
    def boom(base_url, api_key, *, timeout=12.0):
        raise cloud_vlm.CloudVlmError("HTTP 401 invalid api key")

    monkeypatch.setattr(cloud_vlm, "list_models", boom)
    bad = admin.post("/api/v1/admin/vision/models", json={
        "base_url": "https://open.bigmodel.cn/api/paas/v4", "api_key": "sk-bad"})
    assert bad.status_code == 400
    payload = bad.json()
    assert payload["ok"] is False and payload["models"] == []
    assert "拉取模型列表失败" in payload["msg"] and "HTTP 401" in payload["msg"]

    # 参数校验：非法 Base URL / 缺 Key
    assert admin.post("/api/v1/admin/vision/models", json={
        "base_url": "ftp://x", "api_key": "sk-1"}).status_code == 400
    assert admin.post("/api/v1/admin/vision/models", json={
        "base_url": "https://x.example/v1"}).status_code == 400

    # 已保存模型：Key 留空时用服务端已存密钥拉取
    _save_models([_model("mSaved", "https://saved.example/v1", "saved-model",
                         "sk-saved-key-8888", primary=True)])
    monkeypatch.setattr(cloud_vlm, "list_models", fake_list)
    saved = admin.post("/api/v1/admin/vision/models", json={
        "base_url": "https://saved.example/v1", "id": "mSaved"})
    assert saved.status_code == 200 and captured[-1][1] == "sk-saved-key-8888"


def test_admin_vision_test_by_id_updates_status_and_draft(client, env, monkeypatch):
    _insert_user("g14j-admin2@example.com", role="admin")
    admin = _client_as(client.app, "g14j-admin2@example.com")
    _save_models([
        _model("m1", "https://p1.example/v4", "p1-model", "sk-key-1111", primary=True),
        _model("m2", "https://b1.example/v1", "b1-model", "sk-key-2222"),
    ])

    def fake_test(endpoint, *, timeout=None):
        if endpoint["model"] == "b1-model":
            return {"ok": False, "connected": False, "latency_ms": 820,
                    "model": endpoint["model"], "msg": "HTTP 401 invalid key"}
        return {"ok": True, "connected": True, "latency_ms": 496,
                "model": endpoint["model"], "msg": "连接成功"}

    monkeypatch.setattr(cloud_vlm, "test_connection", fake_test)

    good = admin.post("/api/v1/admin/settings/vlm/test", json={"id": "m1"})
    assert good.status_code == 200
    g = good.json()
    assert g["ok"] is True and g["id"] == "m1" and g["latency_ms"] == 496
    assert g["status"] == "ok"

    bad = admin.post("/api/v1/admin/settings/vlm/test", json={"id": "m2"})
    assert bad.status_code == 200
    b = bad.json()
    assert b["ok"] is False and b["status"] == "error"

    settings = admin.get("/api/v1/admin/settings").json()["settings"]
    rows = {m["id"]: m for m in settings["vision_models"]}
    assert rows["m1"]["last_status"] == "ok" and rows["m1"]["last_latency_ms"] == 496
    assert rows["m1"]["last_tested_at"] > 0
    assert rows["m2"]["last_status"] == "error" and "HTTP 401" in rows["m2"]["last_error"]

    # 草稿探测（未保存的新模型）不写入任何状态
    draft = admin.post("/api/v1/admin/settings/vlm/test", json={
        "base_url": "https://draft.example/v1", "model": "draft-model", "api_key": "sk-draft"})
    assert draft.status_code == 200 and draft.json()["target"] == "draft"
    assert draft.json()["ok"] is True
    # 已存模型缺失 api_key 时用服务端密钥探测（不因 placeholder 为空而失败）
    reuse = admin.post("/api/v1/admin/settings/vlm/test", json={
        "id": "m1", "base_url": "https://p1.example/v4", "model": "p1-model"})
    assert reuse.status_code == 200 and reuse.json()["ok"] is True
    # 不存在的 id → 404
    missing = admin.post("/api/v1/admin/settings/vlm/test", json={"id": "nope"})
    assert missing.status_code == 404
    # 旧的 target 口径保持兼容
    legacy = admin.post("/api/v1/admin/settings/vlm/test", json={"target": "fallback"})
    assert legacy.status_code == 200 and legacy.json()["target"] == "fallback"


# ================================================================ 5) 设置页极简去噪
def test_settings_drawers_have_no_verbose_summary_or_inline_descriptions(client, env):
    _insert_user("g14j-ui@example.com", role="admin")
    admin = _client_as(client.app, "g14j-ui@example.com")
    html = admin.get("/app/settings").text
    js = _text(STATIC / "settings.js")
    drawer_area = html[:html.index('id="panelInvites"')]

    # 折叠头：不再有长串灰色摘要；展开区不再有字段下方灰色副文案
    for gone in ('class="drawer-summary"', 'settings-card-desc', 'setting-row-desc'):
        assert gone not in drawer_area, f"设置页仍存在冗长说明元素 {gone}"
    # 折叠头仅保留标题 + 徽章 + 编辑/收起按钮（抽样核对视觉模型抽屉）
    block = html[html.index('id="vlmBlock"'):html.index('id="smtpBlock"')]
    head = block[block.index('drawer-head'):block.index('</div>', block.index('drawer-head'))]
    assert '<h3>视觉模型 API' in head and 'id="vlmReadyBadge"' in head
    assert 'data-drawer-btn="vlm"' in head and '编辑' in head
    assert head.count('drawer-summary') == 0

    # ? 圆形问号悬浮提示存在且可键盘聚焦（tabindex="0" + data-tip）
    assert drawer_area.count('class="q" data-tip=') >= 40
    assert 'tabindex="0" role="button" aria-label="说明">?</span>' in drawer_area
    assert '<h3>视觉模型 API<span class="q" data-tip=' in html
    assert '<h3>聊天安全与内容审核<span class="q" data-tip=' in html

    # API Key 是否已配置通过 placeholder 表达（不再额外输出灰色提示行）
    assert "已配置（" in js and "留空保持不变）" in js
    for hint_id in ("vlmKeyHint", "vlmFbKeyHint", "smtpPassHint", "agcSecretHint",
                    "cfPasswordHint", "cfUserAgentHint", "s3SecretHint", "chatNsfwKeyHint"):
        assert hint_id not in drawer_area, f"设置页仍残留旧提示行 {hint_id}"
        assert hint_id not in js, f"settings.js 仍引用旧提示行 {hint_id}"

    # 视觉模型多模型列表 + 弹窗（预设 / 拉取模型 / 状态灯 / 主模型开关都在前端脚本）
    for token in ('id="vlmModelList"', 'id="btn-vlm-add"', 'id="vlmModelModal"',
                  'id="vlmModelOptions"', 'id="btn-fetch-vlm-models"', 'id="vlmListEmpty"'):
        assert token in html, f"设置页缺少多模型控件 {token}"
    for token in ("renderVlmList", "vlm-status", "vlm-tag", "data-vlm-primary",
                  "data-vlm-enabled", "data-vlm-action", "vision_models_json",
                  "/api/v1/admin/vision/models", "fetchVlmModels"):
        assert token in js, f"settings.js 缺少多模型逻辑 {token}"
    css = _text(STATIC / "app.css")
    for token in (".vlm-row", ".vlm-status", ".vlm-list", ".vlm-toolbar", ".toggle.toggle-mini",
                  ".drawer-head h3 .q"):
        assert token in css, f"app.css 缺少 14J 样式 {token}"


def test_settings_js_hides_legacy_single_model_bindings():
    js = _text(STATIC / "settings.js")
    # 旧的主/备两套大表单绑定已移除
    for gone in ("a-vlm-fb-enabled", "paintFbPreset", "a-vlm-fb-base", "testVlm('fallback')",
                 "testVlm('primary')", "vlmSummary", "smtpSummary"):
        assert gone not in js, f"settings.js 仍残留旧视觉模型绑定 {gone}"
    # 主模型互斥：打开任意一条自动关闭原主模型
    assert "next.forEach(function (m) { m.is_primary = (m.id === pid); });" in js
