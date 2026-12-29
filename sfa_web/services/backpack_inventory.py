"""Gate 21L/21M：背包实时库存 4 小时顺路校准（DB v27 `backpack_synced_at` / `stock_dirty`）。

真机 1280×2832 坐标系下：
  · 花园主页右下角（图鉴与好友之间）点击「背包」图标 → 打开「我的背包 → 我的花朵」
    4 列花朵网格，每格右下角显示实时库存数字（可能含千分位逗号，如 `2,409` / `1,039`）；
  · 按花种顺序（crop_catalog.sort_order）映射每个格子，数字 ROI 裁剪 2× 放大 + 高对比度
    二值化后 OCR，仅数字与千分位逗号白名单清洗并批量写回 `crop_catalog.stock_qty`；
  · 单格 OCR 为空/解析失败保留原值（严禁覆写为 0），日志输出校准摘要（更新/跳过/最大差值）；
  · 触发条件：距上次成功校准 ≥ 4 小时（例行顺路）或 `stock_dirty=1` 且距上次成功 ≥ 15 分钟；
    失败后 15 分钟内不重复打扰；`force=True` 用于低库存保底接管前的即时真值复核；
  · 已解锁超过 16 种时，轻微上滑补采后两行（最多 24 格）；识别异常只记录温和诊断日志并
    安全关闭面板，绝不阻塞主种植循环；FarmStopped / InterruptedError 原样上抛。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .. import db
from . import game_profile as gp

REF_W, REF_H = gp.REF_W, gp.REF_H

# Gate 21N-fix：底栏「背包」入口自适应定位（花园主页最底端 图鉴 / 背包 / 好友）
# 搜索区域归一化比例（x ∈ [0.50W, 0.95W], y ∈ [0.84H, 0.98H]）与兜底归一化中心 (0.75W, 0.90H)
BACKPACK_BAR_REGION_RATIO = (0.50, 0.84, 0.95, 0.98)
BACKPACK_FALLBACK_RATIO = (0.75, 0.90)
BACKPACK_TEMPLATE_REF = (630.0, 1422.0)
BACKPACK_TEMPLATE_THRESHOLD = 0.80
BACKPACK_TEMPLATE_SCALES = (1.0, 0.95, 1.05, 0.9, 1.1)
BACKPACK_TEMPLATE_ASSETS = ("orders/backpack.png", "farm/backpack.png", "backpack.png")
# OCR 命中「背包」文字后，图标中心位于文字框上方约 2.4% 屏高（1280×2832 ≈ 68px）
BACKPACK_OCR_ICON_OFFSET_RATIO = 0.024
# 点击后与花园帧差 < 5.0 判定疑似点空：图标中心上移 35px 重试 1 次
BACKPACK_CLICK_MIN_DELTA = 5.0
BACKPACK_RETRY_UP_PX = 35
# 兼容旧常量：仍保留参考坐标供覆盖/文档引用；实际点击走 locate_backpack_entry 自适应结果
BACKPACK_BUTTON = (823, 2402)
# Gate 21N-fix2：按实机 1280×2832 面板几何修正标题/标签 ROI（纯白字亮青蓝底）
BACKPACK_TITLE_BOX_RATIO = (0.22, 0.145, 0.78, 0.205)
BACKPACK_TAB_BOX_RATIO = (0.08, 0.235, 0.92, 0.290)
BACKPACK_TITLE_BOX = (
    int(round(BACKPACK_TITLE_BOX_RATIO[0] * REF_W)),
    int(round(BACKPACK_TITLE_BOX_RATIO[1] * REF_H)),
    int(round(BACKPACK_TITLE_BOX_RATIO[2] * REF_W)),
    int(round(BACKPACK_TITLE_BOX_RATIO[3] * REF_H)),
)
BACKPACK_TAB_BOX = (
    int(round(BACKPACK_TAB_BOX_RATIO[0] * REF_W)),
    int(round(BACKPACK_TAB_BOX_RATIO[1] * REF_H)),
    int(round(BACKPACK_TAB_BOX_RATIO[2] * REF_W)),
    int(round(BACKPACK_TAB_BOX_RATIO[3] * REF_H)),
)
# 纯白高光文字掩码参数（HSV 等价：高亮度低饱和度提取白字 → 黑字白底）
BACKPACK_WHITE_V_MIN = 210
BACKPACK_WHITE_S_MAX = 75
BACKPACK_WHITE_LOOSE_V_MIN = 190
BACKPACK_WHITE_LOOSE_S_MAX = 95
# 辅助验证：帧差显著 + 4×4 卡片网格 / 关闭按钮 × 特征
BACKPACK_PANEL_AUX_DELTA_MIN = 30.0
BACKPACK_CLOSE = (92, 212)
# Gate 21N：点击入口后等待面板弹出稳定的时间（1.2~1.5 秒）与二次确认补等
BACKPACK_SETTLE_SECONDS = 1.4
BACKPACK_SETTLE_RETRY_SECONDS = 0.6
BACKPACK_PANEL_KEYWORDS = ("我的背包", "背包", "我的花朵", "拥有道具")
GRID_X0, GRID_Y0 = 84, 430
GRID_COLS = 4
CELL_W = 278
CELL_H = 438
VISIBLE_ROWS = 4
MAX_SLOTS = 24
# 每格右下角库存数字区域（相对格子比例）
NUM_BOX_REL = (0.52, 0.70, 0.97, 0.94)
SWIPE_FROM = (640, 1960)
SWIPE_TO = (640, 760)
OCR_PREFIX = "bp"
ASSET_ROOT = Path(__file__).resolve().parents[1] / "assets"
# Gate 21M：例行 4 小时顺路校准；库存脏时距上次成功 ≥ 15 分钟顺路复核；失败 15 分钟内不重复
BACKPACK_SYNC_INTERVAL_SECONDS = 4 * 3600
BACKPACK_DIRTY_RETRY_SECONDS = 15 * 60
BACKPACK_FAILURE_THROTTLE_SECONDS = 15 * 60


# ================================================================ 纯解析函数（离线单测）
def clean_stock_text(text: Any) -> str:
    raw = str(text or "")
    return raw.replace("，", ",").replace(" ", "").replace("\u3000", "").strip()


def parse_stock_number(text: Any) -> int | None:
    """清洗 OCR 库存文本：`2,409` → 2409，`1,039` → 1039，`13,317朵` → 13317。

    仅接受 0~10,000,000 的整数；解析不到或明显噪声返回 None。
    """
    raw = clean_stock_text(text)
    if not raw:
        return None
    m = re.search(r"\d{1,3}(?:,\d{3})+", raw)
    value: int | None = None
    if m:
        value = int(m.group(0).replace(",", ""))
    else:
        m = re.search(r"\d+", raw)
        if m:
            value = int(m.group(0))
    if value is None or value < 0 or value > 10_000_000:
        return None
    return value


def parse_stock_grid(texts: list[Any], *, start_index: int = 0) -> dict[int, int]:
    """把按行列顺序排列的每格 OCR 文本解析为 {crop_index: stock_qty}（跳过未识别格）。"""
    out: dict[int, int] = {}
    for offset, text in enumerate(texts):
        value = parse_stock_number(text)
        if value is not None:
            out[start_index + offset] = value
    return out


# ================================================================ 日期与 DB
def _require_user(user_id: Any) -> int:
    if isinstance(user_id, bool):
        raise ValueError("用户 ID 必须是正整数")
    try:
        uid = int(user_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("用户 ID 必须是正整数") from exc
    if uid <= 0:
        raise ValueError("用户 ID 必须是正整数")
    if db.q1("SELECT id FROM users WHERE id = ?", (uid,)) is None:
        raise LookupError("用户不存在")
    return uid


def unlocked_crop_codes() -> list[str]:
    rows = db.q(
        "SELECT crop_code FROM crop_catalog WHERE is_unlocked = 1"
        " ORDER BY sort_order, crop_code")
    return [str(row["crop_code"]) for row in rows]


def backpack_synced_day(user_id: int) -> str:
    uid = _require_user(user_id)
    row = db.q1("SELECT backpack_synced_date FROM user_game_profile WHERE user_id = ?",
                (uid,))
    return str((row or {}).get("backpack_synced_date") or "")


def last_calibrated_at(user_id: int) -> int:
    """最近一次背包库存校准成功的时间戳（无记录返回 0）。"""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return 0
    if uid <= 0:
        return 0
    row = db.q1("SELECT backpack_synced_at FROM user_game_profile WHERE user_id = ?",
                (uid,)) or {}
    return int(row.get("backpack_synced_at") or 0)


def _now_timestamp(now: Any = None) -> int:
    if isinstance(now, bool):
        return int(db.now())
    if isinstance(now, int | float):
        return int(now)
    return int(db.now())


def _ensure_profile_row(uid: int, stamp: int) -> None:
    if db.q1("SELECT user_id FROM user_game_profile WHERE user_id = ?", (uid,)) is None:
        db.ex(
            "INSERT INTO user_game_profile(user_id, collected_day, updated_at)"
            " VALUES (?, '', ?)", (uid, stamp))


def mark_backpack_synced(user_id: int, *, day: str, now: Any = None) -> None:
    """记录一次背包采集尝试（兼容旧调用；同时刷新尝试时间与旧日期字段）。"""
    uid = _require_user(user_id)
    stamp = _now_timestamp(now)
    _ensure_profile_row(uid, stamp)
    db.ex(
        "UPDATE user_game_profile SET backpack_synced_date = ?, backpack_attempt_at = ?,"
        " updated_at = ? WHERE user_id = ?", (day, stamp, stamp, uid))


def _mark_attempt(uid: int, *, day: str, stamp: int) -> None:
    _ensure_profile_row(uid, stamp)
    db.ex(
        "UPDATE user_game_profile SET backpack_synced_date = ?, backpack_attempt_at = ?,"
        " updated_at = ? WHERE user_id = ?", (day, stamp, stamp, uid))


def _mark_calibrated(uid: int, *, day: str, stamp: int) -> None:
    _ensure_profile_row(uid, stamp)
    db.ex(
        "UPDATE user_game_profile SET backpack_synced_date = ?, backpack_synced_at = ?,"
        " backpack_attempt_at = ?, stock_dirty = 0, stock_dirty_reason = '',"
        " updated_at = ? WHERE user_id = ?", (day, stamp, stamp, stamp, uid))


def save_backpack_stock(user_id: int, stocks: dict[str, int], *, day: str,
                        now: Any = None, skipped: int = 0) -> dict[str, Any]:
    """批量写回 crop_catalog.stock_qty（仅覆盖本次成功识别的格），并记录成功校准。

    · 未识别格不写入，绝不把空/失败写成 0；
    · 返回 updated / count / skipped / max_diff（最大库存差值）供日志摘要。
    """
    uid = _require_user(user_id)
    stamp = _now_timestamp(now)
    updated: dict[str, int] = {}
    max_diff = 0
    for raw_code, raw_qty in (stocks or {}).items():
        code = str(raw_code or "").strip().upper()
        if not code:
            continue
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError):
            continue
        if qty < 0 or qty > 10_000_000:
            continue
        row = db.q1("SELECT crop_code, stock_qty FROM crop_catalog WHERE crop_code = ?", (code,))
        if row is None:
            continue
        before = int(row.get("stock_qty") or 0)
        max_diff = max(max_diff, abs(qty - before))
        db.ex(
            "UPDATE crop_catalog SET stock_qty = ?, updated_at = ? WHERE crop_code = ?",
            (qty, stamp, code))
        updated[code] = qty
    _mark_calibrated(uid, day=day, stamp=stamp)
    return {"updated": updated, "count": len(updated), "day": day,
            "skipped": max(0, int(skipped)), "max_diff": max_diff}


# ================================================================ 图像裁剪与 OCR
def _cell_number_box(row: int, col: int) -> tuple[int, int, int, int]:
    x = GRID_X0 + col * CELL_W
    y = GRID_Y0 + row * CELL_H
    rx0, ry0, rx1, ry1 = NUM_BOX_REL
    box = (x + round(CELL_W * rx0), y + round(CELL_H * ry0),
           x + round(CELL_W * rx1), y + round(CELL_H * ry1))
    return (max(0, box[0]), max(0, box[1]),
            min(REF_W, box[2]), min(REF_H, box[3]))


def prepare_stock_number_image(crop: Image.Image) -> Image.Image:
    """Gate 21M：数字 ROI 2× 放大 + 高对比度二值化（白字黑描边 → 白底黑字）。"""
    gray = crop.convert("L")
    width, height = gray.size
    scaled = gray.resize((max(1, width * 2), max(1, height * 2)),
                         Image.Resampling.LANCZOS)
    high = ImageOps.autocontrast(scaled)
    binary = high.point(lambda value: 0 if value >= 150 else 255)
    return ImageOps.expand(binary, border=12, fill=255)


def prepare_stock_number_image_alt(crop: Image.Image) -> Image.Image:
    """备用变体：2× 放大 + 反相高对比度（适配描边偏暗 / 卡底色偏浅）。"""
    gray = crop.convert("L")
    width, height = gray.size
    scaled = gray.resize((max(1, width * 2), max(1, height * 2)),
                         Image.Resampling.LANCZOS)
    inverted = ImageOps.invert(ImageOps.autocontrast(scaled))
    binary = inverted.point(lambda value: 0 if value >= 150 else 255)
    return ImageOps.expand(binary, border=12, fill=255)


def _ocr_stock_cell(runner: Any, frame: Image.Image, row: int, col: int) -> str:
    box = _cell_number_box(row, col)
    crop = frame.crop(box)
    variants = [prepare_stock_number_image(crop)]
    first_text = ""
    for index, image in enumerate(() if first_text and parse_stock_number(first_text) is not None
                                  else (variants[0], prepare_stock_number_image_alt(crop))):
        try:
            text = gp._recognize(
                runner, image, f"{OCR_PREFIX}_stock_{row}_{col}", psm="7", lang=gp.ENG,
                whitelist="0123456789,")
        except Exception as exc:  # noqa: BLE001
            if gp._is_stop_signal(exc):
                raise
            return first_text
        if index == 0:
            first_text = str(text or "")
        if parse_stock_number(text) is not None:
            return str(text or "")
    return first_text


def _read_rows(runner: Any, frame: Image.Image, rows: range) -> list[str]:
    out: list[str] = []
    for row in rows:
        for col in range(GRID_COLS):
            out.append(_ocr_stock_cell(runner, frame, row, col))
    return out


def prepare_white_text_mask(crop: Image.Image, *, v_min: int = BACKPACK_WHITE_V_MIN,
                           s_max: int = BACKPACK_WHITE_S_MAX,
                           scale: int = 2) -> Image.Image:
    """Gate 21N-fix2：纯白高光文字掩码（白字青底 → 黑字白底），2× 放大后供 chi_sim OCR。

    HSV 等价判定：V = max(R,G,B) >= v_min 且 S = (max-min)*255/max <= s_max。
    亮青蓝底饱和度远高于白字，只保留近白高光像素并转为黑字白底。
    """
    import numpy as np

    rgb = np.asarray(crop.convert("RGB")).astype(np.int32)
    v = rgb.max(axis=2)
    mn = rgb.min(axis=2)
    sat = np.where(v > 0, (v - mn) * 255 // np.maximum(v, 1), 0)
    mask = (v >= int(v_min)) & (sat <= int(s_max))
    out = np.where(mask, 0, 255).astype(np.uint8)
    img = Image.fromarray(out, mode="L")
    width = max(1, int(crop.width) * max(1, int(scale)))
    height = max(1, int(crop.height) * max(1, int(scale)))
    img = img.resize((width, height), Image.Resampling.LANCZOS)
    return ImageOps.expand(img, border=16, fill=255)


def _backpack_panel_structure(frame: Image.Image) -> dict[str, Any]:
    """Gate 21N-fix2：辅助面板结构特征——关闭按钮 × 或 4×4 卡片网格。"""
    try:
        import numpy as np

        arr = np.asarray(frame.convert("RGB")).astype(np.int32)
        height, width = arr.shape[:2]
        if height < 100 or width < 100:
            return {"ok": False, "close": False, "grid": False}
        gray = (arr[:, :, 0] * 299 + arr[:, :, 1] * 587 + arr[:, :, 2] * 114) // 1000
        # 1) 关闭按钮 ×：面板左上角区域（参考坐标 BACKPACK_CLOSE 附近）存在高对比边缘/白字
        cx0, cx1 = max(0, int(0.04 * width)), min(width, int(0.12 * width))
        cy0, cy1 = max(0, int(0.055 * height)), min(height, int(0.12 * height))
        close_region = gray[cy0:cy1, cx0:cx1]
        close_ok = False
        if close_region.size:
            close_std = float(close_region.std())
            edge_mean = float(np.abs(np.diff(close_region.astype(np.float32), axis=1)).mean()) \
                if close_region.shape[1] > 1 else 0.0
            rgb_close = arr[cy0:cy1, cx0:cx1]
            v_c = rgb_close.max(axis=2)
            mn_c = rgb_close.min(axis=2)
            sat_c = np.where(v_c > 0, (v_c - mn_c) * 255 // np.maximum(v_c, 1), 0)
            white_pixels = int(((v_c >= 200) & (sat_c <= 80)).sum())
            close_ok = bool(close_std >= 10.0 and (white_pixels >= 20 or edge_mean >= 3.0))
        # 2) 4×4 卡片网格：面板主体亮底且 16 格中多数含图像/文字纹理（标准差）
        mx0, mx1 = int(0.03 * width), int(0.97 * width)
        my0, my1 = int(0.18 * height), int(0.84 * height)
        main = gray[my0:my1, mx0:mx1]
        grid_ok = False
        if main.size:
            bright_ratio = float((main >= 120).mean())
            rows, cols = 4, 4
            cell_h = main.shape[0] // rows
            cell_w = main.shape[1] // cols
            if cell_h >= 4 and cell_w >= 4:
                textured = 0
                for row in range(rows):
                    for col in range(cols):
                        cell = main[row * cell_h:(row + 1) * cell_h,
                                    col * cell_w:(col + 1) * cell_w]
                        if float(cell.std()) >= 8.0:
                            textured += 1
                grid_ok = bool(bright_ratio >= 0.35 and textured >= 10)
        return {"ok": bool(close_ok or grid_ok), "close": close_ok, "grid": grid_ok}
    except Exception:  # noqa: BLE001 - 结构特征异常按未命中处理
        return {"ok": False, "close": False, "grid": False}


def inspect_backpack_panel(runner: Any, frame: Image.Image, *,
                           garden_frame: Image.Image | None = None) -> dict[str, Any]:
    """Gate 21N/fix2：识别「我的背包」面板是否已打开，返回命中关键词与诊断摘要。

    标题区（`我的背包`）与双标签区（`我的花朵 / 拥有道具`）均为亮青蓝底纯白字：
    每个区域依次尝试 raw / 纯白高光掩码（2×与放松版3×）/ gray2x / inv2x 与 psm 7/6；
    任一关键词（我的背包 / 背包 / 我的花朵 / 拥有道具）命中即确认。
    OCR 全失败时，若提供花园帧且帧差显著（>=30）并检测到 4×4 卡片网格或关闭按钮 × 特征，
    作为辅助验证确认面板已打开；全部失败返回标题/标签白字掩码 OCR 结果供诊断日志打印。
    """
    texts: list[tuple[str, str]] = []
    white_texts: list[tuple[str, str]] = []
    regions = (
        ("title", BACKPACK_TITLE_BOX, f"{OCR_PREFIX}_title"),
        ("tabs", BACKPACK_TAB_BOX, f"{OCR_PREFIX}_tab"),
    )
    for region_label, box, prefix in regions:
        crop = gp._crop(frame, box)
        variants = [
            ("raw", crop),
            ("white2x", prepare_white_text_mask(
                crop, v_min=BACKPACK_WHITE_V_MIN, s_max=BACKPACK_WHITE_S_MAX, scale=2)),
            ("white3x", prepare_white_text_mask(
                crop, v_min=BACKPACK_WHITE_LOOSE_V_MIN,
                s_max=BACKPACK_WHITE_LOOSE_S_MAX, scale=3)),
        ] + gp._variants_plain(crop)[:2]
        for variant_label, variant in variants:
            for psm in ("7", "6"):
                name = f"{prefix}_{variant_label}_p{psm}"
                try:
                    raw = gp._recognize(runner, variant, name, psm=psm)
                except Exception as exc:  # noqa: BLE001 - 单变体识别失败继续尝试
                    if gp._is_stop_signal(exc):
                        raise
                    continue
                text = str(raw or "").strip()
                if text:
                    entry = (f"{region_label}:{variant_label}:p{psm}", text)
                    texts.append(entry)
                    if variant_label.startswith("white"):
                        white_texts.append(entry)
                hit = next((kw for kw in BACKPACK_PANEL_KEYWORDS if kw in text), "")
                if hit:
                    return {"open": True, "keyword": hit, "source": name,
                            "region": region_label, "texts": texts,
                            "white_texts": white_texts}
    delta = 0.0
    if garden_frame is not None:
        delta = float(gp._frame_delta(frame, garden_frame))
    if garden_frame is not None and delta >= BACKPACK_PANEL_AUX_DELTA_MIN:
        structure = _backpack_panel_structure(frame)
        if structure.get("ok"):
            return {"open": True, "keyword": "structure", "source": "auxiliary",
                    "region": "frame", "texts": texts, "white_texts": white_texts,
                    "delta": delta, "structure": structure}
    return {"open": False, "keyword": "", "source": "", "region": "",
            "texts": texts, "white_texts": white_texts, "delta": delta}


def _verify_backpack_panel(runner: Any, frame: Image.Image) -> bool:
    return bool(inspect_backpack_panel(runner, frame).get("open"))


def _parse_ocr_tsv_lines(text: Any) -> list[dict[str, Any]]:
    """把 tesseract tsv 输出解析成行列表（含并集框，坐标相对输入裁剪图）。"""
    lines: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in str(text or "").splitlines():
        parts = raw.split("\t")
        if len(parts) < 12 or parts[0] != "5":
            continue
        word = parts[11].strip()
        if not word or word == "-1":
            continue
        try:
            conf = float(parts[10])
        except ValueError:
            conf = 0.0
        if conf < 0:
            continue
        key = (parts[2], parts[3], parts[4])
        left, top = int(parts[6]), int(parts[7])
        right, bottom = left + int(parts[8]), top + int(parts[9])
        item = lines.setdefault(key, {"text": "", "box": [left, top, right, bottom]})
        item["text"] += word
        box = item["box"]
        box[0], box[1] = min(box[0], left), min(box[1], top)
        box[2], box[3] = max(box[2], right), max(box[3], bottom)
    return list(lines.values())


def _locate_backpack_template(frame: Any, region: tuple[int, int, int, int]) -> dict[str, Any] | None:
    """在底栏搜索区域用背包图标样本做多尺度模板匹配，返回图标中心（1280×2832 坐标系）。"""
    try:
        import cv2
        import numpy as np
        from PIL import Image as _Image
    except Exception:  # noqa: BLE001 - 缺少 cv2/numpy 时自动退回 OCR/兜底坐标
        return None
    asset = None
    for rel in BACKPACK_TEMPLATE_ASSETS:
        candidate = ASSET_ROOT / rel
        try:
            if candidate.is_file():
                asset = candidate
                break
        except OSError:
            continue
    if asset is None:
        return None
    try:
        with _Image.open(asset) as src:
            tpl_rgb = np.asarray(src.convert("RGB"))
    except Exception:  # noqa: BLE001 - 样本读取失败按未命中处理
        return None
    try:
        small_w, small_h = (int(BACKPACK_TEMPLATE_REF[0]), int(BACKPACK_TEMPLATE_REF[1]))
        small = frame.resize((small_w, small_h), _Image.BILINEAR)
        small_arr = np.asarray(small.convert("RGB"))
        sx = small_w / float(REF_W)
        sy = small_h / float(REF_H)
        rx0 = max(0, int(round(region[0] * sx)))
        ry0 = max(0, int(round(region[1] * sy)))
        rx1 = min(small_w, int(round(region[2] * sx)))
        ry1 = min(small_h, int(round(region[3] * sy)))
        roi = small_arr[ry0:ry1, rx0:rx1]
        if roi.size == 0 or float(roi.std()) < 1.0:
            return None
        best_score = -1.0
        best_box = None
        for scale in BACKPACK_TEMPLATE_SCALES:
            if scale == 1.0:
                tpl = tpl_rgb
            else:
                tpl = cv2.resize(tpl_rgb, None, fx=scale, fy=scale,
                                 interpolation=cv2.INTER_LINEAR)
            th, tw = tpl.shape[:2]
            if th > roi.shape[0] or tw > roi.shape[1]:
                continue
            scores = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
            if not np.isfinite(scores).any():
                continue
            _, score, _, (mx, my) = cv2.minMaxLoc(np.nan_to_num(scores, nan=-1.0))
            score = float(score)
            if not np.isfinite(score):
                continue
            if score > best_score:
                best_score = score
                best_box = (rx0 + mx, ry0 + my, rx0 + mx + tw, ry0 + my + th)
        if best_box is None or best_score < BACKPACK_TEMPLATE_THRESHOLD:
            return None
        cx_small = (best_box[0] + best_box[2]) / 2.0
        cy_small = (best_box[1] + best_box[3]) / 2.0
        cx = int(round(cx_small * REF_W / float(small_w)))
        cy = int(round(cy_small * REF_H / float(small_h)))
        box = [
            int(round(best_box[0] * REF_W / float(small_w))),
            int(round(best_box[1] * REF_H / float(small_h))),
            int(round(best_box[2] * REF_W / float(small_w))),
            int(round(best_box[3] * REF_H / float(small_h))),
        ]
        return {"point": (max(0, min(REF_W - 1, cx)), max(0, min(REF_H - 1, cy))),
                "score": round(best_score, 3), "box": box, "template": asset.name}
    except Exception:  # noqa: BLE001 - 模板匹配异常自动降级
        return None


def _locate_backpack_ocr(runner: Any, frame: Any,
                         region: tuple[int, int, int, int]) -> dict[str, Any] | None:
    """底栏区域 OCR 找「背包」文字，换算文字上方图标中心坐标。"""
    device = getattr(runner, "device", None)
    recognize = getattr(device, "recognize", None)
    if not callable(recognize):
        return None
    crop = frame.crop(region)
    variants: list[tuple[str, Any]] = [("raw", crop)]
    try:
        from PIL import ImageOps
        gray = ImageOps.autocontrast(crop.convert("L"), cutoff=1)
        variants.append(("gray2x", gray.resize(
            (max(1, crop.width * 2), max(1, crop.height * 2)),
            Image.Resampling.BILINEAR).convert("RGB")))
    except Exception:  # noqa: BLE001 - 变体生成失败只用原图
        pass
    offset = int(round(BACKPACK_OCR_ICON_OFFSET_RATIO * REF_H))
    for variant_label, variant in variants:
        scale_x = crop.width / float(max(1, variant.width))
        scale_y = crop.height / float(max(1, variant.height))
        for psm in ("6", "7"):
            name = f"{OCR_PREFIX}_entry_ocr_{variant_label}_p{psm}"
            try:
                raw = recognize(variant, name, "chi_sim", psm, tsv=True)
            except TypeError:
                try:
                    raw = recognize(variant, name, "chi_sim", psm)
                except Exception as exc:  # noqa: BLE001
                    if gp._is_stop_signal(exc):
                        raise
                    continue
            except Exception as exc:  # noqa: BLE001 - OCR 异常按未命中继续
                if gp._is_stop_signal(exc):
                    raise
                continue
            for line in _parse_ocr_tsv_lines(raw):
                text = str(line.get("text") or "").replace(" ", "")
                if "背包" not in text:
                    continue
                left, top, right, _bottom = line["box"]
                center_x = region[0] + ((left + right) / 2.0) * scale_x
                text_top = region[1] + top * scale_y
                icon_y = max(float(region[1]), text_top - offset)
                point = (max(0, min(REF_W - 1, int(round(center_x)))),
                         max(0, min(REF_H - 1, int(round(icon_y)))))
                return {"point": point, "score": None,
                        "box": [int(round(left * scale_x)) + region[0],
                                int(round(top * scale_y)) + region[1],
                                int(round(right * scale_x)) + region[0],
                                int(round(_bottom * scale_y)) + region[1]],
                        "ocr_text": text}
    return None


def locate_backpack_entry(runner: Any, frame: Any) -> dict[str, Any]:
    """Gate 21N-fix：自适应定位底栏「背包」入口点击中心（图标中心）。

    顺序：底栏区域模板匹配（已有背包图标样本）→ 底栏区域 OCR 找「背包」文字上方图标中心
    → 归一化兜底坐标 (x=0.75W, y=0.90H)。返回点坐标均为 1280×2832 参考坐标系。
    """
    normalized = gp._normalize_frame(frame) if frame is not None else None
    if normalized is not None:
        w, h = normalized.size
        region = (int(round(BACKPACK_BAR_REGION_RATIO[0] * w)),
                  int(round(BACKPACK_BAR_REGION_RATIO[1] * h)),
                  int(round(BACKPACK_BAR_REGION_RATIO[2] * w)),
                  int(round(BACKPACK_BAR_REGION_RATIO[3] * h)))
        template_hit = _locate_backpack_template(normalized, region)
        if template_hit:
            return {"found": True, "source": "template", "region": list(region),
                    **template_hit}
        ocr_hit = _locate_backpack_ocr(runner, normalized, region)
        if ocr_hit:
            return {"found": True, "source": "ocr", "region": list(region), **ocr_hit}
    else:
        w, h = REF_W, REF_H
        region = (int(round(BACKPACK_BAR_REGION_RATIO[0] * w)),
                  int(round(BACKPACK_BAR_REGION_RATIO[1] * h)),
                  int(round(BACKPACK_BAR_REGION_RATIO[2] * w)),
                  int(round(BACKPACK_BAR_REGION_RATIO[3] * h)))
    fallback = (int(round(BACKPACK_FALLBACK_RATIO[0] * w)),
                int(round(BACKPACK_FALLBACK_RATIO[1] * h)))
    return {"found": False, "source": "fallback", "region": list(region),
            "point": fallback, "score": None, "box": None}


def _swipe_up(engine: Any, runner: Any) -> bool:
    swiper = getattr(engine, "_swipe", None)
    if callable(swiper):
        try:
            swiper(SWIPE_FROM, SWIPE_TO)
            return True
        except Exception as exc:  # noqa: BLE001
            if gp._is_stop_signal(exc):
                raise
    device = getattr(runner, "device", None)
    sender = getattr(device, "_input", None)
    if callable(sender):
        try:
            sender("swipe", f"{SWIPE_FROM[0]},{SWIPE_FROM[1]},{SWIPE_TO[0]},{SWIPE_TO[1]},320")
            return True
        except Exception as exc:  # noqa: BLE001
            if gp._is_stop_signal(exc):
                raise
    return False


def _close_backpack(engine: Any, runner: Any, garden: Image.Image) -> bool:
    gp._engine_click(engine, runner, BACKPACK_CLOSE)
    gp._wait(runner, 0.7)
    shot = gp._engine_screenshot(engine, runner)
    if shot is not None:
        frame = gp._normalize_frame(shot)
        if gp._frame_delta(frame, garden) <= 14.0:
            return True
    device = getattr(runner, "device", None)
    sender = getattr(device, "_input", None)
    if callable(sender):
        try:
            sender("keyEvent", "2")
        except Exception as exc:  # noqa: BLE001
            if gp._is_stop_signal(exc):
                raise
    gp._wait(runner, 0.7)
    shot = gp._engine_screenshot(engine, runner)
    if shot is None:
        return True
    return gp._frame_delta(gp._normalize_frame(shot), garden) <= 14.0


def _collect_grid(engine: Any, runner: Any, frame: Image.Image,
                  crop_codes: list[str]) -> dict[str, int]:
    total = min(len(crop_codes), MAX_SLOTS)
    if total <= 0:
        return {}
    first_rows = min(VISIBLE_ROWS, (total + GRID_COLS - 1) // GRID_COLS)
    texts = _read_rows(runner, frame, range(first_rows))
    parsed = parse_stock_grid(texts, start_index=0)
    if total > GRID_COLS * VISIBLE_ROWS:
        shot = gp._engine_screenshot(engine, runner)
        if shot is not None:
            next_frame = gp._normalize_frame(shot)
            more_rows = (total + GRID_COLS - 1) // GRID_COLS - VISIBLE_ROWS
            if more_rows > 0:
                more_texts = _read_rows(runner, next_frame, range(more_rows))
                parsed.update(parse_stock_grid(
                    more_texts, start_index=GRID_COLS * VISIBLE_ROWS))
    stocks: dict[str, int] = {}
    for index, qty in parsed.items():
        if 0 <= index < len(crop_codes):
            stocks[crop_codes[index]] = qty
    return stocks


# ================================================================ 4 小时顺路校准入口
def _due_state(uid: int, now_ts: int) -> dict[str, Any]:
    row = db.q1(
        "SELECT stock_dirty, stock_dirty_reason, backpack_synced_at, backpack_attempt_at"
        " FROM user_game_profile WHERE user_id = ?", (uid,)) or {}
    last_success = int(row.get("backpack_synced_at") or 0)
    attempt_at = int(row.get("backpack_attempt_at") or 0)
    dirty = bool(int(row.get("stock_dirty") or 0))
    routine_due = last_success <= 0 or (now_ts - last_success) >= BACKPACK_SYNC_INTERVAL_SECONDS
    dirty_due = dirty and (last_success <= 0
                           or (now_ts - last_success) >= BACKPACK_DIRTY_RETRY_SECONDS)
    throttled = bool(attempt_at > 0
                     and 0 <= (now_ts - attempt_at) < BACKPACK_FAILURE_THROTTLE_SECONDS)
    return {"dirty": dirty, "last_success": last_success,
            "attempt_at": attempt_at, "routine_due": routine_due,
            "dirty_due": dirty_due, "throttled": throttled}


def collect_if_due(engine: Any, image: Any, *, now: Any = None,
                   force: bool = False) -> dict[str, Any] | None:
    """背包实时库存校准（每 4 小时顺路 / 脏标记 15 分钟后 / force 即时真值复核）。"""
    runner = getattr(engine, "runner", None) or engine
    try:
        uid = int(getattr(runner, "owner_user_id", 0) or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid <= 0 or image is None:
        return None
    if not callable(getattr(getattr(runner, "device", None), "recognize", None)):
        return None
    now_ts = _now_timestamp(now)
    today = gp.game_day(now)
    if not force:
        state = _due_state(uid, now_ts)
        if not state["routine_due"] and not state["dirty_due"]:
            return {"skipped": True, "reason": "backpack_not_due",
                    "last_calibrated_at": state["last_success"],
                    "stock_dirty": state["dirty"]}
        if state["throttled"]:
            return {"skipped": True, "reason": "backpack_retry_throttled",
                    "last_calibrated_at": state["last_success"],
                    "stock_dirty": state["dirty"]}
    try:
        garden = gp._normalize_frame(image)
        crop_codes = unlocked_crop_codes()
        # 进入采集流程即记录一次尝试时间（失败 15 分钟内不重复打扰；成功再写 calibrated_at）
        _mark_attempt(uid, day=today, stamp=now_ts)
        # Gate 21N-fix：先自适应定位底栏「背包」图标中心（模板匹配 → OCR → 归一化兜底）
        entry = locate_backpack_entry(runner, garden)
        click_point = tuple(entry.get("point") or (
            int(round(BACKPACK_FALLBACK_RATIO[0] * REF_W)),
            int(round(BACKPACK_FALLBACK_RATIO[1] * REF_H))))
        click_source = str(entry.get("source") or "fallback")
        gp._engine_click(engine, runner, click_point)
        gp._wait(runner, BACKPACK_SETTLE_SECONDS)
        shot = gp._engine_screenshot(engine, runner)
        if shot is None:
            return {"collected": False, "reason": "screenshot_unavailable"}
        panel = gp._normalize_frame(shot)
        click_delta = gp._frame_delta(panel, garden)
        if click_delta < BACKPACK_CLICK_MIN_DELTA:
            # 点击后画面几乎无变化 → 疑似未点中底栏图标，上移 35px 微调重试 1 次
            retry_point = (int(click_point[0]),
                           max(0, int(click_point[1]) - BACKPACK_RETRY_UP_PX))
            gp._log(
                runner,
                f"[背包] 点击入口 {click_point}（来源 {click_source}）后与花园帧差 "
                f"{click_delta:.1f} < {BACKPACK_CLICK_MIN_DELTA:.1f}，疑似未点中，"
                f"上移 {BACKPACK_RETRY_UP_PX}px 重试一次 {retry_point}。")
            gp._engine_click(engine, runner, retry_point)
            gp._wait(runner, BACKPACK_SETTLE_SECONDS)
            retry_click_shot = gp._engine_screenshot(engine, runner)
            if retry_click_shot is not None:
                panel = gp._normalize_frame(retry_click_shot)
                click_point = retry_point
                click_delta = gp._frame_delta(panel, garden)
        inspect = inspect_backpack_panel(runner, panel, garden_frame=garden)
        if not inspect.get("open"):
            # Gate 21N：首次截图未命中（动画未稳定/首帧抖动）再补等一次并复检
            gp._wait(runner, BACKPACK_SETTLE_RETRY_SECONDS)
            retry_shot = gp._engine_screenshot(engine, runner)
            if retry_shot is not None:
                panel = gp._normalize_frame(retry_shot)
                inspect = inspect_backpack_panel(runner, panel, garden_frame=garden)
        if not inspect.get("open"):
            delta = gp._frame_delta(panel, garden)
            summary = " | ".join(
                f"{src}={text}" for src, text in (inspect.get("texts") or [])[:6]) or "无识别文本"
            white_summary = " | ".join(
                f"{src}={text}" for src, text in (inspect.get("white_texts") or [])[:6]
            ) or "无白字识别文本"
            gp._log(
                runner,
                f"[背包] 未识别到「我的背包」面板（入口点击坐标={click_point}，"
                f"定位来源={click_source}，点击后帧差={click_delta:.1f}，"
                f"点击后等待 {BACKPACK_SETTLE_SECONDS:.1f}s + 复检 {BACKPACK_SETTLE_RETRY_SECONDS:.1f}s，"
                f"面板OCR摘要：{summary}，白字掩码OCR摘要：{white_summary}，"
                f"与花园帧差={delta:.1f}），"
                "跳过本次库存同步（不影响收种）。")
            return {"collected": False, "reason": "panel_not_found",
                    "click_point": list(click_point),
                    "click_source": click_source,
                    "ocr_summary": inspect.get("texts") or [],
                    "white_ocr": inspect.get("white_texts") or []}
        stocks: dict[str, int] = {}
        if len(crop_codes) > GRID_COLS * VISIBLE_ROWS:
            if _swipe_up(engine, runner):
                gp._wait(runner, 0.8)
                shot_after = gp._engine_screenshot(engine, runner)
                # 先读第一页，再读上滑后第二页（_collect_grid 内需保持同一帧顺序）
                if shot_after is not None:
                    # 回滚到第一屏逻辑：当前 panel 帧已足够读取前 16 格
                    stocks = _collect_grid(engine, runner, panel, crop_codes[:16])
                    next_frame = gp._normalize_frame(shot_after)
                    more_rows = (min(len(crop_codes), MAX_SLOTS) - 16 + GRID_COLS - 1) // GRID_COLS
                    extra_texts = _read_rows(runner, next_frame, range(more_rows))
                    extra = parse_stock_grid(extra_texts, start_index=16)
                    for index, qty in extra.items():
                        if 0 <= index < len(crop_codes):
                            stocks[crop_codes[index]] = qty
                else:
                    stocks = _collect_grid(engine, runner, panel, crop_codes)
            else:
                stocks = _collect_grid(engine, runner, panel, crop_codes)
        else:
            stocks = _collect_grid(engine, runner, panel, crop_codes)
        returned = _close_backpack(engine, runner, garden)
        if not stocks:
            gp._log(runner, "[背包] 已打开背包但未解析到实时库存数字，本次跳过写回（不影响收种）。")
            return {"collected": False, "reason": "ocr_empty", "returned_home": returned}
        total_cells = min(len(crop_codes), MAX_SLOTS)
        skipped = max(0, total_cells - len(stocks))
        saved = save_backpack_stock(uid, stocks, day=today, now=now_ts, skipped=skipped)
        detail = "、".join(f"{code}={qty}" for code, qty in sorted(stocks.items()))
        gp._log(
            runner,
            f"[背包] 库存校准完成：更新 {len(stocks)} 种，跳过 {skipped} 格，"
            f"最大差值 {saved.get('max_diff', 0)}（{detail}）。")
        if not returned:
            gp._log(runner, "[背包] 关闭背包后未能确认回到花园。")
        return {"collected": True, "returned_home": returned, "stocks": stocks,
                "updated": saved.get("updated") or stocks,
                "skipped": skipped, "max_diff": saved.get("max_diff", 0),
                "summary": detail}
    except Exception as exc:  # noqa: BLE001 - 任何识别/流程失败都不影响主收种
        if gp._is_stop_signal(exc):
            raise
        gp._log(runner, f"[背包] 实时库存采集失败（忽略，不影响收种）："
                        f"{type(exc).__name__}: {exc}")
        return {"collected": False, "reason": "error",
                "error": f"{type(exc).__name__}: {exc}"}


def collect_now(engine: Any, image: Any, *, now: Any = None,
                reason: str = "force") -> dict[str, Any] | None:
    """保底接管前强制真值复核入口（跳过 4h/15min 节流，立即扫描背包并写回）。"""
    result = collect_if_due(engine, image, now=now, force=True)
    if isinstance(result, dict):
        result = {**result, "force_reason": reason}
    return result
