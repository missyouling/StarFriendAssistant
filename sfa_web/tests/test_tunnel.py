"""绑定票据、设备凭据、端口池。"""
from __future__ import annotations

import pytest
from sfa_web import db, security, tunnel


def _new_user(email: str) -> int:
    return int(db.ex(
        "INSERT INTO users(email, created_at) VALUES (?, ?)", (email, db.now())
    ))


def test_claim_once_only(client, helpers):
    helpers.register(client, "t1@example.com")
    ticket = helpers.ticket("t1@example.com")

    first = client.post("/api/v1/bind/claim", json={"ticket": ticket})
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["ok"] is True
    assert payload["device_token"].startswith(security.DEVICE_PREFIX)
    assert payload["tunnel"]["mode"] == "plugin"
    assert payload["tunnel"]["remote_port"] == 10150
    assert payload["tunnel"]["secret"]
    assert payload["tunnel"]["token"] is None

    second = client.post("/api/v1/bind/claim", json={"ticket": ticket})
    assert second.status_code == 400
    assert second.json()["ok"] is False


def test_claim_rotates_device_token(client, helpers):
    helpers.register(client, "t2@example.com")
    token_a = client.post("/api/v1/bind/claim",
                          json={"ticket": helpers.ticket("t2@example.com")}).json()["device_token"]
    token_b = client.post("/api/v1/bind/claim",
                          json={"ticket": helpers.ticket("t2@example.com")}).json()["device_token"]

    assert token_a != token_b
    assert tunnel.device_by_token(token_a) is None
    assert tunnel.device_by_token(token_b) is not None


def test_expired_ticket_rejected(client, helpers):
    helpers.register(client, "t3@example.com")
    ticket = helpers.ticket("t3@example.com")
    db.ex("UPDATE tickets SET expires_at = ? WHERE ticket_hash = ?",
          (db.now() - 5, security.digest(ticket)))
    response = client.post("/api/v1/bind/claim", json={"ticket": ticket})
    assert response.status_code == 400
    assert "过期" in response.json()["msg"]


def test_port_pool_exhaustion_blocks_registration(client, helpers):
    for index in range(3):
        response, _ = helpers.register(client, f"p{index}@example.com")
        assert response.status_code == 303

    code = helpers.code(client, "p9@example.com")
    response = client.post(
        "/register",
        data={"email": "p9@example.com", "code": code, "invite": helpers.invite(), "agree": "on"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "端口池" in response.text
    assert db.q1("SELECT 1 FROM users WHERE email = 'p9@example.com'") is None


def test_allocate_port_is_stable_per_user(env):
    user_id = _new_user("stable@example.com")
    first = tunnel.allocate_port(user_id)
    second = tunnel.allocate_port(user_id)
    assert first["remote_port"] == second["remote_port"]


def test_revoke_frees_port(env):
    user_id = _new_user("revoke@example.com")
    device = tunnel.allocate_port(user_id)
    assert tunnel.free_port_count() == 2
    assert tunnel.revoke_device(user_id) is True
    row = db.q1("SELECT * FROM devices WHERE id = ?", (device["id"],))
    assert row["revoked_at"] > 0
    assert tunnel.free_port_count() == 3


def test_link_status_unbound(env):
    user_id = _new_user("nobody@example.com")
    assert tunnel.link_status(user_id)["state"] == "unbound"


def test_online_probe_returns_false_for_closed_port(env):
    assert tunnel.online(1) is False


def test_plugin_mode_carries_global_token_when_frps_keeps_one(env, monkeypatch):
    """实测：frps 的 auth.token 与 httpPlugins 叠加，客户端两样都要带。"""
    from sfa_web import config

    monkeypatch.setenv("SFA_FRP_AUTH_MODE", "plugin")
    monkeypatch.setenv("SFA_FRP_TOKEN", "global-shared-token")
    monkeypatch.setenv("SFA_FRP_TLS_FORCE", "1")
    config.configure()
    user_id = _new_user("both@example.com")
    device = tunnel.allocate_port(user_id)
    params = tunnel.frp_params(device, "device-secret")
    assert params["mode"] == "plugin"
    assert params["secret"] == "device-secret"
    assert params["token"] == "global-shared-token"
    assert params["tls"] is True
    assert params["proxy_metadatas"]["user"] == device["frp_user"]


def test_legacy_mode_returns_global_token(env, monkeypatch):
    from sfa_web import config

    monkeypatch.setenv("SFA_FRP_AUTH_MODE", "legacy")
    monkeypatch.setenv("SFA_FRP_TOKEN", "global-shared-token")
    config.configure()
    user_id = _new_user("legacy@example.com")
    device = tunnel.allocate_port(user_id)
    params = tunnel.frp_params(device, "device-secret")
    assert params["mode"] == "legacy"
    assert params["token"] == "global-shared-token"
    assert params["secret"] is None


@pytest.mark.parametrize("ticket", ["", "short", "x" * 40])
def test_claim_rejects_bad_ticket(env, ticket):
    with pytest.raises(tunnel.TunnelError):
        tunnel.claim(ticket)