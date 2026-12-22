"""极速热修：GET /app/status 500（设备吊销后 allocate_port 撞全表 UNIQUE）。

复现真实 VPS 数据库状态：
  - devices.remote_port / frp_user 旧 schema 为全表 UNIQUE；
  - 账号设备被吊销后，旧行仍占着端口与 frp_user；
  - /app/status 对无活动设备的账号调用 allocate_port → IntegrityError → 500。
"""
from __future__ import annotations

import sqlite3

from sfa_web import db, tunnel


# ================================================================ 1) 真实线上状态：吊销 KICKED_OUT → 200 + 二维码
def test_status_after_revoked_kicked_out_device_returns_200_and_reallocates(client, helpers):
    email = "status500-revoked@example.com"
    helpers.register(client, email)
    user_id = helpers.user_id(email)
    claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert claim.status_code == 200, claim.text
    old = db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,))
    assert old is not None

    # 复现线上：唯一设备已被吊销（KICKED_OUT），没有活动设备，旧行仍占端口与 frp_user
    db.ex(
        "UPDATE devices SET revoked_at = ?, revoked_reason = 'KICKED_OUT',"
        " tunnel_token_hash = '', tunnel_token_plain = '' WHERE id = ?",
        (db.now(), old["id"]),
    )
    assert db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,)) is None

    resp = client.get("/app/status", follow_redirects=False)
    assert resp.status_code == 200, resp.text[:500]
    body = resp.text
    assert 'id="deviceInfoPanel"' in body
    assert "未绑定" in body and "等待扫码绑定" in body

    active = db.q1("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,))
    assert active is not None and active["id"] != old["id"]
    # 新活动设备可复用旧吊销行的端口与 frp_user（部分唯一索引仅约束活动行）
    assert active["remote_port"] == old["remote_port"]
    assert active["frp_user"] == old["frp_user"]
    # 旧吊销行保留用于审计/顶号追踪
    assert db.q1("SELECT 1 FROM devices WHERE id = ?", (old["id"],)) is not None

    # 页面二维码对应的票据必须真的能绑定
    again = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert again.status_code == 200, again.text
    after = client.get("/app/status")
    assert after.status_code == 200
    assert "已绑定" in after.text


# ================================================================ 2) /app/reconnect 连续重置不再 500
def test_reconnect_route_repeated_resets_stay_200(client, helpers):
    email = "status500-reconnect@example.com"
    helpers.register(client, email)
    user_id = helpers.user_id(email)
    first = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert first.status_code == 200
    first_token = first.json()["device_token"]

    for index in range(2):
        resp = client.post("/app/reconnect", follow_redirects=False)
        assert resp.status_code == 303, f"第 {index + 1} 次重置失败：{resp.status_code}"
        assert resp.headers["location"] == "/app/status"
        page = client.get("/app/status", follow_redirects=False)
        assert page.status_code == 200
        assert 'id="deviceInfoPanel"' in page.text

    rows = db.q("SELECT * FROM devices WHERE user_id = ? ORDER BY id", (user_id,))
    assert len(rows) == 3
    assert len([row for row in rows if row["revoked_at"] == 0]) == 1
    # 旧设备令牌已失效
    assert tunnel.device_by_token(first_token) is None


# ================================================================ 3) 分配失败 / 空字段也必须 200
def test_status_returns_200_with_qr_when_device_allocation_fails(client, helpers, monkeypatch):
    email = "status500-pool@example.com"
    helpers.register(client, email)
    user_id = helpers.user_id(email)
    db.ex(
        "UPDATE devices SET revoked_at = ?, revoked_reason = 'KICKED_OUT'"
        " WHERE user_id = ? AND revoked_at = 0",
        (db.now(), user_id),
    )

    def boom(user_id, **kwargs):
        raise tunnel.TunnelError("穿透端口池已用完，请联系管理员扩容")

    monkeypatch.setattr(tunnel, "allocate_port", boom)
    resp = client.get("/app/status", follow_redirects=False)
    assert resp.status_code == 200
    body = resp.text
    assert 'id="deviceInfoPanel"' in body
    assert 'id="deviceError"' in body
    assert "穿透端口池已用完" in body
    # 空设备也不能把模板打崩：设备名称与端口有兜底展示
    assert "我的手机" in body
    assert "—" in body


def test_status_renders_with_empty_device_fields(client, helpers):
    email = "status500-empty@example.com"
    helpers.register(client, email)
    user_id = helpers.user_id(email)
    db.ex(
        "UPDATE devices SET name = '', remote_port = 0, last_seen_at = 0"
        " WHERE user_id = ? AND revoked_at = 0",
        (user_id,),
    )
    resp = client.get("/app/status", follow_redirects=False)
    assert resp.status_code == 200
    assert 'id="deviceInfoPanel"' in resp.text
    assert "我的手机" in resp.text
    assert "—" in resp.text


# ================================================================ 4) v5 schema → v6 迁移（真实旧库结构）
def test_v5_devices_global_unique_migrates_to_active_partial_indexes(tmp_path, monkeypatch):
    db_path = tmp_path / "sfa.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE devices (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            name         TEXT    NOT NULL DEFAULT '我的手机',
            platform     TEXT    NOT NULL DEFAULT 'android',
            token_hash   TEXT    NOT NULL UNIQUE,
            secret_hash  TEXT    NOT NULL,
            frp_user     TEXT    NOT NULL UNIQUE,
            remote_port  INTEGER NOT NULL UNIQUE,
            local_ip     TEXT    NOT NULL DEFAULT '127.0.0.1',
            hdc_port     INTEGER,
            last_seen_at INTEGER NOT NULL DEFAULT 0,
            total_online_seconds INTEGER NOT NULL DEFAULT 0,
            total_down_bytes     INTEGER NOT NULL DEFAULT 0,
            app_version_code     INTEGER NOT NULL DEFAULT 0,
            app_version_name     TEXT    NOT NULL DEFAULT '',
            tunnel_token_hash    TEXT    NOT NULL DEFAULT '',
            tunnel_token_plain   TEXT    NOT NULL DEFAULT '',
            revoked_reason       TEXT    NOT NULL DEFAULT '',
            rebind_count         INTEGER NOT NULL DEFAULT 0,
            rebind_window_at     INTEGER NOT NULL DEFAULT 0,
            revoked_at   INTEGER NOT NULL DEFAULT 0,
            created_at   INTEGER NOT NULL
        );
        INSERT INTO devices(user_id, name, platform, token_hash, secret_hash, frp_user,
                            remote_port, revoked_at, created_at)
        VALUES (1, '我的手机', 'android', 'oldrevokedhash', 's1', 'u1', 10002, 1797587025, 1797310513),
               (2, 'Mate80', 'harmony', 'activehash', 's2', 'u2', 10199, 0, 1797413504);
        PRAGMA user_version = 5;
        """
    )
    conn.close()

    monkeypatch.setenv("SFA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SFA_DB", str(db_path))
    monkeypatch.setenv("SFA_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("SFA_FRP_PORT_START", "10002")
    monkeypatch.setenv("SFA_FRP_PORT_END", "10050")
    from sfa_web import config

    config.configure()
    db.init()
    db.init()  # 幂等

    assert db.q1("PRAGMA user_version")["user_version"] == db.SCHEMA_VERSION
    rows = db.q("SELECT * FROM devices ORDER BY id")
    assert [row["id"] for row in rows] == [1, 2]
    assert rows[0]["remote_port"] == 10002 and rows[0]["revoked_at"] > 0

    raw = sqlite3.connect(db_path)
    try:
        assert not db._has_global_unique(raw, "devices", ("frp_user",))
        assert not db._has_global_unique(raw, "devices", ("remote_port",))
        names = {row[1] for row in raw.execute("PRAGMA index_list(devices)")}
        assert {
            "devices_one_active_per_user",
            "devices_active_frp_user",
            "devices_active_remote_port",
        } <= names
    finally:
        raw.close()

    # 吊销过的账号可以重新分配（复用旧行的端口与 frp_user），且可反复重置
    fresh = tunnel.allocate_port(1)
    assert fresh["id"] > 2
    assert fresh["frp_user"] == "u1" and fresh["remote_port"] == 10002
    assert tunnel.revoke_device(1) is True
    again = tunnel.allocate_port(1)
    assert again["id"] > fresh["id"] and again["revoked_at"] == 0
