"""Gate 22A：好友采集引擎（跨主题模板兜底 + 单次巡采闭环）。

流程：
  自己花园确认「好友」入口 → 打开好友列表（模板 / OCR 标题兜底）→ 逐个好友进入花园
  → 识别大/小剪刀批量点击采集 → 上报单次拜访流水与每日配额 → 返回列表继续
  → 达到单次巡采上限 / 每日 200 朵上限 / 列表滑到底 / 接近种植唤醒（≤90 秒）时安全退回自己花园。

设计约束：
  · 不依赖任何界面/窗口模块；截图、点击、返回等由调用方注入 engine 接口；
  · 四个高风险模板（friends_button / return_home(_v2) / large_scissors / small_scissors）
    在原色匹配低于阈值时自动走「中心裁剪 + 灰度 / 边缘 + 多尺度」兜底；
  · 所有异常只记录日志，不影响主种植循环；停用信号由调用方通过 should_stop 透传。
"""
from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np
from PIL import Image

from ..services import ocr_engine


class ForegroundLostError(RuntimeError):
    """Gate 23D P0 安全硬闸门：前台不是鸿蒙星空（桌面/天气/微信等其它 App）。

    一旦触发，好友采集必须立即中止所有点击与滑动（严禁盲点），由调用方按
    停止信号处理（计入失败退避冷却），绝不继续任何真机输入。
    """


FRIEND_SIZE = (630, 1422)
DEFAULT_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "friend"
TEMPLATE_NAMES = (
    "friends_button", "list_title", "list_scissors", "return_home",
    "return_home_v2", "large_scissors", "small_scissors",
    "board_rim_1", "board_rim_2", "board_rim_wide_1", "board_rim_wide_2",
)
# Gate 22A-fix5：好友入口硬 ROI —— 仅底栏右侧 x∈[0.80W,0.99W], y∈[0.84H,0.97H]
# （1280×2832 实机即 x∈[1024,1267], y∈[2379,2747]），严禁全图匹配；
# ENTRY_REGION 为上述 ROI 在 630×1422 参考系的像素框 = _px_box(ENTRY_ROI_NORM)
ENTRY_ROI_NORM = (0.80, 0.84, 0.99, 0.97)
ENTRY_REGION = (504, 1194, 624, 1379)
RETURN_HOME_REGION = (475, 950, 630, 1210)
LIST_TITLE_REGION = (20, 130, 300, 240)
LIST_SCISSORS_REGION = (0, 250, 630, 1360)
SCISSORS_REGION = (0, 480, 630, 1140)
CENTER_CROP_RATIO = 0.18
DEFAULT_THRESHOLDS = {
    "friends_button": 0.78,
    "list_title": 0.82,
    "list_scissors": 0.78,
    "return_home": 0.82,
    "return_home_v2": 0.82,
    "large_scissors": 0.84,
    "small_scissors": 0.84,
}
NEAR_WAKE_BUFFER_SECONDS = 90.0
HARVEST_RECHECK_PASSES = 2
# Gate 22A-fix2：对照 origin/main 修复好友入口与好友列表识别
#   · 点击「好友」后等待面板稳定 ≥1.2s；面板未变化（帧差 <5）时微调重试 1 次
FRIEND_ENTRY_SETTLE_SECONDS = 1.4
FRIEND_ENTRY_MIN_FRAME_DELTA = 5.0
#   · 好友列表标题/标签为浅底白字，模板未命中时用纯白高光掩码 OCR 兜底
FRIEND_LIST_OCR_KEYWORDS = ("好友", "我的好友", "好友列表")
#   · 等待窗穿插失败退避冷却：单次等待窗内 error / entry_not_found / list_not_found /
#     no_frame 结束后 ≥10 分钟内不再自动穿插，杜绝 1 秒内反复重醒
FRIEND_COLLECT_FAILURE_COOLDOWN_SECONDS = 600.0
# Gate 22A-v2：手动 / 自动互斥模式 + 4 种自动策略
MODE_TYPES = ("auto", "manual")
AUTO_STRATEGIES = ("high_star", "low_stock", "long_cycle", "fast_cap")
LONG_CYCLE_MIN_MINUTES = 120
# Gate 22A-fix4：实机 1280×2832 四页面视觉锚点（归一化坐标，换算到 630×1422 参考系）
FRIEND_ENTRY_ANCHOR = (0.89, 0.905)          # 主界面底栏最右「好友」入口
LIST_TITLE_BOX_NORM = (0.25, 0.23, 0.75, 0.29)   # 「好友列表」标题区
LIST_CLOSE_ANCHOR = (0.895, 0.29)            # 弹窗右上角关闭 ×
LIST_TOTAL_BOX_NORM = (0.20, 0.36, 0.80, 0.40)   # 「好友数量(N/500)」
LIST_ROW_VISIT_X = 0.825                     # 每行右侧橙色「拜访」按钮 x
FRIEND_AVATAR_BOX_NORM = (0.05, 0.08, 0.42, 0.17)  # 好友花园左上角头像+昵称胶囊
FRIEND_QUOTA_BOX_NORM = (0.28, 0.79, 0.72, 0.83)   # 「修剪次数：X/200」
QUOTA_NUMBER_BOX_NORM = (0.555, 0.790, 0.705, 0.818)  # 真机实测：仅数字区「120/200」（避开剪刀图标）
HOME_BUTTON_ANCHOR = (0.88, 0.765)           # 右下角圆形「回家」按钮
BOTTOM_BAR_BOX_NORM = (0.0, 0.84, 1.0, 0.99)      # 底部横向好友条
BIG_SCISSORS_BOX_NORM = (0.33, 0.85, 0.67, 0.95)  # 居中大剪刀按钮框域
BIG_SCISSORS_ANCHOR = (0.50, 0.90)           # 居中大剪刀按钮中心
LIST_TOTAL_CAP = 500
FRIEND_DIAG_DIR = Path("/tmp/sfa_diag")      # 失败截图目录（仅保留最新 1 张）
FRIEND_LIST_FAIL_IMAGE = "friend_list_fail.png"
BIG_SCISSORS_RECHECK_EVERY = 6               # 连点大剪刀每 6 次复检一次是否消失
# Gate 22A-v3：列表极速建库 / 深夜定向采集
LIST_VISIT_BOX_NORM = (0.66, 0.32, 0.98, 0.97)    # 好友列表右侧橙色「拜访」按钮区
LIST_ROW_TEXT_BOX_NORM = (0.03, 0.32, 0.68, 0.97)  # 好友列表左侧信息区（昵称/📍星域/✂️）
LIST_MAX_PAGES = 12                                # 列表极速初筛最多翻页次数
STAR_DOMAINS_KNOWN = ("织音茧", "凝珀星", "碎晶山", "枕海星", "棉云星")
# 底条横向好友卡片槽位（Gate 22A-v3 真机实测：卡片中心 x≈0.275/0.505/0.745W，y≈0.91H；
# 两端 0.06/0.95 落在半露卡片上，中间 0.505 为当前选中好友，用于向左翻页）
BOTTOM_BAR_CARD_XS = (0.06, 0.275, 0.505, 0.745, 0.95)
BOTTOM_BAR_CARD_Y = 0.91
BOTTOM_BAR_SWIPE_START = (0.86, 0.91)
BOTTOM_BAR_SWIPE_END = (0.14, 0.91)


# ================================================================ 跨主题模板匹配
def load_template(assets_dir: str | Path | None, name: str) -> np.ndarray:
    root = Path(assets_dir) if assets_dir else DEFAULT_ASSETS_DIR
    path = root / f"{name}.png"
    if not path.is_file():
        raise FileNotFoundError(f"好友采集模板不存在：{path}")
    with Image.open(path) as image:
        rgb = np.asarray(image.convert("RGB"))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def _center_crop(image: np.ndarray, ratio: float = CENTER_CROP_RATIO) -> np.ndarray:
    height, width = image.shape[:2]
    inset_y = max(1, int(height * ratio))
    inset_x = max(1, int(width * ratio))
    cropped = image[inset_y:height - inset_y, inset_x:width - inset_x]
    return cropped if cropped.size else image


def _crop_region(frame: np.ndarray, region: tuple[int, int, int, int] | None
                 ) -> tuple[np.ndarray, tuple[int, int]]:
    if not region:
        return frame, (0, 0)
    height, width = frame.shape[:2]
    left, top, right, bottom = region
    left = max(0, min(width, int(left)))
    top = max(0, min(height, int(top)))
    right = max(left + 1, min(width, int(right)))
    bottom = max(top + 1, min(height, int(bottom)))
    return frame[top:bottom, left:right], (left, top)


def _match_single(search: np.ndarray, template: np.ndarray, scales: tuple[float, ...]
                  ) -> tuple[float, tuple[int, int, int, int]]:
    best_score = -1.0
    best_box = (0, 0, 0, 0)
    base_h, base_w = template.shape[:2]
    for scale in scales:
        tw, th = max(4, round(base_w * scale)), max(4, round(base_h * scale))
        if tw > search.shape[1] or th > search.shape[0]:
            continue
        resized = template if (tw, th) == (base_w, base_h) else cv2.resize(
            template, (tw, th), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
        if resized.ndim == 2:
            search_input = search
        else:
            search_input = search
        result = cv2.matchTemplate(search_input, resized, cv2.TM_CCOEFF_NORMED)
        _, score, _, loc = cv2.minMaxLoc(result)
        if score > best_score:
            best_score = float(score)
            best_box = (int(loc[0]), int(loc[1]), int(loc[0] + tw), int(loc[1] + th))
    return best_score, best_box


def _half_size(image: np.ndarray) -> np.ndarray:
    return cv2.resize(image, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)


def _match_gray_center(search_bgr: np.ndarray, template_bgr: np.ndarray,
                       scales: tuple[float, ...], *, edges: bool = False
                       ) -> tuple[float, tuple[int, int, int, int]]:
    search_gray = cv2.cvtColor(search_bgr, cv2.COLOR_BGR2GRAY)
    template_gray = cv2.cvtColor(template_bgr, cv2.COLOR_BGR2GRAY)
    core = _center_crop(template_gray)
    if edges:
        search_gray = cv2.Canny(search_gray, 60, 160)
        core = cv2.Canny(core, 60, 160)
    score, box = _match_single(search_gray, core, scales)
    if score < 0 or box == (0, 0, 0, 0):
        return score, box
    ratio = CENTER_CROP_RATIO
    core_h, core_w = core.shape[:2]
    left, top, right, bottom = box
    full_w = core_w / (1 - 2 * ratio)
    full_h = core_h / (1 - 2 * ratio)
    cx = left + (right - left) / 2
    cy = top + (bottom - top) / 2
    return score, (round(cx - full_w / 2), round(cy - full_h / 2),
                   round(cx + full_w / 2), round(cy + full_h / 2))


def match_template_cross_theme(frame_bgr: np.ndarray,
                               template: np.ndarray | str,
                               *, assets_dir: str | Path | None = None,
                               region: tuple[int, int, int, int] | None = None,
                               threshold: float = 0.84,
                               scales: tuple[float, ...] = (1.0,),
                               use_fallback: bool = True) -> dict[str, Any]:
    """原色匹配优先，失配时启用中心裁剪灰度 / 边缘多尺度兜底。"""
    if isinstance(template, str):
        template = load_template(assets_dir, template)
    search, (offset_x, offset_y) = _crop_region(frame_bgr, region)
    if search.size == 0 or template.size == 0:
        return {"ok": False, "score": 0.0, "box": None, "center": None,
                "method": "none", "fallback_used": False}
    score, box = _match_single(search, template, scales)
    method = "color"
    fallback_used = False
    if score < threshold and use_fallback:
        best_score, best_box, best_method = score, box, method
        fallback_scales = tuple(dict.fromkeys((*scales, 0.9, 1.0, 1.1)))
        for label, edges in (("center_gray", False), ("center_edge", True)):
            f_score, f_box = _match_gray_center(search, template, fallback_scales,
                                                edges=edges)
            if f_score > best_score:
                best_score, best_box, best_method = f_score, f_box, label
        score, box, method = best_score, best_box, best_method
        fallback_used = method != "color"
    if box is None or score < threshold or box == (0, 0, 0, 0):
        return {"ok": False, "score": round(float(max(0.0, score)), 4), "box": None,
                "center": None, "method": method if score >= 0 else "none",
                "fallback_used": fallback_used}
    abs_box = (int(box[0] + offset_x), int(box[1] + offset_y),
               int(box[2] + offset_x), int(box[3] + offset_y))
    center = ((abs_box[0] + abs_box[2]) // 2, (abs_box[1] + abs_box[3]) // 2)
    return {"ok": True, "score": round(float(score), 4), "box": abs_box,
            "center": center, "method": method, "fallback_used": fallback_used}


def find_instances(frame_bgr: np.ndarray, template: np.ndarray,
                   *, region: tuple[int, int, int, int] | None = None,
                   threshold: float = 0.84, max_count: int = 12
                   ) -> list[dict[str, Any]]:
    """在指定区域内找出同一模板的多个实例（非极大值抑制，按从上到下排序）。"""
    search, (offset_x, offset_y) = _crop_region(frame_bgr, region)
    if search.size == 0 or template.size == 0:
        return []
    th, tw = template.shape[:2]
    if tw > search.shape[1] or th > search.shape[0]:
        return []
    result = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
    hits: list[dict[str, Any]] = []
    radius_x, radius_y = max(12, tw // 2), max(12, th // 2)
    guard = result.copy()
    for _ in range(max_count):
        _, score, _, loc = cv2.minMaxLoc(guard)
        if score < threshold:
            break
        x, y = int(loc[0]), int(loc[1])
        hits.append({
            "score": round(float(score), 4),
            "box": (x + offset_x, y + offset_y, x + offset_x + tw, y + offset_y + th),
            "center": (x + offset_x + tw // 2, y + offset_y + th // 2),
        })
        x0, y0 = max(0, x - radius_x), max(0, y - radius_y)
        x1, y1 = min(guard.shape[1], x + radius_x + 1), min(guard.shape[0], y + radius_y + 1)
        guard[y0:y1, x0:x1] = -1.0
    if not hits:
        # 跨主题兜底：原色无可采剪刀时用中心裁剪灰度多尺度寻找（雪景/换肤背景变色）
        hits = _find_instances_gray(search, template, offset_x, offset_y,
                                    threshold=threshold, max_count=max_count)
    hits.sort(key=lambda item: (item["center"][1], item["center"][0]))
    return hits


def _find_instances_gray(search_bgr: np.ndarray, template_bgr: np.ndarray,
                         offset_x: int, offset_y: int, *, threshold: float,
                         max_count: int) -> list[dict[str, Any]]:
    search_gray = cv2.cvtColor(search_bgr, cv2.COLOR_BGR2GRAY)
    template_gray = cv2.cvtColor(template_bgr, cv2.COLOR_BGR2GRAY)
    core = _center_crop(template_gray)
    base_h, base_w = template_gray.shape[:2]
    ratio = CENTER_CROP_RATIO
    collected: list[dict[str, Any]] = []
    for scale in (0.9, 1.0, 1.1):
        tw = max(4, round(core.shape[1] * scale))
        th = max(4, round(core.shape[0] * scale))
        if tw > search_gray.shape[1] or th > search_gray.shape[0]:
            continue
        resized = cv2.resize(core, (tw, th), interpolation=cv2.INTER_LINEAR)
        result = cv2.matchTemplate(search_gray, resized, cv2.TM_CCOEFF_NORMED)
        guard = result.copy()
        rx, ry = max(10, tw // 2), max(10, th // 2)
        for _ in range(max_count):
            _, score, _, loc = cv2.minMaxLoc(guard)
            if score < threshold:
                break
            x, y = int(loc[0]), int(loc[1])
            cx = x + tw / 2
            cy = y + th / 2
            full_w = (base_w * scale) / 1.0
            full_h = (base_h * scale) / 1.0
            left = round(cx - full_w / 2)
            top = round(cy - full_h / 2)
            box = (left + offset_x, top + offset_y,
                   left + round(full_w) + offset_x, top + round(full_h) + offset_y)
            center = (round(cx) + offset_x, round(cy) + offset_y)
            if not any(abs(center[0] - h["center"][0]) <= max(16, round(base_w / 2))
                       and abs(center[1] - h["center"][1]) <= max(16, round(base_h / 2))
                       for h in collected):
                collected.append({"score": round(float(score), 4), "box": box,
                                  "center": center, "method": "center_gray"})
            x0, y0 = max(0, x - rx), max(0, y - ry)
            x1, y1 = min(guard.shape[1], x + rx + 1), min(guard.shape[0], y + ry + 1)
            guard[y0:y1, x0:x1] = -1.0
    return collected[:max_count]


# ================================================================ 巡采结果
@dataclass
class HarvestResult:
    visits: int = 0
    harvested: int = 0
    stop_reason: str = "completed"
    crops: dict[str, int] | None = None
    logs: list[str] | None = None


def parse_friend_name(text: Any) -> str:
    raw = str(text or "")
    for run in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{1,12}", raw):
        if run not in ("好友", "好友列表", "我的花园", "返回"):
            return run
    return ""


def parse_friend_star(text: Any) -> int | None:
    m = re.search(r"(?:星|⭐|等级|LV\.?)\s*(\d{1,3})", str(text or ""), re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?<!\d)(\d{1,2})(?!\d)", str(text or ""))
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------- Gate 23E：昵称/花种纯函数
_PLACEHOLDER_NAME_RE = re.compile(r"^好友\s*\d*$")
_NAME_STOPWORDS = frozenset({
    "好友", "好友列表", "我的花园", "返回", "拜访", "邀请好友", "添加好友",
    "未知好友", "未命名好友", "星友"})


def is_placeholder_name(name: str) -> bool:
    """Gate 23E：花园顶部 OCR 残字/占位名判定（单字、好友N、界面词）。"""
    text = str(name or "").strip()
    if not text or len(text) < 2:
        return True
    if text in _NAME_STOPWORDS:
        return True
    return bool(_PLACEHOLDER_NAME_RE.fullmatch(text))


def resolve_visit_name(ocr_name: str, roster_name: str = "") -> str:
    """Gate 23E：拜访名解析——资料库真实昵称优先，OCR 残字（O/个）与好友N 一律拒绝。"""
    roster_text = str(roster_name or "").strip()
    if roster_text and not is_placeholder_name(roster_text):
        return roster_text
    ocr_text = str(ocr_name or "").strip()
    if ocr_text and not is_placeholder_name(ocr_text):
        return ocr_text
    return ""


def primary_crop_name(alloc: dict[str, int] | None) -> str:
    """Gate 23E：取本次采集流水的主花种名（mixed/未识别返回空串，前端展示 —）。"""
    for name, count in (alloc or {}).items():
        text = str(name or "").strip()
        try:
            positive = int(count or 0) > 0
        except (TypeError, ValueError):
            positive = False
        if text and text != "mixed" and positive:
            return text
    return ""


# ---------------------------------------------------------------- Gate 22A-fix4：实机 OCR 解析与画像纯函数
def _px_box(norm: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
    """把归一化框（0~1）换算为 630×1422 参考系的像素框。"""
    w, h = FRIEND_SIZE
    return (int(round(norm[0] * w)), int(round(norm[1] * h)),
            int(round(norm[2] * w)), int(round(norm[3] * h)))


def _px_point(norm: tuple[float, float]) -> tuple[int, int]:
    w, h = FRIEND_SIZE
    return (int(round(norm[0] * w)), int(round(norm[1] * h)))


def entry_roi_box() -> tuple[int, int, int, int]:
    """Gate 22A-fix5：底栏右侧「好友」入口硬 ROI（630×1422 参考系像素框）。"""
    return _px_box(ENTRY_ROI_NORM)


def in_entry_roi(point: tuple[int, int] | list[int],
                 box: tuple[int, int, int, int] | None = None) -> bool:
    """Gate 22A-fix5：坐标是否落在「好友」入口硬 ROI 内（ROI 外一律判误匹配丢弃）。"""
    if not point or len(point) != 2:
        return False
    left, top, right, bottom = box or entry_roi_box()
    try:
        x, y = float(point[0]), float(point[1])
    except (TypeError, ValueError):
        return False
    return left <= x <= right and top <= y <= bottom


def parse_friend_total(text: Any) -> int | None:
    """解析好友列表「好友数量(296/500)」→ 296；解析失败返回 None。

    Gate 23B：先做 NFKC 归一化（全角括号/数字/斜杠/空格 → 半角）并去除全部空白，
    兼容 RapidOCR 输出的 `好友数量（296/500）`、`好友数量 ( 296 / 500 )` 等变体。
    """
    raw = unicodedata.normalize("NFKC", str(text or ""))
    raw = re.sub(r"\s+", "", raw)
    m = re.search(r"好友数量[^\d]{0,8}(\d{1,4})", raw)
    if m:
        return max(0, int(m.group(1)))
    m = re.search(r"好友数[量]?[:：]?[^\d]{0,6}(\d{1,4})", raw)
    if m:
        return max(0, int(m.group(1)))
    m = re.search(r"(\d{1,4})[/|]500", raw)
    if m:
        return max(0, int(m.group(1)))
    return None


def parse_detail_text(detail: Any, parser: Callable[[Any], Any],
                      min_conf: float) -> Any:
    """Gate 23B：从 OCR 明细中按置信度解析结果。

    旧逻辑只看整块 ROI 的 ``confidence``（= 所有识别行的最小值），一旦裁剪框里
    混入低置信噪声行，即使「好友数量(296/500)」整行 0.98 也会被整体拒绝。
    现在：整体文本或任意单行文本置信度 >= ``min_conf`` 且解析成功即返回。
    """
    if not isinstance(detail, dict):
        return None
    text = str(detail.get("text") or "")
    try:
        confidence = float(detail.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if text and confidence >= min_conf:
        parsed = parser(text)
        if parsed is not None:
            return parsed
    for line in detail.get("lines") or []:
        if not isinstance(line, dict):
            continue
        line_text = str(line.get("text") or "")
        try:
            line_conf = float(line.get("confidence") or 0.0)
        except (TypeError, ValueError):
            line_conf = 0.0
        if line_text and line_conf >= min_conf:
            parsed = parser(line_text)
            if parsed is not None:
                return parsed
    return None


def extract_star_domain(text: Any) -> str:
    """从列表行 OCR 文本提取 📍星域（已知高阶星域名优先，回退通用正则）。"""
    raw = str(text or "")
    for domain in STAR_DOMAINS_KNOWN:
        if domain in raw:
            return domain
    # Gate 22A-v3：真机 OCR 常把「茧/星」误读为形近字，按前缀模糊归位已知高阶星域
    fuzzy = {"织音": "织音茧", "凝珀": "凝珀星", "碎晶": "碎晶山",
             "枕海": "枕海星", "棉云": "棉云星"}
    for prefix, canonical in fuzzy.items():
        if prefix in raw:
            return canonical
    m = re.search(r"(?:📍|定位|星域)[^\u4e00-\u9fa5]{0,2}([\u4e00-\u9fa5]{1,4}(?:星|茧|山|海|云))", raw)
    if m:
        return m.group(1)
    m = re.search(r"([\u4e00-\u9fa5]{2,4}(?:星|茧|山))", raw)
    return m.group(1) if m else ""


def parse_list_row_text(text: Any) -> dict[str, Any]:
    """解析好友列表单行 OCR：真实昵称 + 📍星域 + 是否有剪刀（纯函数，便于单测）。"""
    raw = str(text or "")
    domain = extract_star_domain(raw)
    has_scissors = any(mark in raw for mark in ("✂", "剪刀", "修剪"))
    lines = [line.strip() for line in re.split(r"[\r\n]+", raw) if line.strip()]
    nickname = ""
    noise = ("拜访", "好友", "剪刀", "修剪", "📍", "星域")
    for line in lines:
        cleaned = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9_·]", "", line).strip()
        if not cleaned or len(cleaned) < 2:
            continue
        if any(word in cleaned for word in noise):
            continue
        if domain and cleaned == domain:
            continue
        if re.fullmatch(r"\d+", cleaned):
            continue
        nickname = cleaned[:24]
        break
    return {"nickname": nickname, "domain": domain, "has_scissors": has_scissors}


def domain_rank(domain: str) -> int:
    """星域优先级：已知高阶星域按声明顺序 0..N-1，未识别星域靠后。"""
    value = str(domain or "").strip()
    if value in STAR_DOMAINS_KNOWN:
        return STAR_DOMAINS_KNOWN.index(value)
    return len(STAR_DOMAINS_KNOWN)


def parse_prune_quota(text: Any) -> tuple[int, int] | None:
    """解析「修剪次数：77/200」→ (77, 200)；解析失败返回 None。"""
    raw = str(text or "")
    m = re.search(r"修剪次数[^\d]{0,6}(\d{1,3})\s*/\s*(\d{1,3})", raw)
    if not m:
        m = re.search(r"(\d{1,3})\s*/\s*(\d{1,3})", raw)
    if not m:
        return None
    used, cap = int(m.group(1)), int(m.group(2))
    if cap <= 0 or used > cap:
        return None
    return used, cap


def evaluate_garden_purity(crop_names: Any) -> dict[str, Any]:
    """纯种/混种判定：统计带✂️地块花种种类数与主花种占比（≥80% 视为纯种）。"""
    names = [str(name).strip() for name in (crop_names or []) if str(name or "").strip()]
    if not names:
        return {"crop_variety_count": 0, "major_ratio": 0.0,
                "is_pure_garden": False, "major_crop": ""}
    counts: dict[str, int] = {}
    for name in names:
        counts[name] = counts.get(name, 0) + 1
    major_name = max(counts, key=lambda key: counts[key])
    major_ratio = counts[major_name] / len(names)
    return {
        "crop_variety_count": len(counts),
        "major_ratio": round(major_ratio, 3),
        "is_pure_garden": bool(major_ratio >= 0.8),
        "major_crop": major_name,
    }


def mixed_garden_harvest_allowed(is_pure_garden: bool, major_ratio: float,
                                 strategy: str) -> bool:
    """混合园处理策略：pct80（默认，主占比≥80%才整园连剪）/ pure_only（仅纯种）/ all（不挑花）。"""
    if is_pure_garden:
        return True
    mode = str(strategy or "pct80").strip().lower()
    if mode == "all":
        return True
    if mode == "pure_only":
        return False
    return float(major_ratio or 0.0) >= 0.8


def classify_garden_theme(frame_bgr: np.ndarray | None) -> str:
    """地块主题判定：snow（白雪高亮低饱和）/ standard（常规土色）/ other。"""
    if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0 or frame_bgr.ndim != 3:
        return "other"
    try:
        height, width = frame_bgr.shape[:2]
        board = frame_bgr[int(height * 0.45):int(height * 0.78),
                          int(width * 0.05):int(width * 0.95)]
        if board.size == 0:
            return "other"
        hsv = cv2.cvtColor(board, cv2.COLOR_BGR2HSV)
        sat = hsv[:, :, 1]
        val = hsv[:, :, 2]
        total = float(board.shape[0] * board.shape[1])
        white_ratio = float(((val >= 210) & (sat <= 45)).sum()) / total
        soil_ratio = float(((hsv[:, :, 0] >= 5) & (hsv[:, :, 0] <= 30)
                            & (sat >= 60) & (val >= 80)).sum()) / total
        if white_ratio >= 0.35 and soil_ratio < 0.18:
            return "snow"
        if soil_ratio >= 0.15:
            return "standard"
        return "other"
    except Exception:  # noqa: BLE001 - 主题判定失败按 other 处理
        return "other"


def evaluate_frame_purity(frame_bgr: np.ndarray | None,
                          hits: list[dict[str, Any]] | None) -> dict[str, Any]:
    """按带✂️气泡附近主色聚簇估算花种种类数与主花种占比（纯函数，便于单测）。"""
    empty = {"crop_variety_count": 0, "major_ratio": 0.0, "is_pure_garden": False}
    if frame_bgr is None or not hits:
        return empty
    try:
        height, width = frame_bgr.shape[:2]
        hues: list[float] = []
        for hit in hits:
            center = hit.get("center") if isinstance(hit, dict) else None
            if not center:
                continue
            cx, cy = int(center[0]), int(center[1])
            x1 = max(0, int(cx - width * 0.09))
            x2 = min(width, int(cx + width * 0.09))
            y1 = max(0, int(cy - height * 0.02))
            y2 = min(height, int(cy + height * 0.09))
            patch = frame_bgr[y1:y2, x1:x2]
            if patch.size == 0:
                continue
            hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
            mask = (hsv[:, :, 1] > 55) & (hsv[:, :, 2] > 60)
            if not mask.any():
                continue
            hues.append(float(np.median(hsv[:, :, 0][mask])))
        if not hues:
            return empty
        clusters: list[list[float]] = []
        for hue in hues:
            for cluster in clusters:
                if min(abs(hue - cluster[0]), 180 - abs(hue - cluster[0])) <= 8:
                    cluster[1] += 1
                    break
            else:
                clusters.append([hue, 1])
        major = max(cluster[1] for cluster in clusters) / len(hues)
        return {"crop_variety_count": len(clusters),
                "major_ratio": round(float(major), 3),
                "is_pure_garden": bool(major >= 0.8)}
    except Exception:  # noqa: BLE001
        return empty


def garden_theme_rank(theme: str, is_pure: bool, prefer: bool = True) -> int:
    """调度排序权重：标准土色纯种园最优先；混种/白雪/其他靠后（prefer=False 时全部同权）。"""
    if not prefer:
        return 0
    normalized = str(theme or "other").strip().lower()
    if normalized == "standard" and is_pure:
        return 0
    if normalized == "standard":
        return 1
    if normalized == "snow":
        return 3
    return 2


# ================================================================ Gate 22A-v2：策略纯函数（离线单测）
def normalize_manual_targets(value: Any) -> list[dict[str, Any]]:
    """归一化手动目标清单（支持单种与多作物混合）。"""
    items = value if isinstance(value, list) else []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("crop_code") or "").strip()
        name = str(item.get("crop_name") or code).strip()
        try:
            qty = int(item.get("target_qty") or 0)
        except (TypeError, ValueError):
            continue
        if code and qty > 0:
            out.append({"crop_code": code, "crop_name": name, "target_qty": qty})
    return out


def manual_remaining(targets: list[dict[str, Any]],
                     done: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """逐项比对已采朵数，返回未达标项（含 remaining）。"""
    counts = done or {}
    out: list[dict[str, Any]] = []
    for item in normalize_manual_targets(targets):
        name = item["crop_name"]
        done_n = max(0, int(counts.get(name, 0) or 0))
        remaining = max(0, int(item["target_qty"]) - done_n)
        if remaining > 0:
            out.append({**item, "harvested": done_n, "remaining": remaining})
    return out


def allocate_manual_harvest(amount: int,
                            pending: list[dict[str, Any]]) -> dict[str, int]:
    """把手动模式本次采到的朵数按清单顺序分配到未达标花种（不超额）。"""
    alloc: dict[str, int] = {}
    left = max(0, int(amount or 0))
    for item in pending:
        if left <= 0:
            break
        name = str(item.get("crop_name") or item.get("crop_code") or "")
        cap = max(0, int(item.get("remaining") or 0))
        if not name or cap <= 0:
            continue
        take = min(left, cap)
        alloc[name] = alloc.get(name, 0) + take
        left -= take
    return alloc


def allocate_auto_harvest(amount: int, priority_names: list[str]) -> dict[str, int]:
    """自动模式：按花种优先顺位轮流记入本次收获；无优先列表时记 mixed。"""
    total = max(0, int(amount or 0))
    if total <= 0:
        return {}
    names = [str(name).strip() for name in (priority_names or []) if str(name or "").strip()]
    if not names:
        return {"mixed": total}
    alloc: dict[str, int] = {}
    for index in range(total):
        name = names[index % len(names)]
        alloc[name] = alloc.get(name, 0) + 1
    return alloc


def _crop_grow_minutes(crop: dict[str, Any]) -> int:
    try:
        return max(0, int(crop.get("grow_minutes") or 0))
    except (TypeError, ValueError):
        return 0


def _crop_stock(crop: dict[str, Any]) -> int:
    try:
        return max(0, int(crop.get("stock_qty") or 0))
    except (TypeError, ValueError):
        return 0


def _crop_name(crop: dict[str, Any]) -> str:
    return str(crop.get("name") or crop.get("crop_code") or "").strip()


def auto_crop_priority(strategy: str, crops: list[dict[str, Any]] | None = None,
                       low_stock_targets: list[dict[str, Any]] | None = None
                       ) -> list[str]:
    """自动策略的花种优先名列表；fast_cap 返回 [] 表示见剪刀即采不限制花种。"""
    rows = [crop for crop in (crops or [])
            if isinstance(crop, dict) and _crop_name(crop)
            and (crop.get("is_unlocked") is None or bool(crop.get("is_unlocked")))]
    strategy = str(strategy or "high_star").strip().lower()
    if strategy == "fast_cap":
        return []
    if strategy == "long_cycle":
        long_rows = sorted(
            [crop for crop in rows if _crop_grow_minutes(crop) >= LONG_CYCLE_MIN_MINUTES],
            key=lambda crop: (-_crop_grow_minutes(crop), str(crop.get("crop_code") or "")))
        if not long_rows:
            long_rows = sorted(
                rows, key=lambda crop: (-_crop_grow_minutes(crop),
                                        str(crop.get("crop_code") or "")))
        return [_crop_name(crop) for crop in long_rows]
    if strategy == "low_stock":
        names = [str(item.get("name") or item.get("crop_code") or "").strip()
                 for item in (low_stock_targets or []) if isinstance(item, dict)]
        names = [name for name in names if name]
        if names:
            return names
        ordered = sorted(rows, key=lambda crop: (
            _crop_stock(crop), -_crop_grow_minutes(crop), str(crop.get("crop_code") or "")))
        return [_crop_name(crop) for crop in ordered]
    # high_star：优先采生长时间最长的花种
    ordered = sorted(rows, key=lambda crop: (
        -_crop_grow_minutes(crop), str(crop.get("crop_code") or "")))
    return [_crop_name(crop) for crop in ordered]


def _frame_to_pil(frame: np.ndarray) -> Image.Image:
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    return Image.fromarray(rgb)


class _FriendProfileAdapter:
    """把 game_profile 的 1280×2832 截图/点击适配到好友采集 630×1422 参考系。"""

    def __init__(self, harvester: "FriendHarvester"):
        self.harvester = harvester

    def _screenshot(self) -> Image.Image | None:
        frame = self.harvester._screenshot()
        if frame is None:
            return None
        from ..services import game_profile

        return _frame_to_pil(frame).resize(
            (game_profile.REF_W, game_profile.REF_H), Image.BILINEAR)

    def _click(self, point: tuple[int, int]) -> None:
        # game_profile 传入的是 852×1920 虚拟坐标，先换算回 630×1422 好友帧坐标
        from .page_positions import map_point

        mapped = map_point((int(point[0]), int(point[1])), (852, 1920), FRIEND_SIZE)
        self.harvester._click((int(mapped[0]), int(mapped[1])))


class _FriendProfileRunnerShim:
    """给 game_profile 提供的 runner 外壳：复用设备 OCR / 返回键，日志回写好友采集。"""

    def __init__(self, harvester: "FriendHarvester"):
        self.harvester = harvester
        # Gate 23B：runner 可能直接是 Device（其 .device property 返回 host:port 字符串），
        # 统一走真实设备解析，避免把字符串交给 game_profile 当设备使用。
        self.device = harvester._runner_device()

    def log(self, text: str) -> None:
        self.harvester.say(text)

    def wait(self, seconds: float) -> None:
        self.harvester._wait(seconds)


# ================================================================ 好友采集引擎
class FriendHarvester:
    """一次好友采集巡采会话。engine 需提供 _screenshot / _click / _wait 等基础接口。"""

    def __init__(self, engine: Any, runner: Any, user_id: int, *,
                 config: dict[str, Any] | None = None,
                 service: Any = None,
                 assets_dir: str | Path | None = None,
                 stop_event: Any = None,
                 should_stop: Callable[[], bool] | None = None,
                 time_budget_seconds: float | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 log: Callable[[str], None] | None = None,
                 on_progress: Callable[[dict[str, Any]], None] | None = None):
        self.engine = engine
        self.runner = runner
        self.user_id = int(user_id)
        self.config = dict(config or {})
        self.service = service
        self.assets_dir = Path(assets_dir) if assets_dir else DEFAULT_ASSETS_DIR
        self.stop_event = stop_event
        self.should_stop = should_stop
        self.clock = clock
        self.deadline = (clock() + float(time_budget_seconds)
                         if time_budget_seconds is not None else None)
        self._log = log or (lambda text: None)
        self._on_progress = on_progress
        self._templates: dict[str, np.ndarray] = {}
        self.logs: list[str] = []
        self.visits = 0
        self.harvested = 0
        self.crops: dict[str, int] = {}
        self._last_frame: np.ndarray | None = None
        self._last_list_frame: np.ndarray | None = None
        self._visit_harvested = 0
        # Gate 22A-v2：手动/自动互斥模式、自动策略、手动目标进度、好友资料采集开关
        mode_type = str(self.config.get("mode_type") or "auto").strip().lower()
        self.mode_type = mode_type if mode_type in MODE_TYPES else "auto"
        strategy = str(self.config.get("auto_strategy") or "high_star").strip().lower()
        self.auto_strategy = strategy if strategy in AUTO_STRATEGIES else "high_star"
        self.manual_targets = normalize_manual_targets(self.config.get("manual_targets"))
        self.manual_done: dict[str, int] = {}
        self.priority_crops: list[str] = []
        self._crop_code_by_name: dict[str, str] = {}
        self._roster_loaded = False
        self._roster_stars: dict[str, int] = {}
        self._last_captured_star_id = ""
        self.record_friend_profile = bool(self.config.get("record_friend_profile"))
        self.share_friend_to_plaza = bool(
            self.config.get("share_friend_to_plaza")
            and self.record_friend_profile)
        # Gate 22A-fix4：纯种/易识别主题优先、建库节奏、单好友上限、底条翻页、好友总数
        self.prefer_pure_easy_theme = bool(self.config.get("prefer_pure_easy_theme", True))
        self.mixed_garden_strategy = str(
            self.config.get("mixed_garden_strategy") or "pct80").strip().lower()
        try:
            self.profile_refresh_days = max(1, min(90, int(
                self.config.get("profile_refresh_days") or 7)))
        except (TypeError, ValueError):
            self.profile_refresh_days = 7
        try:
            self.profile_build_limit = max(5, min(100, int(
                self.config.get("profile_build_limit") or 20)))
        except (TypeError, ValueError):
            self.profile_build_limit = 20
        try:
            self.max_harvest_per_friend = max(0, min(200, int(
                self.config.get("max_harvest_per_friend") or 0)))
        except (TypeError, ValueError):
            self.max_harvest_per_friend = 0
        try:
            self.bottom_bar_max_pages = max(1, min(30, int(
                self.config.get("bottom_bar_max_pages") or 8)))
        except (TypeError, ValueError):
            self.bottom_bar_max_pages = 8
        try:
            self.total_friends_observed = max(0, int(
                self.config.get("total_friends_observed") or 0))
        except (TypeError, ValueError):
            self.total_friends_observed = 0
        self._last_own_garden_frame: np.ndarray | None = None
        self._roster_traits: dict[str, dict[str, Any]] = {}
        self._profiles_captured_this_run = 0
        self._quota_mode = ""          # "" 未知 / "used" 已用口径 / "remaining" 剩余口径
        self._last_game_quota_log: tuple[int, int] | None = None
        # Gate 23E：游戏内「修剪次数：X/200」= 已用口径（已证实）；满额立即停机
        self._quota_full = False
        self._last_garden_theme = ""
        self._last_purity: dict[str, Any] = {}
        self._build_mode = "idle"      # idle / full / incremental
        # Gate 22A-v3：保留原始分辨率帧供 OCR（630 参考帧仅用于模板/几何）
        self._last_source_frame: np.ndarray | None = None
        # Gate 23B：最近一次列表页扫描诊断（0 行时输出结构化单行日志）
        self._last_list_scan: dict[str, Any] = {}
        # Gate 23D：最近一次「底部卡片条连续扫库」统计（深度补全上限/耗时/回家点击次数等）
        self._enrich_sweep_stats: dict[str, Any] = {}

    # ------------------------------------------------------------ 基础接口
    def say(self, text: str) -> None:
        self.logs.append(text)
        self._log(text)

    @property
    def roster_enrich_limit(self) -> int:
        """Gate 23D：本次深度补全（底部卡片条连续扫库）上限，沿用 profile_build_limit（5~100）。"""
        try:
            return max(0, int(self.profile_build_limit or 0))
        except (TypeError, ValueError):
            return 0

    def is_garden_frame(self, frame: Any) -> bool:
        """Gate 23D：确认画面为自家花园（好友采集口径：底栏右侧「好友」入口模板命中）。"""
        if frame is None:
            return False
        try:
            return bool(self._is_own_garden(frame))
        except Exception:  # noqa: BLE001 - 识别异常按未确认处理
            return False

    def _template(self, name: str) -> np.ndarray:
        if name not in self._templates:
            self._templates[name] = load_template(self.assets_dir, name)
        return self._templates[name]

    def _screenshot(self) -> np.ndarray | None:
        image = None
        getter = getattr(self.engine, "_screenshot", None)
        if callable(getter):
            try:
                image = getter()
            except Exception as exc:  # noqa: BLE001
                self.say(f"[好友采集] 截图失败：{type(exc).__name__}: {exc}")
                return None
        if image is None:
            device = self._runner_device()
            shot = getattr(device, "screenshot", None)
            if callable(shot):
                try:
                    image = shot("friend_collect")
                except Exception as exc:  # noqa: BLE001
                    self.say(f"[好友采集] 设备截图失败：{type(exc).__name__}: {exc}")
                    return None
        if image is None:
            return None
        if isinstance(image, np.ndarray):
            frame = image if image.ndim == 3 else cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        else:
            rgb = np.asarray(Image.fromarray(np.asarray(image)).convert("RGB")
                             if isinstance(image, Image.Image) else image)
            if rgb.ndim == 2:
                rgb = cv2.cvtColor(rgb, cv2.COLOR_GRAY2RGB)
            frame = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        self._last_source_frame = frame.copy()
        if (frame.shape[1], frame.shape[0]) != FRIEND_SIZE:
            frame = cv2.resize(frame, FRIEND_SIZE, interpolation=cv2.INTER_AREA)
        self._last_frame = frame
        return frame

    def _runner_device(self) -> Any:
        """Gate 23B：解析 runner 对应的真实设备对象。

        生产链路 runner 就是 ``Device`` 本身，而 ``Device.device`` 是返回 TCP 目标
        字符串（``host:port``）的 property；旧写法 ``getattr(runner, "device", None)``
        取到字符串后点击/OCR 全部静默失效。非字符串的 ``.device`` 优先，否则用 runner。
        """
        candidate = getattr(self.runner, "device", None)
        if candidate is not None and candidate is not self.runner \
                and not isinstance(candidate, str):
            return candidate
        return self.runner

    # ------------------------------------------------------ Gate 23D P0：前台硬校验闸门
    @staticmethod
    def _is_stop_signal(exc: BaseException) -> bool:
        """停止信号判定：InterruptedError / FarmStopped / ForegroundLostError。"""
        if isinstance(exc, (InterruptedError, ForegroundLostError)):
            return True
        try:
            from . import farm as farm_mod

            return isinstance(exc, farm_mod.FarmStopped)
        except Exception:  # noqa: BLE001 - 无 farm 模块时按普通异常处理
            return False

    @staticmethod
    def _star_bundle_name(device: Any) -> str:
        """鸿蒙星空元服务包名（优先设备自带 bundle，回退 adapter 常量）。"""
        bundle = str(getattr(device, "bundle", "") or "").strip()
        if bundle:
            return bundle
        try:
            from ..adapter.device import STAR_BUNDLE

            return str(STAR_BUNDLE)
        except Exception:  # noqa: BLE001 - 导入失败按空串处理
            return ""

    def _star_foreground(self) -> bool:
        """当前前台是否为鸿蒙星空；无前台检测能力的测试假设备视为通过（单测显式注入）。"""
        device = self._runner_device()
        reader = getattr(device, "foreground_bundles", None)
        if not callable(reader):
            return True
        try:
            bundles = reader()
        except Exception:  # noqa: BLE001 - 前台不可确认按失败处理（锁屏/系统弹窗）
            return False
        return self._star_bundle_name(device) in set(bundles or ())

    def _require_star_foreground(self, action: str) -> None:
        """Gate 23D P0：任何点击/滑动前必须确认前台是鸿蒙星空，否则立即熔断。

        检测到桌面/天气/微信等其它应用（或前台未知）时：打印 1 行清晰告警并抛出
        :class:`ForegroundLostError`，上层按停止信号处理——绝不执行本次点击、
        绝不继续任何真机输入。只读一次前台包名（失败也只读一次）。
        """
        device = self._runner_device()
        reader = getattr(device, "foreground_bundles", None)
        if not callable(reader):
            return
        try:
            bundles = reader()
        except Exception as exc:  # noqa: BLE001 - 读不到前台按不可确认处理
            self.say(f"[好友采集] [安全熔断] {action}前无法确认前台应用"
                     f"（{type(exc).__name__}: {exc}），立即中止所有点击与滑动。")
            raise ForegroundLostError(f"{action}前无法确认前台应用") from exc
        if self._star_bundle_name(device) in set(bundles or ()):
            return
        shown = "、".join(sorted(bundles)) or "未知"
        self.say(f"[好友采集] [安全熔断] {action}前检测到前台不是鸿蒙星空"
                 f"（当前前台：{shown}），立即中止所有点击与滑动，严禁盲点！")
        raise ForegroundLostError(f"{action}前前台不是鸿蒙星空（{shown}）")


    def _ocr_device(self) -> Any:
        """Gate 23B：OCR 专用设备解析（优先自身具备 recognize/recognize_detailed 的对象）。"""
        return ocr_engine.resolve_device(self.runner)

    def _device_screen_size(self) -> tuple[int, int]:
        """Gate 22A-fix5：设备物理屏幕尺寸（hdc click/swipe 必须使用物理像素）。"""
        device = self._runner_device()
        size = getattr(device, "screen_size", None)
        if isinstance(size, tuple | list) and len(size) == 2:
            try:
                width, height = int(size[0]), int(size[1])
                if width > 0 and height > 0:
                    return width, height
            except (TypeError, ValueError):
                pass
        return 1280, 2832

    def _click(self, point: tuple[int, int]) -> None:
        clicker = getattr(self.engine, "_click", None)
        if callable(clicker):
            clicker((int(point[0]), int(point[1])))
            return
        device = self._runner_device()
        if device is None or not callable(getattr(device, "click", None)):
            return
        from .page_positions import map_point

        try:
            # Gate 22A-fix5：630×1422 帧坐标 → 设备物理像素（不再直接下发 852×1920 虚拟坐标）
            physical = map_point((int(point[0]), int(point[1])), FRIEND_SIZE,
                                 self._device_screen_size())
            device.click(physical[0], physical[1])
        except Exception as exc:  # noqa: BLE001
            self.say(f"[好友采集] 点击失败：{type(exc).__name__}: {exc}")

    def _wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        waiter = getattr(self.engine, "_wait", None)
        if callable(waiter):
            waiter(seconds)
            return
        time.sleep(min(seconds, 0.05))

    def _back(self) -> None:
        """Gate 22A-fix2：系统返回键只发 keyEvent Back（HDC 白名单），绝不用数字键码 2。"""
        backer = getattr(self.engine, "_back", None)
        if callable(backer):
            backer()
            return
        device = self._runner_device()
        sender = getattr(device, "_input", None)
        if callable(sender):
            try:
                sender("keyEvent", "Back")
            except Exception as exc:  # noqa: BLE001
                self.say(f"[好友采集] 返回键失败：{type(exc).__name__}: {exc}")

    def _back_to_list_via_ui(self, frame: np.ndarray) -> np.ndarray | None:
        """Gate 22A-fix2/23B：用界面内「回家」+ 重开好友列表从好友花园返回名单。

        Gate 23B 实测：系统返回键（keyEvent Back）在好友花园会把鸿蒙星空直接退到桌面
        （并非回到好友列表），导致后续翻页/阶段 B 帧落在桌面空转（delta=0、list_end）。
        因此这里始终优先点击花园内「回家」按钮（模板或固定锚点 0.88W/0.765H），
        确认回到自家花园后用 locate_friend_entry 重新点开好友列表并以标题强判定确认。
        """
        if frame is not None and self._is_list_strong(frame):
            return frame
        home = self._find(frame, "return_home", RETURN_HOME_REGION) or \
            self._find(frame, "return_home_v2", RETURN_HOME_REGION)
        point = tuple(home["center"]) if home is not None else _px_point(HOME_BUTTON_ANCHOR)
        garden = None
        for attempt in range(2):
            self._click(point)
            self._wait(1.0 if attempt == 0 else 0.8)
            garden = self._screenshot()
            if garden is not None and self._is_own_garden(garden):
                break
            if garden is not None and self._is_list_strong(garden):
                return garden
        if garden is None or not self._is_own_garden(garden):
            self._return_own_garden()
            garden = self._screenshot()
        if garden is None:
            return None
        locate = self.locate_friend_entry(garden)
        if not locate.get("found"):
            self._wait(1.5)
            garden = self._screenshot()
            locate = (self.locate_friend_entry(garden) if garden is not None
                      else {"found": False})
        if locate.get("found"):
            center = tuple(locate.get("center") or _px_point(FRIEND_ENTRY_ANCHOR))
            if not in_entry_roi(center):
                center = _px_point(FRIEND_ENTRY_ANCHOR)
            self._click(center)
            self._wait(FRIEND_ENTRY_SETTLE_SECONDS)
            for delay in (0.0, 0.6):
                if delay:
                    self._wait(delay)
                fresh = self._screenshot()
                if fresh is not None and self._is_list_strong(fresh):
                    return fresh
        return self._ensure_list_frame_for_phase_b(None)

    def _swipe_list(self) -> bool:
        # Gate 23D P0：好友列表翻页滑动前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("好友列表翻页滑动")
        swiper = getattr(self.engine, "_swipe", None)
        if callable(swiper):
            try:
                swiper((315, 1180), (315, 420))
                return True
            except Exception:  # noqa: BLE001
                return False
        device = self._runner_device()
        sender = getattr(device, "_input", None)
        if callable(sender):
            try:
                from .page_positions import map_point

                size = self._device_screen_size()
                p1 = map_point((315, 1180), FRIEND_SIZE, size)
                p2 = map_point((315, 420), FRIEND_SIZE, size)
                sender("swipe", str(p1[0]), str(p1[1]), str(p2[0]), str(p2[1]),
                       str(int(max(120, int(self.config.get("scroll_speed") or 600)))))
                return True
            except Exception:  # noqa: BLE001
                return False
        return False

    def _swipe_list_back(self) -> bool:
        """Gate 23D：好友列表向下回滑一页（回找待补全候选的兜底，方向与 _swipe_list 相反）。"""
        # Gate 23D P0：回滑前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("好友列表回滑")
        swiper = getattr(self.engine, "_swipe", None)
        if callable(swiper):
            try:
                swiper((315, 420), (315, 1180))
                return True
            except Exception:  # noqa: BLE001
                return False
        device = self._runner_device()
        sender = getattr(device, "_input", None)
        if callable(sender):
            try:
                from .page_positions import map_point

                size = self._device_screen_size()
                p1 = map_point((315, 420), FRIEND_SIZE, size)
                p2 = map_point((315, 1180), FRIEND_SIZE, size)
                sender("swipe", str(p1[0]), str(p1[1]), str(p2[0]), str(p2[1]),
                       str(int(max(120, int(self.config.get("scroll_speed") or 600)))))
                return True
            except Exception:  # noqa: BLE001
                return False
        return False

    def _crop_ref(self, frame: np.ndarray,
                  box: tuple[int, int, int, int]) -> np.ndarray:
        """按 630×1422 参考系裁剪框裁剪；非参考尺寸帧按比例映射。"""
        left, top, right, bottom = box
        fh, fw = frame.shape[:2]
        if fw != FRIEND_SIZE[0] or fh != FRIEND_SIZE[1]:
            sx, sy = fw / float(FRIEND_SIZE[0]), fh / float(FRIEND_SIZE[1])
            left = int(round(left * sx))
            top = int(round(top * sy))
            right = int(round(right * sx))
            bottom = int(round(bottom * sy))
        return frame[max(0, top):max(0, bottom), max(0, left):max(0, right)]

    def _ocr_detail(self, frame: np.ndarray, box: tuple[int, int, int, int], name: str,
                    lang: str = "chi_sim", *, preprocess: str = "",
                    single_line: bool = True) -> dict[str, Any]:
        """Gate 23A：单行 ROI OCR 明细（RapidOCR 单行识别 + 置信度）。"""
        device = self._ocr_device()
        if not callable(getattr(device, "recognize", None)) and not callable(
                getattr(device, "recognize_detailed", None)):
            return {"text": "", "confidence": 0.0, "engine": "none"}
        crop = self._crop_ref(frame, box)
        if crop.size == 0:
            return {"text": "", "confidence": 0.0, "engine": "none"}
        rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        if preprocess in ("bw175", "bw205"):
            # 真机实测：橙色星域文字在米色卡片上，固定灰度阈值二值化后 4× 近邻放大更易识别
            thr = 175 if preprocess == "bw175" else 205
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            bw = np.where(gray < thr, 0, 255).astype("uint8")
            rgb = cv2.resize(bw, None, fx=4, fy=4, interpolation=cv2.INTER_NEAREST)
            rgb = cv2.cvtColor(rgb, cv2.COLOR_GRAY2RGB)
        elif preprocess == "clahe":
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4)).apply(gray)
            rgb = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
            rgb = cv2.cvtColor(rgb, cv2.COLOR_GRAY2RGB)
        else:
            # Gate 22A-v3 真机实测：630 参考帧裁剪 + 3× 放大比直接 OCR 高清原帧更稳（小字清晰）
            scale = 3 if crop.shape[0] < 120 else 2
            rgb = cv2.resize(rgb, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        image = Image.fromarray(rgb)
        try:
            return ocr_engine.recognize_for_device(
                device, image, name, lang=lang, psm="7", whitelist=None,
                single_line=single_line)
        except Exception:  # noqa: BLE001 - 单次 OCR 失败按未识别处理
            return {"text": "", "confidence": 0.0, "engine": "error"}

    def _ocr(self, frame: np.ndarray, box: tuple[int, int, int, int], name: str,
             lang: str = "chi_sim", *, preprocess: str = "") -> str:
        detail = self._ocr_detail(frame, box, name, lang, preprocess=preprocess)
        return str(detail.get("text") or "")

    def _ocr_star_domain(self, frame: np.ndarray, box: tuple[int, int, int, int],
                         name: str) -> str:
        """📍星域专用 OCR：多预处理变体依次尝试，命中已知星域即返回（真机实测更稳）。"""
        last = ""
        for idx, variant in enumerate(("", "bw175", "bw205", "clahe")):
            raw = self._ocr(frame, box, f"{name}{idx}", preprocess=variant)
            if raw.strip():
                last = raw
            if extract_star_domain(raw):
                return raw
        return last

    def _ocr_quota_detail(self, frame: np.ndarray, box: tuple[int, int, int, int],
                          name: str, lang: str = "chi_sim") -> dict[str, Any]:
        """Gate 22A-v3/23A：修剪次数数字专用 OCR（白字灰度>185 固定阈值掩码 → 黑字白底 3× 近邻放大）。"""
        device = self._ocr_device()
        if not callable(getattr(device, "recognize", None)) and not callable(
                getattr(device, "recognize_detailed", None)):
            return {"text": "", "confidence": 0.0, "engine": "none"}
        crop = self._crop_ref(frame, box)
        if crop.size == 0:
            return {"text": "", "confidence": 0.0, "engine": "none"}
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        mask = np.where(gray > 185, 0, 255).astype("uint8")
        up = cv2.resize(mask, None, fx=3, fy=3, interpolation=cv2.INTER_NEAREST)
        image = Image.fromarray(up).convert("RGB")
        try:
            return ocr_engine.recognize_for_device(
                device, image, name, lang=lang, psm="7", whitelist=None, single_line=True)
        except Exception:  # noqa: BLE001
            return {"text": "", "confidence": 0.0, "engine": "error"}

    def _ocr_quota_number(self, frame: np.ndarray, box: tuple[int, int, int, int],
                          name: str, lang: str = "chi_sim") -> str:
        return str(self._ocr_quota_detail(frame, box, name, lang).get("text") or "")

    # ------------------------------------------------------------ 状态判断
    def _stopped(self) -> bool:
        if self.stop_event is not None and self.stop_event.is_set():
            return True
        if self.should_stop is not None:
            try:
                if self.should_stop():
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def _near_deadline(self) -> bool:
        if self.deadline is None:
            return False
        return (self.deadline - self.clock()) <= NEAR_WAKE_BUFFER_SECONDS

    def _remaining_quota(self) -> int:
        if self.service is None:
            return 200
        try:
            return max(0, int(self.service.remaining_for(self.user_id)))
        except Exception:  # noqa: BLE001
            return 0

    def _find(self, frame: np.ndarray, name: str,
              region: tuple[int, int, int, int] | None = None) -> dict[str, Any] | None:
        thresholds = DEFAULT_THRESHOLDS
        hit = match_template_cross_theme(
            frame, self._template(name), assets_dir=self.assets_dir, region=region,
            threshold=thresholds.get(name, 0.84))
        return hit if hit.get("ok") else None

    def _is_list(self, frame: np.ndarray) -> bool:
        # Gate 22A-v3：真机实测「好友列表」标题模板在 y≈0.26H 居中；旧区域 y<0.17H 已不准
        if self._is_list_strong(frame):
            return True
        # Gate 22A-fix4：结构兜底——帧差≥20 且命中关闭×/多个橙色「拜访」按钮
        if self._last_own_garden_frame is not None:
            try:
                delta = self._frame_delta(frame, self._last_own_garden_frame)
            except Exception:  # noqa: BLE001
                delta = 0.0
            if delta >= 20.0 and self._has_list_structure(frame):
                return True
        return False

    def _is_list_strong(self, frame: np.ndarray) -> bool:
        """Gate 23B：仅凭「好友列表」标题模板或标题 OCR 确认列表（不含结构兜底）。

        用于资料卡/返回路径：结构兜底在自家/好友花园出现橙色元素时可能误判，
        导致把非列表帧当成 current 继续翻页或进入阶段 B（实测 list_end）。
        """
        if frame is None:
            return False
        title_box = _px_box(LIST_TITLE_BOX_NORM)
        for box in (title_box, LIST_TITLE_REGION):
            if self._find(frame, "list_title", box):
                return True
        for box in (LIST_TITLE_REGION, title_box):
            text = self._ocr(frame, box, "friend_list_title")
            if any(k in text for k in FRIEND_LIST_OCR_KEYWORDS):
                return True
            masked = self._ocr_white_mask(frame, box, "friend_list_title_mask")
            if any(k in masked for k in FRIEND_LIST_OCR_KEYWORDS):
                return True
        return False

    def _has_list_structure(self, frame: np.ndarray) -> bool:
        """结构兜底：右侧一列出现 ≥2 个橙色「拜访」按钮（好友列表卡片特征）。"""
        try:
            height, width = frame.shape[:2]
            region = frame[int(height * 0.34):int(height * 0.97),
                           int(width * 0.68):int(width * 0.97)]
            if region.size == 0:
                return False
            hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
            mask = (((hsv[:, :, 0] >= 6) & (hsv[:, :, 0] <= 28)
                     & (hsv[:, :, 1] >= 90) & (hsv[:, :, 2] >= 140)).astype("uint8") * 255)
            if int(mask.sum()) == 0:
                return False
            contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            min_area = (width * 0.03) * (height * 0.012)
            hits = sum(1 for contour in contours if cv2.contourArea(contour) >= min_area)
            return hits >= 2
        except Exception:  # noqa: BLE001
            return False

    def _foreground_package(self) -> str:
        """尽力读取当前前台包名（诊断用，失败返回空串）。"""
        device = self._runner_device()
        for attr in ("foreground_package", "current_package", "top_package"):
            value = getattr(device, attr, "")
            if closer := (value() if callable(value) else value):
                return str(closer)
        return ""

    def _write_fail_diag(self, frame: np.ndarray | None, *, tag: str = "friend_list_fail") -> str:
        """Gate 22A-fix4：失败截图落盘 /tmp/sfa_diag/friend_list_fail.png（仅保留最新 1 张）。"""
        if frame is None:
            return ""
        try:
            target_dir = Path(FRIEND_DIAG_DIR)
            target_dir.mkdir(parents=True, exist_ok=True)
            path = target_dir / FRIEND_LIST_FAIL_IMAGE
            cv2.imwrite(str(path), frame)
            return str(path)
        except Exception:  # noqa: BLE001 - 落盘失败不影响主流程
            return ""

    def _read_friend_total(self, frame: np.ndarray) -> int | None:
        """OCR 读取好友列表「好友数量(N/500)」，数字需置信度 >= 0.85；低置信扩宽 ROI 复读。

        Gate 23B：逐行判定置信度（整块 ROI 最小值被噪声拉低时不再误拒），并兼容
        全角/半角括号与空格（解析统一走 NFKC 归一的 parse_friend_total）。
        """
        box = _px_box(LIST_TOTAL_BOX_NORM)
        min_conf = ocr_engine.DEFAULT_MIN_CONFIDENCE

        def _parse(detail: dict[str, Any]) -> int | None:
            value = parse_detail_text(detail, parse_friend_total, min_conf)
            return int(value) if value is not None else None

        for detail in (
                self._ocr_detail(frame, box, "friend_total"),
                self._ocr_white_mask_detail(frame, box, "friend_total_mask")):
            total = _parse(detail)
            if total is not None:
                return total
        left, top, right, bottom = box
        pad_x = int(round(FRIEND_SIZE[0] * 0.03))
        pad_y = int(round(FRIEND_SIZE[1] * 0.008))
        wide = (max(0, left - pad_x), max(0, top - pad_y),
                min(FRIEND_SIZE[0], right + pad_x), min(FRIEND_SIZE[1], bottom + pad_y))
        detail = self._ocr_detail(frame, wide, "friend_total_wide")
        return _parse(detail)

    def _persist_friend_total(self, total: int) -> None:
        """持久化好友总数（作为建库进度分母与增量触发器），失败忽略。"""
        self.total_friends_observed = max(self.total_friends_observed, int(total))
        try:
            from ..services import friend_collect

            value = friend_collect.set_total_friends_observed(self.user_id, int(total))
            if value:
                self.total_friends_observed = max(self.total_friends_observed, int(value))
        except Exception:  # noqa: BLE001
            pass

    def _read_prune_quota(self, frame: np.ndarray) -> tuple[int, int] | None:
        """OCR 读取「修剪次数：X/200」，返回 (X, 200) 或 None。

        Gate 22A-v3 真机实测：整条文案中夹着剪刀图标，直接 OCR 易把 120 读成 20/420；
        先用数字专用框白字掩码（>185）识别并清洗非数字字符，失败再扩宽 ROI 复读，
        最后回退整条文案彩色 / 白字掩码 OCR。Gate 23A：数字读数需置信度 >= 0.85。
        """
        min_conf = ocr_engine.DEFAULT_MIN_CONFIDENCE
        box_num = _px_box(QUOTA_NUMBER_BOX_NORM)
        detail = self._ocr_quota_detail(frame, box_num, "friend_prune_number")
        if float(detail.get("confidence") or 0.0) >= min_conf:
            parsed = parse_prune_quota(re.sub(r"[^0-9/]", "", str(detail.get("text") or "")))
            if parsed is not None:
                return parsed
        left, top, right, bottom = box_num
        pad_x = int(round(FRIEND_SIZE[0] * 0.03))
        pad_y = int(round(FRIEND_SIZE[1] * 0.008))
        wide_box = (max(0, left - pad_x), max(0, top - pad_y),
                    min(FRIEND_SIZE[0], right + pad_x), min(FRIEND_SIZE[1], bottom + pad_y))
        wide = self._ocr_quota_detail(frame, wide_box, "friend_prune_number_wide")
        if float(wide.get("confidence") or 0.0) >= min_conf:
            parsed = parse_prune_quota(re.sub(r"[^0-9/]", "", str(wide.get("text") or "")))
            if parsed is not None:
                return parsed
        box = _px_box(FRIEND_QUOTA_BOX_NORM)
        detail = self._ocr_detail(frame, box, "friend_prune_quota")
        if float(detail.get("confidence") or 0.0) >= min_conf:
            parsed = parse_prune_quota(re.sub(r"[^0-9/]", "", str(detail.get("text") or "")))
            if parsed is not None:
                return parsed
        masked = self._ocr_white_mask_detail(frame, box, "friend_prune_quota_mask")
        if float(masked.get("confidence") or 0.0) >= min_conf:
            return parse_prune_quota(re.sub(r"[^0-9/]", "", str(masked.get("text") or "")))
        return None

    def _persist_game_quota(self, quota: tuple[int, int] | None, *,
                            mode: str = "") -> dict[str, Any] | None:
        """Gate 23E：真机「修剪次数：X/200」已证实为已用口径——立即按已用原子落库。

        today_used = max(本地今日累计, X)（绝不回退）；used >= cap 时置位
        :attr:`_quota_full` 并打印满额熔断日志（本轮立即停机回家）。
        """
        if quota is None:
            return None
        try:
            raw, cap = int(quota[0]), int(quota[1])
        except (TypeError, ValueError, IndexError):
            return None
        result: dict[str, Any] | None = None
        try:
            method = getattr(self.service, "record_game_quota", None) \
                if self.service is not None else None
            if callable(method):
                result = method(self.user_id, raw, cap, mode="used")
            else:
                from ..services import friend_collect

                result = friend_collect.set_game_quota(self.user_id, raw, cap, mode="used")
        except Exception as exc:  # noqa: BLE001 - 配额校准落库失败不影响采花
            self.say(f"[好友采集] 游戏内修剪次数落库失败（忽略）：{type(exc).__name__}: {exc}")
            return None
        used = int((result or {}).get("used") or 0)
        cap_value = int((result or {}).get("cap") or cap)
        if used >= cap_value > 0 and not self._quota_full:
            self._quota_full = True
            self.say(f"[好友采集] 今日配额已满（{cap_value}/{cap_value}），"
                     "立即结束本轮并回家。")
        log_key = (raw, cap)
        if log_key != self._last_game_quota_log:
            self._last_game_quota_log = log_key
            self.say(f"[好友采集] 游戏内修剪次数 {raw}/{cap_value} 已按已用口径"
                     f"写入今日配额（当前已用 {used} 朵）。")
        return result

    def _calibrate_quota_delta(self, before: tuple[int, int] | None,
                               after: tuple[int, int] | None) -> int | None:
        """前后「修剪次数」对比推算真实采集朵数，并自动锁死是已用还是剩余口径。"""
        if before is None or after is None:
            return None
        if after[0] > before[0]:
            self._quota_mode = "used"
            return int(after[0] - before[0])
        if after[0] < before[0]:
            self._quota_mode = "remaining"
            return int(before[0] - after[0])
        return 0 if self._quota_mode else None

    def _find_big_scissors_button(self, frame: np.ndarray | None) -> dict[str, Any] | None:
        """在底部居中框域（0.33W~0.67W × 0.85H~0.95H）内寻找大剪刀按钮。"""
        if frame is None:
            return None
        return self._find(frame, "large_scissors", _px_box(BIG_SCISSORS_BOX_NORM))

    def _ocr_white_mask_detail(self, frame: np.ndarray, box: tuple[int, int, int, int],
                               name: str, lang: str = "chi_sim") -> dict[str, Any]:
        """复用背包白字高光掩码（黑字白底 3×）做 OCR，返回识别明细（含置信度）。"""
        crop = self._crop_ref(frame, box)
        if crop.size == 0:
            return {"text": "", "confidence": 0.0, "engine": "none"}
        try:
            from ..services.backpack_inventory import prepare_white_text_mask
            masked = prepare_white_text_mask(
                Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)), scale=3)
        except Exception:  # noqa: BLE001 - 掩码生成失败按未命中处理
            return {"text": "", "confidence": 0.0, "engine": "none"}
        device = self._ocr_device()
        if not callable(getattr(device, "recognize", None)) and not callable(
                getattr(device, "recognize_detailed", None)):
            return {"text": "", "confidence": 0.0, "engine": "none"}
        try:
            return ocr_engine.recognize_for_device(
                device, masked, name, lang=lang, psm="7", whitelist=None, single_line=True)
        except Exception:  # noqa: BLE001
            return {"text": "", "confidence": 0.0, "engine": "error"}

    def _ocr_white_mask(self, frame: np.ndarray, box: tuple[int, int, int, int],
                        name: str) -> str:
        return str(self._ocr_white_mask_detail(frame, box, name).get("text") or "")

    def _is_own_garden(self, frame: np.ndarray) -> bool:
        return self._find(frame, "friends_button", ENTRY_REGION) is not None

    def locate_friend_entry(self, frame: np.ndarray) -> dict[str, Any]:
        """Gate 22A-fix5：仅在底栏右侧硬 ROI 内定位「好友」入口（禁止全图匹配）。

        返回 {found, center(630×1422 参考系), method(template/ocr/anchor_fallback),
        score, rejected_out_of_roi}。任何落在 ROI 之外的模板命中一律判误匹配丢弃并
        回退到标定锚点（0.89W/0.905H → 物理像素约 (1139, 2563)）。
        """
        roi = entry_roi_box()
        hit = match_template_cross_theme(
            frame, self._template("friends_button"), assets_dir=self.assets_dir,
            region=roi, threshold=DEFAULT_THRESHOLDS["friends_button"])
        rejected = False
        if hit.get("ok") and hit.get("center") is not None:
            if in_entry_roi(hit["center"], roi):
                return {"found": True, "center": tuple(hit["center"]), "method": "template",
                        "score": float(hit.get("score") or 0.0),
                        "rejected_out_of_roi": False}
            rejected = True  # ROI 之外的高分命中：判为误匹配丢弃
        # 诊断：全图若出现 ROI 之外的越界「好友」高分命中（如屏幕中央干扰），仅记录并丢弃
        if not rejected:
            wide = match_template_cross_theme(
                frame, self._template("friends_button"), assets_dir=self.assets_dir,
                region=(0, 0, FRIEND_SIZE[0], FRIEND_SIZE[1]),
                threshold=DEFAULT_THRESHOLDS["friends_button"])
            if (wide.get("ok") and wide.get("center") is not None
                    and not in_entry_roi(wide["center"], roi)):
                rejected = True
        text = self._ocr(frame, roi, "friend_entry_text")
        if "好友" in text:
            return {"found": True, "center": _px_point(FRIEND_ENTRY_ANCHOR),
                    "method": "ocr", "score": 0.0,
                    "rejected_out_of_roi": bool(rejected)}
        if rejected:
            return {"found": True, "center": _px_point(FRIEND_ENTRY_ANCHOR),
                    "method": "anchor_fallback", "score": 0.0,
                    "rejected_out_of_roi": True}
        return {"found": False, "center": _px_point(FRIEND_ENTRY_ANCHOR),
                "method": "anchor_fallback", "score": 0.0,
                "rejected_out_of_roi": False}

    @staticmethod
    def _frame_delta(current: np.ndarray, reference: np.ndarray) -> float:
        """两帧平均绝对差（0~255），用于判断点击后画面是否变化。"""
        try:
            if current is None or reference is None:
                return 255.0
            if current.shape != reference.shape:
                current = cv2.resize(current, (reference.shape[1], reference.shape[0]),
                                     interpolation=cv2.INTER_AREA)
            diff = cv2.absdiff(
                cv2.cvtColor(current, cv2.COLOR_BGR2GRAY),
                cv2.cvtColor(reference, cv2.COLOR_BGR2GRAY))
            return float(diff.mean())
        except Exception:  # noqa: BLE001 - 帧差计算失败按显著变化处理
            return 255.0

    # ------------------------------------------------------------ Gate 22A-v2：策略与好友资料
    def _today_counts(self) -> dict[str, int]:
        getter = getattr(self.service, "today_crop_counts", None)
        if callable(getter):
            try:
                return dict(getter(self.user_id) or {})
            except Exception:  # noqa: BLE001
                pass
        try:
            from ..services import friend_collect

            return friend_collect.today_crop_counts(self.user_id)
        except Exception:  # noqa: BLE001
            return {}

    def _load_roster(self) -> None:
        if self._roster_loaded:
            return
        self._roster_loaded = True
        try:
            from ..services import friend_roster

            for entry in friend_roster.list_roster(self.user_id, limit=200):
                nick = str(entry.get("nickname") or "").strip()
                level = entry.get("star_level")
                if nick and level is not None:
                    self._roster_stars[nick] = int(level)
        except Exception:  # noqa: BLE001
            pass

    def _load_roster_traits(self) -> None:
        """Gate 22A-fix4：加载已有好友画像（主题/纯种/星级），供排序与建库模式判定。"""
        if self._roster_traits:
            return
        try:
            from ..services import friend_roster

            self._roster_traits = friend_roster.roster_traits_map(self.user_id)
        except Exception:  # noqa: BLE001
            self._roster_traits = {}

    def _prepare_plan(self) -> None:
        """进入巡采前准备目标计划：手动清单进度或自动策略花种优先表。"""
        if self.mode_type == "manual":
            self.manual_done = {str(k): int(v or 0)
                                for k, v in self._today_counts().items()}
            self.priority_crops = [item["crop_name"] for item in self.manual_targets]
            return
        self._load_roster()
        try:
            from .. import db
            from ..services import friend_collect

            rows = db.q(
                "SELECT crop_code, name, grow_minutes, stock_qty, reserve_min_qty,"
                " is_unlocked FROM crop_catalog ORDER BY sort_order, crop_code")
            for row in rows:
                name = str(row.get("name") or "").strip()
                code = str(row.get("crop_code") or "").strip()
                if name and code:
                    self._crop_code_by_name[name] = code
            low = friend_collect.low_stock_targets(rows)
            self.priority_crops = auto_crop_priority(self.auto_strategy, rows, low)
        except Exception:  # noqa: BLE001
            self.priority_crops = []

    def _manual_pending(self) -> list[dict[str, Any]]:
        return manual_remaining(self.manual_targets, self.manual_done)

    def _manual_remaining_total(self) -> int:
        return sum(int(item["remaining"]) for item in self._manual_pending())

    def _ocr_available(self) -> bool:
        device = self._ocr_device()
        return (callable(getattr(device, "recognize", None))
                or callable(getattr(device, "recognize_detailed", None)))

    def _rank_list_candidates(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Gate 22A-v3 阶段 B 定向排序：高阶星域 & 高星花种 > 纯种整园 > 标准主题，
        白雪/混种降权；仅保留可见「拜访」按钮且带 ✂️ 的候选行。"""
        self._load_roster_traits()
        scored: list[tuple[int, int, dict[str, Any]]] = []
        for index, row in enumerate(rows):
            if not row.get("visit_center") or not row.get("has_scissors"):
                continue
            nickname = str(row.get("nickname") or "")
            domain = str(row.get("domain") or "")
            traits = self._roster_traits.get(nickname) or {}
            score = domain_rank(domain) * 100
            if traits:
                if traits.get("is_pure_garden"):
                    score -= 15
                elif "is_pure_garden" in traits:
                    score += 10
                theme = str(traits.get("garden_theme") or "")
                if theme == "standard":
                    score -= 5
                elif theme == "snow":
                    score += 20
                star_level = traits.get("star_level")
                if star_level is not None:
                    score -= min(5, max(0, int(star_level)))
            scored.append((score, index, row))
        scored.sort(key=lambda item: (item[0], item[1]))
        return [row for _, _, row in scored]

    def _order_list_targets(self, targets: list[dict[str, Any]],
                            frame: np.ndarray) -> list[dict[str, Any]]:
        """高星优先：按好友行 OCR / 个人好友库星级降序排列，其余策略保持列表原序。"""
        if (self.auto_strategy != "high_star" or len(targets) <= 1
                or not self._ocr_available()):
            return list(targets)
        self._load_roster()
        scored: list[tuple[int | None, int, dict[str, Any]]] = []
        height = frame.shape[0]
        for index, hit in enumerate(targets):
            cx, cy = hit["center"]
            box = (0, max(0, cy - 60), min(300, max(140, cx + 40)), min(height, cy + 60))
            text = self._ocr(frame, box, f"friend_row_{index}")
            name = parse_friend_name(text)
            star = parse_friend_star(text)
            if star is None and name:
                star = self._roster_stars.get(name)
            scored.append((star, index, hit))
        if all(star is None for star, _, _ in scored):
            return list(targets)
        scored.sort(key=lambda item: (item[0] is None, -(item[0] or 0), item[1]))
        return [hit for _, _, hit in scored]

    def _maybe_capture_profile(self, frame: np.ndarray, friend_name: str,
                               friends_star: int | None) -> np.ndarray:
        """记录好友资料卡（刷新周期节流，分享开关同步写入广场）；任何失败不阻塞采花。"""
        if not self.record_friend_profile or not self._ocr_available():
            return frame
        # Gate 23D P0：打开个人资料（点头像）前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("打开个人资料")
        # Gate 22A-fix4：单次巡采建库上限（默认 20 人），超出则断点留待下次等待窗续建
        if self._profiles_captured_this_run >= self.profile_build_limit:
            return frame
        try:
            from ..services import friend_roster, game_profile

            if not friend_roster.profile_capture_due(
                    self.user_id, nickname=friend_name,
                    refresh_days=self.profile_refresh_days):
                return frame
            fields = game_profile.capture_profile_card(
                _FriendProfileAdapter(self), _FriendProfileRunnerShim(self),
                _frame_to_pil(frame), allow_back_fallback=False)
            if not fields:
                self.say(f"[好友采集] 「{friend_name}」资料卡未识别，跳过记录（不影响采花）。")
                shot = self._screenshot()
                return shot if shot is not None else frame
            star_id = str(fields.get("star_id") or "").strip()
            if star_id and not friend_roster.profile_capture_due(
                    self.user_id, star_id=star_id,
                    refresh_days=self.profile_refresh_days):
                shot = self._screenshot()
                return shot if shot is not None else frame
            saved = friend_roster.save_friend_profile(
                self.user_id, fields, share_to_plaza=self.share_friend_to_plaza,
                star_level=friends_star)
            if saved.get("saved"):
                self._last_captured_star_id = str(saved.get("star_id") or "")
                self._profiles_captured_this_run += 1
                extra = "，已分享到好友广场" if saved.get("shared_to_plaza") else ""
                self.say(f"[好友采集] 已记录好友「{saved.get('nickname') or friend_name}」"
                         f"资料（ID {saved['star_id']}{extra}）。")
            shot = self._screenshot()
            return shot if shot is not None else frame
        except Exception as exc:  # noqa: BLE001 - 资料记录失败不影响采花
            self.say(f"[好友采集] 好友资料记录失败（忽略）：{type(exc).__name__}: {exc}")
            return frame

    def _record_roster_visit(self, friend_name: str, friends_star: int | None,
                             harvested: int) -> None:
        if not self.record_friend_profile:
            return
        try:
            from ..services import friend_roster

            friend_roster.record_friend_visit(
                self.user_id, star_id=self._last_captured_star_id, nickname=friend_name,
                star_level=friends_star, harvested=harvested)
        except Exception as exc:  # noqa: BLE001
            self.say(f"[好友采集] 好友拜访统计失败（忽略）：{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------ 主流程
    def run(self) -> HarvestResult:
        if self._stopped():
            return HarvestResult(0, 0, "stopped", {}, self.logs)
        remaining = self._remaining_quota()
        if self._quota_full or remaining <= 0:
            cap_text = max(0, int(self.config.get("daily_cap") or 200))
            self.say(f"[好友采集] 今日配额已满（{cap_text}/{cap_text}），跳过本次巡采。")
            return HarvestResult(0, 0, "quota_full", {}, self.logs)
        if self._near_deadline():
            return HarvestResult(0, 0, "near_wake", {}, self.logs)
        self._prepare_plan()
        if self.mode_type == "manual" and self._manual_remaining_total() <= 0:
            self.say("[好友采集] 手动目标清单已全部达标，跳过本次巡采。")
            return HarvestResult(0, 0, "targets_met", {}, self.logs)
        frame = self._screenshot()
        if frame is None:
            return HarvestResult(0, 0, "no_frame", {}, self.logs)
        # Gate 22A-fix5：仅在底栏右侧硬 ROI 内定位「好友」入口（严禁全图匹配）
        locate = self.locate_friend_entry(frame)
        if not locate["found"]:
            # Gate 22A-fix2：等待窗穿插刚唤醒时星空可能仍在加载动画，
            # 先等 2 秒再确认一次自己花园，避免误判 entry_not_found
            self._wait(2.0)
            frame = self._screenshot()
            if frame is not None:
                locate = self.locate_friend_entry(frame)
        # Gate 22A-fix4：冷启动/拉起后启动页等待（OCR 命中启动文案 → 等 3 秒复检，最多 3 次）
        for splash_try in range(3):
            if locate["found"] or frame is None:
                break
            splash_text = self._ocr(frame, (0, 0, FRIEND_SIZE[0], FRIEND_SIZE[1]),
                                    "friend_garden_splash")
            if not any(k in splash_text for k in ("鸿蒙星空", "加载中", "正在加载")):
                break
            self.say(f"[好友采集] 鸿蒙星空启动页加载中（{splash_try + 1}/3），等待 3 秒复检…")
            self._wait(3.0)
            frame = self._screenshot()
            if frame is not None:
                locate = self.locate_friend_entry(frame)
        # Gate 22A-v3：若停在残留好友列表弹窗/好友花园（上次巡采被中断），先安全退回自家花园
        for recover_try in range(3):
            if locate["found"] or frame is None:
                break
            if self._is_list(frame):
                self.say("[好友采集] 检测到残留好友列表弹窗，先点击右上角 × 关闭并复查。")
                self._click(_px_point((LIST_CLOSE_ANCHOR[0], LIST_CLOSE_ANCHOR[1])))
            elif self._read_prune_quota(frame) is not None:
                self.say("[好友采集] 检测到残留好友花园，先返回并按「回家」按钮回自己花园。")
                self._back()
                self._wait(0.7)
                self._click(_px_point(HOME_BUTTON_ANCHOR))
            else:
                self.say("[好友采集] 未在自己花园，发送系统返回键并复查"
                         f"（{recover_try + 1}/3）。")
                self._back()
            self._wait(0.9)
            frame = self._screenshot()
            if frame is not None:
                locate = self.locate_friend_entry(frame)
        if not locate["found"]:
            # Gate 22A-fix4：失败诊断——前台包名/坐标/帧差/OCR 摘要 + 最新失败截图落盘
            text = self._ocr(frame, ENTRY_REGION, "friend_entry_text") if frame is not None else ""
            diag_shot = self._write_fail_diag(frame, tag="entry_not_found")
            self.say(
                "[好友采集] 未在自己花园确认「好友」入口，停止本次巡采（不影响收种）。"
                f"诊断：pkg={self._foreground_package() or '未知'}，"
                f"命中方式={locate['method']}，"
                f"入口锚点={locate['center']}，"
                f"OCR摘要={text.strip()[:30]!r}"
                + (f"，失败截图已保存 {diag_shot}" if diag_shot else ""))
            return HarvestResult(0, 0, "entry_not_found", {}, self.logs)
        # Gate 22A-fix5：二次校验——任何落点必须在硬 ROI 内，否则强制回退标定锚点
        if not in_entry_roi(locate["center"]):
            locate = {**locate, "center": _px_point(FRIEND_ENTRY_ANCHOR),
                      "method": "anchor_fallback", "rejected_out_of_roi": True}
        entry = {"center": locate["center"], "method": locate["method"]}
        if frame is not None:
            self._last_own_garden_frame = frame
        # Gate 23D P0：点击「好友」入口前必须确认前台仍是鸿蒙星空（防误退桌面后盲点）
        self._require_star_foreground("点击「好友」入口")
        self._click(entry["center"])
        self._wait(FRIEND_ENTRY_SETTLE_SECONDS)
        list_frame = self._screenshot()
        if list_frame is not None and not self._is_list(list_frame):
            # Gate 22A-fix2：点击后面板未打开 → 判定疑似未点中入口：
            # 帧差 < 5（画面几乎未变）时上移 35px 微调重试 1 次，否则补拍复检一次
            before = frame if frame is not None else list_frame
            delta = self._frame_delta(list_frame, before)
            if delta < FRIEND_ENTRY_MIN_FRAME_DELTA:
                cx, cy = entry["center"]
                adjust = (int(cx), max(0, int(cy) - 35))
                self.say(f"[好友采集] 点击「好友」入口 {entry['center']} 后面板未打开"
                         f"（帧差 {delta:.1f} < {FRIEND_ENTRY_MIN_FRAME_DELTA:.0f}），"
                         f"上移 35px 微调重试 {adjust}。")
                self._click(adjust)
                self._wait(FRIEND_ENTRY_SETTLE_SECONDS)
                retry = self._screenshot()
                if retry is not None:
                    list_frame = retry
        if list_frame is None or not self._is_list(list_frame):
            # Gate 22A-fix2：面板确认失败先复检一次（等待 0.6s 补拍）再放弃
            self._wait(0.6)
            retry = self._screenshot()
            if retry is not None and self._is_list(retry):
                list_frame = retry
        if list_frame is None or not self._is_list(list_frame):
            diag_shot = self._write_fail_diag(list_frame, tag="list_not_found")
            title_ocr = (self._ocr(list_frame, _px_box(LIST_TITLE_BOX_NORM), "friend_diag_title")
                         if list_frame is not None else "")
            list_ocr = (self._ocr(list_frame, (0, int(FRIEND_SIZE[1] * 0.30),
                                               FRIEND_SIZE[0], FRIEND_SIZE[1]),
                                  "friend_diag_list")
                        if list_frame is not None else "")
            self.say("[好友采集] 打开好友列表失败（标题/列表模板与 OCR 均未命中），安全退出。"
                     f"诊断：pkg={self._foreground_package() or '未知'}，"
                     f"命中方式={entry.get('method', 'template')}，"
                     f"点击={entry['center']}，"
                     f"帧差={self._frame_delta(list_frame, frame) if list_frame is not None and frame is not None else -1:.1f}，"
                     f"标题OCR={title_ocr.strip()[:60]!r}，"
                     f"列表OCR={list_ocr.strip()[:60]!r}，"
                     + (f"失败截图已保存 {diag_shot}" if diag_shot else "无截图。"))
            self._return_own_garden()
            return HarvestResult(0, 0, "list_not_found", {}, self.logs)

        # Gate 22A-fix4：读「好友数量(N/500)」持久化，作为建库进度分母与增量触发器
        total_observed = self._read_friend_total(list_frame)
        if total_observed is not None:
            self._persist_friend_total(total_observed)
        if self.record_friend_profile:
            self._load_roster_traits()
            roster_total = len(self._roster_traits)
            build_needed = roster_total == 0 or (
                self.total_friends_observed > roster_total)
            if build_needed:
                self._build_mode = "full" if roster_total == 0 else "incremental"
                self.say(
                    f"[好友采集] 进入{'首次全量' if roster_total == 0 else '增量'}列表建库模式"
                    f"（好友总数 {self.total_friends_observed}，本地已建库 {roster_total}，"
                    f"深度补全上限 {self.profile_build_limit} 人）；建库阶段不剪 1 朵花。")
                built, list_after = self._list_build_phase(list_frame, mode=self._build_mode)
                if built <= 0:
                    self.say("[好友采集] 列表建库写入 0 名好友，不视为有效建库完成，"
                             "本轮不进入定向采集（保留至下一可调度窗重试）。")
                    self._return_own_garden()
                    return HarvestResult(0, 0, "roster_empty", {}, list(self.logs))
                self._load_roster_traits()
                if not self._can_start_phase_b():
                    self.say(f"[好友采集] 列表建库写入 {built} 名好友，但当前剩余时间或配额不足，"
                             "转入下一可调度窗定向采集。")
                    self._return_own_garden()
                    return HarvestResult(0, 0, "roster_built", {}, list(self.logs))
                phase_b_frame = self._ensure_list_frame_for_phase_b(list_after)
                if phase_b_frame is None:
                    self.say(f"[好友采集] 列表建库写入 {built} 名好友，但未能确认好友列表，"
                             "转入下一可调度窗定向采集。")
                    self._return_own_garden()
                    return HarvestResult(0, 0, "roster_built", {}, list(self.logs))
                list_frame = phase_b_frame
                self.say(f"[好友采集] 列表建库写入 {built} 名好友，同一轮无缝进入阶段 B 定向采集。")

        max_visits = max(1, int(self.config.get("max_visits_per_run") or 15))
        stop_reason = "completed"
        current = list_frame
        list_pages = 0
        target: dict[str, Any] | None = None
        phase_b_diag_logged = False
        while True:
            if self._stopped():
                stop_reason = "stopped"
                break
            if self._quota_full or self._remaining_quota() <= 0:
                stop_reason = "quota_full"
                break
            if self._near_deadline():
                stop_reason = "near_wake"
                break
            if self.visits >= max_visits:
                stop_reason = "max_visits"
                break
            if self.mode_type == "manual" and self._manual_remaining_total() <= 0:
                stop_reason = "targets_met"
                break
            if not self._is_list_strong(current):
                # Gate 23B：当前帧不是好友列表（桌面/花园/残影）→ 重建列表后再扫
                fixed = self._ensure_list_frame_for_phase_b(current)
                if fixed is None:
                    stop_reason = "list_not_found"
                    break
                current = fixed
            # Gate 22A-v3 阶段 B：列表行 OCR（昵称+星域+✂️）+ 策略排序选首位目标
            rows = self._scan_list_rows(current)
            if not rows and list_pages == 0:
                self.say(self._list_zero_row_diag("阶段 B 首屏"))
            candidates = self._rank_list_candidates(rows)
            if not candidates and rows and not phase_b_diag_logged:
                phase_b_diag_logged = True
                info = self._last_list_scan or {}
                with_visit = sum(1 for r in rows if r.get("visit_center"))
                with_scissors = sum(1 for r in rows if r.get("has_scissors"))
                self.say(
                    f"[好友采集] 阶段 B 列表无候选诊断（第 {list_pages + 1} 页）："
                    f"解析行={len(rows)}，有拜访坐标={with_visit}，带✂️={with_scissors}，"
                    f"拜访按钮={int(info.get('buttons') or 0)}，"
                    f"整块兜底={bool(info.get('fallback_used'))}，"
                    f"列表确认={self._is_list_strong(current)}，"
                    f"丢弃原因={info.get('discard_reason') or 'none'}，"
                    f"原始OCR前5段=[{' | '.join(info.get('raw_segments') or [])}]")
            if candidates:
                target = candidates[0]
                break
            if list_pages >= LIST_MAX_PAGES or not self._swipe_list():
                stop_reason = "list_end"
                break
            list_pages += 1
            self._wait(0.6)
            next_frame = self._screenshot()
            if next_frame is None:
                stop_reason = "no_frame"
                break
            try:
                delta = self._frame_delta(next_frame, current)
            except Exception:  # noqa: BLE001
                delta = 0.0
            current = next_frame
            if delta < 2.0 and not self._rank_list_candidates(self._scan_list_rows(current)):
                stop_reason = "list_end"
                break
        if target is not None:
            # Gate 22A-v3：进入首位目标好友花园后，改用园内底部横向好友条逐张切换
            # 并向左翻页（不再返回列表逐人进出，彻底修复 2 人即 list_end 退出）
            if not self._visit_friend(target, return_to_list=False):
                stop_reason = "no_frame"
            else:
                visit_harvested = self._visit_harvested
                if visit_harvested > 0:
                    self.harvested += visit_harvested
                self.visits += 1
                self._emit_progress()
                if self._can_continue_harvest(max_visits):
                    self._bottom_bar_walk(max_visits)
                if self._stopped():
                    stop_reason = "stopped"
                elif self._quota_full or self._remaining_quota() <= 0:
                    stop_reason = "quota_full"
                elif self._near_deadline():
                    stop_reason = "near_wake"
                elif self.visits >= max_visits:
                    stop_reason = "max_visits"
                else:
                    stop_reason = "bottom_bar_end"

        self._return_own_garden()
        if stop_reason == "completed" and (self._quota_full
                                           or self._remaining_quota() <= 0):
            stop_reason = "quota_full"
        if (stop_reason == "completed" and self.mode_type == "manual"
                and self._manual_remaining_total() <= 0):
            stop_reason = "targets_met"
        self.say(f"[好友采集] 本次巡采结束：拜访 {self.visits} 位好友，采集 {self.harvested} 朵"
                 f"（原因：{stop_reason}）。")
        return HarvestResult(self.visits, self.harvested, stop_reason,
                             dict(self.crops), list(self.logs))

    def _emit_progress(self) -> None:
        if self._on_progress is None:
            return
        try:
            self._on_progress({"visits": self.visits, "harvested": self.harvested,
                               "remaining": self._remaining_quota()})
        except Exception:  # noqa: BLE001
            pass

    def _harvest_with_big_scissors(self, button: dict[str, Any], remaining: int,
                                   max_clicks: int | None, per_friend_cap: int,
                                   already: int) -> tuple[int, "np.ndarray | None"]:
        """Gate 22A-fix4：连点居中大剪刀收获闭环（每 6 次复检消失/修剪次数触底）。"""
        interval = max(0.05, int(self.config.get("click_interval_ms") or 250) / 1000.0)
        gained = 0
        clicks = 0
        last_frame = None
        while True:
            if self._stopped() or self._near_deadline():
                break
            if remaining - gained <= 0:
                break
            if max_clicks is not None and already + gained >= max_clicks:
                break
            if per_friend_cap and already + gained >= per_friend_cap:
                break
            if button is None:
                break
            # Gate 23D P0：剪花连点前必须确认前台仍是鸿蒙星空
            self._require_star_foreground("剪花连点")
            self._click(button["center"])
            gained += 1
            clicks += 1
            self._wait(interval)
            if clicks % BIG_SCISSORS_RECHECK_EVERY == 0:
                probe = self._screenshot()
                if probe is None:
                    break
                last_frame = probe
                button = self._find_big_scissors_button(probe)
                quota = self._read_prune_quota(probe)
                if quota is not None and quota[0] >= quota[1]:
                    # Gate 23E：满额立即停机——已用口径落库（置位 _quota_full）后 break
                    self._persist_game_quota(quota, mode="used")
                    break
                if button is None:
                    break
        # Gate 22A-v3：循环结束补拍一帧最新画面（大剪刀消失/底条恢复 + 最新修剪次数），
        # 避免用第 6 次复检时的旧帧读取修剪次数导致差值校准偏小
        if gained > 0:
            final_probe = self._screenshot()
            if final_probe is not None:
                last_frame = final_probe
        return gained, last_frame

    def _update_roster_traits(self, friend_name: str, garden_theme: str,
                              purity: dict[str, Any]) -> None:
        """Gate 22A-fix4：回写好友地块主题（standard/snow）与纯种画像。"""
        if not self.record_friend_profile:
            return
        try:
            from ..services import friend_roster

            friend_roster.update_garden_traits(
                self.user_id, star_id=self._last_captured_star_id,
                nickname=friend_name, garden_theme=garden_theme,
                crop_variety_count=int(purity.get("crop_variety_count") or 0),
                is_pure_garden=bool(purity.get("is_pure_garden")),
                recent_crop_code="")
        except Exception as exc:  # noqa: BLE001
            self.say(f"[好友采集] 好友地块画像写入失败（忽略）：{type(exc).__name__}: {exc}")

    def _find_list_visit_buttons(self, frame: np.ndarray) -> list[tuple[int, int]]:
        """Gate 22A-v3：用橙色「拜访」按钮定位好友列表每一行（630×1422 参考系）。

        真机实测：拜访按钮在 x≈0.74~0.91W、y≈0.34~0.90H，宽 0.176W / 高 0.027H；
        底部「邀请好友 / 添加好友」按钮面积更大且 y>0.90H，必须排除。
        """
        try:
            height, width = frame.shape[:2]
            y0, y1 = int(height * 0.34), int(height * 0.90)
            x0, x1 = int(width * 0.70), int(width * 0.96)
            region = frame[y0:y1, x0:x1]
            if region.size == 0:
                return []
            hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
            mask = (((hsv[:, :, 0] >= 6) & (hsv[:, :, 0] <= 28)
                     & (hsv[:, :, 1] >= 90) & (hsv[:, :, 2] >= 140)).astype("uint8") * 255)
            contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            min_area = (width * 0.03) * (height * 0.012)
            points: list[tuple[int, int]] = []
            for contour in contours:
                if cv2.contourArea(contour) < min_area:
                    continue
                bx, by, bw, bh = cv2.boundingRect(contour)
                if bw > width * 0.24 or bh > height * 0.06:
                    continue
                points.append((x0 + bx + bw // 2, y0 + by + bh // 2))
            points.sort(key=lambda item: (item[1], item[0]))
            merged: list[tuple[int, int]] = []
            for point in points:
                if merged and abs(point[1] - merged[-1][1]) < 30:
                    continue
                merged.append(point)
            return merged
        except Exception:  # noqa: BLE001
            return []

    def _list_scissors_present(self, frame: np.ndarray, by: int) -> bool:
        """列表行头像右下角 ✂️ 图标像素检测（真机行布局：x 0.19~0.28W, y by-0.004H~by+0.026H）。"""
        try:
            height, width = frame.shape[:2]
            x1 = max(0, int(width * 0.19))
            x2 = min(width, int(width * 0.28))
            y1 = max(0, by - int(height * 0.004))
            y2 = min(height, by + int(height * 0.026))
            crop = frame[y1:y2, x1:x2]
            if crop.size == 0:
                return False
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            orange = int(((hsv[:, :, 0] <= 24) & (hsv[:, :, 1] >= 60)
                          & (hsv[:, :, 2] >= 120)).sum())
            return orange >= 40
        except Exception:  # noqa: BLE001
            return False

    def _scan_list_rows(self, frame: np.ndarray) -> list[dict[str, Any]]:
        """Gate 22A-v3：纯列表 OCR 解析每行「真实昵称 + 📍星域 + ✂️ 状态」。

        真机实测（630×1422 参考系，by=拜访按钮中心）：
          昵称 x 0.20~0.62W, y by-0.034H~by-0.006H
          星域 x 0.72~0.97W, y by-0.044H~by-0.014H（📍图标右侧）
          ✂️  x 0.19~0.28W, y by-0.004H~by+0.026H（橙色手柄像素检测）
        """
        rows: list[dict[str, Any]] = []
        raw_segments: list[str] = []
        height, width = FRIEND_SIZE[1], FRIEND_SIZE[0]
        buttons = self._find_list_visit_buttons(frame)
        discarded = 0
        for bx, by in buttons:
            name_box = (int(width * 0.20), max(0, by - int(height * 0.034)),
                        int(width * 0.62), max(0, by - int(height * 0.006)))
            domain_box = (int(width * 0.72), max(0, by - int(height * 0.044)),
                          int(width * 0.97), max(0, by - int(height * 0.014)))
            name_text = self._ocr(frame, name_box, "friend_list_row_name")
            domain_text = self._ocr_star_domain(frame, domain_box, "friend_list_row_domain")
            if str(name_text or "").strip():
                raw_segments.append(str(name_text).strip())
            if str(domain_text or "").strip():
                raw_segments.append(str(domain_text).strip())
            parsed = parse_list_row_text(f"{name_text}\n{domain_text}")
            parsed["domain"] = extract_star_domain(domain_text) or parsed["domain"]
            parsed["has_scissors"] = bool(parsed["has_scissors"]
                                          or self._list_scissors_present(frame, by))
            parsed["visit_center"] = (bx, by)
            parsed["center"] = (bx, by)
            parsed["text"] = f"{name_text.strip()[:40]}|{domain_text.strip()[:40]}"
            if not parsed["nickname"] and not parsed["domain"]:
                discarded += 1
                continue
            rows.append(parsed)
        fallback_used = False
        if not rows:
            fallback_used = True
            text = self._ocr(frame, _px_box(LIST_ROW_TEXT_BOX_NORM), "friend_list_rows_all")
            for line in str(text or "").splitlines():
                if line.strip():
                    raw_segments.append(line.strip())
                parsed = parse_list_row_text(line)
                if parsed["nickname"] or parsed["domain"]:
                    parsed["visit_center"] = None
                    rows.append(parsed)
        discard_reason = ""
        if not rows:
            if not buttons:
                discard_reason = "no_visit_button"
            elif not raw_segments:
                discard_reason = "row_ocr_empty"
            elif fallback_used and discarded == len(buttons):
                discard_reason = "row_parse_rejected"
            else:
                discard_reason = "row_ocr_low_confidence_or_rejected"
        # Gate 23B：保存最近一次列表页解析诊断（0 行时由调用方打印单行结构化诊断）
        self._last_list_scan = {
            "buttons": len(buttons),
            "rows": len(rows),
            "discarded": discarded,
            "fallback_used": fallback_used,
            "raw_segments": raw_segments[:5],
            "discard_reason": discard_reason,
        }
        return rows

    def _list_zero_row_diag(self, stage: str = "建库") -> str:
        """Gate 23B：列表页解析 0 行时的结构化单行诊断（原始 OCR 前 5 段 + 按钮数 + 丢弃原因）。"""
        info = getattr(self, "_last_list_scan", None) or {}
        segments = "、".join(
            repr(str(text)[:24]) for text in (info.get("raw_segments") or [])[:5]) or "无"
        return (f"[好友采集] 列表页解析 0 行诊断（{stage}）："
                f"拜访按钮={int(info.get('buttons') or 0)}，"
                f"丢弃={int(info.get('discarded') or 0)}，"
                f"原因={info.get('discard_reason') or 'unknown'}，"
                f"原始OCR前5段=[{segments}]")

    # ------------------------------------------------------------ Gate 23D：深度补全「底部卡片条连续扫库」
    def _read_garden_friend_name(self, frame: np.ndarray) -> str:
        """读取当前好友花园左上角昵称（去重判定用，失败返回空串）。"""
        if not self._ocr_available():
            return ""
        for box, tag in (((20, 130, 320, 260), "friend_header_name"),
                         ((20, 95, 300, 230), "friend_bar_name")):
            try:
                name = parse_friend_name(self._ocr(frame, box, tag))
            except Exception:  # noqa: BLE001 - 昵称 OCR 失败按未知处理
                name = ""
            if name:
                return name
        try:
            return parse_friend_name(
                self._ocr_white_mask(frame, (20, 130, 320, 260), "friend_header_name_mask")) or ""
        except Exception:  # noqa: BLE001
            return ""

    def _due_enrich_row(self, row: dict[str, Any], seen: set[str]) -> bool:
        """该列表行是否仍需深度补全资料（开启开关 / 未达上限 / 有拜访坐标 / 刷新周期内未补全）。"""
        if not self.record_friend_profile:
            return False
        nick = str(row.get("nickname") or "").strip()
        if not nick or not row.get("visit_center") or nick in seen:
            return False
        if self._profiles_captured_this_run >= self.roster_enrich_limit:
            return False
        try:
            from ..services import friend_roster

            return bool(friend_roster.profile_capture_due(
                self.user_id, nickname=nick, refresh_days=self.profile_refresh_days))
        except Exception:  # noqa: BLE001 - 查询异常按可补全处理
            return True

    def _recover_after_profile_failure(self, frame: np.ndarray | None) -> np.ndarray | None:
        """Gate 23D：资料卡打开/识别失败后取回真实画面；疑似残留资料弹窗时点 × 兜底关闭。

        不能复用打开前的旧花园帧（真机实测：某好友头像点击未命中或弹窗未识别时，旧帧会让后续
        底条卡片点击落到错误界面）；先取一张真实截图，与旧帧差异较大时按资料弹窗右上角 ×
        关闭（不发送系统返回键，避免在好友花园把元服务退回桌面）。
        """
        current = self._screenshot()
        if current is None:
            return frame
        if frame is None:
            return current
        try:
            delta = self._frame_delta(current, frame)
        except Exception:  # noqa: BLE001
            delta = 0.0
        if delta <= 6.0:
            return current
        # Gate 23D P0：点弹窗 × 前必须确认前台仍是鸿蒙星空（严禁发送 Back 退出元服务）
        self._require_star_foreground("关闭残留资料弹窗")
        self._click(_px_point((0.857, 0.202)))
        self._wait(0.8)
        closed = self._screenshot()
        return closed if closed is not None else current

    def _sweep_profile_one(self, frame: np.ndarray | None,
                           stats: dict[str, Any]) -> np.ndarray | None:
        """Gate 23D：对当前好友花园帧补全 1 位好友资料（刷新周期内去重跳过），返回最新花园帧。"""
        from ..services import friend_roster, game_profile

        if frame is None or not self.record_friend_profile or not self._ocr_available():
            return frame
        if self._profiles_captured_this_run >= self.roster_enrich_limit:
            return frame
        # Gate 23D P0：打开个人资料（点头像）前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("打开个人资料（连续扫库）")
        name = self._read_garden_friend_name(frame)
        try:
            if name and not friend_roster.profile_capture_due(
                    self.user_id, nickname=name, refresh_days=self.profile_refresh_days):
                stats["skipped"] += 1
                self.say(
                    f"[好友采集] 连续扫库去重：「{name}」仍在资料刷新周期"
                    f"（{self.profile_refresh_days} 天）内，跳过并切下一张卡片。")
                return frame
        except Exception:  # noqa: BLE001 - 去重判定失败按需要补全处理
            pass
        try:
            fields = game_profile.capture_profile_card(
                _FriendProfileAdapter(self), _FriendProfileRunnerShim(self),
                _frame_to_pil(frame), allow_back_fallback=False)
        except Exception as exc:  # noqa: BLE001 - 单次资料卡异常不影响连续扫库
            if self._is_stop_signal(exc):
                raise
            stats["failed"] += 1
            self.say(f"[好友采集] 连续扫库：「{name or '未知好友'}」资料卡采集失败"
                     f"（{type(exc).__name__}: {exc}），切下一张卡片。")
            return self._recover_after_profile_failure(frame)
        # capture_profile_card 内部已确认关闭弹窗并回到同一好友花园；成功/去重分支直接复用
        # 入参花园帧，省去 1 次 3 秒级真机截图；失败分支必须重新取真实画面（见上）。
        after = frame
        if not fields:
            stats["failed"] += 1
            self.say(f"[好友采集] 连续扫库：「{name or '未知好友'}」资料卡未识别，切下一张卡片。")
            return self._recover_after_profile_failure(frame)
        star_id = str(fields.get("star_id") or "").strip()
        if not star_id:
            stats["failed"] += 1
            self.say(f"[好友采集] 连续扫库：「{name or '未知好友'}」资料未解析到星空 ID，切下一张卡片。")
            return after
        try:
            if not friend_roster.profile_capture_due(
                    self.user_id, star_id=star_id, refresh_days=self.profile_refresh_days):
                stats["skipped"] += 1
                shown = fields.get("game_nickname") or name or star_id
                self.say(
                    f"[好友采集] 连续扫库去重：「{shown}」（ID {star_id}）仍在资料刷新周期"
                    f"（{self.profile_refresh_days} 天）内，跳过写入并切下一张卡片。")
                return after
            saved = friend_roster.save_friend_profile(
                self.user_id, fields, share_to_plaza=self.share_friend_to_plaza,
                star_level=None)
        except Exception as exc:  # noqa: BLE001 - 写入失败不中断连续扫库
            stats["failed"] += 1
            self.say(f"[好友采集] 连续扫库写入资料失败（忽略）：{type(exc).__name__}: {exc}")
            return after
        if saved.get("saved"):
            self._last_captured_star_id = str(saved.get("star_id") or "")
            self._profiles_captured_this_run += 1
            stats["profiled"] += 1
            extra = "，已分享到好友广场" if saved.get("shared_to_plaza") else ""
            self.say(f"[好友采集] 已记录好友「{saved.get('nickname') or name or '未知好友'}」"
                     f"资料（ID {saved.get('star_id')}{extra}）。")
        else:
            stats["failed"] += 1
        return after

    def _finish_enrich_sweep(self, frame: np.ndarray | None, stats: dict[str, Any]
                             ) -> tuple[bool, np.ndarray | None]:
        """Gate 23D：扫库循环结束后仅在最后统一点击一次「回家」(0.88W, 0.765H) 并确认自家花园。"""
        if frame is not None and self.is_garden_frame(frame):
            self.say("[好友采集] 连续扫库结束：已在自家花园（异常安全退出，无需点击「回家」）。")
            return True, frame
        if frame is not None and self._is_list_strong(frame):
            self.say("[好友采集] 连续扫库结束时停留在好友列表，先点右上角 × 关闭回自家花园。")
            # Gate 23D P0：点击关闭前必须确认前台仍是鸿蒙星空
            self._require_star_foreground("关闭好友列表")
            self._click(_px_point((LIST_CLOSE_ANCHOR[0], LIST_CLOSE_ANCHOR[1])))
            self._wait(0.8)
            closed = self._screenshot()
            if closed is not None:
                frame = closed
                if self.is_garden_frame(closed):
                    return True, closed
        # Gate 23D P0：统一点击「回家」前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("点击「回家」")
        self._click(_px_point(HOME_BUTTON_ANCHOR))
        stats["home_clicks"] = int(stats.get("home_clicks") or 0) + 1
        self._wait(1.0)
        after = self._screenshot()
        if after is not None and self.is_garden_frame(after):
            self.say("[好友采集] 连续扫库结束：已统一点击一次「回家」回到自家花园。")
            return True, after
        self.say("[好友采集] 连续扫库结束：点击「回家」后未确认到自家花园，转入回家兜底恢复。")
        stats["fallback_recovery"] = True
        ok = self._return_own_garden()
        final = self._screenshot()
        return bool(ok), final if final is not None else after

    def _enrich_roster_via_bottom_bar(self, list_frame: np.ndarray | None,
                                      rows: list[dict[str, Any]], *,
                                      first_row: dict[str, Any] | None = None
                                      ) -> tuple[bool, np.ndarray | None]:
        """Gate 23D：好友资料库深度补全「底部卡片条连续扫库」。

        仅在开始时从好友列表点击第 1 位待补全好友的「拜访」进入好友花园 1 次；随后全程留在
        好友花园内：点左上角头像打开个人资料 → RapidOCR 读取并持久化 → 关闭（× / Back 兜底）
        → 点击底部好友卡片条 X=(0.06/0.275/0.505/0.745/0.95)、Y=0.91 切换下一位；当前屏 5 张
        卡片扫完左滑底条翻页，直至达到 roster_enrich_limit、时间预算用尽或底条滑到底无变化；
        中途误回自家花园/好友列表立即安全退出。循环结束后仅最后统一点击一次「回家」
        (0.88W, 0.765H) 并确认 is_garden_frame。
        """
        started = self.clock()
        limit = self.roster_enrich_limit
        stats: dict[str, Any] = {
            "profiled": 0, "skipped": 0, "failed": 0, "card_clicks": 0, "switches": 0,
            "swipes": 0, "home_clicks": 0, "elapsed": 0.0, "limit": limit,
            "stop_reason": "", "entered": False,
        }
        self._enrich_sweep_stats = stats
        if not self.record_friend_profile or not self._ocr_available():
            stats["stop_reason"] = "disabled"
            stats["elapsed"] = round(max(0.0, self.clock() - started), 1)
            return True, list_frame
        if limit <= 0 or self._profiles_captured_this_run >= limit:
            stats["stop_reason"] = "limit_reached"
            stats["elapsed"] = round(max(0.0, self.clock() - started), 1)
            return True, list_frame
        target = first_row
        if target is None or not target.get("visit_center"):
            target = next((row for row in rows or [] if self._due_enrich_row(row, set())), None)
        if target is None or not target.get("visit_center"):
            stats["stop_reason"] = "no_candidate"
            stats["elapsed"] = round(max(0.0, self.clock() - started), 1)
            return True, list_frame
        target_name = str(target.get("nickname") or "").strip() or "未知好友"
        self.say(
            f"[好友采集] 深度补全连续扫库开始：进入第 1 位待补全好友「{target_name}」花园，"
            f"本次上限 {limit} 人；全程不中途回家重开列表。")
        stats["entered"] = True
        # Gate 23D P0：点击「拜访」进入好友花园前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("点击「拜访」进入好友花园（连续扫库）")
        self._click(tuple(target["visit_center"]))
        self._wait(0.8)
        frame = self._screenshot()
        stop_reason = ""
        try:
            if frame is None:
                stop_reason = "no_frame"
            else:
                # 1) 先补全进入的第 1 位好友
                frame = self._sweep_profile_one(frame, stats)
                pages = 0
                max_pages = max(1, int(self.bottom_bar_max_pages or 8))
                while not stop_reason:
                    if self._stopped():
                        stop_reason = "stopped"
                        break
                    if self._near_deadline():
                        stop_reason = "near_deadline"
                        break
                    if self._profiles_captured_this_run >= limit:
                        stop_reason = "limit_reached"
                        break
                    if frame is None:
                        stop_reason = "no_frame"
                        break
                    if self.is_garden_frame(frame):
                        self.say("[好友采集] 连续扫库中检测到已回到自家花园，立即安全退出循环。")
                        stop_reason = "own_garden"
                        break
                    if self._is_list_strong(frame):
                        self.say("[好友采集] 连续扫库中检测到好友列表页（脱离好友花园），立即安全退出循环。")
                        stop_reason = "list_frame"
                        break
                    if pages >= max_pages:
                        stop_reason = "max_pages"
                        break
                    page_switches = 0
                    for nx in BOTTOM_BAR_CARD_XS:
                        if self._stopped():
                            stop_reason = "stopped"
                            break
                        if self._near_deadline():
                            stop_reason = "near_deadline"
                            break
                        if self._profiles_captured_this_run >= limit:
                            stop_reason = "limit_reached"
                            break
                        # Gate 23D P0：点击底部卡片条前必须确认前台仍是鸿蒙星空
                        self._require_star_foreground("点击底部卡片条")
                        self._click(_px_point((nx, BOTTOM_BAR_CARD_Y)))
                        stats["card_clicks"] += 1
                        self._wait(0.8)
                        nxt = self._screenshot()
                        if nxt is None:
                            continue
                        try:
                            delta = self._frame_delta(nxt, frame)
                        except Exception:  # noqa: BLE001
                            delta = 99.0
                        if delta < 2.5:
                            # 同一好友花园（点到当前选中好友或卡片未切换）→ 不重复补全
                            continue
                        frame = nxt
                        page_switches += 1
                        stats["switches"] += 1
                        self.say(
                            f"[好友采集] 连续扫库：底条卡片 X={nx:.3f} 切换到新好友花园"
                            f"（帧差 {delta:.1f}）。")
                        if self.is_garden_frame(frame):
                            self.say("[好友采集] 连续扫库中检测到已回到自家花园，立即安全退出循环。")
                            stop_reason = "own_garden"
                            break
                        if self._is_list_strong(frame):
                            self.say("[好友采集] 连续扫库中检测到好友列表页（脱离好友花园），立即安全退出循环。")
                            stop_reason = "list_frame"
                            break
                        frame = self._sweep_profile_one(frame, stats)
                    if stop_reason:
                        break
                    if page_switches <= 0:
                        stop_reason = "bottom_bar_stuck"
                        break
                    if pages + 1 >= max_pages:
                        stop_reason = "max_pages"
                        break
                    # 当前屏 5 张卡片扫完 → 左滑底条翻页继续切换（滑动方法内含前台硬闸门）
                    before_swipe = frame
                    if not self._swipe_bottom_bar():
                        stop_reason = "swipe_failed"
                        break
                    stats["swipes"] += 1
                    self._wait(0.7)
                    after_swipe = self._screenshot()
                    if after_swipe is None:
                        pages += 1
                        continue
                    try:
                        bar_left, bar_top, bar_right, bar_bottom = _px_box(BOTTOM_BAR_BOX_NORM)
                        bar_delta = self._frame_delta(
                            after_swipe[bar_top:bar_bottom, bar_left:bar_right],
                            before_swipe[bar_top:bar_bottom, bar_left:bar_right])
                    except Exception:  # noqa: BLE001
                        bar_delta = 99.0
                    if bar_delta < 1.5:
                        self.say("[好友采集] 连续扫库：底条左滑无新卡片变化，结束扫库。")
                        stop_reason = "bottom_bar_end"
                        break
                    frame = after_swipe
                    pages += 1
        except Exception as exc:  # noqa: BLE001 - 扫库异常仍需安全回家收尾
            if self._is_stop_signal(exc):
                raise
            self.say(f"[好友采集] 连续扫库异常（已安全收尾）：{type(exc).__name__}: {exc}")
            stop_reason = "error"
        ok, frame = self._finish_enrich_sweep(frame, stats)
        stats["elapsed"] = round(max(0.0, self.clock() - started), 1)
        stats["stop_reason"] = stop_reason or "completed"
        self.say(
            f"[好友采集] 连续扫库结束：补全 {stats['profiled']} 人、去重跳过 {stats['skipped']} 人、"
            f"未识别 {stats['failed']} 人，点击底条卡片 {stats['card_clicks']} 次、"
            f"左滑翻页 {stats['swipes']} 次，耗时 {stats['elapsed']:.1f} 秒；"
            f"回家点击 {stats['home_clicks']} 次。")
        return ok, frame

    def _list_build_phase(self, list_frame: np.ndarray, mode: str = "full"
                          ) -> tuple[int, np.ndarray]:
        """阶段 A：列表极速全量/增量建库（建库期 0 朵配额消耗）。

        返回 (建库后资料库人数, 最新列表帧)；资料库仍为 0 人时明确记为无效建库完成。
        """
        from ..services import friend_roster

        pages = 0
        current = list_frame
        profiled_names: set[str] = set()
        last_page_due: list[dict[str, Any]] = []
        due_anywhere = False
        enriched = False
        while pages < LIST_MAX_PAGES:
            if self._stopped() or self._near_deadline():
                break
            rows = self._scan_list_rows(current)
            if not rows:
                # Gate 23B：0 行必须打印结构化单行诊断，严禁静默返回 0 人
                self.say(self._list_zero_row_diag(f"建库第 {pages + 1} 页"))
            page_due: list[dict[str, Any]] = []
            for row in rows:
                nick = str(row.get("nickname") or "").strip()
                if not nick:
                    continue
                friend_roster.upsert_list_entry(
                    self.user_id, nick, str(row.get("domain") or ""),
                    bool(row.get("has_scissors", True)))
                # Gate 23D：建库分页只做列表占位入库，不再逐人「拜访→资料→回家→重开列表」；
                # 待补全候选留到分页结束后在好友花园内用底部卡片条连续补全（见下方扫库循环）。
                if (not enriched and nick not in profiled_names
                        and self._due_enrich_row(row, profiled_names)):
                    profiled_names.add(nick)
                    page_due.append(row)
            last_page_due = page_due
            if page_due:
                due_anywhere = True
            pages += 1
            if pages >= LIST_MAX_PAGES or self._stopped() or self._near_deadline():
                break
            if current is None or not self._is_list_strong(current):
                # Gate 23B：资料卡/返回异常导致当前帧不是好友列表 → 先回花园重开列表再翻页
                recovered = self._ensure_list_frame_for_phase_b(current)
                if recovered is None:
                    self.say("[好友采集] 建库翻页前未能恢复好友列表，建库提前结束（已入库数据保留）。")
                    break
                current = recovered
            before = current
            if not self._swipe_list():
                self.say("[好友采集] 列表翻页滑动未发出，建库提前结束（已入库数据保留）。")
                break
            self._wait(0.8)
            nxt = self._screenshot()
            if nxt is None:
                break
            try:
                delta = self._frame_delta(nxt, before)
            except Exception:  # noqa: BLE001
                delta = 99.0
            if delta < 2.0:
                self.say(f"[好友采集] 列表翻页无位移（delta={delta:.1f}，"
                         f"当前帧为列表={self._is_list_strong(before)}），"
                         "建库提前结束（已入库数据保留）。")
                break
            current = nxt
        # Gate 23D：分页建库结束后仍停留在好友列表当前页 → 若本次有待补全好友，则点击当前页
        # 第 1 位待补全好友的「拜访」进入好友花园 1 次，走底部卡片条连续扫库（全程不中途回家），
        # 循环结束后仅最后统一点击一次「回家」返回自家花园。
        if (not enriched and self.record_friend_profile
                and self._profiles_captured_this_run < self.roster_enrich_limit
                and not self._stopped() and not self._near_deadline()):
            if not last_page_due and due_anywhere and pages > 1:
                # 当前页无待补全（其余页仍有）→ 最多回滑 3 页寻找待补全候选
                for _ in range(min(3, pages - 1)):
                    if not self._swipe_list_back():
                        break
                    self._wait(0.6)
                    scan = self._screenshot()
                    if scan is None or not self._is_list_strong(scan):
                        break
                    cand = [row for row in self._scan_list_rows(scan)
                            if self._due_enrich_row(row, set())]
                    if cand:
                        current = scan
                        last_page_due = cand
                        break
            if last_page_due:
                enriched = True
                _ok, after_sweep = self._enrich_roster_via_bottom_bar(
                    current, last_page_due, first_row=last_page_due[0])
                if after_sweep is not None:
                    current = after_sweep
        self._roster_traits = {}
        self._load_roster_traits()
        try:
            total_roster = friend_roster.roster_count(self.user_id)
        except Exception:  # noqa: BLE001
            total_roster = len(self._roster_traits)
        if total_roster <= 0:
            self.say(f"[好友采集] 列表建库未写入任何好友（{mode}，资料库 0 人 / 好友总数 "
                     f"{self.total_friends_observed}），不视为有效建库完成。")
        else:
            self.say(f"[好友采集] 列表建库完成（{mode}）：资料库 {total_roster} 人 / 好友总数 "
                     f"{self.total_friends_observed}，深度补全资料 "
                     f"{self._profiles_captured_this_run} 人，建库阶段消耗 0 朵配额。")
        return total_roster, current

    def _can_start_phase_b(self) -> bool:
        """Gate 23B：建库成功后是否仍具备阶段 B 定向采集条件（时间 / 配额 / 手动目标）。"""
        if self._stopped() or self._near_deadline():
            return False
        if self._remaining_quota() <= 0:
            return False
        if self.mode_type == "manual" and self._manual_remaining_total() <= 0:
            return False
        return True

    def _ensure_list_frame_for_phase_b(self, frame: np.ndarray | None) -> np.ndarray | None:
        """Gate 23B：建库结束后确认好友列表仍在前台；不在则回花园重新点开好友列表。"""
        if frame is not None and self._is_list_strong(frame):
            return frame
        self._return_own_garden()
        shot = self._screenshot()
        if shot is None:
            return None
        locate = self.locate_friend_entry(shot)
        if not locate.get("found"):
            self._wait(2.0)
            shot = self._screenshot()
            if shot is None:
                return None
            locate = self.locate_friend_entry(shot)
        if not locate.get("found"):
            return None
        center = tuple(locate.get("center") or _px_point(FRIEND_ENTRY_ANCHOR))
        if not in_entry_roi(center):
            center = _px_point(FRIEND_ENTRY_ANCHOR)
        # Gate 23D P0：重开好友列表前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("重开好友列表")
        self._click(center)
        self._wait(FRIEND_ENTRY_SETTLE_SECONDS)
        fresh = self._screenshot()
        if fresh is not None and self._is_list_strong(fresh):
            return fresh
        self._wait(0.6)
        fresh = self._screenshot()
        return fresh if fresh is not None and self._is_list_strong(fresh) else None

    def _swipe_bottom_bar(self) -> bool:
        """在好友花园底部横向好友条向左滑动翻页。"""
        # Gate 23D P0：底条左滑前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("底条左滑")
        swiper = getattr(self.engine, "_swipe", None)
        start, end = _px_point(BOTTOM_BAR_SWIPE_START), _px_point(BOTTOM_BAR_SWIPE_END)
        if callable(swiper):
            try:
                swiper(start, end)
                return True
            except Exception:  # noqa: BLE001
                return False
        device = self._runner_device()
        sender = getattr(device, "_input", None)
        if callable(sender):
            try:
                from .page_positions import map_point

                size = self._device_screen_size()
                p1 = map_point(start, FRIEND_SIZE, size)
                p2 = map_point(end, FRIEND_SIZE, size)
                sender("swipe", str(p1[0]), str(p1[1]), str(p2[0]), str(p2[1]),
                       str(int(max(120, int(self.config.get("scroll_speed") or 600)))))
                return True
            except Exception:  # noqa: BLE001
                return False
        return False

    def _can_continue_harvest(self, max_visits: int) -> bool:
        # Gate 23E：满额熔断立即停机（优先于一切继续条件）
        if self._quota_full:
            return False
        if self._stopped() or self._near_deadline():
            return False
        if self._remaining_quota() <= 0:
            return False
        if self.visits >= max_visits:
            return False
        if self.mode_type == "manual" and self._manual_remaining_total() <= 0:
            return False
        return True

    def _bottom_bar_walk(self, max_visits: int) -> None:
        """阶段 B：在好友花园内用底部横向好友卡片条逐张切换（带✂️才采）并向左翻页。"""
        pages = 0
        while self._can_continue_harvest(max_visits) and pages < self.bottom_bar_max_pages:
            for nx in BOTTOM_BAR_CARD_XS:
                if not self._can_continue_harvest(max_visits):
                    break
                slot = _px_point((nx, BOTTOM_BAR_CARD_Y))
                before = self._screenshot()
                # Gate 23D P0：点击底部卡片条前必须确认前台仍是鸿蒙星空
                self._require_star_foreground("点击底部卡片条（阶段 B）")
                self._click(slot)
                self._wait(0.8)
                frame = self._screenshot()
                if frame is None:
                    continue
                if self._is_own_garden(frame):
                    continue
                if before is not None:
                    try:
                        if self._frame_delta(frame, before) < 3.0:
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                friend_name = parse_friend_name(
                    self._ocr(frame, (20, 95, 300, 230), "friend_bar_name")) or parse_friend_name(
                    self._ocr_white_mask(frame, (20, 95, 300, 230), "friend_bar_name_mask")) or ""
                if not friend_name:
                    friend_name = f"好友{self.visits + 1}"
                if not self._analyze_garden(frame, friend_name, None, self.clock(),
                                            return_to_list=False):
                    continue
                if self._visit_harvested > 0:
                    self.harvested += self._visit_harvested
                self.visits += 1
                self._emit_progress()
            if not self._can_continue_harvest(max_visits):
                break
            before = self._screenshot()
            if not self._swipe_bottom_bar():
                break
            self._wait(0.7)
            after = self._screenshot()
            if after is None:
                break
            if before is not None:
                try:
                    if self._frame_delta(after, before) < 2.0:
                        break
                except Exception:  # noqa: BLE001
                    break
            pages += 1

    def _visit_friend(self, list_target: dict[str, Any], *,
                      return_to_list: bool = True) -> bool:
        """进入好友花园分析并采集；返回 False 表示截图失败。"""
        self._last_list_frame = None
        self._visit_harvested = 0
        self._last_captured_star_id = ""
        started = self.clock()
        # Gate 23D P0：点击「拜访」前必须确认前台仍是鸿蒙星空
        self._require_star_foreground("点击「拜访」进入好友花园")
        self._click(list_target["center"])
        self._wait(0.8)
        frame = self._screenshot()
        if frame is None:
            return False
        friend_name = parse_friend_name(self._ocr(frame, (20, 130, 320, 260),
                                                  "friend_header_name")) or parse_friend_name(
            self._ocr_white_mask(frame, (20, 130, 320, 260), "friend_header_name_mask")
        ) or f"好友{self.visits + 1}"
        friends_star = parse_friend_star(self._ocr(frame, (20, 180, 320, 280),
                                                   "friend_header_star"))
        return self._analyze_garden(frame, friend_name, friends_star, started,
                                    return_to_list=return_to_list)

    def _analyze_garden(self, frame: np.ndarray, friend_name: str,
                        friends_star: int | None, started: float, *,
                        return_to_list: bool = True) -> bool:
        # Gate 22A-fix4：入园先读「修剪次数：X/200」基线（采集前后差值校准真实配额）
        quota_before = self._read_prune_quota(frame)
        if quota_before is not None:
            self._persist_game_quota(quota_before, mode="used")
        # Gate 22A-fix4：地块主题判定（标准土色 / 白雪 / 其他）
        garden_theme = classify_garden_theme(frame)
        self._last_garden_theme = garden_theme
        # Gate 22A-v2：按需点击左上角头像记录好友资料卡（刷新周期节流），完成后回到好友花园
        frame = self._maybe_capture_profile(frame, friend_name, friends_star)
        # Gate 23E：流水昵称以资料库为准——花园顶部残字（O/个）与「好友N」严禁入库；
        # 刚才的资料卡顺路采集若命中，roster 已有真实昵称/星空 ID/星球/花朵/能量
        roster_entry: dict[str, Any] = {}
        try:
            from ..services import friend_roster

            roster_entry = friend_roster.get_roster_entry(
                self.user_id, star_id=self._last_captured_star_id or "",
                nickname=friend_name) or {}
        except Exception:  # noqa: BLE001 - 资料库不可用时回退 OCR 名
            roster_entry = {}
        final_name = resolve_visit_name(
            friend_name, str(roster_entry.get("nickname") or ""))
        if not final_name:
            final_name = "未知好友"
        elif final_name != friend_name:
            self.say(f"[好友采集] 拜访名修正：花园顶部 OCR「{friend_name}」"
                     f"→ 资料库「{final_name}」。")
        large = find_instances(frame, self._template("large_scissors"),
                               region=SCISSORS_REGION, threshold=0.84, max_count=8)
        small = find_instances(frame, self._template("small_scissors"),
                               region=SCISSORS_REGION, threshold=0.84, max_count=12)
        raw_hits = sorted(large + small, key=lambda item: (item["center"][1], item["center"][0]))
        targets: list[tuple[int, int]] = []
        seen: list[tuple[int, int]] = []
        hits: list[dict[str, Any]] = []
        for hit in raw_hits:
            cx, cy = hit["center"]
            if any(abs(cx - sx) <= 28 and abs(cy - sy) <= 28 for sx, sy in seen):
                continue
            seen.append((cx, cy))
            targets.append((cx, cy))
            hits.append(hit)
        # Gate 22A-fix4：纯种/混种画像 + 混合园处理策略（仅自动模式启用优先开关时生效）
        purity = evaluate_frame_purity(frame, hits)
        unknown_crop = int(purity.get("crop_variety_count") or 0) == 0
        if unknown_crop:
            purity = {"crop_variety_count": 0, "major_ratio": 0.0, "is_pure_garden": False}
        self._last_purity = purity
        harvest_blocked_reason = ""
        if (self.prefer_pure_easy_theme and targets and self.mode_type == "auto"
                and not purity.get("is_pure_garden")
                and not mixed_garden_harvest_allowed(
                    bool(purity.get("is_pure_garden")),
                    float(purity.get("major_ratio") or 0.0),
                    self.mixed_garden_strategy)):
            harvest_blocked_reason = (
                f"混种园（{purity.get('crop_variety_count')} 种花，主花种占比 "
                f"{round(float(purity.get('major_ratio') or 0.0) * 100)}%），"
                f"按混合园策略「{self.mixed_garden_strategy}」跳过")
        if targets and unknown_crop:
            # Gate 22A-v3 硬底线：无法确认花种时绝不盲剪，直接跳过换下一位
            harvest_blocked_reason = "无法确认目标花种（未识别到明确花种色相），宁缺毋滥跳过不盲剪"
        harvested = 0
        status = "ok" if targets else "empty"
        note = ""
        remaining = self._remaining_quota()
        # 手动模式：仅采清单内未达标花种，点击次数不超过剩余目标朵数
        max_clicks = self._manual_remaining_total() if self.mode_type == "manual" else None
        per_friend_cap = max(0, int(self.max_harvest_per_friend or 0))
        last_probe: np.ndarray | None = frame
        if harvest_blocked_reason:
            targets = []
            status = "skipped"
            note = harvest_blocked_reason
        if targets:
            # Gate 23D P0：剪花点击前必须确认前台仍是鸿蒙星空
            self._require_star_foreground("剪花采集")
        for (cx, cy) in targets:
            if self._stopped() or self._near_deadline() or self._quota_full \
                    or remaining <= 0:
                break
            if max_clicks is not None and harvested >= max_clicks:
                break
            if per_friend_cap and harvested >= per_friend_cap:
                break
            self._click((cx, cy))
            interval = max(0.05, int(self.config.get("click_interval_ms") or 250) / 1000.0)
            self._wait(interval)
            # Gate 22A-fix4：点选带✂️气泡的成熟地块后，底部好友条隐藏并弹出居中大剪刀按钮
            probe = self._screenshot()
            if probe is not None:
                last_probe = probe
            big = self._find_big_scissors_button(probe)
            if big is not None:
                gained, big_last = self._harvest_with_big_scissors(
                    big, remaining, max_clicks, per_friend_cap, harvested)
                harvested += gained
                remaining -= gained
                if big_last is not None:
                    last_probe = big_last
                break
            harvested += 1
            remaining -= 1
        # Gate 22A-fix4：采集后比对前后「修剪次数」差值校准真实朵数（自动锁定已用/剩余口径）
        quota_after = self._read_prune_quota(last_probe) if last_probe is not None else None
        if quota_before is None and quota_after is not None:
            quota_before = quota_after
        delta = self._calibrate_quota_delta(quota_before, quota_after)
        if quota_after is not None:
            # Gate 23E：已用口径立即原子落库；满额时 _quota_full 置位（本轮立即停机）
            self._persist_game_quota(quota_after, mode="used")
        if delta is not None and delta > 0 and status != "skipped":
            if delta != harvested:
                self.say(f"[好友采集] 「{friend_name}」修剪次数差值 {delta} 与点击计数 "
                         f"{harvested} 不一致，以修剪次数差值校准。")
            harvested = delta
        self._visit_harvested = harvested
        # 花种归因：手动按清单未达标项顺序分配；自动按策略优先花种轮流记入；极速满额记 mixed
        if self.mode_type == "manual":
            alloc = allocate_manual_harvest(harvested, self._manual_pending())
            for name, count in alloc.items():
                self.manual_done[name] = int(self.manual_done.get(name, 0)) + int(count)
        elif self.auto_strategy == "fast_cap" or not self.priority_crops:
            alloc = {"mixed": harvested} if harvested > 0 else {}
        else:
            alloc = allocate_auto_harvest(harvested, self.priority_crops)
        for name, count in alloc.items():
            self.crops[name] = int(self.crops.get(name, 0)) + int(count)
        crops_list: list[str] = []
        for name, count in alloc.items():
            crops_list.extend([name] * max(0, int(count)))
        crops_list = crops_list[:400]
        alloc_text = "、".join(f"{name} +{count}" for name, count in alloc.items()
                              if int(count) > 0)
        if harvest_blocked_reason:
            detail = harvest_blocked_reason
        elif targets:
            detail = f"点击剪刀 {harvested} 次（发现 {len(targets)} 处可采）"
            if alloc_text:
                detail += f"，{alloc_text}"
        else:
            detail = "未发现可采剪刀"
        self.say(f"[好友采集] 拜访「{final_name}」：{detail}。")
        recorded = None
        if self.service is not None:
            try:
                recorded = self.service.record_visit(
                    self.user_id, friend_name=final_name, friend_star=friends_star,
                    harvested=harvested, crops=crops_list,
                    duration_sec=round(max(0.0, self.clock() - started), 2),
                    status=status, note=note,
                    # Gate 23E：流水携带资料库真实昵称与完整资料字段
                    nickname=str(roster_entry.get("nickname") or "") or final_name,
                    star_id=str(roster_entry.get("star_id") or "")
                    or str(self._last_captured_star_id or ""),
                    planets=roster_entry.get("planet_count"),
                    total_flowers=roster_entry.get("flower_count"),
                    energy=roster_entry.get("energy_count"),
                    harvested_crop_name=primary_crop_name(alloc))
            except Exception as exc:  # noqa: BLE001
                self.say(f"[好友采集] 写入拜访流水失败（忽略）：{type(exc).__name__}: {exc}")
        # Gate 21M：好友采集入库——识别到花种则原子增加 stock_qty，否则置位库存待校准
        applied = harvested
        if isinstance(recorded, dict) and recorded.get("harvested") is not None:
            try:
                applied = max(0, int(recorded.get("harvested") or 0))
            except (TypeError, ValueError):
                applied = harvested
        if applied > 0:
            known_codes = []
            for name in alloc:
                code = self._crop_code_by_name.get(str(name), "")
                if code and code not in known_codes:
                    known_codes.append(code)
            try:
                from ..services import digital_twin

                if len(known_codes) == 1:
                    outcome = digital_twin.apply_friend_harvest(
                        self.user_id, applied, known_codes[0])
                    if outcome.get("added"):
                        self.say(f"[好友采集] 实时库存已累加 {known_codes[0]} +{applied}。")
                else:
                    outcome = digital_twin.apply_friend_harvest(self.user_id, applied)
                    if outcome.get("stock_dirty"):
                        self.say("[好友采集] 本次仅知朵数未知花种，已标记库存待校准。")
            except Exception as exc:  # noqa: BLE001 - 库存回写失败不影响采集
                self.say(f"[好友采集] 实时库存回写失败（忽略）：{type(exc).__name__}: {exc}")
        # Gate 22A-v2：累加好友拜访统计（仅开启「采集同时记录好友信息」时）
        self._record_roster_visit(final_name, friends_star, harvested)
        # Gate 22A-fix4：回写好友地块主题与纯种画像（Gate 23E：统一用修正后的昵称）
        self._update_roster_traits(final_name, garden_theme, purity)
        if return_to_list:
            # Gate 22A-fix2：返回好友列表优先走界面内按钮（return_home → friends_button），
            # 全部失败才退回系统返回键（keyEvent Back，白名单内），杜绝带弹窗点地块
            after = self._back_to_list_via_ui(frame)
            if after is not None and self._is_list_strong(after):
                self._last_list_frame = after
        return True

    def _return_own_garden(self) -> bool:
        for _ in range(4):
            if self._stopped():
                return False
            frame = self._screenshot()
            if frame is None:
                return False
            if self._is_own_garden(frame):
                return True
            home = self._find(frame, "return_home", RETURN_HOME_REGION) or \
                self._find(frame, "return_home_v2", RETURN_HOME_REGION)
            if home is not None:
                # Gate 23D P0：点「回家」前必须确认前台仍是鸿蒙星空
                self._require_star_foreground("点击「回家」返回自家花园")
                self._click(home["center"])
            elif self._read_prune_quota(frame) is not None:
                # Gate 22A-fix4：好友花园右下角「回家」圆形按钮（x≈0.88W, y≈0.765H）
                self._require_star_foreground("点击「回家」返回自家花园")
                self._click(_px_point(HOME_BUTTON_ANCHOR))
            else:
                # Gate 22A-fix2：无界面内按钮时才用系统返回键（keyEvent Back）
                self._require_star_foreground("发送系统返回键")
                self._back()
            self._wait(0.8)
        frame = self._screenshot()
        return bool(frame is not None and self._is_own_garden(frame))
