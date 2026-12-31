"""Gate 21A：管理员数据驱动数字孪生底座 API。

全部接口强制管理员权限；写操作做同源校验；审计动作统一 `digital_twin.*` 前缀。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from .. import db, security
from ..farm_core import planting_strategy, plot_numbering
from ..services import digital_twin, game_profile, planting_policy
from . import deps
from .v1 import fail, ok

router = APIRouter(prefix="/api/v1/admin")


def _admin(request: Request, *, write: bool = False) -> dict[str, Any]:
    user = deps.require_admin(request)
    if write:
        deps.browser_guard(request)
    return user


class CropPatchIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    grow_minutes: Any = None
    is_unlocked: Any = None
    current_tier: Any = None
    harvested_qty: Any = None
    stage_tiers: Any = None
    stock_qty: Any = None
    reserve_min_qty: Any = None
    reserve_action: Any = None


class PlotPatchIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    user_id: Any = None
    is_unlocked: Any = None
    state: Any = None
    crop_code: Any = None
    planted_at: Any = None
    mature_at: Any = None
    data_source: Any = None
    last_verified_at: Any = None


class PlantingPolicyIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    mode: Any = None
    day_start: Any = None
    day_end: Any = None
    day_min_minutes: Any = None
    custom_plan: Any = None
    custom_plan_json: Any = None
    low_stock_action: Any = None
    batch_align_enabled: Any = None
    batch_align_max_wait_min: Any = None


class CropProgressIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    crop_code: Any = None
    current_tier: Any = None
    harvested_qty: Any = None
    stock_qty: Any = None
    reserve_min_qty: Any = None
    reserve_action: Any = None
    is_unlocked: Any = None


class ProfileSettingsIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    share_to_plaza: Any = None


class FancyPresetIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: Any = None
    custom_plan: Any = None
    custom_plan_json: Any = None
    plan: Any = None


def _numbering_meta() -> dict[str, Any]:
    return {
        "rows": plot_numbering.ROWS,
        "cols": plot_numbering.COLS,
        "plot_count": plot_numbering.PLOT_COUNT,
        "unlocked_plots": plot_numbering.UNLOCKED_PLOTS,
        "description": "1 号 = 最上方右侧顶点，按固定行列顺次递增，24 号 = 左下角最底格；21~24 号为未解锁排",
        "key_points": plot_numbering.direction_summary(),
    }


@router.get("/crops")
async def list_crops(request: Request) -> JSONResponse:
    _admin(request)
    crops = digital_twin.list_crops()
    summary = {
        "total": len(crops),
        "unlocked": sum(1 for item in crops if item["is_unlocked"]),
        "locked": sum(1 for item in crops if not item["is_unlocked"]),
        "coverage": {
            stage: sum(1 for item in crops if item["coverage"].get(stage))
            for stage in digital_twin.COVERAGE_STAGES
        },
    }
    return ok(crops=crops, total=len(crops), summary=summary,
              stages=[{"key": key, "label": digital_twin.COVERAGE_LABELS[key]}
                      for key in digital_twin.COVERAGE_STAGES])


@router.get("/crops/{crop_code}")
async def get_crop(request: Request, crop_code: str) -> JSONResponse:
    _admin(request)
    crop = digital_twin.get_crop(crop_code)
    if crop is None:
        return fail("作物不存在", 404)
    return ok(crop=crop)


@router.get("/crops/{crop_code}/icon")
async def get_crop_icon(request: Request, crop_code: str) -> Response:
    _admin(request)
    try:
        payload, mime = digital_twin.serve_crop_icon(crop_code)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "msg": str(exc)}, status_code=404)
    return Response(content=payload, media_type=mime,
                    headers={"Cache-Control": "private, max-age=3600"})


@router.put("/crops/{crop_code}")
async def update_crop(request: Request, crop_code: str, body: CropPatchIn) -> JSONResponse:
    user = _admin(request, write=True)
    fields = body.model_dump(exclude_unset=True)
    try:
        crop = digital_twin.update_crop(crop_code, fields)
    except FileNotFoundError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.crop.update", actor_type="user", actor_id=int(user["id"]),
             target=str(crop.get("crop_code") or crop_code),
             detail=",".join(sorted(fields)), ip=security.client_ip(request))
    return ok(crop=crop)


@router.get("/twin/plots")
async def list_plots(request: Request, user_id: int = 0) -> JSONResponse:
    user = _admin(request)
    target = int(user_id) if user_id else int(user["id"])
    try:
        plots = digital_twin.list_plots(target)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(plots=plots, total=len(plots), user_id=target,
              numbering=_numbering_meta(),
              summary={"unlocked": sum(1 for item in plots if item["is_unlocked"]),
                       "locked": sum(1 for item in plots if not item["is_unlocked"])})


@router.put("/twin/plots/{plot_no}")
async def update_plot(request: Request, plot_no: int,
                      body: PlotPatchIn) -> JSONResponse:
    user = _admin(request, write=True)
    fields = body.model_dump(exclude_unset=True)
    raw_user = fields.pop("user_id", None)
    if raw_user in (None, ""):
        target = int(user["id"])
    else:
        try:
            target = int(raw_user)
        except (TypeError, ValueError):
            return fail("用户 ID 必须是正整数", 400)
    try:
        plot = digital_twin.update_plot(target, plot_no, fields)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.plot.update", actor_type="user", actor_id=int(user["id"]),
             target=f"{target}:{plot_no}", detail=",".join(sorted(fields)),
             ip=security.client_ip(request))
    return ok(plot=plot, user_id=target)


@router.get("/theme-ui-assets")
async def list_theme_ui_assets(request: Request) -> JSONResponse:
    _admin(request)
    themes = digital_twin.list_ui_theme_assets()
    return ok(themes=themes, total=sum(int(theme["total"]) for theme in themes))


# ================================================================ Gate 21B：登录用户订单槽位孪生
orders_router = APIRouter(prefix="/api/v1/twin")


@orders_router.get("/orders")
async def my_order_slots(request: Request) -> JSONResponse:
    """当前登录用户自己的多槽位花园订单台账（含实时剩余秒数与下次合并唤醒时间）。"""
    user = deps.require_user(request)
    board = digital_twin.order_slot_board(int(user["id"]))
    return ok(**board)


@orders_router.get("/plots")
async def my_plots(request: Request) -> JSONResponse:
    """Gate 21C：当前登录用户的 1~24 号地块数字孪生台账（含实时剩余秒数与下次唤醒）。"""
    user = deps.require_user(request)
    board = digital_twin.plot_board(int(user["id"]))
    return ok(**board)


@orders_router.post("/plots/mark_sync")
async def mark_plots_sync(request: Request) -> JSONResponse:
    """Gate 21N：手动把当前用户全部已解锁地块标记为待同步（不唤醒手机，下轮进园全盘核对）。"""
    user = deps.require_user(request)
    deps.browser_guard(request)
    try:
        result = digital_twin.mark_plots_needs_sync(int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.plots.mark_sync", actor_type="user",
             actor_id=int(user["id"]), target=str(user["id"]),
             detail=f"plots={result.get('total', 0)}", ip=security.client_ip(request))
    return ok(**result)


# ================================================================ Gate 21E：用户智能种植策略
@orders_router.get("/crops/{crop_code}/icon")
async def my_crop_icon(request: Request, crop_code: str) -> Response:
    """登录用户可读的作物缩略图（拼积木画笔栏使用）。"""
    deps.require_user(request)
    try:
        payload, mime = digital_twin.serve_crop_icon(crop_code)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "msg": str(exc)}, status_code=404)
    return Response(content=payload, media_type=mime,
                    headers={"Cache-Control": "private, max-age=3600"})


@orders_router.get("/policy")
async def get_planting_policy(request: Request) -> JSONResponse:
    user = deps.require_user(request)
    try:
        state = planting_policy.policy_state(int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(**state)


@orders_router.put("/policy")
async def update_planting_policy(request: Request, body: PlantingPolicyIn) -> JSONResponse:
    user = deps.require_user(request)
    deps.browser_guard(request)
    fields = body.model_dump(exclude_unset=True)
    try:
        planting_policy.update_policy(int(user["id"]), fields)
        state = planting_policy.policy_state(int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    saved = state.get("policy") or {}
    db.audit("digital_twin.planting_policy.update", actor_type="user",
             actor_id=int(user["id"]), target=str(user["id"]),
             detail=f"mode={saved.get('mode')}",
             ip=security.client_ip(request))
    return ok(**state)


@orders_router.post("/policy/preview")
async def preview_planting_policy(request: Request, body: PlantingPolicyIn) -> JSONResponse:
    user = deps.require_user(request)
    fields = body.model_dump(exclude_unset=True)
    try:
        state = planting_policy.preview_policy_state(int(user["id"]), fields)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(**state)


# ================================================================ Gate 21F：游戏个人资料 + 作物进度校准
@orders_router.get("/profile")
async def get_game_profile(request: Request) -> JSONResponse:
    """当前登录用户的游戏个人资料（每日首次进园自动采集；无数据返回空占位结构）。"""
    user = deps.require_user(request)
    try:
        profile = game_profile.get_profile(int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    return ok(**profile)


@orders_router.put("/profile")
async def update_game_profile(request: Request, body: ProfileSettingsIn) -> JSONResponse:
    """Gate 21H：更新个人资料扩展设置（share_to_plaza 同步广场开关）。"""
    user = deps.require_user(request)
    deps.browser_guard(request)
    fields = body.model_dump(exclude_unset=True)
    try:
        profile = game_profile.update_profile_settings(int(user["id"]), fields)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.game_profile.update", actor_type="user",
             actor_id=int(user["id"]), target=str(user["id"]),
             detail=f"share_to_plaza={int(bool(profile.get('share_to_plaza')))}",
             ip=security.client_ip(request))
    return ok(**profile)


@orders_router.patch("/profile")
async def patch_game_profile(request: Request, body: ProfileSettingsIn) -> JSONResponse:
    """PATCH 别名（与 PUT /twin/profile 等价）。"""
    return await update_game_profile(request, body)


@orders_router.post("/profile/refresh")
async def refresh_game_profile(request: Request) -> JSONResponse:
    """手动标记「下次进园立即重采」：将 collected_day 置空触发下一轮采集。"""
    user = deps.require_user(request)
    deps.browser_guard(request)
    try:
        profile = game_profile.request_refresh(int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.game_profile.refresh", actor_type="user",
             actor_id=int(user["id"]), target=str(user["id"]),
             detail="collected_day=cleared", ip=security.client_ip(request))
    return ok(**profile)


@orders_router.put("/crop-progress")
async def update_crop_progress(request: Request, body: CropProgressIn) -> JSONResponse:
    """快捷校准已解锁作物的当前阶数 / 已培育朵数，让推荐方案的缺口测算与图鉴对齐。"""
    user = deps.require_user(request)
    deps.browser_guard(request)
    fields = body.model_dump(exclude_unset=True)
    try:
        crop = planting_policy.update_crop_progress(int(user["id"]), fields)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.crop_progress.update", actor_type="user",
             actor_id=int(user["id"]), target=str(crop.get("crop_code") or ""),
             detail=f"tier={crop.get('current_tier')},qty={crop.get('harvested_qty')}",
             ip=security.client_ip(request))
    return ok(crop=crop)

@orders_router.get("/crops")
async def my_crops(request: Request) -> JSONResponse:
    """Gate 21G：当前登录用户可读的作物目录（含实时库存 / 保底数量 / 当前阶数）。"""
    user = deps.require_user(request)
    try:
        policy = planting_policy.get_policy(int(user["id"]))
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    crops = planting_policy.crop_strategy_catalog()
    return ok(
        crops=crops,
        total=len(crops),
        low_stock_action=policy.get("low_stock_action") or "plant_first",
        low_stock_targets=planting_strategy.low_stock_targets(crops),
    )


@orders_router.put("/crops/{crop_code}")
async def update_my_crop(request: Request, crop_code: str,
                         body: CropProgressIn) -> JSONResponse:
    """Gate 21G：按作物编码校准进度 / 库存 / 保底（与 /crop-progress 等价）。"""
    user = deps.require_user(request)
    deps.browser_guard(request)
    fields = body.model_dump(exclude_unset=True)
    fields["crop_code"] = crop_code
    try:
        crop = planting_policy.update_crop_progress(int(user["id"]), fields)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.crop_progress.update", actor_type="user",
             actor_id=int(user["id"]), target=str(crop.get("crop_code") or ""),
             detail=f"tier={crop.get('current_tier')},qty={crop.get('harvested_qty')},"
                    f"stock={crop.get('stock_qty')},reserve={crop.get('reserve_min_qty')}",
             ip=security.client_ip(request))
    return ok(crop=crop)


# ================================================================ Gate 21L：花式种植自定义预置方案
@orders_router.get("/fancy-presets")
async def get_fancy_presets(request: Request) -> JSONResponse:
    user = deps.require_user(request)
    try:
        presets = planting_policy.list_fancy_presets(int(user["id"]))
    except (LookupError, ValueError) as exc:
        return fail(str(exc), 400)
    return ok(presets=presets, total=len(presets))


@orders_router.post("/fancy-presets")
async def create_fancy_preset(request: Request, body: FancyPresetIn) -> JSONResponse:
    user = deps.require_user(request)
    deps.browser_guard(request)
    fields = body.model_dump(exclude_unset=True)
    plan = fields.get("custom_plan", fields.get("custom_plan_json", fields.get("plan")))
    try:
        preset = planting_policy.save_fancy_preset(
            int(user["id"]), fields.get("name"), plan)
    except (LookupError, ValueError) as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.fancy_preset.save", actor_type="user",
             actor_id=int(user["id"]), target=str(preset.get("id") or ""),
             detail=f"name={preset.get('name')}", ip=security.client_ip(request))
    return ok(preset=preset)


@orders_router.delete("/fancy-presets/{preset_id}")
async def remove_fancy_preset(request: Request, preset_id: int) -> JSONResponse:
    user = deps.require_user(request)
    deps.browser_guard(request)
    try:
        removed = planting_policy.delete_fancy_preset(int(user["id"]), preset_id)
    except LookupError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("digital_twin.fancy_preset.delete", actor_type="user",
             actor_id=int(user["id"]), target=str(preset_id),
             detail=f"name={removed.get('name')}", ip=security.client_ip(request))
    return ok(**removed)


@orders_router.post("/fancy-presets/estimate")
async def estimate_fancy_preset(request: Request, body: FancyPresetIn) -> JSONResponse:
    user = deps.require_user(request)
    fields = body.model_dump(exclude_unset=True)
    plan = fields.get("custom_plan", fields.get("custom_plan_json", fields.get("plan")))
    try:
        estimate = planting_policy.estimate_fancy_plan(int(user["id"]), plan)
    except (LookupError, ValueError) as exc:
        return fail(str(exc), 400)
    return ok(estimate=estimate)
