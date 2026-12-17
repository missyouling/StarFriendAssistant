"""设备配置的唯一真相源。

设计要点：
1. 每个 (device_id, module) 只有一行，value_json 存整份模块配置；
2. revision 乐观锁：写入必须带 expected_revision，不匹配抛 Conflict；
3. 每次写入追加 config_events，供 SSE 断线补齐与审计；
4. 只依赖 sqlite3，不引入 ORM —— 与现有 db.py 风格一致。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import db


class ConfigConflict(RuntimeError):
    """revision 不匹配：调用方需重新拉取后再改。"""

    def __init__(self, current_revision: int, current: dict[str, Any]):
        super().__init__("配置已被其它端修改，请刷新后重试")
        self.current_revision = current_revision
        self.current = current


@dataclass
class ConfigRecord:
    module: str
    value: dict[str, Any]
    revision: int
    updated_by: str
    updated_at: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "value": self.value,
            "revision": self.revision,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
        }


def _row_to_record(row) -> ConfigRecord:
    try:
        value = json.loads(row["value_json"])
    except (TypeError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    return ConfigRecord(
        module=row["module"],
        value=value,
        revision=int(row["revision"]),
        updated_by=row["updated_by"],
        updated_at=int(row["updated_at"]),
    )


def get(device_id: int, module: str, default: dict[str, Any] | None = None) -> ConfigRecord:
    """读配置；不存在时返回 revision=0 的默认值（不落库）。"""
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM device_config WHERE device_id = ? AND module = ?",
            (device_id, module),
        ).fetchone()
    if row is None:
        return ConfigRecord(
            module=module, value=dict(default or {}), revision=0,
            updated_by="", updated_at=0,
        )
    return _row_to_record(row)


def put(device_id: int, module: str, value: dict[str, Any], *,
        expected_revision: int | None = None, source: str = "system",
        win_on_conflict: bool = False) -> ConfigRecord:
    """写配置。

    expected_revision 为 None 表示强制覆盖（仅内部初始化用）；
    否则必须与当前 revision 相等，不等抛 ConfigConflict。
    win_on_conflict=True 时（仅 App 端使用）忽略旧 revision，以本次写入胜出覆盖：
    直接在当前 revision 上递增，并照常追加 config_events，供 Web 端 SSE 立即同步。
    """
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True)
    stamp = db.now()
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM device_config WHERE device_id = ? AND module = ?",
            (device_id, module),
        ).fetchone()
        current_revision = int(row["revision"]) if row else 0
        if expected_revision is not None and expected_revision != current_revision:
            if not win_on_conflict:
                current = _row_to_record(row).value if row else {}
                raise ConfigConflict(current_revision, current)
            # App 端胜出：不拒绝，继续往下写（revision 在 current 基础上 +1）

        new_revision = current_revision + 1
        if row is None:
            conn.execute(
                "INSERT INTO device_config"
                " (device_id, module, value_json, revision, updated_by, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (device_id, module, payload, new_revision, source, stamp),
            )
        else:
            conn.execute(
                "UPDATE device_config SET value_json = ?, revision = ?,"
                " updated_by = ?, updated_at = ?"
                " WHERE device_id = ? AND module = ?",
                (payload, new_revision, source, stamp, device_id, module),
            )
        conn.execute(
            "INSERT INTO config_events"
            " (device_id, module, revision, value_json, source, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, module, new_revision, payload, source, stamp),
        )
    return ConfigRecord(
        module=module, value=dict(value), revision=new_revision,
        updated_by=source, updated_at=stamp,
    )


def events_since(device_id: int, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
    """取 id > after_id 的变更事件，供 SSE 断线补齐。"""
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT * FROM config_events WHERE device_id = ? AND id > ?"
            " ORDER BY id ASC LIMIT ?",
            (device_id, after_id, limit),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            value = json.loads(row["value_json"])
        except (TypeError, ValueError):
            value = {}
        out.append({
            "id": int(row["id"]),
            "module": row["module"],
            "revision": int(row["revision"]),
            "value": value if isinstance(value, dict) else {},
            "source": row["source"],
            "created_at": int(row["created_at"]),
        })
    return out


def latest_event_id(device_id: int) -> int:
    with db.tx() as conn:
        row = conn.execute(
            "SELECT MAX(id) AS m FROM config_events WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    return int(row["m"] or 0)
