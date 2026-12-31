"""Gate 23B：地块弹窗花名本地 RapidOCR 读取。

点击地块后弹出的气泡框（`[图标] <花名> / 成长期 / 🕒 HH:MM:SS`）顶部即当前花名。
这里只负责裁剪 ROI → 本地 OCR → 标准名匹配，不读写数据库；识别结果交由
``digital_twin.reconcile_batch_replant`` / ``reconcile_plot_scan`` 原子同步到
``plot_twin_state``（未命中或置信度不足时保持原 crop_code）。
"""
from __future__ import annotations

from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from ..services import ocr_engine
from . import crop_names

# 气泡框在整帧中的归一化坐标（由遗留 popup_text 的 852×1920 区域 (80,800,790,1250)
# 换算而来，顶部一行是「图标 + 花名」；其余两行是成长期/倒计时）。
POPUP_NAME_BOX_NORM: tuple[float, float, float, float] = (0.12, 0.405, 0.88, 0.49)
# 一次识别失败（低置信/为空）时扩宽到整个气泡正文区域再读一次（仍只按花名匹配）
POPUP_NAME_WIDE_BOX_NORM: tuple[float, float, float, float] = (0.10, 0.405, 0.90, 0.56)
POPUP_NAME_MIN_CONFIDENCE = 0.85


def _to_pil_rgb(frame: Any) -> Image.Image | None:
    if frame is None:
        return None
    if isinstance(frame, Image.Image):
        return frame.convert("RGB")
    try:
        arr = np.asarray(frame)
    except Exception:  # noqa: BLE001
        return None
    if arr.size == 0 or arr.ndim < 2:
        return None
    if arr.ndim == 2:
        return Image.fromarray(arr.astype("uint8"), "L").convert("RGB")
    if arr.shape[2] == 4:
        arr = arr[:, :, :3]
    try:
        arr = cv2.cvtColor(arr.astype("uint8"), cv2.COLOR_BGR2RGB)
    except Exception:  # noqa: BLE001
        arr = arr.astype("uint8")
    return Image.fromarray(arr, "RGB")


def _crop_norm(frame: Image.Image, box: tuple[float, float, float, float]) -> Image.Image:
    width, height = frame.size
    left = max(0, min(width - 1, int(round(box[0] * width))))
    top = max(0, min(height - 1, int(round(box[1] * height))))
    right = max(left + 1, min(width, int(round(box[2] * width))))
    bottom = max(top + 1, min(height, int(round(box[3] * height))))
    return frame.crop((left, top, right, bottom))


def _variants(crop: Image.Image) -> list[tuple[str, Image.Image]]:
    """弹窗为米色/奶油底深色字：原图 3× 双三次放大 + 灰度自动对比度 3× 兜底。"""
    w = max(1, crop.width * 3)
    h = max(1, crop.height * 3)
    raw = crop.resize((w, h), Image.Resampling.BICUBIC)
    gray = ImageOps.autocontrast(crop.convert("L"), cutoff=1).resize(
        (w, h), Image.Resampling.BICUBIC).convert("RGB")
    return [("raw3x", raw), ("gray3x", gray)]


def read_popup_crop_name(runner: Any, frame: Any, *,
                         catalog: object = None,
                         min_confidence: float = POPUP_NAME_MIN_CONFIDENCE
                         ) -> dict[str, Any]:
    """读取地块弹窗顶部花名并匹配标准作物。

    返回 ``{"text","confidence","name","crop_code","score","exact","accepted","reason"}``：
    · accepted=True 仅当 OCR 置信度 >= ``min_confidence`` 且标准名匹配成功；
    · 未命中/低置信时 crop_code 为空串并给出 ``reason``（no_device / ocr_empty /
      low_confidence / no_match / unknown_crop），调用方据此保持原 crop_code。
    """
    empty: dict[str, Any] = {
        "text": "", "confidence": 0.0, "name": "", "crop_code": "",
        "score": 0.0, "exact": False, "accepted": False, "reason": "no_frame",
    }
    pil = _to_pil_rgb(frame)
    if pil is None:
        return empty
    device = ocr_engine.resolve_device(runner)
    if not (callable(getattr(device, "recognize", None))
            or callable(getattr(device, "recognize_detailed", None))):
        return {**empty, "reason": "no_device"}
    catalog_entries = None
    if catalog:
        catalog_entries = catalog
    valid_codes = None
    if catalog_entries:
        valid_codes = {
            (str(item.get("crop_code") if isinstance(item, dict) else item[0]) or "").strip().upper()
            for item in catalog_entries
        }
    best: dict[str, Any] = {**empty, "reason": "ocr_empty"}
    for stage, box in (("name", POPUP_NAME_BOX_NORM), ("wide", POPUP_NAME_WIDE_BOX_NORM)):
        crop = _crop_norm(pil, box)
        if crop.size[0] < 8 or crop.size[1] < 8:
            continue
        for variant_label, image in _variants(crop):
            try:
                # 真机实测：RapidOCR 仅识别模式（use_det=False）对含气泡底色的整行裁剪返回空，
                # 必须走完整检测+识别（single_line=False）再逐行匹配花名。
                detail = ocr_engine.recognize_for_device(
                    device, image, f"plot_popup_{stage}_{variant_label}", lang="chi_sim",
                    psm="7", whitelist=None, single_line=False)
            except Exception:  # noqa: BLE001 - 单变体识别失败继续兜底
                continue
            text = str(detail.get("text") or "").strip()
            try:
                confidence = float(detail.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            # 逐行匹配（完整检测模式返回多行，取最匹配花名那一行与它自己的置信度）
            candidates: list[tuple[str, float]] = [(text, confidence)]
            for line in detail.get("lines") or []:
                if not isinstance(line, dict):
                    continue
                line_text = str(line.get("text") or "").strip()
                if not line_text:
                    continue
                try:
                    line_conf = float(line.get("confidence") or 0.0)
                except (TypeError, ValueError):
                    line_conf = 0.0
                candidates.append((line_text, line_conf))
            matched: dict[str, Any] = {"crop_code": "", "name": "", "score": 0.0, "exact": False}
            matched_text = text
            matched_conf = confidence
            for candidate, cand_conf in candidates:
                result = crop_names.match_crop_name(candidate, catalog_entries)
                if float(result.get("score") or 0.0) > float(matched.get("score") or 0.0):
                    matched = result
                    matched_text = str(candidate or text).strip()
                    matched_conf = cand_conf
            if matched_conf > float(best.get("confidence") or 0.0) or (
                    matched.get("crop_code") and not best.get("accepted")):
                best = {
                    "text": matched_text or text, "confidence": round(matched_conf, 4),
                    "name": str(matched.get("name") or ""),
                    "crop_code": str(matched.get("crop_code") or ""),
                    "score": float(matched.get("score") or 0.0),
                    "exact": bool(matched.get("exact")),
                    "accepted": False, "reason": "ocr_empty",
                }
            if not text and not matched.get("crop_code"):
                continue
            if matched.get("crop_code") and matched_conf >= float(min_confidence):
                code = str(matched["crop_code"])
                if valid_codes is not None and code not in valid_codes:
                    best.update(accepted=False, reason="unknown_crop")
                    return best
                best.update(accepted=True, reason="")
                return best
            if text and not matched.get("crop_code"):
                best.update(reason="no_match")
            elif text:
                best.update(reason="low_confidence")
            elif not text:
                best.update(reason="ocr_empty")
    if not best.get("reason"):
        best["reason"] = "ocr_empty" if not best.get("text") else (
            "no_match" if not best.get("crop_code") else "low_confidence")
    best["accepted"] = False
    return best
