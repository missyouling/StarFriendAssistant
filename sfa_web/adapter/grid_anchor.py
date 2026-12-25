"""已确认地块锚点：把「哪些格子真的已解锁」与单次检测解耦。

问题
----
allow_uncertain=True 会把未解锁的草地也标成 uncertain（实测 16 格解锁 +
8 格草地 = 24 格），一旦写进 farm_grid.json 就会污染后续所有轮次。
而 farm_grid.json 本身是「当日检测记录」，每次检测都会覆盖，不能当锚点。

方案
----
维护一份独立的锚点文件 grid_anchor.json，记录 confirmed_plots：

  建立：严格模式（allow_uncertain=False）成功时写入 —— 此时土面证据充分，
        得到的格子可信（用户点「重新检测地块」或空地首次检测走这条路）
  使用：宽松模式（allow_uncertain=True）返回结果时，与锚点取交集，
        只保留已确认的格子，绝不扩增
  更新：只有严格模式成功、或用户显式重新检测，才允许改写锚点

不写死任何行列上限 —— 后续解锁第 17~24 块地时，用户重新检测一次，
锚点自然扩大到 24 格，宽松模式也随之放行。
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

ANCHOR_FILE = "grid_anchor.json"


def anchor_path(data_dir: Any) -> Path:
    return Path(data_dir) / ANCHOR_FILE


def read(data_dir: Any) -> list[tuple[int, int]] | None:
    """读锚点。不存在或损坏返回 None。"""
    path = anchor_path(data_dir)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _normalize(record.get("confirmed_plots"))


def write(data_dir: Any, plots: Any, *, source: str = "") -> bool:
    """写锚点（原子替换）。"""
    normalized = _normalize(plots)
    if normalized is None:
        return False
    path = anchor_path(data_dir)
    record = {"confirmed_plots": [list(p) for p in normalized], "source": source}
    pending = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         delete=False) as stream:
            json.dump(record, stream, ensure_ascii=False)
            pending = Path(stream.name)
        os.replace(pending, path)
        return True
    except OSError:
        return False
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def ensure(data_dir: Any, log: Any = None) -> list[tuple[int, int]] | None:
    """确保锚点存在。

    首次运行时从 farm_grid.json 引导一次（那份记录由严格模式产生过才可信），
    之后锚点独立演进，不再被 farm_grid.json 覆盖。
    """
    existing = read(data_dir)
    if existing is not None:
        return existing
    legacy = _read_daily_grid(data_dir)
    if legacy is None:
        return None
    if write(data_dir, legacy, source="bootstrap-from-daily-grid"):
        if log is not None:
            log(f"已建立地块锚点（{len(legacy)} 块），后续宽松检测不再扩增")
        return legacy
    return None


def _read_daily_grid(data_dir: Any) -> list[tuple[int, int]] | None:
    path = Path(data_dir) / "farm_grid.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _normalize(record.get("plots"))


def _normalize(plots: Any) -> list[tuple[int, int]] | None:
    if not (isinstance(plots, list | tuple) and plots):
        return None
    out: list[tuple[int, int]] = []
    for item in plots:
        if not (isinstance(item, list | tuple) and len(item) == 2):
            return None
        try:
            out.append((int(item[0]), int(item[1])))
        except (TypeError, ValueError):
            return None
    return sorted(set(out)) or None


def complete_missing(detected: Any, anchor: Any) -> list[tuple[int, int]] | None:
    """Gate 12C：满作物遮挡导致本次检出少于锚点时，按锚点补全并返回排序后的完整列表。

    仅当本次检出是锚点的「真子集」时补全；返回 None 表示无需补全（或数据无效）。
    调用方必须把返回值同步回写到执行流程的内存网格（vision.grid），
    否则本轮收获/播种仍按补全前的数量执行（实测 14/16 漏种 2 块）。
    """
    cells = _normalize(detected)
    confirmed = _normalize(anchor)
    if not cells or not confirmed:
        return None
    if set(cells) < set(confirmed):
        return sorted(confirmed)
    return None


def intersect(plots: Any, anchor: Any) -> list[tuple[int, int]]:
    """与锚点取交集，保持锚点顺序（绝不扩增）。"""
    allowed = set(anchor)
    seen: set[tuple[int, int]] = set()
    out: list[tuple[int, int]] = []
    for item in plots or ():
        try:
            cell = (int(item[0]), int(item[1]))
        except (TypeError, ValueError, IndexError):
            continue
        if cell in allowed and cell not in seen:
            seen.add(cell)
            out.append(cell)
    return out


# ---------------------------------------------------------------- Gate 17D：动态解锁扩展

def adjacent(cell: tuple[int, int], cells: Any) -> bool:
    """新格是否与已知已解锁地块四邻相邻（新解锁只会紧邻现有土地向外扩展）。"""
    row, col = int(cell[0]), int(cell[1])
    for item in cells or ():
        try:
            other_row, other_col = int(item[0]), int(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if abs(row - other_row) + abs(col - other_col) == 1:
            return True
    return False


def reconcile(positions: Any, uncertain: Any, anchor: Any, *, allow_expand: bool = False):
    """把本轮检测结果与锚点对齐，返回 (positions, uncertain, new_cells)。

    Gate 17D 背景：旧实现无条件 `intersect(positions, anchor)`，锚点一旦是 16 格就再也
    不可能扩增（祖先环路：检测结果先被裁到 16 → 保存时 len<=16 → 锚点永不更新）。
    现规则：
      · known 锚点内的格子：严格证据(positions)与待补证(uncertain)都保留；
      · 锚点外的新格：**仅在严格检测（allow_expand=True）且出现在严格土壤证据 positions 中、
        且与当前锚点四邻相邻**时才接受升格为新解锁格；
      · allow_uncertain 的 uncertain 列表永远不用于扩增（未解锁木牌遮挡的绿草地会落入
        uncertain，宁缺毋滥，绿草/未解锁格绝不当作已解锁土地）；
      · 宽松/诊断调用（allow_expand=False）只收窄不扩增。
    """
    strict = _normalize(positions) or []
    unsure = _normalize(uncertain) or []
    known = _normalize(anchor) or []
    if not known:
        return sorted(set(strict)), sorted(set(unsure) - set(strict)), []
    base = set(known)
    new_cells: list[tuple[int, int]] = []
    if allow_expand:
        new_cells = sorted({cell for cell in strict if cell not in base and adjacent(cell, base)})
        base |= set(new_cells)
    merged_strict = sorted({cell for cell in strict if cell in base})
    merged_uncertain = sorted({cell for cell in unsure if cell in base and cell not in merged_strict})
    return merged_strict, merged_uncertain, new_cells


EXPAND_CONFIRM_FRAMES = 2     # Gate 18C-Hotfix：连续 ≥2 帧严格土面确认才允许扩增
SHRINK_CONFIRM_FRAMES = 3     # Gate 18C-Hotfix：连续 ≥3 次稳定检出更少格才允许收缩


def grid_aligned(cell: tuple[int, int], cells: Any) -> bool:
    """Gate 18C-Hotfix：新格必须与现有锚点四邻相邻且落在网格边界（行列步长对齐）。

    只允许在现有锚点的「新一行 / 新一列」外沿扩增（如 4×4 → 4×5 的第 5 列），
    禁止锚点内部空洞或错位格被当成新解锁地块（防 22 格幽灵锚点）。
    """
    if not adjacent(cell, cells):
        return False
    known = []
    for item in cells or ():
        try:
            known.append((int(item[0]), int(item[1])))
        except (TypeError, ValueError, IndexError):
            continue
    if not known:
        return False
    rows = [row for row, _ in known]
    cols = [col for _, col in known]
    row, col = int(cell[0]), int(cell[1])
    if not (min(rows) - 1 <= row <= max(rows) + 1 and min(cols) - 1 <= col <= max(cols) + 1):
        return False
    return row < min(rows) or row > max(rows) or col < min(cols) or col > max(cols)


class AnchorTracker:
    """Gate 17D：按轮动态核验「真正已解锁」地块数的锚点跟踪器。

    Gate 18C-Hotfix 加固（根治 22 格幽灵污染）：
      · 扩增准入（必须全部满足，且需连续 ≥2 帧严格证据）：
          1. 与现有锚点四邻相邻且行列步长对齐（grid_aligned）；
          2. 土壤复核通过（非绿色未解锁草皮 / 非非土区，由调用方传入 soil_check）；
          3. 连续 ≥2 帧严格检测（allow_uncertain=False）都检出该格，单帧不入库；
      · 自动收缩纠偏：通用识别连续 ≥3 次稳定返回 `确认 N 格、待补证 0 格` 且 N < 锚点格数、
        多余锚点复核不成立时，收缩回 N 并记录
        `[锚点纠偏] 连续 3 次稳定检出 N 格，已清除 K 个幽灵锚点`；
      · 宽松检测（allow_expand=False）沿用同一对象但只收窄、不扩增。
    """

    def __init__(self, data_dir: Any, log: Any = None):
        self.data_dir = data_dir
        self.log = log or (lambda *_: None)
        self.plots: list[tuple[int, int]] | None = ensure(data_dir, log)
        self.last_expanded: list[tuple[int, int]] = []
        self.last_shrunk: list[tuple[int, int]] = []
        self._expand_hits: dict[tuple[int, int], int] = {}
        self._shrink_streak = 0
        self._last_frame = None
        if self.plots:
            self.log(f"地块锚点：{len(self.plots)} 块已确认（每轮严格核验可动态扩增）")

    @property
    def count(self) -> int:
        return len(self.plots or [])

    def reset_pending(self) -> None:
        self._expand_hits = {}
        self._shrink_streak = 0

    def update_from_detection(self, positions: Any, uncertain: Any, *, allow_expand: bool,
                              soil_check: Any = None, frame: Any = None):
        strict = _normalize(positions) or []
        unsure = _normalize(uncertain) or []
        known = list(self.plots or [])
        if not known:
            # 无锚点：直接采用严格检测，不在此处落盘（交由 ensure / save 流程）
            return sorted(set(strict)), sorted(set(unsure) - set(strict)), []
        # 同一帧重复调用不重复计数（detect_grid 在确认流程中可能被多次触发）
        same_frame = frame is not None and frame is self._last_frame
        if frame is not None:
            self._last_frame = frame

        base = set(known)
        approved: list[tuple[int, int]] = []
        self.last_expanded = []
        self.last_shrunk = []
        if allow_expand and not same_frame:
            candidates = []
            for cell in strict:
                if cell in base or not grid_aligned(cell, base):
                    continue
                if callable(soil_check) and not soil_check(cell):
                    continue
                candidates.append(cell)
            hits: dict[tuple[int, int], int] = {}
            for cell in candidates:
                hits[cell] = self._expand_hits.get(cell, 0) + 1
            self._expand_hits = hits
            approved = sorted(cell for cell, count in hits.items()
                              if count >= EXPAND_CONFIRM_FRAMES)
            if approved:
                before = len(known)
                updated = sorted(base | set(approved))
                write(self.data_dir, updated, source="dynamic-unlock-recheck")
                self.plots = updated
                self.last_expanded = list(approved)
                self._expand_hits = {cell: count for cell, count in hits.items()
                                     if cell not in set(approved)}
                self.log(f"检测到已解锁地块数变化：{before} → {len(updated)}，已自动更新地块网格")
        elif not allow_expand:
            self._expand_hits = {}

        allowed = set(self.plots or known)
        merged_strict = sorted({cell for cell in strict if cell in allowed})
        merged_uncertain = sorted({cell for cell in unsure
                                   if cell in allowed and cell not in merged_strict})

        # ---- 自动收缩纠偏（防 22 格幽灵锚点长期霸占网格） ----
        extras = sorted(allowed - set(strict)) if strict else []
        stable_subset = bool(strict) and set(strict) < allowed and not unsure and not approved
        invalid_extras = bool(extras) and self._extras_invalid(extras, soil_check)
        if stable_subset and invalid_extras and not same_frame:
            self._shrink_streak += 1
            if self._shrink_streak >= SHRINK_CONFIRM_FRAMES:
                dropped = extras
                write(self.data_dir, strict, source="shrink-ghost-plots")
                self.plots = sorted(set(strict))
                self.last_shrunk = dropped
                self._shrink_streak = 0
                self._expand_hits = {}
                self.log(f"[锚点纠偏] 连续 {SHRINK_CONFIRM_FRAMES} 次稳定检出 {len(strict)} 格，"
                         f"已清除 {len(dropped)} 个幽灵锚点")
        else:
            self._shrink_streak = 0
        return merged_strict, merged_uncertain, list(self.last_expanded)

    @staticmethod
    def _extras_invalid(extras: Any, soil_check: Any) -> bool:
        """多余锚点格复核是否不成立：有土面复核回调时逐格复核，无回调按「未被检出」视为不成立。"""
        if not callable(soil_check):
            return True
        for cell in extras or ():
            try:
                if soil_check(cell):
                    return False
            except Exception:  # noqa: BLE001 - 复核异常按不成立处理
                continue
        return True
