"""Gate 18A：管理员专属「自进化样本字典」API。

所有接口强制管理员权限；写操作做同源校验；图片通过服务层统一防路径穿越。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import db, security
from ..services import sample_autolearn, sample_registry
from . import deps
from .v1 import fail, ok

router = APIRouter(prefix="/api/v1/admin/samples")


def _admin(request: Request, *, write: bool = False) -> dict[str, Any]:
    user = deps.require_admin(request)
    if write:
        deps.browser_guard(request)
    return user


class SampleCreateIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(default="", max_length=64)
    category: str = Field(default="crop_seed", max_length=32)
    scope: str = Field(default="global", max_length=16)
    owner_user_id: int | None = None
    image_base64: str = ""
    threshold: float | None = None
    roi: Any = None
    roi_json: Any = None
    note: str = Field(default="", max_length=500)
    params: Any = None
    source: str = Field(default="manual", max_length=24)
    status: str = Field(default="active", max_length=16)
    ref_width: int = 0
    ref_height: int = 0
    device_fingerprint: str = Field(default="", max_length=128)
    screen_size: str = Field(default="", max_length=64)


class SamplePatchIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    category: str | None = None
    status: str | None = None
    threshold: Any = None
    roi: Any = None
    roi_json: Any = None
    note: str | None = None
    params: Any = None
    params_json: Any = None


class SampleImageIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    image_base64: str = ""


class SampleReviewIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: str = Field(default="", max_length=16)


class PolicyPatchIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    sample_auto_collect_enabled: Any = None
    sample_auto_promote_mode: Any = None
    sample_auto_promote_hits: Any = None
    farm_grid_model_beta_default: Any = None
    farm_vlm_assist_default: Any = None
    hetero_ledger_mode: Any = None
    hetero_convergence_minutes: Any = None
    # Gate 20B：自动种植执行引擎灰度（legacy | blueprint）
    farm_engine_mode: Any = None


def _meta() -> dict[str, Any]:
    return {
        "policy": sample_registry.get_policy(),
        "vlm": {**sample_registry.vlm_meta(), "quota": sample_autolearn.vlm_quota_state()},
        "crops": sample_registry.crops_meta(),
        "categories": [{"value": key, "label": sample_registry.CATEGORY_LABELS[key]}
                       for key in sample_registry.CATEGORIES],
        "scopes": [{"value": key, "label": sample_registry.SCOPE_LABELS[key]}
                   for key in sample_registry.SCOPES],
        "statuses": [{"value": key, "label": sample_registry.STATUS_LABELS[key]}
                     for key in sample_registry.STATUSES],
        "sources": [{"value": key, "label": sample_registry.SOURCE_LABELS[key]}
                    for key in sample_registry.SOURCES],
        "deleted_builtins": sample_registry.deleted_builtin_keys(),
    }


# ---------------------------------------------------------------- 列表 / 详情 / 图片

@router.get("")
async def list_samples(request: Request, category: str = "", scope: str = "",
                       status: str = "", q: str = "") -> JSONResponse:
    _admin(request)
    sample_registry.flush_counters()
    samples = sample_registry.list_samples(category=category, scope=scope,
                                           status=status, q=q)
    return ok(samples=samples, total=len(samples),
              kpi=sample_registry.kpi_counts(), meta=_meta())


@router.get("/policy")
async def get_policy(request: Request) -> JSONResponse:
    _admin(request)
    return ok(policy=sample_registry.get_policy(), vlm=sample_registry.vlm_meta())


@router.patch("/policy")
async def patch_policy(request: Request, body: PolicyPatchIn) -> JSONResponse:
    user = _admin(request, write=True)
    values = {key: value for key, value in body.model_dump(exclude_unset=True).items()
              if value is not None}
    try:
        policy = sample_registry.update_policy(values)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("sample.policy.save", actor_type="user", actor_id=int(user["id"]),
             detail=",".join(sorted(values)), ip=security.client_ip(request))
    return ok(policy=policy, vlm=sample_registry.vlm_meta())


@router.post("/restore-builtins")
async def restore_builtins(request: Request) -> JSONResponse:
    """Gate 18C：清空内置样本抑制列表并重新同步（恢复默认内置样本）。"""
    user = _admin(request, write=True)
    result = sample_registry.restore_builtin_defaults()
    db.audit("sample.restore_builtins", actor_type="user", actor_id=int(user["id"]),
             detail=f"builtin={result.get('builtin')} added={result.get('added')}",
             ip=security.client_ip(request))
    return ok(sync=result, samples=sample_registry.list_samples(),
              kpi=sample_registry.kpi_counts())


@router.get("/{sample_id}")
async def get_sample(request: Request, sample_id: int) -> JSONResponse:
    _admin(request)
    record = sample_registry.get_sample(sample_id)
    if record is None:
        return fail("样本不存在", 404)
    return ok(sample=sample_registry.sample_to_dict(record))


@router.get("/{sample_id}/image")
async def get_sample_image(request: Request, sample_id: int) -> Response:
    _admin(request)
    try:
        payload, mime = sample_registry.serve_sample_image(sample_id)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "msg": str(exc)}, status_code=404)
    except ValueError:
        return JSONResponse({"ok": False, "msg": "样本图片路径无效"}, status_code=404)
    return Response(content=payload, media_type=mime,
                    headers={"Cache-Control": "private, max-age=60"})


# ---------------------------------------------------------------- 上传 / 编辑 / 替换 / 转正 / 删除

@router.post("")
async def create_sample(request: Request, body: SampleCreateIn) -> JSONResponse:
    user = _admin(request, write=True)
    roi = body.roi_json if body.roi_json not in (None, "") else body.roi
    try:
        sample = sample_registry.create_or_replace_sample(
            category=body.category, name=body.name, image_base64=body.image_base64,
            scope=body.scope, owner_user_id=body.owner_user_id, status=body.status,
            source=body.source, threshold=body.threshold, roi=roi, note=body.note,
            params=body.params, ref_width=body.ref_width, ref_height=body.ref_height,
            device_fingerprint=body.device_fingerprint, screen_size=body.screen_size,
            created_by=int(user["id"]),
        )
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("sample.create", actor_type="user", actor_id=int(user["id"]),
             target=str(sample.get("id")), detail=f"{body.category}/{body.name}/{body.scope}",
             ip=security.client_ip(request))
    return ok(sample=sample, kpi=sample_registry.kpi_counts())


@router.patch("/{sample_id}")
async def patch_sample(request: Request, sample_id: int, body: SamplePatchIn) -> JSONResponse:
    user = _admin(request, write=True)
    fields = body.model_dump(exclude_unset=True)
    try:
        sample = sample_registry.update_sample(sample_id, fields)
    except FileNotFoundError:
        return fail("样本不存在", 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("sample.update", actor_type="user", actor_id=int(user["id"]),
             target=str(sample_id), detail=",".join(sorted(fields)),
             ip=security.client_ip(request))
    return ok(sample=sample, kpi=sample_registry.kpi_counts())


@router.post("/{sample_id}/image")
async def replace_sample_image(request: Request, sample_id: int,
                               body: SampleImageIn) -> JSONResponse:
    user = _admin(request, write=True)
    try:
        sample = sample_registry.replace_sample_image(
            sample_id, body.image_base64, actor_id=int(user["id"]))
    except FileNotFoundError:
        return fail("样本不存在", 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("sample.image", actor_type="user", actor_id=int(user["id"]),
             target=str(sample_id), detail=str(sample.get("id")),
             ip=security.client_ip(request))
    return ok(sample=sample, kpi=sample_registry.kpi_counts())


@router.post("/{sample_id}/promote")
async def promote_sample(request: Request, sample_id: int) -> JSONResponse:
    user = _admin(request, write=True)
    try:
        sample = sample_registry.promote_to_global(sample_id, actor_id=int(user["id"]))
    except FileNotFoundError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("sample.promote", actor_type="user", actor_id=int(user["id"]),
             target=str(sample_id), detail=str(sample.get("id")),
             ip=security.client_ip(request))
    return ok(sample=sample, kpi=sample_registry.kpi_counts())


@router.post("/{sample_id}/review")
async def review_sample(request: Request, sample_id: int, body: SampleReviewIn) -> JSONResponse:
    """Gate 18B：候选审核动作 —— promote 转正为全局 / device 仅设备生效 / reject 驳回清理。"""
    user = _admin(request, write=True)
    try:
        sample = sample_registry.review_candidate(
            sample_id, body.action, actor_id=int(user["id"]))
    except FileNotFoundError as exc:
        return fail(str(exc), 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit(f"sample.review.{body.action or 'unknown'}", actor_type="user",
             actor_id=int(user["id"]), target=str(sample_id),
             detail=f"{sample.get('category')}/{sample.get('name')}",
             ip=security.client_ip(request))
    return ok(sample=sample, kpi=sample_registry.kpi_counts())


@router.delete("/{sample_id}")
async def delete_sample(request: Request, sample_id: int) -> JSONResponse:
    user = _admin(request, write=True)
    try:
        sample = sample_registry.delete_sample(sample_id)
    except FileNotFoundError:
        return fail("样本不存在", 404)
    except ValueError as exc:
        return fail(str(exc), 400)
    db.audit("sample.delete", actor_type="user", actor_id=int(user["id"]),
             target=str(sample_id), detail=f"{sample.get('category')}/{sample.get('name')}",
             ip=security.client_ip(request))
    return ok(sample=sample, kpi=sample_registry.kpi_counts())
