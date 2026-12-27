"""Gate 21D：数据驱动自动采样流水线（三阶段花朵真值标签 + 多主题 UI 候选）。

职责：
  · `detect_garden_theme`：复用 `farm_board.theme_background` 背景主色，稳定区分
    绿草（default_grass）/ 雪景亮白淡粉（winter_snow）/ 其他皮肤（theme_custom）；
  · `capture_twin_crop_stages`：按 1~24 号地块台账的 `server_planted` 真实生长进度
    裁取「幼苗 / 花苞 / 成熟」标准 PNG，登记 `crop_stage` 待审候选（同作物+阶段+主题去重）；
  · `capture_theme_ui_candidate`：非默认主题控件经回执确认后自动截片登记 `global_ui`
    待审候选；管理员审核转正时由 sample_registry 同步激活 `ui_theme_assets`。

约束：所有入库只走既有 `sample_registry` 审核转正闭环；单条失败隔离，不抛给种植主链路。
"""
from __future__ import annotations

import base64
import io
import json
from typing import Any

import numpy as np
from PIL import Image

from .. import db
from ..farm_core import farm_board, plot_numbering
from . import sample_registry

STAGE_LABELS = {"seedling": "幼苗", "bud": "花苞", "mature": "成熟"}
THEME_LABELS = {"default_grass": "草地", "winter_snow": "雪景", "theme_custom": "自定义"}
STAGE_PROGRESS_RANGES = {
    "seedling": (0.05, 0.30),
    "bud": (0.45, 0.85),
    "mature": (1.00, float("inf")),
}


def _field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _as_bgr_frame(frame: Any) -> np.ndarray | None:
    if frame is None:
        return None
    arr = np.asarray(frame)
    if arr.ndim == 2:
        arr = np.repeat(arr[:, :, None], 3, axis=2)
    if arr.ndim != 3 or arr.shape[2] < 3:
        return None
    if arr.shape[2] > 3:
        arr = arr[:, :, :3]
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr)


def _rgb_from_bgr(patch: np.ndarray) -> np.ndarray:
    return np.ascontiguousarray(patch[:, :, ::-1])


def _png_base64(patch_bgr: np.ndarray) -> tuple[str, int, int]:
    image = Image.fromarray(_rgb_from_bgr(patch_bgr))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    payload = base64.b64encode(buffer.getvalue()).decode("ascii")
    return payload, image.width, image.height


def _color_summary(patch_bgr: np.ndarray) -> dict[str, Any]:
    data = patch_bgr.reshape(-1, 3).astype(np.float32)
    rgb = data[:, ::-1]
    mean = rgb.mean(axis=0) if data.size else np.zeros(3, dtype=np.float32)
    std = rgb.std(axis=0) if data.size else np.zeros(3, dtype=np.float32)
    return {
        "mean_rgb": [round(float(value), 1) for value in mean],
        "std_rgb": [round(float(value), 1) for value in std],
        "samples": int(data.shape[0]),
    }


def detect_garden_theme(frame: Any, layout: Any) -> str:
    """按棋盘外围背景主色识别当前花园主题。"""
    bgr = _as_bgr_frame(frame)
    if bgr is None or layout is None:
        return "theme_custom"
    try:
        profile = farm_board.theme_background(bgr, layout)
    except Exception:  # noqa: BLE001 - 读取失败按未知主题
        profile = None
    if not isinstance(profile, dict) or not profile.get("bgr"):
        return "theme_custom"
    try:
        blue, green, red = (float(value) for value in profile["bgr"])
    except (TypeError, ValueError):
        return "theme_custom"
    high = max(blue, green, red)
    low = min(blue, green, red)
    saturation = 0.0 if high <= 0 else (high - low) / high * 255.0
    # 雪景：高亮白 / 淡粉雪地（低饱和 + 高明度）
    if high >= 198.0 and saturation <= 45.0:
        return "winter_snow"
    # 绿草：绿色通道显著主导
    if green >= 85.0 and green >= red * 1.25 and green >= blue * 1.25:
        return "default_grass"
    return "theme_custom"


def _stage_for_progress(progress: float) -> str:
    for stage, (low, high) in STAGE_PROGRESS_RANGES.items():
        if low <= progress <= high:
            return stage
    return ""


def _existing_stage_keys() -> set[tuple[str, str, str]]:
    rows = db.q(
        "SELECT params_json FROM sample_assets WHERE category = 'crop_stage'"
        " AND status IN ('active', 'candidate')")
    keys: set[tuple[str, str, str]] = set()
    for row in rows:
        try:
            params = json.loads(row.get("params_json") or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(params, dict):
            continue
        code = str(params.get("crop_code") or "").strip().upper()
        stage = str(params.get("stage") or "").strip().lower()
        theme = str(params.get("theme_id") or "").strip()
        if code and stage and theme:
            keys.add((code, stage, theme))
    return keys


def _crop_box(frame: np.ndarray, layout: Any, plot_no: int) -> tuple[int, int, int, int] | None:
    """按地块编号从格心向上包含完整花冠区域裁出矩形框。"""
    try:
        row, col = plot_numbering.plot_no_to_rc(int(plot_no))
        cx, cy = layout.point(row, col)
        dx = float(getattr(layout, "dx", 90.0) or 90.0)
        dy = float(getattr(layout, "dy", 42.0) or 42.0)
    except Exception:  # noqa: BLE001 - 非法地块/布局返回 None
        return None
    height, width = frame.shape[:2]
    half_w = max(22, int(round(dx * 0.48)))
    top = max(20, int(round(dy * 1.68)))
    bottom = max(12, int(round(dy * 0.48)))
    x0 = max(0, int(round(cx)) - half_w)
    x1 = min(width, int(round(cx)) + half_w)
    y0 = max(0, int(round(cy)) - top)
    y1 = min(height, int(round(cy)) + bottom)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    return x0, y0, x1, y1


def _stage_sample_name(crop_name: str, stage: str, theme_id: str) -> str:
    theme_label = THEME_LABELS.get(theme_id, theme_id or "通用")
    name = f"{crop_name} · {STAGE_LABELS.get(stage, stage)} · {theme_label}"
    return name[:64]


def _enabled() -> bool:
    try:
        return bool(sample_registry.get_policy().get("sample_auto_collect_enabled", True))
    except Exception:  # noqa: BLE001 - 策略读取失败按关闭处理
        return False


def capture_twin_crop_stages(frame: Any, layout: Any, plots: Any, crops_by_code: Any,
                             theme_id: str, now: float, *, user_id: int = 0,
                             overlay: bool = False) -> dict[str, Any]:
    """Gate 21D：按台账真实生长进度自动采「幼苗 / 花苞 / 成熟」三阶段真值样本。

    - 仅处理已解锁 + `data_source == 'server_planted'` + `crop_code` 非空的格；
    - 进度 p=(now-planted_at)/(mature_at-planted_at)：幼苗 0.05~0.30、
      花苞 0.45~0.85、成熟 >=1.00（收获前净帧）；
    - 同 `(crop_code, stage, theme_id)` 已有 active/candidate 样本直接跳过；
    - 单格写盘/入库异常记录到 `errors`，不中断其余格，也不向种植主链抛异常。
    """
    theme = str(theme_id or "").strip() or "theme_custom"
    result: dict[str, Any] = {
        "theme_id": theme,
        "enabled": True,
        "overlay": bool(overlay),
        "captured": [],
        "captured_count": 0,
        "skipped_existing": 0,
        "skipped": [],
        "errors": [],
    }
    if not _enabled():
        result["enabled"] = False
        result["skipped"].append({"plot_no": 0, "stage": "", "reason": "auto_collect_disabled"})
        return result
    if overlay:
        result["skipped"].append({"plot_no": 0, "stage": "", "reason": "overlay"})
        return result
    bgr = _as_bgr_frame(frame)
    if bgr is None or layout is None:
        result["errors"].append("invalid_frame_or_layout")
        return result
    uid = int(user_id or 0)
    if uid <= 0:
        for plot in plots or []:
            owner = _field(plot, "user_id", 0)
            try:
                uid = int(owner or 0)
            except (TypeError, ValueError):
                uid = 0
            if uid > 0:
                break
    if uid <= 0:
        result["errors"].append("missing_user_id")
        return result
    crop_lookup = crops_by_code if isinstance(crops_by_code, dict) else {}
    existing = _existing_stage_keys()
    height, width = bgr.shape[:2]

    for plot in sorted(plots or [], key=lambda item: int(_field(item, "plot_no", 0) or 0)):
        plot_no = int(_field(plot, "plot_no", 0) or 0)
        if plot_no <= 0:
            continue
        if not _field(plot, "is_unlocked", False):
            continue
        if str(_field(plot, "data_source", "") or "") != "server_planted":
            continue
        crop_code = str(_field(plot, "crop_code", "") or "").strip().upper()
        if not crop_code:
            continue
        planted_at = _field(plot, "planted_at")
        mature_at = _field(plot, "mature_at")
        if planted_at is None or mature_at is None:
            result["skipped"].append(
                {"plot_no": plot_no, "stage": "", "reason": "missing_timestamps"})
            continue
        try:
            span = float(mature_at) - float(planted_at)
            if span <= 0:
                raise ValueError("invalid span")
            progress = (float(now) - float(planted_at)) / span
            stage = _stage_for_progress(progress)
            if not stage:
                result["skipped"].append(
                    {"plot_no": plot_no, "stage": "", "reason": "progress_gap",
                     "progress_ratio": round(progress, 4)})
                continue
            key = (crop_code, stage, theme)
            if key in existing:
                result["skipped_existing"] += 1
                result["skipped"].append(
                    {"plot_no": plot_no, "stage": stage, "reason": "already_exists"})
                continue
            crop_meta = crop_lookup.get(crop_code) or {}
            if isinstance(crop_meta, dict):
                crop_name = str(crop_meta.get("name") or crop_code)
            else:
                crop_name = str(crop_meta or crop_code)
            box = _crop_box(bgr, layout, plot_no)
            if box is None:
                result["skipped"].append(
                    {"plot_no": plot_no, "stage": stage, "reason": "invalid_crop_box"})
                continue
            x0, y0, x1, y1 = box
            patch = bgr[y0:y1, x0:x1]
            payload, patch_w, patch_h = _png_base64(patch)
            roi = [round(x0 / width, 4), round(y0 / height, 4),
                   round(x1 / width, 4), round(y1 / height, 4)]
            params = {
                "crop_code": crop_code,
                "crop_name": crop_name,
                "stage": stage,
                "theme_id": theme,
                "plot_no": plot_no,
                "progress_ratio": round(progress, 4),
                "source": "twin_auto",
                "color_summary": _color_summary(patch),
                "crop_box": [x0, y0, x1, y1],
            }
            record = sample_registry.register_auto_candidate(
                category="crop_stage",
                name=_stage_sample_name(crop_name, stage, theme),
                image_base64="data:image/png;base64," + payload,
                source="capture",
                user_id=uid,
                threshold=None,
                roi=roi,
                params=params,
                ref_width=width,
                ref_height=height,
                note=(f"三阶段真值自动采样（地块 {plot_no}，进度 {progress:.3f}，主题 {theme}）"),
                dedupe=False,
            )
            if record is None:
                result["errors"].append(f"plot_{plot_no}_register_none")
                continue
            record["width"] = int(record.get("width") or patch_w)
            record["height"] = int(record.get("height") or patch_h)
            existing.add(key)
            result["captured"].append(record)
            result["captured_count"] += 1
        except Exception as exc:  # noqa: BLE001 - 单格自动采样异常隔离
            result["errors"].append(f"plot_{plot_no}:{type(exc).__name__}:{exc}")
    return result


def _theme_ui_exists(theme_id: str, control_key: str) -> bool:
    rows = db.q(
        "SELECT params_json FROM sample_assets WHERE category = 'global_ui'"
        " AND status IN ('active', 'candidate')")
    for row in rows:
        try:
            params = json.loads(row.get("params_json") or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(params, dict):
            continue
        if (str(params.get("theme_id") or "").strip() == theme_id
                and str(params.get("control_key") or "").strip() == control_key):
            return True
    # 内置双主题占位行（与 default_grass 共用同一资源路径）不算专属主题样本；
    # 仅当管理员/审核流写入了独立资源路径且启用时才视为已有主题样本。
    row = db.q1(
        "SELECT enabled, asset_path FROM ui_theme_assets WHERE theme_id = ? AND control_key = ?",
        (theme_id, control_key))
    if row is None:
        return False
    default_row = db.q1(
        "SELECT asset_path FROM ui_theme_assets WHERE theme_id = 'default_grass'"
        " AND control_key = ?", (control_key,))
    default_path = str(default_row["asset_path"] or "") if default_row is not None else ""
    asset_path = str(row["asset_path"] or "")
    return bool(int(row["enabled"] or 0) == 1 and asset_path and asset_path != default_path)


def capture_theme_ui_candidate(frame: Any, theme_id: str, control_key: str, bbox: Any,
                               score: Any, *, user_id: int = 0,
                               confirmed: bool = True) -> dict[str, Any]:
    """Gate 21D：非默认主题控件命中且回执确认后，自动截片登记 `global_ui` 待审候选。"""
    theme = str(theme_id or "").strip()
    key = str(control_key or "").strip()
    result: dict[str, Any] = {
        "theme_id": theme,
        "control_key": key,
        "score": float(score) if isinstance(score, int | float) and not isinstance(score, bool)
        else 0.0,
        "captured": False,
        "sample": None,
        "sample_id": None,
        "reason": "",
    }
    if not theme or theme == "default_grass":
        result["reason"] = "default_theme"
        return result
    if not key:
        result["reason"] = "missing_control_key"
        return result
    if not confirmed:
        result["reason"] = "receipt_not_confirmed"
        return result
    if not _enabled():
        result["reason"] = "auto_collect_disabled"
        return result
    bgr = _as_bgr_frame(frame)
    if bgr is None:
        result["reason"] = "invalid_frame"
        return result
    try:
        if not hasattr(bbox, "__len__") or len(bbox) != 4:
            raise ValueError("bbox length")
        x0, y0, x1, y1 = (int(round(float(value))) for value in bbox)
    except (TypeError, ValueError):
        result["reason"] = "invalid_bbox"
        return result
    height, width = bgr.shape[:2]
    x0 = max(0, min(width, x0))
    x1 = max(0, min(width, x1))
    y0 = max(0, min(height, y0))
    y1 = max(0, min(height, y1))
    if x1 - x0 < 8 or y1 - y0 < 8:
        result["reason"] = "bbox_too_small"
        return result
    if _theme_ui_exists(theme, key):
        result["reason"] = "already_exists"
        return result
    uid = int(user_id or 0)
    if uid <= 0:
        result["reason"] = "missing_user_id"
        return result
    try:
        from . import digital_twin
        if not digital_twin.valid_ui_control(key):
            result["reason"] = "unsupported_control"
            return result
        control_label = digital_twin.ui_control_label(key)
    except Exception:  # noqa: BLE001 - 控件校验失败按未确认处理
        result["reason"] = "unsupported_control"
        return result
    theme_label = THEME_LABELS.get(theme, theme)
    name = f"{theme_label} · {control_label}"[:64]
    patch = bgr[y0:y1, x0:x1]
    payload, patch_w, patch_h = _png_base64(patch)
    roi = [round(x0 / width, 4), round(y0 / height, 4),
           round(x1 / width, 4), round(y1 / height, 4)]
    score_value = result["score"]
    threshold = round(score_value, 4) if 0.0 < score_value <= 1.0 else None
    params = {
        "theme_id": theme,
        "control_key": key,
        "control_label": control_label,
        "score": score_value,
        "source": "twin_auto",
        "origin": "theme_ui_capture",
        "color_summary": _color_summary(patch),
    }
    try:
        record = sample_registry.register_auto_candidate(
            category="global_ui",
            name=name,
            image_base64="data:image/png;base64," + payload,
            source="capture",
            user_id=uid,
            threshold=threshold,
            roi=roi,
            params=params,
            ref_width=width,
            ref_height=height,
            note="多主题 UI 自动补采（控件命中 + 正向操作回执确认）",
            dedupe=False,
        )
    except Exception as exc:  # noqa: BLE001 - 自动采样失败不阻断主流程
        result["reason"] = f"error:{type(exc).__name__}"
        return result
    if record is None:
        result["reason"] = "register_none"
        return result
    result.update({
        "captured": True,
        "sample": record,
        "sample_id": int(record.get("id") or 0),
        "reason": "captured",
    })
    return result
