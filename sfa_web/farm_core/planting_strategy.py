"""Gate 21E：智能种植策略纯算法层（零 IO，可 100% 单元测试）。

支持四种模式：
  · single_crop  — 单作物循环（默认，与旧版完全一致）；
  · day_night    — 昼夜分时：白天只种长周期防打扰，夜间切全量极速冲级；
  · fast_leveling — 极速冲级 + 防溢出混种配额（扣除正在生长中的 in_flight）；
  · custom_blocks — 拼积木自定义配田（按 plot_no 指定独立作物，未配置回退默认）。

约束：不访问数据库/时间系统/文件；时间统一按 Asia/Shanghai（UTC+8）解析。
"""
from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any

from . import crop_rules

SHANGHAI_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
PLANTING_MODES = ("single_crop", "day_night", "fast_leveling", "custom_blocks")
MODE_LABELS = {
    "single_crop": "单作物循环",
    "day_night": "昼夜分时",
    "fast_leveling": "极速冲级",
    "custom_blocks": "拼积木配田",
}
DAY_MIN_MINUTES_CHOICES = (30, 60, 120, 180, 240)
DEFAULT_DAY_START = "08:30"
DEFAULT_DAY_END = "22:00"
DEFAULT_DAY_MIN_MINUTES = 120


@dataclass(frozen=True)
class StrategyDecision:
    plot_crop_plan: dict[int, str]
    active_phase: str
    summary_text: str
    mode: str = "single_crop"
    ranked_crops: tuple[dict[str, Any], ...] = ()
    is_daytime: bool | None = None
    fallback_crop_code: str = ""
    empty_plot_nos: tuple[int, ...] = ()
    in_flight: dict[str, int] = field(default_factory=dict)
    allocated_counts: dict[str, int] = field(default_factory=dict)


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _attr(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def parse_hhmm(value: Any, label: str = "时间") -> int:
    """解析严格 HH:MM 为当天分钟数（0~1439）。"""
    text = str(value if value is not None else "").strip()
    if len(text) != 5 or text[2] != ":":
        raise ValueError(f"{label}必须是 HH:MM 格式")
    hour_text, minute_text = text[:2], text[3:]
    if not (hour_text.isdigit() and minute_text.isdigit()):
        raise ValueError(f"{label}必须是 HH:MM 格式")
    hour, minute = int(hour_text), int(minute_text)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{label}必须在 00:00~23:59 之间")
    return hour * 60 + minute


def format_hhmm(minutes: int) -> str:
    value = int(minutes) % 1440
    return f"{value // 60:02d}:{value % 60:02d}"


def coerce_now_dt(now_dt: Any = None) -> datetime:
    """把 datetime / epoch / HH:MM / time 统一为 Asia/Shanghai datetime。"""
    if now_dt is None:
        return datetime.now(SHANGHAI_TZ)
    if isinstance(now_dt, datetime):
        if now_dt.tzinfo is None:
            return now_dt.replace(tzinfo=SHANGHAI_TZ)
        return now_dt.astimezone(SHANGHAI_TZ)
    if isinstance(now_dt, dt_time):
        return datetime(2000, 1, 1, now_dt.hour, now_dt.minute,
                        tzinfo=SHANGHAI_TZ)
    if isinstance(now_dt, int | float) and not isinstance(now_dt, bool):
        return datetime.fromtimestamp(float(now_dt), SHANGHAI_TZ)
    if isinstance(now_dt, str):
        minutes = parse_hhmm(now_dt, "当前时间")
        return datetime(2000, 1, 1, minutes // 60, minutes % 60,
                        tzinfo=SHANGHAI_TZ)
    raise ValueError("当前时间格式无效")


def is_in_day_window(now_dt: datetime, day_start: str, day_end: str) -> bool:
    """判断时刻是否落在 [day_start, day_end)；支持跨午夜（如 22:00~08:30）。"""
    start = parse_hhmm(day_start, "白天开始时间")
    end = parse_hhmm(day_end, "白天结束时间")
    now_minutes = now_dt.hour * 60 + now_dt.minute
    if start == end:
        return True
    if start < end:
        return start <= now_minutes < end
    return now_minutes >= start or now_minutes < end


def _normalize_tiers(crop: Mapping[str, Any]) -> list[dict[str, int]]:
    raw = crop.get("stage_tiers")
    if raw is None:
        raw = crop.get("stage_tiers_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError:
            raw = []
    tiers: list[dict[str, int]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            try:
                tier = int(item.get("tier"))
                need = int(item.get("need_qty"))
                exp = int(item.get("exp") or 0)
            except (TypeError, ValueError):
                continue
            if tier >= 1 and need >= 1 and exp >= 0:
                tiers.append({"tier": tier, "need_qty": need, "exp": exp})
    tiers.sort(key=lambda entry: entry["tier"])
    if tiers:
        return tiers
    planet = str(crop.get("planet") or "").strip()
    if planet:
        try:
            curve = crop_rules.tier_curve_for_planet(planet)
        except ValueError:
            return []
        return [{"tier": index, "need_qty": int(need), "exp": 0}
                for index, need in enumerate(curve, 1)]
    return []


def next_tier_gap(crop: Mapping[str, Any], unlocked_plots: int | None = None) -> dict[str, Any]:
    """计算当前作物距离下一阶的缺口与耗时估算。

    字段：current_tier / tier_need_qty / harvested_qty / remaining_qty / is_maxed /
    exp（本阶升阶奖励经验）/ rounds / total_minutes / grow_minutes / tier_count。
    rounds = ceil(remaining_qty / U)，U 为当前已解锁地块数；total_minutes = rounds * grow_minutes。
    """
    code = str(crop.get("crop_code") or "").strip().upper()
    current_tier = int(crop.get("current_tier") or 1)
    current_tier = max(1, current_tier)
    harvested = max(0, int(crop.get("harvested_qty") or 0))
    grow_minutes = max(0, int(crop.get("grow_minutes") or 0))
    tiers = _normalize_tiers(crop)
    if not tiers:
        return {
            "crop_code": code,
            "name": str(crop.get("name") or ""),
            "current_tier": current_tier,
            "next_tier": current_tier,
            "tier_need_qty": 0,
            "harvested_qty": harvested,
            "remaining_qty": 0,
            "is_maxed": True,
            "exp": 0,
            "exp_reward": 0,
            "rounds": 0,
            "total_minutes": 0,
            "grow_minutes": grow_minutes,
            "tier_count": 0,
        }
    max_tier = tiers[-1]["tier"]
    is_maxed = current_tier >= max_tier
    entry = None
    if not is_maxed:
        for item in tiers:
            if item["tier"] == current_tier:
                entry = item
                break
        if entry is None:
            for item in tiers:
                if item["tier"] > current_tier:
                    entry = item
                    break
        if entry is None:
            entry = tiers[-1]
    if entry is None:
        entry = tiers[-1]
    need = int(entry["need_qty"]) if not is_maxed else 0
    exp = int(entry.get("exp") or 0)
    remaining = 0 if is_maxed else max(0, need - harvested)
    if unlocked_plots is None:
        raw_u = (crop.get("unlocked_plots")
                 if crop.get("unlocked_plots") is not None
                 else crop.get("plot_count", crop.get("U", 20)))
        try:
            unlocked = int(raw_u)
        except (TypeError, ValueError):
            unlocked = 20
    else:
        unlocked = int(unlocked_plots)
    unlocked = max(1, unlocked)
    rounds = int(math.ceil(remaining / unlocked)) if remaining > 0 else 0
    return {
        "crop_code": code,
        "name": str(crop.get("name") or code),
        "current_tier": current_tier,
        "next_tier": min(current_tier + 1, max_tier) if not is_maxed else max_tier,
        "tier_need_qty": need,
        "harvested_qty": harvested,
        "remaining_qty": remaining,
        "is_maxed": is_maxed,
        "exp": exp,
        "exp_reward": exp,
        "rounds": rounds,
        "total_minutes": rounds * grow_minutes,
        "grow_minutes": grow_minutes,
        "tier_count": len(tiers),
    }


def _normalize_crops(crops: Any) -> dict[str, dict[str, Any]]:
    raw_items = list(crops.values()) if isinstance(crops, Mapping) else list(crops or [])
    normalized: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        code = str(item.get("crop_code") or "").strip().upper()
        if not code:
            continue
        entry = dict(item)
        entry["crop_code"] = code
        entry["name"] = str(entry.get("name") or code)
        entry["grow_minutes"] = max(0, int(entry.get("grow_minutes") or 0))
        entry["is_unlocked"] = _truthy(entry.get("is_unlocked"), True)
        normalized[code] = entry
    return normalized


def _normalize_plots(plots: Any) -> tuple[list[int], list[int], dict[str, int]]:
    if plots is None:
        return list(range(1, 21)), list(range(1, 21)), {}
    unlocked: list[int] = []
    empties: list[int] = []
    in_flight: Counter[str] = Counter()
    for plot in plots:
        try:
            plot_no = int(_attr(plot, "plot_no"))
        except (TypeError, ValueError):
            continue
        if plot_no < 1 or plot_no > 24:
            continue
        is_unlocked = _truthy(_attr(plot, "is_unlocked"), True)
        state = str(_attr(plot, "state", "") or "").strip().lower()
        if not is_unlocked or state == "locked":
            continue
        unlocked.append(plot_no)
        if state == "growing":
            crop_code = str(_attr(plot, "crop_code", "") or "").strip().upper()
            if crop_code:
                in_flight[crop_code] += 1
        elif state in ("", "empty", "unknown"):
            empties.append(plot_no)
    return sorted(unlocked), sorted(empties), dict(in_flight)


def _normalize_custom_plan(policy: Mapping[str, Any]) -> dict[int, str]:
    raw: Any = policy.get("custom_plan")
    if raw is None:
        raw = policy.get("custom_plan_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    if not isinstance(raw, Mapping):
        return {}
    plan: dict[int, str] = {}
    for key, value in raw.items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        code = str(value or "").strip().upper()
        if 1 <= number <= 24 and code:
            plan[number] = code
    return plan


def _candidate_sort_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    return (
        1 if entry.get("is_maxed") else 0,
        int(entry.get("total_minutes") or 0),
        int(entry.get("remaining_qty") or 0),
        int(entry.get("grow_minutes") or 0),
        str(entry.get("crop_code") or ""),
    )


def _ranked_entries(pool_codes: list[str], crops: dict[str, dict[str, Any]],
                    gaps: dict[str, dict[str, Any]],
                    in_flight: dict[str, int]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for code in pool_codes:
        crop = crops[code]
        gap = gaps[code]
        remaining = int(gap["remaining_qty"])
        inflight = int(in_flight.get(code, 0))
        entries.append({
            "crop_code": code,
            "name": str(crop.get("name") or code),
            "grow_minutes": int(crop.get("grow_minutes") or 0),
            "current_tier": int(gap["current_tier"]),
            "harvested_qty": int(gap["harvested_qty"]),
            "remaining_qty": remaining,
            "in_flight": inflight,
            "need_qty": 0 if gap["is_maxed"] else max(0, remaining - inflight),
            "is_maxed": bool(gap["is_maxed"]),
            "exp": int(gap["exp"]),
            "rounds": int(gap["rounds"]),
            "total_minutes": int(gap["total_minutes"]),
            "tier_count": int(gap["tier_count"]),
            "allocated_qty": 0,
        })
    entries.sort(key=_candidate_sort_key)
    return entries


def _allocate_fast(empty_nos: list[int], pool_codes: list[str],
                   crops: dict[str, dict[str, Any]],
                   gaps: dict[str, dict[str, Any]],
                   in_flight: dict[str, int], fallback_code: str
                   ) -> tuple[dict[int, str], list[str], dict[str, int], list[dict[str, Any]]]:
    ranked = _ranked_entries(pool_codes, crops, gaps, in_flight)
    by_code = {entry["crop_code"]: entry for entry in ranked}
    eligible = [entry for entry in ranked
                if not entry["is_maxed"] and entry["remaining_qty"] > 0]
    plan: dict[int, str] = {}
    remaining_slots = list(empty_nos)
    order: list[str] = []
    counts: dict[str, int] = {}

    for entry in eligible:
        if not remaining_slots:
            break
        code = entry["crop_code"]
        need = max(0, entry["remaining_qty"] - in_flight.get(code, 0))
        entry["need_qty"] = need
        if need <= 0:
            continue
        take = min(need, len(remaining_slots))
        for plot_no in remaining_slots[:take]:
            plan[plot_no] = code
        remaining_slots = remaining_slots[take:]
        counts[code] = counts.get(code, 0) + take
        entry["allocated_qty"] = take
        order.append(code)

    if remaining_slots:
        pool_set = set(pool_codes)
        fill_code = ""
        if fallback_code and fallback_code in pool_set:
            fill_code = fallback_code
        elif pool_codes:
            fill_code = min(pool_codes,
                            key=lambda code: (int(crops[code].get("grow_minutes") or 0), code))
        elif fallback_code:
            fill_code = fallback_code
        if not fill_code:
            for plot_no in remaining_slots:
                plan[plot_no] = ""
        else:
            for plot_no in remaining_slots:
                plan[plot_no] = fill_code
            counts[fill_code] = counts.get(fill_code, 0) + len(remaining_slots)
            if fill_code not in order:
                order.append(fill_code)
            if fill_code in by_code:
                by_code[fill_code]["allocated_qty"] = counts[fill_code]
    return plan, order, counts, ranked


def _crop_name(crops: dict[str, dict[str, Any]], code: str) -> str:
    return str((crops.get(code) or {}).get("name") or code or "未选择作物")


def _fast_parts(order: list[str], counts: dict[str, int],
                crops: dict[str, dict[str, Any]],
                gaps: dict[str, dict[str, Any]], *, annotate_gap: bool) -> list[str]:
    parts: list[str] = []
    for index, code in enumerate(order):
        count = int(counts.get(code, 0))
        if count <= 0:
            continue
        label = f"{count} 格 {_crop_name(crops, code)}"
        if annotate_gap and index == 0:
            rem = int((gaps.get(code) or {}).get("remaining_qty") or 0)
            if rem > 0:
                label += f"（差 {rem} 朵升阶）"
        parts.append(label)
    return parts


def select_plot_crop_plan(policy: Mapping[str, Any] | None, crops: Any, plots: Any,
                          fallback_crop_code: str, now_dt: Any) -> StrategyDecision:
    """按策略模式为可补种空地块生成作物分配计划（纯函数）。"""
    data = dict(policy or {})
    mode = str(data.get("mode") or "single_crop").strip()
    if mode not in PLANTING_MODES:
        raise ValueError(f"不支持的种植策略模式：{mode}")
    fallback = str(fallback_crop_code or "").strip().upper()
    crop_map = _normalize_crops(crops)
    unlocked_nos, empty_nos, in_flight = _normalize_plots(plots)
    unlocked_count = max(1, len(unlocked_nos))
    all_codes = sorted(crop_map)
    unlocked_pool = [code for code in all_codes if crop_map[code]["is_unlocked"]]
    gaps: dict[str, dict[str, Any]] = {}
    for code in all_codes:
        gaps[code] = next_tier_gap(crop_map[code], unlocked_count)

    if mode == "single_crop":
        plan = {plot_no: fallback for plot_no in empty_nos}
        summary = (f"单作物循环：{len(empty_nos)} 格 "
                   f"{_crop_name(crop_map, fallback) if fallback else '未选择作物'}")
        return StrategyDecision(
            plot_crop_plan=plan, active_phase="single", summary_text=summary,
            mode=mode, fallback_crop_code=fallback,
            empty_plot_nos=tuple(empty_nos), in_flight=in_flight,
            allocated_counts={fallback: len(empty_nos)} if fallback and empty_nos else {},
        )

    if mode == "custom_blocks":
        custom = _normalize_custom_plan(data)
        plan: dict[int, str] = {}
        counts: dict[str, int] = {}
        known_codes = set(all_codes)
        for plot_no in empty_nos:
            code = custom.get(plot_no) or fallback
            code = str(code or "").strip().upper()
            if code not in known_codes:
                code = fallback
            plan[plot_no] = code
            if code:
                counts[code] = counts.get(code, 0) + 1
        if counts:
            detail = " + ".join(f"{count} 格 {_crop_name(crop_map, code)}"
                                for code, count in sorted(counts.items()))
            summary = f"拼积木配田：{detail}（{len(counts)} 种花混搭）"
        else:
            summary = "拼积木配田：当前无空地待补种"
        return StrategyDecision(
            plot_crop_plan=plan, active_phase="custom", summary_text=summary,
            mode=mode, fallback_crop_code=fallback,
            empty_plot_nos=tuple(empty_nos), in_flight=in_flight,
            allocated_counts=counts,
        )

    if mode == "fast_leveling":
        plan, order, counts, ranked = _allocate_fast(
            empty_nos, unlocked_pool, crop_map, gaps, in_flight, fallback)
        has_eligible = any(
            not gaps[code]["is_maxed"] and int(gaps[code]["remaining_qty"]) > 0
            for code in unlocked_pool)
        if order and not has_eligible and empty_nos:
            summary = "极速冲级（全部满阶兜底）：" + " + ".join(
                _fast_parts(order, counts, crop_map, gaps, annotate_gap=False))
        elif order:
            summary = "极速冲级：" + " + ".join(
                _fast_parts(order, counts, crop_map, gaps, annotate_gap=True))
        elif empty_nos:
            summary = "极速冲级：已全部满阶，按兜底作物分配"
        else:
            summary = "极速冲级：当前无空地待补种"
        return StrategyDecision(
            plot_crop_plan=plan, active_phase="fast", summary_text=summary,
            mode=mode, ranked_crops=tuple(ranked), is_daytime=False,
            fallback_crop_code=fallback, empty_plot_nos=tuple(empty_nos),
            in_flight=in_flight, allocated_counts=counts,
        )

    # day_night
    now = coerce_now_dt(now_dt)
    day_start = str(data.get("day_start") or DEFAULT_DAY_START)
    day_end = str(data.get("day_end") or DEFAULT_DAY_END)
    day_minutes = max(1, int(data.get("day_min_minutes") or DEFAULT_DAY_MIN_MINUTES))
    daytime = is_in_day_window(now, day_start, day_end)
    if daytime:
        pool = [code for code in unlocked_pool
                if int(crop_map[code]["grow_minutes"]) >= day_minutes]
        if not pool and unlocked_pool:
            longest = max(int(crop_map[code]["grow_minutes"]) for code in unlocked_pool)
            pool = sorted(code for code in unlocked_pool
                          if int(crop_map[code]["grow_minutes"]) == longest)
        plan, order, counts, ranked = _allocate_fast(
            empty_nos, pool, crop_map, gaps, in_flight, fallback)
        parts = _fast_parts(order, counts, crop_map, gaps, annotate_gap=False)
        if parts:
            summary = f"白天防打扰（≥{day_minutes}分）：分配 " + " + ".join(parts)
        else:
            summary = f"白天防打扰（≥{day_minutes}分）：当前无空地待补种"
        return StrategyDecision(
            plot_crop_plan=plan, active_phase="day", summary_text=summary,
            mode=mode, ranked_crops=tuple(ranked), is_daytime=True,
            fallback_crop_code=fallback, empty_plot_nos=tuple(empty_nos),
            in_flight=in_flight, allocated_counts=counts,
        )
    plan, order, counts, ranked = _allocate_fast(
        empty_nos, unlocked_pool, crop_map, gaps, in_flight, fallback)
    if order:
        summary = "夜间极速冲级：" + " + ".join(
            _fast_parts(order, counts, crop_map, gaps, annotate_gap=True))
    elif empty_nos:
        summary = "夜间极速冲级：已全部满阶，按兜底作物分配"
    else:
        summary = "夜间极速冲级：当前无空地待补种"
    return StrategyDecision(
        plot_crop_plan=plan, active_phase="night", summary_text=summary,
        mode=mode, ranked_crops=tuple(ranked), is_daytime=False,
        fallback_crop_code=fallback, empty_plot_nos=tuple(empty_nos),
        in_flight=in_flight, allocated_counts=counts,
    )
