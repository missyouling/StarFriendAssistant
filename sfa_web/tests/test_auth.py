"""注册、登录、邀请码、免责声明。"""
from __future__ import annotations

from sfa_web import db, features


def test_register_creates_user_device_and_session(client, helpers):
    response, invite = helpers.register(client, "a@example.com")
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/app"

    user = db.q1("SELECT * FROM users WHERE email = 'a@example.com'")
    assert user is not None
    assert user["role"] == "user"

    device = db.q1("SELECT * FROM devices WHERE user_id = ?", (user["id"],))
    assert device is not None
    assert device["remote_port"] == 10150
    assert device["local_ip"] == "127.0.0.1"
    assert device["hdc_port"] is None

    # Gate 9A：邀请码统一走 invite_codes（旧 invites 表数据在 v7 迁移时无损迁入）
    used = db.q1("SELECT * FROM invite_codes WHERE code = ?", (invite,))
    assert used["used_count"] == 1


def test_invite_is_single_use(client, helpers):
    _, invite = helpers.register(client, "b@example.com")
    code = helpers.code(client, "c@example.com")
    response = client.post(
        "/register",
        data={"email": "c@example.com", "code": code, "invite": invite, "agree": "on"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "邀请码已用完" in response.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'c@example.com'") is None


def test_register_rejects_wrong_code(client, helpers):
    invite = helpers.invite()
    helpers.code(client, "d@example.com")
    response = client.post(
        "/register",
        data={"email": "d@example.com", "code": "000000", "invite": invite, "agree": "on"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "验证码" in response.text


def test_register_requires_disclaimer(client, helpers):
    invite = helpers.invite()
    code = helpers.code(client, "e@example.com")
    response = client.post(
        "/register",
        data={"email": "e@example.com", "code": code, "invite": invite},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "免责声明" in response.text


def test_login_with_code_after_logout(client, helpers):
    helpers.register(client, "f@example.com")
    client.post("/logout", follow_redirects=False)

    code = helpers.code(client, "f@example.com", "login")
    response = client.post("/login", data={"email": "f@example.com", "code": code},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/app"


def test_logout_invalidates_session(client, helpers):
    helpers.register(client, "g@example.com")
    assert client.get("/app/onboarding", follow_redirects=False).status_code == 200
    client.post("/logout", follow_redirects=False)
    assert client.get("/app/onboarding", follow_redirects=False).status_code == 303


def test_console_page_hides_secret_material(client, helpers):
    helpers.register(client, "h@example.com")
    # 绑定设备后 /app/connect 兼容跳转到服务状态默认主页（内含二维码）
    client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket("h@example.com")})
    body = client.get("/app/connect").text
    assert "<svg" in body  # 二维码是服务端渲染的 SVG
    assert "sfa://bind/" not in body  # 票据不出现在可见文本里
    assert "auth.token" not in body
    assert "serverAddr" not in body
    assert "remote_port" not in body


def test_legacy_desktop_features_rejected():
    assert features.is_legacy_disabled("wol_pairing_done")
    assert features.is_legacy_disabled("push_kit_token")
    try:
        features.sanitize({"wol_enabled": True})
    except ValueError as exc:
        assert "停用" in str(exc)
    else:  # pragma: no cover - 明确失败比静默通过更好
        raise AssertionError("桌面端键应当被拒绝")


def test_feature_whitelist_drops_unknown_keys():
    cleaned = features.sanitize({"minutes": 30, "not_a_key": 1})
    assert cleaned == {"minutes": 30}
    assert features.sanitize({"click_interval_ms": 5})["click_interval_ms"] == 50