"""frps 回调：Login / NewProxy 两个算子。"""
from __future__ import annotations

import pytest


def _claim(client, helpers, email: str) -> dict:
    response, _ = helpers.register(client, email)
    assert response.status_code == 303, response.text
    claimed = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert claimed.status_code == 200, claimed.text
    return claimed.json()


def _login(client, user: str, secret: str):
    return client.post("/plugin/frps/auth", json={
        "op": "Login",
        "content": {"user": user, "metas": {"secret": secret}, "client_address": "10.0.0.9"},
    })


def test_login_accepts_correct_secret(client, helpers):
    data = _claim(client, helpers, "f1@example.com")
    response = _login(client, data["tunnel"]["user"], data["tunnel"]["secret"])
    assert response.status_code == 200
    assert response.json()["reject"] is False


def test_login_rejects_wrong_secret(client, helpers):
    data = _claim(client, helpers, "f2@example.com")
    response = _login(client, data["tunnel"]["user"], "not-the-secret")
    assert response.json()["reject"] is True
    assert "凭据" in response.json()["reject_reason"]


def test_login_rejects_unknown_user(client, helpers):
    response = _login(client, "u9999", "whatever")
    assert response.json()["reject"] is True
    assert "未知用户" in response.json()["reject_reason"]


def test_new_proxy_rejects_foreign_port(client, helpers):
    data = _claim(client, helpers, "f3@example.com")
    user = data["tunnel"]["user"]
    allowed_port = data["tunnel"]["remote_port"]

    ok = client.post("/plugin/frps/auth", json={
        "op": "NewProxy",
        "content": {"user": user, "proxy_name": "sfa", "proxy_type": "tcp",
                    "remote_port": allowed_port},
    })
    assert ok.json()["reject"] is False

    bad = client.post("/plugin/frps/auth", json={
        "op": "NewProxy",
        "content": {"user": user, "proxy_name": "sfa", "proxy_type": "tcp",
                    "remote_port": allowed_port + 1},
    })
    assert bad.json()["reject"] is True
    assert "端口" in bad.json()["reject_reason"]


def test_new_proxy_without_content_user_uses_metas(client, helpers):
    """frp 0.72 实测：NewProxy 的 content 可能没有 user，只有代理级 metadatas。"""
    data = _claim(client, helpers, "f4@example.com")
    port = data["tunnel"]["remote_port"]
    secret = data["tunnel"]["secret"]

    without_user = client.post("/plugin/frps/auth", json={
        "op": "NewProxy",
        "content": {"proxy_name": "sfa-phone", "proxy_type": "tcp",
                    "remote_port": port, "metas": {"user": data["tunnel"]["user"],
                                                   "secret": secret}},
    })
    assert without_user.json()["reject"] is False

    wrong_secret = client.post("/plugin/frps/auth", json={
        "op": "NewProxy",
        "content": {"proxy_name": "sfa-phone", "proxy_type": "tcp",
                    "remote_port": port, "metas": {"secret": "nope"}},
    })
    assert wrong_secret.json()["reject"] is True


def test_claim_exposes_proxy_metadatas(client, helpers):
    data = _claim(client, helpers, "f5@example.com")
    metas = data["tunnel"]["proxy_metadatas"]
    assert metas["user"] == data["tunnel"]["user"]
    assert metas["secret"] == data["tunnel"]["secret"]


def test_new_proxy_accepts_real_frp_0_72_payload(client, helpers):
    """按实测抓到的 frp 0.72 原始报文构造：NewProxy 的 user 是对象。"""
    data = _claim(client, helpers, "f6@example.com")
    user = data["tunnel"]["user"]
    secret = data["tunnel"]["secret"]
    payload = {
        "version": "0.1.0",
        "op": "NewProxy",
        "content": {
            "user": {"user": user, "metas": {"secret": secret}, "run_id": "abc123"},
            "proxy_name": f"{user}.sfa-phone",
            "proxy_type": "tcp",
            "metas": {"secret": secret, "user": user},
            "remote_port": data["tunnel"]["remote_port"],
        },
    }
    response = client.post("/plugin/frps/auth", json=payload)
    assert response.json()["reject"] is False

    from sfa_web import db

    rows = db.q("SELECT target, detail FROM audit_log WHERE action = 'frp.newproxy'")
    for row in rows:
        assert secret not in (row["target"] or "")
        assert secret not in (row["detail"] or "")


def test_other_ops_are_passed_through(client):
    response = client.post("/plugin/frps/auth", json={"op": "Ping", "content": {}})
    assert response.json()["reject"] is False


def test_plugin_rejects_non_loopback_callers(client, monkeypatch):
    """服务对公网监听 8100，插件路径必须只认本机来源。"""
    from sfa_web import config

    monkeypatch.setenv("SFA_PLUGIN_ALLOW_ANY", "0")
    config.configure()
    response = client.post("/plugin/frps/auth", json={"op": "Ping", "content": {}})
    assert response.status_code == 404


def test_plugin_token_is_enforced(client, monkeypatch):
    from sfa_web import config

    monkeypatch.setenv("SFA_FRP_PLUGIN_TOKEN", "shared-plugin-token")
    config.configure()

    denied = client.post("/plugin/frps/auth", json={"op": "Ping", "content": {}})
    assert denied.status_code == 403

    allowed = client.post("/plugin/frps/auth", json={"op": "Ping", "content": {}},
                          headers={"X-SFA-Plugin-Token": "shared-plugin-token"})
    assert allowed.status_code == 200
    assert allowed.json()["reject"] is False


@pytest.mark.parametrize("bad_body", ["not-json"])
def test_malformed_body_is_rejected(client, bad_body):
    response = client.post("/plugin/frps/auth", content=bad_body,
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert response.json()["reject"] is True