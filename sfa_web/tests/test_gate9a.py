"""Gate 9A：Web 顶栏纯图标 + 体检 Bug 修复 + DB v7 设置中心 + 云端视觉 API。

覆盖：
  1. DB v7：user_version=7，新表 user_settings / system_settings / invite_codes，
     旧 invites 数据无损幂等迁入 invite_codes；
  2. 新设备体检：_Probe 继承 FarmRunner（含 navigation），4/4 只读通过；
     页面基准剔除废弃 douyin-comments；
  3. 用户设置：GET 默认值、PATCH 字段合并 + LWW revision、非法值 400、
     EventBus user_settings_updated 广播（含 client_id）、App 长轮询 settings_rev；
  4. 管理员系统设置：非管理员一律 403；密钥只写不读（掩码 + has_*）、
     留空不覆盖；预设 3 家；VLM 连通性测试与 SMTP 测试邮件（Mock）；
  5. 注册策略与邀请码：关闭注册拒绝、免邀请码注册、生成/列表/核销/撤销/过期/永久；
  6. 云端 VLM propose_box：正常解析、json_schema 降级容错提取、超时安全回退；
  7. runner：vlm_enabled 且配置完整时自动开启 local_seedbar_model；
  8. 顶栏 3 个纯图标按钮、/app/settings 页面与静态资源、手册同步。
"""
from __future__ import annotations

import io
import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError, URLError

import numpy as np
import pytest
from PIL import Image
from sfa_web import admin, cloud_vlm, db, events, system_settings, user_settings

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
    return invite


def _make_admin(email: str) -> None:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


# ================================================================ 1) DB v7 迁移
def test_db_v7_tables_and_legacy_invites_migration(env):
    assert db.SCHEMA_VERSION >= 14
    db.init()
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
    tables = {row["name"] for row in db.q("SELECT name FROM sqlite_master WHERE type='table'")}
    for name in ("user_settings", "system_settings", "invite_codes"):
        assert name in tables, f"缺少 v7 表 {name}"
    # 旧 invites 数据无损迁入 invite_codes，且重复执行幂等
    stamp = db.now()
    db.ex(
        "INSERT INTO invites(code, max_uses, used_count, expires_at, created_by, note,"
        " revoked_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("LEGACY-AAAA-BBBB", 3, 1, stamp + 3600, 7, "旧数据", 0, stamp),
    )
    db.init()
    db.init()
    migrated = db.q1("SELECT * FROM invite_codes WHERE code = ?", ("LEGACY-AAAA-BBBB",))
    assert migrated is not None
    assert migrated["max_uses"] == 3 and migrated["used_count"] == 1
    assert migrated["note"] == "旧数据"
    rows = db.q("SELECT * FROM invite_codes WHERE code = ?", ("LEGACY-AAAA-BBBB",))
    assert len(rows) == 1, "重复迁移不得产生重复记录"


def test_db_v7_upgrade_from_v6_preserves_legacy_invites(tmp_path, monkeypatch):
    """模拟 v6 旧库（仅有 invites 表）升级到 v7：数据不丢。"""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE invites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL UNIQUE,
            max_uses INTEGER NOT NULL DEFAULT 1,
            used_count INTEGER NOT NULL DEFAULT 0,
            expires_at INTEGER NOT NULL,
            created_by INTEGER,
            note TEXT NOT NULL DEFAULT '',
            revoked_at INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        INSERT INTO invites(code, max_uses, used_count, expires_at, note, created_at)
        VALUES ('OLD1-OLD2-OLD3', 2, 1, 0, 'v6 永久码', 100);
        PRAGMA user_version = 6;
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("SFA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SFA_DB", str(db_path))
    monkeypatch.setenv("SFA_SECRET_KEY", "test-secret-key")
    from sfa_web import config

    config.configure()
    db.init()
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
    row = db.q1("SELECT * FROM invite_codes WHERE code = 'OLD1-OLD2-OLD3'")
    assert row is not None and row["used_count"] == 1 and row["note"] == "v6 永久码"


# ================================================================ 2) 新设备体检 Bug
def test_preflight_probe_inherits_runner_and_has_navigation():
    from sfa_web.adapter import core
    from sfa_web.routes import recognition

    probe = recognition._make_preflight_probe()
    farm = core.load("farm")
    assert isinstance(probe, farm.FarmRunner)
    for attr in ("navigation", "garden_page", "record_decision", "vision", "phase",
                 "_decision_trace"):
        assert hasattr(probe, attr), f"_Probe 缺少 {attr}"


def test_preflight_four_steps_pass_with_readonly_probe(env, client, helpers, monkeypatch):
    from sfa_web.adapter import core
    from sfa_web.routes import recognition

    _register(client, helpers, "g9a-preflight@example.com", bind=True)
    preflight = core.load("device_preflight")
    probe = recognition._make_preflight_probe()
    vision = probe.vision
    # 只读替身：不触碰真实 hdc / 识别阈值，只验证 4/4 流程与 navigation 调用
    vision.use_preview_positions = lambda device: None
    vision.bgr = lambda image: np.zeros((1920, 852, 3), dtype=np.uint8)
    vision.clear_garden_frame = lambda image, frame, anchor_confirmed=False: True
    vision.detect_grid = lambda image, allow_uncertain=False, normalized_frame=None: (
        [(row, col) for row in range(4) for col in range(6)], [])
    calls: list[tuple[str, str]] = []

    def fake_navigation(frame, name):
        calls.append((name, "nav"))
        if name == "go_space":
            return 0.99, (120, 140)
        return 0.10, None

    probe.navigation = fake_navigation

    class FakeDevice:
        def connect(self, verify_screenshot=False):
            return "127.0.0.1:10990"

        def screenshot(self, label, raw=False, timeout_for=None):
            return Image.new("RGB", (720, 1280), (20, 30, 40))

        def foreground_bundles(self):
            return {core.load("farm").STAR_BUNDLE}

    logs: list[str] = []
    result = preflight.check_device_preflight(FakeDevice(), probe, logs.append)
    assert result["plots"] == 24
    assert [line.split("｜")[0] for line in logs] == [
        "设备体检 1/4", "设备体检 2/4", "设备体检 3/4", "设备体检 4/4"]
    assert ("go_space", "nav") in calls and ("return_garden", "nav") in calls

    # 通过路由跑一遍同样 4/4 通过
    monkeypatch.setattr(recognition, "_open_device", lambda uid, row: FakeDevice())
    monkeypatch.setattr(recognition, "_make_preflight_probe", lambda: probe)
    response = client.post("/api/v1/recognition/preflight")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True and payload["plots"] == 24
    assert any("4/4" in line for line in payload["logs"])


def test_pages_list_and_redetect_skip_deprecated_douyin(client, helpers, monkeypatch):
    from sfa_web.routes import recognition

    _register(client, helpers, "g9a-pages@example.com", bind=True)
    from sfa_web import db as _db

    _db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("g9a-pages@example.com",))
    items = client.get("/api/v1/recognition/pages").json()["items"]
    keys = {item["key"] for item in items}
    assert "douyin-comments" not in keys
    assert {"own-garden", "star-search", "friend-garden", "garden-orders"} <= keys
    assert frozenset({"douyin-comments"}) == recognition.DEPRECATED_PAGE_KEYS

    class FakeDevice:
        def screenshot(self, label):
            return Image.new("RGB", (852, 1920), (30, 40, 50))

        def close(self):
            pass

    monkeypatch.setattr(recognition, "_open_device", lambda uid, row: FakeDevice())
    body = client.post("/api/v1/recognition/pages/redetect").json()
    assert body["ok"] is True
    scored = {item["key"] for item in body["pages"]}
    assert "douyin-comments" not in scored and len(scored) == len(items)


# ================================================================ 3) 用户设置
def test_user_settings_defaults_and_patch_merge_lww(client, helpers):
    _register(client, helpers, "g9a-user@example.com")
    body = client.get("/api/v1/settings/user").json()
    assert body["ok"] is True
    assert body["revision"] == 0
    assert body["settings"] == user_settings.DEFAULTS

    first = client.patch("/api/v1/settings/user", json={
        "adb_host": "192.168.1.9", "adb_port": 43000, "client_id": "web-abc"}).json()
    assert first["ok"] is True and first["revision"] == 1
    assert first["settings"]["adb_host"] == "192.168.1.9"
    assert first["settings"]["adb_port"] == 43000
    assert first["settings"]["keep_alive_audio"] is True

    second = client.patch("/api/v1/settings/user", json={
        "keep_alive_location": True, "theme": "daylight", "client_id": "web-abc"}).json()
    assert second["revision"] == 2
    # 字段级合并：上一轮 adb_host / adb_port 保留
    assert second["settings"]["adb_host"] == "192.168.1.9"
    assert second["settings"]["adb_port"] == 43000
    assert second["settings"]["keep_alive_location"] is True
    assert second["settings"]["theme"] == "daylight"

    stored = db.q1("SELECT * FROM user_settings WHERE user_id = ?",
                   (helpers.user_id("g9a-user@example.com"),))
    assert stored["revision"] == 2 and stored["updated_by"] == "web"


def test_user_settings_validation_rejects_bad_values(client, helpers):
    _register(client, helpers, "g9a-bad@example.com")
    for payload in ({"adb_port": 80}, {"adb_port": "abc"}, {"theme": "neon"},
                    {"adb_host": "a b"}):
        response = client.patch("/api/v1/settings/user", json=payload)
        assert response.status_code == 400, f"{payload} 应被拒绝"
        assert response.json()["ok"] is False
    assert client.get("/api/v1/settings/user").json()["revision"] == 0


def test_user_settings_broadcast_event_and_app_poll(client, helpers, monkeypatch):
    _register(client, helpers, "g9a-event@example.com", bind=True)
    captured: list[tuple[int, dict]] = []
    real_publish = events.publish

    def spy(user_id, event):
        captured.append((user_id, event))
        return real_publish(user_id, event)

    monkeypatch.setattr(events, "publish", spy)
    body = client.patch("/api/v1/settings/user", json={
        "theme": "daylight", "client_id": "web-xyz"}).json()
    assert body["revision"] == 1
    assert captured, "PATCH 必须通过 EventBus 广播"
    uid, event = captured[-1]
    assert uid == helpers.user_id("g9a-event@example.com")
    assert event["type"] == "user_settings_updated"
    assert event["settings"]["theme"] == "daylight"
    assert event["revision"] == 1
    assert event["origin_client_id"] == "web-xyz"

    # 主题注入到页面首屏（服务端为准）
    page = client.get("/app/farm").text
    assert 'data-theme="daylight"' in page and 'data-theme-source="user"' in page

    # App 长轮询：带 settings_rev 落后时返回 settings_changed=True
    ticket = helpers.ticket("g9a-event@example.com")
    token = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]
    h = {"Authorization": f"Bearer {token}"}
    polled = client.get("/api/v1/events/poll?since_rev=0&settings_rev=0&timeout=1",
                        headers=h).json()
    assert polled["ok"] is True and polled["settings_changed"] is True
    assert polled["settings"]["theme"] == "daylight"
    assert polled["settings_revision"] == 1
    # 旧客户端不传 settings_rev：响应结构保持兼容
    legacy = client.get("/api/v1/events/poll?since_rev=0&timeout=1", headers=h).json()
    assert legacy["changed"] is False and "settings_changed" not in legacy


# ================================================================ 4) 管理员系统设置
def test_admin_endpoints_require_admin(client, helpers):
    _register(client, helpers, "g9a-normal@example.com")
    calls = [
        ("get", "/api/v1/admin/settings", None),
        ("patch", "/api/v1/admin/settings", {"vlm_enabled": True}),
        ("post", "/api/v1/admin/settings/vlm/test", {}),
        ("post", "/api/v1/admin/settings/smtp/test", {"to": "a@example.com"}),
        ("get", "/api/v1/admin/invites", None),
        ("post", "/api/v1/admin/invites", {"count": 1}),
        ("delete", "/api/v1/admin/invites/AAAA-BBBB-CCCC", None),
    ]
    for method, path, payload in calls:
        response = getattr(client, method)(path, json=payload) if payload is not None \
            else getattr(client, method)(path)
        assert response.status_code == 403, f"{method.upper()} {path} 应 403，实际 {response.status_code}"
    client.post("/logout", follow_redirects=False)
    assert client.get("/api/v1/settings/user").status_code == 401


def test_admin_settings_secret_write_only_and_presets(client, helpers):
    _register(client, helpers, "g9a-admin@example.com")
    _make_admin("g9a-admin@example.com")

    initial = client.get("/api/v1/admin/settings").json()
    assert initial["ok"] is True
    # Gate 23A：供应商目录升级为 9 项（8 家国内 OpenAI 兼容供应商 + 自定义），不含任何预填模型
    presets = {item["key"]: item for item in initial["presets"]}
    providers = {item["key"]: item for item in initial["model_providers"]}
    assert presets == providers
    assert presets["zhipu"]["base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert presets["deepseek"]["base_url"] == "https://api.deepseek.com/v1"
    assert "model" not in presets["zhipu"]
    assert set(presets) == {"zhipu", "deepseek", "moonshot", "dashscope", "volcengine",
                            "minimax", "hunyuan", "siliconflow", "custom"}
    assert presets["custom"]["base_url"] == "" and presets["custom"]["group"] == "other"
   # Gate 23A：默认没有任何模型（供应商 / Base URL / 模型名均为空）
    assert initial["settings"]["vlm_enabled"] is False
    assert initial["settings"]["vlm_provider"] == ""
    assert initial["settings"]["vlm_base_url"] == "" and initial["settings"]["vlm_model"] == ""
    assert initial["settings"]["vision_fallback_provider"] == ""
    assert initial["settings"]["vlm_has_api_key"] is False

    secret = "sk-demo-000000abcd"
    saved = client.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True, "vlm_provider": "zhipu",
        "vlm_base_url": "https://open.bigmodel.cn/api/paas/v4/",
        "vlm_model": "glm-4v-flash", "vlm_timeout": 45,
        "vlm_api_key": secret,
        "smtp_enabled": True, "smtp_host": "smtp.example.com", "smtp_port": 465,
        "smtp_use_tls": True, "smtp_username": "noreply@example.com",
        "smtp_password": "smtp-secret-pass", "smtp_from": "noreply@example.com",
    })
    assert saved.status_code == 200, saved.text
    body = saved.json()
    text = json.dumps(body, ensure_ascii=False)
    assert secret not in text and "smtp-secret-pass" not in text, "响应不得回显明文密钥"
    settings = body["settings"]
    assert settings["vlm_has_api_key"] is True
    assert settings["vlm_api_key_masked"] == "sk-****abcd"
    assert settings["vlm_base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert settings["vlm_timeout"] == 45 and settings["vlm_ready"] is True
    assert settings["smtp_has_password"] is True
    assert settings["smtp_password_masked"].endswith("pass")
    assert "vlm_api_key" not in settings and "smtp_password" not in settings

    # 留空提交不覆盖原密钥
    again = client.patch("/api/v1/admin/settings", json={
        "vlm_api_key": "", "smtp_password": "", "vlm_timeout": 30}).json()
    assert again["ok"] is True
    assert again["settings"]["vlm_has_api_key"] is True
    assert again["settings"]["smtp_has_password"] is True
    raw = system_settings.effective()
    assert raw["vlm_api_key"] == secret and raw["smtp_password"] == "smtp-secret-pass"

    # 非法值被拒绝
    assert client.patch("/api/v1/admin/settings", json={"vlm_timeout": 1}).status_code == 400
    assert client.patch("/api/v1/admin/settings", json={"vlm_base_url": "ftp://x"}).status_code == 400
    assert client.patch("/api/v1/admin/settings", json={"smtp_port": 0}).status_code == 400


def test_admin_vlm_and_smtp_test_endpoints(client, helpers, monkeypatch):
    _register(client, helpers, "g9a-test@example.com")
    _make_admin("g9a-test@example.com")
    # 未启用/配置不完整：VLM 测试返回 400
    missing = client.post("/api/v1/admin/settings/vlm/test", json={})
    assert missing.status_code == 400 and "未启用" in missing.json()["msg"]

    client.patch("/api/v1/admin/settings", json={
        "vlm_enabled": True, "vlm_base_url": "https://api.example.com/v1",
        "vlm_model": "vision-1", "vlm_api_key": "sk-test-000000",
        "smtp_enabled": True, "smtp_host": "smtp.example.com",
        "smtp_from": "noreply@example.com", "smtp_password": "pw"})

    seen: dict = {}

    def fake_test_connection(endpoint, timeout=None):
        seen["endpoint"] = endpoint
        return {"ok": True, "connected": True, "latency_ms": 123,
                "model": endpoint["model"], "msg": "连接成功"}

    monkeypatch.setattr(cloud_vlm, "test_connection", fake_test_connection)
    vlm = client.post("/api/v1/admin/settings/vlm/test", json={})
    assert vlm.status_code == 200
    payload = vlm.json()
    assert payload["ok"] is True and payload["latency_ms"] == 123
    assert payload["model"] == "vision-1"
    assert seen["endpoint"]["base_url"] == "https://api.example.com/v1"
    assert seen["endpoint"]["api_key"] == "sk-test-000000"

    sent: list[str] = []
    monkeypatch.setattr("sfa_web.mailer.send_test", lambda to: sent.append(to))
    smtp = client.post("/api/v1/admin/settings/smtp/test", json={"to": "user@example.com"})
    assert smtp.status_code == 200 and smtp.json()["ok"] is True
    assert sent == ["user@example.com"]
    bad = client.post("/api/v1/admin/settings/smtp/test", json={"to": "not-an-email"})
    assert bad.status_code == 400


def test_cloud_model_endpoint_db_priority_and_env_fallback(env, monkeypatch):
    monkeypatch.delenv("SFA_VLM_BASE_URL", raising=False)
    monkeypatch.delenv("SFA_VLM_API_KEY", raising=False)
    monkeypatch.delenv("SFA_VLM_MODEL", raising=False)
    assert system_settings.cloud_model_endpoint() is None

    # 未启用开关：即使填了也不生效
    system_settings.update({"vlm_base_url": "https://api.example.com/v1",
                            "vlm_api_key": "sk-db", "vlm_model": "m1"})
    assert system_settings.cloud_model_endpoint() is None

    system_settings.update({"vlm_enabled": True, "vlm_timeout": 20})
    endpoint = system_settings.cloud_model_endpoint()
    # Gate 23A：未选择供应商时 provider 为空（不再默认预填 zhipu）
    assert endpoint == {"provider": "", "base_url": "https://api.example.com/v1",
                        "api_key": "sk-db", "model": "m1", "timeout": 20}

    # 密钥留空提交不覆盖旧值（设计行为）：清空 key 后仍沿用已保存的 sk-db
    system_settings.update({"vlm_api_key": "", "vlm_model": ""})
    assert system_settings.effective()["vlm_api_key"] == "sk-db"

    # 新账号/未写过的键：DB 缺项时回退环境变量
    db.ex("DELETE FROM system_settings WHERE key IN ('vlm_api_key', 'vlm_model')")
    monkeypatch.setenv("SFA_VLM_API_KEY", "sk-env")
    monkeypatch.setenv("SFA_VLM_MODEL", "m-env")
    endpoint = system_settings.cloud_model_endpoint()
    assert endpoint["api_key"] == "sk-env" and endpoint["model"] == "m-env"
    assert endpoint["base_url"] == "https://api.example.com/v1"


# ================================================================ 5) 注册策略与邀请码
def test_registration_disabled_rejects_register(client, helpers):
    """Gate 22A-fix5：开放注册关闭 → 邀请注册模式（仍严格要求有效邀请码）。"""
    system_settings.update({"registration_enabled": False})
    page = client.get("/register").text
    assert 'name="invite"' in page and "一码一用" in page
    assert 'id="openRegisterNote"' not in page
    login = client.get("/login").text
    assert "开放注册已关闭" in login and "邀请码" in login

    # 邀请注册模式仍需要邮箱验证码
    resp = client.post("/api/v1/email-code",
                       json={"email": "g9a-closed@example.com", "purpose": "register"})
    assert resp.status_code == 200
    # 无邀请码注册被拒绝
    code = helpers.code(client, "g9a-closed@example.com", "register")
    direct = client.post("/register", data={
        "email": "g9a-closed@example.com", "code": code, "agree": "on"},
        follow_redirects=False)
    assert direct.status_code == 400 and "请输入邀请码" in direct.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'g9a-closed@example.com'") is None
    # 有效邀请码可正常注册
    invite = admin.new_invite()
    code2 = helpers.code(client, "g9a-closed2@example.com", "register")
    ok_resp = client.post("/register", data={
        "email": "g9a-closed2@example.com", "code": code2, "invite": invite, "agree": "on"},
        follow_redirects=False)
    assert ok_resp.status_code == 303, ok_resp.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'g9a-closed2@example.com'") is not None


def test_invite_not_required_allows_open_registration(client, helpers):
    system_settings.update({"invite_required": False})
    page = client.get("/register").text
    assert 'name="invite"' not in page
    code = helpers.code(client, "g9a-open@example.com", "register")
    response = client.post("/register", data={
        "email": "g9a-open@example.com", "code": code, "agree": "on"},
        follow_redirects=False)
    assert response.status_code == 303, response.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'g9a-open@example.com'") is not None


def test_admin_invites_lifecycle_and_atomic_redeem(client, helpers):
    _register(client, helpers, "g9a-invadmin@example.com")
    _make_admin("g9a-invadmin@example.com")

    created = client.post("/api/v1/admin/invites", json={
        "count": 3, "max_uses": 2, "days": 7, "note": "朋友的手机"}).json()
    assert created["ok"] is True and created["created"] == 3
    codes = [item["code"] for item in created["items"]]
    assert len(set(codes)) == 3
    assert all(item["status"] == "active" and item["status_label"] == "可用"
               for item in created["items"])

    listed = client.get("/api/v1/admin/invites").json()
    assert listed["ok"] is True and listed["total"] >= 3
    assert any(item["code"] == codes[0] for item in listed["items"])

    # 永久有效邀请码
    forever = client.post("/api/v1/admin/invites", json={
        "count": 1, "max_uses": 1, "days": 0, "note": "永久"}).json()["items"][0]
    assert forever["permanent"] is True and forever["expires_at"] == 0

    # 撤销后不可再用
    revoked = client.delete(f"/api/v1/admin/invites/{codes[1]}").json()
    assert revoked["ok"] is True and revoked["revoked"] is True
    row2 = db.q1("SELECT * FROM invite_codes WHERE code = ?", (codes[1],))
    assert row2["revoked_at"] > 0
    status = admin.invite_status(dict(row2))
    assert status == ("revoked", "已撤销")
    assert client.delete("/api/v1/admin/invites/NOPE-NOPE-NOPE").status_code == 404

    # 注册核销一次：used_count 1/2，仍可用（注册会切换当前会话为邀请人）
    email = "g9a-invitee@example.com"
    code = helpers.code(client, email, "register")
    resp = client.post("/register", data={
        "email": email, "code": code, "invite": codes[0], "agree": "on"},
        follow_redirects=False)
    assert resp.status_code == 303, resp.text
    row = db.q1("SELECT * FROM invite_codes WHERE code = ?", (codes[0],))
    assert row["used_count"] == 1
    use = db.q1("SELECT * FROM invite_uses WHERE invite_id = ?", (row["id"],))
    assert use is not None

    # 已用完的邀请码在注册时被拒绝
    code2 = helpers.code(client, "g9a-used@example.com", "register")
    client.post("/register", data={
        "email": "g9a-used@example.com", "code": code2, "invite": codes[0], "agree": "on"},
        follow_redirects=False)
    assert db.q1("SELECT used_count FROM invite_codes WHERE code = ?",
                 (codes[0],))["used_count"] == 2
    code3 = helpers.code(client, "g9a-third@example.com", "register")
    third = client.post("/register", data={
        "email": "g9a-third@example.com", "code": code3, "invite": codes[0], "agree": "on"},
        follow_redirects=False)
    assert third.status_code == 400 and "已用完" in third.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'g9a-third@example.com'") is None


def test_invite_status_expired_and_permanent():
    now = int(time.time())
    base = {"revoked_at": 0, "used_count": 0, "max_uses": 1}
    assert admin.invite_status({**base, "expires_at": 0}, now) == ("active", "可用")
    assert admin.invite_status({**base, "expires_at": now - 10}, now) == ("expired", "已过期")
    assert admin.invite_status({**base, "expires_at": now + 100, "used_count": 1}, now) == (
        "used", "已用完")
    assert admin.invite_status({**base, "expires_at": now + 100, "revoked_at": now}, now) == (
        "revoked", "已撤销")
    assert admin.invite_dict({**base, "expires_at": 0}, now)["permanent"] is True


def test_expired_invite_rejected_on_register(client, helpers):
    system_settings.update({"registration_enabled": True, "invite_required": True})
    code = admin.new_invite(days=1)
    db.ex("UPDATE invite_codes SET expires_at = ? WHERE code = ?", (db.now() - 60, code))
    email = "g9a-expired@example.com"
    verify = helpers.code(client, email, "register")
    response = client.post("/register", data={
        "email": email, "code": verify, "invite": code, "agree": "on"},
        follow_redirects=False)
    assert response.status_code == 400 and "过期" in response.text
    assert db.q1("SELECT 1 FROM users WHERE email = ?", (email,)) is None


def test_mailer_ready_and_send_test_use_system_settings(env, monkeypatch):
    from sfa_web import mailer

    # 未保存 DB 配置时回退 .env（测试里 SFA_MAIL_MODE=console → ready=True）
    assert mailer.ready() is True
    delivered: list[tuple] = []
    monkeypatch.setattr(mailer, "_deliver", lambda smtp, email, subject, body: delivered.append(
        (smtp, email, subject, body)))
    system_settings.update({"smtp_enabled": True, "smtp_host": "smtp.example.com",
                            "smtp_from": "noreply@example.com", "smtp_password": "pw"})
    mailer.send_test("to@example.com")
    assert delivered and delivered[0][1] == "to@example.com"
    assert delivered[0][0]["host"] == "smtp.example.com"
    assert delivered[0][0]["use_tls"] is True and delivered[0][0]["port"] == 465
    # 配置不完整时给出可读错误
    system_settings.update({"smtp_host": "", "smtp_from": ""})
    with pytest.raises(ValueError):
        mailer.send_test("to@example.com")

    # 历史 .env 的 SFA_SMTP_TLS=starttls 必须走 STARTTLS，不得静默降级为明文
    monkeypatch.delenv("SFA_SMTP_HOST", raising=False)
    monkeypatch.setenv("SFA_SMTP_TLS", "starttls")
    monkeypatch.setenv("SFA_SMTP_HOST", "smtp.env.example.com")
    monkeypatch.setenv("SFA_SMTP_FROM", "noreply@env.example.com")
    db.ex("DELETE FROM system_settings WHERE key LIKE 'smtp_%'")
    from sfa_web import config

    config.configure()
    env_smtp = system_settings.smtp_settings()
    assert env_smtp["tls_mode"] == "starttls" and env_smtp["use_tls"] is False
    assert env_smtp["host"] == "smtp.env.example.com"


# ================================================================ 6) 云端 VLM propose_box
class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, _limit: int = 0) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _image(size=(400, 300)) -> Image.Image:
    return Image.new("RGB", size, (120, 130, 140))


def test_propose_box_cloud_parses_schema_response(monkeypatch):
    from sfa_web.farm_core import seedbar_calibration as cal

    calls: list[dict] = []

    def fake_urlopen(request, timeout=None):
        calls.append({"url": request.full_url, "headers": dict(request.headers),
                      "timeout": timeout,
                      "body": json.loads(request.data.decode("utf-8"))})
        return _FakeResponse({"choices": [{"message": {
            "content": json.dumps({"box": [100, 200, 600, 800]})}}]})

    monkeypatch.setattr(cal, "urlopen", fake_urlopen)
    box = cal.propose_box(_image((400, 300)), "seed_tray", "find tray",
                          base_url="https://api.example.com/v1", api_key="sk-key",
                          model="vision-1", timeout=12)
    assert box == (40, 60, 240, 240)
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.example.com/v1/chat/completions"
    assert calls[0]["headers"]["Authorization"] == "Bearer sk-key"
    assert calls[0]["body"]["model"] == "vision-1"
    assert calls[0]["body"]["response_format"]["type"] == "json_schema"
    assert calls[0]["timeout"] == 12


def test_propose_box_cloud_falls_back_when_json_schema_unsupported(monkeypatch):
    from sfa_web.farm_core import seedbar_calibration as cal

    calls: list[dict] = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        calls.append(body)
        if "response_format" in body:
            raise HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b"schema unsupported"))
        return _FakeResponse({"choices": [{"message": {
            "content": '好的，结果如下：\n```json\n{"box": [50, 100, 500, 700]}\n```'}}]})

    monkeypatch.setattr(cal, "urlopen", fake_urlopen)
    box = cal.propose_box(_image((400, 300)), "seed_tray", "find tray",
                          base_url="https://api.example.com/v1", api_key="sk-key",
                          model="vision-1", timeout=10)
    assert box == (20, 30, 200, 210)
    assert len(calls) == 2
    assert "response_format" in calls[0] and "response_format" not in calls[1]


def test_propose_box_cloud_retries_plain_text_content(monkeypatch):
    from sfa_web.farm_core import seedbar_calibration as cal

    calls: list[dict] = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        calls.append(body)
        if "response_format" in body:
            return _FakeResponse({"choices": [{"message": {"content": "I am not sure."}}]})
        return _FakeResponse({"choices": [{"message": {
            "content": "{\"box\":[10,20,300,400]}"}}]})

    monkeypatch.setattr(cal, "urlopen", fake_urlopen)
    box = cal.propose_box(_image((400, 300)), "seed_tray", "find tray",
                          base_url="https://api.example.com/v1", api_key="sk-key",
                          model="vision-1", timeout=10)
    assert box == (4, 6, 120, 120)
    assert len(calls) == 2


def test_propose_box_cloud_auth_error_does_not_retry(monkeypatch):
    from sfa_web.farm_core import seedbar_calibration as cal

    calls: list[int] = []

    def fake_urlopen(request, timeout=None):
        calls.append(1)
        raise HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key"))

    monkeypatch.setattr(cal, "urlopen", fake_urlopen)
    with pytest.raises(ValueError, match="云端视觉模型"):
        cal.propose_box(_image(), "seed_tray", "find tray",
                        base_url="https://api.example.com/v1", api_key="sk-bad",
                        model="vision-1", timeout=5)
    assert len(calls) == 1, "401/403 鉴权失败不应降级重试"


def test_propose_box_cloud_timeout_and_network_errors_degrade_safely(monkeypatch):
    from sfa_web.farm_core import seedbar_calibration as cal

    def timeout_urlopen(request, timeout=None):
        raise URLError("timed out")

    monkeypatch.setattr(cal, "urlopen", timeout_urlopen)
    with pytest.raises(ValueError, match="云端视觉模型"):
        cal.propose_box(_image(), "seed_tray", "find tray",
                        base_url="https://api.example.com/v1", api_key="sk-key",
                        model="vision-1", timeout=5)

    def empty_urlopen(request, timeout=None):
        return _FakeResponse({"choices": [{"message": {"content": "{\"box\":[]}"}}]})

    monkeypatch.setattr(cal, "urlopen", empty_urlopen)
    assert cal.propose_box(_image(), "seed_tray", "find tray",
                           base_url="https://api.example.com/v1", api_key="sk-key",
                           model="vision-1", timeout=5) is None


def test_parse_model_box_variants():
    from sfa_web.farm_core import seedbar_calibration as cal

    assert cal._parse_model_box('{"box":[1,2,3,4]}') == [1, 2, 3, 4]
    assert cal._parse_model_box('prefix {"box":[10,20,30,40]} suffix') == [10, 20, 30, 40]
    assert cal._parse_model_box('```json\n{"box":[5,6,7,8]}\n```') == [5, 6, 7, 8]
    assert cal._parse_model_box('result: "box": [9, 10, 11, 12]') == [9, 10, 11, 12]
    assert cal._parse_model_box([{"type": "text", "text": "{\"box\":[0,0,100,100]}"}]) == [
        0, 0, 100, 100]
    assert cal._parse_model_box("{\"box\":[]}") == []
    with pytest.raises(ValueError):
        cal._parse_model_box("no box here")


def test_cloud_vlm_test_connection_mock(env, monkeypatch):
    endpoint = {"base_url": "https://api.example.com/v1", "api_key": "sk-key",
                "model": "vision-1", "timeout": 5}
    monkeypatch.setattr(cloud_vlm, "urlopen", lambda request, timeout=None: _FakeResponse({
        "model": "vision-1", "choices": [{"message": {"content": "OK"}}]}))
    result = cloud_vlm.test_connection(endpoint)
    assert result["ok"] is True and result["connected"] is True
    assert result["model"] == "vision-1" and result["latency_ms"] >= 0

    def fail_urlopen(request, timeout=None):
        raise URLError("unreachable")

    monkeypatch.setattr(cloud_vlm, "urlopen", fail_urlopen)
    failed = cloud_vlm.test_connection(endpoint)
    assert failed["ok"] is False and failed["connected"] is False
    assert "网络请求失败" in failed["msg"]

    monkeypatch.setattr(cloud_vlm, "urlopen", lambda request, timeout=None: _FakeResponse({}))
    no_choices = cloud_vlm.test_connection(endpoint)
    assert no_choices["ok"] is False and "choices" in no_choices["msg"]


# ================================================================ 7) runner 自动开启补定位
def test_cloud_vlm_ready_helper_and_runner_wiring(env, monkeypatch):
    from sfa_web.adapter import runner as runner_module

    assert runner_module._cloud_vlm_ready() is False
    system_settings.update({"vlm_enabled": True, "vlm_base_url": "https://api.example.com/v1",
                            "vlm_api_key": "sk-key", "vlm_model": "vision-1"})
    assert runner_module._cloud_vlm_ready() is True

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(system_settings, "cloud_model_endpoint", boom)
    assert runner_module._cloud_vlm_ready() is False

    # runner 构造参数：vlm_ready 时 local_seedbar_model=True
    source = _text(ROOT / "sfa_web" / "adapter" / "runner.py")
    assert "local_seedbar_model=bool(options.get(\"local_seedbar_model\", False)) or vlm_ready" in source
    # 上游护栏保留：模型未采纳不增加补救
    farm = _text(ROOT / "sfa_web" / "farm_core" / "farm.py")
    assert "propose_garden_board(" in farm and "suggest_tray(" in farm
    assert "base_url=cloud['base_url']" in farm


# ================================================================ 8) UI 与文档
def test_topbar_three_icon_buttons_and_settings_page(client, helpers):
    _register(client, helpers, "g9a-ui@example.com", bind=True)
    body = client.get("/app/status").text
    topbar = body[body.index('<header class="topbar">'):body.index("</header>")]
    assert len(body[body.index('<header class="topbar">'):].split("</header>")[0].split("<button")) - 1 == 2
    assert topbar.count('class="icon-btn') == 3
    assert 'id="themeToggle"' in topbar and 'data-theme-toggle' in topbar
    assert 'id="settingsLink"' in topbar and 'href="/app/settings"' in topbar
    assert 'id="logoutBtn"' in topbar and 'action="/logout"' in topbar
    for icon in ('class="theme-glyph"', 'class="icon-glyph"'):
        assert icon in topbar
    # 纯图标：顶栏不再出现文字按钮标签
    assert ">退出<" not in topbar and ">设置<" not in topbar
    # 左侧导航仍严格 6 项，不新增「设置」
    rail = body[body.index('<aside class="rail"'):body.index("</aside>")]
    # Gate 22A-fix2：好友采集移回侧边栏独立页后恢复 7 项（仍不含 /app/settings）
    assert rail.count('<a href="/app/') == 7 and "/app/settings" not in rail

    # 普通用户设置页：仅用户设置分段，无系统设置
    page = client.get("/app/settings")
    assert page.status_code == 200
    html = page.text
    # Gate 17A：用户设置面板更名为「账号」（panelAccount），管理员面板为 panelSite 等
    assert 'id="panelAccount"' in html and 'id="u-adb-host"' in html
    assert 'id="u-theme"' not in html and "外观主题" not in html
    assert 'id="panelSite"' not in html and 'id="panelInvites"' not in html
    assert "/static/settings.js?v=" in html
    assert 'id="settingsLink"' in html and 'class="icon-btn on"' in html
    for marker in ('u-adb-port', 'u-reconnect'):
        assert marker in html
    # Gate 16A：Web 端移除「后台保活与重连」卡片（鸿蒙专属开关不再展示，API 字段保留）
    assert 'data-drawer="keepalive"' not in html and 'id="u-audio"' not in html
    assert 'id="u-location"' not in html

    # 管理员设置页：包含系统设置与邀请码管理
    _make_admin("g9a-ui@example.com")
    admin_html = client.get("/app/settings").text
    for marker in ('id="panelSite"', 'id="panelCapability"', 'id="panelData"',
                   'id="panelEnv"', 'id="a-vlm-enabled"',
                   'id="vlmTimeout"', 'id="vlmBaseUrl"', 'id="vlmModelInput"',
                   'id="vlmApiKey"', 'id="btn-test-vlm"',
                   'id="vlmProviderSearch"', 'id="btn-vlm-swap"',
                   'id="a-smtp-enabled"', 'id="a-smtp-host"',
                   'id="a-smtp-port"', 'id="a-smtp-tls"', 'id="a-smtp-user"',
                   'id="a-smtp-pass"', 'id="a-smtp-from"', 'id="btn-test-smtp"',
                   'id="a-reg-enabled"', 'id="a-invite-required"'):
        assert marker in admin_html, f"管理员设置页缺少 {marker}"
    # Gate 17A：邀请码管理迁至独立页 /app/invites
    invites_html = client.get("/app/invites").text
    assert 'id="btn-create-invites"' in invites_html and 'id="invites-table"' in invites_html
    # Gate 23A：严禁在页面预填任何默认模型 / Base URL（供应商目录由接口下发，弹窗默认空状态）
    assert "glm-4v-flash" not in admin_html
    assert "gpt-4o-mini" not in admin_html
    assert "https://open.bigmodel.cn/api/paas/v4" not in admin_html
    assert "https://api.deepseek.com/v1" not in admin_html
    assert 'data-vlm-preset=' not in admin_html
    # Gate 9C：去掉保存按钮，改为失焦/切换自动保存
    assert 'id="btn-save-system"' not in admin_html


def test_settings_js_and_css_wiring():
    js = _static("settings.js")
    for token in ("/api/v1/settings/user", "/api/v1/admin/settings",
                  "/api/v1/admin/settings/vlm/test", "/api/v1/admin/settings/smtp/test",
                  "/api/v1/admin/settings/vision/swap", "/api/v1/admin/settings/vision/clear",
                  "data-settings-tab", "data-vlm-edit",
                  "sfa-user-settings", "sfa-theme-change", "client_id",
                  "/api/v1/admin/runtime-env"):
        assert token in js, f"settings.js 缺少 {token}"
    # Gate 17A：邀请码管理脚本迁出为 invites.js，仍完整保留后端与交互钩子
    invites_js = _static("invites.js")
    for token in ("/api/v1/admin/invites", "data-inv-action=\"revoke\"",
                  "data-inv-action=\"copy\"", "loadInvites"):
        assert token in invites_js, f"invites.js 缺少 {token}"
    # 主题切换同步保存到用户设置
    topbar = _static("topbar.js")
    assert "/api/v1/settings/user" in topbar and "sfa-user-settings" in topbar
    assert "user_settings_updated" in topbar
    boot = _static("theme-boot.js")
    assert "data-theme-source" in boot
    css = _static("app.css")
    for cls in (".topbar-actions", ".icon-btn", ".settings-layout", ".settings-bar",
                ".settings-tabs", ".settings-tab", ".settings-status", ".settings-card",
                ".settings-grid", ".settings-rows", ".setting-row", ".toggle",
                ".theme-cards", ".preset-row", ".invite-create", ".invite-table", ".subnav"):
        assert cls in css, f"app.css 缺少 {cls}"
    # 卡片底部对齐不回归
    two_col = css[css.index(".two-col {"):]
    two_col = two_col[:two_col.index("}")]
    assert "align-items: stretch" in two_col
    icon_btn = css[css.index(".icon-btn {"):]
    icon_btn = icon_btn[:icon_btn.index("}")]
    assert "width: 32px" in icon_btn and "height: 32px" in icon_btn


def test_templates_no_inline_scripts_for_settings():
    for name in ("settings.html", "base.html", "login.html", "register.html"):
        body = _template(name)
        inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body)
        assert inline == [], f"{name} 存在被 CSP 拦截的内联脚本: {inline}"


def test_docs_and_manual_synced_for_gate9a():
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("Gate 9A", "/app/settings", "用户设置", "系统设置", "云端视觉"):
        assert token in readme, f"手册 README 缺少 {token}"
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 9A", "纯图标", "/app/settings", "SMTP", "邀请码"):
        assert token in doc1, f"手册 01 缺少 {token}"
    doc2 = _text(ROOT / "docs" / "manual" / "02-自动种植.md")
    for token in ("Gate 9A", "云端视觉", "vlm_enabled", "local_seedbar_model", "json_schema"):
        assert token in doc2, f"手册 02 缺少 {token}"
    doc4 = _text(ROOT / "docs" / "manual" / "04-识别与定位管理.md")
    for token in ("Gate 9A", "navigation", "douyin-comments", "已废弃"):
        assert token in doc4, f"手册 04 缺少 {token}"
