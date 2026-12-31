"""Gate 22A：好友采集配置 / 每日 200 朵配额台账 / 拜访流水服务层（DB v26；Gate 22A-v2 起 DB v28）。"""
from __future__ import annotations

import json
import math
import re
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
    # Gate 22A-v2：手动 / 自动严格互斥；自动策略单选；手动目标清单；好友资料采集与广场分享
    "mode_type": "auto",
    "auto_strategy": "high_star",
    "manual_targets": [],
    "record_friend_profile": False,
    "share_friend_to_plaza": False,
    # Gate 22A-fix4：纯种与易识别主题优先（白雪/混种降权）、混合园策略、建库节奏与底条翻页
    "prefer_pure_easy_theme": True,
    "mixed_garden_strategy": "pct80",
    "profile_refresh_days": 7,
    "profile_build_limit": 20,
    "max_harvest_per_friend": 0,
    "bottom_bar_max_pages": 8,
    "total_friends_observed": 0,
    # Gate 22A-v3：执行时段（默认深夜窗口 00:30–06:00；always 全天等待窗；manual 仅手动）
    "schedule_mode": "night_window",
    "window_start": "00:30",
    "window_end": "06:00",
}
SCHEDULE_MODES = ("night_window", "always", "manual")
SCHEDULE_MODE_LABELS = {
    "night_window": "深夜时段",
    "always": "全天等待窗",
    "manual": "仅手动触发",
}
_WINDOW_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
# Gate 22A-fix4：混合园处理策略（目标占比≥80%才采 / 仅采纯种跳过混种 / 不挑花整园连剪）
MIXED_GARDEN_STRATEGIES = ("pct80", "pure_only", "all")
MIXED_GARDEN_LABELS = {
    "pct80": "目标占比 ≥ 80% 才采",
    "pure_only": "仅采纯种（跳过混种）",
    "all": "不挑花整园连剪",
}
PURE_MAJOR_RATIO = 0.80
PROFILE_REFRESH_MIN, PROFILE_REFRESH_MAX = 1, 90
PROFILE_BUILD_LIMIT_MIN, PROFILE_BUILD_LIMIT_MAX = 5, 100
MAX_HARVEST_PER_FRIEND_MIN, MAX_HARVEST_PER_FRIEND_MAX = 0, 200
BOTTOM_BAR_MAX_PAGES_MIN, BOTTOM_BAR_MAX_PAGES_MAX = 1, 30
PRIORITY_MODES = ("balanced", "high_star", "low_stock_only")
PRIORITY_LABELS = {
    "balanced": "常规巡采",
    "high_star": "高星优先",
    "low_stock_only": "仅采低库存",
}
# Gate 22A-v2：模式与自动策略（单选互斥）
MODE_TYPES = ("auto", "manual")
MODE_LABELS = {"auto": "自动模式", "manual": "手动模式"}
AUTO_STRATEGIES = ("high_star", "low_stock", "long_cycle", "fast_cap")
AUTO_STRATEGY_LABELS = {
    "high_star": "高星优先",
    "low_stock": "库存优先",
    "long_cycle": "高耗时优先",
    "fast_cap": "极速满额",
}
MANUAL_TARGET_MIN, MANUAL_TARGET_MAX = 1, 200
MANUAL_TARGET_LIMIT = 15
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


def _minutes_of_hhmm(text: Any) -> int | None:
    value = str(text or "").strip()
    if not _WINDOW_RE.match(value):
        return None
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def in_schedule_window(config: dict[str, Any] | None, *, now: Any = None) -> bool:
    """Gate 22A-v3：当前是否处于允许自动执行好友采集的时段。

    night_window：按 window_start–window_end（HH:MM，东八区）判定，支持跨午夜
    （如 23:00–06:00 表示 >=23:00 或 <06:00）；always：始终允许；manual：自动不允许。
    """
    cfg = config or {}
    mode = str(cfg.get("schedule_mode") or "night_window").strip().lower()
    if mode == "always":
        return True
    if mode == "manual":
        return False
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=GAME_TZ)
        dt = dt.astimezone(GAME_TZ)
    elif isinstance(now, int | float) and not isinstance(now, bool):
        dt = datetime.fromtimestamp(float(now), GAME_TZ)
    else:
        dt = datetime.now(GAME_TZ)
    current = dt.hour * 60 + dt.minute
    start = _minutes_of_hhmm(cfg.get("window_start") or "00:30")
    end = _minutes_of_hhmm(cfg.get("window_end") or "06:00")
    if start is None:
        start = 30
    if end is None:
        end = 360
    if start == end:
        return False
    if start < end:
        return start <= current < end
    return current >= start or current < end


def schedule_gate(config: dict[str, Any] | None, *, now: Any = None) -> dict[str, Any]:
    """Gate 22A-v3：自动好友采集时段门禁（返回 allowed / mode / reason / message）。

    message 用于熄屏前/等待窗跳过日志的统一中文提示（night_window 明确给出起止时段）。
    """
    cfg = config or {}
    mode = str(cfg.get("schedule_mode") or "night_window").strip().lower()
    window = f"{cfg.get('window_start') or '00:30'}–{cfg.get('window_end') or '06:00'}"
    if mode == "manual":
        return {"allowed": False, "mode": mode, "reason": "schedule_manual",
                "message": "当前为仅手动触发模式，自动等待窗不穿插"}
    if in_schedule_window(cfg, now=now):
        return {"allowed": True, "mode": mode, "reason": "schedule_ok",
                "message": ""}
    return {"allowed": False, "mode": mode, "reason": "outside_window",
            "message": f"当前不在设定采集时段（{window}）"}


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


def _parse_manual_targets(value: Any) -> list[dict[str, Any]]:
    """校验并归一化手动目标清单（单作物或多作物混合）。"""
    if value is None:
        return []
    raw = value
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise ValueError("手动目标清单必须是 JSON 数组") from exc
    if not isinstance(raw, list):
        raise ValueError("手动目标清单必须是数组")
    if len(raw) > MANUAL_TARGET_LIMIT:
        raise ValueError(f"手动目标清单最多 {MANUAL_TARGET_LIMIT} 项")
    catalog: dict[str, str] = {}
    for row in db.q("SELECT crop_code, name FROM crop_catalog"):
        catalog[str(row.get("crop_code") or "")] = str(row.get("name") or "")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("手动目标项必须是对象")
        code = str(item.get("crop_code") or "").strip()
        if not code:
            raise ValueError("手动目标缺少作物编码")
        if code in seen:
            raise ValueError(f"手动目标花种重复：{code}")
        seen.add(code)
        name = str(item.get("crop_name") or catalog.get(code) or code).strip()[:64]
        qty = _int_range(item.get("target_qty"), "手动目标朵数",
                         MANUAL_TARGET_MIN, MANUAL_TARGET_MAX)
        out.append({"crop_code": code, "crop_name": name, "target_qty": qty})
    return out


def _manual_targets_from_row(row: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not row:
        return []
    try:
        return _parse_manual_targets(row.get("manual_targets_json") or "[]")
    except ValueError:
        return []


def _config_from_row(row: dict[str, Any] | None) -> dict[str, Any]:
    source = dict(DEFAULT_CONFIG)
    if row:
        source.update({
            # Gate 22A-v3：执行时段（缺列走默认）
            "schedule_mode": str(row.get("schedule_mode") or "night_window"),
            "window_start": str(row.get("window_start") or "00:30"),
            "window_end": str(row.get("window_end") or "06:00"),
            "enabled": bool(int(row.get("enabled") or 0)),
            "daily_cap": int(row.get("daily_cap") or 200),
            "allow_waiting_window": bool(int(row.get("allow_waiting_window") or 0)),
            "priority_mode": str(row.get("priority_mode") or "balanced"),
            "max_visits_per_run": int(row.get("max_visits_per_run") or 15),
            "scroll_speed": int(row.get("scroll_speed") or 600),
            "click_interval_ms": int(row.get("click_interval_ms") or 250),
            "mode_type": str(row.get("mode_type") or "auto"),
            "auto_strategy": str(row.get("auto_strategy") or "high_star"),
            "manual_targets": _manual_targets_from_row(row),
            "record_friend_profile": bool(int(row.get("record_friend_profile") or 0)),
            "share_friend_to_plaza": bool(int(row.get("share_friend_to_plaza") or 0)),
            # Gate 22A-fix4：新增配置项（缺列/空值走默认）
            "prefer_pure_easy_theme": bool(int(row.get("prefer_pure_easy_theme", 1) if row.get("prefer_pure_easy_theme") is not None else 1)),
            "mixed_garden_strategy": str(row.get("mixed_garden_strategy") or "pct80"),
            "profile_refresh_days": int(row.get("profile_refresh_days") or 7),
            "profile_build_limit": int(row.get("profile_build_limit") or 20),
            "max_harvest_per_friend": int(row.get("max_harvest_per_friend") or 0),
            "bottom_bar_max_pages": int(row.get("bottom_bar_max_pages") or 8),
            "total_friends_observed": int(row.get("total_friends_observed") or 0),
            "updated_at": str(row.get("updated_at") or ""),
        })
    if source.get("priority_mode") not in PRIORITY_MODES:
        source["priority_mode"] = "balanced"
    if source.get("mode_type") not in MODE_TYPES:
        source["mode_type"] = "auto"
    if source.get("auto_strategy") not in AUTO_STRATEGIES:
        source["auto_strategy"] = "high_star"
    if source.get("mixed_garden_strategy") not in MIXED_GARDEN_STRATEGIES:
        source["mixed_garden_strategy"] = "pct80"
    # Gate 22A-v3：执行时段（缺列/脏值走默认深夜黄金窗 00:30–06:00）
    if source.get("schedule_mode") not in SCHEDULE_MODES:
        source["schedule_mode"] = "night_window"
    for key, default in (("window_start", "00:30"), ("window_end", "06:00")):
        value = str(source.get(key) or "").strip()
        if not _WINDOW_RE.match(value):
            value = default
        source[key] = value
    if not source.get("record_friend_profile"):
        source["share_friend_to_plaza"] = False
    if "updated_at" not in source:
        source["updated_at"] = ""
    source["user_id"] = int(row["user_id"]) if row and row.get("user_id") else 0
    source["priority_label"] = PRIORITY_LABELS.get(
        str(source.get("priority_mode")), "常规巡采")
    source["mode_type_label"] = MODE_LABELS.get(str(source.get("mode_type")), "自动模式")
    source["auto_strategy_label"] = AUTO_STRATEGY_LABELS.get(
        str(source.get("auto_strategy")), "高星优先")
    source["mixed_garden_strategy_label"] = MIXED_GARDEN_LABELS.get(
        str(source.get("mixed_garden_strategy")), MIXED_GARDEN_LABELS["pct80"])
    source["schedule_mode_label"] = SCHEDULE_MODE_LABELS.get(
        str(source.get("schedule_mode")), SCHEDULE_MODE_LABELS["night_window"])
    source["schedule_window_text"] = (
        f"{source['window_start']}–{source['window_end']}")
    return source


def get_config(user_id: int, *, now: Any = None, ensure: bool = True) -> dict[str, Any]:
    uid = _require_user(user_id)
    row = db.q1("SELECT * FROM friend_collect_config WHERE user_id = ?", (uid,))
    if row is None and ensure:
        stamp = _now_iso(now)[1]
        db.ex(
            "INSERT OR IGNORE INTO friend_collect_config(user_id, enabled, daily_cap,"
            " allow_waiting_window, priority_mode, max_visits_per_run, scroll_speed,"
            " click_interval_ms, updated_at, mode_type, auto_strategy,"
            " manual_targets_json, record_friend_profile, share_friend_to_plaza)"
            " VALUES (?, 1, 200, 1, 'balanced', 15, 600, 250, ?, 'auto', 'high_star',"
            " '[]', 0, 0)",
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
               "max_visits_per_run", "scroll_speed", "click_interval_ms",
               "mode_type", "auto_strategy", "manual_targets",
               "record_friend_profile", "share_friend_to_plaza",
               # Gate 22A-fix4：新增高级设置（total_friends_observed 仅 OCR 写入，不可 PATCH）
               "prefer_pure_easy_theme", "mixed_garden_strategy",
               "profile_refresh_days", "profile_build_limit",
               "max_harvest_per_friend", "bottom_bar_max_pages",
               # Gate 22A-v3：执行时段配置
               "schedule_mode", "window_start", "window_end"}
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
    if "mode_type" in fields:
        mode_type = str(fields["mode_type"] or "").strip().lower()
        if mode_type not in MODE_TYPES:
            raise ValueError(f"采集模式只能是 {' / '.join(MODE_TYPES)}")
        merged["mode_type"] = mode_type
    if "auto_strategy" in fields:
        strategy = str(fields["auto_strategy"] or "").strip().lower()
        if strategy not in AUTO_STRATEGIES:
            raise ValueError(f"自动策略只能是 {' / '.join(AUTO_STRATEGIES)}")
        merged["auto_strategy"] = strategy
    if "manual_targets" in fields:
        merged["manual_targets"] = _parse_manual_targets(fields["manual_targets"])
    if "record_friend_profile" in fields:
        merged["record_friend_profile"] = bool(
            _flag(fields["record_friend_profile"], "采集同时记录好友信息开关"))
    if "share_friend_to_plaza" in fields:
        merged["share_friend_to_plaza"] = bool(
            _flag(fields["share_friend_to_plaza"], "分享好友信息到好友广场开关"))
    # Gate 22A-fix4：纯种/主题优先与建库节奏等高级设置
    if "prefer_pure_easy_theme" in fields:
        merged["prefer_pure_easy_theme"] = bool(
            _flag(fields["prefer_pure_easy_theme"], "纯种与易识别主题优先开关"))
    if "mixed_garden_strategy" in fields:
        strategy = str(fields["mixed_garden_strategy"] or "").strip().lower()
        if strategy not in MIXED_GARDEN_STRATEGIES:
            raise ValueError(
                f"混合园处理策略只能是 {' / '.join(MIXED_GARDEN_STRATEGIES)}")
        merged["mixed_garden_strategy"] = strategy
    if "profile_refresh_days" in fields:
        merged["profile_refresh_days"] = _int_range(
            fields["profile_refresh_days"], "资料刷新周期",
            PROFILE_REFRESH_MIN, PROFILE_REFRESH_MAX)
    if "profile_build_limit" in fields:
        merged["profile_build_limit"] = _int_range(
            fields["profile_build_limit"], "单次建库上限",
            PROFILE_BUILD_LIMIT_MIN, PROFILE_BUILD_LIMIT_MAX)
    if "max_harvest_per_friend" in fields:
        merged["max_harvest_per_friend"] = _int_range(
            fields["max_harvest_per_friend"], "单好友最多采集",
            MAX_HARVEST_PER_FRIEND_MIN, MAX_HARVEST_PER_FRIEND_MAX)
    if "bottom_bar_max_pages" in fields:
        merged["bottom_bar_max_pages"] = _int_range(
            fields["bottom_bar_max_pages"], "底条最多翻页次数",
            BOTTOM_BAR_MAX_PAGES_MIN, BOTTOM_BAR_MAX_PAGES_MAX)
    # Gate 22A-v3：执行时段（模式 + 起止 HH:MM，支持跨午夜区间）
    if "schedule_mode" in fields:
        mode = str(fields["schedule_mode"] or "").strip().lower()
        if mode not in SCHEDULE_MODES:
            raise ValueError(f"执行时段模式只能是 {' / '.join(SCHEDULE_MODES)}")
        merged["schedule_mode"] = mode
    for key, label in (("window_start", "执行时段开始时间"),
                       ("window_end", "执行时段结束时间")):
        if key in fields:
            value = str(fields[key] or "").strip()
            if not _WINDOW_RE.match(value):
                raise ValueError(f"{label}格式必须为 HH:MM（如 00:30）")
            merged[key] = value
    if merged.get("schedule_mode") == "night_window" and \
            str(merged.get("window_start")) == str(merged.get("window_end")):
        raise ValueError("执行时段起止时间不能相同")
    # 未开启「记录好友信息」时，分享广场必须同步关闭（严格联动）
    if not merged.get("record_friend_profile"):
        merged["share_friend_to_plaza"] = False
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
        " updated_at=?, mode_type=?, auto_strategy=?, manual_targets_json=?,"
        " record_friend_profile=?, share_friend_to_plaza=?,"
        " prefer_pure_easy_theme=?, mixed_garden_strategy=?, profile_refresh_days=?,"
        " profile_build_limit=?, max_harvest_per_friend=?, bottom_bar_max_pages=?,"
        " schedule_mode=?, window_start=?, window_end=?"
        " WHERE user_id=?",
        (int(merged["enabled"]), int(merged["daily_cap"]),
         int(merged["allow_waiting_window"]), merged["priority_mode"],
         int(merged["max_visits_per_run"]), int(merged["scroll_speed"]),
         int(merged["click_interval_ms"]), stamp, merged["mode_type"],
         merged["auto_strategy"],
         json.dumps(merged.get("manual_targets") or [], ensure_ascii=False),
         int(bool(merged.get("record_friend_profile"))),
         int(bool(merged.get("share_friend_to_plaza"))),
         int(bool(merged.get("prefer_pure_easy_theme", True))),
         str(merged.get("mixed_garden_strategy") or "pct80"),
         int(merged.get("profile_refresh_days") or 7),
         int(merged.get("profile_build_limit") or 20),
         int(merged.get("max_harvest_per_friend") or 0),
         int(merged.get("bottom_bar_max_pages") or 8),
         str(merged.get("schedule_mode") or "night_window"),
         str(merged.get("window_start") or "00:30"),
         str(merged.get("window_end") or "06:00"), uid))
    return get_config(uid, now=now, ensure=False)


def set_total_friends_observed(user_id: int, total: int) -> int:
    """Gate 22A-fix4：持久化好友列表 OCR 读到的「好友数量(N/500)」总数（只增不减）。"""
    uid = _require_user(user_id)
    try:
        value = max(0, int(total or 0))
    except (TypeError, ValueError):
        return 0
    row = db.q1("SELECT total_friends_observed FROM friend_collect_config WHERE user_id = ?", (uid,))
    if row is None:
        get_config(uid, ensure=True)
        row = db.q1("SELECT total_friends_observed FROM friend_collect_config WHERE user_id = ?",
                    (uid,))
    current = int((row or {}).get("total_friends_observed") or 0)
    value = max(current, value)
    if value != current:
        db.ex("UPDATE friend_collect_config SET total_friends_observed = ? WHERE user_id = ?",
              (value, uid))
    return value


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
    config_cap = int(config.get("daily_cap") or 200)
    recorded = max(0, int(row.get("harvested_count") or 0))
    visits = max(0, int(row.get("visits_count") or 0))
    game_used: int | None = None
    game_cap = 0
    try:
        raw_used = row.get("game_quota_used")
        raw_cap = row.get("game_quota_cap")
        if raw_used is not None:
            game_used = max(0, int(raw_used))
        if raw_cap is not None:
            game_cap = max(0, int(raw_cap))
    except (TypeError, ValueError):
        game_used, game_cap = None, 0
    has_game = game_used is not None and game_cap > 0
    used = min(game_used, game_cap) if has_game and game_used is not None else recorded
    cap = game_cap if has_game else config_cap
    if not has_game and recorded > cap:
        used = recorded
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
        "recorded_harvested_count": recorded,
        "daily_cap": cap,
        "remaining": remaining,
        "visits_count": visits,
        "last_run_at": row.get("last_run_at") or "",
        "status": str(row.get("status") or status),
        "status_label": label,
        # Gate 23C：今日配额优先采用真机「修剪次数：X/200」校准持久化快照
        "quota_source": "game" if has_game else "local",
        "game_quota": ({
            "raw": row.get("game_quota_raw"),
            "used": game_used,
            "cap": game_cap,
            "mode": str(row.get("game_quota_mode") or ""),
            "observed_at": str(row.get("game_quota_at") or ""),
        } if has_game else None),
    }


def set_game_quota(user_id: int, raw_value: Any, cap: Any, *, mode: str = "",
                   now: Any = None) -> dict[str, Any]:
    """Gate 23E：真机「修剪次数：X/200」= 已采数量/每日上限（已用口径，已证实）。

    读到合法读数立即原子落库：``today_used = max(本地今日累计, min(X, cap))``，
    绝不因读数小于本地累计而回退（Gate 23C 语义升级）；mode 仅保留 remaining
    历史兼容换算，存储口径统一为 used。返回 dict 额外携带 ``quota_full``。
    """
    uid = _require_user(user_id)
    if isinstance(raw_value, bool) or isinstance(cap, bool):
        raise ValueError("修剪次数必须是整数")
    try:
        raw = int(raw_value)
        limit = int(cap)
    except (TypeError, ValueError) as exc:
        raise ValueError("修剪次数必须是整数") from exc
    if raw < 0 or raw > 100_000 or limit < 1 or limit > 100_000:
        raise ValueError("修剪次数超出允许范围")
    mode_text = str(mode or "").strip().lower()
    if mode_text not in ("used", "remaining"):
        mode_text = "used"
    game_used = max(0, min(raw, limit)) if mode_text == "used" else max(0, limit - raw)
    day, stamp = _now_iso(now)
    with db.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO friend_collect_daily(user_id, biz_date, harvested_count,"
            " visits_count, status) VALUES (?, ?, 0, 0, 'idle')", (uid, day))
        row = conn.execute(
            "SELECT harvested_count FROM friend_collect_daily"
            " WHERE user_id = ? AND biz_date = ?", (uid, day)).fetchone()
        local_used = max(0, int(row["harvested_count"] or 0)) if row is not None else 0
        used = max(local_used, game_used)
        status_after = "done" if used >= limit else None
        conn.execute(
            "UPDATE friend_collect_daily SET game_quota_used = ?, game_quota_cap = ?,"
            " game_quota_raw = ?, game_quota_mode = 'used', game_quota_at = ?,"
            " harvested_count = ?, status = COALESCE(?, status)"
            " WHERE user_id = ? AND biz_date = ?",
            (used, limit, raw, stamp, used, status_after, uid, day))
    return {"user_id": uid, "biz_date": day, "raw": raw, "cap": limit,
            "mode": "used", "used": used, "observed_at": stamp,
            "quota_full": used >= limit}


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
                 nickname: str = "", star_id: str = "",
                 planets: int | None = None, total_flowers: int | None = None,
                 energy: int | None = None, harvested_crop_name: str = "",
                 now: Any = None) -> dict[str, Any]:
    """写入单次拜访流水并原子累加配额（超过每日上限截断）。

    Gate 23E：流水携带个人资料真实昵称/星空 ID/星球/花朵/能量与采集花种名称；
    ``nickname`` 为 friend_roster 真实昵称（与 friend_name 不同时以 nickname 为准展示），
    历史旧行由 list_logs 按昵称 JOIN 补全。
    """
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
    profile_nick = str(nickname or "").strip()[:48]
    if profile_nick and _is_placeholder_name(profile_nick):
        profile_nick = ""
    display_name = profile_nick or name
    profile_sid = str(star_id or "").strip()[:32]
    crop_name_text = str(harvested_crop_name or "").strip()[:64]

    def _clean_int_field(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return None

    planets_value = _clean_int_field(planets)
    flowers_value = _clean_int_field(total_flowers)
    energy_value = _clean_int_field(energy)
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
            " harvested_count, crops_json, duration_sec, status, note, created_at,"
            " star_id, nickname, planets, total_flowers, energy, harvested_crop_name)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, day, name, star_value, applied,
             json.dumps(crops_list, ensure_ascii=False),
             round(max(0.0, float(duration_sec or 0.0)), 3), state, str(note or "")[:500],
             stamp, profile_sid, profile_nick, planets_value, flowers_value,
             energy_value, crop_name_text))
        log_id = int(cursor.lastrowid or 0)
    return {"id": log_id, "biz_date": day, "harvested": applied,
            "capped": wanted - applied, "harvested_count": after,
            "daily_cap": cap, "remaining": max(0, cap - after),
            "visits_count": int(row["visits_count"] or 0) + 1,
            "display_name": display_name,
            "created_at": stamp}


# ================================================================ 流水与低库存目标
def _is_placeholder_name(name: str) -> bool:
    """Gate 23E：花园顶部 OCR 残字/占位名判定（复用 farm_core 纯函数）。"""
    try:
        from ..farm_core.friend_harvest import is_placeholder_name

        return bool(is_placeholder_name(name))
    except Exception:  # noqa: BLE001 - 判定失败按可用名处理
        return False


def _roster_profile_map(uid: int, nicknames: list[str]) -> dict[str, dict[str, Any]]:
    """Gate 23E：按昵称批量取 friend_roster 最新资料行（流水 JOIN 补全用）。"""
    wanted = {str(name or "").strip() for name in nicknames if str(name or "").strip()}
    if not wanted:
        return {}
    try:
        rows = db.q(
            "SELECT nickname, star_id, star_level, planet_count, flower_count,"
            " energy_count FROM user_friend_roster WHERE user_id = ?", (uid,))
    except Exception:  # noqa: BLE001 - 资料库不可用时流水字段留空
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        nick = str(row.get("nickname") or "").strip()
        if nick in wanted and nick not in out:
            out[nick] = dict(row)
    return out


def _log_view(row: dict[str, Any], profile: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        crops = json.loads(row.get("crops_json") or "[]")
    except (TypeError, ValueError):
        crops = []
    # Gate 23E：历史旧行按昵称 JOIN friend_roster 补全资料字段（行内已有值优先）
    joined = dict(profile or {})

    def _pick(key: str, fallback_keys: tuple[str, ...] = ()) -> Any:
        value = row.get(key)
        if value is not None and str(value) != "":
            return value
        for fallback in fallback_keys:
            value = joined.get(fallback)
            if value is not None and str(value) != "":
                return value
        return joined.get(key)

    nickname = str(_pick("nickname") or "")
    if not nickname or _is_placeholder_name(nickname):
        nickname = ""
    star_id = str(_pick("star_id") or "")
    planets = _pick("planets", ("planet_count",))
    flowers = _pick("total_flowers", ("flower_count",))
    energy = _pick("energy", ("energy_count",))
    # Gate 23E：展示昵称——资料昵称 > 非占位 friend_name > 未知好友（残字 O/个 严禁展示）
    raw_name = str(row.get("friend_name") or "")
    display_name = nickname or ("" if _is_placeholder_name(raw_name) else raw_name)
    return {
        "id": int(row.get("id") or 0),
        "biz_date": str(row.get("biz_date") or ""),
        "friend_name": display_name or raw_name,
        "friend_star": (int(row["friend_star"]) if row.get("friend_star") is not None else None),
        "harvested_count": int(row.get("harvested_count") or 0),
        "crops": crops if isinstance(crops, list) else [],
        "duration_sec": float(row.get("duration_sec") or 0.0),
        "status": str(row.get("status") or "ok"),
        "note": str(row.get("note") or ""),
        "created_at": str(row.get("created_at") or ""),
        # Gate 23E：资料字段（collected_at 与 created_at 同源，供前端统一命名）
        "collected_at": str(row.get("created_at") or ""),
        "nickname": display_name or "未知好友",
        "star_id": star_id,
        "planets": (int(planets) if planets is not None else None),
        "total_flowers": (int(flowers) if flowers is not None else None),
        "energy": (int(energy) if energy is not None else None),
        "harvested_crop_name": str(row.get("harvested_crop_name") or ""),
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
    chosen_date = str(date or "").strip() or today
    where = "user_id = ? AND biz_date = ?"
    params: list[Any] = [uid, chosen_date]
    # Gate 23C：今日流水严格按 Asia/Shanghai 当日 00:00:00 起过滤，杜绝昨日记录串日
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", chosen_date):
        where += " AND created_at >= ?"
        params.append(f"{chosen_date}T00:00:00+08:00")
    total_row = db.q1(f"SELECT count(*) AS n FROM friend_collect_logs WHERE {where}", params) or {}
    total = int(total_row.get("n") or 0)
    total_pages = max(1, math.ceil(total / size)) if total else 0
    page_no = min(page_no, max(1, total_pages))
    offset = (page_no - 1) * size
    rows = db.q(
        f"SELECT * FROM friend_collect_logs WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        [*params, size, offset])
    # Gate 23E：页内行按昵称关联 friend_roster 补全资料字段（历史旧行 JOIN 补全）
    profile_map = _roster_profile_map(uid, [str(row.get("friend_name") or "") for row in rows])
    summary_rows = db.q(
        f"SELECT friend_name, count(*) AS visits, COALESCE(sum(harvested_count), 0) AS harvested,"
        f" max(created_at) AS last_at FROM friend_collect_logs WHERE {where}"
        f" GROUP BY friend_name ORDER BY harvested DESC, visits DESC, friend_name LIMIT 20",
        params)
    return {
        "logs": [_log_view(row, profile_map.get(str(row.get("friend_name") or "")))
                 for row in rows],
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
    mode_type = str(config.get("mode_type") or "auto")
    if mode_type == "manual":
        pending = manual_remaining_targets(config.get("manual_targets") or [], uid, now=now)
        if not pending:
            return {"available": False, "remaining": remaining, "targets": [],
                    "reason": "no_targets", "daily_cap": int(daily.get("daily_cap") or 200)}
        return {"available": True, "remaining": remaining,
                "targets": [item["crop_code"] for item in pending],
                "target_details": pending,
                "daily_cap": int(daily.get("daily_cap") or 200),
                "mode_type": "manual"}
    if (config.get("priority_mode") == "low_stock_only"
            or config.get("auto_strategy") == "low_stock") and not targets:
        return {"available": False, "remaining": remaining, "targets": [],
                "reason": "no_targets", "daily_cap": int(daily.get("daily_cap") or 200)}
    return {"available": True, "remaining": remaining,
            "targets": [item["crop_code"] for item in targets],
            "target_details": targets,
            "daily_cap": int(daily.get("daily_cap") or 200),
            "priority_mode": config.get("priority_mode"),
            "mode_type": mode_type,
            "auto_strategy": config.get("auto_strategy")}


# ================================================================ 今日花种统计 / 手动目标进度
def today_crop_counts(user_id: int, *, now: Any = None) -> dict[str, int]:
    """今日各花种采集朵数（按流水 crops_json 统计；未知花种记入 mixed）。"""
    uid = _require_user(user_id)
    day = biz_date(now)
    rows = db.q(
        "SELECT crops_json, harvested_count FROM friend_collect_logs"
        " WHERE user_id = ? AND biz_date = ?", (uid, day))
    counts: dict[str, int] = {}
    for row in rows:
        try:
            crops = json.loads(row.get("crops_json") or "[]")
        except (TypeError, ValueError):
            crops = []
        named = [str(item).strip() for item in (crops if isinstance(crops, list) else [])
                 if str(item or "").strip() and str(item).strip() != "mixed"]
        if named:
            for name in named:
                counts[name] = counts.get(name, 0) + 1
        else:
            harvested = int(row.get("harvested_count") or 0)
            if harvested > 0:
                counts["mixed"] = counts.get("mixed", 0) + harvested
    return counts


def today_crop_stats(user_id: int, *, now: Any = None) -> dict[str, Any]:
    """今日不重复花种数与明细（供 4 格 KPI「采集种类」与提示）。"""
    counts = today_crop_counts(user_id, now=now)
    named = {name: value for name, value in counts.items() if name != "mixed" and value > 0}
    details = [{"name": name, "count": int(value)}
               for name, value in sorted(named.items(), key=lambda kv: (-kv[1], kv[0]))]
    if not details and int(counts.get("mixed") or 0) > 0:
        details = [{"name": "混合花种", "count": int(counts["mixed"])}]
    return {"today_crop_kinds": len(details), "today_crops": details}


def manual_remaining_targets(targets: list[dict[str, Any]], user_id: int, *,
                             now: Any = None) -> list[dict[str, Any]]:
    """手动目标清单逐项比对今日已采朵数，返回未达标项（含 remaining）。"""
    counts = today_crop_counts(user_id, now=now)
    out: list[dict[str, Any]] = []
    for item in targets or []:
        name = str(item.get("crop_name") or item.get("crop_code") or "")
        code = str(item.get("crop_code") or "")
        target = int(item.get("target_qty") or 0)
        done = int(counts.get(name, 0) or counts.get(code, 0) or 0)
        remaining = max(0, target - done)
        if remaining > 0:
            out.append({"crop_code": code, "crop_name": name, "target_qty": target,
                        "harvested": done, "remaining": remaining})
    return out


def _profile_build_status(record_enabled: bool, roster_total: int, observed_total: int) -> str:
    """Gate 22A-fix4：好友资料库建库状态（building / incremental_ready / done / off）。"""
    if not record_enabled:
        return "off"
    if observed_total <= 0:
        return "building" if roster_total == 0 else "incremental_ready"
    if roster_total >= observed_total:
        return "done"
    return "building" if roster_total == 0 else "incremental_ready"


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
    crop_stats = today_crop_stats(uid, now=now)
    try:
        from . import friend_roster

        roster_total = friend_roster.roster_count(uid)
    except Exception:  # noqa: BLE001
        roster_total = 0
    harvested_today = int(daily.get("harvested_count") or 0)
    visits_today = int(daily.get("visits_count") or 0)
    cap = int(daily.get("daily_cap") or 200)
    return {
        "config": config,
        "daily": {**daily, "status_label": label},
        "quota": {
            "harvested_count": harvested_today,
            "daily_cap": cap,
            "remaining": int(daily.get("remaining") or 0),
            "visits_count": visits_today,
        },
        # Gate 22A-v2：单行 4 格 KPI（今日配额 / 拜访好友 / 采集花朵 / 采集种类）
        "today_harvested": harvested_today,
        "daily_cap": cap,
        "quota_source": str(daily.get("quota_source") or "local"),
        "game_quota": daily.get("game_quota"),
        "today_visits": visits_today,
        "today_crop_kinds": int(crop_stats.get("today_crop_kinds") or 0),
        "today_crops": crop_stats.get("today_crops") or [],
        "roster_count": roster_total,
        # Gate 22A-v3：执行时段状态（自动等待窗是否允许 + 当前时段说明）
        "schedule_mode": str(config.get("schedule_mode") or "night_window"),
        "schedule_mode_label": str(config.get("schedule_mode_label") or "深夜时段"),
        "window_start": str(config.get("window_start") or "00:30"),
        "window_end": str(config.get("window_end") or "06:00"),
        "schedule_window_text": str(config.get("schedule_window_text") or "00:30–06:00"),
        "in_schedule_window": in_schedule_window(config, now=now),
        # Gate 22A-fix4：好友资料库建库进度（前端进度条分母 N 来自好友列表 OCR）
        "total_friends_observed": int(config.get("total_friends_observed") or 0),
        "profile_build_status": _profile_build_status(
            bool(config.get("record_friend_profile")), roster_total,
            int(config.get("total_friends_observed") or 0)),
        "mode_type": str(config.get("mode_type") or "auto"),
        "mode_type_label": str(config.get("mode_type_label") or "自动模式"),
        "auto_strategy": str(config.get("auto_strategy") or "high_star"),
        "auto_strategy_label": str(config.get("auto_strategy_label") or "高星优先"),
        "manual_targets": config.get("manual_targets") or [],
        "record_friend_profile": bool(config.get("record_friend_profile")),
        "share_friend_to_plaza": bool(config.get("share_friend_to_plaza")),
        "runtime": runtime,
        "device_busy": bool(device.get("busy")),
        "device": device,
        "status_label": label,
        "low_stock_targets": targets,
        "priority_targets": targets,
        "priority_modes": [
            {"value": mode, "label": PRIORITY_LABELS[mode]} for mode in PRIORITY_MODES
        ],
        "mode_types": [
            {"value": mode, "label": MODE_LABELS[mode]} for mode in MODE_TYPES
        ],
        "auto_strategies": [
            {"value": strategy, "label": AUTO_STRATEGY_LABELS[strategy]}
            for strategy in AUTO_STRATEGIES
        ],
        "server_time": _now_iso(now)[1],
    }
