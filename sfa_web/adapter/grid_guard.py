"""网格定位护栏：让「已校准布局」优先于模板匹配。

背景
----
main 分支的 board_layout 依赖 ground_edge.png 模板匹配（阈值 0.90）。
当 16 块地全部种满作物时，花瓣与叶片覆盖土埂转角，实测匹配分只有 0.748，
导致 ground_match / track_board 双双失败 —— 这是 main 的原始判据在
「满作物」场景下的固有限制（源码注释也承认 crop can hide soil patch）。

护栏策略（不改 main 任何阈值与算法）
------------------------------------
只要该设备存在持久化 confirmed_board（用户手动四角校准或空地自动检测成功
都会写入），就把它作为「已验证布局」交给引擎：

  1. 注入 vision.verified_garden_frame，使 board_layout 直接命中缓存分支；
  2. detect_grid 传 allow_uncertain=True（main 原生参数），
     让土面被盖的地块进入 uncertain 列表而非抛 FarmStopped；
  3. 收种结果仍由 verify_harvest / verify_sow 的真实点击回执确认 ——
     宽松的只是「定位」，不是「结果判定」。

未校准的设备完全走 main 原逻辑，行为不变。
"""
from __future__ import annotations

from typing import Any

# main 的 VIRTUAL 基准（852×1920），用于校验 confirmed_board 合法性
VIRTUAL = (852, 1920)


def read_confirmed_board(positions: Any) -> list[float] | None:
    """从 PagePositions 读 confirmed_board，并做合法性校验。

    confirmed_layout 的约束：0<x<852, 700<y<1780, 47<=dx<=99, .36dx<=dy<=.66dx
    """
    if positions is None:
        return None
    values = getattr(positions, "values", None) or {}
    raw = values.get("confirmed_board")
    if not (isinstance(raw, (list, tuple)) and len(raw) == 4):
        return None
    try:
        x, y, dx, dy = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if not (0 < x < VIRTUAL[0] and 700 < y < 1780 and 47 <= dx <= 99
            and .36 * dx <= dy <= .66 * dx):
        return None
    return [x, y, dx, dy]


def apply(runner: Any, positions: Any, log: Any) -> bool:
    """把已校准布局设为 runner 的固定网格。返回是否启用护栏。

    做法：直接给 vision.calibrated_board 赋值（main 的缓存字段），
    并在每次截图后把 verified_garden_frame 绑定到当前帧。
    board_layout 的第一个分支就会命中，不再进入 ground_match。
    """
    board = read_confirmed_board(positions)
    if board is None:
        return False
    try:
        farm_board = _board_module()
        layout = farm_board.BoardLayout(*board, manual=True)
        vision = getattr(runner, "vision", None)
        if vision is None:
            return False
        runner._grid_guard_layout = layout
        runner._grid_guard_board = board

        # 包装 board_layout：只要该设备已校准，就直接返回校准布局。
        # 这是适配层注入，不修改 main 的函数体与任何阈值。
        original = vision.board_layout

        def guarded(image, force=False, *, normalized_frame=None):
            # 先让 main 自己尝试（空地/正常画面仍走原生路径，保持行为一致）
            try:
                return original(image, force=force, normalized_frame=normalized_frame)
            except Exception as exc:  # noqa: BLE001 - 仅在校准存在时兜底
                if not _is_position_error(exc):
                    raise
                # 兜底：确认是花园画面后，用已校准布局
                try:
                    frame = normalized_frame or vision.bgr(image)
                    if not vision.is_garden_frame(frame):
                        raise
                except Exception:
                    raise exc from None
                log(f"模板匹配未达标（{type(exc).__name__}），改用已校准网格继续")
                vision.verified_garden_frame = (image, layout)
                vision.verified_from_outfit_profile = False
                vision.verified_unchanged_outfit_pose = False
                vision.verified_from_runtime_cache = False
                return layout

        vision.board_layout = guarded
        log(f"已启用已校准网格：x={board[0]:.0f} y={board[1]:.0f} "
            f"dx={board[2]:.0f} dy={board[3]:.0f}（模板失配时自动兜底）")
        return True
    except Exception as exc:  # noqa: BLE001 - 护栏失败要降级到 main 原逻辑
        log(f"启用已校准网格失败，回退模板匹配：{type(exc).__name__}: {exc}")
        return False


def _is_position_error(exc: BaseException) -> bool:
    """只对"定位失败"类异常兜底，其它异常照常抛出。"""
    return type(exc).__name__ in (
        "GardenPositionUnavailable", "GardenCalibrationRequired",
        "GardenViewportUnsafe", "GardenReturnRequired",
    )


def rim_from_layout(layout: Any) -> tuple[int, int, int, int]:
    """由布局推算 ground_edge 的近似位置（仅用于 CalibratedBoard 构造）。

    ground_match 命中时 main 保存的 rim 是 (x, y+900, x+w, y+900+h)，
    与布局的关系是 x_layout = x_rim + 240, y_layout = y_rim - 358。
    这里做反算，让 CalibratedBoard 的字段自洽。
    """
    rx = round(layout.x - 240)
    ry = round(layout.y + 358)
    return rx, ry, 120, 65


def _board_module() -> Any:
    from .core import load
    return load("farm_board")


def detect_grid_for(runner: Any, image: Any, **kwargs: Any) -> Any:
    """包装 detect_grid：已校准设备自动带 allow_uncertain=True。

    调用方拿到 (positions, uncertain) 或 positions，与 main 的返回约定一致，
    因为 main 在 allow_uncertain=True 时本来就返回两元组。
    """
    vision = getattr(runner, "vision", None)
    guard = getattr(runner, "_grid_guard_layout", None)
    if guard is not None and vision is not None:
        # 布局由护栏固定，不再让 detect_grid 自己再定位一次
        kwargs.setdefault("layout", guard)
        kwargs.setdefault("calibrated", True)
        kwargs["allow_uncertain"] = True
    return vision.detect_grid(image, **kwargs)


def save_confirmed(positions: Any, board: list[float], log: Any) -> bool:
    """写入 confirmed_board 并落盘（一次校准永久生效）。"""
    try:
        positions.save(confirmed_board=[float(v) for v in board])
        log("已保存地块校准到持久化存储")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"保存校准失败：{type(exc).__name__}: {exc}")
        return False
