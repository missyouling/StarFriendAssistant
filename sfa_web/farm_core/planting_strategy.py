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
LOW_STOCK_ACTIONS = ("plant_first", "friend_harvest_first", "none")
LOW_STOCK_LABELS = {
    "plant_first": "优先补种",
    "friend_harvest_first": "优先采集好友",
    "none": "仅提醒",
}
DEFAULT_LOW_STOCK_ACTION = "plant_first"
# Gate 21H：每作物低库存保底动作（auto 优先探测好友采集，不可用回落补种）
RESERVE_ACTIONS = ("auto", "plant", "friend_harvest")
RESERVE_ACTION_LABELS = {
    "auto": "自动（好友采集不可用时补种）",
    "plant": "直接补种",
    "friend_harvest": "仅好友采集",
}
DEFAULT_RESERVE_ACTION = "auto"
# Gate 21H：不同批次作物进度对齐配置（默认关闭，最大等待 0~180 分钟）
DEFAULT_BATCH_ALIGN_ENABLED = 0
DEFAULT_BATCH_ALIGN_MAX_WAIT_MIN = 15
BATCH_ALIGN_MAX_WAIT_LIMIT = 180
BATCH_ALIGN_MERGE_SECONDS = 120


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
    low_stock_action: str = DEFAULT_LOW_STOCK_ACTION
    low_stock_targets: tuple[dict[str, Any], ...] = ()
    reserve_counts: dict[str, int] = field(default_factory=dict)
    # Gate 21H：低库存中仅入好友采集队列（不占自家空地）的目标
    friend_harvest_targets: tuple[dict[str, Any], ...] = ()
    reserve_actions: dict[str, str] = field(default_factory=dict)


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


def normalize_tier_state(crop: Mapping[str, Any], *,
                         current_tier: int | None = None,
                         harvested_qty: int | None = None) -> tuple[int, int]:
    """Gate 21K：满档自动进阶（stage += 1; grown_count -= current_tier_need，循环处理跨档）。

    给定作物档位曲线与当前阶数 / 已培育朵数，若 grown_count >= 当前阶门槛且未满阶，
    自动进阶并扣除门槛，直至归入正确档位或达到满阶（满阶后已培育朵数归 0）。
    返回归一化后的 ``(current_tier, harvested_qty)``；无档位曲线时原样返回。
    """
    tiers = _normalize_tiers(crop)
    base_tier = current_tier if current_tier is not None else int(crop.get("current_tier") or 1)
    base_grown = harvested_qty if harvested_qty is not None else int(crop.get("harvested_qty") or 0)
    tier = max(1, int(base_tier or 1))
    grown = max(0, int(base_grown or 0))
    if not tiers:
        return tier, grown
    needs = {int(item["tier"]): int(item["need_qty"]) for item in tiers}
    max_tier = max(needs)
    if tier > max_tier:
        tier = max_tier
        grown = 0
        return tier, grown
    guard = 0
    while tier < max_tier and guard < 64:
        guard += 1
        need = needs.get(tier)
        if not need:
            nxt = min((item for item in needs if item > tier), default=max_tier)
            tier = nxt
            continue
        if grown >= need:
            grown -= need
            tier += 1
            continue
        break
    if tier >= max_tier:
        tier = max_tier
        grown = 0
    return tier, grown


def next_tier_gap(crop: Mapping[str, Any], unlocked_plots: int | None = None) -> dict[str, Any]:
    """计算当前作物距离下一阶的缺口与耗时估算。

    字段：current_tier / tier_need_qty / harvested_qty / remaining_qty / is_maxed /
    exp（本阶升阶奖励经验）/ rounds / total_minutes / grow_minutes / tier_count。
    rounds = ceil(remaining_qty / U)，U 为当前已解锁地块数；total_minutes = rounds * grow_minutes。
    Gate 21K：计算前先做满档自动进阶归一化（历史已满档数据无需手工修改即可归入正确档位）。
    """
    code = str(crop.get("crop_code") or "").strip().upper()
    current_tier, harvested = normalize_tier_state(crop)
    current_tier = max(1, current_tier)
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
        # Gate 21G：兜底补满优先未满阶作物，已满阶仅在全部满阶时作为默认兜底
        non_maxed_pool = [code for code in pool_codes if not gaps[code]["is_maxed"]]
        fill_candidates = non_maxed_pool or list(pool_codes)
        fill_code = ""
        if fallback_code and fallback_code in fill_candidates:
            fill_code = fallback_code
        elif fill_candidates:
            fill_code = min(fill_candidates,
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


def normalize_low_stock_action(value: Any) -> str:
    """规范化低库存处理方式（非法值回退 plant_first）。"""
    text = str(value if value is not None else "").strip().lower()
    return text if text in LOW_STOCK_ACTIONS else DEFAULT_LOW_STOCK_ACTION


def normalize_reserve_action(value: Any) -> str:
    """Gate 21H：规范化每作物保底动作（非法值回退 auto）。"""
    text = str(value if value is not None else "").strip().lower()
    return text if text in RESERVE_ACTIONS else DEFAULT_RESERVE_ACTION


def friend_harvest_probe(crops: Any = None) -> dict[str, Any]:
    """Gate 21H：好友采集可用性探测预留钩子（Gate 22A 上线前固定返回不可用）。"""
    return {"available": False, "remaining": 0, "targets": []}


def low_stock_targets(crops: Any, *, only_unlocked: bool = True) -> list[dict[str, Any]]:
    """Gate 21G/21H：库存低于保底数量的作物清单（含每作物 reserve_action）。"""
    targets: list[dict[str, Any]] = []
    normalized = _normalize_crops(crops)
    for code in sorted(normalized):
        crop = normalized[code]
        if only_unlocked and not crop.get("is_unlocked"):
            continue
        try:
            reserve = max(0, int(crop.get("reserve_min_qty") or 0))
            stock = max(0, int(crop.get("stock_qty") or 0))
        except (TypeError, ValueError):
            continue
        if reserve <= 0 or stock >= reserve:
            continue
        targets.append({
            "crop_code": code,
            "name": str(crop.get("name") or code),
            "stock_qty": stock,
            "reserve_min_qty": reserve,
            "gap": reserve - stock,
            "grow_minutes": int(crop.get("grow_minutes") or 0),
            "reserve_action": normalize_reserve_action(crop.get("reserve_action")),
        })
    targets.sort(key=lambda item: (-int(item["gap"]), str(item["crop_code"])))
    return targets


def effective_reserve_actions(policy: Mapping[str, Any] | None,
                              targets: list[dict[str, Any]],
                              *, probe: Mapping[str, Any] | None = None
                              ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Gate 21H/23A：决定每个低库存作物的实际保底动作。

    优先级：显式 plant / friend_harvest 覆盖全局 low_stock_action；
    Gate 23A 修复：``auto`` 在默认/兼容 ``low_stock_action=plant_first`` 下**无条件优先补种接管**
    （不再因好友采集探测可用而被劫持为仅入好友队列，否则极速冲级模式下永远不触发保底补种）；
    ``low_stock_action=friend_harvest_first`` 仍入好友队列，``none`` 仅提醒。
    返回 (plant_targets, friend_targets, actions_by_code)。
    """
    data = dict(policy or {})
    legacy = normalize_low_stock_action(data.get("low_stock_action"))
    plant_targets: list[dict[str, Any]] = []
    friend_targets: list[dict[str, Any]] = []
    actions: dict[str, str] = {}
    for target in targets:
        raw = normalize_reserve_action(target.get("reserve_action"))
        if raw == "plant":
            action = "plant"
        elif raw == "friend_harvest":
            action = "friend_harvest"
        else:  # auto：保底补种优先
            if legacy == "friend_harvest_first":
                action = "friend_harvest"
            elif legacy == "none":
                action = "none"
            else:
                action = "plant"
        code = str(target.get("crop_code") or "")
        actions[code] = action
        entry = dict(target)
        entry["effective_action"] = action
        if action == "plant":
            plant_targets.append(entry)
        elif action == "friend_harvest":
            friend_targets.append(entry)
    return plant_targets, friend_targets, actions


def reserve_skip_reason(decision: Any) -> str:
    """Gate 23A：存在低库存目标但本轮未接管补种时，返回清晰的跳过原因（否则空串）。"""
    targets = list(getattr(decision, "low_stock_targets", ()) or ())
    if not targets:
        return ""
    counts = getattr(decision, "reserve_counts", {}) or {}
    if counts:
        return ""
    actions = getattr(decision, "reserve_actions", {}) or {}
    names = "、".join(
        f"{item.get('name') or item.get('crop_code')}（库存 {int(item.get('stock_qty') or 0)}/"
        f"{int(item.get('reserve_min_qty') or 0)}）"
        for item in targets[:3]
    )
    effective: list[str] = []
    for item in targets:
        code = str(item.get("crop_code") or "")
        action = str(actions.get(code) or "")
        if not action:
            raw = normalize_reserve_action(item.get("reserve_action"))
            legacy = normalize_low_stock_action(getattr(decision, "low_stock_action", None))
            action = ("plant" if raw == "auto" and legacy == "plant_first"
                      else raw if raw in ("plant", "friend_harvest")
                      else "none")
        effective.append(action)
    if effective and all(action == "friend_harvest" for action in effective):
        return f"保底方式为仅好友采集（{names}）"
    if effective and all(action == "none" for action in effective):
        return f"低库存处理方式为仅提醒，未开启自动补种（{names}）"
    if not getattr(decision, "empty_plot_nos", ()):
        return f"当前没有可补种的空地（{names}）"
    return f"未分配保底补种地块（{names}）"


def _allocate_reserve_plots(empty_nos: list[int], targets: list[dict[str, Any]]
                            ) -> tuple[dict[int, str], dict[str, int], list[int]]:
    """按保底缺口把最前面的空地优先分给低库存作物（每格预计收获 1 朵）。"""
    plan: dict[int, str] = {}
    counts: dict[str, int] = {}
    slots = list(empty_nos)
    for target in targets:
        if not slots:
            break
        code = str(target.get("crop_code") or "")
        gap = int(target.get("gap") or 0)
        if not code or gap <= 0:
            continue
        take = min(gap, len(slots))
        for number in slots[:take]:
            plan[number] = code
        slots = slots[take:]
        counts[code] = counts.get(code, 0) + take
    return plan, counts, slots



def select_plot_crop_plan(policy: Mapping[str, Any] | None, crops: Any, plots: Any,
                          fallback_crop_code: str, now_dt: Any) -> StrategyDecision:
    """按策略模式为可补种空地块生成作物分配计划（纯函数）。

    Gate 21G：
      · 已满阶作物不参与极速升阶 / 昼夜冲级（仅在全部作物满阶时按默认兜底）；
      · low_stock_action == 'plant_first' 且存在低库存作物时，优先按缺口把最前面的空地
        分给保底作物（即使该作物已满阶），补足后剩余空地自动回归用户原策略。
    """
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
    low_action = normalize_low_stock_action(data.get("low_stock_action"))
    targets = low_stock_targets(crop_map)
    plant_targets, friend_targets, reserve_actions = effective_reserve_actions(
        data, targets, probe=data.get("friend_harvest_probe"))
    reserve_plan: dict[int, str] = {}
    reserve_counts: dict[str, int] = {}
    work_empty = list(empty_nos)
    if plant_targets and empty_nos:
        reserve_plan, reserve_counts, work_empty = _allocate_reserve_plots(empty_nos, plant_targets)

    def _merge_plan(plan: dict[int, str], counts: dict[str, int]
                    ) -> tuple[dict[int, str], dict[str, int]]:
        merged = dict(reserve_plan)
        merged.update(plan)
        merged_counts = dict(reserve_counts)
        for code, qty in counts.items():
            merged_counts[code] = merged_counts.get(code, 0) + int(qty)
        ordered = {number: merged[number] for number in sorted(merged)}
        return ordered, merged_counts

    def _with_reserve(summary: str) -> str:
        if not reserve_counts:
            return summary
        detail = " + ".join(f"{qty} 格 {_crop_name(crop_map, code)}"
                            for code, qty in sorted(reserve_counts.items()))
        return f"低库存保底补种：{detail}；{summary}"

    def _make(plan: dict[int, str], counts: dict[str, int], *, summary: str,
              phase: str, **kwargs: Any) -> StrategyDecision:
        merged_plan, merged_counts = _merge_plan(plan, counts)
        return StrategyDecision(
            plot_crop_plan=merged_plan, active_phase=phase,
            summary_text=_with_reserve(summary), mode=mode,
            fallback_crop_code=fallback, empty_plot_nos=tuple(empty_nos),
            in_flight=in_flight, allocated_counts=merged_counts,
            low_stock_action=low_action, low_stock_targets=tuple(targets),
            reserve_counts=reserve_counts, friend_harvest_targets=tuple(friend_targets),
            reserve_actions=reserve_actions, **kwargs)

    if mode == "single_crop":
        plan = {plot_no: fallback for plot_no in work_empty}
        summary = (f"单作物循环：{len(work_empty)} 格 "
                   f"{_crop_name(crop_map, fallback) if fallback else '未选择作物'}")
        counts = {fallback: len(work_empty)} if fallback and work_empty else {}
        return _make(plan, counts, summary=summary, phase="single")

    if mode == "custom_blocks":
        custom = _normalize_custom_plan(data)
        plan: dict[int, str] = {}
        counts: dict[str, int] = {}
        known_codes = set(all_codes)
        for plot_no in work_empty:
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
        return _make(plan, counts, summary=summary, phase="custom")

    if mode == "fast_leveling":
        plan, order, counts, ranked = _allocate_fast(
            work_empty, unlocked_pool, crop_map, gaps, in_flight, fallback)
        has_eligible = any(
            not gaps[code]["is_maxed"] and int(gaps[code]["remaining_qty"]) > 0
            for code in unlocked_pool)
        if order and not has_eligible and work_empty:
            summary = "极速冲级（全部满阶兜底）：" + " + ".join(
                _fast_parts(order, counts, crop_map, gaps, annotate_gap=False))
        elif order:
            summary = "极速冲级：" + " + ".join(
                _fast_parts(order, counts, crop_map, gaps, annotate_gap=True))
        elif work_empty:
            summary = "极速冲级：已全部满阶，按兜底作物分配"
        else:
            summary = "极速冲级：当前无空地待补种"
        ranked_out = [entry for entry in ranked if not entry["is_maxed"]] or list(ranked)
        return _make(plan, counts, summary=summary, phase="fast",
                     ranked_crops=tuple(ranked_out), is_daytime=False)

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
        plan = {plot_no: best_code for plot_no in work_empty} if best_code else {}
        counts = {best_code: len(work_empty)} if best_code and work_empty else {}
        best_grow = int((crop_map.get(best_code) or {}).get("grow_minutes") or 0)
        wakeups = _wakeups_per_day(best_grow)
        best_name = _crop_name(crop_map, best_code)
        if work_empty:
            summary = (f"长效省电：{len(work_empty)} 格 {best_name}"
                       f"（{best_grow} 分钟/轮，单日约 {wakeups} 次唤醒）")
        else:
            summary = f"长效省电：当前无空地待补种（主种 {best_name}）"
        return _make(plan, counts, summary=summary, phase="long")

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
        # Gate 21G：已满阶作物不参与昼夜冲级；若白天池全满阶则改用最长的未满阶作物
        non_maxed_day = [code for code in pool if not gaps[code]["is_maxed"]]
        if not non_maxed_day:
            non_maxed_all = [code for code in unlocked_pool if not gaps[code]["is_maxed"]]
            if non_maxed_all:
                longest_nm = max(int(crop_map[code]["grow_minutes"]) for code in non_maxed_all)
                pool = sorted(code for code in non_maxed_all
                              if int(crop_map[code]["grow_minutes"]) == longest_nm)
        plan, order, counts, ranked = _allocate_fast(
            work_empty, pool, crop_map, gaps, in_flight, fallback)
        parts = _fast_parts(order, counts, crop_map, gaps, annotate_gap=False)
        if parts:
            summary = f"白天防打扰（≥{day_minutes}分）：分配 " + " + ".join(parts)
        else:
            summary = f"白天防打扰（≥{day_minutes}分）：当前无空地待补种"
        ranked_out = [entry for entry in ranked if not entry["is_maxed"]] or list(ranked)
        return _make(plan, counts, summary=summary, phase="day",
                     ranked_crops=tuple(ranked_out), is_daytime=True)
    plan, order, counts, ranked = _allocate_fast(
        work_empty, unlocked_pool, crop_map, gaps, in_flight, fallback)
    if order:
        summary = "夜间极速冲级：" + " + ".join(
            _fast_parts(order, counts, crop_map, gaps, annotate_gap=True))
    elif work_empty:
        summary = "夜间极速冲级：已全部满阶，按兜底作物分配"
    else:
        summary = "夜间极速冲级：当前无空地待补种"
    ranked_out = [entry for entry in ranked if not entry["is_maxed"]] or list(ranked)
    return _make(plan, counts, summary=summary, phase="night",
                 ranked_crops=tuple(ranked_out), is_daytime=False)


# ================================================================ Gate 21H：不同批次作物进度对齐
def normalize_batch_align(policy: Mapping[str, Any] | None) -> tuple[bool, int]:
    """读取 batch_align_enabled；等待间隔 Gate 21L 起固定按 15 分钟执行（UI 不再开放编辑）。"""
    data = dict(policy or {})
    enabled = _truthy(data.get("batch_align_enabled"), False)
    return enabled, int(DEFAULT_BATCH_ALIGN_MAX_WAIT_MIN)


def batch_align_decision(policy: Mapping[str, Any] | None, plots: Any, now: Any) -> dict[str, Any]:
    """Gate 21H：本轮存在空地待补种时，是否停种等待下一批生长中地块成熟。

    返回 dict：enabled / wait / delta_min / wake_at / batch_plots / max_wait_min / reason。
      · 全空地：永不等待，立即补种；
      · 生长中地块最近成熟剩余 delta_min <= batch_align_max_wait_min：停种等待，
        wake_at 对齐到该批成熟时刻；
      · 超出最大等待间隔：正常分批立即补种。
    """
    enabled, max_wait = normalize_batch_align(policy)
    try:
        stamp = float(now)
    except (TypeError, ValueError):
        stamp = 0.0
    unlocked: list[int] = []
    empty: list[int] = []
    growing: list[tuple[int, float]] = []
    for plot in plots or ():
        try:
            plot_no = int(_attr(plot, "plot_no"))
        except (TypeError, ValueError):
            continue
        if not 1 <= plot_no <= 24:
            continue
        if not _truthy(_attr(plot, "is_unlocked"), True):
            continue
        state = str(_attr(plot, "state", "") or "").strip().lower()
        if state == "locked":
            continue
        unlocked.append(plot_no)
        if state == "empty":
            empty.append(plot_no)
        elif state == "growing":
            raw = _attr(plot, "mature_at")
            try:
                mature = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                mature = None
            if mature is not None and mature > stamp:
                growing.append((plot_no, mature))
    base = {
        "enabled": bool(enabled),
        "wait": False,
        "delta_min": None,
        "delta_seconds": None,
        "wake_at": None,
        "batch_plots": [],
        "max_wait_min": int(max_wait),
    }
    if not enabled or max_wait <= 0:
        return {**base, "reason": "disabled"}
    if not empty:
        return {**base, "reason": "no_empty"}
    if not unlocked or len(empty) >= len(unlocked):
        return {**base, "reason": "all_empty"}
    if not growing:
        return {**base, "reason": "no_growing"}
    earliest = min(mature for _no, mature in growing)
    delta_seconds = max(0.0, earliest - stamp)
    delta_min = delta_seconds / 60.0
    batch_plots = sorted(no for no, mature in growing
                         if mature <= earliest + BATCH_ALIGN_MERGE_SECONDS)
    base.update({
        "delta_min": round(delta_min, 2),
        "delta_seconds": int(round(delta_seconds)),
        "wake_at": int(round(earliest)),
        "batch_plots": batch_plots,
    })
    if delta_min <= float(max_wait):
        return {**base, "wait": True, "reason": "waiting_batch"}
    return {**base, "reason": "exceeds_max_wait"}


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
    # Gate 21G：昼夜平衡方案分别记录白天 / 夜间作物的阶数缺口，消除 KPI 归属歧义
    day_crop_code: str = ""
    day_crop_name: str = ""
    day_grow_minutes: int = 0
    day_tier_from: int = 0
    day_tier_to: int = 0
    day_remaining_qty: int = 0
    day_rounds: int = 0
    day_total_minutes: int = 0
    night_crop_code: str = ""
    night_crop_name: str = ""
    night_grow_minutes: int = 0
    night_tier_from: int = 0
    night_tier_to: int = 0
    night_remaining_qty: int = 0
    night_rounds: int = 0
    night_total_minutes: int = 0
    night_exp_reward: int = 0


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
    # Gate 21G：已满阶作物绝不参与系统推荐升阶（仅在全部满阶时作为兜底展示）
    non_maxed_ranked = [entry for entry in ranked if not entry["is_maxed"]]
    primary = eligible[0] if eligible else (
        non_maxed_ranked[0] if non_maxed_ranked else ranked[0])
    primary_code = primary["crop_code"]
    primary_gap = gaps[primary_code]
    primary_crop = crop_map[primary_code]
    if len(eligible) > 1:
        secondary = eligible[1]
    elif len(non_maxed_ranked) > 1 and non_maxed_ranked[0]["crop_code"] == primary_code:
        secondary = non_maxed_ranked[1]
    else:
        secondary = None
    if secondary is not None and secondary["crop_code"] == primary_code:
        secondary = None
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
            f"主种：{p_name}（还差 {p_remaining} 朵升 {p_to} 阶）")
        fast_bullets.append(
            f"防溢出次选：{s_name}（差 {int(s_gap['remaining_qty'])} 朵）")
    else:
        fast_bullets.append(
            f"主种：{p_name}（还差 {p_remaining} 朵升 {p_to} 阶）")
    fast_bullets.append(
        f"按满田 {unlocked_count} 格测算：约 {p_rounds} 轮 · {humanize_minutes(p_total)}")
    if p_exp > 0:
        fast_bullets.append(f"预计升阶奖励经验 +{p_exp}")
    fast_bullets.append(f"单日约 {p_wakeups} 次唤醒")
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
        key="fast_leveling", mode="fast_leveling", title="极速升阶", tag="推荐",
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
    # Gate 21G：白天池已满阶作物不参与冲级；若全满阶则改用最长的未满阶已解锁作物
    non_maxed_day_pool = [code for code in day_pool if not gaps[code]["is_maxed"]]
    if not non_maxed_day_pool:
        non_maxed_unlocked = [code for code in unlocked_pool if not gaps[code]["is_maxed"]]
        if non_maxed_unlocked:
            longest_nm = max(int(crop_map[code]["grow_minutes"]) for code in non_maxed_unlocked)
            day_pool = sorted(code for code in non_maxed_unlocked
                              if int(crop_map[code]["grow_minutes"]) == longest_nm)
        elif day_pool:
            day_pool = []      # 全部满阶时白天池交由兜底逻辑处理，不把满阶列为冲级推荐
    day_ranked = _ranked_entries(day_pool, crop_map, gaps, in_flight) if day_pool else []
    day_non_maxed = [entry for entry in day_ranked if not entry["is_maxed"]]
    day_eligible = [entry for entry in day_non_maxed
                    if int(entry["remaining_qty"]) > 0]
    if day_eligible:
        day_primary = day_eligible[0]
    elif day_non_maxed:
        day_primary = day_non_maxed[0]
    elif day_ranked:
        day_primary = day_ranked[0]
    else:
        day_primary = primary
    day_code = day_primary["crop_code"]
    day_gap = gaps[day_code]
    if day_gap["is_maxed"] and non_maxed_ranked:
        # 防止满阶作物作为白天推荐：回退到最优未满阶作物
        day_code = primary_code
        day_gap = gaps[day_code]
    day_name = str(crop_map[day_code]["name"])
    day_grow = int(crop_map[day_code]["grow_minutes"] or 0)
    day_from = int(day_gap["current_tier"])
    day_to = int(day_gap["next_tier"])
    day_remaining = int(day_gap["remaining_qty"])
    day_rounds = int(day_gap["rounds"])
    day_total = int(day_gap["total_minutes"])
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
    if day_gap["is_maxed"]:
        day_status = f"{day_name} 已满阶"
    else:
        day_status = f"{day_name} {day_from}阶→{day_to}阶 · 差 {day_remaining} 朵"
    if primary_gap["is_maxed"]:
        night_status = f"{night_name} 已满阶"
    else:
        night_status = f"{night_name} {p_from}阶→{p_to}阶 · 差 {p_remaining} 朵"
    day_bullets = [
        f"白天：{day_status}",
        f"夜间：{night_status}",
    ]
    if not primary_gap["is_maxed"]:
        day_bullets.append(f"夜间冲级：约 {night_days:g} 天完成升阶")
    if p_exp > 0:
        day_bullets.append(f"预计升阶奖励经验 +{p_exp}")
    day_summary = (
        f"白天主种 {day_name}（{day_grow} 分钟防打扰，约 {day_wakeups} 次唤醒）；"
        f"夜间主种 {night_name}（每晚约 {per_night} 朵，约 {night_days:g} 天升 {p_to} 阶）")
    plans.append(RecommendedPlan(
        key="day_night", mode="day_night", title="昼夜平衡", tag="防打扰",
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
        day_crop_code=day_code, day_crop_name=day_name, day_grow_minutes=day_grow,
        day_tier_from=day_from, day_tier_to=day_to, day_remaining_qty=day_remaining,
        day_rounds=day_rounds, day_total_minutes=day_total,
        night_crop_code=night_code, night_crop_name=night_name,
        night_grow_minutes=night_grow,
        night_tier_from=p_from, night_tier_to=p_to,
        night_remaining_qty=p_remaining, night_rounds=p_rounds,
        night_total_minutes=p_total, night_exp_reward=p_exp,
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
        key="long_cycle", mode="long_cycle", title="长效省电", tag="省电",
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


# ================================================================ Gate 21L：花式种植预估成型耗时
def estimate_fancy_completion(plan: Any, crops: Any, *,
                              fallback_crop_code: str = "") -> dict[str, Any]:
    """按 6×4 画板已分配花种的生长周期估算并行成型耗时（纯函数）。

    所有已解锁地块同时生长，因此整盘成型耗时 = 已分配花种中最长生长周期；
    未显式分配的地块共用一个默认花种（fallback_crop_code）。
    返回 total_minutes / label / parallel_plots / by_crop / dominant_crop_code。
    """
    crop_map = _normalize_crops(crops)
    normalized_plan = _normalize_custom_plan({"custom_plan": plan or {}})
    explicit_codes = list(normalized_plan.values())
    counts: dict[str, int] = {}
    for code in explicit_codes:
        if code in crop_map:
            counts[code] = counts.get(code, 0) + 1
    if not counts and fallback_crop_code:
        fallback = str(fallback_crop_code or "").strip().upper()
        if fallback in crop_map:
            counts[fallback] = 1
    total_minutes = 0
    dominant = ""
    for code, _count in counts.items():
        grow = max(0, int(crop_map[code].get("grow_minutes") or 0))
        if grow > total_minutes:
            total_minutes = grow
            dominant = code
    if not dominant and counts:
        dominant = sorted(counts)[0]
    return {
        "total_minutes": total_minutes,
        "label": humanize_minutes(total_minutes) if total_minutes > 0 else "0 分钟",
        "parallel_plots": len(explicit_codes),
        "assigned_cells": sum(counts.values()),
        "by_crop": {code: {"count": count,
                           "grow_minutes": int(crop_map[code].get("grow_minutes") or 0)}
                    for code, count in sorted(counts.items())},
        "dominant_crop_code": dominant,
    }
