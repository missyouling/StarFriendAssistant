"""Gate 21A/21B/21C/21D：数据驱动数字孪生底座服务层。

职责：
  · `crop_catalog`：18 种标准作物档案（生长时间、星球、解锁方式、完整升阶阶梯）与
    「种子 / 幼苗 / 花苞 / 成熟」四阶段样本三态覆盖统计（active / candidate / missing）；
  · `plot_twin_state`：1~24 号地块数字孪生台账（默认 1~20 解锁、21~24 未解锁）；
  · `order_slot_twin`：花园订单多槽位数字孪生（Gate 21B：动态槽位数 + 合并唤醒）；
  · `ui_theme_assets`：绿草 / 雪景双主题 8 个全局 UI 控件样本元数据。

约束：只建底座与读写服务，不改动任何既有识别 / 种植主链路行为。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .. import db
from ..farm_core import crop_rules, plot_numbering, twin_scheduler

WEB_ROOT = Path(__file__).resolve().parents[1]
CROP_ICON_DIR = WEB_ROOT / "assets" / "crops"
DEFAULT_STAGE_RATIOS: dict[str, list[float]] = {
    "seedling": [0.0, 0.35],
    "bud": [0.35, 0.95],
    "mature": [0.95, 1.0],
}
COVERAGE_STAGES = ("seed", "seedling", "bud", "mature")
COVERAGE_LABELS = {"seed": "种子", "seedling": "幼苗", "bud": "花苞", "mature": "成熟"}
PLOT_STATES = ("locked", "empty", "growing", "mature", "unknown")
DATA_SOURCES = ("server_planted", "ocr_synced", "manual", "unknown")
ORDER_SLOT_STATUSES = ("ready", "refreshing", "locked", "unknown", "pending_crop")
RESERVE_ACTIONS = ("auto", "plant", "friend_harvest")
RESERVE_ACTION_LABELS = {
    "auto": "自动",
    "plant": "直接补种",
    "friend_harvest": "仅好友采集",
}
ORDER_SLOT_STATUS_LABELS = {
    "ready": "可提交",
    "refreshing": "刷新中",
    "pending_crop": "等待作物",
    "locked": "未解锁",
    "unknown": "待同步",
}
ORDER_MERGE_WINDOW_SECONDS = 90.0
ORDER_MERGE_PAD_SECONDS = 3.0
UI_THEMES: tuple[tuple[str, str], ...] = (
    ("default_grass", "绿草主题"),
    ("winter_snow", "雪景主题"),
)
UI_CONTROLS: tuple[tuple[str, str], ...] = (
    ("go_space", "前往星空"),
    ("return_garden", "返回花园"),
    ("basket", "收获篮"),
    ("seedbar", "作物栏"),
    ("order_entry", "订单入口"),
    ("order_submit", "订单提交"),
    ("countdown_icon", "倒计时图标"),
    ("harvest_label", "可收获标签"),
)
_UI_CONTROL_KEYS = tuple(key for key, _label in UI_CONTROLS)
_UI_CONTROL_LABELS = dict(UI_CONTROLS)
_UI_THEME_LABELS = dict(UI_THEMES)
_UI_CONTROL_ORDER = {key: index for index, key in enumerate(_UI_CONTROL_KEYS)}
_UI_THEME_ORDER = {key: index for index, (key, _label) in enumerate(UI_THEMES)}
THEME_DISPLAY_LABELS: dict[str, str] = {
    "default_grass": "草地",
    "winter_snow": "雪景",
    "theme_custom": "自定义",
}
STAGE_COVERAGE_STATUSES = ("active", "candidate", "missing")

# 双主题 8 控件默认值：asset_path 相对 sfa_web/，core_inset 为中心裁剪边距百分比（0~45），
# match_threshold 保持各控件现行阈值（绿草主链零改动）。
UI_THEME_SEEDS: tuple[tuple[str, str, str, int, float], ...] = (
    ("default_grass", "go_space", "assets/farm/go_space.png", 18, 0.84),
    ("default_grass", "return_garden", "assets/farm/return_garden.png", 18, 0.84),
    ("default_grass", "basket", "assets/farm/basket.png", 22, 0.80),
    ("default_grass", "seedbar", "assets/farm/seedbar.png", 14, 0.95),
    ("default_grass", "order_entry", "assets/orders/entry.png", 14, 0.84),
    ("default_grass", "order_submit", "assets/orders/submit.png", 14, 0.84),
    ("default_grass", "countdown_icon", "assets/farm/countdown_clock.png", 12, 0.80),
    ("default_grass", "harvest_label", "assets/farm/harvest_label.png", 12, 0.85),
    ("winter_snow", "go_space", "assets/farm/go_space.png", 18, 0.84),
    ("winter_snow", "return_garden", "assets/farm/return_garden.png", 18, 0.84),
    ("winter_snow", "basket", "assets/farm/basket.png", 22, 0.80),
    ("winter_snow", "seedbar", "assets/farm/seedbar.png", 14, 0.95),
    ("winter_snow", "order_entry", "assets/orders/entry.png", 14, 0.84),
    ("winter_snow", "order_submit", "assets/orders/submit.png", 14, 0.84),
    ("winter_snow", "countdown_icon", "assets/farm/countdown_clock.png", 12, 0.80),
    ("winter_snow", "harvest_label", "assets/farm/harvest_label.png", 12, 0.85),
)

# 18 种标准作物：crop_code / name / grow_minutes / planet / unlock_method / is_unlocked /
# 社区经验 exp 档位（按档位保留，缺档 0） / seed_sample_key。
# 完整 need_qty 档位曲线统一由 crop_rules.tier_curve_for_planet(planet) 生成。
CROP_SEEDS: tuple[tuple[str, str, int, str, str, int, tuple[tuple[int, int, int], ...], str], ...] = (
    ("C01", "黄色向日葵", 1, "地球", "解锁地球获取", 1,
     ((1, 30, 5), (3, 240, 9)), "yellow"),
    ("C02", "彩色向日葵", 3, "地球", "探索地球获取", 1,
     ((1, 30, 5), (3, 240, 9)), "rainbow"),
    ("C03", "白色初心蕊", 15, "扶光星", "解锁扶光星获取", 1,
     ((1, 15, 5), (4, 210, 16)), "white_chuxin"),
    ("C04", "粉色初心蕊", 15, "扶光星", "探索扶光星获取", 1,
     ((4, 210, 16),), "pink_chuxin"),
    ("C05", "粉色筑梦花", 30, "千面星", "解锁千面星获取", 1,
     ((4, 200, 25),), "pink_zhumeng"),
    ("C06", "蓝色筑梦花", 30, "千面星", "探索千面星获取", 1,
     ((3, 80, 20),), "blue_zhumeng"),
    ("C07", "紫色听海铃", 60, "枕海星", "解锁枕海星获取", 1,
     ((3, 80, 30),), "purple_tinghai"),
    ("C08", "蓝色听海铃", 60, "枕海星", "探索枕海星获取", 1,
     ((3, 80, 30),), "blue_tinghai"),
    ("C09", "珊瑚星云球", 120, "棉云星", "解锁棉云星获取", 1, (), "coral_xingyun"),
    ("C10", "彩色星云球", 120, "棉云星", "探索棉云星获取", 1, (), "rainbow_xingyun"),
    ("C11", "黄色时光珀", 180, "凝珀星", "解锁凝珀星获取", 1, (), "gold_butterfly"),
    ("C12", "红色时光珀", 180, "凝珀星", "探索凝珀星获取", 0, (), "red_butterfly"),
    ("C13", "草莓毛绒绒", 240, "织音茧", "解锁织音茧获取", 0, (), "pink_cat_flower"),
    ("C14", "芋泥毛茸茸", 240, "织音茧", "探索织音茧获取", 0, (), ""),
    ("C15", "霞汐水晶莲", 240, "碎晶山", "解锁碎晶山获取", 0, (), ""),
    ("C16", "鎏金水晶莲", 240, "碎晶山", "探索碎晶山获取", 0, (), ""),
    ("C17", "桃汐发条葵", 240, "积木星", "解锁积木星获取", 0, (), ""),
    ("C18", "绮幻发条葵", 240, "积木星", "探索积木星获取", 0, (), ""),
)
_WHITE_STAGE_KEYS = {"white_sprout": "seedling", "white_bud": "bud", "white_mature": "mature"}
_STAGE_WORDINGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("seedling", ("sprout", "seedling", "幼苗")),
    ("bud", ("bud", "花苞")),
    ("mature", ("mature", "成熟")),
)


def _now() -> int:
    return db.now()


def canonical_stage_tiers(planet: str, community_tiers: tuple[tuple[int, int, int], ...] = ()
                          ) -> list[dict[str, int]]:
    """按星球标准曲线生成完整档位列表；保留已有社区经验 exp（缺档补 0）。

    need_qty 一律取标准曲线当日每档朵数，tier 从 1 连续编号；已有同档 exp 原样保留。
    """
    curve = crop_rules.tier_curve_for_planet(planet)
    exp_by_tier: dict[int, int] = {}
    for tier, _need, exp in community_tiers:
        try:
            number = int(tier)
            value = int(exp)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= len(curve) and value >= 0:
            exp_by_tier[number] = value
    return [
        {"tier": index, "need_qty": int(need), "exp": int(exp_by_tier.get(index, 0))}
        for index, need in enumerate(curve, 1)
    ]


def _tiers_json(tiers: list[dict[str, int]] | tuple[tuple[int, int, int], ...]) -> str:
    output: list[dict[str, int]] = []
    for item in tiers:
        if isinstance(item, dict):
            output.append({
                "tier": int(item.get("tier") or 0),
                "need_qty": int(item.get("need_qty") or 0),
                "exp": int(item.get("exp") or 0),
            })
        else:
            tier, need, exp = item
            output.append({"tier": int(tier), "need_qty": int(need), "exp": int(exp)})
    return json.dumps(output, ensure_ascii=False)


def _existing_tiers(raw: Any) -> list[dict[str, int]]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    out: list[dict[str, int]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        try:
            tier = int(item.get("tier"))
            need = int(item.get("need_qty"))
            exp = int(item.get("exp") or 0)
        except (TypeError, ValueError):
            continue
        if tier >= 1 and need >= 1 and exp >= 0:
            out.append({"tier": tier, "need_qty": need, "exp": exp})
    out.sort(key=lambda entry: entry["tier"])
    return out


def _merged_full_tiers(existing: list[dict[str, int]],
                       canonical: list[dict[str, int]]) -> list[dict[str, int]]:
    """合并已有社区 exp 到标准完整档位（已有完整档位则不覆盖管理员自定义）。"""
    if (len(existing) == len(canonical)
            and [item["tier"] for item in existing] == [item["tier"] for item in canonical]
            and all(int(item["need_qty"]) >= 1 for item in existing)):
        return existing
    by_tier = {int(item["tier"]): item for item in existing}
    merged: list[dict[str, int]] = []
    for item in canonical:
        entry = dict(item)
        old = by_tier.get(int(item["tier"]))
        if old is not None and "exp" in old:
            entry["exp"] = int(old["exp"])
        merged.append(entry)
    return merged


# ================================================================ 幂等播种

def _seed_plots_for_user(conn: Any, user_id: int, stamp: int | None = None) -> None:
    now = int(stamp if stamp is not None else _now())
    for plot_no in range(1, plot_numbering.PLOT_COUNT + 1):
        row, col = plot_numbering.plot_no_to_rc(plot_no)
        unlocked = 1 if plot_numbering.default_unlocked(plot_no) else 0
        conn.execute(
            "INSERT OR IGNORE INTO plot_twin_state(user_id, plot_no, row_idx, col_idx,"
            " is_unlocked, state, crop_code, planted_at, mature_at, data_source,"
            " last_verified_at, updated_at) VALUES (?,?,?,?,?,?,'',NULL,NULL,'unknown',NULL,?)",
            (int(user_id), plot_no, row, col, unlocked,
             "unknown" if unlocked else "locked", now),
        )


def seed_defaults(conn: Any) -> dict[str, int]:
    """幂等播种 18 种作物档案、16 条主题 UI 样本与存量用户 24 格地块台账。

    Gate 21D：旧库仅 15 种作物时自动补齐 C16~C18、为全部作物补齐完整升阶档位；
    不覆盖管理员已修改的 is_unlocked / current_tier / harvested_qty / grow_minutes。
    """
    now = _now()
    seeds_by_code = {item[0]: item for item in CROP_SEEDS}
    for order, (code, name, minutes, planet, unlock_method, unlocked, community, sample_key) in (
            enumerate(CROP_SEEDS, 1)):
        tiers = canonical_stage_tiers(planet, community)
        conn.execute(
            "INSERT OR IGNORE INTO crop_catalog(crop_code, name, grow_minutes, planet,"
            " unlock_method, is_unlocked, current_tier, harvested_qty, stage_tiers_json,"
            " stage_ratios_json, icon_path, seed_sample_key, sort_order, updated_at)"
            " VALUES (?,?,?,?,?,?,1,0,?,?,?,?,?,?)",
            (code, name, minutes, planet, unlock_method, unlocked, _tiers_json(tiers),
             json.dumps(DEFAULT_STAGE_RATIOS, ensure_ascii=False), f"assets/crops/{code}.png",
             sample_key, order, now),
        )
    # 旧 v20 库（15 种花 / 残缺档位 / 缺图标路径）幂等补齐：只补缺失与档位，不覆盖用户字段
    existing_rows = conn.execute(
        "SELECT crop_code, planet, stage_tiers_json, icon_path FROM crop_catalog").fetchall()
    existing_by_code = {str(row[0]): row for row in existing_rows}
    for code, item in seeds_by_code.items():
        row = existing_by_code.get(code)
        if row is None:
            continue
        planet = str(row[1] or item[3])
        community = item[6]
        updates: dict[str, Any] = {}
        # Gate 21E-Polish：C16~C18 等后补作物的 icon_path 幂等补齐（已有值绝不覆盖）
        if not str(row[3] or "").strip():
            updates["icon_path"] = f"assets/crops/{code}.png"
        try:
            canonical = canonical_stage_tiers(planet, community)
        except ValueError:
            canonical = None
        if canonical is not None:
            existing_tiers = _existing_tiers(row[2])
            merged = _merged_full_tiers(existing_tiers, canonical)
            if merged != existing_tiers:
                updates["stage_tiers_json"] = _tiers_json(merged)
        if not updates:
            continue
        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE crop_catalog SET {assignments}, updated_at = ? WHERE crop_code = ?",
            (*updates.values(), now, code),
        )
    for theme_id, control_key, asset_path, inset, threshold in UI_THEME_SEEDS:
        conn.execute(
            "INSERT OR IGNORE INTO ui_theme_assets(theme_id, control_key, asset_path,"
            " core_inset, match_threshold, enabled, updated_at) VALUES (?,?,?,?,?,1,?)",
            (theme_id, control_key, asset_path, inset, threshold, now),
        )
    users = conn.execute("SELECT id FROM users ORDER BY id").fetchall()
    for row in users:
        _seed_plots_for_user(conn, int(row[0]), now)
    return {"crops": len(CROP_SEEDS), "ui_assets": len(UI_THEME_SEEDS), "users": len(users)}


# ================================================================ 校验工具

def _int_range(value: Any, label: str, low: int, high: int) -> int:
    if value is None or isinstance(value, bool):
        raise ValueError(f"{label}必须是 {low}~{high} 之间的整数")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{label}必须是 {low}~{high} 之间的整数")
        try:
            number = int(text)
        except ValueError as exc:
            raise ValueError(f"{label}必须是 {low}~{high} 之间的整数") from exc
    elif isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    else:
        raise ValueError(f"{label}必须是 {low}~{high} 之间的整数")
    if not low <= number <= high:
        raise ValueError(f"{label}必须在 {low}~{high} 之间")
    return number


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


def _timestamp(value: Any, label: str) -> int | None:
    if value is None or value == "":
        return None
    return _int_range(value, label, 0, 10**12)


def _normalize_tiers(value: Any) -> list[dict[str, int]]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            items: Any = []
        else:
            try:
                items = json.loads(text)
            except ValueError as exc:
                raise ValueError("升阶阶梯必须是 JSON 数组") from exc
    else:
        items = value
    if not isinstance(items, list):
        raise ValueError("升阶阶梯必须是数组")
    output: list[dict[str, int]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("升阶阶梯每项必须是对象")
        unknown = set(item) - {"tier", "need_qty", "exp"}
        if unknown:
            raise ValueError(f"升阶阶梯包含未知字段：{', '.join(sorted(unknown))}")
        output.append({
            "tier": _int_range(item.get("tier"), "阶数", 1, 99),
            "need_qty": _int_range(item.get("need_qty"), "所需数量", 1, 10**9),
            "exp": _int_range(item.get("exp"), "经验奖励", 0, 10**9),
        })
    output.sort(key=lambda entry: entry["tier"])
    tiers = [entry["tier"] for entry in output]
    if len(set(tiers)) != len(tiers):
        raise ValueError("升阶阶梯阶数不能重复")
    return output


def _require_user(user_id: int) -> int:
    uid = _int_range(user_id, "用户 ID", 1, 10**12)
    if db.q1("SELECT id FROM users WHERE id = ?", (uid,)) is None:
        raise LookupError("用户不存在")
    return uid


TWIN_MERGE_WINDOW_SECONDS = twin_scheduler.TWIN_MERGE_WINDOW_SECONDS
PLOT_STATUS_LABELS = {
    "locked": "未解锁",
    "empty": "空地",
    "growing": "生长中",
    "mature": "可收获",
    "unknown": "待同步",
}


def _crop_meta_map() -> dict[str, dict[str, Any]]:
    rows = db.q("SELECT crop_code, name, grow_minutes FROM crop_catalog")
    return {
        str(row["crop_code"]): {
            "name": str(row["name"]),
            "grow_minutes": int(row["grow_minutes"] or 0),
        }
        for row in rows
    }


def resolve_crop_code(value: Any) -> str:
    """把作物编码（C01）或作物中文名（黄色向日葵）统一解析为 crop_code。"""
    token = str(value or "").strip()
    if not token:
        return ""
    upper = token.upper()
    row = db.q1("SELECT crop_code FROM crop_catalog WHERE crop_code = ?", (upper,))
    if row is not None:
        return str(row["crop_code"])
    row = db.q1("SELECT crop_code FROM crop_catalog WHERE name = ?", (token,))
    return str(row["crop_code"]) if row is not None else ""


def crop_grow_minutes(crop_code: str) -> int:
    code = str(crop_code or "").strip().upper()
    if not code:
        return 0
    row = db.q1("SELECT grow_minutes FROM crop_catalog WHERE crop_code = ?", (code,))
    return int(row["grow_minutes"] or 0) if row is not None else 0


def plot_twins(user_id: int) -> list[twin_scheduler.PlotTwin]:
    """读取用户 1~24 号地块并转换为纯调度数据对象（自动补齐 24 行）。"""
    uid = _require_user(user_id)
    rows = list_plots(uid)
    meta = _crop_meta_map()
    twins: list[twin_scheduler.PlotTwin] = []
    for row in rows:
        crop_code = str(row.get("crop_code") or "")
        info = meta.get(crop_code) or {}
        twins.append(twin_scheduler.PlotTwin(
            plot_no=int(row["plot_no"]),
            row=int(row["row_idx"]),
            col=int(row["col_idx"]),
            is_unlocked=bool(row.get("is_unlocked")),
            state=str(row.get("state") or "unknown"),
            crop_code=crop_code,
            grow_minutes=int(info.get("grow_minutes") or 0),
            planted_at=row.get("planted_at"),
            mature_at=row.get("mature_at"),
            data_source=str(row.get("data_source") or "unknown"),
        ))
    return twins


def plot_board(user_id: int, *, now: float | int | None = None,
               merge_window_sec: int = TWIN_MERGE_WINDOW_SECONDS,
               plot_crop_plan: dict[Any, str] | None = None,
               default_crop_code: str = "") -> dict[str, Any]:
    """Gate 21C：1~24 号地块台账实时视图（API 与 Web 面板共用）。"""
    uid = _require_user(user_id)
    now_ts = int(time.time() if now is None else now)
    rows = list_plots(uid)
    meta = _crop_meta_map()
    twins = plot_twins(uid)
    plan = twin_scheduler.plan_plot_actions(
        twins, float(now_ts), merge_window_sec=merge_window_sec,
        plot_crop_plan=plot_crop_plan, default_crop_code=default_crop_code)
    due_set = set(plan.due_plots)
    plots: list[dict[str, Any]] = []
    summary = {
        "unlocked_total": 0,
        "locked": 0,
        "growing": 0,
        "mature": 0,
        "empty": 0,
        "unknown": 0,
    }
    for row in rows:
        number = int(row["plot_no"])
        unlocked = bool(row.get("is_unlocked"))
        state = str(row.get("state") or "unknown")
        crop_code = str(row.get("crop_code") or "")
        info = meta.get(crop_code) or {}
        grow_minutes = int(info.get("grow_minutes") or 0)
        mature_at = row.get("mature_at")
        remaining: int | None = None
        is_due = number in due_set
        if not unlocked or state == "locked":
            display_state = "locked"
            remaining = None
        elif is_due:
            display_state = "mature"
            remaining = 0
        elif state == "growing":
            display_state = "growing"
            if mature_at is not None:
                remaining = max(0, int(mature_at) - now_ts)
        elif state in ("empty", "mature", "unknown"):
            display_state = state
            remaining = 0 if state == "mature" else None
        else:
            display_state = "unknown"
        if unlocked:
            summary["unlocked_total"] += 1
        else:
            summary["locked"] += 1
        if display_state == "growing":
            summary["growing"] += 1
        elif display_state == "mature":
            summary["mature"] += 1
        elif display_state == "empty":
            summary["empty"] += 1
        elif display_state == "unknown":
            summary["unknown"] += 1
        plots.append({
            "plot_no": number,
            "row_idx": int(row["row_idx"]),
            "col_idx": int(row["col_idx"]),
            "is_unlocked": unlocked,
            "state": state,
            "display_state": display_state,
            "status_label": PLOT_STATUS_LABELS.get(display_state, display_state),
            "crop_code": crop_code,
            "crop_name": str(info.get("name") or ""),
            "grow_minutes": grow_minutes,
            "planted_at": row.get("planted_at"),
            "mature_at": mature_at,
            "remaining_seconds": remaining,
            "is_due": is_due,
            "data_source": str(row.get("data_source") or "unknown"),
            "needs_sync": bool(int(row.get("needs_sync") or 0)),
            "last_verified_at": row.get("last_verified_at"),
            "updated_at": int(row.get("updated_at") or 0),
        })
    summary["locked"] = sum(1 for plot in plots if not plot["is_unlocked"])
    next_wake_at = plan.next_wakeup_at
    return {
        "user_id": uid,
        "server_now": now_ts,
        "plots": plots,
        "total": len(plots),
        "summary": summary,
        "action": plan.action,
        "due_plots": list(plan.due_plots),
        "empty_plots": list(plan.empty_plots),
        "unknown_plots": list(plan.unknown_plots),
        "needs_sync_plots": [int(plot["plot_no"]) for plot in plots
                             if plot.get("needs_sync") and plot.get("is_unlocked")],
        "next_wake_at": next_wake_at,
        "next_wake_in_seconds": (max(0, next_wake_at - now_ts)
                                 if next_wake_at is not None else None),
        "wakeup_reason": plan.wakeup_reason,
        "merge_window_seconds": plan.merge_window_sec,
        "numbering": {
            "rows": plot_numbering.ROWS,
            "cols": plot_numbering.COLS,
            "plot_count": plot_numbering.PLOT_COUNT,
            "unlocked_plots": plot_numbering.UNLOCKED_PLOTS,
            "first_plot": "top_right",
            "last_plot": "bottom_left",
        },
    }


def _validate_plot_nos(plot_nos: Any) -> list[int]:
    numbers: set[int] = set()
    for item in plot_nos:
        number = _int_range(item, "地块编号", 1, plot_numbering.PLOT_COUNT)
        numbers.add(number)
    return sorted(numbers)


def mark_plots_harvested(user_id: int, plot_nos: Any, *, now: int | None = None,
                         data_source: str = "server_planted",
                         backpack_recheck: Any = None) -> dict[str, Any]:
    """Gate 21C：原子标记一批到期地块为空地，并按作物累加 harvested_qty。"""
    uid = _require_user(user_id)
    numbers = _validate_plot_nos(plot_nos)
    stamp = int(now if now is not None else _now())
    ensure_plots(uid)
    counts: dict[str, int] = {}
    with db.tx() as conn:
        for number in numbers:
            row = conn.execute(
                "SELECT crop_code FROM plot_twin_state WHERE user_id = ? AND plot_no = ?",
                (uid, number)).fetchone()
            if row is None:
                continue
            crop_code = str(row["crop_code"] or "")
            if crop_code:
                counts[crop_code] = counts.get(crop_code, 0) + 1
            conn.execute(
                "UPDATE plot_twin_state SET state = 'empty', crop_code = '',"
                " planted_at = NULL, mature_at = NULL, data_source = ?,"
                " needs_sync = 0, last_verified_at = ?, updated_at = ?"
                " WHERE user_id = ? AND plot_no = ?",
                (data_source, stamp, stamp, uid, number),
            )
        for crop_code, qty in counts.items():
            # Gate 21G：精准收获同时累加实时库存 stock_qty（用户可在进度校准区手动修正）
            crop_row = conn.execute(
                "SELECT current_tier, harvested_qty, stage_tiers_json, stock_qty"
                " FROM crop_catalog WHERE crop_code = ?", (crop_code,)).fetchone()
            if crop_row is None:
                continue
            # Gate 21K：累加收获数后满档自动进阶（stage += 1; grown -= need，循环跨档）
            from ..farm_core import planting_strategy as _strategy

            tier_after, grown_after = _strategy.normalize_tier_state(
                dict(crop_row), current_tier=int(crop_row["current_tier"] or 1),
                harvested_qty=int(crop_row["harvested_qty"] or 0) + int(qty))
            conn.execute(
                "UPDATE crop_catalog SET current_tier = ?, harvested_qty = ?,"
                " stock_qty = stock_qty + ?, updated_at = ? WHERE crop_code = ?",
                (tier_after, grown_after, qty, stamp, crop_code))
    override_result: dict[str, Any] = {}
    try:
        from . import planting_policy

        override_result = planting_policy.reconcile_reserve_override(
            uid, now=stamp, trigger="harvest", backpack_recheck=backpack_recheck)
    except Exception:  # noqa: BLE001 - 保底状态同步失败不影响收获写回
        override_result = {}
    return {
        "plots": numbers,
        "harvested_total": sum(counts.values()),
        "harvested_by_crop": counts,
        "reserve_override": override_result,
    }


def adjust_crop_stock(user_id: int, crop_code: str, delta: int, *,
                      now: int | None = None) -> dict[str, Any]:
    """Gate 21G：按增量调整实时库存（不为负），返回调整后的库存。"""
    uid = _require_user(user_id)
    code = str(crop_code or "").strip().upper()
    if not code:
        raise ValueError("缺少作物编码")
    try:
        change = int(delta)
    except (TypeError, ValueError) as exc:
        raise ValueError("库存增量必须是整数") from exc
    stamp = int(now if now is not None else _now())
    ensure_plots(uid)
    row = db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?", (code,))
    if row is None:
        raise LookupError(f"作物不存在：{code}")
    before = int(row.get("stock_qty") or 0)
    after = max(0, before + change)
    db.ex("UPDATE crop_catalog SET stock_qty = ?, updated_at = ? WHERE crop_code = ?",
          (after, stamp, code))
    return {"crop_code": code, "before": before, "after": after, "delta": after - before}


def on_order_submitted(user_id: int, slot_no: int, *,
                       crop_code: str = "", qty: int = 1,
                       now: int | None = None) -> dict[str, Any]:
    """Gate 21G/21M：花园订单提交成功原子扣减实时库存（qty 默认为 1，不为负）。

    订单提交前识别到所需花种与数量时按 qty 扣减；未识别到作物编码时仅记录调用。
    扣减使用单条 SQL 原子 max(0, stock_qty - qty)，避免并发读改写竞态。
    """
    code = str(crop_code or "").strip().upper()
    if not code:
        return {"deducted": 0, "slot_no": int(slot_no), "crop_code": "", "qty": 0}
    try:
        amount = max(1, int(qty))
    except (TypeError, ValueError):
        amount = 1
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    try:
        ensure_plots(uid)
        row = db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?", (code,))
        if row is None:
            return {"deducted": 0, "slot_no": int(slot_no), "crop_code": code,
                    "qty": amount}
        before = int(row.get("stock_qty") or 0)
        after = max(0, before - amount)
        db.ex(
            "UPDATE crop_catalog SET stock_qty = max(0, stock_qty - ?), updated_at = ?"
            " WHERE crop_code = ?", (amount, stamp, code))
        row_after = db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?", (code,))
        after = int((row_after or {}).get("stock_qty") or after)
        return {"deducted": amount, "slot_no": int(slot_no), "crop_code": code,
                "qty": amount, "before": before, "stock_qty": after}
    except Exception:  # noqa: BLE001 - 钩子失败不影响订单提交结果
        return {"deducted": 0, "slot_no": int(slot_no), "crop_code": code,
                "qty": amount}


def mark_stock_dirty(user_id: int, *, reason: str = "",
                     now: int | None = None) -> dict[str, Any]:
    """Gate 21M：置位用户库存待校准脏标记（人为介入 / 识别置信不足）。"""
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    label = str(reason or "")[:180]
    row = db.q1("SELECT user_id FROM user_game_profile WHERE user_id = ?", (uid,))
    if row is None:
        db.ex(
            "INSERT INTO user_game_profile(user_id, collected_day, stock_dirty,"
            " stock_dirty_reason, updated_at) VALUES (?, '', 1, ?, ?)",
            (uid, label, stamp))
    else:
        db.ex(
            "UPDATE user_game_profile SET stock_dirty = 1, stock_dirty_reason = ?,"
            " updated_at = ? WHERE user_id = ?", (label, stamp, uid))
    return {"stock_dirty": True, "reason": label, "user_id": uid}


def clear_stock_dirty(user_id: int, *, now: int | None = None) -> dict[str, Any]:
    """Gate 21M：背包真值校准完成后清除库存脏标记。"""
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    row = db.q1("SELECT user_id FROM user_game_profile WHERE user_id = ?", (uid,))
    if row is None:
        db.ex(
            "INSERT INTO user_game_profile(user_id, collected_day, stock_dirty,"
            " stock_dirty_reason, updated_at) VALUES (?, '', 0, '', ?)", (uid, stamp))
    else:
        db.ex(
            "UPDATE user_game_profile SET stock_dirty = 0, stock_dirty_reason = '',"
            " updated_at = ? WHERE user_id = ?", (stamp, uid))
    return {"stock_dirty": False, "user_id": uid}


def stock_dirty_state(user_id: int) -> dict[str, Any]:
    """Gate 21M：查询库存待校准状态与最近校准/同步时间（无记录返回默认值）。"""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return {"dirty": False, "reason": "", "calibrated_at": 0, "profile_synced_at": 0}
    if uid <= 0:
        return {"dirty": False, "reason": "", "calibrated_at": 0, "profile_synced_at": 0}
    row = db.q1(
        "SELECT stock_dirty, stock_dirty_reason, backpack_synced_at, profile_synced_at"
        " FROM user_game_profile WHERE user_id = ?", (uid,)) or {}
    return {
        "dirty": bool(int(row.get("stock_dirty") or 0)),
        "reason": str(row.get("stock_dirty_reason") or ""),
        "calibrated_at": int(row.get("backpack_synced_at") or 0),
        "profile_synced_at": int(row.get("profile_synced_at") or 0),
    }


def apply_friend_harvest(user_id: int, count: int, crop_code: str = "",
                         *, now: int | None = None) -> dict[str, Any]:
    """Gate 21M：好友采集入库——识别到花种原子累加 stock_qty，未知花种置位脏标记。"""
    uid = _require_user(user_id)
    try:
        amount = max(0, int(count))
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        return {"added": 0, "crop_code": "", "stock_dirty": False}
    stamp = int(now if now is not None else _now())
    code = str(crop_code or "").strip().upper()
    if code:
        row = db.q1("SELECT crop_code FROM crop_catalog WHERE crop_code = ?", (code,))
        if row is not None:
            db.ex(
                "UPDATE crop_catalog SET stock_qty = stock_qty + ?, updated_at = ?"
                " WHERE crop_code = ?", (amount, stamp, code))
            fresh = db.q1("SELECT stock_qty FROM crop_catalog WHERE crop_code = ?", (code,)) or {}
            return {"added": amount, "crop_code": code,
                    "stock_qty": int(fresh.get("stock_qty") or 0), "stock_dirty": False}
    mark_stock_dirty(uid, reason="friend_harvest_unknown_crop", now=stamp)
    return {"added": 0, "crop_code": "", "stock_dirty": True}


def get_order_slot(user_id: int, slot_no: int) -> dict[str, Any] | None:
    """Gate 21M：读取单个订单槽位台账（不存在返回 None）。"""
    uid = _require_user(user_id)
    number = _int_range(slot_no, "槽位编号", 1, 64)
    row = db.q1("SELECT * FROM order_slot_twin WHERE user_id = ? AND slot_no = ?",
                (uid, number))
    return _slot_dict(row) if row is not None else None


def mark_plots_planted(user_id: int, items: list[dict[str, Any]], *,
                       now: int | None = None,
                       data_source: str = "server_planted") -> dict[str, Any]:
    """Gate 21C：原子写回一批已落种地块为 growing（成熟时刻 = 落种结束 + 生长分钟）。"""
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    meta = _crop_meta_map()
    ensure_plots(uid)
    planted: list[int] = []
    with db.tx() as conn:
        for item in items:
            number = _int_range(item.get("plot_no"), "地块编号", 1, plot_numbering.PLOT_COUNT)
            crop_code = str(item.get("crop_code") or "").strip().upper()
            if crop_code and crop_code not in meta:
                raise ValueError("作物编码不存在")
            planted_at = item.get("planted_at")
            planted_ts = int(planted_at) if planted_at is not None else stamp
            mature_at = item.get("mature_at")
            if mature_at is None:
                grow = int(meta.get(crop_code, {}).get("grow_minutes") or 0)
                mature_ts = planted_ts + max(1, grow) * 60
            else:
                mature_ts = int(mature_at)
            conn.execute(
                "UPDATE plot_twin_state SET state = 'growing', crop_code = ?,"
                " planted_at = ?, mature_at = ?, data_source = ?, needs_sync = 0,"
                " last_verified_at = ?, updated_at = ? WHERE user_id = ? AND plot_no = ?",
                (crop_code, planted_ts, mature_ts, data_source, stamp, stamp, uid, number),
            )
            planted.append(number)
    return {"plots": planted, "planted_total": len(planted)}


def mark_plot_drift(user_id: int, plot_no: int, *, state: str,
                    crop_code: str | None = None, planted_at: Any = ...,
                    mature_at: Any = ..., data_source: str = "ocr_synced",
                    now: int | None = None) -> dict[str, Any]:
    """Gate 21C：单格漂移自愈 —— 只修正指定地块，不触碰其他 23 格。"""
    uid = _require_user(user_id)
    number = _int_range(plot_no, "地块编号", 1, plot_numbering.PLOT_COUNT)
    target = str(state or "").strip()
    if target not in PLOT_STATES:
        raise ValueError(f"地块状态只能是 {' / '.join(PLOT_STATES)}")
    if data_source not in DATA_SOURCES:
        raise ValueError(f"数据来源只能是 {' / '.join(DATA_SOURCES)}")
    stamp = int(now if now is not None else _now())
    ensure_plots(uid)
    existing = db.q1(
        "SELECT * FROM plot_twin_state WHERE user_id = ? AND plot_no = ?", (uid, number))
    if existing is None:
        raise LookupError("地块不存在")
    if crop_code is None:
        code = str(existing.get("crop_code") or "")
    else:
        code = str(crop_code or "").strip().upper()
        if code and db.q1("SELECT crop_code FROM crop_catalog WHERE crop_code = ?",
                          (code,)) is None:
            raise ValueError("作物编码不存在")
    if target == "empty":
        code = ""
        planted_ts = None
        mature_ts = None
    else:
        planted_ts = (existing.get("planted_at") if planted_at is ...
                      else _timestamp(planted_at, "播种时间"))
        mature_ts = (existing.get("mature_at") if mature_at is ...
                     else _timestamp(mature_at, "成熟时间"))
    db.ex(
        "UPDATE plot_twin_state SET state = ?, crop_code = ?, planted_at = ?, mature_at = ?,"
        " data_source = ?, needs_sync = 0, last_verified_at = ?, updated_at = ?"
        " WHERE user_id = ? AND plot_no = ?",
        (target, code, planted_ts, mature_ts, data_source, stamp, stamp, uid, number),
    )
    # Gate 21M：地块漂移自愈 = 人为介入信号 → 置位库存待校准，等待背包真值核对
    try:
        mark_stock_dirty(uid, reason="plot_drift", now=stamp)
    except Exception:  # noqa: BLE001 - 脏标记失败不影响漂移自愈
        pass
    row = db.q1(
        "SELECT * FROM plot_twin_state WHERE user_id = ? AND plot_no = ?", (uid, number))
    return _plot_dict(row) if row is not None else {}


def mark_plots_needs_sync(user_id: int, *, now: int | None = None) -> dict[str, Any]:
    """Gate 21N：将当前用户全部已解锁地块标记为待同步（不单独唤醒手机，下轮进园全盘对账）。"""
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    ensure_plots(uid)
    with db.tx() as conn:
        cur = conn.execute(
            "UPDATE plot_twin_state SET needs_sync = 1, updated_at = ?"
            " WHERE user_id = ? AND is_unlocked = 1 AND state != 'locked'",
            (stamp, uid))
        count = int(cur.rowcount or 0)
        rows = conn.execute(
            "SELECT plot_no FROM plot_twin_state WHERE user_id = ? AND is_unlocked = 1"
            " AND state != 'locked' ORDER BY plot_no", (uid,)).fetchall()
    return {
        "plots": [int(row[0]) for row in rows],
        "total": count,
        "marked_at": stamp,
        "sync_pending": count > 0,
    }


def plots_needing_sync(user_id: int) -> list[int]:
    """Gate 21N：读取待手动对账的已解锁地块编号列表（无标记返回空列表）。"""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return []
    if uid <= 0:
        return []
    try:
        rows = db.q(
            "SELECT plot_no FROM plot_twin_state WHERE user_id = ? AND is_unlocked = 1"
            " AND state != 'locked' AND needs_sync = 1 ORDER BY plot_no", (uid,))
    except Exception:  # noqa: BLE001 - 旧库未迁移时按无标记处理
        return []
    return [int(row["plot_no"]) for row in rows]


def clear_plots_needs_sync(user_id: int, plot_nos: Any = None, *,
                           now: int | None = None) -> dict[str, Any]:
    """Gate 21N：清除待同步标记（plot_nos 为空时清除该用户全部已解锁地块）。"""
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    ensure_plots(uid)
    if plot_nos is None:
        db.ex(
            "UPDATE plot_twin_state SET needs_sync = 0, updated_at = ?"
            " WHERE user_id = ? AND needs_sync = 1", (stamp, uid))
        return {"cleared": "all", "plot_nos": [], "marked_at": stamp}
    numbers = _validate_plot_nos(plot_nos)
    with db.tx() as conn:
        for number in numbers:
            conn.execute(
                "UPDATE plot_twin_state SET needs_sync = 0, updated_at = ?"
                " WHERE user_id = ? AND plot_no = ?", (stamp, uid, number))
    return {"cleared": len(numbers), "plot_nos": numbers, "marked_at": stamp}


# ================================================================ Gate 23B：弹窗花名同步与自动解锁
POPUP_CROP_MIN_CONFIDENCE = 0.85


def _evaluate_popup_crop(conn: Any, popup: Any, *, prefix: str = "地块"
                         ) -> tuple[str, str]:
    """校验弹窗花名识别结果，返回 (crop_code, 诊断日志)。

    · 合法且置信度足够 → (code, "")；
    · 未命中 / 置信度不足 / 图鉴不存在 → ("", 1 行诊断)，调用方必须保持原 crop_code，
      绝不写入空值或乱码。
    """
    if not isinstance(popup, dict) or not popup:
        return "", ""
    text = str(popup.get("text") or "").strip()
    name = str(popup.get("name") or "").strip()
    code = str(popup.get("crop_code") or "").strip().upper()
    try:
        confidence = float(popup.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    reason = str(popup.get("reason") or "")
    accepted = popup.get("accepted")
    if (accepted is False or reason or not code
            or confidence < POPUP_CROP_MIN_CONFIDENCE):
        return "", (
            f"[数字孪生] {prefix}弹窗花名未命中或置信度不足（文本={text[:16]!r}，"
            f"置信度={confidence:.2f}，原因={reason or 'rejected'}），保持原 crop_code")
    row = conn.execute("SELECT name FROM crop_catalog WHERE crop_code = ?", (code,)).fetchone()
    if row is None:
        return "", (
            f"[数字孪生] {prefix}弹窗花名未命中作物图鉴（{name or code}，"
            f"置信度={confidence:.2f}），保持原 crop_code")
    return code, ""


def _popup_observation_provided(popup: Any) -> bool:
    return isinstance(popup, dict) and bool(popup)


# Gate 23C：自动解锁仅允许来自自家花园地块弹窗 / 作物栏扫描；背包同步只更新库存
AUTO_UNLOCK_SOURCE_ALLOW_PREFIXES = ("地块弹窗", "作物栏", "crop_bar", "plot_popup")


def _auto_unlock_source_allowed(source: Any) -> bool:
    text = str(source or "").strip().lower()
    if not text:
        return False
    return any(text.startswith(prefix.lower()) or prefix.lower() in text
               for prefix in AUTO_UNLOCK_SOURCE_ALLOW_PREFIXES)


def _auto_unlock_planet_limit(user_id: Any) -> int | None:
    """个人资料已同步星球数 planets>0 → 自动解锁总数上限 planets*2；未知返回 None。"""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return None
    if uid <= 0:
        return None
    try:
        row = db.q1("SELECT planets_count FROM user_game_profile WHERE user_id = ?", (uid,))
    except Exception:  # noqa: BLE001 - 资料表缺失/读取失败按无上限
        return None
    if not row or row.get("planets_count") is None:
        return None
    try:
        planets = int(row.get("planets_count") or 0)
    except (TypeError, ValueError):
        return None
    return planets * 2 if planets > 0 else None


def ensure_crop_unlocked(crop_code: str, *, source: str = "",
                         now: int | None = None,
                         user_id: int | None = None) -> dict[str, Any]:
    """Gate 23B/23C：把识别到的已种/已拥有作物自动标记为已解锁（幂等，保留已有进度）。

    Gate 23C 收紧：
      · 仅允许自动解锁来源为「自家花园地块弹窗」或「作物栏扫描」；背包同步等其它来源
        不得自动解锁（返回 blocked=source_not_allowed）；
      · 个人资料已同步 planets_count>0 时，已解锁总数不得超过 planets*2（返回
        blocked=planet_limit），手动勾选走 update_crop_progress 不受此限；
      · 默认 1 阶、初始培育数 0，仅更新 is_unlocked，不覆盖已有进度字段。
    """
    code = str(crop_code or "").strip().upper()
    if not code:
        raise ValueError("缺少作物编码 crop_code")
    row = db.q1("SELECT * FROM crop_catalog WHERE crop_code = ?", (code,))
    if row is None:
        raise LookupError(f"作物不存在：{code}")
    name = str(row.get("name") or code)
    if int(row.get("is_unlocked") or 0):
        return {"crop_code": code, "name": name, "is_unlocked": True,
                "newly_unlocked": False, "source": str(source or ""),
                "current_tier": int(row.get("current_tier") or 1),
                "harvested_qty": int(row.get("harvested_qty") or 0),
                "stock_qty": int(row.get("stock_qty") or 0),
                "blocked": ""}
    if not _auto_unlock_source_allowed(source):
        return {"crop_code": code, "name": name, "is_unlocked": False,
                "newly_unlocked": False, "source": str(source or ""),
                "current_tier": int(row.get("current_tier") or 1),
                "harvested_qty": int(row.get("harvested_qty") or 0),
                "stock_qty": int(row.get("stock_qty") or 0),
                "blocked": "source_not_allowed"}
    limit = _auto_unlock_planet_limit(user_id)
    unlocked_count = int(db.q1(
        "SELECT count(*) AS n FROM crop_catalog WHERE is_unlocked = 1")["n"] or 0)
    if limit is not None and unlocked_count >= limit:
        return {"crop_code": code, "name": name, "is_unlocked": False,
                "newly_unlocked": False, "source": str(source or ""),
                "current_tier": int(row.get("current_tier") or 1),
                "harvested_qty": int(row.get("harvested_qty") or 0),
                "stock_qty": int(row.get("stock_qty") or 0),
                "blocked": "planet_limit", "unlocked_count": unlocked_count,
                "planet_limit": limit}
    stamp = int(now if now is not None else _now())
    db.ex(
        "UPDATE crop_catalog SET is_unlocked = 1,"
        " current_tier = CASE WHEN current_tier IS NULL OR current_tier < 1"
        " THEN 1 ELSE current_tier END,"
        " harvested_qty = COALESCE(harvested_qty, 0), updated_at = ?"
        " WHERE crop_code = ? AND is_unlocked = 0", (stamp, code))
    fresh = db.q1("SELECT * FROM crop_catalog WHERE crop_code = ?", (code,)) or {}
    return {"crop_code": code, "name": name, "is_unlocked": True,
            "newly_unlocked": True, "source": str(source or ""),
            "current_tier": int(fresh.get("current_tier") or 1),
            "harvested_qty": int(fresh.get("harvested_qty") or 0),
            "stock_qty": int(fresh.get("stock_qty") or 0),
            "blocked": "", "unlocked_count": unlocked_count + 1,
            "planet_limit": limit}


def reconcile_batch_replant(user_id: int, items: Any, *, mature_at: Any,
                            now: int | None = None,
                            data_source: str = "ocr_synced",
                            dirty_reason: str = "manual_batch_replant",
                            popup_crop: Any = None) -> dict[str, Any]:
    """Gate 21N/23B：整批人为重种一次性原子自愈（全部剩余地块统一 growing + 最晚成熟时刻）。

    单个事务内完成所有地块写回并清除待同步标记，随后置位库存待校准脏标记
    （reason 默认 ``manual_batch_replant``），返回批量自愈摘要供引擎写运行日志。

    Gate 23B：``popup_crop`` 为弹窗花名识别结果（``{"text","name","crop_code",
    "confidence","accepted","reason"}``）。识别到合法花名且与当前
    ``plot_twin_state.crop_code`` 不一致时，同步把本批所有受影响已解锁地块的
    ``crop_code`` 与 ``maturity_at`` 在同一事务内原子更新；未命中或置信度不足则
    保持原 crop_code，并在 ``popup_diagnostics`` 返回 1 行诊断日志。
    """
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    if data_source not in DATA_SOURCES:
        data_source = "ocr_synced"
    try:
        mature_ts = int(round(float(mature_at)))
    except (TypeError, ValueError) as exc:
        raise ValueError("成熟时间必须是时间戳") from exc
    if mature_ts <= 0:
        raise ValueError("成熟时间必须是时间戳")
    ensure_plots(uid)
    plots: list[int] = []
    crop_updates: list[dict[str, Any]] = []
    popup_diagnostics: list[str] = []
    popup_observed = _popup_observation_provided(popup_crop)
    popup_code = ""
    final_code = ""
    with db.tx() as conn:
        if popup_observed:
            popup_code, popup_diag = _evaluate_popup_crop(conn, popup_crop)
            if popup_diag:
                popup_diagnostics.append(popup_diag)
        for item in items or ():
            if isinstance(item, dict):
                raw_no = item.get("plot_no")
                raw_code = str(item.get("crop_code") or "").strip().upper()
                raw_planted = item.get("planted_at")
            else:
                raw_no = item
                raw_code = ""
                raw_planted = None
            number = _int_range(raw_no, "地块编号", 1, plot_numbering.PLOT_COUNT)
            existing = conn.execute(
                "SELECT crop_code, planted_at, is_unlocked FROM plot_twin_state"
                " WHERE user_id = ? AND plot_no = ?", (uid, number)).fetchone()
            if existing is None:
                continue
            if raw_code and conn.execute(
                    "SELECT 1 FROM crop_catalog WHERE crop_code = ?", (raw_code,)).fetchone() is None:
                raw_code = ""
            existing_code = str(existing["crop_code"] or "")
            unlocked = bool(int(existing["is_unlocked"] or 0))
            if popup_observed:
                # 有弹窗观测：合法花名覆盖；未命中/低置信保持原 crop_code（绝不写空值/乱码）
                crop_code = popup_code if (popup_code and unlocked) else existing_code
            else:
                crop_code = raw_code or existing_code
            if crop_code and crop_code != existing_code:
                crop_updates.append({"plot_no": number, "from": existing_code,
                                     "to": crop_code})
            if crop_code:
                final_code = crop_code
            planted = raw_planted if raw_planted is not None else existing["planted_at"]
            planted_ts = int(planted) if planted is not None else stamp
            conn.execute(
                "UPDATE plot_twin_state SET state = 'growing', crop_code = ?,"
                " planted_at = ?, mature_at = ?, data_source = ?, needs_sync = 0,"
                " last_verified_at = ?, updated_at = ? WHERE user_id = ? AND plot_no = ?",
                (crop_code, planted_ts, mature_ts, data_source, stamp, stamp, uid, number))
            plots.append(number)
    mark_stock_dirty(uid, reason=dirty_reason, now=stamp)
    return {
        "plots": plots,
        "total": len(plots),
        "mature_at": mature_ts,
        "data_source": data_source,
        "stock_dirty": True,
        "reason": dirty_reason,
        "crop_code": final_code,
        "crop_updates": crop_updates,
        "popup_crop_code": popup_code,
        "popup_applied": bool(popup_code),
        "popup_diagnostics": popup_diagnostics,
    }


def reconcile_plot_scan(user_id: int, items: Any, *, now: int | None = None,
                        data_source: str = "ocr_synced",
                        dirty_reason: str = "manual_full_scan") -> dict[str, Any]:
    """Gate 21N/23B：同轮全盘逐格核对结果一次性原子写回台账并置位库存脏标记。

    items 每项：``{"plot_no", "state", "crop_code"?, "mature_at"?, "planted_at"?,
    "popup_crop"?}``，state 仅接受 growing / mature / empty；全部写回在同一事务内
    完成并清除待同步标记。

    Gate 23B：``popup_crop`` 为该地块弹窗花名识别结果。合法花名与当前
    ``plot_twin_state.crop_code`` 不一致时，在同一 UPDATE 中原子更新 ``crop_code``
    与 ``maturity_at``；未命中或置信度不足保持原 crop_code，并在
    ``popup_diagnostics`` 返回每格 1 行诊断日志。
    """
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    if data_source not in DATA_SOURCES:
        data_source = "ocr_synced"
    ensure_plots(uid)
    updated: list[int] = []
    by_state: dict[str, int] = {"growing": 0, "mature": 0, "empty": 0}
    crop_updates: list[dict[str, Any]] = []
    popup_diagnostics: list[str] = []
    crop_codes: dict[int, str] = {}
    with db.tx() as conn:
        for item in items or ():
            if not isinstance(item, dict):
                continue
            number = _int_range(item.get("plot_no"), "地块编号", 1, plot_numbering.PLOT_COUNT)
            target = str(item.get("state") or "").strip().lower()
            if target not in by_state:
                continue
            existing = conn.execute(
                "SELECT crop_code, planted_at, mature_at, is_unlocked FROM plot_twin_state"
                " WHERE user_id = ? AND plot_no = ?", (uid, number)).fetchone()
            if existing is None:
                continue
            existing_code = str(existing["crop_code"] or "")
            unlocked = bool(int(existing["is_unlocked"] or 0))
            raw_code = str(item.get("crop_code") or "").strip().upper()
            if raw_code and conn.execute(
                    "SELECT 1 FROM crop_catalog WHERE crop_code = ?", (raw_code,)).fetchone() is None:
                raw_code = ""
            popup = item.get("popup_crop")
            popup_observed = _popup_observation_provided(popup)
            popup_code = ""
            if popup_observed:
                popup_code, popup_diag = _evaluate_popup_crop(
                    conn, popup, prefix=f"第 {number} 号地块")
                if popup_diag:
                    popup_diagnostics.append(popup_diag)
            if target == "empty":
                conn.execute(
                    "UPDATE plot_twin_state SET state = 'empty', crop_code = '',"
                    " planted_at = NULL, mature_at = NULL, data_source = ?, needs_sync = 0,"
                    " last_verified_at = ?, updated_at = ? WHERE user_id = ? AND plot_no = ?",
                    (data_source, stamp, stamp, uid, number))
                crop_codes[number] = ""
            else:
                if popup_observed:
                    # 有弹窗观测：合法花名覆盖（仅已解锁地块）；未命中/低置信保持原 crop_code
                    crop_code = popup_code if (popup_code and unlocked) else existing_code
                else:
                    crop_code = raw_code or existing_code
                if crop_code and crop_code != existing_code:
                    crop_updates.append({"plot_no": number, "from": existing_code,
                                         "to": crop_code})
                crop_codes[number] = crop_code
                planted = item.get("planted_at")
                planted_ts = (int(planted) if planted is not None
                              else existing["planted_at"])
                mature = item.get("mature_at")
                mature_ts = (int(mature) if mature is not None
                             else existing["mature_at"])
                conn.execute(
                    "UPDATE plot_twin_state SET state = ?, crop_code = ?, planted_at = ?,"
                    " mature_at = ?, data_source = ?, needs_sync = 0,"
                    " last_verified_at = ?, updated_at = ? WHERE user_id = ? AND plot_no = ?",
                    (target, crop_code, planted_ts, mature_ts, data_source,
                     stamp, stamp, uid, number))
            updated.append(number)
            by_state[target] += 1
    if updated:
        mark_stock_dirty(uid, reason=dirty_reason, now=stamp)
    return {
        "plots": updated,
        "total": len(updated),
        "by_state": by_state,
        "stock_dirty": bool(updated),
        "reason": dirty_reason if updated else "",
        "crop_updates": crop_updates,
        "crop_codes": crop_codes,
        "popup_diagnostics": popup_diagnostics,
    }


def plot_ledger_wake_state(user_id: int, *, now: float | int | None = None) -> dict[str, Any]:
    """Gate 21N：回读地块台账最新唤醒时刻与是否必须巡检（供仅订单快路径安全判定）。"""
    now_ts = float(time.time() if now is None else now)
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return {"needs_patrol": True, "next_wake_at": None, "reason": "invalid_user",
                "needs_sync_plots": []}
    if uid <= 0:
        return {"needs_patrol": True, "next_wake_at": None, "reason": "invalid_user",
                "needs_sync_plots": []}
    try:
        rows = db.q(
            "SELECT plot_no, state, mature_at, needs_sync FROM plot_twin_state"
            " WHERE user_id = ? AND is_unlocked = 1 AND state != 'locked'"
            " ORDER BY plot_no", (uid,))
    except Exception:  # noqa: BLE001 - 台账不可读按必须巡检处理
        return {"needs_patrol": True, "next_wake_at": None, "reason": "ledger_unavailable",
                "needs_sync_plots": []}
    if not rows:
        return {"needs_patrol": True, "next_wake_at": None, "reason": "ledger_empty",
                "needs_sync_plots": []}
    needs_sync_plots = [int(row["plot_no"]) for row in rows if int(row.get("needs_sync") or 0)]
    future: list[float] = []
    reasons: list[str] = []
    if needs_sync_plots:
        reasons.append("needs_sync")
    for row in rows:
        state = str(row.get("state") or "unknown").strip().lower()
        mature_raw = row.get("mature_at")
        try:
            mature = float(mature_raw) if mature_raw is not None else None
        except (TypeError, ValueError):
            mature = None
        if state == "mature":
            reasons.append("due")
        elif state == "empty":
            reasons.append("empty")
        elif state == "unknown":
            reasons.append("unknown")
        elif state == "growing":
            if mature is None:
                reasons.append("maturityless")
            elif mature <= now_ts:
                reasons.append("due")
            else:
                future.append(mature)
    # 优先级：due > empty > unknown > needs_sync > maturityless > growing
    priority = ("due", "empty", "unknown", "needs_sync", "maturityless")
    needs_patrol = any(reason in reasons for reason in priority)
    reason = next((item for item in priority if item in reasons), "growing")
    next_wake_at = int(round(min(future))) if future else None
    if not needs_patrol and next_wake_at is None:
        needs_patrol = True
        reason = "maturityless"
    return {
        "needs_patrol": needs_patrol,
        "next_wake_at": next_wake_at,
        "reason": reason,
        "needs_sync_plots": needs_sync_plots,
    }


def reconcile_batch_growing(user_id: int, anchor_no: int, rows: Any, *,
                            mature_at: Any = None, now: int | None = None,
                            batch_window: int = 120,
                            data_source: str = "ocr_synced") -> dict[str, Any]:
    """Gate 21H：单格失配（预期成熟实际生长中/空地）时快速校准同批次关联地块。

    同批定义：同一作物编码且 ``mature_at``（或 ``planted_at``）与锚点旧值相差
    ``batch_window`` 秒以内，且当前状态仍为 mature/growing。若本次拿到了实测剩余
    时间（``mature_at`` 非空）则整批快速改写为同一成熟时刻；否则降级为 unknown
    标记需复核，下一轮由真实画面重新对齐。
    """
    uid = _require_user(user_id)
    anchor = _int_range(anchor_no, "地块编号", 1, plot_numbering.PLOT_COUNT)
    stamp = int(now if now is not None else _now())
    if data_source not in DATA_SOURCES:
        data_source = "ocr_synced"
    target_list = list(rows or ())
    anchor_row = next((item for item in target_list
                       if int(getattr(item, "plot_no", 0) or 0) == anchor), None)
    if anchor_row is None:
        return {"plots": [], "total": 0, "mode": "skipped"}
    crop_code = str(getattr(anchor_row, "crop_code", "") or "").strip().upper()
    anchor_mature = getattr(anchor_row, "mature_at", None)
    anchor_planted = getattr(anchor_row, "planted_at", None)

    def _num(value: Any) -> float | None:
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    old_mature = _num(anchor_mature)
    old_planted = _num(anchor_planted)
    observed_mature = _num(mature_at)
    targets: list[int] = []
    for item in target_list:
        try:
            number = int(getattr(item, "plot_no", 0) or 0)
        except (TypeError, ValueError):
            continue
        if number == anchor or number < 1 or number > plot_numbering.PLOT_COUNT:
            continue
        if not bool(getattr(item, "is_unlocked", False)):
            continue
        state = str(getattr(item, "state", "") or "").strip().lower()
        if state not in ("mature", "growing"):
            continue
        if crop_code and str(getattr(item, "crop_code", "") or "").strip().upper() != crop_code:
            continue
        same_batch = False
        item_mature = _num(getattr(item, "mature_at", None))
        item_planted = _num(getattr(item, "planted_at", None))
        if old_mature is not None and item_mature is not None:
            same_batch = abs(item_mature - old_mature) <= batch_window
        if not same_batch and old_planted is not None and item_planted is not None:
            same_batch = abs(item_planted - old_planted) <= batch_window
        if same_batch:
            targets.append(number)
    if not targets:
        return {"plots": [], "total": 0, "mode": "none"}
    ensure_plots(uid)
    mode = "growing" if observed_mature is not None else "unknown"
    with db.tx() as conn:
        for number in targets:
            if mode == "growing":
                conn.execute(
                    "UPDATE plot_twin_state SET state = 'growing', mature_at = ?,"
                    " data_source = ?, needs_sync = 0, last_verified_at = ?, updated_at = ?"
                    " WHERE user_id = ? AND plot_no = ?",
                    (int(round(observed_mature)), data_source, stamp, stamp, uid, number))
            else:
                conn.execute(
                    "UPDATE plot_twin_state SET state = 'unknown', mature_at = NULL,"
                    " planted_at = NULL, data_source = ?, updated_at = ?"
                    " WHERE user_id = ? AND plot_no = ?",
                    (data_source, stamp, uid, number))
    return {"plots": targets, "total": len(targets), "mode": mode,
            "mature_at": int(round(observed_mature)) if observed_mature is not None else None}


def downgrade_stale_mature_plots(user_id: int, *, exclude: Any = (),
                                 now: int | None = None,
                                 data_source: str = "ocr_synced") -> dict[str, Any]:
    """Gate 21G：连续漂移时把其余未核验的过期 mature 格统一降级为 unknown。

    用于「连续 2 轮预期 mature 实际 growing/empty」后触发一次干净的整盘重对齐，
    避免剩余过期 mature 格被逐格空转消耗 30 秒轮次。
    """
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    if data_source not in DATA_SOURCES:
        data_source = "ocr_synced"
    skip: set[int] = set()
    for item in exclude or ():
        try:
            skip.add(int(item))
        except (TypeError, ValueError):
            continue
    ensure_plots(uid)
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT plot_no FROM plot_twin_state WHERE user_id = ? AND is_unlocked = 1"
            " AND state = 'mature' ORDER BY plot_no", (uid,)).fetchall()
        targets = [int(row[0]) for row in rows if int(row[0]) not in skip]
        for number in targets:
            conn.execute(
                "UPDATE plot_twin_state SET state = 'unknown', mature_at = NULL,"
                " planted_at = NULL, data_source = ?, updated_at = ?"
                " WHERE user_id = ? AND plot_no = ?",
                (data_source, stamp, uid, number),
            )
    return {"plots": targets, "total": len(targets), "excluded": sorted(skip)}


def sync_plots_after_legacy(user_id: int, *, observed_maturity_at: Any = None,
                            now: int | None = None) -> dict[str, Any]:
    """Gate 21G：经典引擎兜底完成收种后同步地块台账。

    - 有可信未来 ``observed_maturity_at``：全部已解锁格统一写回 growing + 同一成熟时刻；
    - 否则全部置为 unknown，下一轮由经典视觉观测重新对齐（清除过期 mature 时间戳）。
    """
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    try:
        maturity = (float(observed_maturity_at)
                    if observed_maturity_at is not None else None)
    except (TypeError, ValueError):
        maturity = None
    ensure_plots(uid)
    if maturity is not None and maturity > stamp:
        mature_ts = int(round(maturity))
        with db.tx() as conn:
            cur = conn.execute(
                "UPDATE plot_twin_state SET state = 'growing', planted_at = ?, mature_at = ?,"
                " data_source = 'ocr_synced', last_verified_at = ?, updated_at = ?"
                " WHERE user_id = ? AND is_unlocked = 1 AND state != 'locked'",
                (stamp, mature_ts, stamp, stamp, uid),
            )
            count = int(cur.rowcount or 0)
        return {"mode": "growing", "plots_total": count, "mature_at": mature_ts}
    with db.tx() as conn:
        cur = conn.execute(
            "UPDATE plot_twin_state SET state = 'unknown', mature_at = NULL, planted_at = NULL,"
            " data_source = 'ocr_synced', last_verified_at = ?, updated_at = ?"
            " WHERE user_id = ? AND is_unlocked = 1 AND state != 'locked'",
            (stamp, stamp, uid),
        )
        count = int(cur.rowcount or 0)
    return {"mode": "unknown", "plots_total": count, "mature_at": None}


def sync_plot_states(user_id: int, items: list[dict[str, Any]], *,
                     now: int | None = None) -> dict[str, Any]:
    """Gate 21C：首轮视觉 bootstrap 回写地块台账（仅填充未确定格）。"""
    uid = _require_user(user_id)
    stamp = int(now if now is not None else _now())
    ensure_plots(uid)
    updated: list[int] = []
    with db.tx() as conn:
        for item in items:
            number = _int_range(item.get("plot_no"), "地块编号", 1, plot_numbering.PLOT_COUNT)
            state = str(item.get("state") or "").strip()
            if state not in PLOT_STATES:
                continue
            crop_code = str(item.get("crop_code") or "").strip().upper()
            if crop_code and conn.execute(
                    "SELECT 1 FROM crop_catalog WHERE crop_code = ?", (crop_code,)).fetchone() is None:
                crop_code = ""
            data_source = str(item.get("data_source") or "ocr_synced").strip()
            if data_source not in DATA_SOURCES:
                data_source = "ocr_synced"
            planted_at = item.get("planted_at")
            mature_at = item.get("mature_at")
            conn.execute(
                "UPDATE plot_twin_state SET state = ?, crop_code = ?, planted_at = ?,"
                " mature_at = ?, data_source = ?, needs_sync = 0, last_verified_at = ?,"
                " updated_at = ? WHERE user_id = ? AND plot_no = ?",
                (state, crop_code,
                 int(planted_at) if planted_at is not None else None,
                 int(mature_at) if mature_at is not None else None,
                 data_source, stamp, stamp, uid, number),
            )
            updated.append(number)
    return {"plots": updated, "updated_total": len(updated)}


# ================================================================ 作物档案

def _safe_json(raw: Any, fallback: Any) -> Any:
    try:
        value = json.loads(raw) if raw else fallback
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


def _icon_file(crop_code: str, icon_path: str) -> Path | None:
    token = str(icon_path or "").strip()
    if not token:
        return None
    candidate = (WEB_ROOT / token).resolve()
    base = CROP_ICON_DIR.resolve()
    if not candidate.is_relative_to(base) or not candidate.is_file():
        return None
    return candidate


def _sample_rows() -> list[dict[str, Any]]:
    return db.q(
        "SELECT id, category, name, status, params_json FROM sample_assets"
        " WHERE status IN ('active', 'candidate') AND category IN ('crop_seed', 'crop_stage')"
        " ORDER BY id")


def theme_display_label(theme_id: Any) -> str:
    token = str(theme_id or "").strip()
    if not token:
        return "通用"
    return THEME_DISPLAY_LABELS.get(token, token)


def _stage_coverage_details(crop: dict[str, Any],
                            rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Gate 21D：四阶段三态覆盖（active / candidate / missing）与已覆盖主题列表。"""
    name = str(crop["name"])
    code = str(crop["crop_code"])
    seed_key = str(crop.get("seed_sample_key") or "")
    active_seen = {stage: False for stage in COVERAGE_STAGES}
    candidate_seen = {stage: False for stage in COVERAGE_STAGES}
    active_themes: dict[str, set[str]] = {stage: set() for stage in COVERAGE_STAGES}
    candidate_themes: dict[str, set[str]] = {stage: set() for stage in COVERAGE_STAGES}
    for row in rows:
        category = row["category"]
        sample_name = str(row["name"] or "").strip()
        status = str(row.get("status") or "active").strip().lower()
        params = _safe_json(row.get("params_json"), {})
        key = str(params.get("key") or params.get("stage_key") or "").strip()
        file_token = str(params.get("file") or "").strip()
        stem = Path(file_token).stem if file_token else ""
        crop_param = str(params.get("crop") or params.get("crop_name") or "").strip()
        code_param = str(params.get("crop_code") or "").strip().upper()
        theme_label = theme_display_label(params.get("theme_id"))
        if category == "crop_seed":
            belongs = (sample_name == name or crop_param == name or code_param == code
                       or (seed_key and seed_key in (key, stem, sample_name)))
            stage = "seed" if belongs else ""
        else:
            belongs = (crop_param == name or code_param == code
                       or (name and name in sample_name))
            if not belongs and key in _WHITE_STAGE_KEYS and "白色" in name:
                belongs = True
            if not belongs:
                continue
            stage = str(params.get("stage") or "").strip().lower()
            if stage not in ("seedling", "bud", "mature"):
                if key in _WHITE_STAGE_KEYS:
                    stage = _WHITE_STAGE_KEYS[key]
                else:
                    haystack = f"{key} {sample_name}".lower()
                    stage = next(
                        (item for item, words in _STAGE_WORDINGS
                         if any(word in haystack for word in words)),
                        "",
                    )
        if stage not in COVERAGE_STAGES:
            continue
        if status == "candidate":
            candidate_seen[stage] = True
            candidate_themes[stage].add(theme_label)
        elif status == "active":
            active_seen[stage] = True
            active_themes[stage].add(theme_label)
    states: dict[str, dict[str, Any]] = {}
    for stage in COVERAGE_STAGES:
        if active_seen[stage]:
            state = "active"
        elif candidate_seen[stage]:
            state = "candidate"
        else:
            state = "missing"
        merged_themes = sorted(active_themes[stage] | candidate_themes[stage])
        states[stage] = {
            "status": state,
            "themes": merged_themes,
            "active_themes": sorted(active_themes[stage]),
            "candidate_themes": sorted(candidate_themes[stage]),
        }
    return states


def _crop_coverage(crop: dict[str, Any],
                   rows: list[dict[str, Any]]) -> dict[str, bool]:
    states = _stage_coverage_details(crop, rows)
    return {stage: states[stage]["status"] == "active" for stage in COVERAGE_STAGES}


def _crop_themes(states: dict[str, dict[str, Any]]) -> list[str]:
    themes: set[str] = set()
    for stage in COVERAGE_STAGES:
        themes.update(states.get(stage, {}).get("themes") or [])
    return sorted(theme for theme in themes if theme and theme != "通用") or (
        ["通用"] if themes else [])


def _reserve_action(value: Any) -> str:
    text = str(value if value is not None else "").strip().lower()
    return text if text in RESERVE_ACTIONS else "auto"


def _crop_dict(row: dict[str, Any], coverage: dict[str, bool] | None = None,
               coverage_states: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    tiers = _safe_json(row.get("stage_tiers_json"), [])
    ratios = _safe_json(row.get("stage_ratios_json"), DEFAULT_STAGE_RATIOS)
    icon_path = str(row.get("icon_path") or "")
    code = str(row["crop_code"])
    stages_detail = coverage_states or {
        stage: {"status": "missing", "themes": [], "active_themes": [], "candidate_themes": []}
        for stage in COVERAGE_STAGES
    }
    active_map = coverage or {
        stage: stages_detail[stage]["status"] == "active" for stage in COVERAGE_STAGES}
    return {
        "crop_code": code,
        "name": str(row["name"]),
        "grow_minutes": int(row["grow_minutes"]),
        "planet": str(row.get("planet") or ""),
        "unlock_method": str(row.get("unlock_method") or ""),
        "is_unlocked": bool(int(row.get("is_unlocked") or 0)),
        "current_tier": int(row.get("current_tier") or 1),
        "harvested_qty": int(row.get("harvested_qty") or 0),
        "reserve_action": _reserve_action(row.get("reserve_action")),
        "reserve_action_label": RESERVE_ACTION_LABELS.get(
            _reserve_action(row.get("reserve_action")), ""),
        "stage_tiers": tiers if isinstance(tiers, list) else [],
        "tier_count": len(tiers) if isinstance(tiers, list) else 0,
        "tier_total_qty": sum(int(item.get("need_qty") or 0) for item in tiers
                              if isinstance(item, dict)) if isinstance(tiers, list) else 0,
        "stage_ratios": ratios if isinstance(ratios, dict) else dict(DEFAULT_STAGE_RATIOS),
        "icon_path": icon_path,
        "icon_url": f"/api/v1/admin/crops/{code}/icon",
        "icon_exists": _icon_file(code, icon_path) is not None,
        "seed_sample_key": str(row.get("seed_sample_key") or ""),
        "sort_order": int(row.get("sort_order") or 0),
        "updated_at": int(row.get("updated_at") or 0),
        "coverage": active_map,
        "coverage_states": stages_detail,
        "coverage_themes": _crop_themes(stages_detail),
    }


def list_crops() -> list[dict[str, Any]]:
    rows = db.q("SELECT * FROM crop_catalog ORDER BY sort_order, crop_code")
    samples = _sample_rows()
    out: list[dict[str, Any]] = []
    for row in rows:
        states = _stage_coverage_details(row, samples)
        coverage = {stage: states[stage]["status"] == "active" for stage in COVERAGE_STAGES}
        out.append(_crop_dict(row, coverage, states))
    return out


def crop_catalog_map() -> dict[str, dict[str, Any]]:
    """轻量作物档案映射（供自动采样等热路径读取名称/生长时间/星球）。"""
    rows = db.q("SELECT crop_code, name, grow_minutes, planet, stage_tiers_json FROM crop_catalog")
    return {str(row["crop_code"]): {
        "crop_code": str(row["crop_code"]),
        "name": str(row["name"]),
        "grow_minutes": int(row["grow_minutes"]),
        "planet": str(row.get("planet") or ""),
    } for row in rows}


def get_crop(crop_code: str) -> dict[str, Any] | None:
    code = str(crop_code or "").strip().upper()
    row = db.q1("SELECT * FROM crop_catalog WHERE crop_code = ?", (code,))
    if row is None:
        return None
    states = _stage_coverage_details(row, _sample_rows())
    coverage = {stage: states[stage]["status"] == "active" for stage in COVERAGE_STAGES}
    return _crop_dict(row, coverage, states)


def update_crop(crop_code: str, fields: dict[str, Any]) -> dict[str, Any]:
    code = str(crop_code or "").strip().upper()
    existing = db.q1("SELECT * FROM crop_catalog WHERE crop_code = ?", (code,))
    if existing is None:
        raise FileNotFoundError("作物不存在")
    allowed = {"grow_minutes", "is_unlocked", "current_tier", "harvested_qty", "stage_tiers",
               "stock_qty", "reserve_min_qty", "reserve_action"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不支持的字段：{', '.join(sorted(unknown))}")
    updates: dict[str, Any] = {}
    if "grow_minutes" in fields:
        updates["grow_minutes"] = _int_range(fields["grow_minutes"], "生长时间（分钟）", 1, 1440)
    if "is_unlocked" in fields:
        updates["is_unlocked"] = _flag(fields["is_unlocked"], "解锁状态")
    if "current_tier" in fields:
        updates["current_tier"] = _int_range(fields["current_tier"], "当前阶数", 1, 99)
    if "harvested_qty" in fields:
        updates["harvested_qty"] = _int_range(fields["harvested_qty"], "已种棵数", 0, 10**9)
    if "stock_qty" in fields:
        updates["stock_qty"] = _int_range(fields["stock_qty"], "实时库存", 0, 10**9)
    if "reserve_min_qty" in fields:
        updates["reserve_min_qty"] = _int_range(
            fields["reserve_min_qty"], "保底数量", 0, 10**9)
    if "reserve_action" in fields:
        action = str(fields["reserve_action"] or "").strip().lower()
        if action not in RESERVE_ACTIONS:
            raise ValueError(f"保底动作只能是 {' / '.join(RESERVE_ACTIONS)}")
        updates["reserve_action"] = action
    if "stage_tiers" in fields:
        updates["stage_tiers_json"] = json.dumps(
            _normalize_tiers(fields["stage_tiers"]), ensure_ascii=False)
    if not updates:
        return get_crop(code) or {}
    updates["updated_at"] = _now()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    db.ex(f"UPDATE crop_catalog SET {assignments} WHERE crop_code = ?",
          (*updates.values(), code))
    return get_crop(code) or {}


def serve_crop_icon(crop_code: str) -> tuple[bytes, str]:
    code = str(crop_code or "").strip().upper()
    row = db.q1("SELECT crop_code, icon_path FROM crop_catalog WHERE crop_code = ?", (code,))
    if row is None:
        raise FileNotFoundError("作物不存在")
    path = _icon_file(code, str(row.get("icon_path") or ""))
    if path is None:
        raise FileNotFoundError("作物图标不存在")
    return path.read_bytes(), "image/png"


# ================================================================ 1~24 号地块数字孪生

def _plot_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": int(row["user_id"]),
        "plot_no": int(row["plot_no"]),
        "row_idx": int(row["row_idx"]),
        "col_idx": int(row["col_idx"]),
        "is_unlocked": bool(int(row.get("is_unlocked") or 0)),
        "state": str(row.get("state") or "unknown"),
        "crop_code": str(row.get("crop_code") or ""),
        "planted_at": row.get("planted_at"),
        "mature_at": row.get("mature_at"),
        "data_source": str(row.get("data_source") or "unknown"),
        "needs_sync": bool(int(row.get("needs_sync") or 0)),
        "last_verified_at": row.get("last_verified_at"),
        "updated_at": int(row.get("updated_at") or 0),
    }


def ensure_plots(user_id: int) -> None:
    uid = _require_user(user_id)
    with db.tx() as conn:
        _seed_plots_for_user(conn, uid)


def list_plots(user_id: int) -> list[dict[str, Any]]:
    uid = _require_user(user_id)
    ensure_plots(uid)
    rows = db.q(
        "SELECT * FROM plot_twin_state WHERE user_id = ? ORDER BY plot_no", (uid,))
    return [_plot_dict(row) for row in rows]


def update_plot(user_id: int, plot_no: int, fields: dict[str, Any]) -> dict[str, Any]:
    uid = _require_user(user_id)
    number = _int_range(plot_no, "地块编号", 1, plot_numbering.PLOT_COUNT)
    ensure_plots(uid)
    allowed = {"is_unlocked", "state", "crop_code", "planted_at", "mature_at",
               "data_source", "last_verified_at"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不支持的字段：{', '.join(sorted(unknown))}")
    updates: dict[str, Any] = {}
    if "is_unlocked" in fields:
        updates["is_unlocked"] = _flag(fields["is_unlocked"], "解锁状态")
    if "state" in fields:
        state = str(fields["state"] or "").strip()
        if state not in PLOT_STATES:
            raise ValueError(f"地块状态只能是 {' / '.join(PLOT_STATES)}")
        updates["state"] = state
    if "crop_code" in fields:
        crop_code = str(fields["crop_code"] or "").strip().upper()
        if crop_code and db.q1(
                "SELECT crop_code FROM crop_catalog WHERE crop_code = ?", (crop_code,)) is None:
            raise ValueError("作物编码不存在")
        updates["crop_code"] = crop_code
    if "planted_at" in fields:
        updates["planted_at"] = _timestamp(fields["planted_at"], "播种时间")
    if "mature_at" in fields:
        updates["mature_at"] = _timestamp(fields["mature_at"], "成熟时间")
    if "data_source" in fields:
        source = str(fields["data_source"] or "").strip()
        if source not in DATA_SOURCES:
            raise ValueError(f"数据来源只能是 {' / '.join(DATA_SOURCES)}")
        updates["data_source"] = source
    if "last_verified_at" in fields:
        updates["last_verified_at"] = _timestamp(fields["last_verified_at"], "最近核对时间")
    updates["updated_at"] = _now()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    db.ex(f"UPDATE plot_twin_state SET {assignments} WHERE user_id = ? AND plot_no = ?",
          (*updates.values(), uid, number))
    row = db.q1(
        "SELECT * FROM plot_twin_state WHERE user_id = ? AND plot_no = ?", (uid, number))
    return _plot_dict(row) if row is not None else {}


# ================================================================ 花园订单多槽位（Gate 21A 底座 / Gate 21B 闭环）

def unlocked_order_slot_count(unlocked_crop_count: int) -> int:
    """Gate 21B：花园订单槽位数量确定性公式。

    · 前 5 槽：每解锁 2 种花解锁 1 槽 → ``min(5, unlocked_crop_count // 2)``；
    · 第 6 槽：解锁 ≥13 种花时额外 +1；
    · 0/2/4/6/8/10/11/12/13/15 → 0/1/2/3/4/5/5/5/6/6 槽。
    """
    if isinstance(unlocked_crop_count, bool):
        raise ValueError("已解锁作物数必须是整数")
    try:
        count = int(unlocked_crop_count)
    except (TypeError, ValueError) as exc:
        raise ValueError("已解锁作物数必须是整数") from exc
    count = max(0, count)
    slots = min(5, count // 2)
    if count >= 13:
        slots += 1
    return slots


def unlocked_crop_count() -> int:
    return int(db.q1("SELECT count(*) AS n FROM crop_catalog WHERE is_unlocked = 1")["n"])


def order_slot_capacity() -> int:
    """读取 crop_catalog 已解锁数并换算当前应扫描的订单槽位数。"""
    return unlocked_order_slot_count(unlocked_crop_count())


def merged_wake_at(due_timestamps: list[float] | tuple[float, ...],
                   *, now: float | None = None,
                   merge_window: float = ORDER_MERGE_WINDOW_SECONDS,
                   pad: float = ORDER_MERGE_PAD_SECONDS) -> int | None:
    """Gate 21B：同批合并唤醒窗口。

    以最早到期槽位为锚点，若其后 ``<= merge_window`` 秒内还有其他槽位到期，
    将唤醒对齐到该簇最晚槽位 + ``pad`` 秒；没有未来到期项返回 None。
    """
    current = float(time.time() if now is None else now)
    future = sorted(float(item) for item in due_timestamps
                    if item is not None and float(item) > current)
    if not future:
        return None
    earliest = future[0]
    cluster = [item for item in future if item <= earliest + float(merge_window)]
    return int(round(max(cluster) + float(pad)))


def _slot_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": int(row["user_id"]),
        "slot_no": int(row["slot_no"]),
        "status": str(row.get("status") or "unknown"),
        "ready_at": row.get("ready_at"),
        "slot_box_json": str(row.get("slot_box_json") or ""),
        "last_synced_at": row.get("last_synced_at"),
        "updated_at": int(row.get("updated_at") or 0),
    }


def ensure_order_slots(user_id: int, count: int = 8) -> int:
    uid = _require_user(user_id)
    total = _int_range(count, "槽位数量", 1, 64)
    now = _now()
    with db.tx() as conn:
        for slot_no in range(1, total + 1):
            conn.execute(
                "INSERT OR IGNORE INTO order_slot_twin(user_id, slot_no, status, ready_at,"
                " slot_box_json, last_synced_at, updated_at) VALUES (?,?,'unknown',NULL,'',NULL,?)",
                (uid, slot_no, now),
            )
    return total


def prune_excess_order_slots(user_id: int, keep: int | None = None) -> dict[str, Any]:
    """Gate 23C：清理超出当前已解锁槽位上限的残留幽灵槽位（如 5 槽上限时的槽位 6）。

    幂等：仅删除 ``slot_no > keep`` 的台账行；keep 缺省按当前已解锁作物数换算的
    ``unlocked_order_slot_count``。返回 ``{"keep": keep, "deleted": n, "slot_nos": [...]}``。
    """
    uid = _require_user(user_id)
    if keep is None:
        limit = unlocked_order_slot_count(unlocked_crop_count())
    else:
        limit = _int_range(keep, "保留槽位数", 0, 64)
    rows = db.q(
        "SELECT slot_no FROM order_slot_twin WHERE user_id = ? AND slot_no > ?"
        " ORDER BY slot_no", (uid, limit))
    slot_nos = [int(row["slot_no"]) for row in rows]
    if slot_nos:
        db.ex("DELETE FROM order_slot_twin WHERE user_id = ? AND slot_no > ?", (uid, limit))
    return {"keep": int(limit), "deleted": len(slot_nos), "slot_nos": slot_nos}


def list_order_slots(user_id: int) -> list[dict[str, Any]]:
    uid = _require_user(user_id)
    rows = db.q(
        "SELECT * FROM order_slot_twin WHERE user_id = ? ORDER BY slot_no", (uid,))
    return [_slot_dict(row) for row in rows]


def upsert_order_slot(user_id: int, slot_no: int, fields: dict[str, Any]) -> dict[str, Any]:
    uid = _require_user(user_id)
    number = _int_range(slot_no, "槽位编号", 1, 64)
    allowed = {"status", "ready_at", "slot_box_json", "last_synced_at"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不支持的字段：{', '.join(sorted(unknown))}")
    updates: dict[str, Any] = {}
    if "status" in fields:
        status = str(fields["status"] or "").strip()
        if status not in ORDER_SLOT_STATUSES:
            raise ValueError(f"槽位状态只能是 {' / '.join(ORDER_SLOT_STATUSES)}")
        updates["status"] = status
    if "ready_at" in fields:
        updates["ready_at"] = _timestamp(fields["ready_at"], "可领取时间")
    if "slot_box_json" in fields:
        box = fields["slot_box_json"]
        if isinstance(box, dict | list):
            updates["slot_box_json"] = json.dumps(box, ensure_ascii=False)
        else:
            text = str(box if box is not None else "").strip()
            if text:
                try:
                    json.loads(text)
                except ValueError as exc:
                    raise ValueError("槽位坐标框必须是合法 JSON") from exc
            updates["slot_box_json"] = text
    if "last_synced_at" in fields:
        updates["last_synced_at"] = _timestamp(fields["last_synced_at"], "最近同步时间")
    now = _now()
    row = db.q1(
        "SELECT * FROM order_slot_twin WHERE user_id = ? AND slot_no = ?", (uid, number))
    if row is None:
        updates["updated_at"] = now
        db.ex(
            "INSERT INTO order_slot_twin(user_id, slot_no, status, ready_at, slot_box_json,"
            " last_synced_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (uid, number, updates.get("status", "unknown"), updates.get("ready_at"),
             updates.get("slot_box_json", ""), updates.get("last_synced_at"), now),
        )
    elif updates:
        updates["updated_at"] = now
        assignments = ", ".join(f"{key} = ?" for key in updates)
        db.ex(f"UPDATE order_slot_twin SET {assignments} WHERE user_id = ? AND slot_no = ?",
              (*updates.values(), uid, number))
    fresh = db.q1(
        "SELECT * FROM order_slot_twin WHERE user_id = ? AND slot_no = ?", (uid, number))
    return _slot_dict(fresh) if fresh is not None else {}


def order_slot_board(user_id: int, *, now: int | None = None) -> dict[str, Any]:
    """Gate 21B：登录用户多槽位订单台账视图（API / Web 卡片共用）。"""
    uid = _require_user(user_id)
    now_ts = int(time.time() if now is None else now)
    unlocked = unlocked_crop_count()
    expected = unlocked_order_slot_count(unlocked)
    prune_excess_order_slots(uid, expected)
    if expected > 0:
        ensure_order_slots(uid, expected)
    rows = [row for row in list_order_slots(uid) if int(row["slot_no"]) <= expected]
    slots: list[dict[str, Any]] = []
    future: list[int] = []
    unsubmitted_ready = False
    needs_sync = False
    for row in rows:
        status = str(row.get("status") or "unknown")
        ready_at = row.get("ready_at")
        ready_int = int(ready_at) if ready_at is not None else None
        remaining = None
        if status in ("refreshing", "pending_crop") and ready_int is not None:
            remaining = max(0, ready_int - now_ts)
            if ready_int > now_ts:
                future.append(ready_int)
        elif status == "ready":
            remaining = 0
            unsubmitted_ready = True
        elif status in ("unknown", "locked", ""):
            needs_sync = True
        box: Any = None
        raw_box = str(row.get("slot_box_json") or "")
        if raw_box:
            try:
                box = json.loads(raw_box)
            except ValueError:
                box = None
        slots.append({
            "slot_no": int(row["slot_no"]),
            "status": status,
            "status_label": ORDER_SLOT_STATUS_LABELS.get(status, status),
            "ready_at": ready_int,
            "remaining_seconds": remaining,
            "slot_box_json": raw_box,
            "slot_box": box,
            "last_synced_at": row.get("last_synced_at"),
            "updated_at": int(row.get("updated_at") or 0),
        })
    if expected <= 0:
        next_wake_at = None
    elif unsubmitted_ready:
        next_wake_at = now_ts
    else:
        next_wake_at = merged_wake_at(future, now=now_ts)
        if next_wake_at is None and needs_sync:
            next_wake_at = now_ts
    return {
        "user_id": uid,
        "unlocked_crop_count": unlocked,
        "expected_slots": expected,
        "slots": slots,
        "next_wake_at": next_wake_at,
        "next_wake_in_seconds": max(0, next_wake_at - now_ts) if next_wake_at is not None else None,
        "server_now": now_ts,
        "merge_window_seconds": int(ORDER_MERGE_WINDOW_SECONDS),
        "merge_padding_seconds": int(ORDER_MERGE_PAD_SECONDS),
    }


# ================================================================ 多主题全局 UI 样本

def _asset_exists(asset_path: str) -> bool:
    token = str(asset_path or "").strip()
    if not token or token.startswith("/") or ".." in Path(token).parts:
        return False
    candidate = (WEB_ROOT / token).resolve()
    return candidate.is_relative_to(WEB_ROOT) and candidate.is_file()


def ui_control_label(control_key: str) -> str:
    key = str(control_key or "").strip()
    return _UI_CONTROL_LABELS.get(key, key)


def valid_ui_control(control_key: str) -> bool:
    return str(control_key or "").strip() in _UI_CONTROL_LABELS


def activate_theme_ui_asset(theme_id: str, control_key: str, *,
                            match_threshold: Any = None,
                            asset_path: str | None = None) -> dict[str, Any]:
    """Gate 21D：样本审核转正后同步启用 ui_theme_assets(theme_id, control_key)。"""
    theme = str(theme_id or "").strip()
    key = str(control_key or "").strip()
    if not theme:
        raise ValueError("主题标识不能为空")
    if not valid_ui_control(key):
        raise ValueError("控件标识无效")
    now = _now()
    row = db.q1(
        "SELECT * FROM ui_theme_assets WHERE theme_id = ? AND control_key = ?", (theme, key))
    threshold: float | None = None
    if match_threshold not in (None, ""):
        try:
            raw = float(match_threshold)
        except (TypeError, ValueError) as exc:
            raise ValueError("匹配阈值必须是 0~1 之间的小数") from exc
        if 0.0 < raw <= 1.0:
            threshold = round(raw, 4)
    if row is None:
        path = str(asset_path or "").strip()
        if path and (path.startswith("/") or ".." in Path(path).parts):
            raise ValueError("资源路径必须是相对 sfa_web/ 的安全路径")
        db.ex(
            "INSERT INTO ui_theme_assets(theme_id, control_key, asset_path, core_inset,"
            " match_threshold, enabled, updated_at) VALUES (?,?,?,?,?,1,?)",
            (theme, key, path, 14, threshold if threshold is not None else 0.84, now),
        )
        return get_ui_theme_asset(theme, key) or {}
    updates: dict[str, Any] = {"enabled": 1, "updated_at": now}
    if threshold is not None:
        updates["match_threshold"] = threshold
    if asset_path is not None:
        path = str(asset_path or "").strip()
        if path and (path.startswith("/") or ".." in Path(path).parts):
            raise ValueError("资源路径必须是相对 sfa_web/ 的安全路径")
        updates["asset_path"] = path
    assignments = ", ".join(f"{column} = ?" for column in updates)
    db.ex(f"UPDATE ui_theme_assets SET {assignments} WHERE theme_id = ? AND control_key = ?",
          (*updates.values(), theme, key))
    return get_ui_theme_asset(theme, key) or {}


def _ui_asset_dict(row: dict[str, Any]) -> dict[str, Any]:
    theme_id = str(row["theme_id"])
    control_key = str(row["control_key"])
    asset_path = str(row.get("asset_path") or "")
    return {
        "id": int(row["id"]),
        "theme_id": theme_id,
        "theme_label": _UI_THEME_LABELS.get(
            theme_id, THEME_DISPLAY_LABELS.get(theme_id, theme_id)),
        "control_key": control_key,
        "control_label": _UI_CONTROL_LABELS.get(control_key, control_key),
        "asset_path": asset_path,
        "asset_exists": _asset_exists(asset_path),
        "core_inset": int(row.get("core_inset") or 0),
        "match_threshold": float(row.get("match_threshold") or 0.84),
        "enabled": bool(int(row.get("enabled") or 0)),
        "updated_at": int(row.get("updated_at") or 0),
    }


def list_ui_theme_assets() -> list[dict[str, Any]]:
    rows = db.q("SELECT * FROM ui_theme_assets ORDER BY id")
    grouped: dict[str, list[dict[str, Any]]] = {theme_id: [] for theme_id, _ in UI_THEMES}
    for row in rows:
        grouped.setdefault(str(row["theme_id"]), []).append(_ui_asset_dict(row))
    themes: list[dict[str, Any]] = []
    for theme_id in sorted(grouped, key=lambda key: _UI_THEME_ORDER.get(key, 999)):
        controls = sorted(
            grouped[theme_id],
            key=lambda item: (_UI_CONTROL_ORDER.get(item["control_key"], 999), item["control_key"]),
        )
        themes.append({
            "theme_id": theme_id,
            "label": _UI_THEME_LABELS.get(theme_id, theme_id),
            "controls": controls,
            "total": len(controls),
            "enabled_count": sum(1 for item in controls if item["enabled"]),
            "covered_count": sum(1 for item in controls if item["enabled"] and item["asset_exists"]),
        })
    return themes


def get_ui_theme_asset(theme_id: str, control_key: str) -> dict[str, Any] | None:
    row = db.q1(
        "SELECT * FROM ui_theme_assets WHERE theme_id = ? AND control_key = ?",
        (str(theme_id or "").strip(), str(control_key or "").strip()),
    )
    return _ui_asset_dict(row) if row is not None else None


def update_ui_theme_asset(theme_id: str, control_key: str, fields: dict[str, Any]) -> dict[str, Any]:
    theme = str(theme_id or "").strip()
    control = str(control_key or "").strip()
    if theme not in _UI_THEME_LABELS:
        raise FileNotFoundError("主题不存在")
    if control not in _UI_CONTROL_LABELS:
        raise FileNotFoundError("控件不存在")
    allowed = {"asset_path", "core_inset", "match_threshold", "enabled"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不支持的字段：{', '.join(sorted(unknown))}")
    updates: dict[str, Any] = {}
    if "asset_path" in fields:
        path = str(fields["asset_path"] or "").strip()
        if path and (path.startswith("/") or ".." in Path(path).parts):
            raise ValueError("资源路径必须是相对 sfa_web/ 的安全路径")
        updates["asset_path"] = path
    if "core_inset" in fields:
        updates["core_inset"] = _int_range(fields["core_inset"], "核心裁剪边距", 0, 45)
    if "match_threshold" in fields:
        raw = fields["match_threshold"]
        try:
            threshold = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("匹配阈值必须是 0~1 之间的小数") from exc
        if not 0.0 < threshold <= 1.0:
            raise ValueError("匹配阈值必须在 0~1 之间")
        updates["match_threshold"] = round(threshold, 4)
    if "enabled" in fields:
        updates["enabled"] = _flag(fields["enabled"], "启用状态")
    if not updates:
        return get_ui_theme_asset(theme, control) or {}
    updates["updated_at"] = _now()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    db.ex(f"UPDATE ui_theme_assets SET {assignments} WHERE theme_id = ? AND control_key = ?",
          (*updates.values(), theme, control))
    return get_ui_theme_asset(theme, control) or {}
