"""Gate 21L：背包实时库存每日 1 次自动采集（DB v25 `user_game_profile.backpack_synced_date`）。

真机 1280×2832 坐标系下：
  · 花园主页右下角（图鉴与好友之间）点击「背包」图标 → 打开「我的背包 → 我的花朵」
    4 列花朵网格，每格右下角显示实时库存数字（可能含千分位逗号，如 `2,409` / `1,039`）；
  · 按花种顺序（crop_catalog.sort_order）映射每个格子，右下角数字 OCR 清洗后批量写回
    `crop_catalog.stock_qty`；
  · 已解锁超过 16 种时，轻微上滑补采后两行（最多 24 格）；
  · 与个人资料共用东八区每日窗口（每天最多自动执行 1 次）；识别异常只记录温和诊断日志并
    安全关闭面板，绝不阻塞主种植循环；FarmStopped / InterruptedError 原样上抛。
"""
from __future__ import annotations

import re
from typing import Any

from PIL import Image

from .. import db
from . import game_profile as gp

REF_W, REF_H = gp.REF_W, gp.REF_H

# 真机 1280×2832 参考坐标（花园主页底部：图鉴与好友之间的背包图标）
BACKPACK_BUTTON = (823, 2402)
BACKPACK_TITLE_BOX = (380, 170, 900, 300)
BACKPACK_CLOSE = (92, 212)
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


def mark_backpack_synced(user_id: int, *, day: str, now: Any = None) -> None:
    uid = _require_user(user_id)
    stamp = db.now() if now is None else int(now)
    row = db.q1("SELECT user_id FROM user_game_profile WHERE user_id = ?", (uid,))
    if row is None:
        db.ex(
            "INSERT INTO user_game_profile(user_id, collected_day, backpack_synced_date,"
            " updated_at) VALUES (?, '', ?, ?)", (uid, day, stamp))
    else:
        db.ex(
            "UPDATE user_game_profile SET backpack_synced_date = ?, updated_at = ?"
            " WHERE user_id = ?", (day, stamp, uid))


def save_backpack_stock(user_id: int, stocks: dict[str, int], *, day: str,
                        now: Any = None) -> dict[str, Any]:
    """批量写回 crop_catalog.stock_qty，并打上当日背包同步标记。"""
    uid = _require_user(user_id)
    stamp = db.now() if now is None else int(now)
    updated: dict[str, int] = {}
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
        row = db.q1("SELECT crop_code FROM crop_catalog WHERE crop_code = ?", (code,))
        if row is None:
            continue
        db.ex(
            "UPDATE crop_catalog SET stock_qty = ?, updated_at = ? WHERE crop_code = ?",
            (qty, stamp, code))
        updated[code] = qty
    mark_backpack_synced(uid, day=day, now=stamp)
    return {"updated": updated, "count": len(updated), "day": day}


# ================================================================ 图像裁剪与 OCR
def _cell_number_box(row: int, col: int) -> tuple[int, int, int, int]:
    x = GRID_X0 + col * CELL_W
    y = GRID_Y0 + row * CELL_H
    rx0, ry0, rx1, ry1 = NUM_BOX_REL
    box = (x + round(CELL_W * rx0), y + round(CELL_H * ry0),
           x + round(CELL_W * rx1), y + round(CELL_H * ry1))
    return (max(0, box[0]), max(0, box[1]),
            min(REF_W, box[2]), min(REF_H, box[3]))


def _ocr_stock_cell(runner: Any, frame: Image.Image, row: int, col: int) -> str:
    box = _cell_number_box(row, col)
    crop = frame.crop(box)
    try:
        text = gp._recognize(
            runner, crop, f"{OCR_PREFIX}_stock_{row}_{col}", psm="7", lang=gp.ENG,
            whitelist="0123456789,，.")
    except Exception as exc:  # noqa: BLE001
        if gp._is_stop_signal(exc):
            raise
        return ""
    return str(text or "")


def _read_rows(runner: Any, frame: Image.Image, rows: range) -> list[str]:
    out: list[str] = []
    for row in rows:
        for col in range(GRID_COLS):
            out.append(_ocr_stock_cell(runner, frame, row, col))
    return out


def _verify_backpack_panel(runner: Any, frame: Image.Image) -> bool:
    title = gp._crop(frame, BACKPACK_TITLE_BOX)
    for variant_label, variant in [("raw", title)] + gp._variants_plain(title)[:1]:
        try:
            raw = gp._recognize(runner, variant, f"{OCR_PREFIX}_title_{variant_label}",
                                psm="7")
        except Exception as exc:  # noqa: BLE001
            if gp._is_stop_signal(exc):
                raise
            continue
        if any(k in str(raw) for k in ("我的背包", "背包", "我的花朵")):
            return True
    return False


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


# ================================================================ 每日采集入口
def collect_if_due(engine: Any, image: Any, *, now: Any = None) -> dict[str, Any] | None:
    """背包实时库存每日首次自动采集（异常隔离，停用信号原样上抛）。"""
    runner = getattr(engine, "runner", None) or engine
    try:
        uid = int(getattr(runner, "owner_user_id", 0) or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid <= 0 or image is None:
        return None
    if not callable(getattr(getattr(runner, "device", None), "recognize", None)):
        return None
    today = gp.game_day(now)
    if backpack_synced_day(uid) == today:
        return {"skipped": True, "reason": "backpack_collected_today"}
    try:
        garden = gp._normalize_frame(image)
        crop_codes = unlocked_crop_codes()
        # 每次进入自动采集流程即占用当日唯一窗口（无论识别成功与否，绝不重复打扰收种）
        mark_backpack_synced(uid, day=today, now=now)
        gp._engine_click(engine, runner, BACKPACK_BUTTON)
        gp._wait(runner, 0.9)
        shot = gp._engine_screenshot(engine, runner)
        if shot is None:
            return {"collected": False, "reason": "screenshot_unavailable"}
        panel = gp._normalize_frame(shot)
        if not _verify_backpack_panel(runner, panel):
            gp._log(runner, "[背包] 未识别到「我的背包」面板，跳过本次库存同步（不影响收种）。")
            return {"collected": False, "reason": "panel_not_found"}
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
        saved = save_backpack_stock(uid, stocks, day=today, now=now)
        detail = "、".join(f"{code}={qty}" for code, qty in sorted(stocks.items()))
        gp._log(runner, f"[背包] 今日实时库存同步完成：{len(stocks)} 种花（{detail}）。")
        if not returned:
            gp._log(runner, "[背包] 关闭背包后未能确认回到花园。")
        return {"collected": True, "returned_home": returned, "stocks": stocks,
                "updated": saved.get("updated") or stocks, "summary": detail}
    except Exception as exc:  # noqa: BLE001 - 任何识别/流程失败都不影响主收种
        if gp._is_stop_signal(exc):
            raise
        gp._log(runner, f"[背包] 实时库存采集失败（忽略，不影响收种）："
                        f"{type(exc).__name__}: {exc}")
        return {"collected": False, "reason": "error",
                "error": f"{type(exc).__name__}: {exc}"}
