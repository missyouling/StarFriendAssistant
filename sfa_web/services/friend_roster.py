"""Gate 22A-v2：个人好友库（`user_friend_roster`）与好友广场池（`plaza_friends`，DB v28）。

· 好友资料卡 OCR 字段 → 保守合并写入个人好友库（按 user_id + star_id 唯一）；
· 7 天节流：距上次记录资料不足 7 天（或从未记录）判定是否需要重新采集；
· 开启分享时同步 upsert 好友广场池，仅写入游戏内公开展示字段；
· 所有异常由调用方隔离，绝不阻塞正常采花流程。
"""
from __future__ import annotations

import time
from typing import Any

from .. import db

PROFILE_REFRESH_SECONDS = 7 * 24 * 3600
ROSTER_FIELDS = ("nickname", "star_level", "planet_count", "flower_count",
                 "energy_count", "badge_count")


def _now_ts(now: Any = None) -> int:
    if isinstance(now, bool):
        return int(time.time())
    if isinstance(now, int | float):
        return int(now)
    if hasattr(now, "timestamp"):
        try:
            return int(now.timestamp())
        except Exception:  # noqa: BLE001
            return int(time.time())
    return int(time.time())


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


def _clean_text(value: Any, limit: int = 64) -> str:
    return str(value if value is not None else "").strip()[:limit]


def _clean_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def normalize_profile(fields: dict[str, Any]) -> dict[str, Any]:
    """把个人资料 OCR 字段归一化为好友库列（兼容 game_profile 字段名）。"""
    src = dict(fields or {})
    star_id = _clean_text(src.get("star_id"), 32)
    nickname = _clean_text(src.get("nickname") or src.get("game_nickname"), 48)
    star_level = _clean_int(src.get("star_level"))
    return {
        "star_id": star_id,
        "nickname": nickname,
        "star_level": star_level,
        "planet_count": _clean_int(src.get("planet_count", src.get("planets_count"))),
        "flower_count": _clean_int(src.get("flower_count", src.get("total_flowers"))),
        "energy_count": _clean_int(src.get("energy_count", src.get("total_energy"))),
        "badge_count": _clean_int(src.get("badge_count", src.get("badges_count"))),
    }


def get_roster_entry(user_id: int, *, star_id: str = "", nickname: str = "") -> dict[str, Any] | None:
    uid = _require_user(user_id)
    sid = _clean_text(star_id, 32)
    nick = _clean_text(nickname, 48)
    if sid:
        row = db.q1("SELECT * FROM user_friend_roster WHERE user_id = ? AND star_id = ?",
                    (uid, sid))
        if row:
            return dict(row)
    if nick:
        row = db.q1(
            "SELECT * FROM user_friend_roster WHERE user_id = ? AND nickname = ?"
            " ORDER BY last_profiled_at DESC, id DESC LIMIT 1", (uid, nick))
        if row:
            return dict(row)
    return None


def profile_capture_due(user_id: int, *, star_id: str = "", nickname: str = "",
                        now: Any = None, refresh_days: int | None = None) -> bool:
    """距上次记录资料是否已超过刷新周期（默认 7 天；从未记录 → True）。"""
    entry = get_roster_entry(user_id, star_id=star_id, nickname=nickname)
    if entry is None:
        return True
    last = int(entry.get("last_profiled_at") or 0)
    if last <= 0:
        return True
    window = PROFILE_REFRESH_SECONDS
    if refresh_days is not None:
        try:
            days = max(1, min(90, int(refresh_days)))
            window = days * 24 * 3600
        except (TypeError, ValueError):
            window = PROFILE_REFRESH_SECONDS
    return _now_ts(now) - last >= window


def _upsert_plaza(conn: Any, profile: dict[str, Any], user_id: int, stamp: int) -> None:
    conn.execute(
        "INSERT INTO plaza_friends(star_id, nickname, star_level, planet_count, flower_count,"
        " energy_count, badge_count, source, contributor_user_id, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 'friend_collect', ?, ?)"
        " ON CONFLICT(star_id) DO UPDATE SET"
        " nickname = COALESCE(NULLIF(excluded.nickname, ''), plaza_friends.nickname),"
        " star_level = COALESCE(excluded.star_level, plaza_friends.star_level),"
        " planet_count = COALESCE(excluded.planet_count, plaza_friends.planet_count),"
        " flower_count = COALESCE(excluded.flower_count, plaza_friends.flower_count),"
        " energy_count = COALESCE(excluded.energy_count, plaza_friends.energy_count),"
        " badge_count = COALESCE(excluded.badge_count, plaza_friends.badge_count),"
        " source = excluded.source, contributor_user_id = excluded.contributor_user_id,"
        " updated_at = excluded.updated_at",
        (profile["star_id"], profile["nickname"], profile["star_level"],
         profile["planet_count"], profile["flower_count"], profile["energy_count"],
         profile["badge_count"], user_id, stamp))


def save_friend_profile(user_id: int, fields: dict[str, Any], *,
                        share_to_plaza: bool = False,
                        star_level: int | None = None,
                        now: Any = None) -> dict[str, Any]:
    """保守合并写入个人好友库；star_id 有效且开启分享时同步写入好友广场池。"""
    uid = _require_user(user_id)
    profile = normalize_profile(fields)
    if star_level is not None and profile["star_level"] is None:
        profile["star_level"] = _clean_int(star_level)
    if not profile["star_id"]:
        return {"saved": False, "reason": "no_star_id", "shared_to_plaza": False}
    stamp = _now_ts(now)
    shared = False
    with db.tx() as conn:
        # Gate 22A-v3：若此前列表极速初筛已用 list:<昵称> 占位入库，先升级为真实 star_id
        if profile["nickname"]:
            placeholder = f"list:{profile['nickname']}"[:64]
            has_real = conn.execute(
                "SELECT 1 FROM user_friend_roster WHERE user_id = ? AND star_id = ?",
                (uid, profile["star_id"])).fetchone()
            holder = conn.execute(
                "SELECT id FROM user_friend_roster WHERE user_id = ? AND star_id = ?",
                (uid, placeholder)).fetchone()
            if holder is not None:
                if has_real:
                    conn.execute("DELETE FROM user_friend_roster WHERE id = ?",
                                 (int(holder["id"]),))
                else:
                    conn.execute(
                        "UPDATE user_friend_roster SET star_id = ? WHERE id = ?",
                        (profile["star_id"], int(holder["id"])))
        conn.execute(
            "INSERT INTO user_friend_roster(user_id, star_id, nickname, star_level,"
            " planet_count, flower_count, energy_count, badge_count,"
            " last_profiled_at, last_visited_at, visit_count, total_harvested,"
            " shared_to_plaza, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)"
            " ON CONFLICT(user_id, star_id) DO UPDATE SET"
            " nickname = COALESCE(NULLIF(excluded.nickname, ''), user_friend_roster.nickname),"
            " star_level = COALESCE(excluded.star_level, user_friend_roster.star_level),"
            " planet_count = COALESCE(excluded.planet_count, user_friend_roster.planet_count),"
            " flower_count = COALESCE(excluded.flower_count, user_friend_roster.flower_count),"
            " energy_count = COALESCE(excluded.energy_count, user_friend_roster.energy_count),"
            " badge_count = COALESCE(excluded.badge_count, user_friend_roster.badge_count),"
            " last_profiled_at = excluded.last_profiled_at,"
            " shared_to_plaza = MAX(user_friend_roster.shared_to_plaza, excluded.shared_to_plaza),"
            " updated_at = excluded.updated_at",
            (uid, profile["star_id"], profile["nickname"], profile["star_level"],
             profile["planet_count"], profile["flower_count"], profile["energy_count"],
             profile["badge_count"], stamp, 1 if share_to_plaza else 0, stamp))
        if share_to_plaza:
            _upsert_plaza(conn, profile, uid, stamp)
            shared = True
    row = db.q1("SELECT * FROM user_friend_roster WHERE user_id = ? AND star_id = ?",
                (uid, profile["star_id"]))
    return {"saved": True, "star_id": profile["star_id"], "nickname": profile["nickname"],
            "roster_id": int(row["id"]) if row else 0, "shared_to_plaza": shared,
            "entry": dict(row) if row else None}


def record_friend_visit(user_id: int, *, star_id: str = "", nickname: str = "",
                        star_level: int | None = None, harvested: int = 0,
                        now: Any = None) -> dict[str, Any]:
    """累加好友拜访统计（仅已收录或已解析 star_id 的好友）。"""
    uid = _require_user(user_id)
    sid = _clean_text(star_id, 32)
    nick = _clean_text(nickname, 48)
    try:
        gained = max(0, int(harvested or 0))
    except (TypeError, ValueError):
        gained = 0
    stamp = _now_ts(now)
    entry = get_roster_entry(uid, star_id=sid, nickname=nick)
    if entry is None:
        if not sid:
            return {"updated": False, "reason": "not_in_roster"}
        db.ex(
            "INSERT INTO user_friend_roster(user_id, star_id, nickname, star_level,"
            " last_profiled_at, last_visited_at, visit_count, total_harvested,"
            " shared_to_plaza, updated_at) VALUES (?, ?, ?, ?, 0, ?, 1, ?, 0, ?)",
            (uid, sid, nick, _clean_int(star_level), stamp, gained, stamp))
        return {"updated": True, "star_id": sid, "visit_count": 1,
                "total_harvested": gained}
    with db.tx() as conn:
        conn.execute(
            "UPDATE user_friend_roster SET last_visited_at = ?,"
            " visit_count = visit_count + 1, total_harvested = total_harvested + ?,"
            " star_level = COALESCE(?, star_level),"
            " nickname = COALESCE(NULLIF(?, ''), nickname), updated_at = ?"
            " WHERE id = ?",
            (stamp, gained, _clean_int(star_level), nick, stamp, int(entry["id"])))
    return {"updated": True, "star_id": str(entry.get("star_id") or sid),
            "visit_count": int(entry.get("visit_count") or 0) + 1,
            "total_harvested": int(entry.get("total_harvested") or 0) + gained}


def upsert_list_entry(user_id: int, nickname: str, star_domain: str = "",
                      has_scissors: bool = True, now: Any = None) -> dict[str, Any]:
    """Gate 22A-v3：列表极速初筛落库（仅昵称 + 📍星域 + 是否有剪刀，不消耗配额）。

    使用 `list:<昵称>` 占位 star_id 便于后续深度资料采集时合并升级为真实 ID。
    """
    uid = _require_user(user_id)
    nick = _clean_text(nickname, 48)
    if not nick:
        return {"saved": False, "reason": "no_nickname"}
    domain = _clean_text(star_domain, 24)
    scissors = 1 if has_scissors else 0
    stamp = _now_ts(now)
    entry = get_roster_entry(uid, nickname=nick)
    if entry is not None:
        db.ex(
            "UPDATE user_friend_roster SET nickname = ?, star_domain = ?,"
            " has_scissors = MAX(has_scissors, ?), updated_at = ? WHERE id = ?",
            (nick, domain, scissors, stamp, int(entry["id"])))
        return {"saved": True, "updated": True, "roster_id": int(entry["id"]),
                "star_id": str(entry.get("star_id") or "")}
    placeholder = f"list:{nick}"[:64]
    db.ex(
        "INSERT INTO user_friend_roster(user_id, star_id, nickname, star_domain,"
        " has_scissors, last_profiled_at, last_visited_at, visit_count,"
        " total_harvested, shared_to_plaza, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?)"
        " ON CONFLICT(user_id, star_id) DO UPDATE SET"
        " star_domain = excluded.star_domain,"
        " has_scissors = MAX(user_friend_roster.has_scissors, excluded.has_scissors),"
        " updated_at = excluded.updated_at",
        (uid, placeholder, nick, domain, scissors, stamp))
    row = db.q1("SELECT id FROM user_friend_roster WHERE user_id = ? AND star_id = ?",
                (uid, placeholder))
    return {"saved": True, "updated": False, "roster_id": int(row["id"]) if row else 0,
            "star_id": placeholder}


def roster_domains(user_id: int) -> dict[str, str]:
    """Gate 22A-v3：返回 {昵称: 📍星域} 供定向采集排序（高阶星域优先）。"""
    uid = _require_user(user_id)
    rows = db.q("SELECT nickname, star_domain FROM user_friend_roster WHERE user_id = ?",
                (uid,))
    out: dict[str, str] = {}
    for row in rows:
        nick = str(row.get("nickname") or "").strip()
        if nick:
            out[nick] = str(row.get("star_domain") or "").strip()
    return out


def roster_count(user_id: int) -> int:
    uid = _require_user(user_id)
    row = db.q1("SELECT count(*) AS n FROM user_friend_roster WHERE user_id = ?", (uid,))
    return int((row or {}).get("n") or 0)


def roster_nicknames(user_id: int) -> set[str]:
    """Gate 22A-fix4：已建库好友昵称集合（断点续建时跳过已入库，不重复扫）。"""
    uid = _require_user(user_id)
    rows = db.q("SELECT nickname FROM user_friend_roster WHERE user_id = ?", (uid,))
    return {str(row.get("nickname") or "").strip() for row in rows if str(row.get("nickname") or "").strip()}


def update_garden_traits(user_id: int, *, star_id: str = "", nickname: str = "",
                         garden_theme: str = "", crop_variety_count: int = 0,
                         is_pure_garden: bool = False, recent_crop_code: str = "",
                         now: Any = None) -> bool:
    """Gate 22A-fix4：写入好友地块主题与纯种画像（已入库按 star_id/nickname 更新；
    未入库但有 star_id 时插入轻量存根，供后续断点续传）。"""
    uid = _require_user(user_id)
    theme = _clean_text(garden_theme, 16) or "standard"
    code = _clean_text(recent_crop_code, 64)
    try:
        variety = max(0, int(crop_variety_count or 0))
    except (TypeError, ValueError):
        variety = 0
    pure = 1 if is_pure_garden else 0
    stamp = _now_ts(now)
    entry = get_roster_entry(uid, star_id=star_id, nickname=nickname)
    if entry is not None:
        db.ex(
            "UPDATE user_friend_roster SET garden_theme = ?, crop_variety_count = ?,"
            " is_pure_garden = ?, recent_crop_code = ?, updated_at = ? WHERE id = ?",
            (theme, variety, pure, code, stamp, int(entry["id"])))
        return True
    sid = _clean_text(star_id, 32)
    if not sid:
        return False
    db.ex(
        "INSERT INTO user_friend_roster(user_id, star_id, nickname, garden_theme,"
        " crop_variety_count, is_pure_garden, recent_crop_code, last_profiled_at,"
        " last_visited_at, visit_count, total_harvested, shared_to_plaza, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 1, 0, 0, ?)"
        " ON CONFLICT(user_id, star_id) DO UPDATE SET"
        " nickname = COALESCE(NULLIF(excluded.nickname, ''), user_friend_roster.nickname),"
        " garden_theme = excluded.garden_theme,"
        " crop_variety_count = excluded.crop_variety_count,"
        " is_pure_garden = excluded.is_pure_garden,"
        " recent_crop_code = excluded.recent_crop_code,"
        " updated_at = excluded.updated_at",
        (uid, sid, _clean_text(nickname, 48), theme, variety, pure, code, stamp, stamp))
    return True


def roster_traits_map(user_id: int) -> dict[str, dict[str, Any]]:
    """Gate 22A-fix4：返回 {nickname: {garden_theme, is_pure_garden, star_level}} 供调度排序。"""
    uid = _require_user(user_id)
    rows = db.q(
        "SELECT nickname, star_level, garden_theme, is_pure_garden, crop_variety_count,"
        " star_domain, has_scissors, last_profiled_at"
        " FROM user_friend_roster WHERE user_id = ?", (uid,))
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        nick = str(row.get("nickname") or "").strip()
        if nick:
            out[nick] = dict(row)
    return out


def list_roster(user_id: int, *, limit: int = 100) -> list[dict[str, Any]]:
    uid = _require_user(user_id)
    size = max(1, min(500, int(limit or 100)))
    rows = db.q(
        "SELECT * FROM user_friend_roster WHERE user_id = ?"
        " ORDER BY star_level IS NULL, star_level DESC, total_harvested DESC, id DESC LIMIT ?",
        (uid, size))
    return [dict(row) for row in rows]


def roster_star_level(user_id: int, nickname: str = "", star_id: str = "") -> int | None:
    try:
        entry = get_roster_entry(user_id, star_id=star_id, nickname=nickname)
    except Exception:  # noqa: BLE001
        return None
    if not entry:
        return None
    value = entry.get("star_level")
    return int(value) if value is not None else None


def plaza_count() -> int:
    row = db.q1("SELECT count(*) AS n FROM plaza_friends")
    return int((row or {}).get("n") or 0)


def list_plaza(*, limit: int = 100) -> list[dict[str, Any]]:
    size = max(1, min(500, int(limit or 100)))
    rows = db.q(
        "SELECT star_id, nickname, star_level, planet_count, flower_count, energy_count,"
        " badge_count, source, contributor_user_id, updated_at FROM plaza_friends"
        " ORDER BY star_level IS NULL, star_level DESC, updated_at DESC LIMIT ?", (size,))
    return [dict(row) for row in rows]
