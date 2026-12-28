"""Gate 22A：好友采集配置 / 每日 200 朵配额台账 / 拜访流水服务层（DB v26）。"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import db

GAME_TZ = timezone(timedelta(hours=8))
DEFAULT_CONFIG = {
    "enabled": True,
    "daily_cap": 200,
    "allow_waiting_window": True,
    "priority_mode": "balanced",
    "max_visits_per_run": 15,
    "scroll_speed": 600,
    "click_interval_ms": 250,
}
PRIORITY_MODES = ("balanced", "high_star", "low_stock_only")
PRIORITY_LABELS = {
    "balanced": "常规巡采",
    "high_star": "高星优先",
    "low_stock_only": "仅采低库存",
}
LOG_STATUSES = ("ok", "empty", "skipped", "error")
EMPTY_VISIT_MISS_LIMIT = 5
FRIEND_RESERVE_ACTIONS = ("auto", "friend_harvest")
DAILY_CAP_MIN, DAILY_CAP_MAX = 1, 200
MAX_VISITS_MIN, MAX_VISITS_MAX = 1, 100
SCROLL_SPEED_MIN, SCROLL_SPEED_MAX = 100, 2000
CLICK_INTERVAL_MIN, CLICK_INTERVAL_MAX = 50, 3000


def _now_iso(now: Any = None) -> tuple[str, str]:
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=GAME_TZ)
        dt = dt.astimezone(GAME_TZ)
    elif isinstance(now, int | float) and not isinstance(now, bool):
        dt = datetime.fromtimestamp(float(now), GAME_TZ)
    else:
        dt = datetime.now(GAME_TZ)
    return dt.strftime("%Y-%m-%d"), dt.isoformat(timespec="seconds")


def biz_date(now: Any = None) -> str:
    return _now_iso(now)[0]


def _require_user(user_id: Any) -> int:
    if isinstance(user_id, bool):
        raise ValueError("用户 ID 必须是正整数")
    try:
        uid = int(user_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("用户 ID 必须是正整数") from exc
    if uid <= 0:
        raise ValueError("用户 ID 必须是正整数")
    if db.q1("SELECT id FROM users WHERE id = ?", (uid,)) is None:
        raise LookupError("用户不存在")
    return uid


# ================================================================ 配置
def _flag(value: Any, label: str) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    text = str(value if value is not None else "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return 1
    if text in ("0", "false", "no", "off"):
        return 0
    raise ValueError(f"{label}必须是布尔值或 0/1")


def _int_range(value: Any, label: str, low: int, high: int) -> int:
    if value is None or isinstance(value, bool):
        raise ValueError(f"{label}必须是 {low}~{high} 的整数")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{label}必须是 {low}~{high} 的整数")
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        text = str(value).strip()
        if not text:
            raise ValueError(f"{label}必须是 {low}~{high} 的整数")
        try:
            number = int(text)
        except ValueError as exc:
            raise ValueError(f"{label}必须是 {low}~{high} 的整数") from exc
    if not low <= number <= high:
        raise ValueError(f"{label}必须在 {low}~{high} 之间")
    return number


def _config_from_row(row: dict[str, Any] | None) -> dict[str, Any]:
    source = dict(DEFAULT_CONFIG)
    if row:
        source.update({
            "enabled": bool(int(row.get("enabled") or 0)),
            "daily_cap": int(row.get("daily_cap") or 200),
            "allow_waiting_window": bool(int(row.get("allow_waiting_window") or 0)),
            "priority_mode": str(row.get("priority_mode") or "balanced"),
            "max_visits_per_run": int(row.get("max_visits_per_run") or 15),
            "scroll_speed": int(row.get("scroll_speed") or 600),
            "click_interval_ms": int(row.get("click_interval_ms") or 250),
            "updated_at": str(row.get("updated_at") or ""),
        })
    if source.get("priority_mode") not in PRIORITY_MODES:
        source["priority_mode"] = "balanced"
    if "updated_at" not in source:
        source["updated_at"] = ""
    source["user_id"] = int(row["user_id"]) if row and row.get("user_id") else 0
    source["priority_label"] = PRIORITY_LABELS.get(
        str(source.get("priority_mode")), "常规巡采")
    return source


def get_config(user_id: int, *, now: Any = None, ensure: bool = True) -> dict[str, Any]:
    uid = _require_user(user_id)
    row = db.q1("SELECT * FROM friend_collect_config WHERE user_id = ?", (uid,))
    if row is None and ensure:
        stamp = _now_iso(now)[1]
        db.ex(
            "INSERT OR IGNORE INTO friend_collect_config(user_id, enabled, daily_cap,"
            " allow_waiting_window, priority_mode, max_visits_per_run, scroll_speed,"
            " click_interval_ms, updated_at) VALUES (?, 1, 200, 1, 'balanced', 15, 600, 250, ?)",
            (uid, stamp))
        row = db.q1("SELECT * FROM friend_collect_config WHERE user_id = ?", (uid,))
    config = _config_from_row(row)
    if not config.get("user_id"):
        config["user_id"] = uid
    return config


def update_config(user_id: int, fields: dict[str, Any], *, now: Any = None) -> dict[str, Any]:
    uid = _require_user(user_id)
    if not isinstance(fields, dict):
        raise ValueError("好友采集配置必须是对象")
    allowed = {"enabled", "daily_cap", "allow_waiting_window", "priority_mode",
               "max_visits_per_run", "scroll_speed", "click_interval_ms"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不支持的好友采集配置字段：{', '.join(sorted(unknown))}")
    current = get_config(uid, now=now, ensure=True)
    merged = dict(current)
    if "enabled" in fields:
        merged["enabled"] = bool(_flag(fields["enabled"], "好友采集开关"))
    if "allow_waiting_window" in fields:
        merged["allow_waiting_window"] = bool(
            _flag(fields["allow_waiting_window"], "等待窗穿插开关"))
    if "daily_cap" in fields:
        merged["daily_cap"] = _int_range(fields["daily_cap"], "每日采集上限",
                                         DAILY_CAP_MIN, DAILY_CAP_MAX)
    if "priority_mode" in fields:
        mode = str(fields["priority_mode"] or "").strip().lower()
        if mode not in PRIORITY_MODES:
            raise ValueError(f"巡采策略只能是 {' / '.join(PRIORITY_MODES)}")
        merged["priority_mode"] = mode
    if "max_visits_per_run" in fields:
        merged["max_visits_per_run"] = _int_range(
            fields["max_visits_per_run"], "单次最多拜访好友数", MAX_VISITS_MIN, MAX_VISITS_MAX)
    if "scroll_speed" in fields:
        merged["scroll_speed"] = _int_range(fields["scroll_speed"], "列表滑动速度",
                                            SCROLL_SPEED_MIN, SCROLL_SPEED_MAX)
    if "click_interval_ms" in fields:
        merged["click_interval_ms"] = _int_range(
            fields["click_interval_ms"], "点击间隔", CLICK_INTERVAL_MIN, CLICK_INTERVAL_MAX)
    stamp = _now_iso(now)[1]
    db.ex(
        "UPDATE friend_collect_config SET enabled=?, daily_cap=?, allow_waiting_window=?,"
        " priority_mode=?, max_visits_per_run=?, scroll_speed=?, click_interval_ms=?,"
        " updated_at=? WHERE user_id=?",
        (int(merged["enabled"]), int(merged["daily_cap"]),
         int(merged["allow_waiting_window"]), merged["priority_mode"],
         int(merged["max_visits_per_run"]), int(merged["scroll_speed"]),
         int(merged["click_interval_ms"]), stamp, uid))
    return get_config(uid, now=now, ensure=False)


# ================================================================ 每日配额台账
def _daily_row(uid: int, day: str, now: Any = None, *, create: bool = True) -> dict[str, Any]:
    row = db.q1("SELECT * FROM friend_collect_daily WHERE user_id = ? AND biz_date = ?",
                (uid, day))
    if row is None and create:
        db.ex(
            "INSERT OR IGNORE INTO friend_collect_daily(user_id, biz_date, harvested_count,"
            " visits_count, status) VALUES (?, ?, 0, 0, 'idle')", (uid, day))
        row = db.q1("SELECT * FROM friend_collect_daily WHERE user_id = ? AND biz_date = ?",
                    (uid, day))
    return dict(row) if row else {"user_id": uid, "biz_date": day, "harvested_count": 0,
                                  "visits_count": 0, "last_run_at": None, "status": "idle"}


def _daily_view(uid: int, row: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    cap = int(config.get("daily_cap") or 200)
    used = max(0, int(row.get("harvested_count") or 0))
    visits = max(0, int(row.get("visits_count") or 0))
    remaining = max(0, cap - used)
    if remaining <= 0:
        label = "今日已达上限"
        status = "done"
    elif visits > 0:
        label = "进行中"
        status = "active"
    else:
        label = "空闲"
        status = "idle"
    return {
        "user_id": uid,
        "biz_date": str(row.get("biz_date") or ""),
        "harvested_count": used,
        "daily_cap": cap,
        "remaining": remaining,
        "visits_count": visits,
        "last_run_at": row.get("last_run_at") or "",
        "status": str(row.get("status") or status),
        "status_label": label,
    }


def get_daily(user_id: int, *, now: Any = None) -> dict[str, Any]:
    uid = _require_user(user_id)
    day, _ = _now_iso(now)
    config = get_config(uid, now=now)
    return _daily_view(uid, _daily_row(uid, day, now), config)


def remaining_for(user_id: int, *, now: Any = None) -> int:
    return int(get_daily(user_id, now=now)["remaining"])


def add_harvest(user_id: int, count: int, *, visits: int = 0, now: Any = None) -> dict[str, Any]:
    """原子累加当日采集朵数：超过剩余配额自动截断到上限，跨日自动归零。"""
    uid = _require_user(user_id)
    if isinstance(count, bool):
        raise ValueError("采集朵数必须是非负整数")
    try:
        wanted = int(count)
    except (TypeError, ValueError) as exc:
        raise ValueError("采集朵数必须是非负整数") from exc
    if wanted < 0:
        raise ValueError("采集朵数必须是非负整数")
    day, stamp = _now_iso(now)
    config = get_config(uid, now=now)
    cap = int(config.get("daily_cap") or 200)
    with db.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO friend_collect_daily(user_id, biz_date, harvested_count,"
            " visits_count, status) VALUES (?, ?, 0, 0, 'idle')", (uid, day))
        row = conn.execute(
            "SELECT harvested_count, visits_count FROM friend_collect_daily"
            " WHERE user_id = ? AND biz_date = ?", (uid, day)).fetchone()
        before = max(0, int(row["harvested_count"] or 0))
        remaining_before = max(0, cap - before)
        applied = min(max(0, wanted), remaining_before)
        after = before + applied
        visits_add = max(0, int(visits or 0))
        status = "done" if after >= cap else "active"
        conn.execute(
            "UPDATE friend_collect_daily SET harvested_count = ?, visits_count ="
            " visits_count + ?, last_run_at = ?, status = ? WHERE user_id = ? AND biz_date = ?",
            (after, visits_add, stamp, status, uid, day))
    return {"biz_date": day, "requested": wanted, "applied": applied,
            "capped": wanted - applied, "harvested_count": after,
            "visits_count": int(row["visits_count"] or 0) + visits_add,
            "daily_cap": cap, "remaining": max(0, cap - after)}


def record_visit(user_id: int, *, friend_name: str = "", friend_star: int | None = None,
                 harvested: int = 0, crops: list[str] | None = None,
                 duration_sec: float = 0.0, status: str = "ok", note: str = "",
                 now: Any = None) -> dict[str, Any]:
    """写入单次拜访流水并原子累加配额（超过每日上限截断）。"""
    uid = _require_user(user_id)
    state = str(status or "ok").strip().lower()
    if state not in LOG_STATUSES:
        raise ValueError(f"拜访状态只能是 {' / '.join(LOG_STATUSES)}")
    try:
        wanted = max(0, int(harvested or 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("拜访采集朵数必须是非负整数") from exc
    day, stamp = _now_iso(now)
    config = get_config(uid, now=now)
    cap = int(config.get("daily_cap") or 200)
    name = str(friend_name or "").strip()[:64]
    star_value: int | None
    if friend_star is None or isinstance(friend_star, bool):
        star_value = None
    else:
        try:
            star_value = int(friend_star)
        except (TypeError, ValueError):
            star_value = None
    crops_list = [str(item) for item in (crops or []) if str(item)]
    with db.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO friend_collect_daily(user_id, biz_date, harvested_count,"
            " visits_count, status) VALUES (?, ?, 0, 0, 'idle')", (uid, day))
        row = conn.execute(
            "SELECT harvested_count, visits_count FROM friend_collect_daily"
            " WHERE user_id = ? AND biz_date = ?", (uid, day)).fetchone()
        before = max(0, int(row["harvested_count"] or 0))
        applied = min(wanted, max(0, cap - before))
        after = before + applied
        status_after = "done" if after >= cap else "active"
        conn.execute(
            "UPDATE friend_collect_daily SET harvested_count = ?, visits_count = visits_count + 1,"
            " last_run_at = ?, status = ? WHERE user_id = ? AND biz_date = ?",
            (after, stamp, status_after, uid, day))
        cursor = conn.execute(
            "INSERT INTO friend_collect_logs(user_id, biz_date, friend_name, friend_star,"
            " harvested_count, crops_json, duration_sec, status, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, day, name, star_value, applied,
             json.dumps(crops_list, ensure_ascii=False),
             round(max(0.0, float(duration_sec or 0.0)), 3), state, str(note or "")[:500],
             stamp))
        log_id = int(cursor.lastrowid or 0)
    return {"id": log_id, "biz_date": day, "harvested": applied,
            "capped": wanted - applied, "harvested_count": after,
            "daily_cap": cap, "remaining": max(0, cap - after),
            "visits_count": int(row["visits_count"] or 0) + 1,
            "created_at": stamp}


# ================================================================ 流水与低库存目标
def _log_view(row: dict[str, Any]) -> dict[str, Any]:
    try:
        crops = json.loads(row.get("crops_json") or "[]")
    except (TypeError, ValueError):
        crops = []
    return {
        "id": int(row.get("id") or 0),
        "biz_date": str(row.get("biz_date") or ""),
        "friend_name": str(row.get("friend_name") or ""),
        "friend_star": (int(row["friend_star"]) if row.get("friend_star") is not None else None),
        "harvested_count": int(row.get("harvested_count") or 0),
        "crops": crops if isinstance(crops, list) else [],
        "duration_sec": float(row.get("duration_sec") or 0.0),
        "status": str(row.get("status") or "ok"),
        "note": str(row.get("note") or ""),
        "created_at": str(row.get("created_at") or ""),
    }


def list_logs(user_id: int, *, page: Any = 1, page_size: Any = 24,
              date: str | None = None, now: Any = None) -> dict[str, Any]:
    uid = _require_user(user_id)
    try:
        page_no = max(1, int(page))
    except (TypeError, ValueError):
        page_no = 1
    try:
        size = int(page_size)
    except (TypeError, ValueError):
        size = 24
    size = max(1, min(100, size))
    today = biz_date(now)
    chosen_date = str(date or "").strip()
    where = "user_id = ?"
    params: list[Any] = [uid]
    if chosen_date:
        where += " AND biz_date = ?"
        params.append(chosen_date)
    total_row = db.q1(f"SELECT count(*) AS n FROM friend_collect_logs WHERE {where}", params) or {}
    total = int(total_row.get("n") or 0)
    total_pages = max(1, math.ceil(total / size)) if total else 0
    page_no = min(page_no, max(1, total_pages))
    offset = (page_no - 1) * size
    rows = db.q(
        f"SELECT * FROM friend_collect_logs WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        [*params, size, offset])
    summary_rows = db.q(
        f"SELECT friend_name, count(*) AS visits, COALESCE(sum(harvested_count), 0) AS harvested,"
        f" max(created_at) AS last_at FROM friend_collect_logs WHERE {where}"
        f" GROUP BY friend_name ORDER BY harvested DESC, visits DESC, friend_name LIMIT 20",
        params)
    return {
        "logs": [_log_view(row) for row in rows],
        "total": total,
        "page": page_no,
        "page_size": size,
        "total_pages": total_pages,
        "date": chosen_date or today,
        "summary": [{"friend_name": str(row.get("friend_name") or ""),
                     "visits": int(row.get("visits") or 0),
                     "harvested": int(row.get("harvested") or 0),
                     "last_at": str(row.get("last_at") or "")} for row in summary_rows],
    }


def low_stock_targets(crops: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    if crops is None:
        crops = db.q(
            "SELECT crop_code, name, grow_minutes, stock_qty, reserve_min_qty, reserve_action,"
            " is_unlocked, sort_order FROM crop_catalog ORDER BY sort_order, crop_code")
    out: list[dict[str, Any]] = []
    for crop in crops:
        if crop.get("is_unlocked") is not None and not bool(crop.get("is_unlocked")):
            continue
        action = str(crop.get("reserve_action") or "auto").strip().lower()
        if action not in FRIEND_RESERVE_ACTIONS:
            continue
        try:
            stock = max(0, int(crop.get("stock_qty") or 0))
            reserve = max(0, int(crop.get("reserve_min_qty") or 0))
        except (TypeError, ValueError):
            continue
        if reserve <= 0 or stock >= reserve:
            continue
        out.append({
            "crop_code": str(crop.get("crop_code") or ""),
            "name": str(crop.get("name") or crop.get("crop_code") or ""),
            "stock_qty": stock,
            "reserve_min_qty": reserve,
            "gap": reserve - stock,
            "reserve_action": action,
            "grow_minutes": int(crop.get("grow_minutes") or 0),
        })
    out.sort(key=lambda item: (-int(item["gap"]), str(item["crop_code"])))
    return out


def _recent_empty_streak(uid: int, day: str) -> int:
    rows = db.q(
        "SELECT harvested_count FROM friend_collect_logs WHERE user_id = ? AND biz_date = ?"
        " ORDER BY id DESC LIMIT ?", (uid, day, EMPTY_VISIT_MISS_LIMIT))
    if len(rows) < EMPTY_VISIT_MISS_LIMIT:
        return len(rows) if rows and all(int(r["harvested_count"] or 0) == 0 for r in rows) else 0
    if all(int(r["harvested_count"] or 0) == 0 for r in rows):
        return len(rows)
    return 0


def probe_for_user(user_id: int, *, crops: list[dict[str, Any]] | None = None,
                   now: Any = None) -> dict[str, Any]:
    """Gate 21H/21L 预留钩子的真实联通：可用时上报剩余配额，不可用时回落到补种。"""
    uid = _require_user(user_id)
    config = get_config(uid, now=now)
    if not config.get("enabled"):
        return {"available": False, "remaining": 0, "targets": [],
                "reason": "disabled", "daily_cap": int(config.get("daily_cap") or 200)}
    daily = get_daily(uid, now=now)
    remaining = int(daily.get("remaining") or 0)
    if remaining <= 0:
        return {"available": False, "remaining": 0, "targets": [],
                "reason": "quota_exhausted", "daily_cap": int(daily.get("daily_cap") or 200)}
    day, _ = _now_iso(now)
    if _recent_empty_streak(uid, day) >= EMPTY_VISIT_MISS_LIMIT:
        return {"available": False, "remaining": remaining, "targets": [],
                "reason": "no_targets", "daily_cap": int(daily.get("daily_cap") or 200)}
    targets = low_stock_targets(crops)
    if config.get("priority_mode") == "low_stock_only" and not targets:
        return {"available": False, "remaining": remaining, "targets": [],
                "reason": "no_targets", "daily_cap": int(daily.get("daily_cap") or 200)}
    return {"available": True, "remaining": remaining,
            "targets": [item["crop_code"] for item in targets],
            "target_details": targets,
            "daily_cap": int(daily.get("daily_cap") or 200),
            "priority_mode": config.get("priority_mode")}


# ================================================================ API 聚合视图
def status(user_id: int, *, now: Any = None) -> dict[str, Any]:
    uid = _require_user(user_id)
    config = get_config(uid, now=now)
    daily = get_daily(uid, now=now)
    try:
        from . import friend_collect_runner

        runtime = friend_collect_runner.runtime_snapshot(uid)
        device = friend_collect_runner.device_lease_snapshot(uid)
    except Exception:  # noqa: BLE001
        runtime = {"state": "idle", "message": "", "running": False}
        device = {"busy": False, "owner": ""}
    if runtime.get("state") in ("starting", "running"):
        label = "采集中"
    elif runtime.get("state") == "waiting_window":
        label = "等待种植窗"
    elif int(daily.get("remaining") or 0) <= 0:
        label = "今日已达上限"
    else:
        label = "空闲"
    targets = low_stock_targets()
    return {
        "config": config,
        "daily": {**daily, "status_label": label},
        "quota": {
            "harvested_count": int(daily.get("harvested_count") or 0),
            "daily_cap": int(daily.get("daily_cap") or 200),
            "remaining": int(daily.get("remaining") or 0),
            "visits_count": int(daily.get("visits_count") or 0),
        },
        "runtime": runtime,
        "device_busy": bool(device.get("busy")),
        "device": device,
        "status_label": label,
        "low_stock_targets": targets,
        "priority_targets": targets,
        "priority_modes": [
            {"value": mode, "label": PRIORITY_LABELS[mode]} for mode in PRIORITY_MODES
        ],
        "server_time": _now_iso(now)[1],
    }
