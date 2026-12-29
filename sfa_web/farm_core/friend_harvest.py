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
        backer = getattr(self.engine, "_back", None)
        if callable(backer):
            backer()
            return
        device = getattr(self.runner, "device", None)
        sender = getattr(device, "_input", None)
        if callable(sender):
            try:
                sender("keyEvent", "2")
            except Exception as exc:  # noqa: BLE001
                self.say(f"[好友采集] 返回键失败：{type(exc).__name__}: {exc}")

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
        return "好友" in text

    def _is_own_garden(self, frame: np.ndarray) -> bool:
        return self._find(frame, "friends_button", ENTRY_REGION) is not None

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
        frame = self._screenshot()
        if frame is None:
            return HarvestResult(0, 0, "no_frame", {}, self.logs)
        entry = self._find(frame, "friends_button", ENTRY_REGION)
        if entry is None:
            text = self._ocr(frame, ENTRY_REGION, "friend_entry_text")
            if "好友" not in text:
                self.say("[好友采集] 未在自己花园确认「好友」入口，停止本次巡采（不影响收种）。")
                return HarvestResult(0, 0, "entry_not_found", {}, self.logs)
            entry = {"center": (520, 1280)}
        self._click(entry["center"])
        self._wait(0.8)
        list_frame = self._screenshot()
        if list_frame is None or not self._is_list(list_frame):
            # 保留一次兜底点击重试
            self._click(entry["center"])
            self._wait(0.8)
            list_frame = self._screenshot()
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
        for (cx, cy) in targets:
            if self._stopped() or self._near_deadline() or remaining <= 0:
                break
            self._click((cx, cy))
            harvested += 1
            remaining -= 1
            interval = max(0.05, int(self.config.get("click_interval_ms") or 250) / 1000.0)
            self._wait(interval)
        self._visit_harvested = harvested
        self.crops["mixed"] = self.crops.get("mixed", 0) + harvested
        detail = f"点击剪刀 {harvested} 次（发现 {len(targets)} 处可采）" if targets else "未发现可采剪刀"
        self.say(f"[好友采集] 拜访「{friend_name}」：{detail}。")
        recorded = None
        if self.service is not None:
            try:
                recorded = self.service.record_visit(
                    self.user_id, friend_name=friend_name, friend_star=friends_star,
                    harvested=harvested, crops=["mixed"] if harvested else [],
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
            known_codes = [code for code in self.crops
                           if code and code != "mixed" and str(code).upper().startswith("C")]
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
        # 返回好友列表
        self._back()
        self._wait(0.6)
        after = self._screenshot()
        if after is not None and self._is_list(after):
            self._last_list_frame = after
        else:
            # 若误留在好友花园，尝试点击返回自己花园后再退出到列表
            self._back()
            self._wait(0.5)
            after2 = self._screenshot()
            if after2 is not None:
                self._last_list_frame = after2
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
                self._back()
            self._wait(0.6)
        frame = self._screenshot()
        return bool(frame is not None and self._is_own_garden(frame))
