"""校准业务：直接调用 main 分支原生算法，不做任何重写。

四角校准：farm_board.manual_board_fit + FarmVision.detect_grid + grid_preview
作物图标：crops.save_template（内部走 seedbar_calibration.save_device_seed）
"""
from __future__ import annotations

import io
from typing import Any

from PIL import Image

from . import calibration
from .adapter import core


def _farm() -> Any:
    return core.load("farm")


def _board() -> Any:
    return core.load("farm_board")


def _vision(user_data: Any, assets: Any) -> Any:
    """构造 main 的 FarmVision，用于网格检测与编号预览。"""
    farm = _farm()
    vision = farm.FarmVision(assets)
    return vision


def fit_corners(session: calibration.Session, corners: list[list[float]],
                assets: Any) -> dict[str, Any]:
    """用四角地块中心拟合网格。

    corners 为真机原始截图坐标（上→右→下→左），这里按 main 的规则
    归一化到 VIRTUAL(852×1920) 再交给 manual_board_fit。
    """
    farm = _farm()
    board_mod = _board()
    VIRTUAL = farm.VIRTUAL

    if not isinstance(corners, list) or len(corners) != 4:
        raise calibration.CalibrationError("需要按上、右、下、左顺序提供四个点")

    image: Image.Image = session.image
    width, height = image.size

    # 与 main app.py 完全一致的换算
    adjusted = [
        (round(float(point[0]) * VIRTUAL[0] / width),
         round(float(point[1]) * VIRTUAL[1] / height))
        for point in corners
    ]

    vision = _vision(None, assets)
    frame = farm.FarmVision.bgr(image)

    layouts = []
    for layout in board_mod.manual_board_fit(frame, adjusted):
        try:
            plots = vision.detect_grid(image, layout=layout, calibrated=True)
        except Exception:  # noqa: BLE001 - 单个候选失败不影响其它
            continue
        if plots:
            layouts.append((layout, plots))

    if not layouts:
        raise calibration.CalibrationError(
            "四角未形成可验证的网格。请标记地块中心的土面，不要选底座外缘或花顶。")

    session.candidates = layouts
    session.previews = []
    previews_meta: list[dict[str, Any]] = []
    for index, (layout, plots) in enumerate(layouts):
        preview = vision.grid_preview(image, plots, layout)
        top = max(0, round(layout.y - 3 * layout.dy))
        bottom = min(VIRTUAL[1], round(layout.y + 10 * layout.dy))
        preview = preview.crop((0, top, VIRTUAL[0], bottom))
        buffer = io.BytesIO()
        preview.convert("RGB").save(buffer, format="JPEG", quality=86)
        data = buffer.getvalue()
        session.previews.append(data)
        previews_meta.append({
            "index": index,
            "plot_count": len(plots),
            "board": [layout.x, layout.y, layout.dx, layout.dy],
            "manual": bool(getattr(layout, "manual", False)),
            "preview": "data:image/jpeg;base64," + __import__("base64").b64encode(data).decode(),
        })

    return {"count": len(layouts), "candidates": previews_meta}


def commit_corners(session: calibration.Session, index: int) -> dict[str, Any]:
    """用户核对编号后确认，返回可写入持久化的 board 值。"""
    if not session.candidates:
        raise calibration.CalibrationError("请先完成四角拟合")
    if not 0 <= index < len(session.candidates):
        raise calibration.CalibrationError("候选编号超出范围")
    layout, plots = session.candidates[index]
    board_values = [layout.x, layout.y, layout.dx, layout.dy]
    return {"board": board_values, "manual": True, "plot_count": len(plots)}


def capture_seed(session: calibration.Session, x: float, y: float,
                 crop: str, root: Any, data_dir: Any) -> dict[str, Any]:
    """采集作物栏图标：调用 main 的 crops.save_template。

    坐标为真机原始截图坐标，save_template 内部会按 bar 区域校验并裁剪。
    """
    crops = core.load("crops")
    image: Image.Image = session.image
    width, height = image.size

    # save_template 期望 VIRTUAL 坐标系的点击位置
    farm = _farm()
    VIRTUAL = farm.VIRTUAL
    vx = round(float(x) * VIRTUAL[0] / width)
    vy = round(float(y) * VIRTUAL[1] / height)

    try:
        path = crops.save_template(image, data_dir, crop, vx, vy)
    except ValueError as exc:
        raise calibration.CalibrationError(str(exc)) from exc
    return {"path": str(path), "crop": crop, "click": [vx, vy]}


def seed_status(root: Any, data_dir: Any) -> list[dict[str, Any]]:
    """各内置作物的样本是否已采集。"""
    from pathlib import Path
    crops = core.load("crops")
    out: list[dict[str, Any]] = []
    for name, preset in crops.PRESETS.items():
        try:
            path = Path(crops.template_path(Path(root), Path(data_dir), name))
        except Exception:  # noqa: BLE001
            path = None
        out.append({
            "name": name,
            "minutes": preset[0],
            "template": preset[1],
            "saved": bool(path and path.is_file()),
            "path": str(path) if path else "",
        })
    return out
