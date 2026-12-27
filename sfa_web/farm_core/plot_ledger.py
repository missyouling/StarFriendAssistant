"""Gate 18C：异构地块台账（plot_ledger）+ 单帧视觉分群 + 齐步收敛调度规划器。

职责（纯本地，零网络 / 零额外截图）：
  · `PlotLedger`：每格独立状态台账与批次记录，原子写盘（损坏自动重建），
    与 `grid_anchor.json` 解耦（网格 16→20 扩增时新增格登记为 unknown，不动已有时间线）；
  · `classify_visual_feature` / `group_features`：单帧视觉分群（0 额外截图发现异构）；
  · `plan_cycle`：同构快路径（1 代表格）/ 异构每群 1 代表格 / 成熟子集收获 /
    精确空地补种 / 齐步收敛（Batch Convergence）；
  · `PlotLedger.next_maturity_deadline`：所有 growing/seedling 批次的 min(maturity_at) 最小堆语义。

模式（由 sample_registry.get_policy() 控制）：
  · off    — 关闭台账；
  · shadow — 影子观察（默认）：只计算分群、维护台账并打印 `[台账影子]` 对账日志，不改变执行动作；
  · active — 全面接管：由农场调度器按 `plan_cycle` 结果执行分批收获 / 精确补种 / 齐步收敛。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

STATES = ("empty", "seedling", "growing", "mature", "unknown")
ACTIVE_BATCH_STATES = ("growing", "seedling")
CONVERGENCE_DEFAULT_MINUTES = 15
CONVERGENCE_MAX_MINUTES = 120
DEFAULT_NEW_CELL_STATE = "unknown"
IDENTITY_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")

# 单帧视觉特征阈值（只用于分群，不改变任何既有模板/OCR 阈值）
EMPTY_PLANT_MAX = 0.05        # 前景占比 ≤5% 视为空土
MATURE_FLOWER_MIN = 0.55      # 花朵/成熟特征占比 ≥55% 视为成熟
SEEDLING_PLANT_MAX = 0.28     # 小苗前景占比上限（再大归入 growing）
# Gate 18C-Hotfix：绝对视觉证据 —— 高亮高饱和花冠 / 深红幼苗 / 强纹理边缘
# 绝不以「全盘相对离群或中位数」判空地（16/20 块同为成熟金花时多数派会被当成空地基准）
BRIGHT_CROWN_MIN = 0.05       # 高亮高饱和花冠（金黄/亮橙/粉/蓝）像素占比 ≥5% → 有作物
STRONG_EDGE_MIN = 0.22        # 强边缘纹理（花冠/叶片）占比 ≥22% → 有作物
# Gate 20B-Hotfix / 20C：高亮低饱和白花冠（白色初心蕊等白/浅色成熟大花）判据 ——
# white_crown_ratio（V≥195 & S≤80 像素占比）+ crown_area_ratio（冠幅）达标且边缘纹理
# 明显（白花苞为实心圆、边缘密度 <0.05，不误判成熟）。20C 放宽冠幅/边缘下限，
# 保证真机 20 株盛开白花在纯本地（VLM 关闭）模式下稳定识别为 mature。
WHITE_CROWN_MATURE_MIN = 0.12
WHITE_CROWN_EDGE_MIN = 0.06
# Gate 20K-Hotfix2：真实雪景满花图粉花花冠（上移冠幅窗口）判据
PINK_CROWN_MATURE_MIN = 0.30
# Gate 20B-Hotfix：同一时间窗口（±120 秒）的读数复用既有 batch_id，遏制批次数膨胀。
BATCH_MERGE_WINDOW_SECONDS = 120


def ledger_dir(data_dir: Any, user_id: Any) -> Path:
    base = Path(data_dir) / "users" / str(int(user_id or 0))
    return base


def safe_identity(identity: Any) -> str:
    text = str(identity or "default").strip() or "default"
    text = IDENTITY_SAFE_RE.sub("_", text)
    return text[:96] or "default"


def ledger_path(data_dir: Any, user_id: Any, identity: Any) -> Path:
    return ledger_dir(data_dir, user_id) / f"plot_ledger_{safe_identity(identity)}.json"


def _cell_key(cell: Any) -> str:
    if isinstance(cell, str):
        return cell.strip()
    if isinstance(cell, (tuple, list)) and len(cell) >= 2:
        return f"{int(cell[0])},{int(cell[1])}"
    return str(cell)


def _cell_sort(key: str) -> tuple[int, int, str]:
    try:
        r, c = key.split(",", 1)
        return int(r), int(c), key
    except (TypeError, ValueError):
        return 10**6, 10**6, key


def _slot(state: str = DEFAULT_NEW_CELL_STATE, *, crop: str = "", planted_at: int = 0,
          maturity_at: int = 0, batch_id: str = "", source: str = "visual") -> dict[str, Any]:
    return {
        "state": state if state in STATES else "unknown",
        "crop": str(crop or ""),
        "planted_at": int(planted_at or 0),
        "maturity_at": int(maturity_at or 0),
        "batch_id": str(batch_id or ""),
        "last_verified_at": 0,
        "source": str(source or "visual"),
    }


def make_batch_id(crop: str, maturity_at: int, planted_at: int = 0) -> str:
    return f"{crop or 'crop'}-{int(maturity_at)}-{int(planted_at or 0)}"


class PlotLedger:
    """每格独立状态台账（JSON 原子落盘，损坏自动重建）。"""

    def __init__(self, path: Any, grid_fingerprint: str = "", *, now: int | None = None):
        self.path = Path(path)
        self.grid_fingerprint = str(grid_fingerprint or "")
        self.slots: dict[str, dict[str, Any]] = {}
        self.batches: list[dict[str, Any]] = []
        self.updated_at = int(now if now is not None else time.time())
        self.load()

    # ---------------------------------------------------------------- 持久化
    def load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        slots = data.get("slots")
        batches = data.get("batches")
        if not isinstance(slots, dict) or not isinstance(batches, list):
            # 结构损坏 → 自动重建
            self.slots, self.batches = {}, []
            return
        clean_slots: dict[str, dict[str, Any]] = {}
        for key, value in slots.items():
            if not isinstance(value, dict):
                continue
            state = str(value.get("state") or "unknown")
            clean_slots[str(key)] = {
                "state": state if state in STATES else "unknown",
                "crop": str(value.get("crop") or ""),
                "planted_at": int(value.get("planted_at") or 0),
                "maturity_at": int(value.get("maturity_at") or 0),
                "batch_id": str(value.get("batch_id") or ""),
                "last_verified_at": int(value.get("last_verified_at") or 0),
                "source": str(value.get("source") or "visual"),
            }
        clean_batches: list[dict[str, Any]] = []
        for item in batches:
            if not isinstance(item, dict) or not item.get("batch_id"):
                continue
            cells = [_cell_key(cell) for cell in (item.get("cells") or [])]
            clean_batches.append({
                "batch_id": str(item["batch_id"]),
                "crop": str(item.get("crop") or ""),
                "cells": cells,
                "planted_at": int(item.get("planted_at") or 0),
                "maturity_at": int(item.get("maturity_at") or 0),
                "state": str(item.get("state") or "growing"),
            })
        self.slots = clean_slots
        self.batches = clean_batches
        self.grid_fingerprint = str(data.get("grid_fingerprint") or self.grid_fingerprint)
        self.updated_at = int(data.get("updated_at") or self.updated_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "slots": self.slots,
            "batches": self.batches,
            "grid_fingerprint": self.grid_fingerprint,
            "updated_at": int(self.updated_at),
        }

    def save(self) -> bool:
        """原子写盘（同目录临时文件 + os.replace）；失败只返回 False，不抛给主循环。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=1)
            fd, temp_name = tempfile.mkstemp(prefix=".plot_ledger.", suffix=".tmp",
                                             dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, self.path)
            finally:
                if os.path.exists(temp_name):
                    try:
                        os.unlink(temp_name)
                    except OSError:
                        pass
            self.updated_at = int(time.time())
            return True
        except OSError:
            return False

    # ---------------------------------------------------------------- 网格扩增
    def ensure_grid(self, cells: Iterable[Any], *, fingerprint: str = "",
                    states: dict[str, str] | None = None, now: int | None = None) -> list[str]:
        """登记当前网格；扩增（16→20）时新增格记为 unknown/empty，绝不动已有格子的时间线。"""
        stamp = int(now if now is not None else time.time())
        lookups = {(_cell_key(key)): state for key, state in (states or {}).items()}
        added: list[str] = []
        for cell in cells:
            key = _cell_key(cell)
            if not key:
                continue
            if key in self.slots:
                continue
            state = str(lookups.get(key) or DEFAULT_NEW_CELL_STATE)
            if state not in STATES:
                state = DEFAULT_NEW_CELL_STATE
            self.slots[key] = _slot(state, source="visual")
            added.append(key)
        if fingerprint:
            self.grid_fingerprint = str(fingerprint)
        if added:
            self.updated_at = stamp
        return added

    def prune_to_grid(self, cells: Iterable[Any]) -> list[str]:
        """Gate 18C-Hotfix：清理不在当前网格内的幽灵槽位/批次格（锚点收缩后同步收敛）。"""
        keep = {_cell_key(cell) for cell in cells if _cell_key(cell)}
        if not keep:
            return []
        removed = sorted((key for key in self.slots if key not in keep), key=_cell_sort)
        for key in removed:
            self.slots.pop(key, None)
        for batch in self.batches:
            cells_now = [cell for cell in (batch.get("cells") or []) if cell in keep]
            if len(cells_now) != len(batch.get("cells") or []):
                batch["cells"] = cells_now
                if not cells_now:
                    batch["state"] = "empty"
        return removed

    # ---------------------------------------------------------------- 槽位 / 批次
    def set_slot(self, cell: Any, state: str, *, crop: str = "", planted_at: int = 0,
                 maturity_at: int = 0, batch_id: str = "", source: str = "visual",
                 now: int | None = None) -> dict[str, Any]:
        key = _cell_key(cell)
        stamp = int(now if now is not None else time.time())
        slot = self.slots.get(key) or _slot(source=source)
        slot["state"] = state if state in STATES else "unknown"
        slot["crop"] = str(crop or slot.get("crop") or "") if slot["state"] != "empty" else ""
        slot["planted_at"] = int(planted_at or 0) if slot["state"] != "empty" else 0
        slot["maturity_at"] = int(maturity_at or 0) if slot["state"] != "empty" else 0
        slot["batch_id"] = str(batch_id or "") if slot["state"] != "empty" else ""
        slot["source"] = str(source or "visual")
        if slot["state"] != "empty":
            slot["last_verified_at"] = stamp
        self.slots[key] = slot
        self.updated_at = stamp
        return slot

    def upsert_batch(self, batch_id: str, *, crop: str, cells: Iterable[Any],
                     planted_at: int = 0, maturity_at: int = 0, state: str = "growing",
                     now: int | None = None) -> dict[str, Any]:
        keys = sorted({_cell_key(cell) for cell in cells if _cell_key(cell)}, key=_cell_sort)
        record = {
            "batch_id": str(batch_id),
            "crop": str(crop or ""),
            "cells": keys,
            "planted_at": int(planted_at or 0),
            "maturity_at": int(maturity_at or 0),
            "state": str(state or "growing"),
        }
        for index, existing in enumerate(self.batches):
            if str(existing.get("batch_id")) == record["batch_id"]:
                self.batches[index] = record
                break
        else:
            self.batches.append(record)
        self.updated_at = int(now if now is not None else time.time())
        return record

    def batch_for_cell(self, cell: Any) -> dict[str, Any] | None:
        key = _cell_key(cell)
        for batch in self.batches:
            if key in (batch.get("cells") or []):
                return batch
        return None

    def active_batches(self) -> list[dict[str, Any]]:
        """所有 growing / seedling 批次（按成熟时间升序）。"""
        items = [batch for batch in self.batches
                 if str(batch.get("state") or "growing") in ACTIVE_BATCH_STATES]
        items.sort(key=lambda item: (int(item.get("maturity_at") or 0), str(item.get("batch_id") or "")))
        return items

    def next_maturity_deadline(self, now: int | None = None) -> int | None:
        """最小堆语义：只采纳 maturity_at > now 的未来时间戳（僵尸过期值一律忽略）。"""
        stamp = int(now if now is not None else time.time())
        deadlines = [int(batch.get("maturity_at") or 0) for batch in self.batches
                     if str(batch.get("state") or "growing") in ACTIVE_BATCH_STATES
                     and int(batch.get("maturity_at") or 0) > stamp]
        if not deadlines:
            return None
        return min(deadlines)

    def prune_expired_timestamps(self, now: int | None = None) -> dict[str, list[str]]:
        """Gate 20B-Hotfix：清理僵尸过期时间戳（maturity_at <= now 一律清空），并回收空批次。

        槽位 maturity_at 清为 None、批次 maturity_at 清为 0，绝不允许 -20355s 类过期值
        继续参与调度或覆盖本轮实测倒计时；被清空的空批次一并移除，遏制批次数膨胀。
        """
        stamp = int(now if now is not None else time.time())
        cleared_slots: list[str] = []
        cleared_batches: list[str] = []
        for key, slot in self.slots.items():
            if not isinstance(slot, dict):
                continue
            raw = slot.get("maturity_at")
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0 and value <= stamp:
                slot["maturity_at"] = None
                cleared_slots.append(key)
        keep: list[dict[str, Any]] = []
        for batch in self.batches:
            raw = batch.get("maturity_at")
            try:
                value = float(raw or 0)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0 and value <= stamp:
                cleared_batches.append(str(batch.get("batch_id") or ""))
                if str(batch.get("state") or "growing") in ACTIVE_BATCH_STATES:
                    # 过期活跃批次直接剔除（格子槽位保留，下一轮重新读秒），避免僵尸批次占位
                    continue
                batch["maturity_at"] = 0
            keep.append(batch)
        self.batches = keep
        if cleared_slots or cleared_batches:
            self.updated_at = stamp
        self.cleanup_batches()
        return {"slots": sorted(cleared_slots, key=_cell_sort), "batches": cleared_batches}

    def cleanup_batches(self) -> list[str]:
        """Gate 20B-Hotfix：移除无格子的空批次（状态统一为 empty 的僵尸批次），遏制批次数膨胀。"""
        removed: list[str] = []
        keep: list[dict[str, Any]] = []
        for batch in self.batches:
            cells = [key for key in (batch.get("cells") or []) if key]
            if not cells:
                removed.append(str(batch.get("batch_id") or ""))
                continue
            batch["cells"] = cells
            keep.append(batch)
        self.batches = keep
        return removed

    def _detach_cells(self, keys: Iterable[Any], keep_batch_id: str) -> None:
        """把已被新批次接管的格子从其它批次的 cells 中摘除，避免同一格属于多批。"""
        moved = {_cell_key(key) for key in keys if _cell_key(key)}
        if not moved:
            return
        for batch in self.batches:
            if str(batch.get("batch_id") or "") == str(keep_batch_id or ""):
                continue
            cells = list(batch.get("cells") or [])
            remaining = [key for key in cells if key not in moved]
            if remaining != cells:
                batch["cells"] = remaining
                if not remaining:
                    batch["state"] = "empty"

    def _nearby_batch(self, crop: str, maturity_at: int, *,
                      states: Iterable[str] = ACTIVE_BATCH_STATES,
                      window: int = BATCH_MERGE_WINDOW_SECONDS) -> dict[str, Any] | None:
        """Gate 20B-Hotfix：查找同一时间窗口（±window 秒）内的既有批次（复用 batch_id）。"""
        wanted = set(states)
        target = int(maturity_at)
        for batch in self.batches:
            if str(batch.get("state") or "growing") not in wanted:
                continue
            batch_crop = str(batch.get("crop") or "")
            if crop and batch_crop and batch_crop != crop:
                continue
            try:
                other = int(batch.get("maturity_at") or 0)
            except (TypeError, ValueError):
                continue
            if other > 0 and abs(other - target) <= int(window):
                return batch
        return None

    def mature_cells(self) -> list[str]:
        return sorted((key for key, slot in self.slots.items() if slot.get("state") == "mature"),
                      key=_cell_sort)

    def empty_cells(self) -> list[str]:
        return sorted((key for key, slot in self.slots.items() if slot.get("state") == "empty"),
                      key=_cell_sort)

    def growing_cells(self) -> list[str]:
        return sorted((key for key, slot in self.slots.items()
                       if slot.get("state") in ("growing", "seedling")), key=_cell_sort)

    # ---------------------------------------------------------------- 状态推进
    def mark_harvested(self, cells: Iterable[Any], *, now: int | None = None) -> list[str]:
        stamp = int(now if now is not None else time.time())
        done: list[str] = []
        for cell in cells:
            key = _cell_key(cell)
            if key not in self.slots:
                continue
            self.slots[key] = _slot("empty", source="batch_action")
            done.append(key)
        for batch in self.batches:
            remaining = [cell for cell in (batch.get("cells") or []) if cell not in done]
            if remaining != (batch.get("cells") or []):
                batch["cells"] = remaining
                if not remaining:
                    batch["state"] = "empty"
        self.updated_at = stamp
        return done

    def mark_replanted(self, cells: Iterable[Any], *, crop: str, total_minutes: float,
                       now: int | None = None, batch_id: str = "") -> dict[str, Any] | None:
        stamp = int(now if now is not None else time.time())
        keys = sorted({_cell_key(cell) for cell in cells if _cell_key(cell)}, key=_cell_sort)
        if not keys:
            return None
        maturity_at = stamp + max(60, int(round(float(total_minutes or 0) * 60)))
        batch_id = str(batch_id or make_batch_id(crop, maturity_at, stamp))
        for key in keys:
            self.set_slot(key, "growing", crop=crop, planted_at=stamp,
                          maturity_at=maturity_at, batch_id=batch_id, source="batch_action",
                          now=stamp)
        return self.upsert_batch(batch_id, crop=crop, cells=keys, planted_at=stamp,
                                 maturity_at=maturity_at, state="growing", now=stamp)

    def observe_probe(self, cell: Any, *, state: str, remaining_seconds: float | None = None,
                      crop: str = "", total_minutes: float = 0, now: int | None = None,
                      group_cells: Iterable[Any] | None = None) -> dict[str, Any] | None:
        """代表格抽查回执：把状态/成熟时间推进到该群全部格子（或仅该格）。"""
        stamp = int(now if now is not None else time.time())
        keys = sorted({_cell_key(item) for item in (group_cells if group_cells is not None else [cell])},
                      key=_cell_sort)
        if not keys:
            keys = [_cell_key(cell)]
        crop = str(crop or "")
        if state == "empty":
            for key in keys:
                self.set_slot(key, "empty", source="probe", now=stamp)
            for batch in self.batches:
                remaining = [k for k in (batch.get("cells") or []) if k not in keys]
                if remaining != (batch.get("cells") or []):
                    batch["cells"] = remaining
                    if not remaining:
                        batch["state"] = "empty"
            self.updated_at = stamp
            return None
        if state == "mature":
            maturity_at = stamp
            # Gate 20B-Hotfix：±120 秒窗口内复用既有 mature 批次，避免每次读秒产生新批次
            nearby = self._nearby_batch(crop, maturity_at, states=("mature",))
            if nearby is not None and nearby.get("batch_id"):
                batch_id = str(nearby.get("batch_id"))
                merged = sorted(set(nearby.get("cells") or []) | set(keys), key=_cell_sort)
            else:
                batch_id = make_batch_id(crop, maturity_at, stamp)
                merged = keys
            self._detach_cells(keys, batch_id)
            for key in keys:
                self.set_slot(key, "mature", crop=crop, planted_at=0, maturity_at=maturity_at,
                              batch_id=batch_id, source="probe", now=stamp)
            record = self.upsert_batch(batch_id, crop=crop, cells=merged, planted_at=0,
                                       maturity_at=maturity_at, state="mature", now=stamp)
            self.cleanup_batches()
            return record
        # growing / seedling
        remaining = None if remaining_seconds is None else max(0.0, float(remaining_seconds))
        if remaining is None:
            for key in keys:
                current = self.slots.get(key) or {}
                self.set_slot(key, state, crop=crop or current.get("crop") or "",
                              planted_at=int(current.get("planted_at") or 0),
                              maturity_at=int(current.get("maturity_at") or 0),
                              batch_id=str(current.get("batch_id") or ""), source="probe",
                              now=stamp)
            return None
        maturity_at = stamp + int(round(remaining))
        planted_at = maturity_at - max(60, int(round(float(total_minutes or 0) * 60)))
        # Gate 20B-Hotfix：同一时间窗口（±120 秒）的读数复用既有 batch_id，遏制批次数膨胀
        nearby = self._nearby_batch(crop, maturity_at)
        if nearby is not None and nearby.get("batch_id"):
            batch_id = str(nearby.get("batch_id"))
            merged = sorted(set(nearby.get("cells") or []) | set(keys), key=_cell_sort)
        else:
            batch_id = make_batch_id(crop, maturity_at, planted_at)
            merged = keys
        self._detach_cells(keys, batch_id)
        for key in keys:
            self.set_slot(key, state, crop=crop, planted_at=planted_at, maturity_at=maturity_at,
                          batch_id=batch_id, source="probe", now=stamp)
        record = self.upsert_batch(batch_id, crop=crop, cells=merged, planted_at=planted_at,
                                   maturity_at=maturity_at, state=state, now=stamp)
        self.cleanup_batches()
        return record


# ================================================================ 单帧视觉分群
def classify_visual_feature(feature: dict[str, Any] | None) -> str:
    """把轻量视觉特征归为 empty/seedling/growing/mature（显式 state 优先，便于离线仿真）。"""
    data = feature if isinstance(feature, dict) else {}
    explicit = str(data.get("state") or "").strip().lower()
    if explicit in STATES:
        return explicit
    if data.get("empty") is True:
        return "empty"
    try:
        plant = float(data.get("plant_fraction", 0.0) or 0.0)
        flower = float(data.get("flower_fraction", data.get("flower", 0.0)) or 0.0)
        bright = float(data.get("bright_fraction", 0.0) or 0.0)
        red = float(data.get("red_fraction", 0.0) or 0.0)
        edge = float(data.get("edge_density", 0.0) or 0.0)
        white_crown = float(data.get("white_crown_ratio", 0.0) or 0.0)
        pink_crown = float(data.get("pink_crown_ratio", 0.0) or 0.0)
        crown = float(data.get("crown_area_ratio", 0.0) or 0.0)
    except (TypeError, ValueError):
        return "unknown"
    # Gate 18C-Hotfix：绝对视觉证据优先 —— 成熟金花/亮橙花冠（高亮+高饱和）、深红幼苗、
    # 强边缘纹理一律判为「有作物」，绝不判成空地（避免 16/20 块成熟金花被多数派当空土）。
    if flower >= MATURE_FLOWER_MIN or bright >= MATURE_FLOWER_MIN:
        return "mature"
    # Gate 20B-Hotfix：高亮低饱和白花冠（白色/浅色成熟大花）→ mature 候选；
    # 需同时满足白花冠占比、冠幅与边缘纹理（白花苞边缘弱，不会误判成熟）。
    if (white_crown >= WHITE_CROWN_MATURE_MIN
            and crown >= WHITE_CROWN_MATURE_MIN
            and edge >= WHITE_CROWN_EDGE_MIN):
        return "mature"
    if pink_crown >= PINK_CROWN_MATURE_MIN:
        return "mature"
    if plant <= EMPTY_PLANT_MAX:
        if bright >= BRIGHT_CROWN_MIN or red >= EMPTY_PLANT_MAX or edge >= STRONG_EDGE_MIN:
            return "growing"
        return "empty"
    if flower >= MATURE_FLOWER_MIN:
        return "mature"
    if plant < SEEDLING_PLANT_MAX:
        return "seedling"
    return "growing"


# Gate 18C-Hotfix2：亮花冠聚类容差 —— 同一批成熟金花因花冠占比在阈值附近抖动被拆成
# 4 格 + 12 格时，把「花冠占比中位数 ≥ 该容差」的 growing/seedling 群合并进 mature 群。
MATURE_FLOWER_MERGE_MIN = 0.30


def _group_flower_median(keys: list[str], source: dict[Any, Any]) -> float:
    values: list[float] = []
    for key in keys:
        feature = source.get(key)
        if not isinstance(feature, dict):
            continue
        try:
            value = float(feature.get("flower_fraction", feature.get("bright_fraction", 0.0)) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        values.append(value)
    if not values:
        return 0.0
    values.sort()
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2.0


def group_features(cells: Iterable[Any], features: dict[Any, dict[str, Any]] | None = None,
                   *, default_state: str = "unknown") -> list[dict[str, Any]]:
    """按视觉状态分群：返回 [{state, cells, count}]。

    Gate 18C-Hotfix2 排序：**高亮花冠群（mature）优先 → 群内格子数降序 → 固定状态序**，
    确保 12 块成熟金花这类主力群永远排在最前面被代表格抽查，不再被小群挤掉。
    同时合并「外观一致的高亮花冠」：花冠占比中位数达容差的 growing/seedling 群并入 mature。
    """
    order = {"mature": 0, "growing": 1, "seedling": 2, "empty": 3, "unknown": 4}
    buckets: dict[str, list[str]] = {}
    source = features or {}
    for cell in cells:
        key = _cell_key(cell)
        if not key:
            continue
        feature = source.get(key, source.get(cell))
        if feature is None:
            state = default_state if default_state in STATES else "unknown"
        elif isinstance(feature, dict):
            state = classify_visual_feature(feature)
        else:
            state = str(feature) if str(feature) in STATES else "unknown"
        buckets.setdefault(state, []).append(key)
    # 合并同批成熟花冠：花冠占比明显偏高的 growing/seedling 群并回 mature（减少无谓分批）
    if "mature" in buckets:
        for state in ("growing", "seedling"):
            keys = buckets.get(state)
            if keys and _group_flower_median(sorted(set(keys), key=_cell_sort), source) >= MATURE_FLOWER_MERGE_MIN:
                buckets["mature"].extend(keys)
                buckets.pop(state, None)
    out: list[dict[str, Any]] = []
    ranked = sorted(buckets, key=lambda item: (
        0 if item == "mature" else 1, -len(set(buckets[item])), order.get(item, 9), item))
    for state in ranked:
        keys = sorted(set(buckets[state]), key=_cell_sort)
        out.append({"state": state, "cells": keys, "count": len(keys)})
    return out


def _normalize_groups(groups: Iterable[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in groups or []:
        if isinstance(item, dict):
            state = str(item.get("state") or "unknown")
            cells = sorted({_cell_key(cell) for cell in (item.get("cells") or [])}, key=_cell_sort)
            if cells:
                out.append({"state": state, "cells": cells, "count": len(cells)})
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            state, cells = str(item[0]), item[1]
            keys = sorted({_cell_key(cell) for cell in (cells or [])}, key=_cell_sort)
            if keys:
                out.append({"state": state, "cells": keys, "count": len(keys)})
    return out


# ================================================================ 齐步收敛与调度规划
def convergence_window_seconds(minutes: Any) -> int:
    try:
        value = int(round(float(minutes)))
    except (TypeError, ValueError):
        value = CONVERGENCE_DEFAULT_MINUTES
    value = max(0, min(CONVERGENCE_MAX_MINUTES, value))
    return value * 60


def convergence_message(wait_seconds: float, window_minutes: Any, total_cells: int) -> str:
    return (f"触发齐步收敛：剩余批次将在 {int(round(max(0.0, float(wait_seconds))))} 秒后成熟"
            f"（≤{int(window_minutes)} 分钟），本次暂不零散补种，待整盘成熟后统一满种 "
            f"{int(total_cells)} 块")


def plan_cycle(ledger: PlotLedger, groups: Iterable[Any], *, crop_name: str = "",
               total_minutes: float = 0, now: int | None = None,
               convergence_minutes: Any = CONVERGENCE_DEFAULT_MINUTES,
               mode: str = "shadow") -> dict[str, Any]:
    """根据单帧视觉分群 + 台账生成本轮建议动作（纯函数，不执行任何点击）。"""
    stamp = int(now if now is not None else time.time())
    normalized = _normalize_groups(groups)
    state_of: dict[str, str] = {}
    for group in normalized:
        for key in group["cells"]:
            state_of[key] = group["state"]
    total_cells = int(len(ledger.slots) or len(state_of))
    active = ledger.active_batches()
    batch_deadlines = sorted({int(batch.get("maturity_at") or 0) for batch in active
                              if int(batch.get("maturity_at") or 0) > 0})
    pending_states = [group for group in normalized if group["state"] in ("mature", "growing", "seedling", "empty")]
    distinct_growth = {group["state"] for group in normalized}
    heterogeneous = (len(batch_deadlines) > 1 or len(active) > 1 or len(distinct_growth) > 1)

    # 每个待确认群只抽查 1 个代表格（同构单批也仅 1 个代表格 → 0 额外点击）
    probe_cells: list[str] = []
    for group in pending_states:
        if group["cells"] and group["cells"][0] not in probe_cells:
            probe_cells.append(group["cells"][0])
    if not probe_cells:
        probe_cells = sorted(ledger.slots.keys(), key=_cell_sort)[:1]

    mature_group_cells = sorted(
        {key for group in normalized if group["state"] == "mature" for key in group["cells"]}
        | set(ledger.mature_cells()), key=_cell_sort)
    empty_group_cells = sorted(
        {key for group in normalized if group["state"] == "empty" for key in group["cells"]}
        | set(ledger.empty_cells()), key=_cell_sort)

    # 齐步收敛：收完/出现空地时，若剩余批次距成熟 ≤ 窗口 → 暂不零散补种
    window_seconds = convergence_window_seconds(convergence_minutes)
    remaining_batches = [batch for batch in active
                         if int(batch.get("maturity_at") or 0) > stamp]
    wait_seconds = None
    if remaining_batches:
        nearest = min(int(batch.get("maturity_at") or 0) for batch in remaining_batches)
        wait_seconds = max(0, nearest - stamp)
    defer_replant = False
    replant_cells: list[str] = []
    if empty_group_cells:
        window_minutes = window_seconds // 60
        if window_seconds > 0 and wait_seconds is not None and wait_seconds <= window_seconds:
            defer_replant = True
        else:
            replant_cells = list(empty_group_cells)

    action_parts: list[str] = []
    if mature_group_cells:
        action_parts.append(f"收获成熟 {len(mature_group_cells)} 格")
    if defer_replant:
        action_parts.append(convergence_message(wait_seconds or 0, window_seconds // 60, total_cells))
    elif replant_cells:
        action_parts.append(f"补种空地 {len(replant_cells)} 格")
    if heterogeneous:
        action_parts.append(f"抽样复核 {len(probe_cells)} 个代表格（{len(normalized)} 群）")
    else:
        action_parts.append("同构单批：沿用单点抽查，0 额外点击")
    if not action_parts:
        action_parts.append("无可执行动作")
    summary = "；".join(action_parts)
    return {
        "mode": "heterogeneous" if heterogeneous else "homogeneous",
        "ledger_mode": str(mode or "shadow"),
        "groups": normalized,
        "state_of": state_of,
        "probe_cells": probe_cells,
        "harvest_cells": mature_group_cells,
        "empty_cells": empty_group_cells,
        "replant_cells": replant_cells,
        "defer_replant": defer_replant,
        "convergence_wait_seconds": wait_seconds,
        "convergence_minutes": window_seconds // 60,
        "next_deadline": ledger.next_maturity_deadline(stamp),
        "batch_count": max(len(active), len(batch_deadlines), 1 if ledger.batches else 0),
        "total_cells": total_cells,
        "summary": summary,
    }


def shadow_log_line(plan: dict[str, Any]) -> str:
    """影子模式对账摘要日志（不改任何执行动作）。"""
    batches = int((plan or {}).get("batch_count") or 0)
    return f"[台账影子] 识别 {batches} 批次 / 建议动作：{(plan or {}).get('summary') or '无'}"
