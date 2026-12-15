"""极简 SQLite 数据层（WAL + 行工厂），够用不引入 ORM。"""
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    casdoor_sub   TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    node_name  TEXT NOT NULL,
    node_ip    TEXT,
    hdc_port   INTEGER,
    key_id     TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE(user_id, node_name)
);
CREATE TABLE IF NOT EXISTS wg_peers (
    user_id    INTEGER PRIMARY KEY,
    priv       TEXT NOT NULL,
    pub        TEXT NOT NULL,
    ip         TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_keys (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    key_id     TEXT,
    key_text   TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS frp_ports (
    user_id     INTEGER PRIMARY KEY,
    remote_port INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS user_friends (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    friend_id  TEXT NOT NULL,
    note       TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE(user_id, friend_id)
);
CREATE TABLE IF NOT EXISTS friend_pool (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    friend_id  TEXT UNIQUE NOT NULL,
    note       TEXT,
    source     TEXT,
    created_by INTEGER,
    uses       INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS email_codes (
    email      TEXT PRIMARY KEY,
    code       TEXT NOT NULL,
    purpose    TEXT NOT NULL DEFAULT 'register',
    expires_at INTEGER NOT NULL,
    tries      INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notify_channels (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    endpoint   TEXT NOT NULL,
    secret     TEXT NOT NULL DEFAULT '',
    events     TEXT NOT NULL DEFAULT '[]',
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    last_at    INTEGER NOT NULL DEFAULT 0,
    last_ok    INTEGER NOT NULL DEFAULT 0,
    last_msg   TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS friend_jobs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    account    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    result     TEXT NOT NULL DEFAULT '',
    tries      INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    UNIQUE(user_id, account)
);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """给老库补列：分享好友开关默认关闭；casdoor_sub 记录 Casdoor 用户标识。"""
    for ddl in (
        "ALTER TABLE users ADD COLUMN share_friends INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN casdoor_sub TEXT NOT NULL DEFAULT ''",
    ):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass
    conn.commit()



def connect() -> sqlite3.Connection:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def q(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def q1(sql: str, params: tuple = ()) -> dict[str, Any] | None:
    rows = q(sql, params)
    return rows[0] if rows else None


def ex(sql: str, params: tuple = ()) -> int:
    with connect() as conn:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid


def now() -> int:
    return int(time.time())

