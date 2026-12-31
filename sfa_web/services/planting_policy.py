"""Gate 21E：用户智能种植策略配置服务层（DB CRUD + 实时预览）。

存储于 SQLite v21 `user_planting_policy`（每用户一行，默认 single_crop）；
算法完全委托 `farm_core.planting_strategy`，本模块只做校验、持久化与视图拼装。
"""
from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from .. import db
from ..farm_core import planting_strategy

PLANTING_MODES = planting_strategy.PLANTING_MODES
MODE_LABELS = planting_strategy.MODE_LABELS
DAY_MIN_MINUTES_CHOICES = planting_strategy.DAY_MIN_MINUTES_CHOICES
LOW_STOCK_ACTIONS = planting_strategy.LOW_STOCK_ACTIONS
LOW_STOCK_LABELS = planting_strategy.LOW_STOCK_LABELS
RESERVE_ACTIONS = planting_strategy.RESERVE_ACTIONS
RESERVE_ACTION_LABELS = planting_strategy.RESERVE_ACTION_LABELS
DEFAULT_POLICY = {
    "mode": "single_crop",
    "day_start": planting_strategy.DEFAULT_DAY_START,
    "day_end": planting_strategy.DEFAULT_DAY_END,
    "day_min_minutes": planting_strategy.DEFAULT_DAY_MIN_MINUTES,
    "custom_plan": {},
    "low_stock_action": planting_strategy.DEFAULT_LOW_STOCK_ACTION,
    "batch_align_enabled": planting_strategy.DEFAULT_BATCH_ALIGN_ENABLED,
    "batch_align_max_wait_min": planting_strategy.DEFAULT_BATCH_ALIGN_MAX_WAIT_MIN,
}


def _now() -> int:
    return db.now()


def _require_user(user_id: int) -> int:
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


def _safe_plan(raw: Any) -> dict[str, str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        return {}
    plan: dict[str, str] = {}
    for key, value in raw.items():
        try:
            number = int(str(key).strip())
        except (TypeError, ValueError):
            continue
        code = str(value or "").strip().upper()
        if 1 <= number <= 24 and code:
            plan[str(number)] = code
    return {str(number): plan[str(number)] for number in sorted(int(k) for k in plan)}


def _policy_dict(row: dict[str, Any]) -> dict[str, Any]:
    mode = str(row.get("mode") or "single_crop").strip()
    if mode not in PLANTING_MODES:
        mode = "single_crop"
    day_min = int(row.get("day_min_minutes") or 120)
    if day_min not in DAY_MIN_MINUTES_CHOICES:
        day_min = 120
    plan = _safe_plan(row.get("custom_plan_json"))
    low_action = planting_strategy.normalize_low_stock_action(row.get("low_stock_action"))
    enabled, max_wait = planting_strategy.normalize_batch_align({
        "batch_align_enabled": row.get("batch_align_enabled"),
        "batch_align_max_wait_min": row.get("batch_align_max_wait_min"),
    })
    return {
        "user_id": int(row["user_id"]),
        "mode": mode,
        "mode_label": MODE_LABELS.get(mode, mode),
        "day_start": str(row.get("day_start") or "08:30"),
        "day_end": str(row.get("day_end") or "22:00"),
        "day_min_minutes": day_min,
        "custom_plan": plan,
        "custom_plan_json": json.dumps(plan, ensure_ascii=False),
        "low_stock_action": low_action,
        "low_stock_label": LOW_STOCK_LABELS.get(low_action, low_action),
        "batch_align_enabled": bool(enabled),
        "batch_align_max_wait_min": int(max_wait),
        "reserve_override": _parse_reserve_override(row.get("reserve_override_json")),
        "updated_at": int(row.get("updated_at") or 0),
    }


def get_policy(user_id: int) -> dict[str, Any]:
    uid = _require_user(user_id)
    row = db.q1("SELECT * FROM user_planting_policy WHERE user_id = ?", (uid,))
    if row is None:
        db.ex(
            "INSERT OR IGNORE INTO user_planting_policy(user_id, mode, day_start,"
            " day_end, day_min_minutes, custom_plan_json, updated_at)"
            " VALUES (?, 'single_crop', '08:30', '22:00', 120, '{}', ?)",
            (uid, _now()),
        )
        row = db.q1("SELECT * FROM user_planting_policy WHERE user_id = ?", (uid,))
    if row is None:
        return _policy_dict({
            "user_id": uid, "mode": "single_crop", "day_start": "08:30",
            "day_end": "22:00", "day_min_minutes": 120,
            "custom_plan_json": "{}", "low_stock_action": "plant_first",
            "batch_align_enabled": 0, "batch_align_max_wait_min": 15,
            "reserve_override_json": "{}", "updated_at": 0,
        })
    return _policy_dict(row)


# ================================================================ Gate 21L：低库存保底临时接管状态机
def _parse_reserve_override(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        data = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return {}
    if not isinstance(data, dict):
        return {}
    if not data.get("active"):
        return {}
    return data


def _policy_snapshot(policy: Mapping[str, Any] | dict[str, Any]) -> dict[str, Any]:
    return {
        "mode": str(policy.get("mode") or "single_crop"),
        "day_start": str(policy.get("day_start") or "08:30"),
        "day_end": str(policy.get("day_end") or "22:00"),
        "day_min_minutes": int(policy.get("day_min_minutes") or 120),
        "custom_plan": dict(policy.get("custom_plan") or {}),
        "low_stock_action": planting_strategy.normalize_low_stock_action(
            policy.get("low_stock_action")),
        "batch_align_enabled": bool(
            planting_strategy.normalize_batch_align(policy)[0]),
        "batch_align_max_wait_min": int(
            planting_strategy.normalize_batch_align(policy)[1]),
    }


def _write_reserve_override(uid: int, override: dict[str, Any]) -> None:
    payload = json.dumps(override if override and override.get("active") else {},
                         ensure_ascii=False)
    db.ex("UPDATE user_planting_policy SET reserve_override_json = ? WHERE user_id = ?",
          (payload, uid))


def _friend_probe(uid: int, crops: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        from . import friend_collect

        return friend_collect.probe_for_user(uid, crops=crops)
    except Exception:  # noqa: BLE001 - 好友采集服务不可用时回落不可用（自动补种）
        return {}


def _plant_reserve_targets(policy: dict[str, Any], crops: list[dict[str, Any]],
                           user_id: int | None = None) -> list[dict[str, Any]]:
    targets = planting_strategy.low_stock_targets(crops)
    probe = _friend_probe(int(user_id), crops) if user_id else planting_strategy.friend_harvest_probe()
    plant_targets, _friend, _actions = planting_strategy.effective_reserve_actions(
        policy, targets, probe=probe)
    return plant_targets


def reserve_recheck_needed(user_id: int) -> bool:
    """Gate 21M：低库存保底接管前是否需要先顺路扫背包核对真值。"""
    try:
        uid = _require_user(user_id)
    except (LookupError, ValueError):
        return False
    stored = get_policy(uid)
    if _parse_reserve_override(stored.get("reserve_override")).get("active"):
        return False
    return bool(_plant_reserve_targets(stored, crop_strategy_catalog(), user_id=uid))


def reconcile_reserve_override(user_id: int, *, crops: list[dict[str, Any]] | None = None,
                               now: Any = None, trigger: str = "",
                               backpack_recheck: Any = None) -> dict[str, Any]:
    """Gate 21L：低库存保底接管 / 达标恢复状态机（幂等）。

    · 存在有效处理方式为补种（reserve_action == plant，或 auto 且好友采集不可用回落补种）的
      低库存作物且尚未接管 → 把当前原始策略快照写入 reserve_override（不覆盖主策略列）；
    · 全部触发补种保底的低库存作物库存达标 → 清空接管态，自动恢复用户原本主策略。
    返回 {"active": bool, "entered": bool, "restored": bool, ...}。
    """
    uid = _require_user(user_id)
    stored = get_policy(uid)
    items = crops if crops is not None else crop_strategy_catalog()
    targets = _plant_reserve_targets(stored, items, user_id=uid)
    override = _parse_reserve_override(stored.get("reserve_override"))
    # Gate 21M：准备切入低库存保底接管前，先强制顺路扫背包刷新真值，再按真值重判定
    recheck_result: dict[str, Any] = {}
    if targets and not override.get("active") and callable(backpack_recheck):
        try:
            recheck_result = backpack_recheck() or {}
        except Exception:  # noqa: BLE001 - 真值复核失败按原台账继续判定
            recheck_result = {}
        items = crop_strategy_catalog()
        targets = _plant_reserve_targets(stored, items, user_id=uid)
    if now is None:
        stamp = _now()
    else:
        try:
            stamp = int(now)
        except (TypeError, ValueError):
            stamp = int(planting_strategy.coerce_now_dt(now).timestamp())
    if targets:
        primary = targets[0]
        if not override.get("active"):
            override = {
                "active": True,
                "crop_code": str(primary.get("crop_code") or ""),
                "crop_name": str(primary.get("name") or primary.get("crop_code") or ""),
                "trigger": trigger or "low_stock",
                "started_at": stamp,
                "original": _policy_snapshot(stored),
                "targets": [
                    {"crop_code": str(item.get("crop_code") or ""),
                     "name": str(item.get("name") or ""),
                     "stock_qty": int(item.get("stock_qty") or 0),
                     "reserve_min_qty": int(item.get("reserve_min_qty") or 0),
                     "gap": int(item.get("gap") or 0)}
                    for item in targets
                ],
            }
            _write_reserve_override(uid, override)
            return {"active": True, "entered": True, "restored": False,
                    "backpack_recheck": recheck_result,
                    "trigger": override.get("trigger", ""),
                    "crop_code": override["crop_code"],
                    "crop_name": override["crop_name"],
                    "label": f"保底补种 · {override['crop_name']}（达标后恢复原策略）",
                    "original_mode": (override.get("original") or {}).get("mode", ""),
                    "targets": override.get("targets", [])}
        # 已接管：若首选作物已达标，把接管目标切到剩余低库存作物（保留原始快照）
        changed = False
        if str(primary.get("crop_code") or "") != str(override.get("crop_code") or ""):
            override["crop_code"] = str(primary.get("crop_code") or "")
            override["crop_name"] = str(primary.get("name") or "")
            changed = True
        new_targets = [
            {"crop_code": str(item.get("crop_code") or ""),
             "name": str(item.get("name") or ""),
             "stock_qty": int(item.get("stock_qty") or 0),
             "reserve_min_qty": int(item.get("reserve_min_qty") or 0),
             "gap": int(item.get("gap") or 0)}
            for item in targets
        ]
        if new_targets != override.get("targets"):
            override["targets"] = new_targets
            changed = True
        if changed:
            _write_reserve_override(uid, override)
        return {"active": True, "entered": False, "restored": False,
                "trigger": override.get("trigger", ""),
                "crop_code": override.get("crop_code", ""),
                "crop_name": override.get("crop_name", ""),
                "label": f"保底补种 · {override.get('crop_name', '')}（达标后恢复原策略）",
                "original_mode": (override.get("original") or {}).get("mode", ""),
                "targets": override.get("targets", [])}
    if override.get("active"):
        original = override.get("original") or {}
        mode = str(original.get("mode") or stored.get("mode") or "single_crop")
        _write_reserve_override(uid, {})
        return {"active": False, "entered": False, "restored": True,
                "trigger": trigger or override.get("trigger", ""),
                "crop_code": override.get("crop_code", ""),
                "crop_name": override.get("crop_name", ""),
                "original_mode": mode,
                "original_mode_label": MODE_LABELS.get(mode, mode)}
    return {"active": False, "entered": False, "restored": False}


def _reserve_override_view(override: dict[str, Any]) -> dict[str, Any]:
    if not override or not override.get("active"):
        return {"active": False}
    original = override.get("original") or {}
    return {
        "active": True,
        "crop_code": str(override.get("crop_code") or ""),
        "crop_name": str(override.get("crop_name") or ""),
        "label": f"保底补种 · {override.get('crop_name', '')}（达标后恢复原策略）",
        "trigger": str(override.get("trigger") or ""),
        "started_at": int(override.get("started_at") or 0),
        "original_mode": str(original.get("mode") or ""),
        "original_mode_label": MODE_LABELS.get(str(original.get("mode") or ""), ""),
        "targets": list(override.get("targets") or []),
    }


def _active_strategy_view(policy: dict[str, Any], crops: list[dict[str, Any]],
                          override: dict[str, Any],
                          recommended: list[Any]) -> dict[str, Any]:
    crops_by_code = {str(item["crop_code"]): item for item in crops}
    if override.get("active"):
        name = str(override.get("crop_name") or override.get("crop_code") or "")
        display = f"保底补种 · {name}（达标后恢复原策略）"
        return {
            "mode": "single_crop",
            "mode_label": "保底补种",
            "effective_mode": "single_crop",
            "display": display,
            "label": display,
            "summary": display,
            "reserve_active": True,
            "reserve_crop_code": str(override.get("crop_code") or ""),
            "reserve_crop_name": name,
            "original_mode": str((override.get("original") or {}).get("mode") or ""),
        }
    mode = str(policy.get("mode") or "single_crop")
    mode_label = MODE_LABELS.get(mode, mode)
    primary_name = ""
    if mode == "single_crop":
        fallback = str(policy.get("fallback_crop_code") or "").strip().upper()
        if fallback and fallback in crops_by_code:
            primary_name = str(crops_by_code[fallback].get("name") or "")
        display = f"单作物种植 · {primary_name}" if primary_name else "单作物种植"
    elif mode == "fast_leveling":
        plan = next((item for item in recommended if getattr(item, "key", "") == "fast_leveling"), None)
        primary_name = str(getattr(plan, "primary_crop_name", "") or "")
        display = (f"极速升阶 · {primary_name}" if primary_name
                   else "极速升阶")
    elif mode == "day_night":
        display = "昼夜平衡"
    elif mode == "long_cycle":
        display = "长效省电"
    else:
        plan = dict(policy.get("custom_plan") or {})
        counts: dict[str, int] = {}
        for code in plan.values():
            upper = str(code or "").strip().upper()
            if upper:
                counts[upper] = counts.get(upper, 0) + 1
        dominant = ""
        if counts:
            dominant = sorted(counts, key=lambda key: (-counts[key], key))[0]
        dominant_name = str((crops_by_code.get(dominant) or {}).get("name") or "")
        display = (f"花式种植 · {dominant_name}" if dominant_name else "花式种植")
    return {
        "mode": mode,
        "mode_label": mode_label,
        "effective_mode": mode,
        "display": display,
        "label": display,
        "summary": display,
        "primary_crop_name": primary_name,
        "reserve_active": False,
        "reserve_crop_code": "",
        "reserve_crop_name": "",
    }


def convergence_window_minutes(user_id: int | None = None) -> int:
    """Gate 21K：齐步收敛合并窗口唯一配置源 —— 读取用户策略的批次进度对齐设置。

    ``batch_align_enabled`` 开启时返回 ``batch_align_max_wait_min``（0 表示关闭合并）；
    关闭时返回 0。缺失用户上下文或策略不可读时回退旧 system_settings 的
    ``hetero_convergence_minutes``（仅后端兼容读取，不再有前端重复入口）。
    """
    if user_id:
        try:
            enabled, wait = planting_strategy.normalize_batch_align(get_policy(int(user_id)))
            return int(wait) if enabled else 0
        except Exception:  # noqa: BLE001 - 用户策略不可读时回落旧配置
            pass
    try:
        from . import sample_registry

        value = int(sample_registry.get_policy().get("hetero_convergence_minutes", 15))
    except Exception:  # noqa: BLE001
        value = 15
    return max(0, min(120, value))


def _validate_time(value: Any, label: str) -> str:
    minutes = planting_strategy.parse_hhmm(value, label)
    return planting_strategy.format_hhmm(minutes)


def _normalize_custom_plan(raw: Any) -> dict[str, str]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            decoded = json.loads(text)
        except ValueError as exc:
            raise ValueError("自定义配田方案必须是合法 JSON 对象") from exc
        raw = decoded
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("自定义配田方案必须是对象（格号 → 作物编码）")
    valid_codes = {
        str(row["crop_code"]).strip().upper()
        for row in db.q("SELECT crop_code FROM crop_catalog")
    }
    plan: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(key, bool):
            raise ValueError("自定义配田格号必须是 1~24 的整数")
        key_text = str(key).strip()
        if not key_text.isdigit():
            raise ValueError("自定义配田格号必须是 1~24 的整数")
        number = int(key_text)
        if not 1 <= number <= 24:
            raise ValueError("自定义配田格号必须在 1~24 之间")
        if value is None or str(value).strip() == "":
            continue
        code = str(value).strip().upper()
        if code not in valid_codes:
            raise ValueError(f"作物编码不存在：{code}")
        plan[str(number)] = code
    return {str(number): plan[str(number)] for number in sorted(int(k) for k in plan)}


def _merge_policy(current: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(fields, dict):
        raise ValueError("策略配置必须是对象")
    allowed = {"mode", "day_start", "day_end", "day_min_minutes",
               "custom_plan", "custom_plan_json", "low_stock_action",
               "batch_align_enabled", "batch_align_max_wait_min"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不支持的策略字段：{', '.join(sorted(unknown))}")
    merged = {
        "user_id": int(current["user_id"]),
        "mode": str(current.get("mode") or "single_crop"),
        "day_start": str(current.get("day_start") or "08:30"),
        "day_end": str(current.get("day_end") or "22:00"),
        "day_min_minutes": int(current.get("day_min_minutes") or 120),
        "custom_plan": dict(current.get("custom_plan") or {}),
        "low_stock_action": planting_strategy.normalize_low_stock_action(
            current.get("low_stock_action")),
        "batch_align_enabled": bool(planting_strategy.normalize_batch_align(current)[0]),
        "batch_align_max_wait_min": planting_strategy.normalize_batch_align(current)[1],
        "updated_at": int(current.get("updated_at") or 0),
    }
    if "low_stock_action" in fields:
        raw_action = str(fields.get("low_stock_action") or "").strip().lower()
        if raw_action not in LOW_STOCK_ACTIONS:
            raise ValueError(f"低库存处理方式只能是 {' / '.join(LOW_STOCK_ACTIONS)}")
        merged["low_stock_action"] = raw_action
    if "mode" in fields:
        mode = str(fields["mode"] or "").strip()
        if mode not in PLANTING_MODES:
            raise ValueError(f"策略模式只能是 {' / '.join(PLANTING_MODES)}")
        merged["mode"] = mode
    if "day_start" in fields:
        merged["day_start"] = _validate_time(fields["day_start"], "白天开始时间")
    if "day_end" in fields:
        merged["day_end"] = _validate_time(fields["day_end"], "白天结束时间")
    if "day_min_minutes" in fields:
        raw = fields["day_min_minutes"]
        if isinstance(raw, bool):
            raise ValueError("白天最短成熟时长必须是整数")
        try:
            if isinstance(raw, float) and not raw.is_integer():
                raise ValueError
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("白天最短成熟时长必须是整数") from exc
        if value not in DAY_MIN_MINUTES_CHOICES:
            raise ValueError("白天最短成熟时长只能是 30 / 60 / 120 / 180 / 240 分钟")
        merged["day_min_minutes"] = value
    if "custom_plan" in fields or "custom_plan_json" in fields:
        raw = fields.get("custom_plan", fields.get("custom_plan_json"))
        merged["custom_plan"] = _normalize_custom_plan(raw)
    if "batch_align_enabled" in fields:
        raw = fields["batch_align_enabled"]
        if isinstance(raw, bool):
            flag = 1 if raw else 0
        elif isinstance(raw, int | float) and not isinstance(raw, bool) and int(raw) == raw and int(raw) in (0, 1):
            flag = int(raw)
        else:
            text = str(raw).strip().lower()
            if text in ("1", "true", "yes", "on"):
                flag = 1
            elif text in ("0", "false", "no", "off"):
                flag = 0
            else:
                raise ValueError("批次对齐开关必须是布尔值或 0/1")
        merged["batch_align_enabled"] = bool(flag)
    if "batch_align_max_wait_min" in fields:
        # Gate 21L：等待间隔固定 15 分钟；仍校验入参合法性，但忽略具体值
        raw = fields["batch_align_max_wait_min"]
        if isinstance(raw, bool):
            raise ValueError("批次对齐最大等待分钟必须是 0~180 的整数")
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError("批次对齐最大等待分钟必须是 0~180 的整数")
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("批次对齐最大等待分钟必须是 0~180 的整数") from exc
        if not 0 <= value <= planting_strategy.BATCH_ALIGN_MAX_WAIT_LIMIT:
            raise ValueError("批次对齐最大等待分钟必须在 0~180 之间")
        merged["batch_align_max_wait_min"] = int(
            planting_strategy.DEFAULT_BATCH_ALIGN_MAX_WAIT_MIN)
    return merged


def update_policy(user_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    uid = _require_user(user_id)
    current = get_policy(uid)
    merged = _merge_policy(current, fields)
    changed_keys = [key for key in ("mode", "day_start", "day_end",
                                    "day_min_minutes", "custom_plan",
                                    "low_stock_action", "batch_align_enabled",
                                    "batch_align_max_wait_min")
                    if merged[key] != current.get(key)]
    if not changed_keys:
        return get_policy(uid)
    now = _now()
    db.ex(
        "UPDATE user_planting_policy SET mode=?, day_start=?, day_end=?,"
        " day_min_minutes=?, custom_plan_json=?, low_stock_action=?,"
        " batch_align_enabled=?, batch_align_max_wait_min=?, updated_at=?"
        " WHERE user_id=?",
        (merged["mode"], merged["day_start"], merged["day_end"],
         int(merged["day_min_minutes"]),
         json.dumps(merged["custom_plan"], ensure_ascii=False),
         merged["low_stock_action"], int(merged["batch_align_enabled"]),
         int(merged["batch_align_max_wait_min"]), now, uid),
    )
    # Gate 21L：保底临时接管期间用户修改主策略，同步刷新快照中的原始策略（主策略列本身永不丢）
    override = _parse_reserve_override((current or {}).get("reserve_override"))
    if override.get("active"):
        override["original"] = _policy_snapshot(merged)
        db.ex("UPDATE user_planting_policy SET reserve_override_json = ? WHERE user_id = ?",
              (json.dumps(override, ensure_ascii=False), uid))
    return get_policy(uid)


def update_crop_progress(user_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    """Gate 21F/23B：快捷校准任意已解锁花的当前阶数 / 已培育朵数；也支持手动切换解锁状态。"""
    _require_user(user_id)
    if not isinstance(fields, dict):
        raise ValueError("作物进度校准参数必须是对象")
    unknown = set(fields) - {"crop_code", "current_tier", "harvested_qty",
                             "stock_qty", "reserve_min_qty", "reserve_action",
                             "is_unlocked"}
    if unknown:
        raise ValueError(f"不支持的进度字段：{', '.join(sorted(unknown))}")
    code = str(fields.get("crop_code") or "").strip().upper()
    if not code:
        raise ValueError("缺少作物编码 crop_code")
    row = db.q1("SELECT * FROM crop_catalog WHERE crop_code = ?", (code,))
    if row is None:
        raise LookupError(f"作物不存在：{code}")
    unlocked_before = bool(int(row.get("is_unlocked") or 0))
    unlock_request: bool | None = None
    if "is_unlocked" in fields:
        raw_flag = fields.get("is_unlocked")
        if isinstance(raw_flag, bool):
            unlock_request = raw_flag
        elif isinstance(raw_flag, int) and raw_flag in (0, 1):
            unlock_request = bool(raw_flag)
        else:
            text = str(raw_flag).strip().lower()
            if text in ("1", "true", "yes", "on"):
                unlock_request = True
            elif text in ("0", "false", "no", "off"):
                unlock_request = False
            else:
                raise ValueError("解锁状态必须是布尔值或 0/1")
    if not unlocked_before and unlock_request is not True:
        raise ValueError(f"作物尚未解锁，无法校准进度：{code}")
    try:
        tiers = json.loads(row.get("stage_tiers_json") or "[]")
    except (TypeError, ValueError):
        tiers = []
    tier_numbers = [int(item.get("tier") or 0) for item in tiers
                    if isinstance(item, dict)] or [1]
    max_tier = max(1, max(tier_numbers))

    def _as_int(raw: Any, label: str) -> int:
        if raw is None or isinstance(raw, bool):
            raise ValueError(f"{label}必须是整数")
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError(f"{label}必须是整数")
        try:
            return int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}必须是整数") from exc

    updates: dict[str, int] = {}
    if unlock_request is not None:
        updates["is_unlocked"] = 1 if unlock_request else 0
    if "current_tier" in fields:
        tier = _as_int(fields.get("current_tier"), "当前阶数")
        if not 1 <= tier <= max_tier:
            raise ValueError(f"当前阶数必须在 1~{max_tier} 之间")
        updates["current_tier"] = tier
        if "harvested_qty" not in fields:
            # 切换阶数且未显式提供已培育朵数时，新阶进度从 0 重新累计
            updates["harvested_qty"] = 0
    if "harvested_qty" in fields:
        qty = _as_int(fields.get("harvested_qty"), "已培育朵数")
        if not 0 <= qty <= 10_000_000:
            raise ValueError("已培育朵数必须在 0~10000000 之间")
        updates["harvested_qty"] = qty
    if "stock_qty" in fields:
        stock = _as_int(fields.get("stock_qty"), "实时库存")
        if not 0 <= stock <= 10_000_000:
            raise ValueError("实时库存必须在 0~10000000 之间")
        updates["stock_qty"] = stock
    if "reserve_min_qty" in fields:
        reserve = _as_int(fields.get("reserve_min_qty"), "保底数量")
        if not 0 <= reserve <= 10_000_000:
            raise ValueError("保底数量必须在 0~10000000 之间")
        updates["reserve_min_qty"] = reserve
    reserve_action_value = ""
    if "reserve_action" in fields:
        reserve_action_value = str(fields.get("reserve_action") or "").strip().lower()
        if reserve_action_value not in RESERVE_ACTIONS:
            raise ValueError(f"低库存保底动作只能是 {' / '.join(RESERVE_ACTIONS)}")
        updates["reserve_action"] = reserve_action_value
    if not updates:
        raise ValueError("至少需要提供 current_tier / harvested_qty / stock_qty / reserve_min_qty / reserve_action / is_unlocked")
    tier_value = updates.get("current_tier", int(row.get("current_tier") or 1))
    harvested_value = updates.get("harvested_qty", int(row.get("harvested_qty") or 0))
    unlocked_value = updates.get("is_unlocked", 1 if unlocked_before else 0)
    # Gate 21K：手动校准后同样执行满档自动进阶（如 6 阶 600 朵 → 7 阶 0 朵）
    raw_crop = dict(row)
    raw_crop["current_tier"] = tier_value
    raw_crop["harvested_qty"] = harvested_value
    norm_tier, norm_grown = planting_strategy.normalize_tier_state(raw_crop)
    if norm_tier != tier_value or norm_grown != harvested_value:
        tier_value, harvested_value = norm_tier, norm_grown
        updates["current_tier"] = tier_value
        updates["harvested_qty"] = harvested_value
    db.ex(
        "UPDATE crop_catalog SET is_unlocked = ?, current_tier = ?, harvested_qty = ?,"
        " stock_qty = ?, reserve_min_qty = ?, reserve_action = ?, updated_at = ?"
        " WHERE crop_code = ?",
        (int(unlocked_value), tier_value, harvested_value,
         updates.get("stock_qty", int(row.get("stock_qty") or 0)),
         updates.get("reserve_min_qty", int(row.get("reserve_min_qty") or 0)),
         updates.get("reserve_action",
                     planting_strategy.normalize_reserve_action(row.get("reserve_action"))),
         _now(), code),
    )
    updated = db.q1("SELECT * FROM crop_catalog WHERE crop_code = ?", (code,)) or {}
    override_state: dict[str, Any] = {}
    try:
        override_state = reconcile_reserve_override(user_id, trigger="progress")
    except Exception:  # noqa: BLE001 - 保底状态同步失败不影响进度保存
        override_state = {}
    return {
        "reserve_override": override_state,
        "crop_code": code,
        "name": str(updated.get("name") or row.get("name") or code),
        "grow_minutes": int(updated.get("grow_minutes") or 0),
        "is_unlocked": bool(int(updated.get("is_unlocked") or 0)),
        "unlocked_changed": bool(
            unlock_request is not None and unlock_request != unlocked_before),
        "current_tier": int(updated.get("current_tier") or 1),
        "harvested_qty": int(updated.get("harvested_qty") or 0),
        "stock_qty": int(updated.get("stock_qty") or 0),
        "reserve_min_qty": int(updated.get("reserve_min_qty") or 0),
        "reserve_action": planting_strategy.normalize_reserve_action(
            updated.get("reserve_action")),
        "max_tier": max_tier,
        "updated_at": int(updated.get("updated_at") or 0),
    }


def recompute_strategy_after_crop_change(user_id: int, *, trigger: str = "",
                                         now: Any = None) -> dict[str, Any]:
    """Gate 23B：新作物自动解锁或进度变化后立即重算推荐方案与实时排行（轻量摘要）。"""
    uid = _require_user(user_id)
    try:
        state = policy_state(uid, now=now)
    except Exception:  # noqa: BLE001 - 重算失败不阻断主流程
        return {"ok": False, "trigger": str(trigger or ""), "plans": [],
                "fast_rank": [], "unlocked_count": 0}
    plans = state.get("recommended_plans") or []
    available = state.get("available_crops") or []
    ranked_rows = [item for item in available if not item.get("is_maxed")]
    ranked_rows.sort(key=lambda item: (
        int(item.get("total_minutes") or 0), int(item.get("remaining_qty") or 0),
        int(item.get("grow_minutes") or 0), str(item.get("crop_code") or "")))
    return {
        "ok": True,
        "trigger": str(trigger or ""),
        "unlocked_count": len(available),
        "plans": [{
            "key": str(plan.get("key") or ""),
            "title": str(plan.get("title") or ""),
            "primary_crop_code": str(plan.get("primary_crop_code") or ""),
            "primary_crop_name": str(plan.get("primary_crop_name") or ""),
            "total_minutes": int(plan.get("total_minutes") or 0),
        } for plan in plans if isinstance(plan, dict)],
        "fast_rank": [{
            "crop_code": str(item.get("crop_code") or ""),
            "name": str(item.get("name") or ""),
            "total_minutes": int(item.get("total_minutes") or 0),
            "rounds": int(item.get("rounds") or 0),
            "remaining_qty": int(item.get("remaining_qty") or 0),
        } for item in ranked_rows[:3]],
    }


def crop_strategy_catalog() -> list[dict[str, Any]]:
    rows = db.q(
        "SELECT crop_code, name, grow_minutes, planet, unlock_method, is_unlocked,"
        " current_tier, harvested_qty, stage_tiers_json, sort_order,"
        " stock_qty, reserve_min_qty, reserve_action"
        " FROM crop_catalog ORDER BY sort_order, crop_code")
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            tiers = json.loads(row.get("stage_tiers_json") or "[]")
        except (TypeError, ValueError):
            tiers = []
        crop_row = dict(row)
        current_tier = int(row.get("current_tier") or 1)
        harvested_qty = int(row.get("harvested_qty") or 0)
        # Gate 21K：兼容修正历史已满档数据（读目录时顺带归一化并持久化）
        norm_tier, norm_grown = planting_strategy.normalize_tier_state(crop_row)
        if norm_tier != current_tier or norm_grown != harvested_qty:
            current_tier, harvested_qty = norm_tier, norm_grown
            try:
                db.ex(
                    "UPDATE crop_catalog SET current_tier = ?, harvested_qty = ?,"
                    " updated_at = ? WHERE crop_code = ?",
                    (current_tier, harvested_qty, _now(), str(row["crop_code"])),
                )
            except Exception:  # noqa: BLE001 - 修正落库失败不阻断目录读取
                pass
        out.append({
            "crop_code": str(row["crop_code"]),
            "name": str(row["name"]),
            "grow_minutes": int(row["grow_minutes"] or 0),
            "planet": str(row.get("planet") or ""),
            "unlock_method": str(row.get("unlock_method") or ""),
            "is_unlocked": bool(int(row.get("is_unlocked") or 0)),
            "current_tier": current_tier,
            "harvested_qty": harvested_qty,
            "stock_qty": int(row.get("stock_qty") or 0),
            "reserve_min_qty": int(row.get("reserve_min_qty") or 0),
            "reserve_action": planting_strategy.normalize_reserve_action(
                row.get("reserve_action")),
            "stage_tiers": tiers if isinstance(tiers, list) else [],
            "sort_order": int(row.get("sort_order") or 0),
        })
    return out


def _resolve_crop_code(crops: list[dict[str, Any]], value: Any) -> str:
    token = str(value or "").strip()
    if not token:
        return ""
    upper = token.upper()
    for crop in crops:
        if crop["crop_code"].upper() == upper or str(crop.get("name") or "") == token:
            return crop["crop_code"]
    return ""


def default_fallback_crop_code(user_id: int, crops: list[dict[str, Any]] | None = None
                              ) -> str:
    uid = _require_user(user_id)
    items = crops if crops is not None else crop_strategy_catalog()
    unlocked = [crop for crop in items if crop.get("is_unlocked")]
    try:
        rows = db.q(
            "SELECT id FROM devices WHERE user_id = ? AND revoked_at = 0"
            " ORDER BY id DESC LIMIT 1", (uid,))
        if rows:
            from .. import config_store, farm_config

            record = config_store.get(int(rows[0]["id"]), "farm", farm_config.DEFAULTS)
            name = farm_config.effective_crop_name(record.value)
            code = _resolve_crop_code(unlocked, name)
            if code:
                return code
    except Exception:  # noqa: BLE001 - 设备配置不可读时使用首个已解锁作物
        pass
    if unlocked:
        return str(unlocked[0]["crop_code"])
    if items:
        return str(items[0]["crop_code"])
    return ""


def decision_for_cycle(user_id: int, fallback_crop_code: str = "", *,
                       plots: Any = None, now: Any = None,
                       backpack_recheck: Any = None):
    """蓝图引擎接线：读取策略并返回当前整盘选种决策（含低库存保底临时接管）。"""
    uid = _require_user(user_id)
    policy = get_policy(uid)
    crops = crop_strategy_catalog()
    try:
        override = reconcile_reserve_override(uid, crops=crops, now=now,
                                              trigger="cycle",
                                              backpack_recheck=backpack_recheck)
    except Exception:  # noqa: BLE001 - 保底接管失败不阻断策略决策
        override = {"active": False}
    effective = dict(policy)
    effective["friend_harvest_probe"] = _friend_probe(uid, crops)
    fallback = str(fallback_crop_code or "").strip().upper()
    if override.get("active") and override.get("crop_code"):
        effective["mode"] = "single_crop"
        fallback = str(override.get("crop_code") or "").upper()
    if plots is None:
        from . import digital_twin

        plots = digital_twin.plot_twins(uid)
    if not fallback:
        fallback = default_fallback_crop_code(uid, crops)
    return planting_strategy.select_plot_crop_plan(
        effective, crops, plots, fallback, planting_strategy.coerce_now_dt(now))


def _available_crops(crops: list[dict[str, Any]], unlocked_plots: int) -> list[dict[str, Any]]:
    available: list[dict[str, Any]] = []
    for crop in crops:
        if not crop.get("is_unlocked"):
            continue
        gap = planting_strategy.next_tier_gap(crop, unlocked_plots)
        available.append({
            "crop_code": crop["crop_code"],
            "name": crop["name"],
            "grow_minutes": int(crop["grow_minutes"]),
            "planet": crop.get("planet") or "",
            "current_tier": gap["current_tier"],
            "harvested_qty": gap["harvested_qty"],
            "remaining_qty": gap["remaining_qty"],
            "is_maxed": gap["is_maxed"],
            "exp": gap["exp"],
            "exp_reward": gap["exp_reward"],
            "rounds": gap["rounds"],
            "total_minutes": gap["total_minutes"],
            "tier_need_qty": gap["tier_need_qty"],
            "tier_count": gap["tier_count"],
            "stock_qty": int(crop.get("stock_qty") or 0),
            "reserve_min_qty": int(crop.get("reserve_min_qty") or 0),
            "reserve_action": planting_strategy.normalize_reserve_action(
                crop.get("reserve_action")),
            "reserve_action_label": planting_strategy.RESERVE_ACTION_LABELS.get(
                planting_strategy.normalize_reserve_action(crop.get("reserve_action")), ""),
        })
    return available


def policy_state(user_id: int, *, now: Any = None,
                 policy_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回策略配置 + 已解锁作物缺口 + 当前实时分配预览（GET/PUT/POST preview 共用）。"""
    uid = _require_user(user_id)
    stored = get_policy(uid)
    policy = dict(stored)
    crops = crop_strategy_catalog()
    override: dict[str, Any] = {}
    if policy_override is None:
        try:
            override = reconcile_reserve_override(uid, crops=crops, now=now, trigger="policy_state")
        except Exception:  # noqa: BLE001 - 保底状态同步失败不阻断策略展示
            override = {"active": False}
    else:
        override = _parse_reserve_override(stored.get("reserve_override"))
    if policy_override:
        policy.update(policy_override)
        policy["mode_label"] = MODE_LABELS.get(policy.get("mode"), policy.get("mode"))
    from . import digital_twin

    plots = digital_twin.plot_twins(uid)
    unlocked_nos = [plot.plot_no for plot in plots if plot.is_unlocked]
    unlocked_count = max(1, len(unlocked_nos))
    fallback = default_fallback_crop_code(uid, crops)
    effective_policy = dict(policy)
    effective_policy["friend_harvest_probe"] = _friend_probe(uid, crops)
    if override.get("active") and override.get("crop_code") and not policy_override:
        effective_policy["mode"] = "single_crop"
        fallback = str(override.get("crop_code") or "").upper()
    now_dt = planting_strategy.coerce_now_dt(now)
    decision = planting_strategy.select_plot_crop_plan(
        effective_policy, crops, plots, fallback, now_dt)
    available = _available_crops(crops, unlocked_count)
    profile = None
    try:
        from . import game_profile

        profile = game_profile.get_profile(uid)
    except Exception:  # noqa: BLE001 - 个人资料不可读时不影响策略推荐
        profile = None
    plan_input = dict(policy)
    plan_input["fallback_crop_code"] = fallback
    recommended = planting_strategy.generate_recommended_plans(
        crops, plots, profile, plan_input, now_dt)
    crop_names = {crop["crop_code"]: crop["name"] for crop in crops}
    crop_by_code = {crop["crop_code"]: crop for crop in crops}
    plan = decision.plot_crop_plan
    preview_plots: list[dict[str, Any]] = []
    for plot in plots:
        code = plan.get(plot.plot_no)
        planned_flag = code is not None
        if code is None:
            if plot.is_unlocked:
                code = (plot.crop_code
                        if plot.state in ("growing", "mature") and plot.crop_code
                        else fallback)
            else:
                code = ""
        preview_plots.append({
            "plot_no": plot.plot_no,
            "row_idx": plot.row,
            "col_idx": plot.col,
            "is_unlocked": bool(plot.is_unlocked),
            "state": plot.state,
            "crop_code": plot.crop_code,
            "planned_crop_code": code or "",
            "planned_crop_name": crop_names.get(code or "", ""),
            "planned": planned_flag,
        })
    decision_by_code = {entry["crop_code"]: entry for entry in decision.ranked_crops}
    ranked = []
    for entry in decision.ranked_crops[:3]:
        ranked.append(dict(entry))
    for item in ranked:
        current = decision_by_code.get(item["crop_code"]) or {}
        item["allocated_qty"] = int(current.get("allocated_qty", item.get("allocated_qty", 0)))
    effective_mode = "single_crop" if (override.get("active") and not policy_override) else (
        policy.get("mode") or "single_crop")
    preview = {
        "mode": effective_mode,
        "mode_label": ("保底补种" if (override.get("active") and not policy_override)
                       else (policy.get("mode_label") or MODE_LABELS.get(policy.get("mode"), ""))),
        "active_phase": decision.active_phase,
        "summary_text": decision.summary_text,
        "is_daytime": decision.is_daytime,
        "fallback_crop_code": fallback,
        "fallback_crop_name": crop_names.get(fallback, ""),
        "plot_crop_plan": {str(number): plan[number] for number in sorted(plan)},
        "plots": preview_plots,
        "ranked_crops": ranked,
        "ranked_total": len(decision.ranked_crops),
        "empty_plot_nos": list(decision.empty_plot_nos),
        "in_flight": decision.in_flight,
        "allocated_counts": decision.allocated_counts,
        "now_hhmm": now_dt.strftime("%H:%M"),
        "now_local": now_dt.strftime("%Y-%m-%d %H:%M"),
    }
    active_strategy = _active_strategy_view(
        dict(policy, fallback_crop_code=(override.get("crop_code")
                                         if override.get("active") and not policy_override
                                         else policy.get("fallback_crop_code") or fallback)),
        crops, override if not policy_override else {}, recommended)
    override_view = _reserve_override_view(override if not policy_override else {})
    try:
        fancy_plan = dict(policy.get("custom_plan") or {})
        fancy_fallback = str(preview.get("fallback_crop_code") or fallback or "")
        fancy_estimate = planting_strategy.estimate_fancy_completion(
            fancy_plan, crops, fallback_crop_code=fancy_fallback)
    except Exception:  # noqa: BLE001 - 预估失败不影响策略展示
        fancy_estimate = {"total_minutes": 0, "label": "0 分钟", "parallel_plots": 0,
                          "assigned_cells": 0, "by_crop": {}, "dominant_crop_code": ""}
    stock_calibrated_at = 0
    stock_dirty = False
    try:
        from . import backpack_inventory

        stock_calibrated_at = int(backpack_inventory.last_calibrated_at(uid))
        stock_dirty = bool(digital_twin.stock_dirty_state(uid).get("dirty"))
    except Exception:  # noqa: BLE001 - 库存校准状态读取失败不影响策略展示
        stock_calibrated_at = 0
        stock_dirty = False
    return {
        "policy": policy,
        "effective_mode": effective_mode,
        "stock_calibrated_at": stock_calibrated_at,
        "stock_dirty": stock_dirty,
        "reserve_override": override_view,
        "active_strategy": active_strategy,
        "fancy_estimate": fancy_estimate,
        "available_crops": available,
        "locked_crops": [{
            "crop_code": crop["crop_code"],
            "name": crop["name"],
            "grow_minutes": int(crop["grow_minutes"]),
            "planet": crop.get("planet") or "",
            "unlock_method": crop.get("unlock_method") or "",
            "sort_order": int(crop.get("sort_order") or 0),
        } for crop in crops if not crop.get("is_unlocked")],
        "recommended_plans": [asdict(plan) for plan in recommended],
        "preview": preview,
        "plots": preview_plots,
        "crops_by_code": {
            code: {"name": crop["name"], "grow_minutes": crop["grow_minutes"],
                   "planet": crop.get("planet") or "", "is_unlocked": crop["is_unlocked"]}
            for code, crop in crop_by_code.items()
        },
        "low_stock_action": policy.get("low_stock_action") or "plant_first",
        "low_stock_label": LOW_STOCK_LABELS.get(
            policy.get("low_stock_action") or "plant_first", ""),
        "low_stock_targets": planting_strategy.low_stock_targets(crops),
        "friend_harvest_targets": [
            dict(item) for item in getattr(decision, "friend_harvest_targets", ())
        ],
        "reserve_actions": [
            {"value": value, "label": RESERVE_ACTION_LABELS[value]}
            for value in RESERVE_ACTIONS
        ],
        "low_stock_actions": [
            {"value": value, "label": LOW_STOCK_LABELS[value]}
            for value in LOW_STOCK_ACTIONS
        ],
        "modes": [{"value": mode, "label": MODE_LABELS[mode]} for mode in PLANTING_MODES],
        "day_min_choices": list(DAY_MIN_MINUTES_CHOICES),
        "timezone": "Asia/Shanghai",
        "server_now": int(time.time()),
    }


def preview_policy_state(user_id: int, fields: dict[str, Any] | None = None, *,
                         now: Any = None) -> dict[str, Any]:
    """仅计算预览，不持久化（供 Web 切换模式/调整参数时的实时预览）。"""
    uid = _require_user(user_id)
    current = get_policy(uid)
    merged = _merge_policy(current, fields or {})
    return policy_state(uid, now=now, policy_override=merged)


# ================================================================ Gate 21L：花式种植自定义预置方案
FANCY_PRESET_NAME_MAX = 24


def _fancy_preset_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row.get("id") or 0),
        "name": str(row.get("name") or ""),
        "custom_plan": _safe_plan(row.get("plan_json")),
        "created_at": int(row.get("created_at") or 0),
        "updated_at": int(row.get("updated_at") or 0),
    }


def list_fancy_presets(user_id: int) -> list[dict[str, Any]]:
    uid = _require_user(user_id)
    rows = db.q(
        "SELECT id, name, plan_json, created_at, updated_at FROM user_fancy_presets"
        " WHERE user_id = ? ORDER BY updated_at DESC, id DESC", (uid,))
    return [_fancy_preset_row(row) for row in rows]


def save_fancy_preset(user_id: int, name: Any, plan: Any) -> dict[str, Any]:
    uid = _require_user(user_id)
    label = str(name or "").strip()
    if not label:
        raise ValueError("预置方案名称不能为空")
    if len(label) > FANCY_PRESET_NAME_MAX:
        raise ValueError(f"预置方案名称不能超过 {FANCY_PRESET_NAME_MAX} 个字")
    normalized = _normalize_custom_plan(plan)
    if not normalized:
        raise ValueError("当前画板为空，请先排布至少一格花种再保存")
    stamp = _now()
    row = db.q1("SELECT id FROM user_fancy_presets WHERE user_id = ? AND name = ?",
                (uid, label))
    if row is None:
        new_id = db.ex(
            "INSERT INTO user_fancy_presets(user_id, name, plan_json, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (uid, label, json.dumps(normalized, ensure_ascii=False), stamp, stamp))
    else:
        new_id = int(row["id"])
        db.ex(
            "UPDATE user_fancy_presets SET plan_json = ?, updated_at = ?"
            " WHERE id = ? AND user_id = ?",
            (json.dumps(normalized, ensure_ascii=False), stamp, new_id, uid))
    saved = db.q1(
        "SELECT id, name, plan_json, created_at, updated_at FROM user_fancy_presets"
        " WHERE id = ? AND user_id = ?", (new_id, uid)) or {}
    return _fancy_preset_row(saved)


def delete_fancy_preset(user_id: int, preset_id: Any) -> dict[str, Any]:
    uid = _require_user(user_id)
    if isinstance(preset_id, bool):
        raise ValueError("预置方案 ID 必须是正整数")
    try:
        pid = int(preset_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("预置方案 ID 必须是正整数") from exc
    if pid <= 0:
        raise ValueError("预置方案 ID 必须是正整数")
    row = db.q1("SELECT id, name FROM user_fancy_presets WHERE id = ? AND user_id = ?",
                (pid, uid))
    if row is None:
        raise LookupError("预置方案不存在")
    db.ex("DELETE FROM user_fancy_presets WHERE id = ? AND user_id = ?", (pid, uid))
    return {"id": pid, "name": str(row.get("name") or ""), "deleted": True}


def estimate_fancy_plan(user_id: int, plan: Any, *,
                        fallback_crop_code: str = "") -> dict[str, Any]:
    uid = _require_user(user_id)
    crops = crop_strategy_catalog()
    fallback = str(fallback_crop_code or "").strip().upper()
    if not fallback:
        fallback = default_fallback_crop_code(uid, crops)
    return planting_strategy.estimate_fancy_completion(
        plan, crops, fallback_crop_code=fallback)
