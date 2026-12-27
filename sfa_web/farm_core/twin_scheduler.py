"""Gate 21C：1~24 号地块数字孪生纯调度算法层（零 IO，可 100% 单元测试）。

职责
----
- ``PlotTwin``：单格台账快照（编号 / 行列 / 解锁 / 状态 / 作物 / 成熟时间）；
- ``plan_plot_actions``：按当前时刻把 1~24 号地块分群为到期收获、空地补种、
  待同步未知，以及「免巡检休眠 + 下次唤醒时刻」；支持同批成熟合并唤醒窗口
  （默认 120 秒，对齐到该簇最晚成熟时刻 +5 秒；窗口为 0 时严格按最早单格）；
- ``unified_wakeup_at``：地块孪生与花园订单孪生双时钟取最早，形成统一唤醒时刻。

约束：本模块不访问数据库、不截图、不点击，只做确定性调度决策。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

TWIN_MERGE_WINDOW_SECONDS = 120
TWIN_MERGE_PAD_SECONDS = 5
DISPATCH_STATES = ("empty", "growing", "mature")


@dataclass(frozen=True)
class PlotTwin:
    """单格数字孪生台账（与 plot_twin_state 一行等价）。"""

    plot_no: int
    row: int
    col: int
    is_unlocked: bool = True
    state: str = "unknown"
    crop_code: str = ""
    grow_minutes: int = 0
    planted_at: float | None = None
    mature_at: float | None = None
    data_source: str = "unknown"

    @property
    def locked(self) -> bool:
        return (not self.is_unlocked) or self.state == "locked"


@dataclass(frozen=True)
class SowGroup:
    """同一目标作物的待补种地块组（Gate 21E 混种配额预留标准分组）。"""

    crop_code: str
    plot_nos: tuple[int, ...]


@dataclass(frozen=True)
class PlotActionPlan:
    due_plots: tuple[int, ...]
    empty_plots: tuple[int, ...]
    unknown_plots: tuple[int, ...]
    locked_plots: tuple[int, ...]
    growing_plots: tuple[int, ...]
    sow_groups: tuple[SowGroup, ...]
    action: str
    next_wakeup_at: int | None
    wakeup_reason: str
    merge_window_sec: int


def complete_for_dispatch(plots: Iterable[PlotTwin]) -> bool:
    """台账是否已具备整盘调度条件：全部已解锁格都有确定状态（无 unknown）。"""
    unlocked = [plot for plot in plots if plot.is_unlocked and plot.state != "locked"]
    if not unlocked:
        return False
    return all(plot.state in DISPATCH_STATES for plot in unlocked)


def _crop_code_for_plot(plot_no: int, plot_crop_plan: Mapping[object, str] | None,
                        default_crop_code: str) -> str:
    code = ""
    if plot_crop_plan:
        raw = plot_crop_plan.get(plot_no)
        if raw is None:
            raw = plot_crop_plan.get(str(plot_no))
        code = str(raw or "").strip().upper()
    if not code:
        code = str(default_crop_code or "").strip().upper()
    return code


def plan_plot_actions(
    plots: Iterable[PlotTwin],
    now: float,
    merge_window_sec: int = TWIN_MERGE_WINDOW_SECONDS,
    plot_crop_plan: Mapping[object, str] | None = None,
    default_crop_code: str = "",
) -> PlotActionPlan:
    """Gate 21C：1~24 号地块纯调度决策。

    - 到期判定：已解锁且 ``state == 'mature'``，或 ``state == 'growing'`` 且
      ``mature_at <= now``；
    - 空地判定：已解锁且 ``state == 'empty'``；
    - 未知判定：已解锁且 ``state == 'unknown'``；
    - 免巡检快路径：到期 / 空地 / 未知均为空且仍有生长中地块 → ``action='sleep'``，
      按合并窗口计算 ``next_wakeup_at``；
    - 每格独立作物映射：``plot_crop_plan`` 为 ``{plot_no: crop_code}``（默认全部
      使用 ``default_crop_code``），结果按作物分组写入 ``sow_groups``。
    """
    try:
        window = int(merge_window_sec)
    except (TypeError, ValueError) as exc:
        raise ValueError("合并唤醒窗口必须是整数秒") from exc
    if window < 0:
        raise ValueError("合并唤醒窗口不能为负数")
    stamp = float(now)
    due: list[int] = []
    empty: list[int] = []
    unknown: list[int] = []
    locked: list[int] = []
    growing: list[int] = []
    future_maturities: list[float] = []
    has_maturityless_growing = False
    mapped: list[PlotTwin] = sorted(
        (plot for plot in plots), key=lambda item: int(item.plot_no))
    for plot in mapped:
        number = int(plot.plot_no)
        if plot.locked or not plot.is_unlocked or plot.state == "locked":
            locked.append(number)
            continue
        state = str(plot.state or "unknown").strip().lower()
        if state == "mature":
            due.append(number)
            continue
        if state == "empty":
            empty.append(number)
            continue
        if state == "unknown":
            unknown.append(number)
            continue
        if state == "growing":
            maturity = plot.mature_at
            if maturity is not None and float(maturity) <= stamp:
                due.append(number)
                continue
            growing.append(number)
            if maturity is not None:
                future_maturities.append(float(maturity))
            else:
                has_maturityless_growing = True
            continue
        unknown.append(number)

    groups: dict[str, list[int]] = {}
    for number in empty:
        code = _crop_code_for_plot(number, plot_crop_plan, default_crop_code)
        groups.setdefault(code, []).append(number)
    sow_groups = tuple(
        SowGroup(crop_code=code, plot_nos=tuple(nos))
        for code, nos in sorted(groups.items(), key=lambda item: item[0])
    )

    if due:
        action = "harvest"
    elif unknown:
        action = "inspect"
    elif empty:
        action = "sow"
    else:
        action = "sleep"

    next_wakeup: int | None = None
    reason = "idle"
    if action != "sleep":
        next_wakeup = int(stamp)
        reason = f"{action}_now"
    elif future_maturities:
        future_maturities.sort()
        earliest = future_maturities[0]
        cluster = [item for item in future_maturities if item <= earliest + window]
        next_wakeup = int(round(max(cluster) + TWIN_MERGE_PAD_SECONDS))
        reason = "growing_maturity"
    elif growing or has_maturityless_growing:
        next_wakeup = None
        reason = "unknown_maturity"

    return PlotActionPlan(
        due_plots=tuple(due),
        empty_plots=tuple(empty),
        unknown_plots=tuple(unknown),
        locked_plots=tuple(locked),
        growing_plots=tuple(growing),
        sow_groups=sow_groups,
        action=action,
        next_wakeup_at=next_wakeup,
        wakeup_reason=reason,
        merge_window_sec=window,
    )


def unified_wakeup_at(plot_wakeup_at: float | int | None,
                      order_wakeup_at: float | int | None,
                      *,
                      now: float | None = None) -> tuple[int | None, str]:
    """Gate 21C：地块孪生 + 订单孪生统一唤醒时钟。

    取 ``min(next_plot_wakeup_at, next_order_wakeup_at)``；若两者都不可用返回
    ``(None, 'none')``；时间相同优先判定为地块（先收种再服务订单）。
    """
    candidates: list[tuple[float, str]] = []
    if plot_wakeup_at is not None:
        try:
            candidates.append((float(plot_wakeup_at), "plot"))
        except (TypeError, ValueError):
            pass
    if order_wakeup_at is not None:
        try:
            candidates.append((float(order_wakeup_at), "order"))
        except (TypeError, ValueError):
            pass
    if not candidates:
        return None, "none"
    base = float(now) if now is not None else None
    if base is not None:
        # 已到点的候选统一视作 now（防止旧绝对时间戳让 min 永远落在过去）
        normalized = [(max(value, base), reason) for value, reason in candidates]
    else:
        normalized = candidates
    wake, reason = min(normalized, key=lambda item: (item[0], 0 if item[1] == "plot" else 1))
    return int(round(wake)), reason
