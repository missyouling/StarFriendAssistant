"""设备配置的唯一真相源。

设计要点：
1. 每个 (device_id, module) 只有一行，value_json 存整份模块配置；
2. Gate 7B：Web 与 App 平等，字段级局部合并 + 最后写入生效（LWW）；
   expected_revision 落后不再 409，只合并本次提交的字段；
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


def _inherit_from_user(conn, device_id: int, module: str):
    """Gate 16C：设备解绑/重绑后新设备自动继承该用户最近一次保存的模块配置。

    种植参数按用户持久化：换绑只把运行态 desired_running 置 0，绝不清空用户已保存的
    循环作物 / 时长 / 各项开关。首次读取新设备配置时从同账号历史设备复制最近一行。
    """
    owner = conn.execute(
        "SELECT user_id FROM devices WHERE id = ?", (device_id,),
    ).fetchone()
    if not owner:
        return None
    prev = conn.execute(
        "SELECT dc.* FROM device_config dc JOIN devices d ON d.id = dc.device_id"
        " WHERE d.user_id = ? AND dc.module = ? AND dc.device_id != ?"
        " ORDER BY dc.updated_at DESC, dc.id DESC LIMIT 1",
        (int(owner["user_id"]), module, device_id),
    ).fetchone()
    if prev is None:
        return None
    conn.execute(
        "INSERT OR IGNORE INTO device_config"
        " (device_id, module, value_json, revision, updated_by, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (device_id, module, prev["value_json"], int(prev["revision"] or 1),
         prev["updated_by"], int(prev["updated_at"] or 0)),
    )
    return conn.execute(
        "SELECT * FROM device_config WHERE device_id = ? AND module = ?",
        (device_id, module),
    ).fetchone()


def get(device_id: int, module: str, default: dict[str, Any] | None = None) -> ConfigRecord:
    """读配置；新设备无行时自动继承同账号历史设备配置（用户级持久化）；仍无则返回默认值。"""
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM device_config WHERE device_id = ? AND module = ?",
            (device_id, module),
        ).fetchone()
        if row is None:
            row = _inherit_from_user(conn, device_id, module)
    if row is None:
        return ConfigRecord(
            module=module, value=dict(default or {}), revision=0,
            updated_by="", updated_at=0,
        )
    return _row_to_record(row)


def put(device_id: int, module: str, value: dict[str, Any], *,
        expected_revision: int | None = None, source: str = "system",
        origin_client_id: str = "",
        force_replace: bool = False,
        win_on_conflict: bool = True) -> ConfigRecord:
    """写配置（Gate 7B：字段级局部合并 + 最后写入生效）。

    - 默认（win_on_conflict=True，Web 与 App 平等）：把本次提交的字段合并进现有配置，
      不同字段全部保留，同一字段以本次请求为准，revision 单调递增，绝不因
      expected_revision 落后而 409；
    - force_replace=True：整体替换（仅内部初始化用）；
    - win_on_conflict=False：保留旧语义（expected_revision 不匹配抛 ConfigConflict），
      仅兼容旧测试/内部场景。
    """
    stamp = db.now()
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM device_config WHERE device_id = ? AND module = ?",
            (device_id, module),
        ).fetchone()
        if row is None:
            # Gate 16C：写入新设备配置前先继承该用户历史配置，避免换绑后清空种植参数
            row = _inherit_from_user(conn, device_id, module)
        current_revision = int(row["revision"]) if row else 0
        if (expected_revision is not None and expected_revision != current_revision
                and not win_on_conflict):
            current = _row_to_record(row).value if row else {}
            raise ConfigConflict(current_revision, current)
        current_value = _row_to_record(row).value if row else {}
        merged = dict(value) if force_replace else {**current_value, **value}
        payload = json.dumps(merged, ensure_ascii=False, sort_keys=True)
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
            " (device_id, module, revision, value_json, source, origin_client_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (device_id, module, new_revision, payload, source,
             str(origin_client_id or "")[:64], stamp),
        )
    return ConfigRecord(
        module=module, value=dict(merged), revision=new_revision,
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
        keys = set(row.keys())
        origin = str(row["origin_client_id"] or "") if "origin_client_id" in keys else ""
        out.append({
            "id": int(row["id"]),
            "module": row["module"],
            "revision": int(row["revision"]),
            "value": value if isinstance(value, dict) else {},
            "source": row["source"],
            "origin_client_id": origin,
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
