"""Gate 21F：游戏个人资料每日首次自动采集（DB v22 `user_game_profile`）。

真机 1280×2832 坐标系下：
  · 进园干净花园帧先 OCR「积分 / 已探索天数」；
  · 点击左上角头像打开「个人资料」弹窗 → OCR 昵称、星空专属 ID、4 项指标（星球/花朵/徽章/能量）
    与佩戴中徽章 → 点击右上角 × 关闭并复核回到花园；
  · 每个字段采用「多预处理变体直到解析成功」策略（灰度/反色/白字阈值掩码/深字掩码/数字白名单），
    识别失败不抛错、不影响主收种；FarmStopped / InterruptedError 原样上抛；
  · 按东八区每日去重（`collected_day == today` 时不再重复采集）。
"""
from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from PIL import Image, ImageOps

from .. import db
from ..farm_core.page_positions import map_point
from . import ocr_engine

GAME_TZ = timezone(timedelta(hours=8))
CHI = "chi_sim+eng"
ENG = "eng"

REF_W, REF_H = 1280, 2832
VIRTUAL_FRAME = (852, 1920)

# ---- 真机 1280×2832 参考坐标系下的区域（见 Gate 21F 摸底诊断） --------------------
HOME_AVATAR = (145, 382)
HOME_POINTS_BOX = (880, 315, 1250, 455)
HOME_EXPLORED_BOX = (230, 370, 440, 445)
PROFILE_CLOSE = (1096, 572)
PROFILE_TITLE_BOX = (430, 455, 850, 600)
PROFILE_NICK_BOX = (580, 868, 710, 936)
PROFILE_ID_BOX = (340, 922, 860, 1010)
PROFILE_PLANET_BOX = (165, 1168, 325, 1255)
PROFILE_FLOWERS_BOX = (360, 1168, 640, 1255)
PROFILE_BADGES_BOX = (685, 1168, 840, 1255)
PROFILE_ENERGY_BOX = (920, 1168, 1080, 1255)
PROFILE_TAG_X_RANGE = (740, 1320)
PROFILE_TAG_Y_RANGE = (1250, 2350)
PROFILE_BADGE_NAME_X = (800, 1195)
PROFILE_BADGE_NAME_OFFSET = (200, 300)

TEXT_FIELDS = ("game_nickname", "star_id", "active_badge")
INT_FIELDS = ("explored_days", "points", "planets_count", "total_flowers",
              "badges_count", "total_energy")
PROFILE_FIELDS = ("game_nickname", "star_id", "explored_days", "points",
                  "planets_count", "total_flowers", "badges_count",
                  "total_energy", "active_badge")

_BADGE_NOISE = ("佩戴中", "恒久的力量", "个人资料", "星空专属", "我的花园")
_NICK_NOISE = ("个人资料", "星空专属", "佩戴中", "我的花园", "积分")


# Gate 21M：个人资料由每日 1 次改为每 4 小时顺路同步一次（在园内完成，不单独唤醒手机）
PROFILE_SYNC_INTERVAL_SECONDS = 4 * 3600
_GAME_TZ = timezone(timedelta(hours=8))


def _sync_label(stamp: Any, *, now: Any = None) -> str:
    """把最近同步时间戳格式化为 MM-DD HH:MM（跨年用 YYYY-MM-DD HH:MM）。"""
    try:
        ts = int(stamp or 0)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    if isinstance(now, int | float) and not isinstance(now, bool):
        now_ts = float(now)
    elif isinstance(now, datetime):
        now_ts = now.timestamp()
    else:
        now_ts = time.time()
    moment = datetime.fromtimestamp(ts, _GAME_TZ)
    current = datetime.fromtimestamp(now_ts, _GAME_TZ)
    if moment.year == current.year:
        return moment.strftime("%m-%d %H:%M")
    return moment.strftime("%Y-%m-%d %H:%M")


# ================================================================ 纯解析函数（离线单测）
def _clean_num(text: str) -> str:
    return str(text or "").replace(",", "").replace("，", "").replace(" ", "")


def parse_int_text(text: Any) -> int | None:
    """从 OCR 文本中提取第一个整数（支持千分位逗号 / 点号）。"""
    import re
    raw = str(text or "")
    m = re.search(r"\d{1,3}(?:[,.，]\d{3})+", raw)
    if m:
        digits = _clean_num(m.group(0)).replace(".", "")
        return int(digits)
    m = re.search(r"\d+", raw)
    if m:
        return int(m.group(0))
    return None


def parse_points(text: Any) -> int | None:
    """解析主页「积分: 3,660」——优先千分位数字，其次积分关键字后的数字。"""
    import re
    raw = str(text or "")
    if not raw.strip():
        return None
    # 优先积分后的千分位数字（避免把图标噪点 $8 / £3 混入）
    m = re.search(r"\d{1,3}(?:[,.，]\d{3})+", raw)
    if m:
        return int(_clean_num(m.group(0)).replace(".", ""))
    m = re.search(r"积分[^\d]{0,8}(\d[\d,，]{0,10})", raw)
    if m:
        value = parse_int_text(m.group(1))
        if value is not None:
            return value
    return parse_int_text(raw)


def parse_explored_days(text: Any) -> int | None:
    """解析「已探索21天」→ 21。"""
    import re
    raw = str(text or "")
    m = re.search(r"已探索[^\d]{0,4}(\d{1,5})\s*天", raw)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{1,5})\s*天", raw)
    if m:
        return int(m.group(1))
    return None


def parse_star_id(text: Any) -> str:
    """解析「星空专属ID:1113838907」→ 10~11 位纯数字字符串。"""
    import re
    raw = str(text or "")
    if not raw.strip():
        return ""
    compact = raw.replace(" ", "").replace(",", "").replace("，", "")
    m = re.search(r"(?:ID|I[D|]|专属)[:：|]*?(\d{10,11})(?!\d)", compact, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(?<!\d)(\d{10,11})(?!\d)", compact)
    if m:
        return m.group(1)
    return ""


def _cjk_runs(text: str) -> list[str]:
    import re
    return [run for run in re.findall(r"[\u4e00-\u9fff]+", str(text or "")) if run]


def parse_nickname(text: Any) -> str:
    """解析游戏昵称（剔除弹窗标题/ID 行/噪声后的首个 1~12 字纯中文串）。"""
    for run in _cjk_runs(text):
        if len(run) > 12:
            continue
        if any(noise in run for noise in _NICK_NOISE):
            continue
        return run
    return ""


def parse_metric(text: Any, unit: str, *, allow_plain: bool = True) -> int | None:
    """解析带单位指标（如 6颗 / 13,317朵 / 6枚）；allow_plain 时退回首个整数。

    阈值：带单位优先；次选千分位数字（13,317 / 13.317）；最后才在 allow_plain 下取首个整数，
    避免把 OCR 截断噪声（如 13,31 TAR）误判为 13。
    """
    import re
    raw = str(text or "")
    if not raw.strip():
        return None
    if unit:
        m = re.search(r"(\d{1,3}(?:[,.，]\d{3})+|\d+)\s*" + re.escape(unit), raw)
        if m:
            return int(_clean_num(m.group(1)).replace(".", ""))
    m = re.search(r"\d{1,3}(?:[,.，]\d{3})+", raw)
    if m:
        return int(_clean_num(m.group(0)).replace(".", ""))
    if allow_plain:
        return parse_int_text(raw)
    return None


def parse_active_badge(text: Any) -> str:
    """从佩戴中徽章卡片 OCR 文本中提取徽章名（2~10 字纯中文，过滤噪声词）。"""
    candidates: list[str] = []
    for run in _cjk_runs(text):
        if not 2 <= len(run) <= 10:
            continue
        if any(noise in run for noise in _BADGE_NOISE):
            continue
        candidates.append(run)
    if not candidates:
        return ""
    for run in candidates:
        if run.endswith("星"):
            return run
    return candidates[0]


def parse_profile_lines(text: Any) -> dict[str, Any]:
    """聚合解析个人资料弹窗全部文本（测试 / 兜底用）。"""
    raw = str(text or "")
    return {
        "game_nickname": parse_nickname(raw),
        "star_id": parse_star_id(raw),
        "planets_count": parse_metric(raw, "颗", allow_plain=False),
        "total_flowers": parse_metric(raw, "朵", allow_plain=False),
        "badges_count": parse_metric(raw, "枚", allow_plain=False),
        "total_energy": None,
        "active_badge": parse_active_badge(raw),
    }


# ================================================================ 日期与 DB 视图
def game_day(now: Any = None) -> str:
    """东八区游戏日（YYYY-MM-DD）。"""
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=GAME_TZ)
        return dt.astimezone(GAME_TZ).strftime("%Y-%m-%d")
    if isinstance(now, int | float) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), GAME_TZ).strftime("%Y-%m-%d")
    return datetime.fromtimestamp(time.time(), GAME_TZ).strftime("%Y-%m-%d")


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


def _empty_profile(user_id: int) -> dict[str, Any]:
    out: dict[str, Any] = {"user_id": int(user_id)}
    for key in PROFILE_FIELDS:
        out[key] = "" if key in TEXT_FIELDS else None
    out.update({"collected_day": "", "updated_at": 0, "share_to_plaza": False,
                "profile_synced_at": 0, "sync_label": ""})
    return out


def _has_data(row: dict[str, Any] | None) -> bool:
    if not row:
        return False
    if str(row.get("game_nickname") or "").strip() or str(row.get("star_id") or "").strip():
        return True
    return any(row.get(key) is not None for key in INT_FIELDS)


def _view(row: dict[str, Any] | None, user_id: int, today: str,
          *, now: Any = None) -> dict[str, Any]:
    out = _empty_profile(user_id)
    if row:
        for key in PROFILE_FIELDS:
            if key in TEXT_FIELDS:
                out[key] = str(row.get(key) or "")
            else:
                value = row.get(key)
                out[key] = int(value) if value is not None else None
        out["collected_day"] = str(row.get("collected_day") or "")
        out["updated_at"] = int(row.get("updated_at") or 0)
        out["share_to_plaza"] = bool(int(row.get("share_to_plaza") or 0))
        synced_at = int(row.get("profile_synced_at") or 0)
        if synced_at <= 0 and _has_data(row) and row.get("collected_day"):
            synced_at = int(row.get("updated_at") or 0)
        out["profile_synced_at"] = synced_at
        out["sync_label"] = _sync_label(synced_at, now=now)
    has = _has_data(row)
    collected_day = out["collected_day"]
    collected_today = bool(has and collected_day == today)
    refresh_pending = bool(has and collected_day == "")
    if not has:
        status_label = "待首次采集"
    elif collected_today:
        status_label = "今日已同步"
    elif refresh_pending:
        status_label = "待重新采集"
    else:
        status_label = "今日待同步"
    out.update({
        "has_data": has,
        "collected_today": collected_today,
        "refresh_pending": refresh_pending,
        "status_label": status_label,
        "today": today,
    })
    return out


def get_profile(user_id: int, *, now: Any = None) -> dict[str, Any]:
    uid = _require_user(user_id)
    row = db.q1("SELECT * FROM user_game_profile WHERE user_id = ?", (uid,))
    return _view(row, uid, game_day(now), now=now)


def request_refresh(user_id: int, *, now: Any = None) -> dict[str, Any]:
    """把手动标记「下次进园立即重采」：collected_day 置空（保留旧资料展示）。"""
    uid = _require_user(user_id)
    row = db.q1("SELECT user_id FROM user_game_profile WHERE user_id = ?", (uid,))
    if row is None:
        db.ex(
            "INSERT INTO user_game_profile(user_id, collected_day, updated_at)"
            " VALUES (?, '', ?)", (uid, db.now()))
    else:
        db.ex("UPDATE user_game_profile SET collected_day = '' WHERE user_id = ?", (uid,))
    return get_profile(uid, now=now)


def _parse_flag(value: Any, label: str) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    text = str(value if value is not None else "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return 1
    if text in ("0", "false", "no", "off"):
        return 0
    raise ValueError(f"{label}必须是布尔值或 0/1")


def update_profile_settings(user_id: int, fields: dict[str, Any], *,
                            now: Any = None) -> dict[str, Any]:
    """Gate 21H：更新个人资料扩展设置（当前仅 share_to_plaza）。"""
    uid = _require_user(user_id)
    if not isinstance(fields, dict):
        raise ValueError("个人资料参数必须是对象")
    unknown = set(fields) - {"share_to_plaza"}
    if unknown:
        raise ValueError(f"不支持的个人资料字段：{', '.join(sorted(unknown))}")
    if "share_to_plaza" not in fields:
        return get_profile(uid, now=now)
    flag = _parse_flag(fields.get("share_to_plaza"), "同步广场开关")
    stamp = db.now() if now is None else int(now)
    row = db.q1("SELECT user_id FROM user_game_profile WHERE user_id = ?", (uid,))
    if row is None:
        db.ex(
            "INSERT INTO user_game_profile(user_id, collected_day, share_to_plaza, updated_at)"
            " VALUES (?, '', ?, ?)", (uid, flag, stamp))
    else:
        db.ex(
            "UPDATE user_game_profile SET share_to_plaza = ?, updated_at = ? WHERE user_id = ?",
            (flag, stamp, uid))
    return get_profile(uid, now=stamp)


def save_profile(user_id: int, fields: dict[str, Any], *, day: str,
                 now: Any = None) -> dict[str, Any]:
    """保守合并写入：本次未识别出的字段保留旧值，不整行覆盖。"""
    uid = _require_user(user_id)
    row = db.q1("SELECT * FROM user_game_profile WHERE user_id = ?", (uid,))
    existing: dict[str, Any] = {}
    if row:
        for key in PROFILE_FIELDS:
            existing[key] = row.get(key)
    merged: dict[str, Any] = {}
    for key in PROFILE_FIELDS:
        incoming = fields.get(key)
        if key in TEXT_FIELDS:
            value = str(incoming or "").strip()
            if value:
                merged[key] = value
            else:
                merged[key] = str(existing.get(key) or "") if row else ""
        else:
            if incoming is None or isinstance(incoming, bool):
                value_int = None
            else:
                try:
                    value_int = int(incoming)
                except (TypeError, ValueError):
                    value_int = None
            if value_int is not None:
                merged[key] = value_int
            else:
                merged[key] = existing.get(key) if row else None
    stamp = db.now() if now is None else int(now)
    if row is None:
        db.ex(
            "INSERT INTO user_game_profile(user_id, game_nickname, star_id, explored_days,"
            " points, planets_count, total_flowers, badges_count, total_energy,"
            " active_badge, collected_day, updated_at, profile_synced_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, merged["game_nickname"], merged["star_id"], merged["explored_days"],
             merged["points"], merged["planets_count"], merged["total_flowers"],
             merged["badges_count"], merged["total_energy"], merged["active_badge"],
             day, stamp, stamp))
    else:
        db.ex(
            "UPDATE user_game_profile SET game_nickname=?, star_id=?, explored_days=?,"
            " points=?, planets_count=?, total_flowers=?, badges_count=?, total_energy=?,"
            " active_badge=?, collected_day=?, updated_at=?, profile_synced_at=?"
            " WHERE user_id=?",
            (merged["game_nickname"], merged["star_id"], merged["explored_days"],
             merged["points"], merged["planets_count"], merged["total_flowers"],
             merged["badges_count"], merged["total_energy"], merged["active_badge"],
             day, stamp, stamp, uid))
    return get_profile(uid, now=stamp)


# ================================================================ 图像预处理与 OCR 变体
def _scale_box(box: tuple[int, int, int, int], size: tuple[int, int]) -> tuple[int, int, int, int]:
    sx = size[0] / REF_W
    sy = size[1] / REF_H
    return (max(0, round(box[0] * sx)), max(0, round(box[1] * sy)),
            min(size[0], round(box[2] * sx)), min(size[1], round(box[3] * sy)))


def _normalize_frame(image: Image.Image) -> Image.Image:
    if image.size == (REF_W, REF_H):
        return image.convert("RGB")
    return image.convert("RGB").resize((REF_W, REF_H), Image.BILINEAR)


def _crop(frame: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    return frame.crop(_scale_box(box, frame.size))


def _gray(crop: Image.Image) -> Image.Image:
    return ImageOps.autocontrast(crop.convert("L"), cutoff=1)


def _scaled(img: Image.Image, scale: int) -> Image.Image:
    return img.resize((max(1, img.width * scale), max(1, img.height * scale)),
                      Image.LANCZOS)


def _mask(crop: Image.Image, thr: int, *, dark_text: bool, scale: int) -> Image.Image:
    gray = _gray(crop)
    if dark_text:
        mask = gray.point(lambda v: 0 if v < thr else 255)
    else:
        mask = gray.point(lambda v: 0 if v > thr else 255)
    return _scaled(mask, scale)


def _variants_plain(crop: Image.Image) -> list[tuple[str, Image.Image]]:
    gray = _gray(crop)
    return [
        ("gray2x", _scaled(gray, 2)),
        ("inv2x", _scaled(ImageOps.invert(gray), 2)),
        ("raw", crop),
    ]


def _variants_white(crop: Image.Image, *, scales: tuple[int, ...] = (3,),
                    thrs: tuple[int, ...] = (150, 175)) -> list[tuple[str, Image.Image]]:
    out: list[tuple[str, Image.Image]] = []
    for thr in thrs:
        for scale in scales:
            out.append((f"w{thr}_{scale}x", _mask(crop, thr, dark_text=False, scale=scale)))
    return out


def _variants_dark(crop: Image.Image) -> list[tuple[str, Image.Image]]:
    return [
        ("d190_2x", _mask(crop, 190, dark_text=True, scale=2)),
        ("d170_3x", _mask(crop, 170, dark_text=True, scale=3)),
    ]


# ================================================================ 识别编排
def _is_stop_signal(exc: BaseException) -> bool:
    if isinstance(exc, InterruptedError):
        return True
    try:
        from ..farm_core import farm as farm_mod
        return isinstance(exc, farm_mod.FarmStopped)
    except Exception:  # noqa: BLE001 - 无 farm 模块时按普通异常处理
        return False


def _recognize_detail(runner: Any, image: Image.Image, name: str, *, psm: str = "7",
                      lang: str = CHI, whitelist: str | None = None) -> dict[str, Any]:
    """Gate 23A：读取 OCR 文本与置信度（真实 Device 走 RapidOCR 单行识别，假设备回落 recognize）。"""
    device = getattr(runner, "device", None)
    if device is None or not (callable(getattr(device, "recognize", None))
                              or callable(getattr(device, "recognize_detailed", None))):
        return {"text": "", "confidence": 0.0, "engine": "none"}
    return ocr_engine.recognize_for_device(
        device, image, name, lang=lang, psm=psm, whitelist=whitelist, single_line=True)


def _recognize(runner: Any, image: Image.Image, name: str, *, psm: str = "7",
               lang: str = CHI, whitelist: str | None = None) -> str:
    return str(_recognize_detail(runner, image, name, psm=psm, lang=lang,
                                 whitelist=whitelist).get("text") or "")


def _extract(runner: Any, crop: Image.Image, label: str,
             variants: list[tuple[str, Image.Image]],
             parser: Callable[[str], Any], *, psm: str = "7",
             lang: str = CHI, whitelist: str | None = None,
             default: Any = None, min_confidence: float = 0.0) -> Any:
    """按变体顺序 OCR，直到解析出非空值；min_confidence>0 时低于阈值的数字读数直接跳过。"""
    for variant_label, variant in variants:
        try:
            detail = _recognize_detail(runner, variant, f"gp_{label}_{variant_label}",
                                       psm=psm, lang=lang, whitelist=whitelist)
        except Exception as exc:  # noqa: BLE001 - 识别异常按未命中处理
            if _is_stop_signal(exc):
                raise
            continue
        raw = str(detail.get("text") or "")
        if not raw.strip():
            continue
        if min_confidence > 0:
            try:
                confidence = float(detail.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if confidence < float(min_confidence):
                continue
        value = parser(raw)
        if value not in (None, ""):
            return value
    return default


def _find_tag_bands(frame: Image.Image) -> list[tuple[int, int]]:
    """按「佩戴中」蓝色标签主色定位徽章卡带（适配不同弹窗高度）。"""
    try:
        import numpy as np
    except Exception:  # noqa: BLE001 - 无 numpy 时跳过徽章名识别
        return []
    arr = np.asarray(frame.convert("RGB")).astype(int)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mask = (abs(r - 82) <= 40) & (abs(g - 163) <= 40) & (abs(b - 245) <= 24)
    y0, y1 = PROFILE_TAG_Y_RANGE
    x0, x1 = PROFILE_TAG_X_RANGE
    mask[:y0, :] = False
    mask[y1:, :] = False
    mask[:, :x0] = False
    mask[:, x1:] = False
    rows = mask.sum(axis=1)
    bands: list[tuple[int, int]] = []
    start: int | None = None
    last: int | None = None
    for y in range(y0, min(y1, arr.shape[0])):
        if rows[y] >= 35:
            if start is None:
                start = y
            last = y
        elif start is not None and last is not None and y - last > 14:
            if last - start >= 25:
                bands.append((start, last))
            start = None
            last = None
    if start is not None and last is not None and last - start >= 25:
        bands.append((start, last))
    return bands


def _extract_badge_name(runner: Any, frame: Image.Image) -> str:
    bands = _find_tag_bands(frame)
    if not bands:
        return ""
    tag_top, tag_bottom = bands[0]
    offset_top, offset_bottom = PROFILE_BADGE_NAME_OFFSET
    x0, x1 = PROFILE_BADGE_NAME_X
    box = (x0, tag_bottom + offset_top, x1, tag_bottom + offset_bottom)
    crop = _crop(frame, box)
    gray = _gray(crop)
    variants = [
        ("gray2x_p6", _scaled(gray, 2), "6"),
        ("gray2x_p7", _scaled(gray, 2), "7"),
        ("inv2x_p6", _scaled(ImageOps.invert(gray), 2), "6"),
        ("inv2x_p7", _scaled(ImageOps.invert(gray), 2), "7"),
    ]
    for variant_label, variant in _variants_dark(crop):
        variants.append((f"{variant_label}_p6", variant, "6"))
        variants.append((f"{variant_label}_p7", variant, "7"))
    for variant_label, variant, psm in variants:
        try:
            raw = _recognize(runner, variant, f"gp_badge_{variant_label}", psm=psm)
        except Exception as exc:  # noqa: BLE001
            if _is_stop_signal(exc):
                raise
            continue
        name = parse_active_badge(raw)
        if name:
            return name
    return ""


def _frame_delta(a: Image.Image, b: Image.Image) -> float:
    """粗粒度帧差（16×16 平均绝对差），用于确认弹窗已关闭回到花园。"""
    try:
        from PIL import ImageChops
        diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
        small = diff.resize((16, 16), Image.BOX).convert("RGB")
        raw = small.tobytes()
        return sum(raw) / 3.0 / max(1, 16 * 16)
    except Exception:  # noqa: BLE001 - 帧差不可用视为已返回
        return 0.0


def _engine_screenshot(engine: Any, runner: Any) -> Image.Image | None:
    getter = getattr(engine, "_screenshot", None)
    if callable(getter):
        shot = getter()
        if shot is not None:
            return shot
    getter = getattr(runner, "screenshot", None)
    if callable(getter):
        return getter()
    return None


def _engine_click(engine: Any, runner: Any, point: tuple[int, int]) -> None:
    virtual = map_point(point, (REF_W, REF_H), VIRTUAL_FRAME)
    clicker = getattr(engine, "_click", None)
    if callable(clicker):
        clicker(virtual)
        return
    runner.click(virtual)


def _wait(runner: Any, seconds: float) -> None:
    waiter = getattr(runner, "wait", None)
    if callable(waiter):
        waiter(seconds)
    else:
        time.sleep(min(float(seconds), 0.05))


def _log(runner: Any, text: str) -> None:
    log = getattr(runner, "log", None)
    if callable(log):
        try:
            log(text)
        except Exception:  # noqa: BLE001 - 日志失败不影响采集
            pass


def _open_profile_popup(engine: Any, runner: Any, frame: Image.Image) -> Image.Image | None:
    """点击左上角头像打开个人资料弹窗并返回弹窗帧（OCR 标题确认）。"""
    _engine_click(engine, runner, HOME_AVATAR)
    for attempt in range(2):
        _wait(runner, 1.0 if attempt == 0 else 0.8)
        shot = _engine_screenshot(engine, runner)
        if shot is None:
            continue
        popup = _normalize_frame(shot)
        title_text = _extract(
            runner, _crop(popup, PROFILE_TITLE_BOX), "title",
            [("raw", _crop(popup, PROFILE_TITLE_BOX))] +
            _variants_plain(_crop(popup, PROFILE_TITLE_BOX))[:1],
            lambda t: "ok" if "个人资料" in str(t) else None)
        if title_text:
            return popup
    return None


def _close_profile_popup(engine: Any, runner: Any, popup: Image.Image,
                         garden: Image.Image, *,
                         allow_back_fallback: bool = True) -> bool:
    """点击右上角 × 关闭弹窗并复核回到花园。

    Gate 23D P0：好友花园内严禁在未确认弹窗仍存在时发送 keyEvent Back（会把元服务
    直接退回桌面）——``allow_back_fallback=False`` 时仅点 × 并复核，绝不发送返回键。
    """
    _engine_click(engine, runner, PROFILE_CLOSE)
    _wait(runner, 0.8)
    shot = _engine_screenshot(engine, runner)
    if shot is not None:
        frame = _normalize_frame(shot)
        if _frame_delta(frame, garden) <= 14.0:
            return True
    if not allow_back_fallback:
        return False
    # 退回系统返回键（Harmony KeyCode Back = 2；仅在允许回退键的场景使用）
    device = getattr(runner, "device", None)
    sender = getattr(device, "_input", None)
    if callable(sender):
        try:
            sender("keyEvent", "Back")
        except Exception as exc:  # noqa: BLE001 - 返回键失败仅记录
            if _is_stop_signal(exc):
                raise
    _wait(runner, 0.8)
    shot = _engine_screenshot(engine, runner)
    if shot is None:
        return True
    frame = _normalize_frame(shot)
    return _frame_delta(frame, garden) <= 14.0


def _collect_fields(engine: Any, runner: Any, garden: Image.Image,
                    popup: Image.Image) -> dict[str, Any]:
    fields: dict[str, Any] = {}

    points_crop = _crop(garden, HOME_POINTS_BOX)
    fields["points"] = _extract(runner, points_crop, "points",
                                _variants_plain(points_crop), parse_points,
                                min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE)

    explored_crop = _crop(garden, HOME_EXPLORED_BOX)
    fields["explored_days"] = _extract(runner, explored_crop, "explored",
                                       _variants_plain(explored_crop), parse_explored_days,
                                       min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE)

    nick_crop = _crop(popup, PROFILE_NICK_BOX)
    fields["game_nickname"] = _extract(runner, nick_crop, "nick",
                                       _variants_white(nick_crop, scales=(3, 4)),
                                       parse_nickname, default="")

    id_crop = _crop(popup, PROFILE_ID_BOX)
    id_variants = [("w190_2x", _mask(id_crop, 190, dark_text=False, scale=2))]
    id_variants += _variants_plain(id_crop)[:2]
    fields["star_id"] = _extract(runner, id_crop, "id", id_variants, parse_star_id,
                                 default="",
                                 min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE)

    planet_crop = _crop(popup, PROFILE_PLANET_BOX)
    planet_variants = [("raw", planet_crop)]
    planet_variants += _variants_white(planet_crop, scales=(3,), thrs=(175,))
    fields["planets_count"] = _extract(
        runner, planet_crop, "planet", planet_variants,
        lambda t: parse_metric(t, "颗", allow_plain=False), psm="6",
        min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE)

    flowers_crop = _crop(popup, PROFILE_FLOWERS_BOX)
    fields["total_flowers"] = _extract(runner, flowers_crop, "flowers",
                                       _variants_plain(flowers_crop),
                                       lambda t: parse_metric(t, "朵", allow_plain=False),
                                       min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE)

    badges_crop = _crop(popup, PROFILE_BADGES_BOX)
    badge_variants = [("raw", badges_crop)]
    badge_variants += _variants_white(badges_crop, scales=(3,), thrs=(175,))
    fields["badges_count"] = _extract(
        runner, badges_crop, "badges", badge_variants,
        lambda t: parse_metric(t, "枚", allow_plain=False), psm="6",
        min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE)

    energy_crop = _crop(popup, PROFILE_ENERGY_BOX)
    fields["total_energy"] = _extract(
        runner, energy_crop, "energy", _variants_plain(energy_crop)[:1],
        parse_int_text, psm="7", lang=ENG, whitelist="0123456789",
        min_confidence=ocr_engine.DEFAULT_MIN_CONFIDENCE)

    fields["active_badge"] = _extract_badge_name(runner, popup)
    return fields


def _has_identity(fields: dict[str, Any]) -> bool:
    if str(fields.get("game_nickname") or "").strip():
        return True
    if str(fields.get("star_id") or "").strip():
        return True
    return any(fields.get(key) is not None for key in INT_FIELDS)


def capture_profile_card(engine: Any, runner: Any, garden_frame: Any, *,
                         allow_back_fallback: bool = True) -> dict[str, Any] | None:
    """Gate 22A-v2：在好友花园帧上点左上角头像 → OCR 好友资料卡 → 安全关闭。

    garden_frame 可为 PIL.Image 或 RGB ndarray；返回解析出的字段 dict，
    未识别到弹窗或身份字段为空时返回 None（绝不抛错阻塞采集）。
    Gate 23D P0：``allow_back_fallback=False`` 时关闭弹窗只点右上角 ×，
    绝不发送 keyEvent Back（好友花园内 Back 会退出鸿蒙星空元服务）。
    """
    try:
        if isinstance(garden_frame, Image.Image):
            garden = _normalize_frame(garden_frame)
        else:
            try:
                import numpy as np
                arr = np.asarray(garden_frame)
                if arr.ndim == 2:
                    garden = _normalize_frame(Image.fromarray(arr).convert("RGB"))
                else:
                    garden = _normalize_frame(Image.fromarray(arr[:, :, :3].astype("uint8"),
                                                              "RGB"))
            except Exception:  # noqa: BLE001
                return None
        popup = _open_profile_popup(engine, runner, garden)
        if popup is None:
            return None
        fields = _collect_fields(engine, runner, garden, popup)
        _close_profile_popup(engine, runner, popup, garden,
                             allow_back_fallback=allow_back_fallback)
        if not _has_identity(fields):
            return None
        return fields
    except Exception as exc:  # noqa: BLE001 - 资料卡采集失败不影响采花
        if _is_stop_signal(exc):
            raise
        _log(runner, f"[好友资料] 资料卡采集失败（忽略）：{type(exc).__name__}: {exc}")
        return None


def _summary_text(view: dict[str, Any]) -> str:
    def fmt(value: Any, fallback: str = "—") -> str:
        return f"{int(value):,}" if isinstance(value, int) else fallback
    parts = [
        f"{view.get('game_nickname') or '未知昵称'}（ID {view.get('star_id') or '—'}）",
        f"积分 {fmt(view.get('points'))}",
        f"已探索 {view.get('explored_days') if view.get('explored_days') is not None else '—'} 天",
    ]
    metrics = (f"星球 {fmt(view.get('planets_count'))} / 花朵 {fmt(view.get('total_flowers'))}"
               f" / 徽章 {fmt(view.get('badges_count'))} / 能量 {fmt(view.get('total_energy'))}")
    if view.get("active_badge"):
        parts.append(f"佩戴中 {view['active_badge']}")
    return " · ".join(parts) + " · " + metrics


def _now_timestamp(now: Any = None) -> int:
    if isinstance(now, bool):
        return int(time.time())
    if isinstance(now, int | float):
        return int(now)
    if isinstance(now, datetime):
        return int(now.timestamp())
    return int(time.time())


def collect_if_due(engine: Any, image: Any, *, now: Any = None) -> dict[str, Any] | None:
    """每日首次进园自动采集入口（异常隔离，停用信号原样上抛）。

    返回 None 表示无需处理（无归属用户）；返回 dict 描述本次结果：
      {"skipped": True} / {"collected": True, ...} / {"collected": False, "reason": ...}
    """
    runner = getattr(engine, "runner", None) or engine
    try:
        uid = int(getattr(runner, "owner_user_id", 0) or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid <= 0 or image is None:
        return None
    # 无 OCR 能力的 runner（旧测试假设备 / 未注入识别器）直接跳过，避免多余点击
    if not callable(getattr(getattr(runner, "device", None), "recognize", None)):
        return None
    today = game_day(now)
    row = db.q1("SELECT * FROM user_game_profile WHERE user_id = ?", (uid,))
    now_ts = _now_timestamp(now)
    if row is not None and _has_data(row):
        last_sync = int(row.get("profile_synced_at") or 0)
        if last_sync <= 0 and str(row.get("collected_day") or ""):
            last_sync = int(row.get("updated_at") or 0)
        refresh_pending = str(row.get("collected_day") or "") == ""
        if (last_sync > 0 and not refresh_pending
                and now_ts - last_sync < PROFILE_SYNC_INTERVAL_SECONDS):
            return {"skipped": True, "reason": "synced_recently",
                    "last_synced_at": last_sync}

    try:
        garden = _normalize_frame(image)
        popup = _open_profile_popup(engine, runner, garden)
        if popup is None:
            _log(runner, "[个人资料] 未识别到「个人资料」弹窗，跳过本次采集（不影响收种）。")
            return {"collected": False, "reason": "popup_not_found"}
        fields = _collect_fields(engine, runner, garden, popup)
        returned = _close_profile_popup(engine, runner, popup, garden)
        if not returned:
            _log(runner, "[个人资料] 关闭弹窗后未能确认回到花园。")
        if not _has_identity(fields):
            _log(runner, "[个人资料] OCR 未解析到有效字段，下次进园将重试（不影响收种）。")
            return {"collected": False, "reason": "ocr_empty", "fields": fields}
        saved = save_profile(uid, fields, day=today, now=now)
        _log(runner, f"[个人资料] 顺路同步完成（每 4 小时）：{_summary_text(saved)}")
        return {"collected": True, "returned_home": returned, "fields": saved,
                "summary": _summary_text(saved)}
    except Exception as exc:  # noqa: BLE001 - 任何识别/流程失败都不影响主收种
        if _is_stop_signal(exc):
            raise
        _log(runner, f"[个人资料] 采集失败（忽略，不影响收种）：{type(exc).__name__}: {exc}")
        return {"collected": False, "reason": "error",
                "error": f"{type(exc).__name__}: {exc}"}
