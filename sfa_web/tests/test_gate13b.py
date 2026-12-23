"""Gate 13B：AGC Token 修复 + 用户设置手风琴化 + 通道邀请码/裂变树标记 + 改邮箱 + /login 与 /admin 分流。

覆盖：
  1. AGC Token 默认 URL 为 connect-api.cloud.huawei.com/api/oauth2/v1/token 且以 JSON body 发送；
     discover-profiles 成功后写入 agc_verified_at；修改 AGC 凭据清零；
  2. 用户设置 5 张手风琴折叠抽屉默认折叠、删除「外观主题」卡片、互斥展开；
  3. DB v10 迁移向后兼容；AGC 未验证时生成 app/any 邀请码 400、验证后允许；普通用户专属邀请码锁定 frp
     且受邀用户无法绑定通道 A；裂变树返回客户端通道徽章；
  4. 修改邮箱验证码全流程（新邮箱生效、旧邮箱收提醒、设备绑定与隧道端口不变）；
  5. /login 仅邮箱验证码、/admin 管理员账密登录、非管理员被拒、忘记密码验证码重置、DB 改密后不被 .env 覆盖；
     GET / 未登录 302 → /login。
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from sfa_web import admin, agc_signing, db, security, system_settings, tunnel

ROOT = Path(__file__).resolve().parents[2]
PROVISION_LIST = {
    "ret": {"code": 0, "msg": "success"},
    "provisionList": [
        {"id": "140000000000000001", "provisionName": "sfa-profile", "provisionType": 1,
         "certName": "sfa-debug", "deviceList": [], "expireTime": 1844598288000},
    ],
}


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
        return claim.json()["device_token"]
    return ""


def _make_admin(email: str) -> None:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin', allowed_channel = 'any' WHERE id = ?", (row["id"],))


def _configure_agc(verified: bool = True) -> None:
    system_settings.update({
        "agc_client_id": "cid", "agc_client_secret": "csecret", "agc_app_id": "app-1",
        "agc_profile_id": "prof-1", "agc_resign_cmd": "true",
    })
    if verified:
        system_settings.mark_agc_verified(verified=True)
    else:
        system_settings.mark_agc_verified(verified=False)


# ================================================================ 1) AGC Token 修复
def test_agc_token_default_url_and_json_body(monkeypatch):
    assert agc_signing.DEFAULT_TOKEN_URL == "https://connect-api.cloud.huawei.com/api/oauth2/v1/token"
    captured: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"access_token":"tok-json-ok","expires_in":3600}'

    def fake_urlopen(req, timeout=None):
        captured.append({"url": req.full_url, "data": req.data,
                         "headers": {k.lower(): v for k, v in req.header_items()}})
        return _Resp()

    monkeypatch.setattr(agc_signing.urllib.request, "urlopen", fake_urlopen)
    token = agc_signing.fetch_token({"client_id": "cid", "client_secret": "csecret",
                                     "token_url": ""})
    assert token == "tok-json-ok"
    call = captured[0]
    assert call["url"] == agc_signing.DEFAULT_TOKEN_URL
    assert call["headers"]["content-type"] == "application/json"
    body = call["data"].decode("utf-8")
    assert '"grant_type": "client_credentials"' in body
    assert '"client_id": "cid"' in body and '"client_secret": "csecret"' in body
    # 显式旧 oauth-login URL 兼容表单提交
    captured.clear()
    monkeypatch.setattr(agc_signing.urllib.request, "urlopen", fake_urlopen)
    agc_signing.fetch_token({"client_id": "cid", "client_secret": "csecret",
                             "token_url": "https://oauth-login.cloud.huawei.com/oauth2/v3/token"})
    legacy = captured[0]
    assert legacy["headers"]["content-type"] == "application/x-www-form-urlencoded"
    assert b"grant_type=client_credentials" in legacy["data"]


def test_discover_profiles_marks_agc_verified_and_credential_change_clears(client, helpers, monkeypatch):
    _register(client, helpers, "g13b-agc@example.com")
    _make_admin("g13b-agc@example.com")
    system_settings.update({"agc_client_id": "cid", "agc_client_secret": "csecret",
                            "agc_app_id": "app-1", "agc_profile_id": "prof-1",
                            "agc_resign_cmd": "true"})
    assert system_settings.agc_verified() is False
    monkeypatch.setattr(agc_signing, "fetch_token", lambda creds: "tok")
    monkeypatch.setattr(agc_signing, "_transport_get_json", lambda *a, **k: PROVISION_LIST)
    body = client.post("/api/v1/admin/settings/agc/discover-profiles", json={}).json()
    assert body["ok"] is True and body["total"] == 1
    assert system_settings.agc_verified() is True
    safe = system_settings.public_safe()
    assert safe["agc_verified"] is True and safe["agc_verified_at"] > 0
    # 修改 AGC 关键凭据 → 清零验证标记
    client.patch("/api/v1/admin/settings", json={"agc_app_id": "app-2"})
    assert system_settings.agc_verified() is False
    assert system_settings.public_safe()["agc_verified_at"] == 0
    # 设置页占位提示使用官方 connect-api token url
    html = client.get("/app/settings").text
    assert "https://connect-api.cloud.huawei.com/api/oauth2/v1/token" in html
    assert "oauth-login.cloud.huawei.com/oauth2/v3/token" not in html


# ================================================================ 2) 用户设置手风琴化 + 删除外观主题卡
def test_user_settings_accordion_and_theme_card_removed(client, helpers):
    _register(client, helpers, "g13b-set@example.com")
    html = client.get("/app/settings").text
    # 6 张手风琴折叠抽屉默认折叠（Gate 14D 新增「界面显示」）
    for name in ("account", "debug", "notify", "display"):
        assert 'class="settings-card drawer"' in html
        assert f'data-drawer="{name}"' in html, f"用户设置缺少抽屉 {name}"
        assert f'id="{name}Body" hidden' in html, f"{name} 抽屉必须默认折叠"
        assert f'data-drawer-toggle="{name}"' in html
    for head in ("账号与安全", "连接与设备", "界面显示", "邮件通知"):
        assert f"<h3>{head}" in html
    assert "后台保活与重连" not in html and "我的专属邀请码" not in html
    # 外观主题卡片已删除（保留顶栏切换图标）
    assert "外观主题" not in html and "data-theme-card" not in html
    assert 'id="u-theme"' not in html
    base = _template("base.html")
    assert "data-theme-toggle" in base
    js = _static("settings.js")
    # Gate 14C：人员裂变树迁至 /app/users，客户端徽章渲染由 user-admin.js 承担
    for token in ("paintUserSummaries", "accountSummary", "bindAccountSecurity",
                  "u-current-email", "btn-email-code", "btn-email-confirm",
                  "btn-password-change"):
        assert token in js, f"settings.js 缺少 Gate 13B 逻辑 {token}"
    # Gate 17A：邀请码管理迁至独立页 → 通道门禁逻辑在 invites.js
    assert "syncInviteChannelGate" in _static("invites.js")
    admin_js = _static("user-admin.js")
    assert "clientBadge" in admin_js and "client-badge" in admin_js
    # 手风琴互斥展开逻辑仍在
    assert "collapseOthers(name, card.parentElement)" in js


# ================================================================ 3) DB v10 与通道邀请码
def test_db_v10_migration_backward_compatible(env):
    assert db.SCHEMA_VERSION >= 14
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
    user_cols = {r["name"] for r in db.q("PRAGMA table_info(users)")}
    assert {"allowed_channel", "password_hash"} <= user_cols
    invite_cols = {r["name"] for r in db.q("PRAGMA table_info(invite_codes)")}
    assert "allowed_channel" in invite_cols


def test_invite_channel_gating_requires_verified_agc(client, helpers):
    _register(client, helpers, "g13b-inv@example.com")
    _make_admin("g13b-inv@example.com")
    _configure_agc(verified=False)
    # AGC 未验证：app / any 被后端 400 拒绝
    for channel in ("app", "any"):
        resp = client.post("/api/v1/admin/invites", json={
            "count": 1, "max_uses": 1, "days": 7, "allowed_channel": channel})
        assert resp.status_code == 400, resp.text
        assert "AGC" in resp.json()["msg"]
    # frp 允许
    ok_frp = client.post("/api/v1/admin/invites", json={
        "count": 1, "max_uses": 1, "days": 7, "allowed_channel": "frp"}).json()
    assert ok_frp["ok"] is True
    assert ok_frp["items"][0]["allowed_channel"] == "frp"
    assert ok_frp["items"][0]["allowed_channel_label"] == "FRP助手"
    # 非法通道 400
    bad = client.post("/api/v1/admin/invites", json={"count": 1, "allowed_channel": "xxx"})
    assert bad.status_code == 400
    # AGC 验证后允许 app / any
    _configure_agc(verified=True)
    for channel, label in (("app", "星空助手"), ("any", "通用")):
        ok = client.post("/api/v1/admin/invites", json={
            "count": 1, "max_uses": 1, "days": 7, "allowed_channel": channel}).json()
        assert ok["ok"] is True and ok["items"][0]["allowed_channel"] == channel
        assert ok["items"][0]["allowed_channel_label"] == label
    # 邀请码独立页通道选择控件与门禁标记
    html = client.get("/app/invites").text
    assert 'id="inv-channel"' in html
    for label in ("FRP 助手通道（通道 B）", "鸿蒙星空助手通道（通道 A）", "通用通道（A/B 均可）"):
        assert label in html
    assert 'data-agc-verified="1"' in html
    js = _static("invites.js")
    for token in ("syncInviteChannelGate", "data-need-agc", "allowed_channel", "invChannelHint"):
        assert token in js


def test_personal_invite_locked_to_frp_and_invitee_blocked_from_channel_a(client, helpers):
    _register(client, helpers, "g13b-owner@example.com")
    owner_id = helpers.user_id("g13b-owner@example.com")
    invite = admin.personal_invite(owner_id)
    assert invite["allowed_channel"] == "frp"
    # 通过专属邀请码注册的新用户 allowed_channel = frp
    child = "g13b-child@example.com"
    code = helpers.code(client, child, "register")
    resp = client.post("/register", data={"email": child, "code": code,
                                          "invite": invite["code"], "agree": "on"},
                       follow_redirects=False)
    assert resp.status_code == 303, resp.text
    row = db.q1("SELECT * FROM users WHERE email = ?", (child,))
    assert row["allowed_channel"] == "frp"
    # 受邀用户无法绑定通道 A（claim 票据被拒）
    claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(child)})
    assert claim.status_code == 400 and "仅限 FRP 通道" in claim.json()["msg"]
    # 通道 A UDID 接口 403
    token = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(child)})
    assert token.status_code == 400
    # 直接以该用户 Cookie 调 UDID 接口应被 403 拒绝
    _configure_agc(verified=True)
    udid = client.post("/api/v1/onboarding/udid", json={"udid": "a" * 64})
    assert udid.status_code == 403 and "仅限 FRP 通道" in udid.json()["msg"]
    # 通道 B 可用
    toml = client.get("/api/v1/link/frp-toml?local_port=42555")
    assert toml.status_code == 200 and toml.json()["ok"] is True
    # 连接向导：通道 A 置灰 + 账号限制提示
    html = client.get("/app/onboarding").text
    assert 'data-allowed-channel="frp"' in html
    assert 'data-app-available="0"' in html
    assert 'data-default-channel="frp"' in html
    assert "当前账号仅限 FRP 通道" in html
    js = _static("onboarding.js")
    assert "data-allowed-channel" in js and "当前账号仅限 FRP 通道" in js


def test_fission_tree_client_channel_badges(client, helpers):
    _register(client, helpers, "g13b-tree@example.com")
    _make_admin("g13b-tree@example.com")
    owner_id = helpers.user_id("g13b-tree@example.com")
    invite = admin.personal_invite(owner_id)["code"]
    child = "g13b-tree-child@example.com"
    code = helpers.code(client, child, "register")
    client.post("/register", data={"email": child, "code": code, "invite": invite,
                                   "agree": "on"}, follow_redirects=False)
    child_id = helpers.user_id(child)
    # 注册后会话切到子账号：重新以管理员身份登录（Gate 14B：管理员走 /admin，测试直接签发会话）
    client.post("/logout", follow_redirects=False)
    helpers.login_as(client, "g13b-tree@example.com")
    # 未绑定 → 未绑定 灰标
    tree = client.get("/api/v1/admin/invites/tree").json()["tree"]
    root = next(item for item in tree if item["owner_id"] == owner_id)
    node = root["invitees"][0]
    assert node["client_label"] == "未绑定" and node["client_kind"] == "none"
    # 绑定 FRP → FRP助手 绿标
    db.ex("UPDATE users SET active_channel = 'frp' WHERE id = ?", (child_id,))
    tree = client.get("/api/v1/admin/invites/tree").json()["tree"]
    node = next(item for item in tree if item["owner_id"] == owner_id)["invitees"][0]
    assert node["client_label"] == "FRP助手" and node["client_kind"] == "frp"
    # 绑定 App → 星空助手 蓝标
    db.ex("UPDATE users SET active_channel = 'app' WHERE id = ?", (child_id,))
    tree = client.get("/api/v1/admin/invites/tree").json()["tree"]
    node = next(item for item in tree if item["owner_id"] == owner_id)["invitees"][0]
    assert node["client_label"] == "星空助手" and node["client_kind"] == "app"
    # Gate 14C：裂变树节点客户端徽章改由 /app/users 的 user-admin.js 渲染
    admin_js = _static("user-admin.js")
    for token in ("clientBadge", "client-badge", "星空助手", "FRP助手", "未绑定"):
        assert token in admin_js
    users_html = client.get("/app/users").text
    assert 'id="userTree"' in users_html and "/static/user-admin.js?v=" in users_html


# ================================================================ 4) 修改登录邮箱（不解绑隧道）
def test_change_email_full_flow_preserves_binding_and_notifies_old(client, helpers, monkeypatch):
    token = _register(client, helpers, "g13b-old@example.com", bind=True)
    uid = helpers.user_id("g13b-old@example.com")
    device_before = db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (uid,))
    old_email = "g13b-old@example.com"
    new_email = "g13b-new@example.com"
    # 发码到新邮箱
    sent = client.post("/api/v1/settings/user/email/code", json={"new_email": new_email})
    assert sent.status_code == 200 and sent.json()["ok"] is True
    # 非法/占用/相同邮箱校验
    assert client.post("/api/v1/settings/user/email/code",
                       json={"new_email": "bad"}).status_code == 400
    assert client.post("/api/v1/settings/user/email/code",
                       json={"new_email": old_email}).status_code == 400
    # 从 mail.log 读取发往新邮箱的验证码
    log = (helpers.data_dir / "mail.log").read_text(encoding="utf-8")
    codes_found = re.findall(r"to: g13b-new@example\.com[\s\S]{0,200}?(\d{6})", log)
    assert codes_found, "新邮箱未收到验证码"
    code = codes_found[-1]
    # 错误验证码 400
    bad = client.post("/api/v1/settings/user/email/confirm",
                      json={"new_email": new_email, "code": "000000"})
    assert bad.status_code == 400
    # 正确验证码 → 更新邮箱
    ok = client.post("/api/v1/settings/user/email/confirm",
                     json={"new_email": new_email, "code": code})
    assert ok.status_code == 200 and ok.json()["email"] == new_email, ok.text
    assert db.q1("SELECT email FROM users WHERE id = ?", (uid,))["email"] == new_email
    # 设备绑定与隧道端口保持不变
    device_after = db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (uid,))
    assert device_after["id"] == device_before["id"]
    assert device_after["remote_port"] == device_before["remote_port"]
    assert device_after["revoked_at"] == 0
    assert tunnel.device_by_token(token)["id"] == device_before["id"]
    # 旧邮箱收到安全变更提醒
    time.sleep(0.2)
    log2 = (helpers.data_dir / "mail.log").read_text(encoding="utf-8")
    assert "to: g13b-old@example.com" in log2 and "登录邮箱已变更提醒" in log2


# ================================================================ 5) /login 与 /admin 分流 + 管理员密码
def test_root_redirects_to_login_and_login_is_code_only(client):
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 302 and resp.headers["location"] == "/login"
    login_html = client.get("/login").text
    assert 'name="code"' in login_html and 'name="email"' in login_html
    assert 'type="password"' not in login_html and 'name="password"' not in login_html


def test_admin_login_password_flow_and_non_admin_rejected(env, client, helpers, monkeypatch):
    _register(client, helpers, "g13b-admin@example.com")
    _make_admin("g13b-admin@example.com")
    uid = helpers.user_id("g13b-admin@example.com")
    admin.set_password(uid, "Admin1234")
    client.post("/logout", follow_redirects=False)
    # /admin 页面可达（独立账密登录页 + 忘记密码视图）
    page = client.get("/admin")
    assert page.status_code == 200
    html = page.text
    for marker in ('id="adminLoginForm"', 'id="adminEmail"', 'id="adminPassword"',
                   'id="btnAdminForgot"', 'id="adminForgotPanel"', 'id="forgotCodeBtn"',
                   'id="adminForgotForm"', "管理员入口", "/static/admin-auth.js?v="):
        assert marker in html, f"/admin 页面缺少 {marker}"
    # 非管理员账号被拒（且不泄露账号存在性）
    _register(client, helpers, "g13b-normal@example.com")
    normal_uid = helpers.user_id("g13b-normal@example.com")
    admin.set_password(normal_uid, "User12345")
    client.post("/logout", follow_redirects=False)
    resp = client.post("/admin/login", data={"email": "g13b-normal@example.com",
                                             "password": "User12345"},
                       follow_redirects=False)
    assert resp.status_code == 400
    assert "邮箱或密码不正确" in resp.text
    # 管理员正确密码 → 303 /app/status
    ok = client.post("/admin/login", data={"email": "g13b-admin@example.com",
                                           "password": "Admin1234"},
                     follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/app/status", ok.text
    # 已登录管理员访问 /admin 直接跳转 /app/status
    again = client.get("/admin", follow_redirects=False)
    assert again.status_code == 303 and again.headers["location"] == "/app/status"


def test_admin_forgot_password_reset_flow(env, client, helpers, monkeypatch):
    _register(client, helpers, "g13b-forgot@example.com")
    _make_admin("g13b-forgot@example.com")
    uid = helpers.user_id("g13b-forgot@example.com")
    admin.set_password(uid, "OldPass123")
    client.post("/logout", follow_redirects=False)
    # 发送重置码
    sent = client.post("/api/v1/admin/password/forgot/code",
                       json={"new_email": "g13b-forgot@example.com"})
    assert sent.status_code == 200 and sent.json()["ok"] is True
    log = (helpers.data_dir / "mail.log").read_text(encoding="utf-8")
    codes_found = re.findall(r"to: g13b-forgot@example\.com[\s\S]{0,200}?(\d{6})", log)
    assert codes_found
    code = codes_found[-1]
    # 弱密码被拒
    weak = client.post("/api/v1/admin/password/forgot/reset",
                       json={"new_email": "g13b-forgot@example.com", "code": code,
                             "new_password": "short"})
    assert weak.status_code == 400
    # 重新发码后正确重置（上面失败已消耗码）
    client.post("/api/v1/admin/password/forgot/code",
                json={"new_email": "g13b-forgot@example.com"})
    log = (helpers.data_dir / "mail.log").read_text(encoding="utf-8")
    codes_found = re.findall(r"to: g13b-forgot@example\.com[\s\S]{0,200}?(\d{6})", log)
    code = codes_found[-1]
    reset = client.post("/api/v1/admin/password/forgot/reset",
                        json={"new_email": "g13b-forgot@example.com", "code": code,
                              "new_password": "NewPass1234"})
    assert reset.status_code == 200 and reset.json()["reset"] is True, reset.text
    # 用新密码登录成功
    ok = client.post("/admin/login", data={"email": "g13b-forgot@example.com",
                                           "password": "NewPass1234"},
                     follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/app/status"


def test_admin_password_change_in_settings_and_db_beats_env(env, client, helpers, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "env-admin@example.com")
    monkeypatch.setenv("ADMIN_PASSWORD", "EnvPass1234")
    from sfa_web import config

    config.configure()
    _register(client, helpers, "g13b-chg@example.com")
    _make_admin("g13b-chg@example.com")
    uid = helpers.user_id("g13b-chg@example.com")
    admin.set_password(uid, "StartPass123")
    # 设置页管理员改密：旧密码错误 400
    bad = client.post("/api/v1/settings/user/password",
                      json={"old_password": "WrongPass999", "new_password": "NewPass1234"})
    assert bad.status_code == 400
    # 正确修改
    ok = client.post("/api/v1/settings/user/password",
                     json={"old_password": "StartPass123", "new_password": "NewPass1234"})
    assert ok.status_code == 200 and ok.json()["changed"] is True
    # 数据库已存在管理员密码 → ensure_default_admin 不被 .env 覆盖
    assert admin.ensure_default_admin() is False
    row = db.q1("SELECT password_hash FROM users WHERE id = ?", (uid,))
    assert security.verify_password(row["password_hash"], "NewPass1234") is True
    assert security.verify_password(row["password_hash"], "EnvPass1234") is False
    # 普通用户不能调用管理员改密接口
    _register(client, helpers, "g13b-chg-user@example.com")
    assert client.post("/api/v1/settings/user/password",
                       json={"old_password": "x", "new_password": "NewPass1234"}).status_code == 403


def test_default_admin_bootstrapped_from_env_when_db_has_no_admin_password(env, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "boot-admin@example.com")
    monkeypatch.setenv("ADMIN_PASSWORD", "BootPass1234")
    from sfa_web import config

    config.configure()
    assert admin.ensure_default_admin() is True
    row = db.q1("SELECT * FROM users WHERE email = ?", ("boot-admin@example.com",))
    assert row and row["role"] == "admin" and row["allowed_channel"] == "any"
    assert security.verify_password(row["password_hash"], "BootPass1234") is True
    # 幂等：已有管理员密码后不再覆盖
    assert admin.ensure_default_admin() is False
