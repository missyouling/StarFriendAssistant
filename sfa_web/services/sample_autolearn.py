"""Gate 18B：种子栏 L2 语义兜底（OCR 找字 → 云端 VLM）与 L3 实证自动采集闭环。

背景
----
模板匹配（.95 主门槛）在作物图标换样式 / 新增作物时会连续失配，最终抛
`SeedBarUnavailable` 停机（实机 10:41:39–10:44:46 滚动 24 次后停机）。

分层兜底
--------
  · L1 = 既有模板匹配（不改阈值，不删原生路径）；
  · L2 = 本模块 `locate_seed()`：先在作物栏文字标签区做 OCR 找作物中文名
    （零 API 成本，支持精确与高相似度子串），OCR 未命中且云端视觉模型就绪时
    再走 VLM 定位图标中心（受配额 / 冷却保护，断网/无 Key/超时一律优雅降级）；
  · L3 = 只有拿到**游戏动作正向回执**（预选态复核一致 + 成功播种且画面确认）
    才把该图标裁成标准 80×90 样本，写入 `sample_assets(status='candidate')`，
    并落一份设备级模板让下一轮直接 L1 毫秒级命中。

铁律：没有正向回执绝不入库（`commit_verified_seed` 只由播种成功路径调用）。
"""
from __future__ import annotations

import base64
import io
import threading
import time
from difflib import SequenceMatcher
from typing import Any

import cv2
from PIL import Image

from ..farm_core import seedbar_calibration
from ..farm_core.farm import VIRTUAL
from . import sample_registry

# ---------------------------------------------------------------- 可调参数
OCR_SCALE = 2                     # 作物栏文字区放大倍数（Tesseract 对小字更稳）
NAME_SIMILARITY = 0.72            # 作物名相似度下限（精确/子串命中不受此限）
ICON_HALF_W = 40                  # 标准种子模板半宽（80×90，与 crops.save_template 一致）
ICON_HALF_H = 45
VLM_BUDGET_WINDOW = 600.0         # 云端 VLM 配额时间窗（秒）
VLM_BUDGET_MAX = 2                # 单窗最多调用次数（防刷额度）
VLM_COOLDOWN = 120.0              # 同一设备的 L2 VLM 兜底冷却（成功定位后才计时）
VLM_BOX_MIN_AREA = 0.002          # 图标框占作物栏裁剪面积下限（0.2%）
VLM_BOX_MAX_AREA = 0.60           # 上限（60%）：超过即视为模型框了整栏/整屏
VLM_BOX_IDEAL_AREA = (0.02, 0.25)  # 传给 propose_box 消歧 0..1000 / 像素坐标的合理图标面积范围
OCR_VARIANTS = ("原图", "灰度反色增强")

_vlm_lock = threading.Lock()
_vlm_budget = {"at": 0.0, "count": 0}
# Gate 19C：全局 UI / 订单 UI 控件自愈使用独立配额与冷却，不与种子栏 L2 互相挤占
_ui_vlm_lock = threading.Lock()
_ui_vlm_budget = {"at": 0.0, "count": 0}
UI_VLM_COOLDOWN = 120.0
UI_VLM_BOX_MIN_AREA = 0.0003      # 控件框占参照帧面积下限
UI_VLM_BOX_MAX_AREA = 0.50        # 上限：超过即视为框了整屏/整面板
UI_VLM_IDEAL_AREA = (0.0005, 0.30)
STAGE_CROP_SIZE = 48              # Gate 19C：成长阶段样本规范裁剪边长（VIRTUAL 坐标）
STAGE_SEEDLING_MIN_RATIO = 0.75   # 播后剩余 ≥75% 总周期 → 幼苗
STAGE_BUD_RATIO_RANGE = (0.15, 0.65)  # 中期 15%～65% → 花苞
STAGE_LABELS = {"seedling": "幼苗", "bud": "花苞", "mature": "成熟"}
STAGE_PHASES = ("seedling", "bud", "mature")

# Gate 19C：核心关键控件清单（category → key → 规格）
#   · texts：带文字控件优先零成本 OCR 的关键词（空元组表示纯图标，直接走 VLM）；
#   · roi：参照坐标系（global_ui=852×1920，order_ui=1260×2844）里的搜索范围；
#   · prompt：VLM 定位提示词片段。
UI_CONTROLS: dict[str, dict[str, dict[str, Any]]] = {
    "global_ui": {
        "go_space": {
            "label": "花园 · 前往星空", "page": "我的花园", "texts": ("前往星空", "前往星"),
            "roi": (80, 265, 772, 1010),
            "prompt": "the '前往星空' (go to starry sky) text button in a farming game garden page",
        },
        "return_garden": {
            "label": "星空 · 返回花园", "page": "星空", "texts": ("返回花园", "回到花园"),
            "roi": (175, 1390, 677, 1880),
            "prompt": "the bottom-center '返回花园' (return to garden) button on the starry sky page",
        },
        "basket": {
            "label": "收获 · 篮子", "page": "收获面板", "texts": ("一键收获", "收获篮", "收获"),
            "roi": (180, 1600, 650, 1820),
            "prompt": "the harvest basket button at the bottom of the mature crop panel",
        },
        "countdown_clock": {
            "label": "作物 · 倒计时图标", "page": "倒计时面板", "texts": (),
            "roi": (80, 800, 790, 1700),
            "prompt": "the small clock icon to the left of the countdown digits in the crop popup",
        },
        "seedbar_top": {
            "label": "作物栏顶部边界", "page": "作物栏", "texts": ("作物", "种子"),
            "roi": (0, 1560, 852, 1800),
            "prompt": "the top edge border of the horizontal seed tray bar at the bottom",
        },
    },
    "order_ui": {
        "entry": {
            "label": "花园订单 · 入口文字", "page": "我的花园", "texts": ("花园订单", "订单"),
            "roi": (100, 1500, 1160, 2760),
            "prompt": "the '花园订单' (garden orders) entry label below the order bubble in the garden",
        },
        "ready": {
            "label": "花园订单 · 提交绿勾", "page": "我的花园", "texts": (),
            "roi": (60, 600, 1200, 2300),
            "prompt": "the green check mark (ready to submit) badge on the garden order bubble",
        },
        "panel": {
            "label": "花园订单 · 标题", "page": "花园订单", "texts": ("花园订单",),
            "roi": (200, 200, 1060, 980),
            "prompt": "the '花园订单' title text at the top-center of the order panel",
        },
        "close": {
            "label": "花园订单 · 关闭按钮", "page": "花园订单", "texts": (),
            "roi": (560, 100, 1260, 1700),
            "prompt": "the round X close button at the top-right corner of the order panel",
        },
        "submit": {
            "label": "花园订单 · 提交按钮", "page": "花园订单", "texts": ("提交订单", "提交"),
            "roi": (150, 1200, 1110, 2760),
            "prompt": "the '提交' (submit) button inside the order panel",
        },
    },
}


def _clean(text: str) -> str:
    return "".join(str(text or "").split()).replace("，", "").replace("。", "")


def name_matches(text: str, crop_name: str) -> tuple[bool, float]:
    """OCR 文案与作物名匹配：精确 / 互为子串 / 相似度 ≥ NAME_SIMILARITY。"""
    left, right = _clean(text), _clean(crop_name)
    if not left or not right:
        return False, 0.0
    if left == right:
        return True, 1.0
    if right in left or left in right:
        return True, round(len(min(left, right, key=len)) / max(len(left), len(right)), 3)
    ratio = SequenceMatcher(None, left, right).ratio()
    return ratio >= NAME_SIMILARITY, round(ratio, 3)


# ---------------------------------------------------------------- 几何
def virtual_tray(runner, image):
    """返回当前帧的作物栏整框（VIRTUAL 坐标），识别不到返回 None。"""
    vision = getattr(runner, "vision", None)
    if vision is None:
        return None
    try:
        frame = vision.bgr(image)
    except Exception:  # noqa: BLE001
        return None
    tray = None
    try:
        if getattr(vision, "seedbar_positions", None) is not None:
            tray = vision.saved_seedbar(frame)
    except Exception:  # noqa: BLE001
        tray = None
    if tray is None:
        try:
            _score, tray = vision._locate_seedbar(frame)
        except Exception:  # noqa: BLE001
            tray = None
    return tray


def _icon_area(runner, tray):
    vision = getattr(runner, "vision", None)
    try:
        return vision.tray_icon_area(tray)
    except Exception:  # noqa: BLE001
        left, top, right, bottom = tray
        return left, top, right, bottom


def _seed_box(point) -> tuple[int, int, int, int]:
    x, y = int(point[0]), int(point[1])
    return x - ICON_HALF_W, y - ICON_HALF_H, x + ICON_HALF_W, y + ICON_HALF_H


def _valid_point(point, area) -> bool:
    """图标中心必须落在图标行内且不贴边（贴边图标被滚动视口裁切，不能当模板）。"""
    left, top, right, bottom = area
    x, y = point
    return (left + 20 <= x <= right - 20) and (top + 12 <= y <= bottom - 12)


# ---------------------------------------------------------------- L2-a：OCR 找字
def _parse_tsv(text: str) -> list[dict[str, Any]]:
    """把 tesseract tsv 输出解析成「行」列表（含并集框）。"""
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


def _ocr_variants(region):
    """依次产出 (标签, 图像)：原图 → 灰度自适应对比度反色，覆盖深底浅字 / 浅底深字。"""
    yield OCR_VARIANTS[0], region
    try:
        from PIL import ImageOps

        enhanced = ImageOps.autocontrast(region.convert("L"), cutoff=1)
        yield OCR_VARIANTS[1], ImageOps.invert(enhanced).convert("RGB")
    except Exception:  # noqa: BLE001 - 预处理失败只跳过该变体
        return


def locate_by_ocr(runner, image, crop_name: str, *, log=None) -> dict[str, Any] | None:
    """在作物栏文字标签区 OCR 找作物名，命中后按图标行中心换算图标中心坐标。"""
    tray = virtual_tray(runner, image)
    if tray is None:
        if log is not None:
            log("作物栏 OCR 找字：未定位到作物栏，跳过。")
        return None
    area = _icon_area(runner, tray)
    vision = runner.vision
    frame = vision.bgr(image)
    left, top, right, bottom = tray
    left, top = max(0, int(left)), max(0, int(top) - 5)
    right, bottom = min(frame.shape[1], int(right)), min(frame.shape[0], int(bottom) + 6)
    if right - left < 60 or bottom - top < 40:
        if log is not None:
            log("作物栏 OCR 找字：作物栏裁剪区域过小，跳过。")
        return None
    patch = frame[top:bottom, left:right]
    region = Image.fromarray(cv2.cvtColor(patch, cv2.COLOR_BGR2RGB))
    region = region.resize((region.width * OCR_SCALE, region.height * OCR_SCALE),
                           Image.Resampling.LANCZOS)
    best = None
    seen_words: list[str] = []
    for label, variant in _ocr_variants(region):
        try:
            raw = runner.device.recognize(variant, "seedbar_ocr", "chi_sim+eng", "6", tsv=True)
        except Exception as exc:  # noqa: BLE001 - OCR 不可用/失败按未命中处理
            if log is not None:
                log(f"作物栏 OCR 找字不可用，跳过：{type(exc).__name__}: {exc}")
            return None
        lines = _parse_tsv(raw)
        for line in lines:
            word = str(line["text"]).strip()
            if word and word not in seen_words:
                seen_words.append(word)
            ok, score = name_matches(line["text"], crop_name)
            if not ok:
                continue
            if best is None or score > best[0]:
                best = (score, line, label)
        if best is not None:
            break
    if log is not None:
        if seen_words:
            log(f"作物栏 OCR 候选词（{len(seen_words)} 个）：{' / '.join(seen_words[:12])}。")
        else:
            log("作物栏 OCR 未识别到可读作物名。")
    if best is None:
        return None
    score, line, label = best
    box = [value / OCR_SCALE for value in line["box"]]
    label_center_x = left + (box[0] + box[2]) / 2.0
    icon_center_y = (area[1] + area[3]) / 2.0
    point = (int(round(label_center_x)), int(round(icon_center_y)))
    if not _valid_point(point, area):
        if log is not None:
            log(f"作物栏 OCR 命中『{line['text']}』但图标中心 {point} 超出图标行 "
                f"{tuple(int(v) for v in area)}（图标被视口裁切），未采用。")
        return None
    if log is not None:
        log(f"作物栏 OCR 命中『{line['text']}』（{label}，相似度 {float(score):.2f}），换算图标中心 {point}。")
    return {
        "crop": crop_name, "point": point, "box": _seed_box(point), "source": "ocr",
        "text": line["text"], "similarity": float(score), "ocr_variant": label,
        "label_box": [round(left + box[0]), round(top + box[1]),
                      round(left + box[2]), round(top + box[3])],
    }


# ---------------------------------------------------------------- L2-b：云端 VLM
def _take_vlm_budget(now: float | None = None) -> bool:
    moment = float(now if now is not None else time.monotonic())
    with _vlm_lock:
        started_at = float(_vlm_budget["at"] or 0.0)
        if started_at <= 0.0 or moment - started_at > VLM_BUDGET_WINDOW:
            _vlm_budget["at"] = moment
            _vlm_budget["count"] = 0
        if int(_vlm_budget["count"]) >= VLM_BUDGET_MAX:
            return False
        _vlm_budget["count"] = int(_vlm_budget["count"]) + 1
        return True


def reset_vlm_budget() -> None:
    """测试用：重置云端 VLM 配额窗口（含控件自愈独立配额）。"""
    with _vlm_lock:
        _vlm_budget["at"] = 0.0
        _vlm_budget["count"] = 0
    with _ui_vlm_lock:
        _ui_vlm_budget["at"] = 0.0
        _ui_vlm_budget["count"] = 0


def vlm_quota_state(now: float | None = None) -> dict[str, Any]:
    """当前配额/冷却状态（供设置页展示）。"""
    moment = float(now if now is not None else time.monotonic())
    with _vlm_lock:
        started_at = float(_vlm_budget["at"] or 0.0)
        active = started_at > 0.0 and moment - started_at <= VLM_BUDGET_WINDOW
        used = int(_vlm_budget["count"]) if active else 0
        remaining = max(0, VLM_BUDGET_MAX - used)
        reset_in = 0 if not active else max(0, int(VLM_BUDGET_WINDOW - (moment - float(_vlm_budget["at"]))))
    return {"window_seconds": int(VLM_BUDGET_WINDOW), "limit": VLM_BUDGET_MAX,
            "used": used, "remaining": remaining, "reset_in_seconds": reset_in}


def game_vlm_enabled(runner: Any) -> bool:
    """Gate 23A：游戏业务（样本自学习兜底）是否允许调用云端视觉模型，默认关闭。"""
    fn = getattr(runner, "live_setting", None)
    if not callable(fn):
        return False
    try:
        return bool(fn("cloud_vlm_assist", False))
    except Exception:  # noqa: BLE001 - 读取失败按关闭处理
        return False


def locate_by_vlm(runner, image, crop_name: str, *, log=None) -> dict[str, Any] | None:
    """云端视觉模型兜底：请模型返回目标作物图标框，再做几何边界校验。"""
    if not game_vlm_enabled(runner):
        if log is not None:
            log("云端视觉模型兜底未触发：游戏业务默认不依赖云端 VLM（cloud_vlm_assist 未开启）。")
        return None
    try:
        endpoint = runner._cloud_model_endpoint()
    except Exception:  # noqa: BLE001
        endpoint = None
    if not endpoint:
        if log is not None:
            log("云端视觉模型兜底未触发：未配置可用视觉模型（或 cloud_vlm_assist 已关闭）。")
        return None
    now = time.monotonic()
    last = float(getattr(runner, "_l2_vlm_at", 0.0) or 0.0)
    # 注意：last=0 表示「本设备从未调用过」，不能拿它当冷却起点（新启动的主机 uptime 可能 < 冷却时长）；
    # 冷却只由「上一次成功定位」计时，异常框不会再锁死后续真正需要的兜底。
    if last > 0.0 and now - last < VLM_COOLDOWN:
        if log is not None:
            log(f"云端视觉模型兜底未触发：冷却中（剩余 {int(VLM_COOLDOWN - (now - last))} 秒）。")
        return None
    tray = virtual_tray(runner, image)
    if tray is None:
        if log is not None:
            log("云端视觉模型兜底未触发：未定位到作物栏。")
        return None
    area = _icon_area(runner, tray)
    frame = runner.vision.bgr(image)
    left, top, right, bottom = tray
    left, top = max(0, int(left)), max(0, int(top) - 5)
    right, bottom = min(frame.shape[1], int(right)), min(frame.shape[0], int(bottom) + 6)
    if right - left < 60 or bottom - top < 40:
        if log is not None:
            log("云端视觉模型兜底未触发：作物栏裁剪区域过小。")
        return None
    patch = frame[top:bottom, left:right]
    view = Image.fromarray(cv2.cvtColor(patch, cv2.COLOR_BGR2RGB))
    if view.width > 520:
        view = view.resize((520, round(view.height * 520 / view.width)), Image.Resampling.LANCZOS)
    if not _take_vlm_budget(now):
        if log is not None:
            log("云端视觉模型兜底未触发：已达本轮配额上限（每 10 分钟 2 次），稍后自动重试。")
        return None
    prompt = ("This is a horizontal seed tray of a farming game. Find the icon whose caption below it reads "
              f"\"{crop_name}\". Return the box of that single plant icon itself (exclude the caption text and "
              "neighbouring icons). Output left, top, right, bottom as integers from 0 to 1000 relative to "
              "the image size. ")
    started = time.monotonic()
    try:
        box = seedbar_calibration.propose_box(
            view, "seed_icon", prompt,
            base_url=endpoint.get("base_url"), api_key=endpoint.get("api_key"),
            model=endpoint.get("model"), timeout=endpoint.get("timeout"),
            fallback=endpoint.get("fallback"), log=log, area_range=VLM_BOX_IDEAL_AREA)
    except Exception as exc:  # noqa: BLE001 - 断网/无 Key/超时/解析失败一律降级
        if log is not None:
            log(f"云端视觉模型兜底不可用（已降级）：{type(exc).__name__}: {exc}")
        return None
    elapsed_ms = (time.monotonic() - started) * 1000.0
    if not box:
        if log is not None:
            log(f"云端视觉模型调用完成：耗时 {elapsed_ms:.0f}ms，未返回可用图标框。")
        return None
    sx = (right - left) / float(view.width)
    sy = (bottom - top) / float(view.height)
    vx0, vy0 = left + box[0] * sx, top + box[1] * sy
    vx1, vy1 = left + box[2] * sx, top + box[3] * sy
    center = (int(round((vx0 + vx1) / 2.0)), int(round((vy0 + vy1) / 2.0)))
    width, height = vx1 - vx0, vy1 - vy0
    box_fraction = ((box[2] - box[0]) / float(view.width)) * ((box[3] - box[1]) / float(view.height))
    if not _valid_point(center, area):
        if log is not None:
            log(f"云端视觉模型兜底未采用：图标中心 {center} 超出图标行 "
                f"{tuple(int(v) for v in area)}（框 {[int(round(v)) for v in (vx0, vy0, vx1, vy1)]}）。")
        return None
    if not (VLM_BOX_MIN_AREA <= box_fraction <= VLM_BOX_MAX_AREA):
        if log is not None:
            log(f"云端视觉模型给出的图标框尺寸异常，未采用：像素框 "
                f"{[int(round(v)) for v in (vx0, vy0, vx1, vy1)]}，"
                f"{int(round(width))}×{int(round(height))}，"
                f"面积占比 {box_fraction * 100:.1f}%（允许 "
                f"{VLM_BOX_MIN_AREA * 100:.1f}%~{VLM_BOX_MAX_AREA * 100:.0f}%）。")
        return None
    runner._l2_vlm_at = now
    if log is not None:
        log(f"云端视觉模型兜底已调用：耗时 {elapsed_ms:.0f}ms，返回框 "
            f"{[int(round(v)) for v in (vx0, vy0, vx1, vy1)]}，"
            f"{int(round(width))}×{int(round(height))}（面积占比 {box_fraction * 100:.1f}%），"
            f"图标中心 {center}。")
    return {
        "crop": crop_name, "point": center, "box": _seed_box(center), "source": "vlm",
        "text": "", "similarity": 0.0,
        "vlm_box": [int(round(vx0)), int(round(vy0)), int(round(vx1)), int(round(vy1))],
    }


# ---------------------------------------------------------------- L2 总入口
def locate_seed(runner, image, crop_name: str, *, allow_vlm: bool = True,
                log=None) -> dict[str, Any] | None:
    """L2 语义兜底：先 OCR 找字（零 API 成本），未命中再按配额走云端 VLM。"""
    crop_name = str(crop_name or "").strip()
    if not crop_name:
        return None
    candidate = locate_by_ocr(runner, image, crop_name, log=log)
    if candidate is not None:
        return candidate
    if not allow_vlm:
        if log is not None:
            log("L2 语义兜底：OCR 未命中，云端视觉模型兜底已关闭（allow_vlm=False）。")
        return None
    if log is not None:
        log(f"L2 语义兜底：OCR 未找到『{crop_name}』，尝试云端视觉模型定位图标。")
    candidate = locate_by_vlm(runner, image, crop_name, log=log)
    if candidate is None and log is not None:
        log(f"L2 语义兜底：云端视觉模型也未定位到『{crop_name}』。")
    return candidate


# ---------------------------------------------------------------- L3 实证入库
def _device_icon_path(runner, crop_name: str):
    positions = getattr(runner.vision, "seedbar_positions", None)
    if positions is None:
        return None
    try:
        return seedbar_calibration.seed_template_path(positions, crop_name)
    except Exception:  # noqa: BLE001
        return None


def _crop_icon(image: Image.Image, point: tuple[int, int]) -> Image.Image | None:
    """按 VIRTUAL 坐标换算到当前截图比例，裁出标准 80×90 图标（与采集接口一致）。"""
    scale = image.width / float(VIRTUAL[0])
    x, y = int(round(point[0] * scale)), int(round(point[1] * scale))
    dx, dy = int(round(ICON_HALF_W * scale)), int(round(ICON_HALF_H * scale))
    box = (max(0, x - dx), max(0, y - dy), min(image.width, x + dx), min(image.height, y + dy))
    if box[2] - box[0] < 24 or box[3] - box[1] < 24:
        return None
    return image.crop(box)


def commit_verified_seed(runner, image: Image.Image, candidate: dict[str, Any], *,
                         log=None) -> dict[str, Any] | None:
    """L3：正向回执通过后，裁剪图标 → 写设备模板 + 登记候选样本（幂等）。

    返回登记后的样本 dict（未开启自动采集或裁剪失败返回 None）。
    """
    if not sample_registry.get_policy().get("sample_auto_collect_enabled", True):
        if log is not None:
            log("自动采集策略已关闭（sample_auto_collect_enabled=false），本次不写入样本字典。")
        return None
    crop_name = str(candidate.get("crop") or getattr(runner, "crop_name", "") or "").strip()
    if not crop_name:
        return None
    icon = _crop_icon(image, candidate["point"])
    if icon is None:
        if log is not None:
            log("自动采集裁剪失败（图标区域超出画面），本次不入库。")
        return None
    # 1) 设备级模板立即生效：下一轮 L1 直接命中，不再触发 L2
    path = _device_icon_path(runner, crop_name)
    if path is not None:
        try:
            seedbar_calibration.save_device_seed(icon, path)
            runner.device_seed = (path, None, None)
        except OSError as exc:
            if log is not None:
                log(f"设备级模板写入失败（不影响样本字典登记）：{type(exc).__name__}: {exc}")
    # 2) 样本字典登记为待审候选（scope=user，影子目录 candidates/）
    buffer = io.BytesIO()
    icon.save(buffer, format="PNG")
    payload = base64.b64encode(buffer.getvalue()).decode("ascii")
    user_id = int(getattr(runner, "owner_user_id", 0) or 0) or None
    device = getattr(runner, "device", None)
    fingerprint = str(getattr(device, "verified_fingerprint", "") or "")
    params = {
        "crop": crop_name,
        "point": [int(candidate["point"][0]), int(candidate["point"][1])],
        "l2_source": candidate.get("source") or "",
        "l2_text": str(candidate.get("text") or "")[:80],
        "similarity": float(candidate.get("similarity") or 0.0),
        "receipt": "sow_confirmed",
    }
    left, top, right, bottom = _seed_box(candidate["point"])
    roi = [round(max(0.0, min(1.0, left / VIRTUAL[0])), 4),
           round(max(0.0, min(1.0, top / VIRTUAL[1])), 4),
           round(max(0.0, min(1.0, right / VIRTUAL[0])), 4),
           round(max(0.0, min(1.0, bottom / VIRTUAL[1])), 4)]
    try:
        record = sample_registry.register_auto_candidate(
            category="crop_seed", name=crop_name, image_base64=payload,
            source=str(candidate.get("source") or "auto_learn"),
            user_id=user_id, device_fingerprint=fingerprint,
            screen_size=f"{image.width}x{image.height}", threshold=0.95,
            roi=roi, params=params, ref_width=VIRTUAL[0],
            ref_height=VIRTUAL[1],
            note=("L2 语义定位 + 播种正向回执自动采集"
                  + (f"（OCR：{candidate.get('text')}）" if candidate.get("text") else "")))
    except (ValueError, OSError) as exc:
        if log is not None:
            log(f"候选样本登记失败：{type(exc).__name__}: {exc}")
        return None
    sample_registry.note_hit(int(record["id"]))
    if log is not None:
        how = "OCR 找字" if candidate.get("source") == "ocr" else "云端视觉模型"
        log(f"已通过{how}定位『{crop_name}』并完成播种回执验证："
            f"样本已登记为待审候选（id={record['id']}，来源 {candidate.get('source')}），"
            "下一轮将直接走模板匹配。")
    promoted = sample_registry.maybe_auto_promote(int(record["id"]))
    if promoted and log is not None:
        log(f"策略命中自动转正：『{crop_name}』已晋升为全局共享样本（id={promoted.get('id')}）。")
    return record


def note_seed_miss(runner, crop_name: str, *, log=None) -> bool:
    """L1/L2 都没找到该作物时记一次失配；连续失配达阈值自动降级并删除失效设备模板。

    返回 True 表示样本刚被降级（调用方应重新采集）。
    """
    crop_name = str(crop_name or "").strip()
    if not crop_name:
        return False
    device = getattr(runner, "device", None)
    record = sample_registry.seed_sample_for(
        int(getattr(runner, "owner_user_id", 0) or 0) or None, crop_name,
        device_fp=str(getattr(device, "verified_fingerprint", "") or ""),
        screen_size="")
    if record is None:
        return False
    before = str(record.get("status") or "")
    updated = sample_registry.note_miss(int(record["id"]))
    if not updated or str(updated.get("status") or "") == before:
        return False
    if str(updated.get("status")) != "deprecated":
        return False
    path = _device_icon_path(runner, crop_name)
    if path is not None:
        try:
            path.unlink(missing_ok=True)
            runner.device_seed = (None, None, None)
        except OSError:
            pass
    runner.seed_template = None
    if log is not None:
        log(f"『{crop_name}』样本连续失配已降级，将重新采集（下一次 L2 命中后自动覆盖）。")
    return True


def selection_track(runner, candidate: dict[str, Any]) -> None:
    """记录本轮 L2 候选，供预选态复核与播种后入库使用。"""
    runner._l2_seed_candidate = dict(candidate)


def clear_track(runner) -> None:
    runner._l2_seed_candidate = None


# ================================================================ Gate 19C：成长阶段自动采集
def stage_sample_name(crop_name: str, stage: str) -> str:
    """成长阶段样本规范名：`{crop}·幼苗` / `{crop}·花苞` / `{crop}·成熟`。"""
    label = STAGE_LABELS.get(str(stage or ""))
    if not label:
        raise ValueError("成长阶段只能是 seedling / bud / mature")
    return f"{crop_name}·{label}"


def classify_stage_ratio(remaining_seconds: Any, total_minutes: Any) -> str | None:
    """按「剩余时间 / 总成熟时间」判定阶段：≥75% 幼苗，15%~65% 花苞，其余不采集。"""
    try:
        total = float(total_minutes) * 60.0
        remaining = float(remaining_seconds)
    except (TypeError, ValueError):
        return None
    if total <= 0 or remaining < 0:
        return None
    ratio = remaining / total
    if ratio >= STAGE_SEEDLING_MIN_RATIO:
        return "seedling"
    low, high = STAGE_BUD_RATIO_RANGE
    if low <= ratio <= high:
        return "bud"
    return None


def _crop_square(image, point, side_virtual):
    """按 VIRTUAL 坐标换算，在无损原图上裁出正方形区域（避开格线的规范尺寸）。"""
    scale_x = image.width / float(VIRTUAL[0])
    scale_y = image.height / float(VIRTUAL[1])
    cx = int(round(float(point[0]) * scale_x))
    cy = int(round(float(point[1]) * scale_y))
    half_x = max(8, int(round(side_virtual * scale_x / 2.0)))
    half_y = max(8, int(round(side_virtual * scale_y / 2.0)))
    box = (max(0, cx - half_x), max(0, cy - half_y),
           min(image.width, cx + half_x), min(image.height, cy + half_y))
    if box[2] - box[0] < 16 or box[3] - box[1] < 16:
        return None
    return image.crop(box)


def observe_crop_stage(runner, image, point, *, state: str, remaining_seconds: Any = None,
                       total_minutes: Any = None, crop_name: str = "", log=None):
    """Gate 19C：复用本轮干净花园帧，按点击回执真值自动采集成长阶段样本（0 额外截图 / 0 API）。

    铁律：只在「播种/巡检点击回执确认」后调用；同 (crop_stage, name) 已存在生效或
    待审候选样本时直接跳过；任何异常只记轻量日志，绝不影响正常种植。
    """
    try:
        if not sample_registry.get_policy().get("sample_auto_collect_enabled", True):
            if log is not None:
                log("自动采集策略已关闭（sample_auto_collect_enabled=false），跳过成长阶段采集。")
            return None
        crop = str(crop_name or getattr(runner, "crop_name", "") or "").strip()
        if not crop:
            return None
        minutes = total_minutes if total_minutes is not None else getattr(runner, "minutes", 0)
        if state == "mature":
            stage = "mature"
        elif state == "growing":
            stage = classify_stage_ratio(remaining_seconds, minutes)
        else:
            return None
        if not stage:
            return None
        name = stage_sample_name(crop, stage)
        if sample_registry.live_sample_exists("crop_stage", name):
            if log is not None:
                log(f"成长阶段样本『{name}』已存在（生效或待审候选），跳过重复采集。")
            return None
        patch = _crop_square(image, point, STAGE_CROP_SIZE)
        if patch is None:
            if log is not None:
                log(f"成长阶段样本『{name}』裁剪区域无效，本次不采集。")
            return None
        buffer = io.BytesIO()
        patch.save(buffer, format="PNG")
        payload = base64.b64encode(buffer.getvalue()).decode("ascii")
        try:
            remaining_value = int(round(float(remaining_seconds))) if remaining_seconds is not None else None
        except (TypeError, ValueError):
            remaining_value = None
        try:
            total_value = int(round(float(minutes))) if minutes not in (None, "") else 0
        except (TypeError, ValueError):
            total_value = 0
        params = {"crop": crop, "stage": stage, "remaining_seconds": remaining_value,
                  "total_minutes": total_value}
        half = STAGE_CROP_SIZE / 2.0
        roi = [round(max(0.0, min(1.0, (float(point[0]) - half) / VIRTUAL[0])), 4),
               round(max(0.0, min(1.0, (float(point[1]) - half) / VIRTUAL[1])), 4),
               round(max(0.0, min(1.0, (float(point[0]) + half) / VIRTUAL[0])), 4),
               round(max(0.0, min(1.0, (float(point[1]) + half) / VIRTUAL[1])), 4)]
        user_id = int(getattr(runner, "owner_user_id", 0) or 0) or None
        device = getattr(runner, "device", None)
        fingerprint = str(getattr(device, "verified_fingerprint", "") or "")
        record = sample_registry.register_auto_candidate(
            category="crop_stage", name=name, image_base64=payload, source="auto_learn",
            user_id=user_id, device_fingerprint=fingerprint,
            screen_size=f"{image.width}x{image.height}", threshold=None, roi=roi,
            params=params, ref_width=VIRTUAL[0], ref_height=VIRTUAL[1],
            note=f"成长阶段自动采集（{STAGE_LABELS[stage]}，点击回执 {state}）")
        sample_registry.note_hit(int(record["id"]))
        if log is not None:
            log(f"已自动采集成长阶段样本『{name}』（candidate #{record['id']}），等待审核或自动转正。")
        promoted = sample_registry.maybe_auto_promote(int(record["id"]))
        if promoted and log is not None:
            log(f"策略命中自动转正：成长阶段样本『{name}』已晋升为全局共享样本（id={promoted.get('id')}）。")
        return record
    except Exception as exc:  # noqa: BLE001 - 采集异常绝不影响正常种植
        if log is not None:
            log(f"成长阶段自动采集跳过（忽略）：{type(exc).__name__}: {exc}")
        return None


# ================================================================ Gate 19C：控件缺失/失配自愈
def _control_ref(category: str) -> tuple[int, int]:
    if category == "order_ui":
        return sample_registry.ORDER_REF
    return VIRTUAL


def control_spec(category: str, name: str) -> dict[str, Any] | None:
    spec = UI_CONTROLS.get(str(category or ""), {}).get(str(name or ""))
    return dict(spec) if spec else None


def _clamp_box_to_roi(box, roi) -> tuple[int, int, int, int] | None:
    left, top, right, bottom = (float(v) for v in box)
    rx0, ry0, rx1, ry1 = roi
    left, right = max(rx0, left), min(rx1, right)
    top, bottom = max(ry0, top), min(ry1, bottom)
    if right - left < 6 or bottom - top < 6:
        return None
    return int(round(left)), int(round(top)), int(round(right)), int(round(bottom))


def _ref_to_pixels(image, box, ref):
    sx = image.width / float(ref[0])
    sy = image.height / float(ref[1])
    return (max(0, int(round(box[0] * sx))), max(0, int(round(box[1] * sy))),
            min(image.width, int(round(box[2] * sx))), min(image.height, int(round(box[3] * sy))))


def locate_control_by_ocr(runner, image, category: str, name: str, *, log=None) -> dict[str, Any] | None:
    """带文字控件优先零成本 OCR 定位：在控件 ROI 内找关键词并按参照坐标返回框。"""
    spec = control_spec(category, name)
    if spec is None:
        return None
    texts = tuple(spec.get("texts") or ())
    if not texts:
        if log is not None:
            log(f"控件自愈『{spec['label']}』无文字可读，跳过 OCR，直接尝试云端视觉模型。")
        return None
    ref = _control_ref(category)
    roi = spec["roi"]
    px = _ref_to_pixels(image, roi, ref)
    if px[2] - px[0] < 32 or px[3] - px[1] < 24:
        return None
    region = image.crop(px)
    crop_w, crop_h = px[2] - px[0], px[3] - px[1]
    scale = OCR_SCALE if crop_w < 520 else 1
    if scale != 1:
        region = region.resize((crop_w * scale, crop_h * scale), Image.Resampling.LANCZOS)
    best = None
    seen: list[str] = []
    for _label, variant in _ocr_variants(region):
        try:
            raw = runner.device.recognize(variant, f"{name}_ocr", "chi_sim+eng", "6", tsv=True)
        except Exception as exc:  # noqa: BLE001 - OCR 不可用/失败按未命中处理
            if log is not None:
                log(f"控件自愈 OCR 不可用（已降级）：{type(exc).__name__}: {exc}")
            return None
        for line in _parse_tsv(raw):
            word = str(line.get("text") or "").strip()
            cleaned = _clean(word)
            if word and word not in seen:
                seen.append(word)
            for text in texts:
                target = _clean(text)
                if not target or target not in cleaned:
                    continue
                score = len(target) / float(max(1, len(cleaned)))
                if best is None or score > best[0]:
                    best = (score, line, text)
                break
        if best is not None:
            break
    if log is not None:
        if seen:
            log(f"控件自愈 OCR 候选词（{spec['label']}）：{' / '.join(seen[:8])}。")
        else:
            log(f"控件自愈 OCR 未在「{spec['label']}」区域识别到文字。")
    if best is None:
        return None
    score, line, matched = best
    # OCR 框位于放大后的区域图：先除以放大倍数还原到原图像素，再换算回参照坐标系
    left, top, right, bottom = (value / float(scale) for value in line["box"])
    roi_w, roi_h = float(roi[2] - roi[0]), float(roi[3] - roi[1])
    box = (roi[0] + left * roi_w / crop_w, roi[1] + top * roi_h / crop_h,
           roi[0] + right * roi_w / crop_w, roi[1] + bottom * roi_h / crop_h)
    clamped = _clamp_box_to_roi(box, roi)
    if clamped is None:
        if log is not None:
            log(f"控件自愈 OCR 命中『{matched}』但框超出合理范围，未采用。")
        return None
    point = ((clamped[0] + clamped[2]) / 2.0, (clamped[1] + clamped[3]) / 2.0)
    if log is not None:
        log(f"控件自愈 OCR 命中『{matched}』（『{spec['label']}』），框 {clamped}，中心 {point}。")
    return {"category": category, "name": name, "label": spec["label"], "source": "ocr",
            "box": clamped, "point": (int(round(point[0])), int(round(point[1]))),
            "text": str(line.get("text") or ""), "similarity": 1.0, "ref": ref}


def _take_ui_vlm_budget(now: float | None = None) -> bool:
    moment = float(now if now is not None else time.monotonic())
    with _ui_vlm_lock:
        started_at = float(_ui_vlm_budget["at"] or 0.0)
        if started_at <= 0.0 or moment - started_at > VLM_BUDGET_WINDOW:
            _ui_vlm_budget["at"] = moment
            _ui_vlm_budget["count"] = 0
        if int(_ui_vlm_budget["count"]) >= VLM_BUDGET_MAX:
            return False
        _ui_vlm_budget["count"] = int(_ui_vlm_budget["count"]) + 1
        return True


def ui_vlm_quota_state(now: float | None = None) -> dict[str, Any]:
    moment = float(now if now is not None else time.monotonic())
    with _ui_vlm_lock:
        started_at = float(_ui_vlm_budget["at"] or 0.0)
        active = started_at > 0.0 and moment - started_at <= VLM_BUDGET_WINDOW
        used = int(_ui_vlm_budget["count"]) if active else 0
        return {"window_seconds": int(VLM_BUDGET_WINDOW), "limit": VLM_BUDGET_MAX,
                "used": used, "remaining": max(0, VLM_BUDGET_MAX - used)}


def locate_control_by_vlm(runner, image, category: str, name: str, *, log=None) -> dict[str, Any] | None:
    """无文字 / OCR 未命中时，用云端视觉模型 propose_box 定位缺失控件框。"""
    spec = control_spec(category, name)
    if spec is None:
        return None
    if not game_vlm_enabled(runner):
        if log is not None:
            log(f"控件自愈『{spec['label']}』未触发 VLM：游戏业务默认不依赖云端 VLM（cloud_vlm_assist 未开启）。")
        return None
    try:
        endpoint = runner._cloud_model_endpoint()
    except Exception:  # noqa: BLE001
        endpoint = None
    if not endpoint:
        if log is not None:
            log(f"控件自愈『{spec['label']}』未触发 VLM：未配置可用视觉模型（或 cloud_vlm_assist 已关闭）。")
        return None
    now = time.monotonic()
    last = float(getattr(runner, "_ui_vlm_at", 0.0) or 0.0)
    if last > 0.0 and now - last < UI_VLM_COOLDOWN:
        if log is not None:
            log(f"控件自愈『{spec['label']}』VLM 冷却中（剩余 {int(UI_VLM_COOLDOWN - (now - last))} 秒），本次降级。")
        return None
    ref = _control_ref(category)
    roi = spec["roi"]
    px = _ref_to_pixels(image, roi, ref)
    if px[2] - px[0] < 24 or px[3] - px[1] < 24:
        return None
    patch = image.crop(px)
    view = patch
    if view.width > 520:
        view = view.resize((520, max(1, round(view.height * 520 / view.width))), Image.Resampling.LANCZOS)
    if not _take_ui_vlm_budget(now):
        if log is not None:
            log(f"控件自愈『{spec['label']}』VLM 已达本轮配额上限（每 10 分钟 {VLM_BUDGET_MAX} 次），稍后自动重试。")
        return None
    prompt = ("This is a screenshot crop of a mobile farming game. Locate " + str(spec["prompt"])
              + ". Return the tight box of that single UI control only, as left, top, right, bottom "
              "integers from 0 to 1000 relative to this crop image.")
    started = time.monotonic()
    try:
        box = seedbar_calibration.propose_box(
            view, f"ui_{name}", prompt,
            base_url=endpoint.get("base_url"), api_key=endpoint.get("api_key"),
            model=endpoint.get("model"), timeout=endpoint.get("timeout"),
            fallback=endpoint.get("fallback"), log=log, area_range=UI_VLM_IDEAL_AREA)
    except Exception as exc:  # noqa: BLE001 - 断网/无 Key/超时/解析失败一律降级
        if log is not None:
            log(f"控件自愈『{spec['label']}』VLM 不可用（已降级）：{type(exc).__name__}: {exc}")
        return None
    elapsed_ms = (time.monotonic() - started) * 1000.0
    if not box:
        if log is not None:
            log(f"控件自愈『{spec['label']}』VLM 调用完成：耗时 {elapsed_ms:.0f}ms，未返回可用框。")
        return None
    roi_w, roi_h = float(roi[2] - roi[0]), float(roi[3] - roi[1])
    ref_box = (roi[0] + box[0] / float(view.width) * roi_w,
               roi[1] + box[1] / float(view.height) * roi_h,
               roi[0] + box[2] / float(view.width) * roi_w,
               roi[1] + box[3] / float(view.height) * roi_h)
    clamped = _clamp_box_to_roi(ref_box, roi)
    if clamped is None:
        if log is not None:
            log(f"控件自愈『{spec['label']}』VLM 框超出合理范围，未采用。")
        return None
    frame_area = float(ref[0] * ref[1])
    fraction = ((clamped[2] - clamped[0]) * (clamped[3] - clamped[1])) / frame_area
    if not (UI_VLM_BOX_MIN_AREA <= fraction <= UI_VLM_BOX_MAX_AREA):
        if log is not None:
            log(f"控件自愈『{spec['label']}』VLM 框尺寸异常（面积占比 {fraction * 100:.2f}%），未采用。")
        return None
    runner._ui_vlm_at = now
    point = ((clamped[0] + clamped[2]) / 2.0, (clamped[1] + clamped[3]) / 2.0)
    if log is not None:
        log(f"控件自愈『{spec['label']}』VLM 已定位：耗时 {elapsed_ms:.0f}ms，框 {clamped}，中心 {point}。")
    return {"category": category, "name": name, "label": spec["label"], "source": "vlm",
            "box": clamped, "point": (int(round(point[0])), int(round(point[1]))),
            "text": "", "similarity": 0.0, "ref": ref}


def locate_control(runner, image, category: str, name: str, *, allow_vlm: bool = True,
                   log=None) -> dict[str, Any] | None:
    """控件定位总入口：带文字控件先 OCR（零成本），未命中再按独立配额走 VLM。"""
    spec = control_spec(category, name)
    if spec is None:
        if log is not None:
            log(f"控件自愈：未知控件 {category}/{name}，跳过。")
        return None
    if spec.get("texts"):
        candidate = locate_control_by_ocr(runner, image, category, name, log=log)
        if candidate is not None:
            return candidate
    if not allow_vlm:
        if log is not None:
            log(f"控件自愈『{spec['label']}』：OCR 未命中且 VLM 已关闭（allow_vlm=False）。")
        return None
    return locate_control_by_vlm(runner, image, category, name, log=log)


def commit_verified_control(runner, image, candidate: dict[str, Any], *, receipt: str = "",
                            log=None) -> dict[str, Any] | None:
    """控件自愈入库：仅在正向回执 / 双帧复核通过后，从无损原图裁剪并登记候选样本。"""
    if not sample_registry.get_policy().get("sample_auto_collect_enabled", True):
        if log is not None:
            log("自动采集策略已关闭（sample_auto_collect_enabled=false），跳过控件样本入库。")
        return None
    category = str(candidate.get("category") or "")
    name = str(candidate.get("name") or "")
    spec = control_spec(category, name)
    if spec is None:
        return None
    if sample_registry.live_sample_exists(category, name):
        if log is not None:
            log(f"控件样本『{spec['label']}』（{category}/{name}）已存在，跳过重复采集。")
        return None
    ref = candidate.get("ref") or _control_ref(category)
    box = candidate.get("box")
    if not box:
        return None
    px = _ref_to_pixels(image, box, ref)
    if px[2] - px[0] < 8 or px[3] - px[1] < 8:
        if log is not None:
            log(f"控件自愈『{spec['label']}』裁剪区域过小（{px}），本次不入库。")
        return None
    patch = image.crop(px)
    buffer = io.BytesIO()
    patch.save(buffer, format="PNG")
    payload = base64.b64encode(buffer.getvalue()).decode("ascii")
    roi = [round(max(0.0, min(1.0, box[0] / float(ref[0]))), 4),
           round(max(0.0, min(1.0, box[1] / float(ref[1]))), 4),
           round(max(0.0, min(1.0, box[2] / float(ref[0]))), 4),
           round(max(0.0, min(1.0, box[3] / float(ref[1]))), 4)]
    user_id = int(getattr(runner, "owner_user_id", 0) or 0) or None
    device = getattr(runner, "device", None)
    fingerprint = str(getattr(device, "verified_fingerprint", "") or "")
    params = {"key": name, "label": spec["label"], "page": spec.get("page", ""),
              "l2_source": candidate.get("source") or "", "text": str(candidate.get("text") or "")[:80],
              "receipt": receipt or "verified"}
    record = sample_registry.register_auto_candidate(
        category=category, name=name, image_base64=payload,
        source=str(candidate.get("source") or "vlm"), user_id=user_id,
        device_fingerprint=fingerprint, screen_size=f"{image.width}x{image.height}",
        threshold=None, roi=roi, params=params, ref_width=ref[0], ref_height=ref[1],
        note="缺失/失配控件自愈自动采集（OCR/VLM 定位 + 正向回执复核）")
    sample_registry.note_hit(int(record["id"]))
    if log is not None:
        log(f"已自动采集控件样本『{spec['label']}』（{category}/{name}，candidate #{record['id']}，"
            f"来源 {candidate.get('source') or 'vlm'}），等待审核或自动转正。")
    promoted = sample_registry.maybe_auto_promote(int(record["id"]))
    if promoted and log is not None:
        log(f"策略命中自动转正：控件样本『{spec['label']}』已晋升为全局共享样本（id={promoted.get('id')}）。")
    return record


def _ui_pending(runner) -> dict[tuple[str, str], tuple[Any, dict[str, Any]]]:
    pending = getattr(runner, "_ui_heal", None)
    if not isinstance(pending, dict):
        pending = {}
        try:
            runner._ui_heal = pending
        except Exception:  # noqa: BLE001 - 只读替身无法挂载时仍返回临时字典
            pass
    return pending


def heal_locate(runner, image, category: str, name: str, *, allow_vlm: bool = True,
                log=None) -> dict[str, Any] | None:
    """只定位不入库（步骤阻塞时用）：OCR → VLM，候选暂存 runner._ui_heal。"""
    if not sample_registry.get_policy().get("sample_auto_collect_enabled", True):
        if log is not None:
            log("自动采集策略已关闭（sample_auto_collect_enabled=false），跳过控件自愈定位。")
        return None
    candidate = locate_control(runner, image, category, name, allow_vlm=allow_vlm, log=log)
    if candidate is not None:
        _ui_pending(runner)[(category, name)] = (image, candidate)
    return candidate


def heal_confirm(runner, category: str, name: str, *, verified: bool = True, image=None,
                 receipt: str = "", log=None) -> dict[str, Any] | None:
    """后续动作正向回执 / 双帧复核通过后，把暂存候选裁剪入库。"""
    pending = _ui_pending(runner)
    stored = pending.pop((category, name), None)
    if not verified:
        if log is not None:
            log(f"控件自愈『{category}/{name}』未取得正向回执，本次不入库。")
        return None
    if stored is None:
        return None
    frame, candidate = stored
    record = commit_verified_control(runner, image if image is not None else frame, candidate,
                                     receipt=receipt, log=log)
    return record


def _boxes_aligned(first, second, tolerance: int = 12) -> bool:
    a = ((first[0] + first[2]) / 2.0, (first[1] + first[3]) / 2.0)
    b = ((second[0] + second[2]) / 2.0, (second[1] + second[3]) / 2.0)
    span = max(first[2] - first[0], first[3] - first[1], second[2] - second[0], second[3] - second[1])
    limit = max(float(tolerance), span * 0.25)
    return abs(a[0] - b[0]) <= limit and abs(a[1] - b[1]) <= limit


def heal_missing_control(runner, image, category: str, name: str, *, verified: bool = False,
                         second_frame=None, allow_vlm: bool = True, receipt: str = "",
                         log=None) -> dict[str, Any] | None:
    """Gate 19C：控件模板缺失 / 主匹配连续失配阻塞步骤时的轻量自愈闭环。

    返回定位结果（含 verified / committed 字段）；未定位到返回 None。
    只有「后续动作正向回执」或「双帧稳定复核通过」才会入库，绝不无凭证写库。
    """
    candidate = heal_locate(runner, image, category, name, allow_vlm=allow_vlm, log=log)
    if candidate is None:
        return None
    ok = bool(verified)
    if not ok and second_frame is not None and second_frame is not image:
        again = locate_control(runner, second_frame, category, name, allow_vlm=False, log=None)
        ok = bool(again) and _boxes_aligned(candidate["box"], again["box"])
        if ok:
            _ui_pending(runner)[(category, name)] = (second_frame, again)
        elif log is not None:
            log(f"控件自愈『{candidate['label']}』双帧位置不一致，本次不入库。")
    result = dict(candidate)
    result["verified"] = bool(ok)
    result["committed"] = None
    if ok:
        record = heal_confirm(runner, category, name, verified=True, receipt=receipt, log=log)
        if record is not None:
            result["committed"] = int(record["id"])
            result["sample"] = record
    else:
        if log is not None:
            log(f"控件自愈『{candidate['label']}』已定位但尚无正向回执/双帧复核，暂不入库（候选已暂存）。")
    return result
