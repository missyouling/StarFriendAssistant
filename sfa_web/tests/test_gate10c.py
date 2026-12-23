"""Gate 10C：连接向导推倒重做 + 双通道互斥/100 名额 + 专属邀请码与裂变树 +
免责声明强同意/赞赏 + 防侵入加固（DB v9）。

覆盖：
  1. 状态页瘦身（移除扫码绑定，保留紧凑设备信息卡）与向导二维码迁移（未绑定展示 / 已绑定收起）；
  2. 双通道互斥：切换通道需二次确认，确认后轮换 tunnel_token 吊销旧凭证；
  3. 100 名额余量：app_quota_used / app_quota_limit，满额拒绝新 UDID；每账号限 1 个 UDID；
  4. 每人 1 枚专属邀请码自动签发、用完失效、裂变树查询与汇总；
  5. 注册强同意：未勾选 400，落库 disclaimer_version=v1.0 与 disclaimer_accepted_at；
  6. 限频 429 与审计；敏感字段静态加密 + 旧明文兼容；安全响应头。
"""
from __future__ import annotations

import re
from pathlib import Path

from sfa_web import admin, channels, crypto, db, scheduler, security, system_settings, tunnel

ROOT = Path(__file__).resolve().parents[2]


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


def _make_admin(email: str) -> None:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


def _bind_token(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


# ================================================================ 1) DB v9 与状态页/向导结构
def test_db_v9_migration_columns(env):
    assert db.SCHEMA_VERSION >= 14
    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
    user_cols = {r["name"] for r in db.q("PRAGMA table_info(users)")}
    assert {"active_channel", "disclaimer_accepted_at"} <= user_cols
    invite_cols = {r["name"] for r in db.q("PRAGMA table_info(invite_codes)")}
    assert {"owner_user_id", "used_by_user_id", "used_at", "source"} <= invite_cols


def test_status_page_slimmed_and_qr_moved_to_onboarding(client, helpers):
    _register(client, helpers, "g10c-status@example.com", bind=True)
    status_html = client.get("/app/status").text
    assert 'id="deviceInfoPanel"' in status_html
    assert 'id="qrBox"' not in status_html and 'class="qr-plate"' not in status_html
    for token in ("设备名称", "当前通道", "最近心跳", "穿透端口", "解除绑定", 'id="btnUnbind"'):
        assert token in status_html, f"状态页设备信息卡缺少 {token}"
    # 未绑定用户向导页原地展示二维码；已绑定用户收起且不留空白洞
    helpers.register(client, "g10c-onb-unbound@example.com")
    unbound = client.get("/app/onboarding").text
    assert 'id="bindQrBox"' in unbound and 'class="qr-plate"' in unbound
    assert 'id="bindStatus" hidden' in unbound
    # 绑定另一账号看已绑定态
    helpers.register(client, "g10c-onb-bound@example.com")
    client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket("g10c-onb-bound@example.com")})
    bound = client.get("/app/onboarding").text
    assert 'id="bindStatus"' in bound and 'id="bindStatus" hidden' not in bound
    assert 'id="bindQrBox" data-expires="0" hidden' in bound
    assert 'id="stepBindTitle">已绑定' in bound
    # 已绑定页面不渲染二维码 svg（qr-plate 为空壳且容器 hidden）
    assert "<svg" not in bound.split('id="bindQrBox"')[1].split("</div>\n\n")[0]
    # 解绑路由：二次确认后回到向导未绑定态
    resp = client.post("/app/unbind", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/app/onboarding"
    assert 'class="qr-plate"' in client.get("/app/onboarding").text


def test_onboarding_new_layout_and_channel_cards(client, helpers):
    helpers.register(client, "g10c-onb-layout@example.com")
    html = client.get("/app/onboarding").text
    for token in ('id="onboardingPrep"', "USB 数据线", "开启无线调试", "关闭锁屏密码",
                  'data-channel-tab="app"', 'data-channel-tab="frp"',
                  'id="quotaBadge"', "剩余 100 / 100", "扫码免配 · 音频/定位保活 · 无线推送升级",
                  "应用市场直装 · 粘贴 TOML 接入 · 无设备上限", "不限名额",
                  'id="channelAPanel"', 'id="channelBPanel"', 'id="bindQrBox"',
                  'id="panelPreflight"', 'data-confirm-unbind'):
        assert token in html, f"向导页缺少 {token}"
    # 去 AI 味：旧冗余文案已删除
    for gone in ("前往服务状态扫码", "服务端未配置下载链接", "提交后服务端会把设备加入调试",
                 "当前服务端未配置 AGC 自动签发凭证"):
        assert gone not in html, f"向导页仍残留旧文案 {gone}"
    assert 'id="btnToStatus"' not in html
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    js = _static("onboarding.js")
    for token in ("data-channel-tab", "data-channel-panel", "need_confirm", "confirm_switch",
                  "sfa_channel_tab", "bindQrBox", "app_quota_left"):
        assert token in js, f"onboarding.js 缺少 {token}"
    assert "Math.random" not in js


# ================================================================ 2) 双通道互斥
def test_channel_switch_requires_confirm_and_rotates_token(client, helpers):
    token = _bind_token(client, helpers, "g10c-switch@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    user_id = db.q1("SELECT id FROM users WHERE email = 'g10c-switch@example.com'")["id"]
    # Gate 10H：扫码 claim 后通道归属为 app；从 app 切到 frp 需 confirm_switch
    assert channels.channel_of(user_id) == "app"
    need = client.get("/api/v1/link/frp-toml?local_port=42555", headers=headers)
    assert need.status_code == 409 and need.json()["need_confirm"] is True
    first = client.get("/api/v1/link/frp-toml?local_port=42555&confirm_switch=true", headers=headers)
    assert first.status_code == 200, first.text
    assert channels.channel_of(user_id) == "frp"
    old_token = tunnel.tunnel_token_of(tunnel.device_for(user_id))
    # 已用 frp 通道去提交 UDID（切 app）→ 409 need_confirm，不轮换 token
    udid = "a" * 64
    resp = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": udid})
    assert resp.status_code == 409
    body = resp.json()
    assert body["ok"] is False and body["need_confirm"] is True
    assert tunnel.tunnel_token_of(tunnel.device_for(user_id)) == old_token
    # 确认后轮换 tunnel_token，旧 token 失效，active_channel 切到 app
    ok = client.post("/api/v1/onboarding/udid", headers=headers,
                     json={"udid": udid, "confirm_switch": True})
    assert ok.status_code == 200, ok.text
    new_token = tunnel.tunnel_token_of(tunnel.device_for(user_id))
    assert new_token and new_token != old_token
    assert channels.channel_of(user_id) == "app"
    # 旧 tunnel_token 无法再通过 frps Login
    old_login = client.post("/internal/frp-auth", json={
        "op": "Login", "content": {"user": f"u{user_id}",
                                   "metas": {"token": old_token},
                                   "client_address": "10.8.8.8"}})
    assert old_login.json()["reject"] is True
    # 反向：已用 app 通道生成 frp TOML 需 confirm
    again = client.get("/api/v1/link/frp-toml?local_port=42555", headers=headers)
    assert again.status_code == 409 and again.json()["need_confirm"] is True
    confirmed = client.get("/api/v1/link/frp-toml?local_port=42555&confirm_switch=true",
                           headers=headers)
    assert confirmed.status_code == 200, confirmed.text
    assert channels.channel_of(user_id) == "frp"
    assert tunnel.tunnel_token_of(tunnel.device_for(user_id)) != new_token


# ================================================================ 3) 100 名额与每账号 1 UDID
def test_app_quota_100_and_full_rejection(client, helpers, monkeypatch):
    token = _bind_token(client, helpers, "g10c-quota@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    status = client.get("/api/v1/onboarding/status", headers=headers).json()
    assert status["app_quota_limit"] == 100
    assert status["app_quota_used"] == 0 and status["app_quota_left"] == 100
    # 模拟已用 100 个不同 UDID
    stamp = db.now()
    for i in range(100):
        db.ex("INSERT INTO sign_requests(user_id, device_id, udid, status, message, created_at,"
              " updated_at) VALUES (?,?,?,?,?,?,?)",
              (90000 + i, 0, f"{i:064x}", "queued_manual", "", stamp, stamp))
    status = client.get("/api/v1/onboarding/status", headers=headers).json()
    assert status["app_quota_used"] == 100 and status["app_quota_left"] == 0
    resp = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": "f" * 64})
    assert resp.status_code == 409
    assert "名额已满" in resp.json()["msg"] and "通道 B" in resp.json()["msg"]
    # 页面默认引导切至通道 B
    page = client.get("/app/onboarding").text
    assert 'data-default-channel="frp"' in page
    assert 'id="quotaBadge">剩余 0 / 100' in page
    assert 'id="channelAFull" hidden' not in page.split('id="channelAFull"')[1][:40]
    monkeypatch.setattr(scheduler, "_default", scheduler.get_scheduler())


def test_one_udid_per_account(client, helpers):
    token = _bind_token(client, helpers, "g10c-oneudid@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    first = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": "b" * 64})
    assert first.status_code == 200, first.text
    second = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": "c" * 64})
    assert second.status_code == 409
    assert "只能登记 1 个 UDID" in second.json()["msg"]
    # 重复同一 UDID 幂等
    same = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": "b" * 64})
    assert same.status_code == 200 and same.json()["idempotent"] is True


# ================================================================ 4) 专属邀请码与裂变树
def test_personal_invite_auto_issued_and_single_use(client, helpers):
    _register(client, helpers, "g10c-owner@example.com")
    owner_id = db.q1("SELECT id FROM users WHERE email = 'g10c-owner@example.com'")["id"]
    # 注册时已自动签发 1 枚一次性专属邀请码
    invite = admin.personal_invite(owner_id)
    assert invite["code"] and invite["source"] == "user_personal"
    assert invite["owner_user_id"] == owner_id
    assert invite["max_uses"] == 1 and invite["used_count"] == 0
    assert invite["status"] == "active" and invite["status_label"] == "未使用"
    # 懒签发幂等：多次调用同一枚
    assert admin.personal_invite(owner_id)["code"] == invite["code"]
    # 设置接口返回专属邀请码
    body = client.get("/api/v1/settings/user").json()
    assert body["personal_invite"]["code"] == invite["code"]
    # 用掉它
    email = "g10c-friend@example.com"
    code = helpers.code(client, email, "register")
    resp = client.post("/register", data={"email": email, "code": code,
                                          "invite": invite["code"], "agree": "on"},
                       follow_redirects=False)
    assert resp.status_code == 303, resp.text
    used = admin.personal_invite(owner_id)
    assert used["status"] == "used" and used["used_count"] == 1
    assert used["used_by_user_id"] == db.q1(
        "SELECT id FROM users WHERE email = ?", (email,))["id"]
    assert email in used["status_label"]
    # 用完即失效：另一人再用同一码被拒
    code2 = helpers.code(client, "g10c-other@example.com", "register")
    again = client.post("/register", data={"email": "g10c-other@example.com", "code": code2,
                                           "invite": invite["code"], "agree": "on"},
                        follow_redirects=False)
    assert again.status_code == 400 and "已用完" in again.text


def test_invite_tree_and_summary(client, helpers):
    _register(client, helpers, "g10c-tree@example.com")
    _make_admin("g10c-tree@example.com")
    owner_id = db.q1("SELECT id FROM users WHERE email = 'g10c-tree@example.com'")["id"]
    invite = admin.personal_invite(owner_id)["code"]
    email = "g10c-tree-child@example.com"
    code = helpers.code(client, email, "register")
    client.post("/register", data={"email": email, "code": code, "invite": invite,
                                   "agree": "on"}, follow_redirects=False)
    # 登录回管理员查看裂变树（Gate 14B：管理员已隔离 /login，测试直接签发会话）
    client.post("/logout", follow_redirects=False)
    helpers.login_as(client, "g10c-tree@example.com")
    resp = client.get("/api/v1/admin/invites").json()
    assert resp["ok"] is True
    summary = resp["summary"]
    assert summary["total"] >= 2 and summary["used"] >= 1
    tree = resp["tree"]
    root = next(item for item in tree if item["owner_id"] == owner_id)
    assert root["invitee_count"] == 1
    child = root["invitees"][0]
    assert child["email"] == email
    assert child["registered_at"] > 0
    assert child["channel"] in ("", "app", "frp")
    # 状态筛选
    used_only = client.get("/api/v1/admin/invites?status=used").json()["items"]
    assert all(item["status"] == "used" for item in used_only)
    # 前端裂变树/汇总/筛选钩子（Gate 14C：节点式裂变树迁至 /app/users 独立页）
    # Gate 17A：邀请码管理迁至独立页 /app/invites
    html = client.get("/app/invites").text
    for token in ('id="inviteSummary"', 'data-inv-kpi="active"', 'id="inviteKpiGrid"'):
        assert token in html, f"邀请码页缺少 {token}"
    # Gate 16B：我的专属邀请码迁至服务状态页「设备信息」胶囊（设置页不再渲染）
    assert 'id="personalInviteCard"' not in html
    status_html = client.get("/app/status").text
    assert 'id="deviceInviteBtn"' in status_html
    users_html = client.get("/app/users").text
    for token in ('id="userTree"', 'id="usersTable"', 'id="userDrawer"'):
        assert token in users_html, f"用户管理独立页缺少 {token}"
    invites_js = _static("invites.js")
    for token in ("paintSummary", "applyInviteFilter"):
        assert token in invites_js, f"invites.js 缺少 {token}"
    js = _static("settings.js")
    for token in ("paintPersonalInvite", "personalInviteCode"):
        assert token in js, f"settings.js 缺少 {token}"
    assert "paintFissionTree" not in js and "paintFissionTree" not in invites_js


# ================================================================ 5) 注册强同意与赞赏
def test_register_requires_checked_disclaimer_and_records_version(client, helpers):
    invite = admin.new_invite()
    email = "g10c-agree@example.com"
    code = helpers.code(client, email, "register")
    page = client.get("/register").text
    assert 'name="agree"' in page and 'id="agreeBox"' in page
    # 默认未勾选（无 checked 属性）
    agree_tag = re.search(r'<input[^>]*name="agree"[^>]*>', page).group(0)
    assert "checked" not in agree_tag
    assert 'id="disclaimerModal"' in page and "开源致谢" in page
    assert "https://github.com/weiv123/StarFriendAssistant" in page
    # 未勾选 -> 400
    resp = client.post("/register", data={"email": email, "code": code, "invite": invite},
                       follow_redirects=False)
    assert resp.status_code == 400 and "免责声明" in resp.text
    assert db.q1("SELECT 1 FROM users WHERE email = ?", (email,)) is None
    # 勾选 -> 成功，落库版本 v1.0 与时间戳
    ok = client.post("/register", data={"email": email, "code": code, "invite": invite,
                                        "agree": "on"}, follow_redirects=False)
    assert ok.status_code == 303, ok.text
    row = db.q1("SELECT * FROM users WHERE email = ?", (email,))
    assert row["disclaimer_version"] == "v1.0"
    assert row["disclaimer_accepted_at"] > 0 and row["disclaimer_at"] > 0
    # 免责声明 7 条要点
    body = _template("_disclaimer_body.html")
    for token in ("高权限远程控制", "仅限本人合法持有设备", "云端视觉模型", "烧屏风险",
                  "流量费用", "免费公益", "排队延迟", "第三方应用规则", "开源致谢",
                  "github.com/weiv123/StarFriendAssistant"):
        assert token in body, f"免责声明缺少 {token}"


def test_donate_entry_hidden_until_configured(client, helpers):
    _register(client, helpers, "g10c-donate@example.com")
    _make_admin("g10c-donate@example.com")
    assert 'id="btnDonateOpen"' not in client.get("/app/status").text
    system_settings.update({"donate_qr_url": "https://example.com/donate.png"})
    html = client.get("/app/status").text
    assert 'id="btnDonateOpen"' in html and 'id="donateModal"' in html
    assert "纯自愿用于分摊服务器成本" in html
    assert "与账号名额、通道权限、排队优先级完全无关" in html
    assert 'id="a-donate-url"' in client.get("/app/settings").text


def test_code_mail_embeds_risk_notice(client, helpers, env):
    helpers.code(client, "g10c-mail@example.com", "register")
    log = (env / "mail.log").read_text(encoding="utf-8")
    assert "风险提示" in log and "/disclaimer" in log


# ================================================================ 6) 防侵入加固
def test_rate_limit_returns_429_and_audits(client, helpers):
    # 注册管理员（此时限频窗口干净）
    _register(client, helpers, "g10c-rl-admin@example.com")
    _make_admin("g10c-rl-admin@example.com")
    security.account_limiter.reset()
    # 管理员写接口限频：60 次/分钟
    last = None
    for _i in range(61):
        last = client.post("/api/v1/admin/invites", json={"count": 1, "max_uses": 1, "days": 1})
        if last.status_code == 429:
            break
    assert last is not None and last.status_code == 429
    row = db.q1("SELECT * FROM audit_log WHERE action = 'rate_limited' ORDER BY id DESC LIMIT 1")
    assert row is not None and row["target"] == "admin-write"
    # 发验证码限频：同一 IP 10 次/10 分钟
    security.account_limiter.reset()
    statuses = []
    for i in range(11):
        r = client.post("/api/v1/email-code",
                        json={"email": f"g10c-rl{i}@example.com", "purpose": "login"})
        statuses.append(r.status_code)
    assert 429 in statuses, statuses
    row2 = db.q1("SELECT * FROM audit_log WHERE action = 'rate_limited' ORDER BY id DESC LIMIT 1")
    assert row2 is not None and row2["target"] == "email-code"


def test_sensitive_fields_encrypted_and_legacy_plaintext_compatible(env):
    crypto.reset_cache()
    # 旧明文写入（模拟历史数据）
    db.ex("INSERT OR REPLACE INTO system_settings(key, value, updated_by, updated_at)"
          " VALUES ('vlm_api_key', 'sk-legacy-plain', 'admin', 1)")
    assert system_settings.effective()["vlm_api_key"] == "sk-legacy-plain"
    # 新写入自动升级为密文
    system_settings.update({"vlm_api_key": "sk-new-secret"})
    raw = db.q1("SELECT value FROM system_settings WHERE key = 'vlm_api_key'")["value"]
    assert raw.startswith(crypto.PREFIX) and "sk-new-secret" not in raw
    assert system_settings.effective()["vlm_api_key"] == "sk-new-secret"
    assert system_settings.public_safe()["vlm_api_key_masked"] == "sk-****cret"
    # SMTP 密码同样加密
    system_settings.update({"smtp_password": "smtp-secret-pass"})
    raw_pw = db.q1("SELECT value FROM system_settings WHERE key = 'smtp_password'")["value"]
    assert raw_pw.startswith(crypto.PREFIX) and "smtp-secret-pass" not in raw_pw
    assert system_settings.smtp_settings()["password"] == "smtp-secret-pass"
    # tunnel_token 明文落库为密文，读取透明解密
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('g10c-enc@example.com', 0)"))
    tunnel.allocate_port(user_id)
    token = tunnel.reset_tunnel_token(user_id)
    raw_token = db.q1("SELECT tunnel_token_plain FROM devices WHERE user_id = ?",
                      (user_id,))["tunnel_token_plain"]
    assert raw_token.startswith(crypto.PREFIX) and token not in raw_token
    assert tunnel.tunnel_token_of(tunnel.device_for(user_id)) == token
    # 旧明文 tunnel_token 仍可读取
    db.ex("UPDATE devices SET tunnel_token_plain = 'sfat_legacy_plain' WHERE user_id = ?",
          (user_id,))
    assert tunnel.tunnel_token_of(tunnel.device_for(user_id)) == "sfat_legacy_plain"
    # 密文损坏返回空串不抛错
    assert crypto.decrypt(crypto.PREFIX + "bad") == ""


def test_security_headers_present(client):
    resp = client.get("/login")
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "same-origin"
    csp = resp.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp and "img-src 'self' data:" in csp
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp


def test_settings_copy_de_ai(client, helpers):
    _register(client, helpers, "g10c-copy@example.com")
    _make_admin("g10c-copy@example.com")
    html = client.get("/app/settings").text
    for gone in ("仅自己可见，便于区分用途", "所有修改自动保存", "仍受 CPU/内存安全水位保护",
                 "范围 1024~65535，默认 42555", "关闭后注册页隐藏表单"):
        assert gone not in html, f"设置页仍残留冗余文案 {gone}"
