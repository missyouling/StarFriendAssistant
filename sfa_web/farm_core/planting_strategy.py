"""Gate 21E：智能种植策略纯算法层（零 IO，可 100% 单元测试）。

支持五种模式：
  · single_crop  — 单作物循环（默认，与旧版完全一致）；
  · day_night    — 昼夜分时：白天只种长周期防打扰，夜间切全量极速冲级；
  · fast_leveling — 极速冲级 + 防溢出混种配额（扣除正在生长中的 in_flight）；
  · long_cycle   — 长效省电：优先高阶长周期花（≥180 分钟），降低单日唤醒次数；
  · custom_blocks — 拼积木自定义配田（按 plot_no 指定独立作物，未配置回退默认）。

Gate 21F 新增 `generate_recommended_plans`：始终按已解锁满田数 U 测算 3 套系统推荐方案
（极速升阶最优解 / 昼夜平衡 / 长效省电冲高阶），空地为 0 时依然输出非零缺口与预计耗时。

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
PLANTING_MODES = ("single_crop", "day_night", "fast_leveling", "long_cycle", "custom_blocks")
MODE_LABELS = {
    "single_crop": "单作物循环",
    "day_night": "昼夜分时",
    "fast_leveling": "极速冲级",
    "long_cycle": "长效省电",
    "custom_blocks": "拼积木配田",
}
DAY_MIN_MINUTES_CHOICES = (30, 60, 120, 180, 240)
DEFAULT_DAY_START = "08:30"
DEFAULT_DAY_END = "22:00"
DEFAULT_DAY_MIN_MINUTES = 120
LONG_CYCLE_MIN_MINUTES = 180
DEFAULT_UNLOCKED_PLOTS = 20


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

    if mode == "long_cycle":
        long_pool = [code for code in unlocked_pool
                     if int(crop_map[code]["grow_minutes"]) >= LONG_CYCLE_MIN_MINUTES]
        if not long_pool:
            long_pool = list(unlocked_pool)
        best_code = ""
        if long_pool:
            best_code = sorted(long_pool, key=lambda code: (
                1 if gaps[code]["is_maxed"] else 0,
                -int(crop_map[code]["grow_minutes"]),
                int(gaps[code]["total_minutes"]),
                code))[0]
        if not best_code:
            best_code = fallback
        plan = {plot_no: best_code for plot_no in empty_nos} if best_code else {}
        counts = {best_code: len(empty_nos)} if best_code and empty_nos else {}
        best_grow = int((crop_map.get(best_code) or {}).get("grow_minutes") or 0)
        wakeups = _wakeups_per_day(best_grow)
        best_name = _crop_name(crop_map, best_code)
        if empty_nos:
            summary = (f"长效省电：{len(empty_nos)} 格 {best_name}"
                       f"（{best_grow} 分钟/轮，单日约 {wakeups} 次唤醒）")
        else:
            summary = f"长效省电：当前无空地待补种（主种 {best_name}）"
        return StrategyDecision(
            plot_crop_plan=plan, active_phase="long", summary_text=summary,
            mode=mode, fallback_crop_code=fallback,
            empty_plot_nos=tuple(empty_nos), in_flight=in_flight,
            allocated_counts=counts,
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


# ================================================================ Gate 21F：3 套系统推荐方案
@dataclass(frozen=True)
class RecommendedPlan:
    key: str
    mode: str
    title: str
    tag: str
    headline: str
    summary: str
    primary_crop_code: str = ""
    primary_crop_name: str = ""
    primary_grow_minutes: int = 0
    secondary_crop_code: str = ""
    secondary_crop_name: str = ""
    secondary_grow_minutes: int = 0
    target_tier_from: int = 0
    target_tier_to: int = 0
    remaining_qty: int = 0
    rounds: int = 0
    total_minutes: int = 0
    total_label: str = ""
    exp_reward: int = 0
    wakeups_per_day: int = 0
    days_needed: float = 0.0
    unlocked_plots: int = 20
    bullets: tuple[str, ...] = ()
    plan: dict[str, str] = field(default_factory=dict)
    policy_patch: dict[str, Any] = field(default_factory=dict)


def humanize_minutes(minutes: Any) -> str:
    """把分钟数转成「X 小时 Y 分钟」中文可读文案。"""
    total = max(0, int(round(float(minutes or 0))))
    if total <= 0:
        return "0 分钟"
    if total < 60:
        return f"{total} 分钟"
    hours, rest = divmod(total, 60)
    if not rest:
        return f"{hours} 小时"
    return f"{hours} 小时 {rest} 分钟"


def _wakeups_per_day(grow_minutes: Any) -> int:
    grow = int(grow_minutes or 0)
    if grow <= 0:
        return 0
    return max(1, 1440 // grow)


def _window_minutes(start: str, end: str) -> int:
    start_min = parse_hhmm(start, "白天开始时间")
    end_min = parse_hhmm(end, "白天结束时间")
    if start_min == end_min:
        return 1440
    if start_min < end_min:
        return end_min - start_min
    return 1440 - start_min + end_min


def _resolve_unlocked_plots(plots: Any, profile: Any) -> int:
    unlocked_nos, _, _ = _normalize_plots(plots)
    if unlocked_nos:
        return max(1, len(unlocked_nos))
    if isinstance(profile, Mapping):
        raw = profile.get("unlocked_plots")
        try:
            value = int(raw)
            if value > 0:
                return min(24, value)
        except (TypeError, ValueError):
            pass
    return DEFAULT_UNLOCKED_PLOTS


def _plan_fill(nos: list[int], code: str) -> dict[str, str]:
    if not code:
        return {}
    return {str(no): code for no in sorted(nos)}


def generate_recommended_plans(crops: Any, plots: Any, profile: Any,
                               policy: Mapping[str, Any] | None,
                               now_dt: Any = None) -> list[RecommendedPlan]:
    """按已解锁满田数 U 生成 3 套系统推荐方案（极速升阶 / 昼夜平衡 / 长效省电）。

    与空地块数量完全解耦：即使地里 20 格全部生长中（空地 = 0），仍按 U 测算
    下一周期升阶所需朵数、轮数与预计耗时，不会输出全 0。
    """
    data = dict(policy or {})
    crop_map = _normalize_crops(crops)
    unlocked_nos, _empty_nos, in_flight = _normalize_plots(plots)
    unlocked_count = _resolve_unlocked_plots(plots, profile)
    if not unlocked_nos:
        unlocked_nos = list(range(1, unlocked_count + 1))
    all_codes = sorted(crop_map)
    unlocked_pool = [code for code in all_codes if crop_map[code]["is_unlocked"]]
    if not unlocked_pool:
        unlocked_pool = list(all_codes)
    gaps = {code: next_tier_gap(crop_map[code], unlocked_count) for code in all_codes}
    ranked = _ranked_entries(unlocked_pool, crop_map, gaps, in_flight)
    eligible = [entry for entry in ranked
                if not entry["is_maxed"] and int(entry["remaining_qty"]) > 0]
    fallback = str((data.get("fallback_crop_code")
                    or (profile or {}).get("fallback_crop_code") or "")).strip().upper()
    if fallback not in crop_map:
        fallback = (eligible[0]["crop_code"] if eligible
                    else (ranked[0]["crop_code"] if ranked else ""))
    plans: list[RecommendedPlan] = []
    if not ranked:
        return plans

    # ---------- 方案 1：极速升阶最优解 ----------
    primary = eligible[0] if eligible else ranked[0]
    primary_code = primary["crop_code"]
    primary_gap = gaps[primary_code]
    primary_crop = crop_map[primary_code]
    secondary = eligible[1] if len(eligible) > 1 else None
    p_remaining = int(primary_gap["remaining_qty"])
    p_rounds = int(primary_gap["rounds"])
    p_total = int(primary_gap["total_minutes"])
    p_grow = int(primary_crop["grow_minutes"] or 0)
    p_exp = int(primary_gap["exp_reward"])
    p_from = int(primary_gap["current_tier"])
    p_to = int(primary_gap["next_tier"])
    p_name = str(primary["name"])
    p_wakeups = _wakeups_per_day(p_grow)
    p_days = round(p_total / 1440, 1) if p_total > 0 else 0.0
    fast_bullets: list[str] = []
    fast_headline = f"主种 {p_name}"
    if secondary is not None:
        s_code = secondary["crop_code"]
        s_name = str(secondary["name"])
        s_gap = gaps[s_code]
        fast_headline = f"主种 {p_name}，防溢出次选 {s_name}"
        fast_bullets.append(
            f"主种：{p_name}（{p_grow} 分钟/轮，还差 {p_remaining} 朵升 {p_to} 阶）")
        fast_bullets.append(
            f"防溢出次选：{s_name}（差 {int(s_gap['remaining_qty'])} 朵，"
            f"主种满田后自动接续，零溢出）")
    else:
        fast_bullets.append(
            f"主种：{p_name}（{p_grow} 分钟/轮，还差 {p_remaining} 朵升 {p_to} 阶）")
    fast_bullets.append(
        f"按满田 {unlocked_count} 格测算：约 {p_rounds} 轮 · {humanize_minutes(p_total)}")
    if p_exp > 0:
        fast_bullets.append(f"预计升阶奖励经验 +{p_exp}")
    fast_bullets.append(f"单日约 {p_wakeups} 次唤醒（24 小时全速冲级）")
    if primary_gap["is_maxed"]:
        fast_summary = f"{p_name} 已满阶：按默认作物循环收获"
    else:
        fast_summary = (
            f"{p_name} {p_from}阶→{p_to}阶，还差 {p_remaining} 朵 · 约 {p_rounds} 轮"
            f" · 预计 {humanize_minutes(p_total)}")
        if p_exp > 0:
            fast_summary += f" · 升阶奖励 +{p_exp} 经验"
        if secondary is not None:
            fast_summary += f"；次选 {secondary['name']}"
    fast_plan = _plan_fill(unlocked_nos, primary_code)
    # 主种缺口 < 满田时仅缺口格主种、其余格让给次选（零溢出）；≥ 满田时整盘主种
    if secondary is not None and 0 < p_remaining < unlocked_count:
        for index, no in enumerate(sorted(unlocked_nos)):
            fast_plan[str(no)] = (primary_code if index < p_remaining
                                  else str(secondary["crop_code"]))
    plans.append(RecommendedPlan(
        key="fast_leveling", mode="fast_leveling", title="极速升阶最优解", tag="推荐",
        headline=fast_headline, summary=fast_summary,
        primary_crop_code=primary_code, primary_crop_name=p_name,
        primary_grow_minutes=p_grow,
        secondary_crop_code=str(secondary["crop_code"]) if secondary else "",
        secondary_crop_name=str(secondary["name"]) if secondary else "",
        secondary_grow_minutes=int(crop_map[secondary["crop_code"]]["grow_minutes"] or 0)
        if secondary else 0,
        target_tier_from=p_from, target_tier_to=p_to,
        remaining_qty=p_remaining, rounds=p_rounds, total_minutes=p_total,
        total_label=humanize_minutes(p_total), exp_reward=p_exp,
        wakeups_per_day=p_wakeups, days_needed=p_days,
        unlocked_plots=unlocked_count, bullets=tuple(fast_bullets),
        plan=fast_plan, policy_patch={"mode": "fast_leveling"},
    ))

    # ---------- 方案 2：昼夜平衡 ----------
    day_start = str(data.get("day_start") or DEFAULT_DAY_START)
    day_end = str(data.get("day_end") or DEFAULT_DAY_END)
    try:
        day_min = int(data.get("day_min_minutes") or DEFAULT_DAY_MIN_MINUTES)
    except (TypeError, ValueError):
        day_min = DEFAULT_DAY_MIN_MINUTES
    window = _window_minutes(day_start, day_end)
    night_window = max(0, 1440 - window)
    day_pool = [code for code in unlocked_pool
                if int(crop_map[code]["grow_minutes"]) >= day_min]
    if not day_pool and unlocked_pool:
        longest = max(int(crop_map[code]["grow_minutes"]) for code in unlocked_pool)
        day_pool = sorted(code for code in unlocked_pool
                          if int(crop_map[code]["grow_minutes"]) == longest)
    day_ranked = _ranked_entries(day_pool, crop_map, gaps, in_flight) if day_pool else []
    day_eligible = [entry for entry in day_ranked
                    if not entry["is_maxed"] and int(entry["remaining_qty"]) > 0]
    day_primary = (day_eligible[0] if day_eligible
                   else (day_ranked[0] if day_ranked else primary))
    day_code = day_primary["crop_code"]
    day_name = str(crop_map[day_code]["name"])
    day_grow = int(crop_map[day_code]["grow_minutes"] or 0)
    day_wakeups = max(1, window // day_grow) if day_grow > 0 and window > 0 else 0
    night_code = primary_code
    night_name = p_name
    night_grow = p_grow
    night_rounds = max(0, night_window // night_grow) if night_grow > 0 else 0
    per_night = night_rounds * unlocked_count
    if per_night > 0 and p_remaining > 0:
        night_days = max(0.1, round(p_remaining / per_night, 1))
    elif primary_gap["is_maxed"]:
        night_days = 0.0
    else:
        night_days = round(p_rounds, 1) if p_rounds else 0.0
    day_bullets = [
        f"白天（{day_start}~{day_end}）主种 {day_name}（{day_grow} 分钟/轮，"
        f"≥{day_min} 分钟），预计仅需约 {day_wakeups} 次唤醒",
        f"夜间主种 {night_name}（{night_grow} 分钟/轮），每晚约 {per_night} 朵",
    ]
    if not primary_gap["is_maxed"]:
        day_bullets.append(
            f"夜间冲级：还差 {p_remaining} 朵升 {p_to} 阶，预计约 {night_days:g} 天完成")
    if p_exp > 0:
        day_bullets.append(f"预计升阶奖励经验 +{p_exp}")
    day_summary = (
        f"白天主种 {day_name}（{day_grow} 分钟防打扰，约 {day_wakeups} 次唤醒）；"
        f"夜间主种 {night_name}（每晚约 {per_night} 朵，约 {night_days:g} 天升 {p_to} 阶）")
    plans.append(RecommendedPlan(
        key="day_night", mode="day_night", title="昼夜平衡方案", tag="防打扰",
        headline=f"白天 {day_name} · 夜间 {night_name}", summary=day_summary,
        primary_crop_code=day_code, primary_crop_name=day_name,
        primary_grow_minutes=day_grow,
        secondary_crop_code=night_code, secondary_crop_name=night_name,
        secondary_grow_minutes=night_grow,
        target_tier_from=p_from, target_tier_to=p_to,
        remaining_qty=p_remaining, rounds=p_rounds, total_minutes=p_total,
        total_label=humanize_minutes(p_total), exp_reward=p_exp,
        wakeups_per_day=day_wakeups, days_needed=night_days,
        unlocked_plots=unlocked_count, bullets=tuple(day_bullets),
        plan=_plan_fill(unlocked_nos, day_code),
        policy_patch={"mode": "day_night", "day_start": day_start,
                      "day_end": day_end, "day_min_minutes": day_min},
    ))

    # ---------- 方案 3：长效省电冲高阶 ----------
    long_pool = [code for code in unlocked_pool
                 if int(crop_map[code]["grow_minutes"]) >= LONG_CYCLE_MIN_MINUTES]
    if not long_pool:
        long_pool = list(unlocked_pool)
    long_code = sorted(long_pool, key=lambda code: (
        1 if gaps[code]["is_maxed"] else 0,
        -int(crop_map[code]["grow_minutes"]),
        int(gaps[code]["total_minutes"]),
        code))[0]
    long_crop = crop_map[long_code]
    long_gap = gaps[long_code]
    long_name = str(long_crop["name"])
    long_grow = int(long_crop["grow_minutes"] or 0)
    l_remaining = int(long_gap["remaining_qty"])
    l_rounds = int(long_gap["rounds"])
    l_total = int(long_gap["total_minutes"])
    l_from = int(long_gap["current_tier"])
    l_to = int(long_gap["next_tier"])
    l_exp = int(long_gap["exp_reward"])
    l_wakeups = _wakeups_per_day(long_grow)
    l_per_day = l_wakeups * unlocked_count
    if l_per_day > 0 and l_remaining > 0:
        l_days = max(0.1, round(l_remaining / l_per_day, 1))
    else:
        l_days = 0.0
    long_bullets = []
    if long_gap["is_maxed"]:
        long_bullets.append(f"主种：{long_name}（{long_grow} 分钟/轮，已满阶）")
    else:
        long_bullets.append(
            f"主种：{long_name}（{long_grow} 分钟/轮，还差 {l_remaining} 朵升 {l_to} 阶）")
    long_bullets.append(
        f"单日仅需约 {l_wakeups} 次唤醒（满田 {unlocked_count} 格约产 {l_per_day} 朵/天）")
    long_bullets.append(
        f"预计升阶需种 {l_remaining} 朵，约 {l_rounds} 轮 · "
        f"{l_days:g} 天完成（累计 {humanize_minutes(l_total)}）")
    if l_exp > 0:
        long_bullets.append(f"预计升阶奖励经验 +{l_exp}")
    long_summary = (
        f"长效省电：主种 {long_name}（{long_grow} 分钟/轮），单日约 {l_wakeups} 次唤醒，"
        f"满田 {unlocked_count} 格约 {l_days:g} 天升 {l_to} 阶"
        + (f"（还差 {l_remaining} 朵）" if l_remaining > 0 else ""))
    plans.append(RecommendedPlan(
        key="long_cycle", mode="long_cycle", title="长效省电冲高阶", tag="省电",
        headline=f"主种 {long_name}（{long_grow} 分钟/轮）", summary=long_summary,
        primary_crop_code=long_code, primary_crop_name=long_name,
        primary_grow_minutes=long_grow,
        target_tier_from=l_from, target_tier_to=l_to,
        remaining_qty=l_remaining, rounds=l_rounds, total_minutes=l_total,
        total_label=humanize_minutes(l_total), exp_reward=l_exp,
        wakeups_per_day=l_wakeups, days_needed=l_days,
        unlocked_plots=unlocked_count, bullets=tuple(long_bullets),
        plan=_plan_fill(unlocked_nos, long_code),
        policy_patch={"mode": "long_cycle"},
    ))
    return plans
