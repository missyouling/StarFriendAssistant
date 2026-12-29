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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np
from PIL import Image

FRIEND_SIZE = (630, 1422)
DEFAULT_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "friend"
TEMPLATE_NAMES = (
    "friends_button", "list_title", "list_scissors", "return_home",
    "return_home_v2", "large_scissors", "small_scissors",
    "board_rim_1", "board_rim_2", "board_rim_wide_1", "board_rim_wide_2",
)
ENTRY_REGION = (300, 1000, 630, 1422)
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
        self.device = getattr(harvester.runner, "device", None) or harvester.runner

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

    # ------------------------------------------------------------ 基础接口
    def say(self, text: str) -> None:
        self.logs.append(text)
        self._log(text)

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
            device = getattr(self.runner, "device", None)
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
        if (frame.shape[1], frame.shape[0]) != FRIEND_SIZE:
            frame = cv2.resize(frame, FRIEND_SIZE, interpolation=cv2.INTER_AREA)
        self._last_frame = frame
        return frame

    def _click(self, point: tuple[int, int]) -> None:
        clicker = getattr(self.engine, "_click", None)
        if callable(clicker):
            clicker((int(point[0]), int(point[1])))
            return
        device = getattr(self.runner, "device", None)
        if device is None:
            return
        from .page_positions import map_point

        try:
            virtual = map_point((int(point[0]), int(point[1])), FRIEND_SIZE, (852, 1920))
            device.click(virtual[0], virtual[1])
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
        device = getattr(self.runner, "device", None)
        sender = getattr(device, "_input", None)
        if callable(sender):
            try:
                sender("keyEvent", "Back")
            except Exception as exc:  # noqa: BLE001
                self.say(f"[好友采集] 返回键失败：{type(exc).__name__}: {exc}")

    def _back_to_list_via_ui(self, frame: np.ndarray) -> np.ndarray | None:
        """Gate 22A-fix2：对照 main 用界面内按钮从好友花园返回好友列表。

        优先级：右上/右下 return_home 回自己花园 → friends_button 重开好友列表；
        均失败时才退回系统返回键（keyEvent Back，白名单内）。返回最新帧或 None。
        """
        home = self._find(frame, "return_home", RETURN_HOME_REGION) or \
            self._find(frame, "return_home_v2", RETURN_HOME_REGION)
        if home is not None:
            self._click(home["center"])
            self._wait(1.0)
            garden = self._screenshot()
            if garden is not None:
                entry = self._find(garden, "friends_button", ENTRY_REGION)
                if entry is not None:
                    self._click(entry["center"])
                    self._wait(FRIEND_ENTRY_SETTLE_SECONDS)
                    list_frame = self._screenshot()
                    if list_frame is not None and self._is_list(list_frame):
                        return list_frame
        self._back()
        self._wait(0.8)
        return self._screenshot()

    def _swipe_list(self) -> bool:
        swiper = getattr(self.engine, "_swipe", None)
        if callable(swiper):
            try:
                swiper((315, 1180), (315, 420))
                return True
            except Exception:  # noqa: BLE001
                return False
        device = getattr(self.runner, "device", None)
        sender = getattr(device, "_input", None)
        if callable(sender):
            try:
                sender("swipe", "315,1180,315,420,%d" % int(
                    max(120, int(self.config.get("scroll_speed") or 600))))
                return True
            except Exception:  # noqa: BLE001
                return False
        return False

    def _ocr(self, frame: np.ndarray, box: tuple[int, int, int, int], name: str,
             lang: str = "chi_sim+eng") -> str:
        device = getattr(self.runner, "device", None)
        recognize = getattr(device, "recognize", None)
        if not callable(recognize):
            return ""
        left, top, right, bottom = box
        crop = frame[max(0, top):max(0, bottom), max(0, left):max(0, right)]
        if crop.size == 0:
            return ""
        rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        image = Image.fromarray(rgb)
        try:
            return str(recognize(image, name, lang, "7") or "")
        except TypeError:
            try:
                return str(recognize(image, name, lang, "7", whitelist=None) or "")
            except Exception:  # noqa: BLE001
                return ""
        except Exception:  # noqa: BLE001
            return ""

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
        if self._find(frame, "list_title", LIST_TITLE_REGION):
            return True
        text = self._ocr(frame, LIST_TITLE_REGION, "friend_list_title")
        if any(k in text for k in FRIEND_LIST_OCR_KEYWORDS):
            return True
        # Gate 22A-fix2：列表标题浅底白字，模板/常规 OCR 未命中时用纯白高光掩码兜底
        return bool(self._ocr_white_mask(frame, LIST_TITLE_REGION, "friend_list_title_mask"))

    def _ocr_white_mask(self, frame: np.ndarray, box: tuple[int, int, int, int],
                        name: str) -> str:
        """复用背包白字高光掩码（黑字白底 3×）做 OCR，返回识别文本。"""
        left, top, right, bottom = box
        crop = frame[max(0, top):max(0, bottom), max(0, left):max(0, right)]
        if crop.size == 0:
            return ""
        try:
            from ..services.backpack_inventory import prepare_white_text_mask
            masked = prepare_white_text_mask(
                Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)), scale=3)
        except Exception:  # noqa: BLE001 - 掩码生成失败按未命中处理
            return ""
        device = getattr(self.runner, "device", None)
        recognize = getattr(device, "recognize", None)
        if not callable(recognize):
            return ""
        try:
            return str(recognize(masked, name, "chi_sim+eng", "7") or "")
        except TypeError:
            try:
                return str(recognize(masked, name, "chi_sim+eng", "7", whitelist=None) or "")
            except Exception:  # noqa: BLE001
                return ""
        except Exception:  # noqa: BLE001
            return ""

    def _is_own_garden(self, frame: np.ndarray) -> bool:
        return self._find(frame, "friends_button", ENTRY_REGION) is not None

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
        device = getattr(self.runner, "device", None) or self.runner
        return callable(getattr(device, "recognize", None))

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
        """记录好友资料卡（7 天节流，分享开关同步写入广场）；任何失败不阻塞采花。"""
        if not self.record_friend_profile or not self._ocr_available():
            return frame
        try:
            from ..services import friend_roster, game_profile

            if not friend_roster.profile_capture_due(self.user_id, nickname=friend_name):
                return frame
            fields = game_profile.capture_profile_card(
                _FriendProfileAdapter(self), _FriendProfileRunnerShim(self),
                _frame_to_pil(frame))
            if not fields:
                self.say(f"[好友采集] 「{friend_name}」资料卡未识别，跳过记录（不影响采花）。")
                return self._screenshot() or frame
            star_id = str(fields.get("star_id") or "").strip()
            if star_id and not friend_roster.profile_capture_due(self.user_id, star_id=star_id):
                return self._screenshot() or frame
            saved = friend_roster.save_friend_profile(
                self.user_id, fields, share_to_plaza=self.share_friend_to_plaza,
                star_level=friends_star)
            if saved.get("saved"):
                self._last_captured_star_id = str(saved.get("star_id") or "")
                extra = "，已分享到好友广场" if saved.get("shared_to_plaza") else ""
                self.say(f"[好友采集] 已记录好友「{saved.get('nickname') or friend_name}」"
                         f"资料（ID {saved['star_id']}{extra}）。")
            return self._screenshot() or frame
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
        if remaining <= 0:
            self.say("[好友采集] 今日配额已达上限，跳过本次巡采。")
            return HarvestResult(0, 0, "daily_limit", {}, self.logs)
        if self._near_deadline():
            return HarvestResult(0, 0, "near_wake", {}, self.logs)
        self._prepare_plan()
        if self.mode_type == "manual" and self._manual_remaining_total() <= 0:
            self.say("[好友采集] 手动目标清单已全部达标，跳过本次巡采。")
            return HarvestResult(0, 0, "targets_met", {}, self.logs)
        frame = self._screenshot()
        if frame is None:
            return HarvestResult(0, 0, "no_frame", {}, self.logs)
        entry = self._find(frame, "friends_button", ENTRY_REGION)
        if entry is None:
            # Gate 22A-fix2：等待窗穿插刚唤醒时星空可能仍在加载动画，
            # 先等 2 秒再确认一次自己花园，避免误判 entry_not_found
            self._wait(2.0)
            frame = self._screenshot()
            if frame is not None:
                entry = self._find(frame, "friends_button", ENTRY_REGION)
        if entry is None and frame is not None:
            text = self._ocr(frame, ENTRY_REGION, "friend_entry_text")
            if "好友" not in text:
                self.say("[好友采集] 未在自己花园确认「好友」入口，停止本次巡采（不影响收种）。")
                return HarvestResult(0, 0, "entry_not_found", {}, self.logs)
            entry = {"center": (520, 1280)}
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
            self.say("[好友采集] 打开好友列表失败（标题/列表模板与 OCR 均未命中），安全退出。")
            self._return_own_garden()
            return HarvestResult(0, 0, "list_not_found", {}, self.logs)

        max_visits = max(1, int(self.config.get("max_visits_per_run") or 15))
        scroll_empty_count = 0
        stop_reason = "completed"
        current = list_frame
        while True:
            if self._stopped():
                stop_reason = "stopped"
                break
            if self._remaining_quota() <= 0:
                stop_reason = "daily_limit"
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
            scissors_list = find_instances(
                current, self._template("list_scissors"), region=LIST_SCISSORS_REGION,
                threshold=0.78, max_count=6)
            if not scissors_list:
                if scroll_empty_count >= 2 or not self._swipe_list():
                    stop_reason = "list_end"
                    break
                scroll_empty_count += 1
                self._wait(0.6)
                next_frame = self._screenshot()
                if next_frame is None:
                    stop_reason = "no_frame"
                    break
                current = next_frame
                continue
            scroll_empty_count = 0
            scissors_list = self._order_list_targets(scissors_list, current)
            target = scissors_list[0]
            if not self._visit_friend(target):
                stop_reason = "no_frame"
                break
            visit_harvested = self._visit_harvested
            if visit_harvested > 0:
                self.harvested += visit_harvested
            self.visits += 1
            self._emit_progress()
            if self._stopped():
                stop_reason = "stopped"
                break
            if self._remaining_quota() <= 0:
                stop_reason = "daily_limit"
                break
            if self._near_deadline():
                stop_reason = "near_wake"
                break
            if self._last_list_frame is not None:
                current = self._last_list_frame
            else:
                fresh = self._screenshot()
                if fresh is None:
                    stop_reason = "no_frame"
                    break
                current = fresh
            if not self._is_list(current):
                fresh = self._screenshot()
                if fresh is None:
                    stop_reason = "no_frame"
                    break
                current = fresh

        self._return_own_garden()
        if stop_reason == "completed" and self._remaining_quota() <= 0:
            stop_reason = "daily_limit"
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

    def _visit_friend(self, list_target: dict[str, Any]) -> bool:
        """进入好友花园采集并写入流水；返回 False 表示截图失败。"""
        self._last_list_frame = None
        self._visit_harvested = 0
        self._last_captured_star_id = ""
        started = self.clock()
        self._click(list_target["center"])
        self._wait(0.8)
        frame = self._screenshot()
        if frame is None:
            return False
        friend_name = parse_friend_name(self._ocr(frame, (20, 130, 320, 260),
                                                  "friend_header_name")) or f"好友{self.visits + 1}"
        friends_star = parse_friend_star(self._ocr(frame, (20, 180, 320, 280),
                                                   "friend_header_star"))
        # Gate 22A-v2：按需点击左上角头像记录好友资料卡（7 天节流），完成后回到好友花园
        frame = self._maybe_capture_profile(frame, friend_name, friends_star)
        large = find_instances(frame, self._template("large_scissors"),
                               region=SCISSORS_REGION, threshold=0.84, max_count=8)
        small = find_instances(frame, self._template("small_scissors"),
                               region=SCISSORS_REGION, threshold=0.84, max_count=12)
        targets: list[tuple[int, int]] = []
        seen: list[tuple[int, int]] = []
        for hit in sorted(large + small, key=lambda item: (item["center"][1], item["center"][0])):
            cx, cy = hit["center"]
            if any(abs(cx - sx) <= 28 and abs(cy - sy) <= 28 for sx, sy in seen):
                continue
            seen.append((cx, cy))
            targets.append((cx, cy))
        harvested = 0
        status = "ok" if targets else "empty"
        note = ""
        remaining = self._remaining_quota()
        # 手动模式：仅采清单内未达标花种，点击次数不超过剩余目标朵数
        max_clicks = self._manual_remaining_total() if self.mode_type == "manual" else None
        for (cx, cy) in targets:
            if self._stopped() or self._near_deadline() or remaining <= 0:
                break
            if max_clicks is not None and harvested >= max_clicks:
                break
            self._click((cx, cy))
            harvested += 1
            remaining -= 1
            interval = max(0.05, int(self.config.get("click_interval_ms") or 250) / 1000.0)
            self._wait(interval)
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
        if targets:
            detail = f"点击剪刀 {harvested} 次（发现 {len(targets)} 处可采）"
            if alloc_text:
                detail += f"，{alloc_text}"
        else:
            detail = "未发现可采剪刀"
        self.say(f"[好友采集] 拜访「{friend_name}」：{detail}。")
        recorded = None
        if self.service is not None:
            try:
                recorded = self.service.record_visit(
                    self.user_id, friend_name=friend_name, friend_star=friends_star,
                    harvested=harvested, crops=crops_list,
                    duration_sec=round(max(0.0, self.clock() - started), 2),
                    status=status, note=note)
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
        self._record_roster_visit(friend_name, friends_star, harvested)
        # Gate 22A-fix2：返回好友列表优先走界面内按钮（return_home → friends_button），
        # 全部失败才退回系统返回键（keyEvent Back，白名单内），杜绝带弹窗点地块
        after = self._back_to_list_via_ui(frame)
        if after is not None and self._is_list(after):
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
                self._click(home["center"])
            else:
                # Gate 22A-fix2：无界面内按钮时才用系统返回键（keyEvent Back）
                self._back()
            self._wait(0.8)
        frame = self._screenshot()
        return bool(frame is not None and self._is_own_garden(frame))
