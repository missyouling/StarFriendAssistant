"""device_config 乐观锁与事件流单测。"""
from __future__ import annotations

import pytest
from sfa_web import config_store


def _device(conn, user_id: int = 1, port: int = 10002) -> int:
    # token_hash / frp_user / remote_port 都是 UNIQUE，测试里必须各自不同
    cur = conn.execute(
        "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
        " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (user_id, "test", "harmony", f"th{user_id}", f"sh{user_id}",
         f"u{user_id}", port, 1),
    )
    return int(cur.lastrowid)


@pytest.fixture()
def device_id(env):
    from sfa_web import db
    with db.tx() as conn:
        return _device(conn)


def test_get_missing_returns_revision_zero(device_id):
    rec = config_store.get(device_id, "farm", {"enabled": False})
    assert rec.revision == 0
    assert rec.value == {"enabled": False}
    assert rec.updated_by == ""


def test_put_creates_revision_one(device_id):
    rec = config_store.put(device_id, "farm", {"enabled": True}, expected_revision=0)
    assert rec.revision == 1
    assert rec.value == {"enabled": True}
    assert rec.updated_by == "system"


def test_put_increments_revision(device_id):
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    rec = config_store.put(device_id, "farm", {"a": 2}, expected_revision=1)
    assert rec.revision == 2
    assert config_store.get(device_id, "farm").value == {"a": 2}


def test_stale_revision_merges_last_write_wins(device_id):
    """Gate 7B：Web 与 App 平等，旧 revision 不再 409，字段级合并 + 最后写入生效。"""
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    config_store.put(device_id, "farm", {"a": 2, "b": 1}, expected_revision=1)
    # 拿着旧 revision 提交：不抛错，只合并本次字段，a 以最后写入为准，b 保留
    rec = config_store.put(device_id, "farm", {"a": 3}, expected_revision=1)
    assert rec.revision == 3
    assert rec.value == {"a": 3, "b": 1}
    assert config_store.get(device_id, "farm").value == {"a": 3, "b": 1}


def test_strict_conflict_still_available_when_requested(device_id):
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    config_store.put(device_id, "farm", {"a": 2}, expected_revision=1)
    with pytest.raises(config_store.ConfigConflict) as exc:
        config_store.put(device_id, "farm", {"a": 3}, expected_revision=1,
                         win_on_conflict=False)
    assert exc.value.current_revision == 2


def test_force_write_ignores_revision(device_id):
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    rec = config_store.put(device_id, "farm", {"a": 9}, expected_revision=None)
    assert rec.revision == 2


def test_modules_are_isolated(device_id):
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    config_store.put(device_id, "friend", {"b": 2}, expected_revision=0)
    assert config_store.get(device_id, "farm").value == {"a": 1}
    assert config_store.get(device_id, "friend").value == {"b": 2}


def test_devices_are_isolated(env):
    from sfa_web import db
    with db.tx() as conn:
        d1 = _device(conn, 1)
        d2 = _device(conn, 2, port=10003)
    config_store.put(d1, "farm", {"v": "one"}, expected_revision=0)
    config_store.put(d2, "farm", {"v": "two"}, expected_revision=0)
    assert config_store.get(d1, "farm").value == {"v": "one"}
    assert config_store.get(d2, "farm").value == {"v": "two"}


def test_events_recorded_and_ordered(device_id):
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0, source="web")
    config_store.put(device_id, "farm", {"a": 2}, expected_revision=1, source="app")
    events = config_store.events_since(device_id, 0)
    assert len(events) == 2
    assert [e["revision"] for e in events] == [1, 2]
    assert [e["source"] for e in events] == ["web", "app"]
    assert events[0]["id"] < events[1]["id"]


def test_events_since_cursor(device_id):
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    config_store.put(device_id, "farm", {"a": 2}, expected_revision=1)
    first = config_store.events_since(device_id, 0)
    later = config_store.events_since(device_id, first[0]["id"])
    assert len(later) == 1
    assert later[0]["revision"] == 2


def test_latest_event_id(device_id):
    assert config_store.latest_event_id(device_id) == 0
    config_store.put(device_id, "farm", {"a": 1}, expected_revision=0)
    eid = config_store.latest_event_id(device_id)
    assert eid > 0
    assert eid == config_store.events_since(device_id, 0)[-1]["id"]


def test_non_dict_json_is_normalized(device_id):
    """历史脏数据（数组/字符串）读出时必须归一为 {}，不能让上层崩。"""
    from sfa_web import db
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO device_config (device_id, module, value_json, revision,"
            " updated_by, updated_at) VALUES (?,?,?,?,?,?)",
            (device_id, "farm", "[1,2,3]", 1, "x", 1),
        )
    assert config_store.get(device_id, "farm").value == {}
