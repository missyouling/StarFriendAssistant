"""校准相关接口：四角手动校准、作物图标采集、样本查看。

全部复用 main 分支原生算法（farm_board.manual_board_fit /
FarmVision.detect_grid / crops.save_template / saved_previews）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from .. import calibration, calibration_service, config, db, device_guard
from ..adapter import core
from . import deps
from .v1 import fail, ok

router = APIRouter(prefix="/api/v1/calibrate")


class CornersIn(BaseModel):
    session_id: str
    corners: list[list[float]] = Field(default_factory=list)


class CommitIn(BaseModel):
    session_id: str
    index: int = 0


class SeedIn(BaseModel):
    session_id: str
    x: float
    y: float
    crop: str


def _device(user_id: int) -> dict[str, Any] | None:
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0"
            " ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    return dict(row) if row else None


def _assets() -> Path:
    from ..adapter.core import farm_assets
    return farm_assets()


def _user_data(user_id: int) -> Path:
    path = config.get().data_dir / "users" / str(user_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _positions(user_id: int, device: dict[str, Any]):
    """取该用户 farm 页的 PagePositions（持久化在 /data/users/<id>）。"""
    from ..adapter.device import Device
    dev = Device(config.get().hdc_bin, config.get().ocr_bin,
                 address=f"127.0.0.1:{device['remote_port']}",
                 data_dir=_user_data(user_id), log=None)
    dev.connect()
    return dev, dev.page_positions("farm")


# ---------------------------------------------------------------- 四角校准

@router.post("/corners/begin")
async def corners_begin(request: Request):
    """截图并建立校准会话，返回带 base64 的图片供网页点选。"""
    user = deps.require_admin(request)
    device = _device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    try:
        with device_guard.debug_lease(user["id"], "手动标记四角"):
            dev, _ = _positions(user["id"], device)
            image = dev.screenshot("calibrate_corners")
            dev.close()
    except Exception as exc:  # noqa: BLE001
        return fail(f"截图失败：{type(exc).__name__}: {exc}", 502)
    session = calibration.create(user["id"], "corners", image)
    return ok(session_id=session.id,
              image=calibration.image_data_url(session),
              size=list(session.image_size),
              virtual=list(core.load("farm").VIRTUAL),
              hint="请按「上 → 右 → 下 → 左」点击四个角落地块的土面中心")


@router.post("/corners/fit")
async def corners_fit(request: Request, body: CornersIn):
    """四角 → main 原生 manual_board_fit → 编号预览图。"""
    user = deps.require_admin(request)
    try:
        session = calibration.get(body.session_id, user["id"])
        result = calibration_service.fit_corners(session, body.corners, _assets())
    except calibration.CalibrationError as exc:
        return fail(str(exc), 400)
    except Exception as exc:  # noqa: BLE001
        return fail(f"拟合失败：{type(exc).__name__}: {exc}", 500)
    return ok(**result)


@router.post("/corners/commit")
async def corners_commit(request: Request, body: CommitIn):
    """确认编号预览 → 写入持久化 confirmed_board（一次校准永久生效）。"""
    user = deps.require_admin(request)
    device = _device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    try:
        session = calibration.get(body.session_id, user["id"])
        result = calibration_service.commit_corners(session, body.index)
    except calibration.CalibrationError as exc:
        return fail(str(exc), 400)

    board = result["board"]
    try:
        with device_guard.debug_lease(user["id"], "保存四角校准"):
            dev, positions = _positions(user["id"], device)
            positions.save(confirmed_board=board)
            dev.close()
    except Exception as exc:  # noqa: BLE001
        return fail(f"写入校准失败：{type(exc).__name__}: {exc}", 500)
    calibration.drop(session.id)
    db.audit("farm.calibrate.corners", actor_type="user", actor_id=user["id"],
             detail=json.dumps(board))
    return ok(board=board, manual=True, note="已保存地块校准，后续任务直接使用")


# ---------------------------------------------------------------- 作物图标

@router.post("/seed/begin")
async def seed_begin(request: Request):
    """截取当前作物栏画面供网页点选。"""
    user = deps.require_admin(request)
    device = _device(user["id"])
    if device is None:
        return fail("尚未绑定设备", 404)
    try:
        with device_guard.debug_lease(user["id"], "采集播种图标"):
            dev, _ = _positions(user["id"], device)
            image = dev.screenshot("calibrate_seed")
            dev.close()
    except Exception as exc:  # noqa: BLE001
        return fail(f"截图失败：{type(exc).__name__}: {exc}", 502)
    session = calibration.create(user["id"], "seed", image)
    crops = core.load("crops")
    return ok(session_id=session.id,
              image=calibration.image_data_url(session),
              size=list(session.image_size),
              bar=list(crops.save_template.__defaults__[0]) if crops.save_template.__defaults__ else [],
              hint="请点击作物栏中目标作物的图标中心")


@router.post("/seed/save")
async def seed_save(request: Request, body: SeedIn):
    """调用 main 的 crops.save_template 保存样本。"""
    user = deps.require_admin(request)
    try:
        session = calibration.get(body.session_id, user["id"])
        result = calibration_service.capture_seed(
            session, body.x, body.y, body.crop,
            config.get().data_dir, _user_data(user["id"]))
    except calibration.CalibrationError as exc:
        return fail(str(exc), 400)
    except Exception as exc:  # noqa: BLE001
        return fail(f"保存失败：{type(exc).__name__}: {exc}", 500)
    calibration.drop(session.id)
    # Gate 20J：手动采集播种图标立即登记为当前用户 active 样本（优先级高于 builtin，热生效）
    sample_info: dict[str, Any] | None = None
    try:
        from ..services import sample_registry

        sample_info = sample_registry.register_captured_seed(
            int(user["id"]), body.crop, result.get("path"),
            click=result.get("click"), actor_id=int(user["id"]))
    except Exception as exc:  # noqa: BLE001 - 样本登记失败不回滚已保存的 legacy 图标
        result["sample_warning"] = f"样本登记失败（图标文件已保存）：{type(exc).__name__}: {exc}"[:200]
    if sample_info is not None:
        result["sample"] = sample_info
    db.audit("farm.calibrate.seed", actor_type="user", actor_id=user["id"],
             detail=body.crop)
    return ok(**result)


@router.get("/seed/status")
async def seed_status(request: Request):
    user = deps.require_admin(request)
    items = calibration_service.seed_status(
        Path(__file__).resolve().parents[1], _user_data(user["id"]))
    return ok(items=items)


# ---------------------------------------------------------------- 样本查看

@router.get("/previews")
async def previews(request: Request):
    """复用 main 的 saved_previews，列出已保存样本与框选。

    Gate 12A 修复：原实现直接把 `saved_previews.render(entry)` 返回的 PIL.Image
    对象塞进 items，既无法 JSON 序列化（500），也不含前端要的 pixels/title/group
    字段，导致「查看」永远打不开。现在统一转成 PNG base64 与标题/分组元数据。
    """
    import base64
    import io

    user = deps.require_admin(request)
    data = _user_data(user["id"])
    try:
        module = core.load("saved_previews")
        root = Path(__file__).resolve().parents[1]
        items = []
        for entry in module.entries(data, root):
            try:
                rendered = module.render(entry)
            except Exception:  # noqa: BLE001 - 单张坏图不影响整体
                continue
            if rendered is None:
                continue
            pixels = ""
            mime = "image/png"
            try:
                buf = io.BytesIO()
                rendered.save(buf, format="PNG")
                pixels = base64.b64encode(buf.getvalue()).decode("ascii")
            except Exception:  # noqa: BLE001 - 编码失败仍保留元数据条目
                pixels = ""
            items.append({
                "key": str(getattr(entry, "key", "")),
                "group": str(getattr(entry, "group", "")),
                "title": str(getattr(entry, "title", "")),
                "detail": str(getattr(entry, "detail", "")),
                "mime": mime,
                "pixels": pixels,
            })
    except Exception as exc:  # noqa: BLE001
        return fail(f"读取样本失败：{type(exc).__name__}: {exc}", 500)
    return ok(items=items, total=len(items))
