"""Gate 21A：1~24 号地块统一编码（与蓝图引擎 24 格 row/col 严格等价）。

约定
----
- 蓝图引擎的 0-based 格序号 `index = row * 4 + col`（6 行 × 4 列，等轴测坐标
  `x = layout.x + dx * (col - row)`、`y = layout.y + dy * (col + row)`）；
- 对外统一 1-based `plot_no = index + 1`：
    · 1 号 = 最上方右侧顶点（row=0, col=0，全盘 y 最小）；
    · 4 号 = 最右侧顶点（row=0, col=3）；
    · 20 号 = 已解锁区右下末端（row=4, col=3）；
    · 21 号 = 未解锁排最左顶点（row=5, col=0）；
    · 24 号 = 左下角最底格（row=5, col=3，全盘 y 最大）。
- 本模块只做纯几何/编码换算，不导入 cv2 / db，可在任意端复用。
"""
from __future__ import annotations

ROWS = 6
COLS = 4
PLOT_COUNT = ROWS * COLS
UNLOCKED_PLOTS = 20


def _to_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{label}必须是整数")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是整数") from exc


def plot_no_to_rc(plot_no: int) -> tuple[int, int]:
    """1~24 号地块 → 0-based `(row, col)`（row 0~5，col 0~3）。"""
    number = _to_int(plot_no, "地块编号")
    if not 1 <= number <= PLOT_COUNT:
        raise ValueError(f"地块编号必须在 1~{PLOT_COUNT} 之间")
    index = number - 1
    return index // COLS, index % COLS


def rc_to_plot_no(row: int, col: int) -> int:
    """0-based `(row, col)` → 1~24 号地块。"""
    r = _to_int(row, "行号")
    c = _to_int(col, "列号")
    if not 0 <= r < ROWS:
        raise ValueError(f"行号必须在 0~{ROWS - 1} 之间")
    if not 0 <= c < COLS:
        raise ValueError(f"列号必须在 0~{COLS - 1} 之间")
    return r * COLS + c + 1


def canonical_plot_order() -> tuple[tuple[int, int], ...]:
    """按 1→24 号顺序返回 `(row, col)` 元组序列。"""
    return tuple(plot_no_to_rc(number) for number in range(1, PLOT_COUNT + 1))


def default_unlocked(plot_no: int) -> bool:
    """默认解锁状态：1~20 号已解锁，21~24 号未解锁。"""
    number = _to_int(plot_no, "地块编号")
    if not 1 <= number <= PLOT_COUNT:
        raise ValueError(f"地块编号必须在 1~{PLOT_COUNT} 之间")
    return number <= UNLOCKED_PLOTS


def plot_center(layout: object, plot_no: int) -> tuple[int, int]:
    """按棋盘布局对象（具备 `.point(row, col)`）返回地块中心虚拟坐标。"""
    row, col = plot_no_to_rc(plot_no)
    point = getattr(layout, "point", None)
    if not callable(point):
        raise TypeError("layout 必须提供 point(row, col) 方法")
    return point(row, col)


def direction_summary() -> dict[str, dict[str, int]]:
    """关键定位点参考（供 API / Web 标注与测试断言使用）。"""
    return {
        "top_right": {"plot_no": 1, "row": 0, "col": 0},
        "right": {"plot_no": 4, "row": 0, "col": 3},
        "unlocked_last": {"plot_no": 20, "row": 4, "col": 3},
        "locked_first": {"plot_no": 21, "row": 5, "col": 0},
        "bottom_left": {"plot_no": 24, "row": 5, "col": 3},
    }
