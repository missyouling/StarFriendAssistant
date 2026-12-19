"""种植任务「期望状态」持久化（Gate 10B / DB v8）。

语义（严格区分「期望」与「实际」）：
  - `desired_running = 1`：用户希望持续种植（手动点「开始种植」/运行中热切换作物）；
    服务端重启、远程升级重启、隧道离线、HDC 异常、不死鸟自愈退出 **绝不改写**；
  - `desired_running = 0`：仅当用户手动点「停止种植」、主动解绑设备、或致命配置缺失时置 0。

`config_json` 保存最近一次启动或运行中热切换后的完整 farm 配置，供对账器按此恢复。
"""
from __future__ import annotations

import json
from typing import Any

from . import db

TABLE = "farm_desired_state"


def _ensure() -> None:
    db.ex(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "user_id INTEGER PRIMARY KEY,"
        "desired_running INTEGER NOT NULL DEFAULT 0,"
        "config_json TEXT NOT NULL DEFAULT '{}',"
        "updated_at INTEGER NOT NULL DEFAULT 0)"
    )


def get(user_id: int) -> dict[str, Any]:
    """读期望状态：缺省返回 desired_running=False、空配置。"""
    try:
        row = db.q1(f"SELECT * FROM {TABLE} WHERE user_id = ?", (int(user_id),))
    except Exception:  # noqa: BLE001 - 表缺失按未开启处理
        row = None
    if not row:
        return {"desired_running": False, "config": {}, "updated_at": 0}
    try:
        config = json.loads(row.get("config_json") or "{}")
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    return {
        "desired_running": bool(int(row.get("desired_running") or 0)),
        "config": config,
        "updated_at": int(row.get("updated_at") or 0),
    }


def set_desired(user_id: int, running: bool, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """写入期望状态；config 不为 None 时同步更新保存的配置。"""
    _ensure()
    stamp = db.now()
    current = get(user_id)
    payload = current["config"] if config is None else dict(config)
    db.ex(
        f"INSERT INTO {TABLE}(user_id, desired_running, config_json, updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
        "desired_running = excluded.desired_running, "
        "config_json = excluded.config_json, updated_at = excluded.updated_at",
        (int(user_id), 1 if running else 0, json.dumps(payload, ensure_ascii=False), stamp),
    )
    return {"desired_running": bool(running), "config": payload, "updated_at": stamp}


def update_config(user_id: int, config: dict[str, Any]) -> None:
    """运行中热切换作物/保存配置时同步更新期望配置（不改动 desired_running）。"""
    _ensure()
    current = get(user_id)
    if not current["desired_running"] and not current["config"]:
        # 尚未开启期望运行：仅记录配置快照，保持 desired_running=0
        db.ex(
            f"INSERT INTO {TABLE}(user_id, desired_running, config_json, updated_at) "
            "VALUES (?,0,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "config_json = excluded.config_json, updated_at = excluded.updated_at",
            (int(user_id), json.dumps(dict(config), ensure_ascii=False), db.now()),
        )
        return
    db.ex(
        f"UPDATE {TABLE} SET config_json = ?, updated_at = ? WHERE user_id = ?",
        (json.dumps(dict(config), ensure_ascii=False), db.now(), int(user_id)),
    )


def clear(user_id: int) -> None:
    """强制置 0（用户手动停止 / 解绑 / 致命配置缺失）。保留 config 快照便于排查。"""
    _ensure()
    db.ex(
        f"UPDATE {TABLE} SET desired_running = 0, updated_at = ? WHERE user_id = ?",
        (db.now(), int(user_id)),
    )


def list_running() -> list[int]:
    """所有 desired_running=1 的用户 ID。"""
    try:
        rows = db.q(f"SELECT user_id FROM {TABLE} WHERE desired_running = 1")
    except Exception:  # noqa: BLE001
        return []
    return [int(row["user_id"]) for row in rows]
