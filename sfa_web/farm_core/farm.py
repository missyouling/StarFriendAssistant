"""Screenshot-driven garden automation in reference coordinates."""
import hashlib
import json
import re
import statistics
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw
from . import friend_icons as icons_api
from .diagnostics import diagnostic_chinese_font, draw_match_label, prune_diagnostics, save_diagnostic
from .farm_board import (BoardLayout, CalibratedBoard, board_centers_are_safe, board_is_visible,
                        fit_open_board, plot_center_is_safe, seam_evidence, soil_pixels, soil_support,
                        confirmed_layout, front_edges_match, layout_matches_outline, verify_open_layout,
                        matches_outfit, outfit_signature, outfit_view, OUTFIT_PROFILE_LIMIT, same_plot_centers,
                        narrow_layouts_with_manual_outline, manual_board_fit, nearby_board_fits,
                        board_surface_shift, board_step_drift, nearby_plot_centers, fit_repeated_board,
                        fit_front_supported_board, front_supported_layouts, corroborated_front_layout,
                        fits_static_front_rim, clipped_corner_candidates,
                        probe_tile_supported, board_scenery_shift,
                        surface_samples, match_surface_samples,
                        theme_background, theme_plot_support, theme_board_fit,
                        THEME_BG_COLOR_DELTA)
from .garden_capture import CaptureUnavailable
from .page_positions import PreviewPositions, REFERENCE_SIZE, around, locate_template, map_point
from .local_model_install import model_endpoint
from .local_model_diagnostics import ModelTrace
from . import recognition_monitor as monitor
from .seedbar_calibration import propose_garden_board, refine_tray, seed_template_path, suggest_tray, verified_tray, tray_has_icon_row

VIRTUAL = icons_api.FARM_SIZE
STAR_BUNDLE = 'com.atomicservice.6917586830203553346'
BATCH_CLICK_INTERVAL = .6
SEEDBAR_SCROLL_SPEED = 600
FRIEND_REFRESH_SPEED = 500
GARDEN_SWIPE_SPEED_RANGE = (250, 1000)
# 「回到花园」导航的时间预算：5G 隧道单张截图约 7.5 秒，24 秒不够完成
# 「稳定按钮确认 + 点击 + 到达复核」；只放宽时间，不改任何像素容差或阈值。
RETURN_FROM_SPACE_SECONDS = 60
MAX_DEVICE_BATCH = 24  # Maximum number of plots in the calibrated 4×6 garden.
# Gate 18C-Hotfix：局部/异构补种分段上限 —— 每次最多 4 连点，随后复查作物栏是否仍展开，
# 种完最后一块空地后作物栏会收起，绝不继续对下方「我的背包」按钮点击（点穿背包事故）。
SOW_SAFE_CHUNK = 4
CURRENT_PROBE_FRAME_SECONDS = 5.0
BATCH_PROBE_FRAME_SECONDS = 7.0  # Includes transfer and an independent foreground check.
COUNTDOWN_ROI = icons_api.COUNTDOWN_ROI
PLOT_RESPONSE_AREA = (0, 790, 852, 1840)
SEEDBAR_AREA = (0, 1510, 852, 1840)
# Gate 19A-Hotfix：静止检测只比「作物栏图标滚动带」（VIRTUAL 坐标，y 1618~1752），
# 排除上下大片静态背景与两侧留白；并且始终按当前截图相对 VIRTUAL 的比例换算像素框，
# 否则设备原生分辨率（如 1260×2720）下直接裁 VIRTUAL 坐标会裁到花园背景，导致滑 2 次就误判到底。
SEEDBAR_ICON_BAND = (60, 1618, 792, 1752)
SEEDBAR_STATIC_DIFF = 1.2
SEEDBAR_STATIC_STREAK = 2
# Gate 20A：归一化帧缓存容量（最近 4 帧）与前台包名短周期缓存 TTL
BGR_CACHE_CAPACITY = 4
FOREGROUND_CACHE_TTL = 10.0
FOREGROUND_ERROR_TTL = 2.0


class _BgrFrameCache:
    """最近 N 帧归一化 BGR 的小容量 LRU（Gate 20A）。

    键 = 图像对象身份 + 尺寸 + 模式 + RGB 字节摘要：同一张截图在
    garden_page / clear_garden_frame / checked_probe_point / plot_census 中反复取帧时
    不再重复做 PIL LANCZOS 缩放（实测约 45ms/次）。命中返回独立副本，
    调用方原地修改不会污染缓存；摘要只存 4 字节（CRC32），不额外保留整帧像素。
    """

    def __init__(self, capacity=BGR_CACHE_CAPACITY):
        self.capacity = max(1, int(capacity))
        self._entries = []
        self._lock = threading.Lock()

    @staticmethod
    def _digest(image):
        try:
            return zlib.crc32(image.tobytes())
        except Exception:
            return None

    def get(self, image, compute):
        digest = self._digest(image)
        if digest is not None:
            with self._lock:
                for index, (cached, size, mode, cached_digest, frame) in enumerate(self._entries):
                    if (cached is image and size == image.size and mode == image.mode
                            and cached_digest == digest):
                        self._entries.append(self._entries.pop(index))
                        return frame.copy()
        frame = compute(image)
        if digest is not None:
            with self._lock:
                self._entries.append((image, image.size, image.mode, digest, frame))
                if len(self._entries) > self.capacity:
                    del self._entries[:-self.capacity]
        return frame.copy()

    def clear(self):
        with self._lock:
            self._entries.clear()


_BGR_CACHE = _BgrFrameCache()


def _scaled_band(size, area=SEEDBAR_ICON_BAND):
    """把 VIRTUAL 坐标的图标带换算成当前截图（任意设备分辨率）上的像素框。"""
    try:
        width, height = float(size[0]), float(size[1])
    except (TypeError, ValueError, IndexError):
        return None
    if width <= 0 or height <= 0:
        return None
    sx, sy = width / float(VIRTUAL[0]), height / float(VIRTUAL[1])
    left, top, right, bottom = area
    box = (int(round(left * sx)), int(round(top * sy)),
           int(round(right * sx)), int(round(bottom * sy)))
    box = (max(0, box[0]), max(0, box[1]),
           min(int(width), box[2]), min(int(height), box[3]))
    if box[2] - box[0] < 8 or box[3] - box[1] < 8:
        return None
    return box


def seedbar_diff(prev, curr, *, area=SEEDBAR_ICON_BAND):
    """两帧作物栏图标滚动带的灰度平均绝对差（MAD）；无法比较返回 None。"""
    if prev is None or curr is None:
        return None
    try:
        if prev.size != curr.size:
            return None
        box = _scaled_band(prev.size, area)
        if box is None:
            return None
        from PIL import ImageChops, ImageStat
        before = prev.convert('L').crop(box)
        after = curr.convert('L').crop(box)
        return float(ImageStat.Stat(ImageChops.difference(before, after)).mean[0])
    except Exception:  # noqa: BLE001 - 像素比较失败按「未静止」处理，维持原有滑动次数兜底
        return None


def seedbar_static(prev, curr, *, area=SEEDBAR_ICON_BAND, threshold=SEEDBAR_STATIC_DIFF):
    """同一方向滑动前后，图标滚动带像素差异极小 → 已滑到最左/最右尽头。"""
    diff = seedbar_diff(prev, curr, area=area)
    return diff is not None and diff <= float(threshold)

MATCH_LABELS = {
    'ground_edge': '地块边界', 'go_space': '前往星空', 'return_garden': '返回花园',
    'basket': '收获篮子', 'harvest_label': '收获提示',
    'seedbar_top': '作物栏顶部', 'countdown': '倒计时图标',
}
# Gate 12C：批量收获安全点击区域（虚拟坐标 852×1920）—— 仅底部收获篮区域允许批量点击。
# 实测（21:48:47）：识别到「可收获」成熟气泡后按气泡右侧小铲子 (580,998) 连续点击 16 次，
# 会误触小铲子弹出「铲除确认」框。底部收获篮是唯一确认安全的批量收获落点。
HARVEST_SAFE_ZONE = (150, 1560, 700, 1860)
# Gate 20K-Hotfix4：跨主题底部收获篮兜底 —— 原 100×100 整图模板含四角草地背景，雪景/换肤后
# 竹篮置于半透明灰底面板上，整图 color 匹配实测仅 0.772 (<0.80) 被拒；裁掉外圈只保留中心
# 56×56 竹篮本体（去背景/灰框边距）匹配 0.928、灰度 0.941，其它无篮帧 <=0.51，且暖色占比
# >=0.55 二次校验拒绝冷色/背景误命中。仅作原整图模板未命中后的兜底，绿草主链路零改动。
BASKET_THEME_ROI = (180, 1600, 650, 1820)
BASKET_THEME_CORE_INSET = 22
BASKET_THEME_SCORE_MIN = .82
BASKET_THEME_WARM_MIN = .55
# Gate 20K-Hotfix5：作物栏 L1 跨主题核心兜底 —— 原 80×90 整图模板含四角绿色底板/选中框边距，
# 雪景/换肤后半透明底框与背景色变化会让整图匹配远低于 .95 阈值（13:17 真机雪景双方向
# 13~19 步全失配）。裁中心 52×62 花朵本体（去 14px 外圈边距）只匹配不透明花冠，并要求
# 颜色一致（高饱和区色相/饱和度一致占比 >=.82、中位色相差 <=10）+ 非重叠唯一性 margin >=.06，
# 防止把黄色向日葵误匹配成彩色向日葵等外形相近图标；仅在原整图模板未命中后兜底。
SEED_CORE_INSET = 14
SEED_CORE_SCORE_MIN = .88
SEED_CORE_MARGIN_MIN = .06
SEED_CORE_COLOR_MIN = .82
SEED_CORE_HUE_MED_MAX = 10.0
SEED_CORE_SAT_MIN = 80
SEED_CORE_VAL_MIN = 70
# Gate 20K-Hotfix5：L2 语义复核局部裁片缓存（VLM 冷却期间未翻页复核直接复用，不再重复调 VLM）
L2_RECHECK_HALF_W = 40
L2_RECHECK_HALF_H = 45
L2_RECHECK_INSET = 12
L2_RECHECK_SCORE_MIN = .82
L2_RECHECK_COLOR_MIN = .82
L2_RECHECK_HUE_MAX = 12.0
L2_RECHECK_MAX_AGE = 180.0
# Gate 12C：铲除确认弹窗关键词（OCR 命中即视为误触，立刻发系统 Back 取消，绝不点确认）。
UPROOT_CONFIRM_KEYWORDS = ('铲除', '移除作物', '确认铲除', '确定铲除')
PHASE_LABELS = {
    'select_seed': '选种',
    'idle': '待机', 'go_space': '前往星空', 'return_garden': '返回花园',
    'garden_ready': '花园就绪', 'prepare_garden': '定位花园', 'inspect': '检查本批状态',
    'verify_harvest': '收获后抽查', 'verify_sow': '播种后抽查', 'harvest': '收获', 'sow': '播种',
}

DECISION_STAGES = {'page': '页面', 'structure': '结构', 'target': '目标', 'action': '动作'}
DECISION_STATES = {
    'garden': '自家花园', 'space': '星空', 'unknown': '未确认', 'grid': '地块已确认',
    'seedbar': '作物栏已确认', 'growing': '生长中', 'mature': '已成熟',
    'found': '已识别', 'not_found': '未找到', 'not_attempted': '未执行',
    'dispatching': '派发待核对', 'sent': '触摸命令已返回', 'verified': '游戏已回执',
    'blocked': '未派发本批操作', 'overlay_conflict': '作物栏与倒计时识别冲突',
}
DECISION_SOURCES = {
    'navigation': '导航锚点', 'capture_cache': '本帧复用', 'board': '当前网格', 'board_cache': '网格缓存',
    'position_cache': '位置缓存复核', 'fixed_corner': '角点模板', 'long_border': '上边线',
    'paired_borders': '成对边框', 'anchor_fallback': '局部锚点', 'overlay_response': '面板回执',
    'device_seed': '本机作物图标', 'built_in_seed': '预选作物图标',
    'timer_recheck': '排除作物栏缓存后复核倒计时',
    'model_confirmation': '模型候选经新帧复核',
    'maturity_bubble': '成熟气泡回执',
}

def decision_line(item):
    label = DECISION_STAGES[item['stage']]
    state = DECISION_STATES.get(item['status'], item['status'])
    source = DECISION_SOURCES.get(item.get('source'), item.get('source')) or ''
    score = item.get('score')
    detail = f'（{source}{f" {score:.3f}" if score is not None else ""}）' if source else ''
    count = item.get('count')
    return f'{label}：{state}{detail}' + (f' {count} 次' if count is not None else '')

class FarmStopped(Exception):
    pass

class FarmForegroundUnavailable(FarmStopped):
    """The current foreground could not be verified before garden actions."""


class FarmDeviceLocked(FarmStopped):
    """Launching the garden requires the user to unlock the phone."""

    def __init__(self, code=None):
        detail = f'（{code}）' if code is not None else ''
        super().__init__(f'手机处于锁屏状态{detail}。请手动解锁手机。')


class SeedBarUnavailable(FarmStopped):
    """The seed bar could not be confirmed before sowing."""


class FarmNeedsReview(FarmStopped):
    """Stop the current cycle until a fresh check can confirm the game state."""
    pass

class PanelRecognitionConflict(FarmNeedsReview):
    """Ambiguous timer/tray: retry in place, not by relaunching the game."""

    def __init__(self, detail):
        super().__init__(f'作物栏与倒计时识别冲突：{detail}。未按该画面执行收种。'
                         '请关闭遮挡后重测，必要时在「识别与定位管理」清除当前设备作物栏缓存。')


class PlotResponseUnconfirmed(FarmNeedsReview):
    """The selected plot did not give a clear response on repeated captures."""

class FarmBatchConflict(FarmNeedsReview):
    """The verified plot state conflicts with the batch or with another sample."""

    def __init__(self, detail):
        super().__init__(f'{detail.rstrip("。")}。已保留待确认记录，不重发旧批次。')


# Gate 20K：导航控件 OCR/VLM 自愈定位复用窗口（秒）
NAV_HEAL_REUSE_SECONDS = 300.0


class GardenPositionUnavailable(FarmStopped):
    """The plot grid cannot be located reliably in the current screenshot."""
    pass


class GardenCalibrationRequired(GardenPositionUnavailable):
    """The garden is visible, but this outfit has no confirmed grid."""


class ProbeLandingUnconfirmed(GardenCalibrationRequired):
    """The checked point was rejected before any touch was sent."""

    def __init__(self, witnesses):
        super().__init__('两次新截图未能用静态边缘和露土确认本次抽查落点，未点击，不重放批量操作。')
        self.witnesses = tuple(witnesses)


class GardenReturnRequired(GardenPositionUnavailable):
    """Bounded navigation did not confirm arrival; manual return is required."""


class GardenViewportUnsafe(GardenPositionUnavailable):
    """A located grid has at least one actual tap center outside this screen."""


class PostBatchGardenUnavailable(GardenPositionUnavailable):
    """A dispatched batch is pending and the garden cannot be confirmed."""

    def __init__(self, batch, reason):
        self.batch = batch
        super().__init__(f'{batch}批量点击已发送，连续复查仍无法定位花园：{reason} '
                         '已保留待确认记录，恢复后先抽查，不重放批量点击。')


def next_check_seconds(data, crop, minutes, planted, now=None):
    """Use a verified planting time when available; otherwise check periodically."""
    total = float(minutes) * 60
    if planted:
        return total + 2
    now = time.time() if now is None else now
    maturity = confirmed_planting_maturity(data, crop, minutes, now)
    if maturity is not None:
        return maturity - now
    return min(300, max(30, total / 10))


def confirmed_planting_maturity(data, crop, minutes, now):
    try:
        state = json.loads((Path(data) / 'farm_state.json').read_text(encoding='utf-8'))
        started = float(state['last_attempt_at'])
        if (state.get('confirmed') is True and state.get('crop') == crop and
            float(state.get('maturity_minutes')) == float(minutes) and started <= now):
            maturity = started + float(minutes) * 60
            if maturity > now:
                return maturity + 2
    except (OSError, ValueError, TypeError, KeyError):
        pass

def parse_crop_countdown(text, crop, minutes, allow_growth_label=False):
    """Read one unambiguous HH:MM:SS from the selected crop popup."""
    normalized = re.sub(r'\s+', '', text or '')
    matches = re.findall(r'(?<!\d)(\d{1,2}):(\d{2}):(\d{2})(?!\d)', normalized)
    if len(matches) != 1:
        return None
    hours, mins, secs = map(int, matches[0])
    remaining = hours * 3600 + mins * 60 + secs
    if mins >= 60 or secs >= 60:
        return None
    return remaining

def runner_next_check_seconds(runner, planted):
    retry = getattr(runner, 'batch_retry_seconds', None)
    if type(retry) is int and retry > 0:
        return retry
    observed = getattr(runner, 'observed_maturity_at', None)
    now = time.time()
    if observed is not None:
        # 2 秒占位值不能当成成熟时间：播种批次下应按作物周期推算，
        # 否则 runner 的「熄屏等待」（delay >= 30）永远进不去。
        placeholder = getattr(runner, 'maturity_placeholder', False)
        if placeholder and planted:
            return max(30, next_check_seconds(
                runner.data, runner.crop_name, runner.minutes, planted))
        return max(2, observed - now)
    return next_check_seconds(runner.data, runner.crop_name, runner.minutes, planted)

def harvest_click_count(census, total):
    """Gate 17D：本轮需收获的点击次数。

    画面明确区分出「已解锁但为空地」的格数（且未确认格占比不高）时，只按有作物的格数收获，
    避免对空土重复点击收获篮；其余情况保持原有 total 行为不变（安全回退）。
    """
    try:
        total = int(total or 0)
        if total <= 0 or not isinstance(census, dict):
            return max(0, total)
        empty = int(census.get("empty") or 0)
        unknown = int(census.get("unknown") or 0)
        if 0 < empty < total and unknown <= total // 4:
            return total - empty
    except (TypeError, ValueError):
        pass
    return max(0, int(total or 0))


def sow_click_count(census, total):
    """Gate 17D：本轮播种的点击次数。

    · 全部为空 / 无法判定 → 全部已解锁地块数（如 20 块全部补种，不再停留在 16）；
    · 画面明确为「部分有作物 + 部分空地」且未确认格占比不高 → 只补种空地数；
    · 其它情况回退 total，保持原行为不变。
    """
    try:
        total = int(total or 0)
        if total <= 0 or not isinstance(census, dict):
            return max(0, total)
        empty = int(census.get("empty") or 0)
        growing = int(census.get("growing") or 0)
        unknown = int(census.get("unknown") or 0)
        if 0 < empty < total and growing > 0 and unknown <= total // 4:
            return empty
    except (TypeError, ValueError):
        pass
    return max(0, int(total or 0))


# Gate 17D-Hotfix：幼苗前景判定 —— 刚播下的小苗只占地块中心很小面积，裸土比例高，
# 绝对土壤占比阈值会把整片幼苗地误判为空地。这里在中心区域检测高饱和/高亮度的
# 非泥土色作物像素（橙黄/绿/紫/白），与 classify_plots 配合修正统计与选点。
PLOT_FOREGROUND_PLANT_SCORE = 0.02
# Gate 18B：采样窗口收紧到地块中心（x±15、y-26..y+8）并内缩 3 像素，
# 并把「橙色花苗」判据拆成「泥土基底色排除 + 相对离群度」两层，避免纯棕土被误判为前景。
PLOT_FOREGROUND_ROI_HALF_W = 15
PLOT_FOREGROUND_ROI_TOP = 26
PLOT_FOREGROUND_ROI_BOTTOM = 8
PLOT_FOREGROUND_ROI_INSET = 3
PLOT_FOREGROUND_RING_HALF_W = 40
PLOT_FOREGROUND_RING_TOP = 40
PLOT_FOREGROUND_RING_BOTTOM = 18
PLOT_FOREGROUND_SOIL_HUE = (5, 40)
PLOT_FOREGROUND_SOIL_MIN_SAT = 60
PLOT_FOREGROUND_SOIL_MIN_PIXELS = 60
PLOT_FOREGROUND_ORANGE_MULTIPLIER = 2.5
PLOT_FOREGROUND_ORANGE_FLOOR = 0.005
PLOT_FOREGROUND_ORANGE_MEDIAN_SATURATION = 0.10
# Gate 18B：橙色花苗还必须是「高饱和 + 高亮」——高光/反光会把土色洗白（饱和度掉下来），
# 因此用饱和度的绝对下限 + 相对泥土基底的倍率，把泥土高光从橙色前景中剔除。
PLOT_FOREGROUND_ORANGE_MIN_SAT = 170
PLOT_FOREGROUND_ORANGE_MIN_VALUE = 200
PLOT_FOREGROUND_ORANGE_SAT_GAIN = 1.15
PLOT_FOREGROUND_ORANGE_VAL_GAIN = 1.25


def _plot_window(frame, x, y, *, half_w, top, bottom):
    y0, y1 = max(0, y - top), max(0, y + bottom)
    x0, x1 = max(0, x - half_w), max(0, x + half_w)
    return frame[y0:y1, x0:x1], (y0, y1, x0, x1)


def _plot_soil_envelope(frame, x, y):
    """Gate 18B：用「地块外圈（避开中心采样区）」的土壤像素估计本格泥土基底色。

    返回 (v95, s95) —— 泥土本身能达到的最亮 / 最饱和水平；纯棕土的高光、反光与格线
    阴影都落在这个包络内，从而不会被当成橙色花苗。
    """
    outer, (oy0, oy1, ox0, ox1) = _plot_window(
        frame, x, y, half_w=PLOT_FOREGROUND_RING_HALF_W,
        top=PLOT_FOREGROUND_RING_TOP, bottom=PLOT_FOREGROUND_RING_BOTTOM)
    if outer.size == 0 or outer.shape[2] < 3:
        return None
    try:
        hsv = cv2.cvtColor(outer, cv2.COLOR_BGR2HSV)
    except cv2.error:
        return None
    hue, saturation, value = cv2.split(hsv)
    mask = ((hue >= PLOT_FOREGROUND_SOIL_HUE[0]) & (hue <= PLOT_FOREGROUND_SOIL_HUE[1])
            & (saturation > PLOT_FOREGROUND_SOIL_MIN_SAT))
    # 排除中心采样区（可能含幼苗/花瓣），只用外圈土壤估计基底
    cy0, cy1 = max(0, y - PLOT_FOREGROUND_ROI_TOP - oy0), max(0, y + PLOT_FOREGROUND_ROI_BOTTOM - oy0)
    cx0, cx1 = max(0, x - PLOT_FOREGROUND_ROI_HALF_W - ox0), max(0, x + PLOT_FOREGROUND_ROI_HALF_W - ox0)
    if cy1 > cy0 and cx1 > cx0:
        mask[cy0:cy1, cx0:cx1] = False
    if int(np.count_nonzero(mask)) < PLOT_FOREGROUND_SOIL_MIN_PIXELS:
        return None
    return float(np.percentile(value[mask], 95)), float(np.percentile(saturation[mask], 95))


# Gate 18C-Hotfix：成熟花冠 / 深红幼苗的绝对视觉判据（严禁仅依赖全盘离群或中位数）。
# 现场实锤：16~18 株成熟「黄色时光珀」= 高亮度 + 高饱和度 + 强花冠纹理，被旧「泥土基底
# 包络增益」抬高阈值后整批判成空地；16/20 同为成熟花冠时多数派还会被当成「空地基准」。
# 因此统一改为绝对判据：高亮高饱和花冠（S≥185 且 V≥195）、深红幼苗（色相 0~9/168~179
# 且 S≥90 且 V≥45）、以及强边缘纹理，一律视为「有作物」。
PLOT_CROWN_MIN_SAT = 185
PLOT_CROWN_MIN_VALUE = 195
PLOT_RED_MIN_SAT = 90
PLOT_RED_MIN_VALUE = 45
PLOT_STRONG_EDGE_DENSITY = 0.22
PLOT_SOIL_HUE = (5, 32)
PLOT_SOIL_MIN_SAT = 60
PLOT_CANOPY_TOP = 34
PLOT_CANOPY_BOTTOM = 12
PLOT_CANOPY_HALF_W = 22
PLOT_CANOPY_INSET = 2
# Gate 20B-Hotfix：高亮低饱和白花冠（白色初心蕊等白/浅色成熟大花）——
# 花冠 ROI 内 V≥195 & S≤80 的明亮白色像素记为 white_crown；其占比与冠幅/边缘共同判成熟，
# 避免白色高亮花因饱和度低被漏判为普通未熟（白花苞冠幅虽大但边缘纹理弱，不误判）。
PLOT_WHITE_CROWN_MIN_VALUE = 195
PLOT_WHITE_CROWN_MAX_SAT = 80
# Gate 20K-Hotfix2：真实雪景满花图实测粉花花冠（色相 150~179 / 饱和 >=50 / 明度 >=180）位于
# 格心上方约 55~67px；标准 34px 冠幅窗口会漏判，补一个上移冠幅窗口独立估算粉色花冠占比。
PLOT_PINK_CROWN_HUE = (150, 179)
PLOT_PINK_CROWN_MIN_SAT = 50
PLOT_PINK_CROWN_MIN_VALUE = 180
PLOT_CROWN_UPPER_OFFSET = 55


def plot_visual_feature(frame, point, *, background=None):
    """Gate 18C-Hotfix：单格绝对视觉特征（0 额外截图，供 plot_census / plot_ledger 分群共用）。

    返回 plant_fraction / flower_fraction / bright_fraction / red_fraction /
    soil_fraction / edge_density 以及各色系占比；所有判据都是绝对色彩/纹理阈值，
    不做全盘中位数或离群比较（防止多数派成熟花被当成空地基准）。
    Gate 20B-Hotfix 追加白花/浅色成熟花冠与颜色分群特征：white_crown_ratio、
    bright_crown_ratio、crown_area_ratio、mean_hue、mean_sat。
    Gate 20K：可选 `background`（当前主题棋盘外背景 BGR 主色）。传入时把「与背景同色且
    平滑」的像素从作物/白花/亮花冠掩膜中剔除，并输出 `background_ratio`，避免雪景白底、
    粉樱底被误判成白色成熟花冠或普通作物。
    """
    blank = {"plant_fraction": 0.0, "flower_fraction": 0.0, "bright_fraction": 0.0,
             "red_fraction": 0.0, "soil_fraction": 0.0, "edge_density": 0.0,
             "green": 0.0, "purple": 0.0, "white": 0.0, "orange": 0.0,
             "white_crown_ratio": 0.0, "bright_crown_ratio": 0.0,
             "crown_area_ratio": 0.0, "mean_hue": 0.0, "mean_sat": 0.0,
             "background_ratio": 0.0, "pink_crown_ratio": 0.0}
    try:
        x, y = int(point[0]), int(point[1])
    except (TypeError, ValueError, IndexError):
        return blank
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] < 3:
        return blank
    roi, _ = _plot_window(frame, x, y, half_w=PLOT_CANOPY_HALF_W,
                          top=PLOT_CANOPY_TOP, bottom=PLOT_CANOPY_BOTTOM)
    inset = PLOT_CANOPY_INSET
    if roi.shape[0] > 2 * inset and roi.shape[1] > 2 * inset:
        roi = roi[inset:-inset, inset:-inset]
    if roi.size == 0 or roi.shape[2] < 3:
        return blank
    try:
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        hue, saturation, value = cv2.split(hsv)
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 60, 160)
    except cv2.error:
        return blank
    green = (hue >= 35) & (hue <= 95) & (saturation > 55) & (value > 45)
    purple = (hue >= 100) & (hue <= 170) & (saturation > 45) & (value > 55)
    white = (saturation < 70) & (value > 215)
    # 深红幼苗：色相贴近 0/179 的红紫段（与泥土 5~32 明显分离）
    red = ((hue <= 9) | (hue >= 168)) & (saturation >= PLOT_RED_MIN_SAT) & (value >= PLOT_RED_MIN_VALUE)
    # 高亮高饱和花冠（金黄/亮橙/粉/蓝/白）：泥土高光被洗白后饱和度掉到 185 以下，不命中
    bright = (saturation >= PLOT_CROWN_MIN_SAT) & (value >= PLOT_CROWN_MIN_VALUE)
    # 高亮低饱和白花冠（白色/浅色成熟大花）
    white_crown = ((value >= PLOT_WHITE_CROWN_MIN_VALUE)
                   & (saturation <= PLOT_WHITE_CROWN_MAX_SAT))
    # Gate 20K：主题背景剔除 —— 与棋盘外背景主色接近且纹理平滑的像素不是作物/花冠
    background_ratio = 0.0
    if background is not None:
        try:
            bg = np.asarray(background, dtype=np.float32).reshape(1, 1, 3)
            roi_f = roi.astype(np.float32)
            bg_distance = np.linalg.norm(roi_f - bg, axis=2)
            bg_like = bg_distance <= THEME_BG_COLOR_DELTA
            background_ratio = float(np.count_nonzero(bg_like)) / float(roi.shape[0] * roi.shape[1])
            gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
            gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
            smooth = cv2.magnitude(gx, gy) < 42.0
            neutral = bg_like & smooth
            if np.any(neutral):
                green = green & ~neutral
                purple = purple & ~neutral
                white = white & ~neutral
                red = red & ~neutral
                bright = bright & ~neutral
                white_crown = white_crown & ~neutral
        except (ValueError, TypeError, cv2.error):
            background_ratio = 0.0
    crown = bright | white_crown
    crop = green | purple | white | red | bright | white_crown
    soil = ((hue >= PLOT_SOIL_HUE[0]) & (hue <= PLOT_SOIL_HUE[1])
            & (saturation >= PLOT_SOIL_MIN_SAT) & (saturation <= 190)
            & (value >= 40) & (value <= 200) & ~crop)
    total = float(roi.shape[0] * roi.shape[1]) or 1.0
    plant = float(np.count_nonzero(crop)) / total
    if np.count_nonzero(crop):
        mean_hue = float(hue[crop].mean())
        mean_sat = float(saturation[crop].mean())
    else:
        mean_hue, mean_sat = 0.0, 0.0
    # Gate 20K-Hotfix2：上移冠幅窗口识别高株粉色花冠（真雪景满花图实测，格心上方约 55px）
    pink_crown_ratio = 0.0
    try:
        upper, _ = _plot_window(frame, x, y - PLOT_CROWN_UPPER_OFFSET, half_w=PLOT_CANOPY_HALF_W,
                                top=PLOT_CANOPY_TOP, bottom=PLOT_CANOPY_BOTTOM)
        if upper.shape[0] > 2 * inset and upper.shape[1] > 2 * inset:
            upper = upper[inset:-inset, inset:-inset]
        if upper.size and upper.shape[2] >= 3:
            hsv_u = cv2.cvtColor(upper, cv2.COLOR_BGR2HSV)
            hu, su, vu = cv2.split(hsv_u)
            pink = ((hu >= PLOT_PINK_CROWN_HUE[0]) & (hu <= PLOT_PINK_CROWN_HUE[1])
                    & (su >= PLOT_PINK_CROWN_MIN_SAT) & (vu >= PLOT_PINK_CROWN_MIN_VALUE))
            if background is not None:
                try:
                    bg_u = np.asarray(background, dtype=np.float32).reshape(1, 1, 3)
                    bg_dist_u = np.linalg.norm(upper.astype(np.float32) - bg_u, axis=2)
                    gray_u = cv2.cvtColor(upper, cv2.COLOR_BGR2GRAY)
                    gu = cv2.magnitude(cv2.Sobel(gray_u, cv2.CV_32F, 1, 0, ksize=3),
                                       cv2.Sobel(gray_u, cv2.CV_32F, 0, 1, ksize=3))
                    neutral_u = (bg_dist_u <= THEME_BG_COLOR_DELTA) & (gu < 42.0)
                    pink = pink & ~neutral_u
                except (ValueError, TypeError, cv2.error):
                    pass
            pink_crown_ratio = float(np.count_nonzero(pink)) / float(
                upper.shape[0] * upper.shape[1])
    except (cv2.error, ValueError, TypeError):
        pink_crown_ratio = 0.0
    return {
        "pink_crown_ratio": pink_crown_ratio,
        "plant_fraction": plant,
        "flower_fraction": float(np.count_nonzero(bright)) / total,
        "bright_fraction": float(np.count_nonzero(bright)) / total,
        "red_fraction": float(np.count_nonzero(red)) / total,
        "soil_fraction": float(np.count_nonzero(soil)) / total,
        "edge_density": float(np.count_nonzero(edges)) / total,
        "green": float(np.count_nonzero(green)) / total,
        "purple": float(np.count_nonzero(purple)) / total,
        "white": float(np.count_nonzero(white)) / total,
        "orange": float(np.count_nonzero(bright)) / total,
        "white_crown_ratio": float(np.count_nonzero(white_crown)) / total,
        "bright_crown_ratio": float(np.count_nonzero(bright)) / total,
        "crown_area_ratio": float(np.count_nonzero(crown)) / total,
        "mean_hue": mean_hue,
        "mean_sat": mean_sat,
        "background_ratio": background_ratio,
    }


def plot_foreground_metrics(frame, point):
    """返回地块中心区前景像素占比（0~1）；改为 Gate 18C-Hotfix 的绝对视觉判据。"""
    feature = plot_visual_feature(frame, point)
    return {"green": feature["green"], "purple": feature["purple"],
            "white": feature["white"], "orange": feature["orange"],
            "red": feature["red_fraction"], "plant": feature["plant_fraction"],
            "edge_density": feature["edge_density"]}


def _structural_plant_score(metrics):
    return float(metrics["green"] + metrics["purple"] + metrics["white"]
                 + metrics.get("red", 0.0))


def plot_foreground_score(frame, point):
    """单点前景分（Gate 18C-Hotfix 绝对判据）：结构色系 / 高亮花冠 / 深红幼苗 / 强纹理。"""
    feature = plot_visual_feature(frame, point)
    structural = _structural_plant_score(feature)
    if structural >= PLOT_FOREGROUND_PLANT_SCORE:
        return structural
    if feature["plant_fraction"] >= PLOT_FOREGROUND_PLANT_SCORE:
        return max(feature["plant_fraction"], feature["flower_fraction"])
    if feature["edge_density"] >= PLOT_STRONG_EDGE_DENSITY:
        return feature["edge_density"]
    return 0.0


def plot_foreground_scores(frame, points):
    """Gate 18C-Hotfix：批量前景分 = 纯绝对视觉判据（不再用全盘中位数/离群度）。

    旧实现把「多数地块都有成熟金花」当成高基线甚至把多数派当空地基准，导致 16/20 块
    成熟「黄色时光珀」整批判为空地 → 连点 19 次点穿到「我的背包」。现在每格独立按
    绝对特征（高亮高饱和花冠 / 深红幼苗 / 结构色系 / 强边缘纹理）判定，互不影响。
    """
    scores: list[float] = []
    for point in points:
        feature = plot_visual_feature(frame, point)
        structural = _structural_plant_score(feature)
        if structural >= PLOT_FOREGROUND_PLANT_SCORE:
            scores.append(structural)
        elif (feature["flower_fraction"] >= PLOT_FOREGROUND_PLANT_SCORE
              or feature["plant_fraction"] >= PLOT_FOREGROUND_PLANT_SCORE
              or feature["edge_density"] >= PLOT_STRONG_EDGE_DENSITY):
            scores.append(max(feature["plant_fraction"], feature["flower_fraction"],
                              feature["red_fraction"]))
        else:
            scores.append(0.0)
    return scores


def run_scheduled_cycle(runner):
    """Retry uncertain maturity in-process instead of arming a 2-second OS task."""
    for attempt in range(3):
        harvested, planted = runner.run_cycle()
        if not getattr(runner, 'retry_soon', False):
            return harvested, planted
        if attempt < 2:
            runner.log('成熟状态仍不明确，2 秒后重新检查。')
            runner.wait(2)
    raise FarmStopped('成熟状态多次复查仍不明确，定时任务已暂停，请检查手机。')

def _seed_color_consistency(template_patch, candidate_patch):
    """Gate 20K-Hotfix5：严格颜色一致 —— 在模板高饱和花冠像素上核对候选的色相/饱和度/明度。

    返回 (一致像素占比, 中位色相环差)。彩色向日葵与黄色向日葵外形几乎一致但花瓣多色，
    色相一致占比只有 ~0.66，会被 >=0.82 门槛拦截；同色花冠亮暗/选中高亮基本线性，
    色相与饱和度仍一致。
    """
    try:
        hsv_t = cv2.cvtColor(template_patch, cv2.COLOR_BGR2HSV).astype(np.int16)
        hsv_p = cv2.cvtColor(candidate_patch, cv2.COLOR_BGR2HSV).astype(np.int16)
    except cv2.error:
        return 0.0, 180.0
    if hsv_t.shape != hsv_p.shape:
        return 0.0, 180.0
    mask = (hsv_t[..., 1] >= SEED_CORE_SAT_MIN) & (hsv_t[..., 2] >= SEED_CORE_VAL_MIN)
    total = int(mask.sum())
    if total < 30:
        return 1.0, 0.0
    hue_diff = np.abs(hsv_t[..., 0] - hsv_p[..., 0])
    hue_diff = np.minimum(hue_diff, 180 - hue_diff)
    sat_diff = np.abs(hsv_t[..., 1] - hsv_p[..., 1])
    val_diff = np.abs(hsv_t[..., 2] - hsv_p[..., 2])
    agree = mask & (hue_diff <= 12) & (sat_diff <= 75) & (val_diff <= 90)
    return float(agree.sum() / total), float(np.median(hue_diff[mask]))


class FarmVision:
    def __init__(self, assets, positions=None):
        self.icons = None
        self.icon_evidence = {}
        self.positions = positions
        self.outfit_positions_provider = None
        self.seedbar_positions = None
        self.assets = Path(assets)
        self.basket = self.load('basket.png')
        self.seedbar_top = self.load('seedbar_top.png')
        self.white_sprout = self.load('white_sprout.png')
        self.white_bud = self.load('white_bud.png')
        self.white_mature = self.load('white_mature.png')
        self.harvest_label = self.load('harvest_label.png')
        self.countdown_clock = self.load('countdown_clock.png')
        self.ground_edge = self.load('ground_edge.png')
        with Image.open(self.assets / 'ground_edge_mask.png') as mask:
            visible = np.asarray(mask.convert('L')) > 0
        # Keep the narrow strip following the rim. The far lawn and the
        # inner tile change when the last row is unlocked or decorated.
        rim_start = visible.argmax(axis=0)
        row_from_rim = np.arange(visible.shape[0])[:, None] - rim_start
        self.ground_edge_mask = (visible & (7 <= row_from_rim) & (row_from_rim <= 34)).astype(np.uint8)
        self.go_space = self.load('go_space.png')
        self.return_garden = self.load('return_garden.png')
        self.grid = None
        self.calibrated_board = None
        self.last_adaptive_image = None
        self.verified_garden_frame = None
        self.rimless_reference = None
        self.repeated_board_reference = None

    def use_preview_positions(self, device):
        # Re-test using the same confirmed calibrations that automation sees,
        # but do not promote a probe into a new calibration or pose.
        positions = getattr(device, 'page_positions', None)
        if callable(positions):
            self.positions = PreviewPositions(positions('farm'))
            self.seedbar_positions = PreviewPositions(positions('farm_seedbar'))
        outfits = getattr(device, 'farm_outfit_positions', None)
        if callable(outfits):
            self.outfit_positions_provider = lambda: PreviewPositions(outfits())

    def resolved_icon(self, frame, name, score, box, accepted):
        threshold = icons_api.THRESHOLDS[name]
        detail = dict(name=name, source='内置', score=float(score), box=box,
                      roi=icons_api.REGIONS[name], threshold=threshold, accepted=bool(accepted))
        if name in ('go_space', 'return_garden'):
            detail['roi'] = (0, 0, *VIRTUAL)
        self.icon_evidence[name] = detail
        if self.icons is not None:
            try:
                attempts = []
                versions = self.icons.versions(name)
                hit = icons_api.version_hit(frame, name, versions, attempts)
                if hit:
                    icons_api.check_scene(frame, name, hit[1])
                    icons_api.compatible(hit, (score, box) if accepted else None)
                    chosen = next(d for d in attempts if d['accepted'] and d['box'] == hit[1] and d['score'] == hit[0])
                    detail.update(chosen)
                    # A higher score at the same location can be required for
                    # an existing receipt. Never relax a business threshold.
                    if accepted and score > hit[0]:
                        detail.update(score=float(score), box=box, source='内置（与自定义一致）')
                elif attempts and not accepted:
                    # A failed custom score (e.g. .84/.88) is not a valid
                    # positive for the native .80 clock or basket threshold.
                    detail['custom_miss'] = max((d['score'] or 0.) for d in attempts)
            except (icons_api.IconError, OSError) as exc:
                detail.update(accepted=False, error=str(exc))
                failure = GardenPositionUnavailable(f'{icons_api.LABELS[name]}：{exc} 请到「识别与定位管理」核对。')
                failure.icon_target = name
                raise failure from exc
        return detail['score'], detail['box']

    def navigation(self, frame, name, score, location):
        # When a custom version matches, avoid the expensive full-screen
        # multi-scale fallback; still veto conflicting native matches.
        h, w = getattr(self, name).shape[:2]
        x, y = location
        raw = self.resolved_icon(frame, name, score, (x, y, x+w, y+h), score >= .88)
        if self.icon_evidence[name]['accepted']:
            return raw[0], icons_api.center(raw[1])
        score, point = self._builtin_navigation(frame, name, score, location)
        if point is not None:
            x, y = point[0]-w//2, point[1]-h//2
            self.icon_evidence[name].update(score=float(score), box=(x, y, x+w, y+h),
                                            source='内置多尺度', threshold=.88, accepted=True)
        return score, point

    def _builtin_navigation(self, frame, name, score, location):
        template = getattr(self, name)
        threshold = .88
        if score >= threshold:
            x, y = location
            height, width = template.shape[:2]
            return score, (x + width//2, y + height//2)
        hit = locate_template(frame, template, (0, 0, *VIRTUAL), threshold,
                              scales=(.77, .82, .87, .91, .94, .97, 1.03, 1.07, 1.13, 1.2, 1.27))
        if hit is None:
            # Keep the click coordinate system unchanged. Compensate for
            # different screen aspect ratios in the template, not the click.
            # On this fallback also require a unique match in the expected
            # navigation band, never just a lower score.
            band = {'go_space': (80, 265, 772, 1010),
                    'return_garden': (175, 1390, 677, 1880)}.get(name)
            if band is not None:
                scales = tuple((scale * stretch, scale) for scale in (.90, .95, 1., 1.05, 1.10)
                               for stretch in (.90, .95, 1.05, 1.10))
                hit = locate_template(frame, template, band, threshold, scales=scales)
        if hit is None and name in ('go_space', 'return_garden'):
            # Gate 20K：主题换肤（雪景/樱花/沙漠/夜景）时整图静态模板常因外围背景配色失配
            # （实测 score=0.84 < 0.88）。裁掉模板外圈主题背景边、只留中心图标/文字区，
            # 做一次灰度匹配兜底；只有唯一强命中且超过阈值才采用，绝不降低原有阈值。
            hit = self._center_cropped_navigation(frame, name)
        if hit:
            score, payload = hit
            # Gate 20K-Hotfix：locate_template 返回 4 元组框 (l,t,r,b)，中心裁剪兜底返回
            # 2 元组中心点 (cx, cy)。两种契约统一兼容，杜绝 ValueError 解包崩溃。
            if isinstance(payload, (tuple, list)) and len(payload) == 4:
                left, top, right, bottom = payload
                point = ((left + right)//2, (top + bottom)//2)
            elif isinstance(payload, (tuple, list)) and len(payload) == 2:
                point = (int(payload[0]), int(payload[1]))
            else:
                point = None
            if point is None:
                return score, None
            return score, point
        return score, None

    def _center_cropped_navigation(self, frame, name):
        """Gate 20K：裁剪模板中心区（去掉主题背景边）后的灰度兜底定位。"""
        template = getattr(self, name, None)
        if not isinstance(template, np.ndarray) or template.size == 0:
            return None
        height, width = template.shape[:2]
        inset_y, inset_x = max(1, int(height * 0.18)), max(1, int(width * 0.18))
        crop = template[inset_y:height - inset_y, inset_x:width - inset_x]
        if crop.size == 0 or crop.shape[0] < 8 or crop.shape[1] < 8:
            return None
        band = {'go_space': (80, 265, 772, 1010),
                'return_garden': (175, 1390, 677, 1880)}.get(name, (0, 0, *VIRTUAL))
        try:
            scales = tuple((sx * stretch, sy) for sx, sy in ((.90, .90), (.95, .95), (1., 1.),
                                                             (1.05, 1.05), (1.10, 1.10))
                           for stretch in (.92, .96, 1.0, 1.04))
            hit = locate_template(frame, crop, band, .84, scales=scales)
        except Exception:  # noqa: BLE001 - 兜底匹配异常按未命中
            return None
        if not hit:
            return None
        score, (left, top, right, bottom) = hit
        if score < .84:
            return None
        # 对称裁剪后裁剪框中心即原模板中心（无坐标偏移）
        return float(score), (int((left + right) // 2), int((top + bottom) // 2))

    def ground_match(self, frame, force=False):
        template = cv2.cvtColor(self.ground_edge, cv2.COLOR_BGR2GRAY)
        height, width = template.shape
        regions = [(0, 900, VIRTUAL[0], 1700)]
        if self.positions is not None:
            cached = None if force else self.positions.box('ground_edge')
            if cached:
                regions.insert(0, around(cached, 110, VIRTUAL))
            regions.append((0, 730, VIRTUAL[0], 1820))
        best = (-1., (0, 0))
        for left, top, right, bottom in regions:
            if right - left < width or bottom - top < height:
                continue
            area = cv2.cvtColor(frame[top:bottom, left:right], cv2.COLOR_BGR2GRAY)
            result = cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED,
                                       mask=self.ground_edge_mask)
            result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
            _, score, _, (x, y) = cv2.minMaxLoc(result)
            hit = score, (x + left, y + top - 900)
            best = max(best, hit)
            if score >= .90:
                return hit
        return best

    def match_scaled_rim(self, gray, expected, widths, heights, padding):
        left, top, right, bottom = around(expected, padding, VIRTUAL)
        area = gray[top:bottom, left:right]
        template = cv2.cvtColor(self.ground_edge, cv2.COLOR_BGR2GRAY)
        best = (.90, None)
        for width in widths:
            for height in heights:
                if width > area.shape[1] or height > area.shape[0]:
                    continue
                resized = cv2.resize(template, (width, height), interpolation=cv2.INTER_LINEAR)
                mask = cv2.resize(self.ground_edge_mask, (width, height), interpolation=cv2.INTER_NEAREST)
                scores = cv2.matchTemplate(area, resized, cv2.TM_CCOEFF_NORMED, mask=mask)
                scores = np.nan_to_num(scores, nan=-1, posinf=-1, neginf=-1)
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if score > best[0]:
                    best = score, (x + left, y + top, width, height)
        return best[1]

    def track_board(self, frame, gray, cached):
        x, y, width, height = cached.rim_x, cached.rim_y, cached.rim_width, cached.rim_height
        rim = self.match_scaled_rim(gray, (x, y, x + width, y + height), (width,), (height,), 90)
        if rim is None:
            return None
        left, top, _, _ = rim
        layout = cached.layout.translated(left - x, top - y)
        clipped = not board_is_visible(layout, frame)
        if not board_centers_are_safe(layout, frame, clipped=clipped):
            return None
        strength, support = seam_evidence(gray, np.array([(layout.x, layout.y, layout.dx, layout.dy)]))[:, 0]
        min_strength, min_support, min_plots = (16, .58, 23) if clipped else (12, .40, 16)
        if strength < min_strength or support < min_support or soil_support(soil_pixels(frame), layout) < min_plots:
            return None
        return CalibratedBoard(layout, *rim)

    def calibrate_board(self, frame, gray):
        for layout, clipped in fit_open_board(frame):
            x, y = layout.point(5, 3)
            width = round(self.ground_edge.shape[1] * layout.dx / 90)
            height = round(self.ground_edge.shape[0] * layout.dy / 42)
            left, top = x - width // 2, y + round(layout.dy * .4)
            widths = sorted({round(width * scale) for scale in (.87, .94, 1, 1.06, 1.13)})
            heights = sorted({round(height * scale) for scale in (.87, .94, 1, 1.06, 1.13)})
            rim = self.match_scaled_rim(gray, (left, top, left+width, top+height), widths, heights, 22)
            if rim is None:
                continue
            if clipped:
                # The independent template must confirm the projected last plot,
                # not merely resemble a nearby edge.
                rim_x, rim_y, rim_width, _ = rim
                if (abs(rim_x + rim_width / 2 - x) > layout.dx * .13 or
                        not -.12 * layout.dy <= rim_y - y <= .72 * layout.dy):
                    continue
            if not board_centers_are_safe(layout, frame, clipped=clipped):
                raise GardenPositionUnavailable('部分地块中心过于靠近屏幕边缘。请缩小或复位花园画面，'
                                                '再点击「重新检测地块」。')
            return CalibratedBoard(layout, *rim)
        return None

    def remember_board(self, image, calibrated, force):
        self.calibrated_board = calibrated
        self.last_adaptive_image = image
        if self.positions is not None:
            self.positions.save(replace=force, farm_geometry=calibrated.record())
        return calibrated.layout

    def remember_verified_frame(self, image, layout, *, from_outfit_profile=False, unchanged_pose=False,
                                from_runtime_cache=False):
        monitor.track_layout(image, layout)
        self.verified_garden_frame = (image, layout)
        self.verified_from_outfit_profile = from_outfit_profile
        self.verified_unchanged_outfit_pose = from_outfit_profile and unchanged_pose
        self.verified_from_runtime_cache = from_runtime_cache

    def used_outfit_profile(self, image):
        proof = self.verified_garden_frame
        return (proof is not None and proof[0] is image
                and getattr(self, 'verified_from_outfit_profile', False) is True)

    def board_layout(self, image, force=False, *, normalized_frame=None):
        if force:
            self.verified_garden_frame = None
            self.rimless_reference = None
            self.repeated_board_reference = None
        elif self.verified_garden_frame is not None and self.verified_garden_frame[0] is image:
            return self.verified_garden_frame[1]
        if not force and self.last_adaptive_image is image and self.calibrated_board is not None:
            return self.calibrated_board.layout
        frame = self.bgr(image) if normalized_frame is None else normalized_frame
        cached = self.calibrated_board
        if not force and cached is None and self.positions is not None:
            cached = CalibratedBoard.read(self.positions.values.get('farm_geometry'))
        if not force and cached is not None:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            tracked = self.track_board(frame, gray, cached)
            if tracked is not None:
                return self.remember_board(image, tracked, False)
        score, (x, y) = self.ground_match(frame, force=True) if force else self.ground_match(frame)
        if score >= .90:
            self.last_adaptive_image = None
            self.calibrated_board = None
            if self.positions is not None:
                height, width = self.ground_edge.shape[:2]
                self.positions.save(replace=force, ground_edge=(x, y+900, x+width, y+900+height))
            return BoardLayout(x + 240, y + 900 - 358, 90, 42)
        if not force and self.positions is not None:
            self._exact_outfit_pose = False
            self._runtime_outfit_pose = False
            tracked = self.confirmed_outfit_layout(frame)
            if tracked is not None:
                self.remember_verified_frame(image, tracked, from_outfit_profile=True,
                                             unchanged_pose=self._exact_outfit_pose,
                                             from_runtime_cache=self._runtime_outfit_pose)
                return tracked
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        calibrated = self.calibrate_board(frame, gray)
        if calibrated is not None:
            return self.remember_board(image, calibrated, force)
        if not force and self.rimless_reference is not None:
            size, appearance, previous = self.rimless_reference
            if image.size == size and matches_outfit(outfit_view(frame), appearance):
                fresh = self.rimless_candidate(image, frame)
                if fresh is not None and same_plot_centers(previous, fresh, 7):
                    self.remember_verified_frame(image, fresh)
                    return fresh
        if not force and self.repeated_board_reference is not None:
            kept, appearance, previous = self.repeated_board_reference
            if image.size == kept.size and matches_outfit(outfit_view(frame), appearance):
                fresh = self.repeated_candidate(image, frame)
                if fresh is None or not nearby_plot_centers(previous, fresh):
                    # Require every chosen center to be supported on the new
                    # view as well as by the earlier two-frame reference.
                    pair = corroborated_front_layout([(previous, 0)], self.front_candidates(image, frame))
                    fresh = pair[1] if pair is not None else None
                if fresh is None and self.clear_garden_frame(image, frame):
                    before = self.bgr(kept)
                    shift = board_surface_shift(before, frame, previous)
                    if shift is None:
                        shift = board_scenery_shift(before, frame, previous)
                    moved = previous.translated(*shift) if shift is not None else None
                    # A fully proved prior frame supplies no touch coordinates
                    # unless the static pose and all current plots agree again.
                    if (moved is not None and nearby_plot_centers(previous, moved)
                            and verify_open_layout(frame, moved, confirmed=True)
                            and self.complete_round_fit(image, frame, moved)):
                        fresh = moved
                if fresh is not None and nearby_plot_centers(previous, fresh):
                    self.remember_verified_frame(image, fresh)
                    return fresh
        # Gate 20K-Hotfix2：换肤主题（雪景/樱花等）让 ground_edge 模板失配时，
        # 用耕地轮廓 + 格缝周期 + 顶部顶点做主题无关几何定位；校验通过才采用。
        try:
            theme_layout = theme_board_fit(frame)
        except Exception:  # noqa: BLE001 - 几何兜底异常回退原有报错
            theme_layout = None
        if theme_layout is not None and verify_open_layout(frame, theme_layout, confirmed=True):
            self.remember_verified_frame(image, theme_layout)
            return theme_layout
        raise GardenPositionUnavailable(
            f'无法可靠定位地块边界（相似度 {score:.3f}/0.900）。'
            '关闭引导或弹窗后点击「重新检测地块」。')

    def outfit_positions(self):
        if self.outfit_positions_provider is not None:
            return self.outfit_positions_provider()
        return self.positions

    def needs_outfit_calibration(self, image):
        if self.outfit_positions_provider is None:
            return False
        frame = self.bgr(image)
        view = outfit_view(frame)
        if not self.is_garden_frame(frame) or outfit_signature(view) is None:
            return False
        basket, bar = self.overlay_scores(image)
        if basket >= .80 or bar >= .72 or self.countdown_popup_score(image) >= .80:
            return False
        store = self.outfit_positions()
        profiles = store.values.get('farm_outfit_profiles', []) if store is not None else []
        if isinstance(profiles, list) and any(
                isinstance(profile, dict) and matches_outfit(view, profile.get('appearance'))
                and confirmed_layout(profile.get('board')) is not None for profile in profiles[-OUTFIT_PROFILE_LIMIT:]):
            return False
        candidates, _ = self.preview_layouts(image)
        return bool(candidates)

    def confirmed_outfit_layout(self, frame):
        self._exact_outfit_pose = False
        self._runtime_outfit_pose = False
        store = self.outfit_positions()
        if store is None:
            return None
        profiles = store.values.get('farm_outfit_profiles')
        cached = store.values.get('farm_runtime_layout')
        has_runtime = (self.outfit_positions_provider is not None
                       and isinstance(cached, list) and len(cached) == 2)
        if not isinstance(profiles, list) or not profiles:
            # Keep compatibility for offline callers using their own fixture store.
            if self.outfit_positions_provider is None:
                layout = confirmed_layout(store.values.get('confirmed_board'))
                if layout is None or not self.is_garden_frame(frame):
                    return None
                return self.track_confirmed_layout(frame, layout)
            if not has_runtime:
                return None
            profiles = []
        if not self.is_garden_frame(frame):
            return None
        view = outfit_view(frame)
        tracked = []
        exact = []
        for profile in profiles[-OUTFIT_PROFILE_LIMIT:]:
            if not isinstance(profile, dict) or not matches_outfit(view, profile.get('appearance')):
                continue
            layout = confirmed_layout(profile.get('board'), manual=profile.get('manual_corners') is True)
            if layout is not None:
                candidate = self.track_confirmed_layout(frame, layout)
                if candidate is not None:
                    tracked.append(candidate)
                    exact.append(candidate is layout)
        # Appearance alone never supplies click coordinates. If separate
        # verified fits disagree, don't pick a plausible but shifted tile.
        if tracked and all(same_plot_centers(tracked[0], other, 7) for other in tracked[1:]):
            self._exact_outfit_pose = all(exact)
            return tracked[0]
        if not tracked and has_runtime and matches_outfit(view, cached[0]):
            layout = confirmed_layout(cached[1])
            if layout is not None and verify_open_layout(frame, layout, confirmed=True):
                self._exact_outfit_pose = self._runtime_outfit_pose = True
                return layout
        return None

    def save_runtime_layout(self, image, frame):
        """Only called after two independent complete fits; never replace manual profiles."""
        if self.outfit_positions_provider is None:
            return False
        store = self.outfit_positions()
        proof = self.verified_garden_frame
        if store is None or proof is None or proof[0] is not image:
            return False
        layout = proof[1]
        appearance = outfit_signature(outfit_view(frame))
        if appearance is None or not verify_open_layout(frame, layout, confirmed=True):
            return False
        record = [appearance, [layout.x, layout.y, layout.dx, layout.dy]]
        samples = surface_samples(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), layout)
        if record == store.values.get('farm_runtime_layout') and store.values.get('farm_surface_samples') == samples:
            return False
        store.save(farm_runtime_layout=record, farm_surface_samples=samples)
        return True

    def round_fit_candidates(self, image):
        """When a confirmed outfit's quick fit is incomplete, search around its prior."""
        store = self.outfit_positions()
        profiles = store.values.get('farm_outfit_profiles') if store is not None else None
        if not isinstance(profiles, list) or not profiles:
            return []
        frame = self.bgr(image)
        if not self.clear_garden_frame(image, frame):
            return []
        view = outfit_view(frame)
        options = []
        for profile in profiles[-OUTFIT_PROFILE_LIMIT:]:
            if not isinstance(profile, dict) or not matches_outfit(view, profile.get('appearance')):
                continue
            prior = confirmed_layout(profile.get('board'), manual=profile.get('manual_corners') is True)
            if prior is None:
                continue
            for layout in nearby_board_fits(frame, prior):
                if self.complete_round_fit(image, frame, layout):
                    options.append(layout)
                    if len(options) >= 12:
                        return options
        return options

    def complete_round_fit(self, image, frame, layout):
        try:
            plots, uncertain = self.detect_grid(image, allow_uncertain=True, layout=layout,
                                                calibrated=True, normalized_frame=frame)
        except FarmStopped:
            return None
        return plots if not uncertain and len(plots) == 24 else None

    def confirm_round_fit(self, image, options, shift):
        frame = self.bgr(image)
        if not self.clear_garden_frame(image, frame):
            return None
        current = []
        for layout in options:
            layout = layout.translated(*shift)
            if verify_open_layout(frame, layout) and (plots := self.complete_round_fit(image, frame, layout)):
                current.append((layout, plots))
        # Choose one actual supported fit, not an average of untested coordinates.
        for layout, plots in current:
            if all(nearby_plot_centers(layout, other, horizontal=.17, vertical=.36) for other, _ in current):
                # The options originate in round_fit_candidates(), from a matching
                # saved outfit profile; this fresh frame has now verified the fit.
                self.remember_verified_frame(image, layout, from_outfit_profile=True)
                return plots
        return None

    def save_confirmed_outfit(self, frame, layout):
        store = self.outfit_positions()
        if store is None:
            raise GardenPositionUnavailable('无法验证手机身份，未保存装扮校准。请检查调试授权并重新连接。')
        view = outfit_view(frame)
        appearance = outfit_signature(view)
        if appearance is None:
            raise GardenPositionUnavailable('当前装扮信息被遮挡或不清楚，请关闭遮挡后重新检测地块。')
        board = (layout.x, layout.y, layout.dx, layout.dy)
        profiles = store.values.get('farm_outfit_profiles')
        retained = ([profile for profile in profiles[-OUTFIT_PROFILE_LIMIT:]
                     if isinstance(profile, dict) and not matches_outfit(view, profile.get('appearance'))]
                    if isinstance(profiles, list) else [])
        profile = {'appearance': appearance, 'board': list(board)}
        if layout.manual:
            profile['manual_corners'] = True
        retained.append(profile)
        if self.outfit_positions_provider is not None:
            # No endpoint-keyed legacy positions are promoted automatically.
            store.save(farm_outfit_profiles=retained[-OUTFIT_PROFILE_LIMIT:])
        else:
            store.save(confirmed_board=board, farm_outfit_profiles=retained[-OUTFIT_PROFILE_LIMIT:])

    @staticmethod
    def track_confirmed_layout(frame, previous):
        if verify_open_layout(frame, previous, confirmed=True):
            return previous
        if previous.manual:
            # A manually verified edge tile must never silently migrate to a
            # different grid. A real change can be recalibrated from four points.
            return None
        # Compare all four corners to the confirmed view so that a shifted grid
        # cannot change the row/column correspondence. Require current seam evidence.
        corners = ((0, 0), (0, 3), (5, 0), (5, 3))

        def nearby(first, second, max_x, max_y):
            for row, col in corners:
                x, y = first.point(row, col)
                other_x, other_y = second.point(row, col)
                if abs(x - other_x) > max_x or abs(y - other_y) > max_y:
                    return False
            return True

        candidates = [layout for layout, clipped in fit_open_board(frame)
                      if nearby(previous, layout, previous.dx * .34, previous.dy * .55)
                      and board_centers_are_safe(layout, frame, clipped=clipped)]
        if not candidates:
            return None
        def agree(layouts):
            best = layouts[0]
            return all(nearby(best, other, best.dx * .25, best.dy * .42) for other in layouts[1:])

        if agree(candidates):
            return candidates[0]
        # Similar ridges can support more than one fit after a camera move.
        # Use the visible front edges to discard fits that miss the board outline.
        soil = soil_pixels(frame)
        outlined = [layout for layout in candidates if front_edges_match(soil, layout)]
        return outlined[0] if outlined and agree(outlined) else None

    def is_garden_frame(self, frame):
        score, location = self.match(frame, self.go_space)
        return self.navigation(frame, 'go_space', score, location)[1] is not None

    def clear_garden_frame(self, image, frame, *, anchor_confirmed=False):
        if not anchor_confirmed and not self.is_garden_frame(frame):
            return False
        basket, bar = self.overlay_scores(image, normalized_frame=frame)
        return basket < .80 and bar < .72 and self.countdown_popup_score(image, normalized_frame=frame) < .80

    def rimless_candidate(self, image, frame=None):
        """Unique current grid supported by seams, soil and safe centers."""
        frame = self.bgr(image) if frame is None else frame
        if not self.clear_garden_frame(image, frame):
            return None
        candidates = [layout for layout, clipped in fit_open_board(frame)
                      if board_centers_are_safe(layout, frame, clipped=clipped)]
        if not candidates:
            return None
        if not all(same_plot_centers(candidates[0], other, 7) for other in candidates[1:]):
            # A differently decorated rim is irrelevant, but the actual
            # soil-to-background transitions can disambiguate the seam fits.
            soil = soil_pixels(frame)
            candidates = [layout for layout in candidates if front_edges_match(soil, layout)]
        if candidates and all(same_plot_centers(candidates[0], other, 7) for other in candidates[1:]):
            return candidates[0]
        return None

    @staticmethod
    def unique_front_pair(previous, current):
        matches = [(old, new) for old in previous for new in current
                   if same_plot_centers(old, new, 7)]
        if not matches:
            return None
        best = matches[0][1]
        return best if all(same_plot_centers(best, layout, 7)
                           for pair in matches for layout in pair) else None

    def confirm_expanded_front_pair(self, first, fresh, *, earlier_fits=None):
        if first is fresh or first.size != fresh.size:
            return False
        before, frame = self.bgr(first), self.bgr(fresh)
        appearance = outfit_signature(outfit_view(before))
        if (appearance is None or not matches_outfit(outfit_view(frame), appearance)
                or not self.clear_garden_frame(first, before)
                or not self.clear_garden_frame(fresh, frame)):
            return False
        previous = self.expanded_front_fits(before) if earlier_fits is None else earlier_fits
        current = self.expanded_front_fits(frame)
        best = self.unique_front_pair(previous, current)
        if best is None:
            return False
        shift = board_surface_shift(before, frame, best)
        if shift is not None and not same_plot_centers(best, best.translated(*shift), 7):
            return False
        self.rimless_reference = (fresh.size, appearance, best)
        self.remember_verified_frame(fresh, best)
        return True

    @staticmethod
    def expanded_front_fits(frame):
        return [layout for layout, _ in fit_open_board(frame, front_only=True)
                if verify_open_layout(frame, layout, confirmed=True)]

    def confirm_rimless_pair(self, first, fresh):
        if first is fresh or first.size != fresh.size:
            return False
        frame = self.bgr(first)
        appearance = outfit_signature(outfit_view(frame))
        fresh_frame = self.bgr(fresh)
        if appearance is None or not matches_outfit(outfit_view(fresh_frame), appearance):
            return False
        previous = self.rimless_candidate(first, frame)
        current = self.rimless_candidate(fresh, fresh_frame)
        if previous is None:
            # The earlier capture may have several viable fits even when the
            # current frame is unique. Let it corroborate that current fit.
            if (current is None or not self.clear_garden_frame(first, frame)
                    or not verify_open_layout(fresh_frame, current, confirmed=True)
                    or not any(same_plot_centers(candidate, current, 7)
                               and verify_open_layout(frame, candidate, confirmed=True)
                               for candidate, _ in fit_open_board(frame))):
                return False
            self.rimless_reference = (fresh.size, appearance, current)
            self.remember_verified_frame(fresh, current)
            return True
        if current is None:
            # Current crop animation can hide the globally unique outline. Transfer only a
            # unique first-frame grid, with two independent static edges and current seams.
            if not self.clear_garden_frame(fresh, fresh_frame):
                return False
            if not self.complete_round_fit(first, frame, previous):
                for dy in (-1, 1, -2, 2, -3, 3, -4, 4, -5, 5, -6, 6):
                    option = previous.translated(0, dy)
                    if verify_open_layout(frame, option, confirmed=True) and self.complete_round_fit(first, frame, option):
                        previous = option
                        break
            shift = board_surface_shift(frame, fresh_frame, previous)
            if shift is None:
                shift = board_scenery_shift(frame, fresh_frame, previous)
            if shift is None:
                return False
            current = previous.translated(*shift)
            if (not nearby_plot_centers(previous, current) or
                    not verify_open_layout(fresh_frame, current, confirmed=True)):
                return False
        elif not same_plot_centers(previous, current, 7):
            return False
        # Crop animation often moves the best visual seam by a few pixels.
        # Refine only within the same numbered cells, at fixed pitch. Both
        # screenshots must support the refined seam and all 24 unlocked tiles.
        # If a garden has fewer unlocked tiles, retain ordinary partial-grid handling.
        if not self.complete_round_fit(fresh, fresh_frame, current):
            for dy in (-1, 1, -2, 2, -3, 3, -4, 4, -5, 5, -6, 6):
                fitted = current.translated(0, dy)
                earlier = previous.translated(0, dy)
                if (verify_open_layout(fresh_frame, fitted, confirmed=True)
                        and self.complete_round_fit(fresh, fresh_frame, fitted)
                        and verify_open_layout(frame, earlier, confirmed=True)
                        and self.complete_round_fit(first, frame, earlier)):
                    current = fitted
                    break
        # Keep this proof only in the running session. A permanent outfit
        # profile still requires explicit confirmation of the numbered preview.
        self.rimless_reference = (fresh.size, appearance, current)
        self.remember_verified_frame(fresh, current)
        return True

    def repeated_candidate(self, image, frame):
        if not self.clear_garden_frame(image, frame):
            return None
        layout = fit_repeated_board(frame)
        def complete(candidate):
            return self.complete_round_fit(image, frame, candidate) is not None
        if layout is not None and complete(layout):
            return layout
        return fit_front_supported_board(frame, complete)

    def front_candidates(self, image, frame):
        if not self.clear_garden_frame(image, frame):
            return []
        return list(front_supported_layouts(
            frame, lambda layout: self.complete_round_fit(image, frame, layout) is not None))

    def edge_count_candidates(self, image):
        """Count edge tiles without authorizing edge taps or using a saved tile count."""
        frame = self.bgr(image)
        if not self.clear_garden_frame(image, frame):
            return []
        candidates = []
        soil = soil_pixels(frame)
        for layout, clipped in fit_open_board(frame):
            if not clipped or board_centers_are_safe(layout, frame, clipped=True):
                continue
            if any(not (18 <= x < VIRTUAL[0]-18 and 120 <= y < VIRTUAL[1]-25)
                   for x, y in (layout.point(r, c) for r, c in ((0, 0), (0, 3), (5, 0), (5, 3)))):
                continue
            # Each numbered cell needs its own current soil patch. Two
            # independent frames below corroborate all 24, not an old count.
            if soil_support(soil, layout) == 24:
                candidates.append(layout)
        return candidates

    def confirm_edge_count_pair(self, first, fresh):
        if first is fresh or first.size != fresh.size:
            return False
        appearance = outfit_signature(outfit_view(self.bgr(first)))
        if appearance is None or not matches_outfit(outfit_view(self.bgr(fresh)), appearance):
            return False
        previous, current = self.edge_count_candidates(first), self.edge_count_candidates(fresh)
        if not previous or not current:
            return False
        best = current[0]
        if not all(nearby_plot_centers(best, other, horizontal=.17, vertical=.36)
                   for other in previous + current):
            return False
        # Require a common interior landing under every supported fit. Edges
        # are counted from their visible soil, never added to the tap policy.
        frame = self.bgr(fresh)
        soil = soil_pixels(frame)
        safe_cells = {cell for cell in ((r, c) for r in range(6) for c in range(4))
                      if all(probe_tile_supported(frame, fit, cell, soil=soil) for fit in current)}
        if not safe_cells:
            return False
        self.edge_count_frame = (fresh, best)
        self.edge_probe_cells = safe_cells
        self.remember_verified_frame(fresh, best)
        return True

    def confirm_repeated_pair(self, first, fresh):
        if first is fresh or first.size != fresh.size:
            return False
        before, frame = self.bgr(first), self.bgr(fresh)
        appearance = outfit_signature(outfit_view(before))
        if appearance is None or not matches_outfit(outfit_view(frame), appearance):
            return False
        previous = self.repeated_candidate(first, before)
        current = self.repeated_candidate(fresh, frame) if previous is not None else None
        if current is None or not nearby_plot_centers(previous, current):
            # Flowers can create a second apparent seam on a single image.
            # Intersect the full, individually validated sets at the same pose;
            # there must be just one supported group after intersection.
            first_options = self.front_candidates(first, before)
            fresh_options = self.front_candidates(fresh, frame)
            pair = corroborated_front_layout(first_options, fresh_options)
            if pair is None:
                pair = corroborated_front_layout(fits_static_front_rim(before, first_options),
                                                 fits_static_front_rim(frame, fresh_options))
            if pair is None:
                return False
            previous, current = pair
        shift = board_surface_shift(before, frame, previous)
        if shift is not None and not nearby_plot_centers(previous, previous.translated(*shift)):
            return False
        # The full pitch/edge/soil fit above is independent in each frame.
        # A featureless outer rim need not support a separate motion match.
        # Only the running vision session may re-use this proof. Stale locations
        # are never accepted without finding the board again in the new screenshot.
        self.rimless_reference = None
        self.repeated_board_reference = (fresh, appearance, current)
        self.remember_verified_frame(fresh, current)
        return True

    def preview_layouts(self, image, outline=None):
        frame = self.bgr(image)
        if not self.is_garden_frame(frame):
            raise GardenPositionUnavailable('请打开自己的花园，关闭遮挡后再校准地块。')
        layouts = []
        for layout, clipped in fit_open_board(frame):
            if not board_centers_are_safe(layout, frame, clipped=clipped):
                continue
            try:
                plots = self.detect_grid(image, layout=layout, calibrated=True)
            except FarmStopped:
                continue
            layouts.append((layout, plots))
        if outline is not None:
            hint = tuple(round(edge * VIRTUAL[i % 2] / image.size[i % 2]) for i, edge in enumerate(outline))
            narrowed = [item for item in layouts if layout_matches_outline(item[0], frame.shape, hint)]
            if narrowed and len(narrowed) < len(layouts):
                return narrowed, True
        return layouts, False

    def legacy_preview_layouts(self, image, records):
        frame = self.bgr(image)
        view = outfit_view(frame)
        candidates = []
        for record in records:
            profiles = record.get('farm_outfit_profiles')
            if isinstance(profiles, list) and profiles:
                boards = [(profile.get('board'), profile.get('manual_corners') is True)
                          for profile in profiles[-OUTFIT_PROFILE_LIMIT:]
                          if isinstance(profile, dict) and matches_outfit(view, profile.get('appearance'))]
            else:
                boards = [(record.get('confirmed_board'), False)]
            for board, manual in boards:
                previous = confirmed_layout(board, manual=manual)
                if previous is None:
                    continue
                layout = self.track_confirmed_layout(frame, previous)
                if layout is None or not verify_open_layout(frame, layout):
                    continue
                try:
                    plots = self.detect_grid(image, layout=layout, calibrated=True)
                except FarmStopped:
                    continue
                if plots:
                    candidates.append((layout, plots))
        return candidates

    def board_position(self, image, force=False):
        return self.board_layout(image, force).point(0, 0)

    def recognition_details(self, image):
        """Use the exact search regions/thresholds used by the recognizers."""
        frame = self.bgr(image)
        details = []
        score, (x, y) = self.ground_match(frame)
        details.append(dict(name='ground_edge', score=float(score), threshold=.90,
                            accepted=bool(score >= .90), roi=[0, 900, 852, 1700],
                            box=[x, y+900, x+self.ground_edge.shape[1], y+900+self.ground_edge.shape[0]]))
        for name in ('go_space', 'return_garden'):
            self.navigation(frame, name, *self.match(frame, getattr(self, name)))
            details.append(self.icon_evidence[name].copy())
        for name in ('basket', 'harvest_label'):
            self.overlay_icon(frame, name)
            details.append(self.icon_evidence[name].copy())
        score, (x, y) = self.match(frame[1620:1650, 80:140], self.seedbar_top)
        h, w = self.seedbar_top.shape[:2]
        details.append(dict(name='seedbar_top', score=float(score), threshold=.72,
                            accepted=bool(score >= .72), roi=[80, 1620, 140, 1650],
                            box=[80+x, 1620+y, 80+x+w, 1620+y+h]))
        self.locate_countdown(frame)
        details.append(dict(self.icon_evidence['countdown_clock'], name='countdown'))
        return details

    def diagnostic_image(self, image, details, click=None, phase='', decisions=()):
        marked = image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(marked)
        font = diagnostic_chinese_font(16)
        if decisions:
            for item in decisions:
                if not item['current_frame'] or item.get('box') is None:
                    continue
                color = '#ff5555' if item['status'] in ('not_found', 'unknown', 'overlay_conflict') else '#32ff70'
                if item.get('roi') is not None:
                    draw.rectangle(item['roi'], outline='#55bfff', width=1)
                draw.rectangle(item['box'], outline=color, width=3)
                draw_match_label(draw, item['box'][:2],
                                 decision_line(item) if font else item['stage'], font, marked.width, color)
            for item in decisions:
                if item['current_frame']:
                    for number, point in enumerate(item.get('points', ()), 1):
                        x, y = point
                        draw.rectangle((x-25, y-18, x+25, y+18), outline='yellow', width=2)
                        draw_match_label(draw, (x-25, y+18), str(number), font, marked.width, 'yellow')
        else:
            # Standalone inspection has no previous runtime decision to paint.
            for item in details:
                color = '#32ff70' if item['accepted'] else '#ff5555'
                draw.rectangle(item['roi'], outline='#55bfff', width=1)
                draw.rectangle(item['box'], outline=color, width=3)
                name = item['name']
                label = MATCH_LABELS.get(name, '识别项') if font else name
                label += f" {item['score']:.3f}/{item['threshold']:.2f}"
                draw_match_label(draw, item['box'][:2], label, font, marked.width, color)
        if click is not None:
            x, y = click
            draw.line((x-15, y, x+15, y), fill='magenta', width=3)
            draw.line((x, y-15, x, y+15), fill='magenta', width=3)
        draw.rectangle((0, 0, marked.width, 28), fill='black')
        if font:
            legend = (f"{PHASE_LABELS.get(phase, '种植诊断')}｜绿框=通过  红框=未通过  蓝框=搜索范围  "
                      '黄框=地块  粉色十字=最近点击')
        else:
            legend = f'{phase} | green=pass red=fail blue=search yellow=plots pink=last click'
        draw.text((8, 14), legend, font=font, anchor='lm', fill='white')
        for index, item in enumerate(decisions, 1):
            summary = decision_line(item) if font else f"{item['stage']}: {item['status']}"
            if not item['current_frame'] and item['status'] not in ('not_attempted', 'blocked'):
                summary += '（前帧）' if font else ' (earlier frame)'
            if font and item.get('detail'):
                summary += '｜' + item['detail'].splitlines()[0][:36]
            draw.rectangle((0, 28*index, marked.width, 28*(index+1)), fill='black')
            draw.text((8, 28*index+14), summary, font=font, anchor='lm', fill='white')
        return marked

    def plot_points(self, image, grid=None):
        grid = self.grid if grid is None else grid
        if not grid:
            raise GardenPositionUnavailable('尚未确认已解锁地块，不能点击。')
        layout = self.board_layout(image)
        monitor.track_layout(image, layout)
        points = [layout.point(row, col) for row, col in grid]
        edge_proof = getattr(self, 'edge_count_frame', None)
        count_only_edges = edge_proof is not None and edge_proof[0] is image and edge_proof[1] == layout
        if not count_only_edges and any(not plot_center_is_safe(x, y, *VIRTUAL, manual=layout.manual) for x, y in points):
            raise GardenPositionUnavailable('部分已解锁地块超出屏幕，请复位花园画面。')
        return points

    def locate_countdown(self, frame):
        left, top, right, bottom = COUNTDOWN_ROI
        region = cv2.resize(frame[top:bottom, left:right], None, fx=2, fy=2)
        score, (x, y) = self.match(region, self.countdown_clock)
        h, w = self.countdown_clock.shape[:2]
        box = (left+x//2, top+y//2, left+(x+w)//2, top+(y+h)//2)
        score, found = self.resolved_icon(frame, 'countdown_clock', score, box, score >= .80)
        if found != box:
            # Convert to the 2x crop only here, just before the normal OCR path.
            x, y = 2*(found[0]-left), 2*(found[1]-top)
        return region, score, (x, y)

    def countdown_popup_score(self, image, *, normalized_frame=None):
        return self.locate_countdown(self.bgr(image) if normalized_frame is None else normalized_frame)[1]

    def detect_grid(self, image, allow_uncertain=False, *, layout=None, calibrated=False, normalized_frame=None):
        """Locate the visible 4-by-6 board using its own boundary."""
        layout = self.board_layout(image) if layout is None else layout
        monitor.track_layout(image, layout)
        edge_proof = getattr(self, 'edge_count_frame', None)
        if edge_proof is not None and edge_proof[0] is image and edge_proof[1] == layout:
            plots = [(row, col) for row in range(6) for col in range(4)]
            return (plots, []) if allow_uncertain else plots
        verified = self.verified_garden_frame
        if verified is not None and verified[0] is image and verified[1] == layout:
            calibrated = True
        frame = self.bgr(image) if normalized_frame is None else normalized_frame
        if (layout.dx, layout.dy) != (90, 42):
            # Sample the same part of each tile as in the original viewport.
            width = round(frame.shape[1] * 90 / layout.dx)
            height = round(frame.shape[0] * 42 / layout.dy)
            frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_LINEAR)
            scale_x, scale_y = width / VIRTUAL[0], height / VIRTUAL[1]
        else:
            scale_x = scale_y = 1
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        positions = []
        uncertain = []
        for row in range(6):
            for col in range(4):
                x, y = layout.point(row, col)
                if not plot_center_is_safe(x, y, *VIRTUAL, manual=layout.manual):
                    raise FarmStopped('部分地块超出屏幕，无法完整检测，请先复位花园画面。')
                x, y = round(x * scale_x), round(y * scale_y)
                if layout.manual and not 43 <= x < hsv.shape[1]-43:
                    # The outer sample can be cropped even though the actual
                    # tap is visible. Prove soil from two disjoint inner patches.
                    if self.manual_edge_soil(hsv, x, y):
                        positions.append((row, col))
                    elif allow_uncertain:
                        uncertain.append((row, col))
                    else:
                        raise FarmStopped(f'地块 ({row+1},{col+1}) 的可见部分不足，未确认可点击。')
                    continue
                ratios = []
                greens = []
                for dx in (-35, 35):
                    patch = hsv[y+2:y+8, x+dx-4:x+dx+4]
                    h, s, val = cv2.split(patch)
                    ratios.append(float(((h < 28) & (s > 65) & (val > 35) & (val < 210)).mean()))
                    greens.append(float(((h >= 35) & (h <= 95) & (s > 60) & (val > 40)).mean()))
                if min(ratios) >= .65:
                    positions.append((row, col))
                elif min(greens) < .45:
                    # A leaf or sparkle can cover a tiny sampling patch. Require
                    # substantial soil on both sides in a larger independent area.
                    wider = []
                    for dx in (-35, 35):
                        h, s, val = cv2.split(hsv[y-2:y+13, x+dx-8:x+dx+8])
                        wider.append(float(((h < 28) & (s > 65) & (val > 35) & (val < 210)).mean()))
                    if min(wider) >= .40 and max(wider) >= .70:
                        positions.append((row, col))
                    else:
                        # Mature plants may cover the upper edge; the lower
                        # interior of each side still has to show soil.
                        lower = []
                        for dx in (-35, 35):
                            h, s, val = cv2.split(hsv[y+13:y+19, x+dx-8:x+dx+8])
                            lower.append(float(((h < 28) & (s > 65) & (val > 35) & (val < 210)).mean()))
                        if min(lower) >= .80 or (calibrated and self.calibrated_plot_soil(hsv, x, y)):
                            positions.append((row, col))
                        else:
                            if not allow_uncertain:
                                raise FarmStopped(f'地块 ({row+1},{col+1}) 被遮挡或识别不清，请检查画面。')
                            uncertain.append((row, col))
        if not positions and not (allow_uncertain and uncertain):
            raise FarmStopped('没有可靠识别到已解锁地块，请检查花园画面。')
        return (positions, uncertain) if allow_uncertain else positions

    @staticmethod
    def manual_edge_soil(hsv, x, y):
        inner = 1 if x < hsv.shape[1]/2 else -1
        for offset, top, bottom in ((28, -3, 8), (13, 9, 21)):
            middle = x + inner*offset
            patch = hsv[y+top:y+bottom, middle-5:middle+5]
            if not patch.size:
                return False
            h, s, v = cv2.split(patch)
            if ((h >= 6) & (h < 28) & (s > 65) & (v > 35) & (v < 210)).mean() < .74:
                return False
        return True

    @staticmethod
    def calibrated_plot_soil(hsv, x, y):
        # A plant can hide the old symmetric samples. Require exposed soil
        # below the click center and on a separate interior strip of the tile.
        def soil_fraction(side):
            hue, saturation, brightness = cv2.split(hsv[y+5:y+24, x+side-5:x+side+5])
            return np.mean((hue >= 6) & (hue < 28) & (saturation > 65) & (brightness > 35) & (brightness < 210))

        return soil_fraction(0) >= .85 and max(soil_fraction(-20), soil_fraction(20)) >= .85

    def exposed_plot_shoulders(self, image, candidates, layout, *, soil=None):
        """Extra positive evidence for a crop covering the regular samples.

        Call only on a revalidated relative grid. The caller must additionally
        have independent frames or a verified same-pose full-grid record.
        """
        verified = self.verified_garden_frame
        if not ((self.last_adaptive_image is image and self.calibrated_board is not None
                 and self.calibrated_board.layout == layout) or
                (verified is not None and verified[0] is image and verified[1] == layout)):
            return set()
        soil = soil_pixels(self.bgr(image)) if soil is None else soil
        found = set()
        for row, col in candidates:
            x, y = layout.point(row, col)
            offset = round(.38 * layout.dx)
            half_width = max(2, round(.055 * layout.dx))
            top, bottom = y - round(.39 * layout.dy), y - round(.12 * layout.dy)
            # The two disjoint patches sit inside the same diamond, not on
            # either seam, and avoid the crop-covered center.
            patches = [soil[top:bottom, x + dx - half_width:x + dx + half_width + 1]
                       for dx in (-offset, offset)]
            if all(patch.size and patch.mean() >= .78 for patch in patches):
                found.add((row, col))
                continue
            # When a leaning crop covers one shoulder, require four exposed
            # patches instead, on two disjoint bands of the same diamond.
            distal = round(.45 * layout.dx)
            narrow = max(2, round(.045 * layout.dx))
            bands = ((-.24, -.024), (0, .14))
            strips = [soil[y + round(low * layout.dy):y + round(high * layout.dy),
                          x + dx - narrow:x + dx + narrow + 1]
                      for low, high in bands for dx in (-distal, distal)]
            if all(strip.size and strip.mean() >= .75 for strip in strips):
                found.add((row, col))
        return found

    @staticmethod
    def bgr(image):
        """归一化到 VIRTUAL 尺寸的 BGR 帧。

        Gate 20A：最近 4 帧小容量缓存（见 _BgrFrameCache）。同一张截图会在
        garden_page / clear_garden_frame / checked_probe_point / plot_census 里被反复
        取帧，缓存命中后只做字节摘要校验 + 副本拷贝，不再重复 PIL LANCZOS 缩放。
        """
        return _BGR_CACHE.get(image, FarmVision._normalize_bgr)

    @staticmethod
    def _normalize_bgr(image):
        return cv2.cvtColor(np.asarray(image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)), cv2.COLOR_RGB2BGR)

    @staticmethod
    def clear_bgr_cache():
        _BGR_CACHE.clear()

    def bind_normalization_capture(self, image):
        """Memoize only this runner capture, never layout/recognition evidence.

        Keep the public class-level static converter and standalone instances
        unchanged. Exact RGB bytes guard against accidental PIL mutation; return
        copies so diagnostic drawing cannot alter subsequent recognizers.
        """
        self.clear_normalization_capture()
        self._normalization_image = image if image.mode == 'RGB' else None
        self.bgr = self._capture_bgr

    def clear_normalization_capture(self):
        self._normalization_image = None
        self._normalization_value = None

    def _capture_bgr(self, image):
        # Gate 20A：归一化缓存统一由 FarmVision.bgr 提供（容量 4、返回独立副本），
        # 这里不再维护第二份整帧像素快照，避免同帧双份内存与二次拷贝。
        return FarmVision.bgr(image)

    def load(self, filename):
        with Image.open(self.assets / filename) as image:
            return cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)

    @staticmethod
    def match(image, template):
        if image.shape[0] < template.shape[0] or image.shape[1] < template.shape[1]:
            return 0.0, (0, 0)
        _, score, _, pos = cv2.minMaxLoc(cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED))
        return score, pos

    def plots(self, image):
        grid = self.grid if self.grid is not None else self.detect_grid(image)
        return self.classify_plots(self.bgr(image), self.plot_points(image, grid))

    def classify_plots(self, frame, points):
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        output = []
        for x, y in points:
            patch = hsv[y-18:y+18, x-25:x+25]
            sprout_roi = frame[y-38:y+10, x-24:x+24]
            sprout_score, _ = self.match(sprout_roi, self.white_sprout)
            bud_roi = frame[y-74:y-20, x-24:x+24]
            bud_score, _ = self.match(bud_roi, self.white_bud)
            mature_roi = frame[y-110:y-20, x-42:x+42]
            mature_score, _ = self.match(mature_roi, self.white_mature)
            hue, saturation, value = cv2.split(patch)
            green = float(((hue >= 35) & (hue <= 95) & (saturation > 60) & (value > 40)).mean())
            brown = float(((hue < 28) & (saturation > 65) & (value > 35) & (value < 210)).mean())
            if sprout_score >= .78 or bud_score >= .78 or mature_score >= .82:
                state = 'plant'
            elif green < .12 and brown > .40:
                state = 'empty'
            elif green > .22:
                state = 'plant'
            else:
                state = 'unknown'
            output.append((state, (x, y)))
        # Compare unknowns with both recognized and unknown plants: an animated
        # frame may leave only one plot unresolved after the first pass.
        candidates = []
        for index, (state, (x, y)) in enumerate(output):
            if state == 'empty':
                continue
            roi = frame[y-55:y-8, x-22:x+22]
            if roi.shape[:2] == (47, 44) and float(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).std()) >= 20:
                candidates.append((index, roi))
        for index, roi in candidates:
            if output[index][0] != 'unknown':
                continue
            scores = [self.match(roi, other)[0]
                      for other_index, other in candidates if other_index != index]
            if scores and ((max(scores) >= .88 and sum(score >= .68 for score in scores) >= 3) or
                           (max(scores) >= .79 and sum(score >= .75 for score in scores) >= 3)):
                output[index] = ('plant', output[index][1])
                continue
            # Animation and perspective shift flowers a few pixels within
            # their plots. Match the center against a small local search area
            # on several other non-empty plots, never against empty soil.
            x, y = output[index][1]
            center = frame[y-50:y-13, x-18:x+18]
            if center.shape[:2] != (37, 36) or float(cv2.cvtColor(center, cv2.COLOR_BGR2GRAY).std()) < 20:
                continue
            shifted_scores = []
            for other_index, _ in candidates:
                if other_index == index:
                    continue
                ox, oy = output[other_index][1]
                area = frame[oy-55:oy-8, ox-23:ox+23]
                if area.shape[:2] == (47, 46):
                    shifted_scores.append(self.match(area, center)[0])
            if sum(score >= .88 for score in shifted_scores) >= 3:
                output[index] = ('plant', (x, y))
        return output
    def overlay_icon(self, frame, name):
        left, top, right, bottom = icons_api.REGIONS[name]
        template = getattr(self, name)
        score, (x, y) = self.match(frame[top:bottom, left:right], template)
        h, w = template.shape[:2]
        box = (x+left, y+top, x+left+w, y+top+h)
        return self.resolved_icon(frame, name, score, box, score >= icons_api.THRESHOLDS[name])

    @staticmethod
    def warm_patch_ratio(patch):
        """暖色（竹黄/棕）像素占比：跨主题篮子二次校验，拒绝冷色/背景误命中。"""
        if not isinstance(patch, np.ndarray) or patch.size == 0 or patch.ndim != 3:
            return 0.0
        try:
            blue, green, red = cv2.split(patch.astype(np.int16))
        except cv2.error:
            return 0.0
        warm = (red > 110) & (red - blue > 40) & (green > 55) & (red >= green - 10)
        return float(warm.mean())

    def themed_basket_position(self, frame):
        """Gate 20K-Hotfix4：雪景/换肤底部竹篮本体兜底定位（原整图模板未命中时调用）。

        只在底部安全 ROI 内搜索竹篮核心模板（模板居中裁掉 22px 外圈背景边距，56×56），
        颜色与灰度双通道取最高分，并要求命中区暖色占比达标；返回 (中心坐标, 分数, 方式)。
        """
        template = getattr(self, 'basket', None)
        if not isinstance(template, np.ndarray) or template.size == 0 or template.ndim != 3:
            return None
        height, width = template.shape[:2]
        inset = BASKET_THEME_CORE_INSET
        if height <= 2 * inset + 8 or width <= 2 * inset + 8:
            return None
        core = template[inset:height - inset, inset:width - inset]
        left, top, right, bottom = BASKET_THEME_ROI
        roi = frame[top:bottom, left:right]
        if (not isinstance(roi, np.ndarray) or roi.ndim != 3
                or roi.shape[0] < core.shape[0] or roi.shape[1] < core.shape[1]):
            return None
        best = None
        channels = (
            ('color', roi, core),
            ('gray', cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY),
             cv2.cvtColor(core, cv2.COLOR_BGR2GRAY)),
        )
        for mode, area, piece in channels:
            try:
                result = cv2.matchTemplate(area, piece, cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            _, score, _, location = cv2.minMaxLoc(result)
            if best is None or score > best[1]:
                best = (mode, float(score), location)
        if best is None or best[1] < BASKET_THEME_SCORE_MIN:
            return None
        mode, score, (x, y) = best
        x, y = int(x), int(y)
        patch = roi[y:y + core.shape[0], x:x + core.shape[1]]
        warm = self.warm_patch_ratio(patch)
        if warm < BASKET_THEME_WARM_MIN:
            return None
        cx = left + x + core.shape[1] // 2
        cy = top + y + core.shape[0] // 2
        box = (cx - width // 2, cy - height // 2, cx - width // 2 + width, cy - height // 2 + height)
        self.icon_evidence['basket_theme'] = dict(
            name='basket_theme', source='theme_core', mode=mode, score=score, box=box,
            roi=BASKET_THEME_ROI, threshold=BASKET_THEME_SCORE_MIN,
            warm_ratio=warm, accepted=True)
        return (cx, cy), score, mode

    def basket_position(self, image, *, normalized_frame=None):
        frame = self.bgr(image) if normalized_frame is None else normalized_frame
        score, box = self.overlay_icon(frame, 'basket')
        if self.icon_evidence['basket']['accepted']:
            return icons_api.center(box)
        themed = self.themed_basket_position(frame)
        return themed[0] if themed is not None else None

    def harvest_label_score(self, image):
        return self.overlay_icon(self.bgr(image), 'harvest_label')[0]

    def overlay_scores(self, image, *, normalized_frame=None):
        frame = self.bgr(image) if normalized_frame is None else normalized_frame
        basket, _ = self.overlay_icon(frame, 'basket')
        return basket, self.seedbar_score(frame)

    def seedbar_anchor(self, frame):
        # Only the top corner is independent of the harvested-amount badge.
        x, y = 80, 1620
        template = self.seedbar_top
        height, width = template.shape[:2]
        expected = (x, y, x+width, y+height)
        cached = self.positions.box('seedbar_top')
        for box, padding in ((cached or expected, 25), (expected, 85)):
            hit = locate_template(frame, template, around(box, padding, VIRTUAL), .80)
            if hit:
                score, found = hit
                dx, dy = found[0]-x, found[1]-y
                if -80 <= dx <= 62 and 0 <= 1620+dy < 1750+dy <= VIRTUAL[1]:
                    self.positions.save(seedbar_top=found)
                    return score, (dx, dy)
        return 0., (0, 0)

    def seedbar_offset(self, image):
        tray = self.saved_seedbar(self.bgr(image)) if self.seedbar_positions is not None else None
        if tray is not None:
            left, top, right, bottom = tray
            return (left + right) // 2 - 450, (top + bottom) // 2 - 1710
        bar = self.seedbar_box(image)
        if bar is None:
            return None
        left, top, right, _ = bar
        return (left + right) // 2 - 450, top - 1618

    @staticmethod
    def validated_seedbar(frame, saved, rejected=None):
        """A narrower single-bag card can match both borders of a real tray."""
        if saved is None:
            return None
        current = verified_tray(frame, saved)
        if current is None:
            return None
        if not tray_has_icon_row(frame, current):
            reason = '没有多个作物图标'
        elif current[2] - current[0] < .75 * (saved[2] - saved[0]):
            reason = '候选宽度相对缓存明显缩小'
        else:
            return current
        if rejected is not None:
            rejected.update(box=current, reason=reason)
        return None

    def saved_seedbar(self, frame, *, rejected=None):
        if self.seedbar_positions is None:
            return None
        for name in ('tray', 'runtime_tray'):
            current = self.validated_seedbar(frame, self.seedbar_positions.box(name), rejected)
            if current is not None:
                return current
        return None

    def remember_seedbar(self, image):
        """Save a geometry hint from the panel of a game-confirmed sow."""
        positions = self.seedbar_positions
        if positions is None or image.width >= image.height:
            return
        frame = self.bgr(image)
        if self.validated_seedbar(frame, positions.box('tray')) is not None:
            return
        previous = positions.box('runtime_tray')
        current = self.validated_seedbar(frame, previous)
        if current is None:
            _, detected = self._locate_seedbar(frame, full_box=True)
            current = self.validated_seedbar(frame, detected)
        if current is not None and (previous is None or any(abs(a-b) > 4 for a, b in zip(current, previous))):
            positions.save(runtime_tray=current)

    def seedbar_score(self, frame, *, use_cache=True):
        rejected = {}
        tray = self.saved_seedbar(frame, rejected=rejected) if use_cache else None
        if tray is not None:
            self.seedbar_evidence = dict(source='position_cache', score=None, box=tray)
            return 1.  # Internal sentinel; there is no template score for a verified box.
        top, (tx, ty) = self.match(frame[1620:1650, 80:140], self.seedbar_top)
        # The top corner can be covered by a partially visible seed.
        # The long upper border remains fixed while the contents scroll.
        gray = cv2.cvtColor(frame[1621:1630, 150:700], cv2.COLOR_BGR2GRAY).astype(np.float32)
        contrast = gray[4] - (gray[0] + gray[8]) / 2
        border = float(np.mean(contrast > 20))
        score = max(top, border)
        if score == top:
            x, y = tx+80, ty+1620
            box = (x, y, x+self.seedbar_top.shape[1], y+self.seedbar_top.shape[0])
            source = 'fixed_corner'
        else:
            box, source = (150, 1621, 700, 1630), 'long_border'
        if score < .72:
            paired_score, paired_box = self._locate_seedbar(frame, full_box=True)
            if paired_score > score:
                score, box, source = paired_score, paired_box, 'paired_borders'
            if score < .72 and use_cache and self.positions is not None and not rejected:
                anchor, (dx, dy) = self.seedbar_anchor(frame)
                if anchor > score:
                    x, y = 80+dx, 1620+dy
                    box = (x, y, x+self.seedbar_top.shape[1], y+self.seedbar_top.shape[0])
                    score, source = anchor, 'anchor_fallback'
        # A long line or fixed corner on the rejected card must not restore it.
        if rejected and score >= .72:
            paired_score, paired_box = self._locate_seedbar(frame, full_box=True)
            if paired_box is None or not tray_has_icon_row(frame, paired_box):
                score, box = 0., rejected['box']
            else:
                score, box, source = paired_score, paired_box, 'paired_borders'
        self.seedbar_evidence = dict(source=source, score=float(score), box=box, threshold=.72)
        if rejected:
            self.seedbar_evidence['cache_rejected'] = rejected
        return score

    def timer_tray_review(self, frame, visible, clock):
        """Call after seedbar_score on this frame. Never discard the stored calibration."""
        proof = getattr(self, 'seedbar_evidence', {})
        rejected = proof.get('cache_rejected')
        if clock < .80 or not (visible or rejected):
            return None
        # Rejected hints have already taken the independent current-frame path.
        # A positive cached hit is not an independent second vote for the tray.
        if proof.get('source') in ('position_cache', 'anchor_fallback'):
            uncached = self.seedbar_score(frame, use_cache=False)
        else:
            uncached = proof.get('score', 1. if visible else 0.)
        return dict(source='timer_recheck', clock_score=float(clock),
                    box=(rejected or proof).get('box'), tray_source=proof.get('source'),
                    uncached_score=float(uncached), cache_rejected=rejected,
                    tray_confirmed=bool(uncached >= .72))

    def seedbar_visible(self, image, *, normalized_frame=None):
        frame = self.bgr(image) if normalized_frame is None else normalized_frame
        return self.seedbar_score(frame) >= .72

    def seedbar_box(self, image):
        if image.width >= image.height:
            return None
        frame = self.bgr(image)
        tray = self.saved_seedbar(frame)
        return self.tray_icon_area(tray) if tray is not None else self._locate_seedbar(frame)[1]

    @staticmethod
    def tray_icon_area(tray):
        left, top, right, bottom = tray
        return left, top - 5, right, top - 5 + round((bottom - top) * 130 / 179)

    @staticmethod
    def _locate_seedbar(frame, *, full_box=False):
        # Match both borders over the same columns. Allow a small change in
        # their spacing and prefer the reference gap when candidates tie.
        first_row, reference_gap = 1510, 179
        gray = cv2.cvtColor(frame[1506:1874], cv2.COLOR_BGR2GRAY).astype(np.float32)
        edges = gray[4:-4] - (gray[:-8] + gray[8:]) / 2 > 12
        center = edges[:, 150:700]
        candidates = []
        for gap in sorted(range(reference_gap - 8, reference_gap + 9), key=lambda n: abs(n - reference_gap)):
            strength = (center[:-gap] & center[gap:]).mean(axis=1)
            for row in np.flatnonzero(strength >= .75):
                candidates.append((float(strength[row]), int(row), gap))
        if not candidates:
            return 0., None
        score, row, gap = max(candidates, key=lambda candidate: candidate[0])
        # Adjacent rows can belong to the same thick border. Reject distinct top or bottom candidates.
        for _, other_row, other_gap in candidates:
            if abs(other_row - row) > 7 or abs((other_row + other_gap) - (row + gap)) > 7:
                return 0., None
        columns = np.flatnonzero(edges[row] & edges[row + gap])
        left, right = np.percentile(columns, (1, 99)).astype(int)
        top = first_row + row
        if full_box:
            return score, (int(left), top, int(right) + 1, top + gap)
        return score, (int(left), top - 5, int(right) + 1, top + 125)

    def seed_position(self, image, template):
        self.seed_match_adapted = False
        self.seed_match_core = False
        self.seed_match_evidence = {}
        frame = self.bgr(image)
        tray = self.saved_seedbar(frame)
        bar = self.tray_icon_area(tray) if tray is not None else self._locate_seedbar(frame)[1]
        if bar is None:
            return None
        scales = (1.,)
        if tray is not None:
            width_ratio = (tray[2] - tray[0]) / 650
            height_ratio = (tray[3] - tray[1]) / 179
            factors = (.91, .96, 1., 1.04, 1.09)
            scales = (1., *((height_ratio * factor) for factor in factors),
                      *((width_ratio * factor, height_ratio * factor) for factor in factors))
        # Adjacent white and pink flowers can exceed .90 similarity.
        evidence = {}
        hit = locate_template(frame, template, bar, .95, scales, evidence=evidence)
        if hit is None and tray is None and not evidence.get('ambiguous'):
            # On a new device the directly measured border may be a few
            # percent narrower/wider than the screenshot that supplied the
            # reference icon. Keep the size search tied to this bar, and
            # do not lower the match threshold or guess a slot position.
            width_ratio = (bar[2] - bar[0]) / 650
            if .88 <= width_ratio <= 1.12:
                scales = tuple((width_ratio * factor, 1.) for factor in (.96, 1., 1.04)
                               if .88 <= width_ratio * factor <= 1.12)
                hit = locate_template(frame, template, bar, .95, scales, evidence=evidence)
                self.seed_match_adapted = hit is not None
        if hit is None:
            # Gate 20K-Hotfix5：原整图模板未命中（雪景/换肤后外圈底框变色）→ 核心花朵本体
            # 跨主题兜底；要求颜色一致 + 唯一性 margin，命中即首帧锁定，不再盲滑整条作物栏。
            core_hit = self._seed_core_match(frame, template, bar, scales)
            if core_hit is not None:
                score, box, detail = core_hit
                self.seed_match_core = True
                self.seed_match_evidence = dict(roi=bar, box=box, score=float(score),
                                                threshold=SEED_CORE_SCORE_MIN, core_match=True,
                                                **detail)
                return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
            candidate_score = evidence.get('score')
            self.seed_match_evidence = dict(roi=bar, threshold=.95, box=evidence.get('box'),
                                            score=float(candidate_score) if candidate_score is not None else None,
                                            ambiguous=bool(evidence.get('ambiguous')))
            return None
        score, (left, top, right, bottom) = hit
        self.seed_match_evidence = dict(roi=bar, box=(left, top, right, bottom), score=float(score), threshold=.95)
        return (left + right) // 2, (top + bottom) // 2

    def _seed_core_match(self, frame, template, bar, scales):
        """Gate 20K-Hotfix5：作物栏核心花朵本体颜色匹配（跨主题兜底）。

        只取模板中心（去 14px 外圈底框/边距）的不透明花冠，在图标行 ROI 内按既有尺度搜索；
        每处命中先过「高饱和区色相/饱和度一致」严格颜色校验，再要求与次优非重叠候选
        至少差 SEED_CORE_MARGIN_MIN，宁可不选也绝不选错相近作物。
        """
        if not isinstance(template, np.ndarray) or template.ndim != 3:
            return None
        height, width = template.shape[:2]
        inset = SEED_CORE_INSET
        if height <= 2 * inset + 8 or width <= 2 * inset + 8:
            return None
        core = template[inset:height - inset, inset:width - inset]
        try:
            left, top, right, bottom = (int(v) for v in bar)
        except (TypeError, ValueError):
            return None
        if left < 0 or top < 0 or right > frame.shape[1] or bottom > frame.shape[0] or right <= left:
            return None
        roi = frame[top:bottom, left:right]
        if not isinstance(roi, np.ndarray) or roi.ndim != 3 or roi.size == 0:
            return None
        candidates = list(scales) + [(1., 1.), (.96, .96), (1.04, 1.04), (.92, .92), (1.08, 1.08)]
        hits = []
        seen = set()
        for scale in candidates:
            factors = scale if isinstance(scale, tuple) else (scale, scale)
            key = (round(float(factors[0]), 3), round(float(factors[1]), 3))
            if key in seen:
                continue
            seen.add(key)
            try:
                piece = core if key == (1.0, 1.0) else cv2.resize(
                    core, None, fx=key[0], fy=key[1], interpolation=cv2.INTER_LINEAR)
            except cv2.error:
                continue
            piece_h, piece_w = piece.shape[:2]
            if piece_h > roi.shape[0] or piece_w > roi.shape[1]:
                continue
            try:
                scores = cv2.matchTemplate(roi, piece, cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            for _ in range(3):
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if score < SEED_CORE_SCORE_MIN:
                    break
                patch = roi[y:y + piece_h, x:x + piece_w]
                agree, hue_med = _seed_color_consistency(piece, patch)
                if agree >= SEED_CORE_COLOR_MIN and hue_med <= SEED_CORE_HUE_MED_MAX:
                    box = (x + left, y + top, x + left + piece_w, y + top + piece_h)
                    hits.append((float(score), box, (float(agree), float(hue_med))))
                scores[max(0, y - piece_h // 2):y + piece_h // 2 + 1,
                       max(0, x - piece_w // 2):x + piece_w // 2 + 1] = -1
        if not hits:
            return None
        hits.sort(key=lambda item: item[0], reverse=True)
        best = hits[0]
        best_cx = (best[1][0] + best[1][2]) / 2.0
        best_cy = (best[1][1] + best[1][3]) / 2.0
        for score, box, _color in hits[1:]:
            cx = (box[0] + box[2]) / 2.0
            cy = (box[1] + box[3]) / 2.0
            if (abs(cx - best_cx) <= core.shape[1] * .7
                    and abs(cy - best_cy) <= core.shape[0] * .7):
                continue
            if best[0] - score < SEED_CORE_MARGIN_MIN:
                return None
            break
        return best[0], best[1], dict(color_agreement=round(best[2][0], 3),
                                       hue_median=round(best[2][1], 2))

    def visibly_inconsistent_plants(self, image, plots):
        """Detect clearly different plants; this is a safeguard, not a crop classifier."""
        frame = self.bgr(image)
        patches = [(index, frame[y-36:y+4, x-18:x+18])
                   for index, (state, (x, y)) in enumerate(plots) if state == 'plant']
        if len(patches) < 3:
            return []
        inconsistent = []
        for index, current in patches:
            scores = [self.match(current, other)[0] for other_index, other in patches if other_index != index]
            if scores and max(scores) < .25:
                inconsistent.append(index + 1)
        return inconsistent

def _maturity_bubble_evidence(vision, image):
    """成熟气泡的「可收获」标签模板证据：返回 (铲子按钮坐标, 匹配分)。

    「可收获」标签模板框实测：Mate 80 诊断图（farm_popup.png）上标签框
    (468,987,546,1018)，铲子圆钮中心约 (580,998)，即相对标签右边缘 +34px、
    垂直中心 -4px。匹配分不足 0.85 时按钮坐标返回 None，宁可重试也不乱点。
    """
    locate = getattr(vision, 'overlay_icon', None)
    if not callable(locate):
        return None, 0.0
    try:
        frame = vision.bgr(image)
        score, box = locate(frame, 'harvest_label')
    except Exception:  # noqa: BLE001 - 识别异常按未确认处理
        return None, 0.0
    score = float(score or 0.0)
    if box is None or score < .85:
        return None, score
    x = int(box[2] + 34)
    y = int((box[1] + box[3]) // 2 - 4)
    if not (0 <= x < VIRTUAL[0] and 0 <= y < VIRTUAL[1]):
        return None, score
    return (x, y), score


class FarmRunner:
    def __init__(self, device, assets, data, crop_name, minutes, seed_template, stop, log,
                 click_interval=BATCH_CLICK_INTERVAL, auto_open=False, device_batch=False,
                 friend_harvest=False, overlay_when_star_closed=False,
                 friend_interval_ms=100, settings_provider=None, grid_model_beta=False, slow_mode=False,
                 *, seedbar_scroll_speed=SEEDBAR_SCROLL_SPEED,
                 local_seedbar_model=False, local_model_diagnostics=False,
                 owner_user_id=0):
        self.device = device
        # Gate 18B：自动采集样本归属用户 + L2/L3 运行态（不跨轮留存）
        self.owner_user_id = int(owner_user_id or 0)
        self._l2_seed_candidate = None
        # Gate 20K-Hotfix5：L2 刚定位点的局部图标裁片缓存（未翻页复核用，关闭/翻页即清）
        self._l2_seed_anchor = None
        self._l2_recheck_logged = False
        self._l2_attempts = 0
        self._l2_vlm_at = 0.0
        self._tray_vlm_at = 0.0
        # Gate 19C：控件缺失/失配自愈运行态（独立 VLM 冷却 + 待复核候选暂存）
        self._ui_vlm_at = 0.0
        self._ui_heal = {}
        self.vision = FarmVision(assets)
        self.data = Path(data)
        self.vision.icons = icons_api.IconLibrary(self.data, device)
        self.crop_name = crop_name
        self.minutes = minutes
        self.custom_name = ''
        self.seed_template_path = str(seed_template or '')
        self.seed_template = None
        if Path(seed_template).is_file():
            with Image.open(seed_template) as image:
                self.seed_template = cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)
        # Gate 9B：运行中途热切换作物（不打断地里生长中的旧作物，空地播种前生效）
        self._pending_crop_target = None
        self._pending_crop_logged = None
        self._confirmed_seed = None
        self._tray_conflict_streak = 0
        self._crop_refresh_hook = None
        self.stop = stop
        self.log = log
        if not .05 <= click_interval <= 3:
            raise ValueError('点击间隔必须在 0.05 至 3 秒之间。')
        self.click_interval = click_interval
        self.device_batch = device_batch
        self.auto_open = auto_open
        self.overlay_when_star_closed = overlay_when_star_closed
        self.friend_harvest = friend_harvest
        if not 50 <= friend_interval_ms <= 3000:
            raise ValueError('好友采集点击间隔必须为 50 至 3000 毫秒。')
        self.friend_interval_ms = friend_interval_ms
        self.seedbar_scroll_speed = seedbar_scroll_speed
        self.local_seedbar_model = local_seedbar_model
        self.local_model_diagnostics = local_model_diagnostics
        self.seedbar_model_attempted = False
        self.device_seed = (None, None, None)
        self.settings_provider = settings_provider
        self.grid_model_beta = grid_model_beta
        self.slow_mode = slow_mode
        self.last_image = None
        self.last_capture_started = None
        self.retry_soon = False
        self.observed_maturity_at = None
        # 区分「真实成熟时间」与「2 秒后复查」占位值：两者语义不同，
        # 共用一个字段会让播种批次误把占位值当成熟时间（熄屏等待进不去）。
        self.maturity_placeholder = False
        self.confirmed_countdown_frame = None
        self.confirmed_harvest_frame = None
        self.pending_phase = None
        self._pending_batch_recenter_grid = None
        self.confirmed_seedbar_response = None
        self.phase = 'idle'
        self.verify_pending_after_reconnect = False
        self.last_click = None
        # Gate 18C：异构地块台账运行态（默认影子观察，不改变任何既有动作）
        self._ledger = None
        self._ledger_plan = None
        self._ledger_mode = 'off'
        self._ledger_probe_cell = None
        self._ledger_convergence_logged = False
        # Gate 18C-Hotfix：抽查目标子集 / 异构成熟子批 / 补种目标格
        self._probe_target_cells = None
        self._hetero_target_cells = None
        self._replant_target_cells = None
        self._last_probe_cell = None
        self._supplement_mature_found = None
        # Gate 20A：前台包名短周期缓存（TTL 10 秒）+ 抽查流程固定标记
        self._foreground_cache = None
        self._foreground_pinned = False

    # ---------------------------------------------------------------- Gate 20A：前台缓存
    def invalidate_foreground_cache(self):
        """进园/切前台/异常恢复时主动失效，不沿用切换前的旧前台判定。"""
        self._foreground_cache = None

    def refresh_foreground_bundles(self):
        """强制失效后重新查询前台包名（仅用于进园/启动/回园等切换动作之后）。"""
        self.invalidate_foreground_cache()
        return self.foreground_bundles()

    def foreground_bundles(self):
        """当前前台应用包名（Gate 20A：短周期缓存）。

        真机上每次 foreground_bundles() 都要 `uitest dumpLayout` + `file recv`（最长 30 秒
        超时），抽查紧循环里反复调用能把单帧拖到 31 秒。这里缓存 10 秒；失败结果只缓存
        2 秒，避免锁屏/弹窗时连续重试把主流程拖死。抽查流程内再用 foreground_cache_pin()
        固定一次判定，同一流程最多触发一次 dumpLayout。
        """
        cache = getattr(self, '_foreground_cache', None)
        now = time.monotonic()
        pinned = bool(getattr(self, '_foreground_pinned', False))
        if cache is not None:
            value, at, ttl, error = cache
            if pinned or now - at < ttl:
                if error is not None:
                    kind, args = error
                    raise kind(*args)
                return set(value)
        try:
            bundles = frozenset(self.device.foreground_bundles())
        except Exception as exc:
            self._foreground_cache = (None, now, FOREGROUND_ERROR_TTL,
                                      (type(exc), exc.args))
            raise
        self._foreground_cache = (bundles, now, FOREGROUND_CACHE_TTL, None)
        return set(bundles)

    @contextmanager
    def foreground_cache_pin(self):
        """抽查流程内固定前台判定（同一流程最多一次 dumpLayout，不随 TTL 过期）。"""
        previous = getattr(self, '_foreground_pinned', False)
        self._foreground_pinned = True
        try:
            yield
        finally:
            self._foreground_pinned = previous

    def navigation(self, frame, name):
        template = getattr(self.vision, name)
        score, location = self.vision.match(frame, template)
        if isinstance(self.vision, FarmVision):
            return self.vision.navigation(frame, name, score, location)
        if score >= .88:
            x, y = location
            return score, (x + template.shape[1]//2, y + template.shape[0]//2)
        return score, None

    # ---------------------------------------------------------------- Gate 19C：控件缺失自愈
    def heal_ui_control(self, image, category, name, *, verified=False, second_frame=None):
        """控件模板缺失/连续失配时：OCR → VLM 轻量定位（仅失败路径触发，不拖慢正常匹配）。

        Gate 20K-Hotfix：进入 OCR/VLM 之前先查 5 分钟短时自愈缓存 —— 同一控件刚被 VLM
        定位成功（即便暂未取得正向回执入库）后，VLM 进入 101 秒冷却期间再次查找必须直接
        复用坐标，避免重复 OCR 乱码 + 冷却降级导致 GardenReturnRequired。
        """
        cached = self.cached_ui_heal(category, name)
        if isinstance(cached, dict) and cached.get('point'):
            point = tuple(int(v) for v in cached['point'][:2])
            self.log(f"控件自愈『{cached.get('label') or name}』命中 5 分钟内复用缓存 "
                     f"{point}（来源 {cached.get('source') or 'cache'}），本次不再触发 OCR/VLM。")
            return {
                'category': category, 'name': name,
                'label': str(cached.get('label') or name),
                'source': str(cached.get('source') or 'cache'),
                'point': point, 'similarity': float(cached.get('similarity') or 0.0),
                'box': None, 'text': '', 'ref': None, 'cached': True,
                'verified': False, 'committed': None,
            }
        try:
            from ..services import sample_autolearn as _learn
            result = _learn.heal_missing_control(
                self, image, category, name, verified=verified, second_frame=second_frame,
                log=self.log)
        except Exception as exc:  # noqa: BLE001 - 自愈异常不影响原有报错/兜底路径
            self.log(f'控件自愈定位跳过（忽略）：{type(exc).__name__}: {exc}')
            return None
        self.remember_ui_heal(category, name, result)
        return result

    # ---------------------------------------------------------------- Gate 20K：导航自愈结果复用
    def remember_ui_heal(self, category, name, result):
        """记录本轮 OCR/VLM 已定位到的控件坐标，供同轮复位链路（reset_garden）直接复用。"""
        if not isinstance(result, dict) or not result.get('point'):
            return
        try:
            point = tuple(int(round(float(v))) for v in result['point'][:2])
        except (TypeError, ValueError):
            return
        cache = getattr(self, '_control_heal_cache', None)
        if not isinstance(cache, dict):
            cache = {}
            try:
                self._control_heal_cache = cache
            except Exception:  # noqa: BLE001
                return
        cache[(str(category), str(name))] = {
            'point': point, 'at': time.monotonic(),
            'source': str(result.get('source') or ''),
            'label': str(result.get('label') or name),
            'similarity': float(result.get('similarity') or 0.0),
        }

    def cached_ui_heal(self, category, name, *, max_age=NAV_HEAL_REUSE_SECONDS):
        """取最近一次 OCR/VLM 自愈定位（默认 5 分钟内有效）。"""
        cache = getattr(self, '_control_heal_cache', None)
        if not isinstance(cache, dict):
            return None
        entry = cache.get((str(category), str(name)))
        if not isinstance(entry, dict):
            return None
        if time.monotonic() - float(entry.get('at') or 0.0) > float(max_age):
            return None
        return entry

    def _recover_navigation_point(self, image, frame, name, score):
        """Gate 20K：静态模板失配时，复用 OCR/VLM 自愈定位或中心裁剪灰度兜底。

        返回 (point, score)；仍不可用返回 (None, score)。
        """
        cached = self.cached_ui_heal('global_ui', name)
        if cached is not None:
            how = 'OCR 找字' if cached.get('source') == 'ocr' else '云端视觉模型'
            self.log(f"「{cached.get('label') or name}」静态模板失配（{score:.2f}），"
                     f"复用本轮{how}自愈定位 {cached['point']} 继续复位。")
            return cached['point'], max(float(score), float(cached.get('similarity') or 0.0))
        healed = None
        if isinstance(image, Image.Image):
            heal = getattr(self, 'heal_ui_control', None)
            if callable(heal):
                try:
                    healed = heal(image, 'global_ui', name)
                except Exception:  # noqa: BLE001 - 自愈失败回退中心裁剪匹配
                    healed = None
        if isinstance(healed, dict) and healed.get('point'):
            point = tuple(int(round(float(v))) for v in healed['point'][:2])
            how = 'OCR 找字' if healed.get('source') == 'ocr' else '云端视觉模型'
            self.log(f"「{healed.get('label') or name}」静态模板失配（{score:.2f}），"
                     f"已用{how}自愈定位 {point} 继续复位。")
            return point, max(float(score), float(healed.get('similarity') or 0.0))
        vision = getattr(self, 'vision', None)
        if vision is not None and callable(getattr(vision, '_center_cropped_navigation', None)):
            try:
                hit = vision._center_cropped_navigation(frame, name)
            except Exception:  # noqa: BLE001
                hit = None
            if hit:
                payload = hit[1]
                if isinstance(payload, (tuple, list)) and len(payload) == 4:
                    point = ((payload[0] + payload[2]) // 2, (payload[1] + payload[3]) // 2)
                else:
                    point = tuple(int(v) for v in payload[:2])
                return point, max(float(score), float(hit[0]))
        return None, score

    def confirm_ui_heal(self, category, name, *, verified=True):
        """后续动作正向回执成立后，把暂存的自愈候选裁剪入库（未通过则丢弃）。"""
        try:
            from ..services import sample_autolearn as _learn
            return _learn.heal_confirm(self, category, name, verified=verified, log=self.log)
        except Exception as exc:  # noqa: BLE001
            self.log(f'控件自愈入库跳过（忽略）：{type(exc).__name__}: {exc}')
            return None

    def _confirm_page_heals(self, page_result, image):
        pending = getattr(self, '_ui_heal', None)
        if not isinstance(pending, dict) or not pending:
            return
        page = page_result[0] if page_result else None
        mapping = {'go_space': 'garden', 'return_garden': 'space'}
        for (category, name), (frame, _candidate) in list(pending.items()):
            if frame is image or mapping.get(name) != page:
                continue
            self.confirm_ui_heal(category, name)

    # ---------------------------------------------------------------- Gate 18C：异构地块台账
    def _ledger_policy(self):
        try:
            from ..services import sample_registry
            policy = sample_registry.get_policy()
            mode = str(policy.get("hetero_ledger_mode") or "shadow").strip().lower()
            if mode not in ("off", "shadow", "active"):
                mode = "shadow"
            minutes = policy.get("hetero_convergence_minutes", 15)
            # Gate 21K：唯一配置源 = 用户策略批次进度对齐（/app/farm 运行选项）；
            # 有用户上下文时以 user_planting_policy 为准，缺失时保留旧系统设置兼容回退。
            uid = int(getattr(self, "owner_user_id", 0) or 0)
            if uid > 0:
                try:
                    from ..services import planting_policy

                    minutes = planting_policy.convergence_window_minutes(uid)
                except Exception:  # noqa: BLE001 - 用户策略不可读回落旧配置
                    pass
            try:
                minutes = int(minutes)
            except (TypeError, ValueError):
                minutes = 15
            if getattr(self, "_force_ledger_off", False):
                # Gate 20G：蓝图异常自动降级经典兜底时强制纯单批，杜绝 shadow 暗中点击
                mode = "off"
            return mode, max(0, min(120, minutes))
        except Exception:  # noqa: BLE001 - 策略读取失败按关闭处理，绝不影响种植
            return "off", 15

    def _ledger_identity(self):
        fingerprint = ""
        try:
            identity = self.daily_grid_identity() or {}
            fingerprint = str(identity.get("fingerprint") or "")
        except Exception:  # noqa: BLE001
            fingerprint = ""
        if not fingerprint:
            fingerprint = str(getattr(getattr(self, "device", None), "verified_fingerprint", "") or "")[:16]
        return fingerprint or "default"

    def _ledger_feature_states(self, image):
        """单帧视觉分群特征（0 额外截图）：优先使用外部注入的分群结果（便于离线仿真/测试）。

        Gate 18C-Hotfix：不再直接信任 classify_plots 的 empty/plant 二值结论（它会把成熟
        金花判成空地），改为逐格提取绝对视觉特征（plot_visual_feature）再交给
        plot_ledger.classify_visual_feature 分群；classify_plots 仅作为非真实视觉时的回退。
        """
        injected = getattr(self, "_ledger_states", None)
        grid = [tuple(point) for point in (getattr(self.vision, "grid", None) or [])]
        if isinstance(injected, dict) and injected:
            return grid, {str(key): value for key, value in injected.items()}
        if not grid or not isinstance(self.vision, FarmVision):
            return grid, {}
        try:
            frame = self.vision.bgr(image)
            points = self.vision.plot_points(image, grid)
        except Exception:  # noqa: BLE001 - 分群失败按未知处理
            return grid, {}
        features: dict[str, dict[str, object]] = {}
        for cell, point in zip(grid, points):
            key = f"{int(cell[0])},{int(cell[1])}"
            try:
                feature = plot_visual_feature(frame, point)
            except Exception:  # noqa: BLE001 - 单格异常按未知处理
                feature = {}
            features[key] = feature
        return grid, features

    def observe_plot_ledger(self, image, *, now=None):
        """Gate 18C：每轮进园首帧维护异构地块台账；shadow 只打对账日志，active 接管调度。"""
        mode, convergence_minutes = self._ledger_policy()
        self._ledger_mode = mode
        if mode == "off":
            self._ledger = None
            self._ledger_plan = None
            self._ledger_probe_cell = None
            return None
        from . import plot_ledger as ledger_mod

        grid, features = self._ledger_feature_states(image)
        if not grid:
            return None
        stamp = int(time.time() if now is None else now)
        fingerprint = self._ledger_identity()
        path = ledger_mod.ledger_path(getattr(self, "data", "."), getattr(self, "owner_user_id", 0), fingerprint)
        ledger = ledger_mod.PlotLedger(path, fingerprint, now=stamp)
        ledger.ensure_grid(grid, fingerprint=fingerprint, now=stamp)
        pruned = ledger.prune_to_grid(grid)
        if pruned:
            self.log(f"地块台账收敛：已移除 {len(pruned)} 个不在当前网格内的幽灵槽位。")
        # Gate 20B-Hotfix：清空 maturity_at <= now 的过期僵尸时间戳与空批次（不参与本轮分群/调度）
        cleared = ledger.prune_expired_timestamps(now=stamp)
        if cleared.get("slots") or cleared.get("batches"):
            self.log(f"[台账清理] 已清理过期僵尸倒计时：槽位 {len(cleared.get('slots') or [])} 个 / "
                     f"批次 {len(cleared.get('batches') or [])} 个（<= now）。")
        groups = ledger_mod.group_features(grid, features)
        for group in groups:
            if group["state"] not in ("empty", "mature"):
                continue
            for key in group["cells"]:
                existing = ledger.slots.get(key) or {}
                if group["state"] == "empty":
                    ledger.set_slot(key, "empty", source="visual", now=stamp)
                else:
                    ledger.set_slot(
                        key, "mature", crop=str(existing.get("crop") or self.crop_name),
                        planted_at=int(existing.get("planted_at") or 0),
                        maturity_at=int(existing.get("maturity_at") or stamp),
                        batch_id=str(existing.get("batch_id") or ""), source="visual", now=stamp)
        plan = ledger_mod.plan_cycle(
            ledger, groups, crop_name=str(getattr(self, "crop_name", "") or ""),
            total_minutes=float(getattr(self, "minutes", 0) or 0), now=stamp,
            convergence_minutes=convergence_minutes, mode=mode)
        ledger.save()
        self._ledger = ledger
        self._ledger_plan = plan
        self._ledger_convergence_logged = False
        self._ledger_probe_cell = plan["probe_cells"][0] if plan.get("probe_cells") else None
        if mode == "shadow":
            self.log(ledger_mod.shadow_log_line(plan))
        else:
            self.log(f"[台账接管] 识别 {plan['batch_count']} 批次 / 建议动作：{plan['summary']}")
        return plan

    def _safe_observe_ledger(self, image):
        try:
            return self.observe_plot_ledger(image)
        except Exception as exc:  # noqa: BLE001 - 台账异常绝不影响正常种植
            self.log(f"地块台账观察跳过（忽略）：{type(exc).__name__}: {exc}")
            return None

    def _ledger_active(self):
        return getattr(self, "_ledger_mode", "off") == "active" and getattr(self, "_ledger_plan", None) is not None

    def _ledger_defer_replant(self):
        """齐步收敛：active 模式下剩余批次 ≤ 窗口时暂不零散补种（返回 True 表示已阻断补种）。

        Gate 18C-Hotfix2：代表格复核/收获后台账新增了更精确的批次时间线，这里实时重算 ——
        若仍有 growing 批次将在合并窗口内成熟（如剩余白花苞 465 秒 ≤ 15 分钟），
        即使首帧计划未判定收敛，本次也暂不零散补种，待整盘成熟后统一满种。
        """
        if not self._ledger_active():
            return False
        plan = getattr(self, "_ledger_plan", None) or {}
        wait_seconds = plan.get("convergence_wait_seconds")
        defer = bool(plan.get("defer_replant"))
        ledger = getattr(self, "_ledger", None)
        try:
            window_minutes = self._ledger_policy()[1]
        except Exception:  # noqa: BLE001
            window_minutes = 15
        window_seconds = int(window_minutes) * 60
        if ledger is not None and window_seconds > 0:
            deadline = ledger.next_maturity_deadline()
            if deadline:
                remaining = max(0, int(deadline - time.time()))
                if remaining <= window_seconds:
                    defer = True
                    wait_seconds = remaining if wait_seconds in (None, 0) else min(
                        int(wait_seconds), remaining)
        if not defer:
            return False
        from . import plot_ledger as ledger_mod
        if not getattr(self, "_ledger_convergence_logged", False):
            self.log(ledger_mod.convergence_message(
                wait_seconds or 0, window_minutes, plan.get("total_cells") or 0))
            self._ledger_convergence_logged = True
        return True

    def _ledger_mark_harvested(self, count=None):
        if getattr(self, "_ledger", None) is None:
            return
        try:
            plan = getattr(self, "_ledger_plan", None) or {}
            target = getattr(self, "_hetero_target_cells", None)
            cells = ([f"{int(c[0])},{int(c[1])}" for c in target] if target
                     else list(plan.get("harvest_cells") or []))
            if count is not None and count > 0:
                cells = cells[:int(count)]
            if cells:
                self._ledger.mark_harvested(cells)
                self._ledger.save()
        except Exception as exc:  # noqa: BLE001
            self.log(f"地块台账收获回写跳过（忽略）：{type(exc).__name__}: {exc}")

    def _ledger_mark_replanted(self, count):
        if getattr(self, "_ledger", None) is None:
            return
        try:
            plan = getattr(self, "_ledger_plan", None) or {}
            target = getattr(self, "_replant_target_cells", None)
            cells = []
            if target:
                cells = [f"{int(c[0])},{int(c[1])}" for c in target]
            if not cells:
                cells = list(plan.get("replant_cells") or [])
            if not cells:
                cells = [f"{int(r)},{int(c)}" for r, c in (getattr(self.vision, "grid", None) or [])[:int(count)]]
            if count is not None and count > 0:
                cells = cells[:int(count)]
            self._ledger.mark_replanted(cells, crop=str(getattr(self, "crop_name", "") or ""),
                                       total_minutes=float(getattr(self, "minutes", 0) or 0))
            self._ledger.save()
        except Exception as exc:  # noqa: BLE001
            self.log(f"地块台账补种回写跳过（忽略）：{type(exc).__name__}: {exc}")

    def ledger_next_check_seconds(self, default_seconds):
        """Gate 18C：active 模式按最小堆 next_maturity_deadline 提前唤醒（多批次分时成熟）。"""
        if getattr(self, "_ledger_mode", "off") != "active":
            return default_seconds
        plan = getattr(self, "_ledger_plan", None) or {}
        deadline = plan.get("next_deadline")
        if not deadline:
            return default_seconds
        wait = max(2, int(deadline - time.time()) + 2)
        if wait < default_seconds:
            self.log(f"地块台账最小堆唤醒：最早批次将在 {int(max(0, int(deadline) - int(time.time())))} 秒后成熟，提前于默认等待 {default_seconds} 秒。")
            return wait
        return default_seconds

    # ---------------------------------------------------------------- Gate 18C-Hotfix：异构代表格复核
    @staticmethod
    def _cell_key(value):
        if isinstance(value, (tuple, list)) and len(value) >= 2:
            return (int(value[0]), int(value[1]))
        try:
            row, col = str(value).split(",", 1)
            return (int(row), int(col))
        except (TypeError, ValueError):
            return None

    def _hetero_mature_from_hit(self, cell, basket, frame):
        """把一次命中 mature 的回执换算成「同视觉特征成熟子批」的格集合。"""
        target = self._cell_key(cell)
        plan = getattr(self, "_ledger_plan", None) or {}
        groups = [group for group in (plan.get("groups") or []) if group.get("cells")]
        groups.sort(key=lambda item: 0 if str(item.get("state") or "") == "mature" else 1)
        for group in groups:
            keys = [self._cell_key(item) for item in (group.get("cells") or [])]
            keys = [key for key in keys if key is not None]
            if target in keys:
                return keys
        return [target] if target else []

    def sync_ledger_deadline(self):
        """Gate 18C-Hotfix：把台账最小堆最早成熟时间合并进 observed_maturity_at（按最早批次休眠）。

        Gate 20B-Hotfix：只采纳 maturity_at > now 的未来时间戳；顺手清空 maturity_at <= now
        的僵尸槽位/批次（绝不允许 -20355s 类过期值覆盖本轮实测的正常倒计时）。
        """
        ledger = getattr(self, "_ledger", None)
        if ledger is None:
            return None
        try:
            now = time.time()
            cleared = ledger.prune_expired_timestamps(now=int(now))
            if cleared.get("slots") or cleared.get("batches"):
                ledger.save()
                self.log(f"[台账清理] 已清理过期僵尸倒计时：槽位 {len(cleared.get('slots') or [])} 个 / "
                         f"批次 {len(cleared.get('batches') or [])} 个（<= now，不参与调度）。")
            deadline = ledger.next_maturity_deadline(now=int(now))
        except Exception:  # noqa: BLE001
            return None
        if not deadline or deadline <= now:
            return None
        plan = getattr(self, "_ledger_plan", None)
        if isinstance(plan, dict):
            plan["next_deadline"] = deadline
        current = getattr(self, "observed_maturity_at", None)
        try:
            self.observed_maturity_at = (float(deadline) if current is None
                                         else min(float(current), float(deadline)))
        except (TypeError, ValueError):
            self.observed_maturity_at = float(deadline)
        return deadline

    def note_ledger_probe(self, cell, state, remaining=None):
        """Gate 18C-Hotfix：主抽查回执写入台账（把状态/剩余时间推进到同群全部格子）。"""
        ledger = getattr(self, "_ledger", None)
        key = self._cell_key(cell)
        if ledger is None or key is None:
            return
        try:
            plan = getattr(self, "_ledger_plan", None) or {}
            group_cells = None
            for group in plan.get("groups") or []:
                keys = [self._cell_key(item) for item in (group.get("cells") or [])]
                if key in keys:
                    group_cells = [item for item in keys if item is not None]
                    break
            ledger.observe_probe(
                key, state=state, remaining_seconds=remaining,
                crop=str(getattr(self, "crop_name", "") or ""),
                total_minutes=float(getattr(self, "minutes", 0) or 0),
                group_cells=group_cells or [key])
            ledger.save()
            self.sync_ledger_deadline()
        except Exception as exc:  # noqa: BLE001 - 台账写入失败不影响主流程
            self.log(f"台账主抽查回写跳过（忽略）：{type(exc).__name__}: {exc}")

    HETERO_PROBE_MAX = 4  # Gate 18C-Hotfix2：代表格抽查总上限（含主抽查 1 次），覆盖 3+ 异质群

    def hetero_probe_groups(self, image, *, probed_state="growing", probed_cell=None):
        """Gate 18C-Hotfix2：3+ 视觉群全代表格复核 + 退出前关闭残留面板。

        · 排序：**高亮花冠群（mature）优先 → 群内格子数降序**，12 块成熟金花这类主力群
          永远先被抽查，不再被 2 次点击上限截断漏收；
        · 上限：总抽查次数 ≤ `min(len(groups), 4)`（主抽查的群不再重复点）；
          命中首个 mature 群立即返回定向收种，否则把 ≤4 群剩余时间全部写入台账并取 min 休眠；
        · 收尾：每次点击代表格后若读到 growing/empty 面板仍打开，返回前统一关闭并确认回到
          花园画面（避免订单巡检撞上残留倒计时面板触发 OrderViewUnavailable）。
        """
        mode = getattr(self, "_ledger_mode", "off")
        if mode == "off":
            return None
        plan = getattr(self, "_ledger_plan", None) or {}
        groups = [group for group in (plan.get("groups") or []) if group.get("cells")]
        if len(groups) < 2:
            return None
        grid = [tuple(item) for item in (getattr(self.vision, "grid", None) or [])]
        if not grid:
            return None
        def group_rank(group):
            cells = group.get("cells") or []
            return (0 if str(group.get("state") or "") == "mature" else 1, -len(cells))
        groups = sorted(groups, key=group_rank)
        probed_key = self._cell_key(probed_cell)
        ledger = getattr(self, "_ledger", None)
        mature_cells = []
        basket = None
        frame = image
        total_budget = max(1, min(len(groups), self.HETERO_PROBE_MAX))
        extra_budget = max(0, total_budget - 1)  # 主抽查已覆盖 1 个群
        extra_probes = 0
        probed_keys: set[tuple[int, int]] = {probed_key} if probed_key else set()
        need_close = False
        try:
            for group in groups:
                cells = [self._cell_key(item) for item in (group.get("cells") or [])]
                cells = [cell for cell in cells if cell is not None]
                if not cells or probed_key in cells:
                    continue
                if extra_probes >= extra_budget:
                    break
                rep = next((cell for cell in cells if cell not in probed_keys), None)
                if rep is None:
                    continue
                extra_probes += 1
                probed_keys.add(rep)
                try:
                    index = grid.index(rep)
                except ValueError:
                    continue
                try:
                    points = self.probe_points(frame)
                    state, response, response_basket = self.probe_plot(
                        points, index, "异构代表格复核", "inspect")
                except PlotResponseUnconfirmed:
                    continue
                except FarmStopped:
                    raise
                except Exception as exc:  # noqa: BLE001 - 复核失败不影响主流程
                    self.log(f"异构代表格复核异常（忽略）：{type(exc).__name__}: {exc}")
                    continue
                if response is not None:
                    frame = response
                if ledger is not None:
                    try:
                        ledger.observe_probe(
                            rep, state=state,
                            remaining_seconds=getattr(self, "_last_probe_remaining", None),
                            crop=str(getattr(self, "crop_name", "") or ""),
                            total_minutes=float(getattr(self, "minutes", 0) or 0),
                            group_cells=cells)
                        ledger.save()
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"异构台账回写跳过（忽略）：{type(exc).__name__}: {exc}")
                if state == "mature":
                    mature_cells = list(cells)
                    basket = response_basket
                    need_close = False  # 保留收获篮面板供后续收获点击
                    self.log(f"异构代表格复核：第 {index + 1} 块命中收获篮（成熟），"
                             f"同视觉特征成熟子批 {len(cells)} 格，立即定向收获。")
                    break
                need_close = True
                if state == "growing":
                    remaining = getattr(self, "_last_probe_remaining", None)
                    detail = f"剩余 {int(remaining)} 秒" if isinstance(remaining, (int, float)) else "未读到倒计时"
                    self.log(f"异构代表格复核：第 {index + 1} 块仍在生长（{detail}），该群 {len(cells)} 格保持不动。")
                elif state == "empty":
                    self.log(f"异构代表格复核：第 {index + 1} 块为空地，该群 {len(cells)} 格可补种。")
        finally:
            # Gate 18C-Hotfix2：退出前统一关闭残留倒计时/作物栏面板，避免订单巡检撞遮挡
            if need_close and frame is not None:
                closed = False
                try:
                    self.finish_countdown(frame)
                    closed = True
                except FarmStopped:
                    raise
                except Exception as exc:  # noqa: BLE001 - 关闭失败再兜底一次
                    self.log(f"异构代表格复核面板关闭失败（{type(exc).__name__}: {exc}），尝试兜底关闭。")
                if not closed:
                    try:
                        self._supplement_panel_cleanup(frame, label='异构代表格复核')
                        closed = True
                    except FarmStopped:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"异构代表格复核兜底关闭失败（忽略）：{type(exc).__name__}: {exc}")
                if closed:
                    self.log("异构代表格复核已关闭残留面板并确认回到花园画面。")
        # 最小堆：本轮结束按所有 growing 批次的最早成熟时间休眠
        try:
            if ledger is not None:
                ledger.save()
            self.sync_ledger_deadline()
        except Exception as exc:  # noqa: BLE001
            self.log(f"异构最早成熟时间合并跳过（忽略）：{type(exc).__name__}: {exc}")
        if not mature_cells:
            return None
        if mode != "active":
            self.log(f"[异构兜底] 主抽查为{probed_state}，但代表格命中成熟（收获篮），"
                     f"仅收获同视觉特征成熟子批 {len(mature_cells)} 格，其余地块保持不动。")
        else:
            self.log(f"异构核查闭环：仅收获成熟子批 {len(mature_cells)} 格，其余生长中地块保持不动。")
        return {"mature_cells": mature_cells, "basket": basket, "frame": frame,
                "matched": True}

    # ---------------------------------------------------------------- Gate 19C：成长阶段自动采集
    def observe_crop_stage(self, frame, point, state, remaining=None):
        """复用本轮已有干净花园帧采集 crop_stage 样本（0 额外截图 / 0 额外 API）。"""
        if frame is None or point is None:
            return
        try:
            from ..services import sample_autolearn as _learn
            _learn.observe_crop_stage(self, frame, point, state=state,
                                      remaining_seconds=remaining, log=self.log)
        except Exception as exc:  # noqa: BLE001 - 采集异常绝不影响正常种植
            self.log(f'成长阶段自动采集跳过（忽略）：{type(exc).__name__}: {exc}')

    def _verified_garden_shortcut(self, image, frame):
        """Gate 17B（P0-1）：已确认花园版面 / 已校准网格的静态快判。

        只用 `verify_open_layout`（约 4ms）在**当前帧**上复核接缝与露土证据：
          · 通过 → 当前帧可以确定仍在花园，直接短路，省掉每帧 31 次全屏多尺度
            `navigation` 模板匹配（实测占单帧耗时大头）；
          · 未通过 → 返回 None，调用方无缝回退原有 go_space / return_garden 全屏匹配 +
            board_layout 兜底路径，行为与改造前完全一致。
        快判绝不改变任何阈值，也不替代任何安全判定（verify_open_layout 内部仍是
        main 原版的接缝强度 / 露土覆盖率 / 落点安全判据）。

        Gate 20A：补上「无阻塞弹窗」门控 —— 已校准布局通过静态对齐后，还必须确认
        当前帧没有收获篮 / 作物栏 / 倒计时面板遮挡（overlay_scores 是固定 ROI 小模板，
        毫秒级）。有遮挡时不短路，交回原全屏导航/兜底分支按原逻辑处理。
        """
        vision = self.vision
        if type(vision) is not FarmVision:
            return None
        candidates = []
        proof = getattr(vision, 'verified_garden_frame', None)
        if proof is not None and proof[1] is not None:
            candidates.append(proof[1])
        board = getattr(vision, 'calibrated_board', None)
        layout = getattr(board, 'layout', None) if board is not None else None
        if layout is not None and all(layout is not item for item in candidates):
            candidates.append(layout)
        for candidate in candidates:
            try:
                if not verify_open_layout(frame, candidate, confirmed=True):
                    continue
                if not self._verified_garden_clear(image, frame):
                    continue
                return candidate
            except Exception:  # noqa: BLE001 - 快判异常一律回退原全屏匹配
                continue
        return None

    def _verified_garden_clear(self, image, frame):
        """快判门控：无收获篮/作物栏遮挡（固定 ROI 小模板，实测约 5ms）。

        倒计时面板会盖住整片地块，verify_open_layout 已因缺接缝/露土证据不通过，
        因此这里只查 overlay_scores，不调用耗时的 countdown_popup_score（实测约 107ms）。
        """
        try:
            if not isinstance(image, Image.Image):
                return True
            basket, bar = self.vision.overlay_scores(image, normalized_frame=frame)
            return basket < .80 and bar < .72
        except Exception:  # noqa: BLE001 - 判定异常按「不短路」处理，回退原逻辑
            return False

    def garden_page(self, image, *, normalized_frame=None):
        """Return an unambiguous visible page, independently of the grid."""
        # Reuse only a bound current capture. Its real bytes guard against an
        # accidental in-place edit; a new capture or input clears this cache.
        current = (type(self.vision) is FarmVision and image is getattr(self, 'last_image', None) and
                   image is getattr(self.vision, '_normalization_image', None))
        pixels = image.tobytes() if current else None
        saved = getattr(self, '_page_in_capture', None)
        if current and saved is not None and saved[0] is image and saved[1] == pixels:
            result = saved[2]
            self.record_decision('page', image, result[0], source='capture_cache',
                                 score=float(result[1]), point=result[2])
            return result
        frame = self.vision.bgr(image) if normalized_frame is None else normalized_frame
        started = time.perf_counter()
        # Gate 17B（P0-1）：已确认版面 / 已校准网格快判通过 → 直接短路，不再跑 31 次全屏模板匹配；
        # 快判未通过（或异常）自动回退下方原有全屏多尺度匹配 + board_layout 兜底。
        fast_layout = self._verified_garden_shortcut(image, frame)
        if fast_layout is not None:
            result = ('garden', 1.0, None)
            if current:
                self._page_in_capture = (image, pixels, result)
            monitor.anchor(image, self.vision, 'go_space', 'garden')
            self.record_decision('page', image, 'garden', source='verified_layout',
                                 _monitor_ms=(time.perf_counter()-started)*1000,
                                 score=1.0, point=None)
            return result
        home_score, go_point = self.navigation(frame, 'go_space')
        space_score, back_point = self.navigation(frame, 'return_garden')
        if go_point is not None and back_point is None:
            result = ('garden', home_score, go_point)
        elif back_point is not None and go_point is None:
            result = ('space', space_score, back_point)
        else:
            # 移植修正：真机「前往星空」会被挤出屏幕（视角偏移时）或被子被遮挡，
            # go_space 模板失配（实测 0.363 < 阈值 0.88），两个模板都判不出 → unknown。
            # 兜底：能否定位到地块板作为在花园的证据 ——
            # 花园帧 board_layout 可用；星空页必然失败（实测抛 GardenPositionUnavailable），
            # 因此不会把星空页误判成花园。
            result = ('unknown', max(home_score, space_score), None)
            if isinstance(self.vision, FarmVision):
                try:
                    self.vision.board_layout(image, normalized_frame=frame)
                except Exception:  # noqa: BLE001 - 定位失败即不是花园
                    pass
                else:
                    result = ('garden', home_score, None)
            # Gate 19C：导航控件模板缺失/失配 → 轻量自愈定位（OCR 优先，VLM 兜底，独立冷却/配额）
            if result[0] == 'unknown' and isinstance(image, Image.Image):
                for key, page in (('go_space', 'garden'), ('return_garden', 'space')):
                    healed = self.heal_ui_control(image, 'global_ui', key)
                    if healed is None:
                        continue
                    result = (page, float(healed.get('similarity') or 0.0), tuple(healed['point']))
                    how = 'OCR 找字' if healed.get('source') == 'ocr' else '云端视觉模型'
                    self.log(f"「{healed['label']}」模板失配，已用{how}自愈定位 {healed['point']}，"
                             f"按{page}页继续（正向回执后再入库）。")
                    break
        if current:
            self._page_in_capture = (image, pixels, result)
        monitor.anchor(image, self.vision, 'go_space' if result[0] == 'garden' else 'return_garden', result[0])
        self.record_decision('page', image, result[0], source='navigation',
                             _monitor_ms=(time.perf_counter()-started)*1000,
                             score=float(result[1]), point=result[2])
        self._confirm_page_heals(result, image)
        return result

    def return_from_space(self, first=None, *, leaving_garden=False, page_only=False):
        """Confirm a stable button, then verify arrival; at most one fresh retry."""
        started = time.monotonic()
        # 5G 隧道单张截图约 7.5 秒，24 秒预算只够 3~4 轮；放宽到 60 秒。
        # 仅放宽时间预算，双帧像素容差与模板阈值保持原值。
        deadline = started + RETURN_FROM_SPACE_SECONDS
        presses = 0
        candidate = None
        latest_page = None
        saw_space = False
        for check in range(12):
            if check and time.monotonic() >= deadline:
                break
            image = first if check == 0 and first is not None else self.transition_screenshot()
            page, score, point = self.garden_page(image)
            latest_page = page
            if page == 'garden' and (saw_space or not leaving_garden):
                if page_only:
                    self.phase = 'garden_ready'
                    return image
                self.log('已回到自己的花园，单独复核当前地块。')
                image = self.recheck_home_grid(image, label='返回花园检查', retry_pair=False)
                self.log('已返回花园并确认画面。')
                self.phase = 'garden_ready'
                return image
            if page == 'space':
                saw_space = True
                self.log(f'等待星空页面（{check+1}/12）：回园按钮 {score:.3f}，正在核对位置。')
                if (candidate is not None and candidate[0] is not image and candidate[0].size == image.size
                        and abs(point[0]-candidate[1][0]) <= VIRTUAL[0]*.012
                        and abs(point[1]-candidate[1][1]) <= VIRTUAL[1]*.006 and presses < 2
                        and time.monotonic() < deadline):
                    self.phase = 'return_garden'
                    if presses:
                        self.log('已复核仍在星空，按最新稳定按钮补点一次。')
                    self.click(point)
                    presses += 1
                    candidate = None
                    deadline = min(started + RETURN_FROM_SPACE_SECONDS + 21,
                                   time.monotonic() + RETURN_FROM_SPACE_SECONDS)
                else:
                    candidate = (image, point)
            else:
                candidate = None
            self.wait(.3)
        if leaving_garden and not saw_space:
            detail = '未确认进入星空，没有点击回园按钮'
        elif not presses:
            detail = '未能确认稳定的「回到花园」按钮，没有点击'
        elif latest_page == 'space':
            detail = '点击后仍在星空，不再重复点击'
        else:
            detail = '点击后仍未确认到达自己的花园，不再重复点击'
        raise GardenReturnRequired(f'回园未完成：{detail}。请在手机手动回园后重新启动。')

    def reset_garden(self, image):
        frame = self.vision.bgr(image)
        score, point = self.navigation(frame, 'go_space')
        if point is None:
            basket, bar = self.vision.overlay_scores(image)
            if basket >= .90 and bar < .72 and not self.is_reward_popup(image):
                self.vision.board_position(image)
                self.log('收获篮仍然打开，先关闭面板，再检查复位入口。')
                # Reset is specifically used when the real grid is off-screen.
                # Verify the home page here; the grid is checked after navigation.
                image = self.dismiss_garden_overlay(page_only=True)
                basket_after, bar_after = self.vision.overlay_scores(image)
                if basket_after >= .80 or bar_after >= .72:
                    raise FarmStopped('无法确认收获篮已关闭，请检查手机；不会重复点击篮子。')
                frame = self.vision.bgr(image)
                score, point = self.navigation(frame, 'go_space')
        if point is None:
            # Gate 20K：换主题后静态模板（含外围背景）失配 score=0.84 < 0.88 时，
            # 不再直接 FarmStopped —— 复用本轮 OCR/VLM 自愈定位结果，或走中心裁剪灰度兜底。
            point, score = self._recover_navigation_point(image, frame, 'go_space', score)
        if point is None or self.navigation(frame, 'return_garden')[1] is not None:
            raise FarmStopped(f'未找到“前往星空”入口（相似度 {score:.2f}），请手动回到花园并复位。')
        self.phase = 'go_space'
        self.log(f'花园位置需要复位，正在前往星空；入口相似度 {score:.3f}。')
        self.click(point)
        return self.return_from_space(leaving_garden=True)

    def daily_grid_identity(self):
        device = getattr(self.device, 'device', None)
        provider = getattr(type(self.device), 'farm_view_identity', None)
        if callable(provider):
            identity = provider(self.device)
            if identity is None:
                return None
            fingerprint, size = identity
        elif hasattr(self.device, 'verified_fingerprint'):
            fingerprint = self.device.verified_fingerprint
            size = getattr(self.device, 'screen_size', None)
        else:
            # Compatibility for offline/replay input adapters.
            return {'device': device}
        if (not isinstance(fingerprint, str) or not re.fullmatch(r'[0-9a-f]{64}', fingerprint)
                or not isinstance(size, tuple) or len(size) != 2
                or any(type(value) is not int for value in size) or not 0 < size[0] < size[1]):
            return None
        return {'fingerprint': fingerprint, 'size': list(size)}

    def daily_grid_path(self, identity):
        if not identity or not identity.get('fingerprint'):
            # Only offline adapters use the old single-file layout.
            return self.data / 'farm_grid.json'
        key = hashlib.sha256(
            json.dumps([identity['fingerprint'], *identity['size']], separators=(',', ':')).encode()).hexdigest()
        return self.data / 'farm_grid_cache' / (key + '.json')

    def read_daily_grid(self, identity):
        if not identity:
            return None, False
        path = self.daily_grid_path(identity)
        legacy = self.data / 'farm_grid.json'
        today = date.today().isoformat()
        # Migrate only when this device has never written a scoped record.
        # Never resurrect the legacy record after an expired or invalid scoped file.
        for candidate in (path, legacy) if path != legacy and not path.exists() else (path,):
            try:
                saved = json.loads(candidate.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if (not isinstance(saved, dict) or saved.get('date') != today
                    or any(saved.get(key) != value for key, value in identity.items())):
                continue
            plots = saved.get('plots')
            if (not isinstance(plots, list) or not plots or len(plots) > 24
                    or any(not isinstance(p, list) or len(p) != 2 or any(type(n) is not int for n in p)
                           or not (0 <= p[0] < 6 and 0 <= p[1] < 4) for p in plots)
                    or plots != [list(p) for p in sorted(set(map(tuple, plots)))]):
                continue
            return plots, candidate != path
        return None, False

    def check_runtime_grid_once(self, image, old):
        """Current evidence must cover every numbered plot; never fill in a known locked plot."""
        proof = self.vision.verified_garden_frame
        if proof is None or proof[0] is not image:
            return None
        layout = proof[1]
        frame = self.vision.bgr(image)
        confirmed, unclear = self.vision.detect_grid(
            image, allow_uncertain=True, layout=layout, calibrated=True, normalized_frame=frame)
        if sorted(set(confirmed) | set(unclear)) != list(map(tuple, old)):
            return None
        if unclear:
            soil = soil_pixels(frame)
            if (self.vision.exposed_plot_shoulders(image, unclear, layout, soil=soil) != set(unclear)
                    or not all(probe_tile_supported(frame, layout, cell, soil=soil) for cell in unclear)):
                return None
            self.log(f'已验证的同一布局：{len(confirmed)} 格直接确认，{len(unclear)} 格用当前图露土补证，未补拍。')
        return list(map(tuple, old))

    def reuse_paired_grid(self, image, frame):
        identity = self.daily_grid_identity()
        if not identity or not identity.get('fingerprint') or self.slow_mode_enabled():
            return False
        old, legacy = self.read_daily_grid(identity)
        proof = self.vision.verified_garden_frame
        if (legacy or old is None or len(old) != MAX_DEVICE_BATCH
                or proof is None or proof[0] is not image):
            return False
        try:
            visible, unclear = self.vision.detect_grid(
                image, allow_uncertain=True, layout=proof[1], calibrated=True, normalized_frame=frame)
        except (FarmStopped, GardenPositionUnavailable):
            return False
        if len(visible) < MAX_DEVICE_BATCH // 2 or sorted(set(visible) | set(unclear)) != list(map(tuple, old)):
            return False
        self._paired_full_grid = (image, identity, old)
        self.log(f'原地两帧确认同一网格；{len(visible)} 格直接确认，余下 {len(unclear)} 格沿用同设备今日记录，未补拍。')
        return True

    def cache_verified_grid(self, image, frame):
        try:
            if self.vision.save_runtime_layout(image, frame):
                self.log('已保存当前装扮和视口的自动定位缓存，不覆盖手动校准。')
        except (OSError, ValueError) as exc:
            self.log(f'自动定位缓存未写入，本轮继续：{exc}')

    def detect_daily_grid(self, image, force=False):
        identity = self.daily_grid_identity()
        old, legacy = self.read_daily_grid(identity)
        used_saved_plots = False
        used_model = False
        detected = None
        # A complete board cannot gain additional tiles. Reuse only today's
        # verified-device list on an exact current saved outfit pose.
        reuse_full = (not force and not legacy and identity and identity.get('fingerprint')
                and old is not None and len(old) == MAX_DEVICE_BATCH
                and isinstance(self.vision, FarmVision) and not self.slow_mode_enabled()
                and getattr(self.vision, 'verified_unchanged_outfit_pose', False)
                and self.vision.used_outfit_profile(image))
        try:
            paired = getattr(self, '_paired_full_grid', None)
            if (not force and paired is not None and paired[0] is image
                    and paired[1] == identity and paired[2] == old
                    and self.vision.verified_garden_frame is not None
                    and self.vision.verified_garden_frame[0] is image):
                detected = list(map(tuple, old))
                used_saved_plots = True
            elif reuse_full:
                detected = (self.check_runtime_grid_once(image, old)
                            if getattr(self.vision, 'verified_from_runtime_cache', False)
                            else list(map(tuple, old)))
                used_saved_plots = detected is not None
            else:
                detected = self.vision.detect_grid(image)
        except (GardenCalibrationRequired, GardenReturnRequired):
            raise
        except GardenPositionUnavailable:
            if isinstance(self.vision, FarmVision):
                image = self.locate_open_garden(image)
            else:
                image = self.reset_garden(image)
        except FarmStopped:
            pass
        if detected is None:
            # Resolve moving leaves and sparkles using independent frames. A
            # position may never conflict, even when today's grid is available.
            board = [(row, col) for row in range(6) for col in range(4)]
            evidence = {point: set() for point in board}
            model_hits = {}
            shoulder_hits = {}
            shoulder_frames = []
            reference_layout = None
            reference_image = None
            round_options = []
            awaiting_fresh = False
            followup_error = None
            previous_plot_frame = None
            model = None
            if not force and self.live_setting('grid_model_beta', self.grid_model_beta):
                from .farm_grid_model import PlotClassifier

                try:
                    model = PlotClassifier(self.vision.assets)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    self.log(f'地块视觉补识别（Beta）不可用，继续常规检测：{exc}')
            for attempt in range(4):
                earlier_plot_frame, previous_plot_frame = previous_plot_frame, image
                layout = None
                try:
                    if isinstance(self.vision, FarmVision):
                        if reference_layout is not None and image is not reference_image:
                            if image.size != reference_image.size:
                                raise GardenCalibrationRequired('复查时手机截图尺寸变化，未点击，请重新连接并检测地块。')
                            frame = self.vision.bgr(image)
                            # Fast adaptive positioning may find a plausible pitch but
                            # leave many plots undecided. Try independent full proof
                            # before accumulating observations at that imperfect fit.
                            if not any(False in states for states in evidence.values()):
                                full = (self.vision.confirm_edge_count_pair(reference_image, image)
                                        or (self.vision.confirm_rimless_pair(reference_image, image)
                                            and self.vision.complete_round_fit(
                                                image, frame, self.vision.verified_garden_frame[1])))
                                if not full and earlier_plot_frame is not None:
                                    full = self.vision.confirm_repeated_pair(earlier_plot_frame, image)
                                if full:
                                    for states in evidence.values():
                                        states.clear()
                                        states.add(True)
                                    followup_error = None
                                    awaiting_fresh = False
                                    self.log('同一网格跨两帧复核：接缝和露土确认 24 块地。')
                                    break
                            shift = board_surface_shift(self.vision.bgr(reference_image), frame, reference_layout)
                            aligned = reference_layout.translated(*shift) if shift is not None else reference_layout
                            if shift is not None and not nearby_plot_centers(reference_layout, aligned):
                                dx, dy = board_step_drift(reference_layout, aligned)
                                self.log(f'静态地块边缘确认视角移动（横 {dx:.2f}、纵 {dy:.2f} 格）；清除此前证据。')
                                for states in evidence.values():
                                    states.clear()
                                shoulder_hits.clear()
                                model_hits.clear()
                                shoulder_frames.clear()
                                reference_layout = reference_image = None
                                round_options = []
                                awaiting_fresh = True
                            else:
                                verified = (self.vision.confirm_round_fit(image, round_options, shift)
                                            if round_options and shift is not None else None)
                                if verified is not None:
                                    for point, states in evidence.items():
                                        states.clear()
                                        states.add(point in verified)
                                    followup_error = None
                                    awaiting_fresh = False
                                    self.log('同一网格跨两帧复核：已确认 24 块地，未沿用未经复核的旧坐标。')
                                    break
                                if (shift is not None and self.vision.clear_garden_frame(image, frame)
                                        and verify_open_layout(frame, aligned, confirmed=True)):
                                    layout = aligned
                                    self.vision.remember_verified_frame(image, aligned)
                                else:
                                    # Some established template layouts do not use the rimless proof.
                                    fresh_layout = self.vision.board_layout(image)
                                    if not nearby_plot_centers(aligned, fresh_layout):
                                        raise GardenPositionUnavailable('网格候选不一致，未证实视角移动。')
                                    layout = fresh_layout
                                awaiting_fresh = False
                        if layout is None:
                            layout = self.vision.board_layout(image)
                    positions, uncertain = self.vision.detect_grid(image, allow_uncertain=True)
                except GardenCalibrationRequired:
                    raise
                except GardenPositionUnavailable as error:
                    if reference_layout is None:
                        raise
                    followup_error = error
                    if attempt < 3:
                        self.log(f'复查未确认网格（{error}）；等待下一帧，不使用旧坐标。')
                        self.wait(1)
                        image = self.screenshot()
                    continue
                followup_error = None
                if reference_layout is None and layout is not None:
                    reference_layout, reference_image = layout, image
                    if uncertain:
                        round_options = self.vision.round_fit_candidates(image)
                        if round_options:
                            self.log(f'找到 {len(round_options)} 个完整网格候选，将用新截图复核同一组落点。')
                positions, uncertain = set(positions), set(uncertain)
                if attempt == 0 and uncertain:
                    self.log(f'{len(uncertain)} 块地的露土证据不足，等待新截图复查。')
                for point, states in evidence.items():
                    if point not in uncertain:
                        states.add(point in positions)
                if not awaiting_fresh and all(len(states) == 1 for states in evidence.values()):
                    break
                candidates = sorted(point for point in uncertain if not evidence[point])
                if layout is not None and candidates and not any(previous is image for previous in shoulder_frames):
                    shoulder_frames.append(image)
                    for point in self.vision.exposed_plot_shoulders(image, candidates, layout):
                        shoulder_hits[point] = shoulder_hits.get(point, 0) + 1
                if model is not None and candidates:
                    frame = self.vision.bgr(image)
                    for point, (x, y) in zip(candidates, self.vision.plot_points(image, candidates)):
                        if model.unlocked(frame, x, y):
                            model_hits[point] = model_hits.get(point, 0) + 1
                if attempt < 3:
                    self.wait(1)
                    image = self.screenshot()
            if followup_error is not None:
                if self.vision.is_garden_frame(self.vision.bgr(image)):
                    raise GardenCalibrationRequired(
                        f'仍在花园，但最后一张截图未能确认地块位置（{followup_error}）。请点击「重新检测地块」。') from followup_error
                raise followup_error
            if awaiting_fresh:
                raise GardenCalibrationRequired('确认视角移动后没有新截图验证同一网格，未点击。请点击「重新检测地块」。')
            detected = [point for point, states in evidence.items() if states == {True}]
            hidden = [point for point, states in evidence.items() if not states]
            if any(len(states) > 1 for states in evidence.values()):
                raise FarmStopped('多帧复查后地块的解锁证据不一致，请重新检测地块。')
            # A positive fallback does not override any regular locked result.
            # Demand two good captures, one of which must be the final frame.
            if hidden and detected and reference_layout is not None:
                current_layout = self.vision.board_layout(image)
                current = self.vision.exposed_plot_shoulders(image, hidden, current_layout)
                recovered = [point for point in hidden if point in current and shoulder_hits.get(point, 0) >= 2]
                if recovered:
                    detected = sorted(detected + recovered)
                    hidden = [point for point in hidden if point not in recovered]
                    self.log(f'地块边缘复核：两帧确认 {len(recovered)} 块被作物遮挡的地。')
            if hidden:
                # Reuse only previously unlocked plots. A hidden, previously
                # locked plot could have been unlocked since the saved check.
                combined = sorted(detected + hidden)
                reusable = identity and (identity.get('fingerprint') or identity.get('device'))
                if not force and reusable and detected and old == [list(point) for point in combined]:
                    self.vision.plot_points(image, combined)
                    used_saved_plots = True
                    self.log(f'当前画面确认 {len(detected)} 块地，按同设备今日记录补足 {len(hidden)} 块被遮挡的地。')
                elif detected and all(model_hits.get(point, 0) >= 2 for point in hidden):
                    self.vision.plot_points(image, combined)
                    used_model = True
                else:
                    message = (f'多帧复查后仍有 {len(hidden)} 块地的露土证据不足。'
                               '没有确认全部落点和解锁状态，请点击「重新检测地块」。')
                    if isinstance(self.vision, FarmVision) and self.vision.is_garden_frame(self.vision.bgr(image)):
                        raise GardenCalibrationRequired(message)
                    raise FarmStopped(message)
                detected = combined
            if not detected:
                raise FarmStopped('没有可靠识别到已解锁地块，请检查花园画面。')
        # Gate 18A：统一按规范排序后的集合语义比对（避免仅顺序不同触发误中止）
        detected = [(int(p[0]), int(p[1])) for p in sorted(
            {(int(p[0]), int(p[1])) for p in detected})]
        current = [list(p) for p in detected]
        # Gate 17D：adapter 侧动态锚点在本轮严格检测中确认了「紧邻锚点 + 严格土壤证据」的新解锁格时，
        # 允许把今日记录从旧数量（如 16）平滑刷新到新数量（如 20），而不是误报「地块变化」中断任务。
        expansion_approved = bool(getattr(self.vision, '_grid_expansion_approved', False))
        if expansion_approved:
            try:
                self.vision._grid_expansion_approved = False
            except Exception:  # noqa: BLE001 - 标记清理失败不影响判定
                pass
        if old is not None and not force:
            old_set = {(int(p[0]), int(p[1])) for p in old}
            cur_set = {(int(p[0]), int(p[1])) for p in current}
            if old_set != cur_set:
                grew_only = bool(old_set) and old_set < cur_set and not (old_set - cur_set)
                if expansion_approved and grew_only:
                    # 变更提示详情由 adapter 锚点层在扩展当下输出（含 16 → 20），此处只记录刷新动作
                    self.log(f'已按最新已解锁地块数刷新今日网格记录：{len(old_set)} → {len(cur_set)} 块。')
                else:
                    raise FarmStopped('当前地块与今日检测结果不一致；请确认地块变化后点击“重新检测地块”。')
        if used_model:
            self.log(f'地块视觉补识别（Beta）：两帧或以上确认 {len(hidden)} 块被遮挡的地，仅用于本轮。')
        save_grid = ((force or old is None or expansion_approved
                      or (legacy and not used_saved_plots)) and not used_model)
        self.vision.grid = detected
        if save_grid:
            # Gate 12C：save_detected_grid 可能按锚点补全（14 → 16）后再落盘。
            # 补全后的列表必须同步回写 vision.grid，否则 run_cycle 的 count 仍按 14 算，
            # 出现「按锚点补全后保存」紧接着又打印「已确认 14 块」并只播种 14 次的漏种。
            saved = self.save_detected_grid(image, detected)
            if isinstance(saved, list | tuple) and saved:
                self.vision.grid = [tuple(p) for p in saved]
        if isinstance(self.vision, FarmVision):
            # Announce accepted grids, not speculative candidates, diagnostics or
            # per-tile reads. An in-session reference is not a saved outfit.
            source = '命中已保存校准' if self.vision.used_outfit_profile(image) is True else '使用通用识别'
            if self.vision.used_outfit_profile(image) and getattr(self.vision, 'verified_from_runtime_cache', False):
                source = '命中自动定位缓存'
            self.record_decision('structure', image, 'grid',
                                 source='board_cache' if used_saved_plots or source != '使用通用识别' else 'board',
                                 cells=detected)
            if source != getattr(self, '_last_grid_location_source', None):
                self.log(f'地块定位来源：{source}。')
                self._last_grid_location_source = source
        return image

    @staticmethod
    def grid_preview(image, plots, layout):
        marked = image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(marked)
        font = diagnostic_chinese_font(22)
        for number, (row, column) in enumerate(plots, 1):
            x, y = layout.point(row, column)
            draw.rectangle((x-20, y-20, x+20, y+20), outline='red', width=3)
            draw.text((x-12, y-15), str(number), fill='white', font=font, stroke_width=2, stroke_fill='black')
        return marked

    def save_detected_grid(self, image, plots, layout=None):
        identity = self.daily_grid_identity()
        marked_path = self.data / 'farm_grid_detected.png'
        # Gate 17B（P0-3）：(identity, plots) 指纹幂等 —— 地块集合与手机身份都未变化时，
        # 直接短路，不再重复执行 852×1920 LANCZOS 缩放与磁盘 PNG 写入（编号图内容必然相同）。
        try:
            fingerprint = (
                json.dumps(identity, sort_keys=True, ensure_ascii=False, default=str) if identity else '',
                tuple((int(p[0]), int(p[1])) for p in plots),
            )
        except Exception:  # noqa: BLE001 - 指纹计算失败按未命中处理，走原落盘路径
            fingerprint = None
        if (fingerprint is not None
                and fingerprint == getattr(self, '_saved_grid_fingerprint', None)
                and marked_path.is_file()):
            return [list(p) for p in plots]
        if layout is None:
            layout = self.vision.board_layout(image)
        if identity:
            path = self.daily_grid_path(identity)
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps({'date': date.today().isoformat(), **identity, 'plots': plots},
                                       ensure_ascii=False), encoding='utf-8')
            temp.replace(path)
        self.grid_preview(image, plots, layout).save(marked_path)
        if fingerprint is not None:
            self._saved_grid_fingerprint = fingerprint
        self.log(f'已检测并保存 {len(plots)} 块已解锁地块。' if identity else
                 f'已检测 {len(plots)} 块已解锁地块；手机身份未验证，仅用于当前任务。')
        self.log(f'地块编号图：{marked_path}')
        # Gate 12C：返回实际落盘的格子列表，调用方据此回写 vision.grid（锚点补全场景）
        return [list(p) for p in plots]

    def _local_model_trace(self):
        enabled = getattr(self, 'local_model_diagnostics', False)
        if getattr(self, 'settings_provider', None) is not None:
            try:
                enabled = self.live_setting('local_model_diagnostics', enabled)
            except Exception:
                enabled = False  # Diagnostic preferences cannot interrupt a calibration.
        return ModelTrace(getattr(self, 'data', None), enabled is True, self.log)

    def _load_seed_template(self, path):
        try:
            if path and Path(path).is_file():
                with Image.open(path) as image:
                    return cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)
        except Exception:
            pass
        return None

    def stage_crop_switch(self, *, crop_name, minutes=0, seed_template='', custom_name=''):
        """Gate 9B：记录待生效的作物切换（不打断地里正在生长的旧作物）。

        返回 True 表示目标发生变化并已挂起；相同目标重复调用只记一次日志。
        """
        name = str(crop_name or '').strip()
        if not name:
            return False
        target = {
            'crop_name': name,
            'minutes': int(minutes or 0),
            'seed_template': str(seed_template or ''),
            'custom_name': str(custom_name or ''),
        }
        current_crop = str(self.crop_name or '')
        current_template = str(getattr(self, 'seed_template_path', '') or '')
        same_target = (target['crop_name'] == current_crop
                       and target['seed_template'] == current_template)
        if same_target and (target['minutes'] <= 0 or target['minutes'] == int(self.minutes or 0)):
            if getattr(self, '_pending_crop_target', None) is not None:
                self._pending_crop_target = None
                self._pending_crop_logged = None
                self.log(f'作物切换已取消，继续使用当前作物：{self.crop_name}。')
            return False
        self._pending_crop_target = target
        wanted = (target['crop_name'], target['minutes'], target['seed_template'])
        if getattr(self, '_pending_crop_logged', None) != wanted:
            self._pending_crop_logged = wanted
            if target['crop_name'] != self.crop_name:
                self.log(f'检测到作物切换：{self.crop_name} → {target["crop_name"]}，'
                         '将在下一次空地播种时生效')
            else:
                self.log(f'检测到作物参数更新：{self.crop_name}（成熟 {self.minutes} → '
                         f'{target["minutes"]} 分钟），将在下一次空地播种时生效')
        return True

    def _clear_seed_match_cache(self):
        """Gate 20H：清空上一轮缓存的作物栏模板匹配坐标 / 预选种子 / L2 候选。"""
        self.device_seed = (None, None, None)
        self.confirmed_seedbar_response = None
        self.seedbar_before_slide = None
        self.seedbar_model_attempted = False
        self._confirmed_seed = None
        self._l2_seed_candidate = None
        self._l2_seed_anchor = None
        self._l2_recheck_logged = False
        self._l2_attempts = 0
        self._l2_vlm_at = 0.0
        self._tray_vlm_at = 0.0
        vision = getattr(self, 'vision', None)
        if vision is not None:
            for attr, value in (('seed_match_evidence', {}), ('seed_match_adapted', False)):
                try:
                    setattr(vision, attr, value)
                except Exception:  # noqa: BLE001 - 缓存字段不存在不影响主流程
                    pass

    def apply_live_crop_config(self, *, crop_name, minutes=0, seed_template='', custom_name=''):
        """Gate 20H：每轮唤醒前热加载最新种植配置；变化时立即生效（不再等空地播种）。

        返回 True 表示目标作物 / 周期 / 模板发生变化并已刷新；配置未变化返回 False（无副作用）。
        """
        name = str(crop_name or '').strip()
        if not name:
            return False
        try:
            new_minutes = int(minutes or 0)
        except (TypeError, ValueError):
            new_minutes = 0
        old_name = str(getattr(self, 'crop_name', '') or '')
        old_minutes = int(getattr(self, 'minutes', 0) or 0)
        if new_minutes <= 0:
            new_minutes = old_minutes
        new_template = str(seed_template or '')
        old_template = str(getattr(self, 'seed_template_path', '') or '')
        if name == old_name and new_minutes == old_minutes and new_template == old_template:
            # 配置未变：顺手清掉悬而未决的旧切换目标，避免随后被旧配置覆盖
            if getattr(self, '_pending_crop_target', None) is not None:
                self._pending_crop_target = None
                self._pending_crop_logged = None
            return False
        self.crop_name = name
        self.minutes = new_minutes
        self.custom_name = str(custom_name or '')
        self.seed_template_path = new_template
        self.seed_template = self._load_seed_template(new_template)
        self._clear_seed_match_cache()
        self._pending_crop_target = None
        self._pending_crop_logged = None
        self._crop_switched_recently = True
        self.log(f'检测到种植配置已更新：目标作物 {old_name} → {name}'
                 f'（周期 {old_minutes}→{new_minutes} 分钟），本轮将按新作物执行')
        return True

    def apply_pending_crop_switch(self):
        """Gate 9B：空地进入播种阶段前调用，热更新目标作物并清空预选种子/预选缓存标记。"""
        pending = getattr(self, '_pending_crop_target', None)
        if not pending:
            return False
        old = self.crop_name
        self.crop_name = pending['crop_name']
        if int(pending.get('minutes') or 0) > 0:
            self.minutes = int(pending['minutes'])
        self.custom_name = pending.get('custom_name', '')
        self.seed_template_path = pending.get('seed_template', '')
        self.seed_template = self._load_seed_template(self.seed_template_path)
        # 强制清空已确认预选种子 / 预选缓存：本轮必须重新在作物栏查找并点击新作物图标
        self._clear_seed_match_cache()
        self._pending_crop_target = None
        self._pending_crop_logged = None
        self._crop_switched_recently = True
        self.log(f'作物切换已生效：{old} → {self.crop_name}，已清空预选种子缓存，'
                 '将重新在作物栏选择新作物后播种。')
        return True

    def refresh_live_crop(self, *, before_sow=False):
        """Gate 9B：检查配置中心最新作物；before_sow=True 时立即应用待切换目标。"""
        hook = getattr(self, '_crop_refresh_hook', None)
        if callable(hook):
            try:
                hook(before_sow=before_sow)
            except FarmStopped:
                raise
            except Exception as exc:
                self.log(f'读取最新作物配置失败（忽略）：{type(exc).__name__}: {exc}')
        if before_sow:
            return self.apply_pending_crop_switch()
        return False

    def _cloud_model_endpoint(self):
        """系统设置中的云端视觉模型端点（Gate 9A）；未启用/未配置时返回 None。

        Gate 9C：运行选项「云端视觉模型辅助定位」（cloud_vlm_assist）关闭时返回 None，
        调用方自动回退本地模型/原生路径，不发任何云端请求。
        """
        try:
            if not self.live_setting('cloud_vlm_assist', True):
                return None
        except Exception:
            pass
        try:
            from .. import system_settings
            return system_settings.cloud_model_endpoint()
        except Exception:
            return None

    def calibrate_decorated_board(self, image, use_model, confirm, choose_outline=None, choose_corners=None,
                                 *, fallback=False):
        with self._local_model_trace() as trace:
            return self._calibrate_decorated_board(image, use_model, confirm, choose_outline, choose_corners,
                                                   trace, fallback)

    def _calibrate_decorated_board(self, image, use_model, confirm, choose_outline, choose_corners, trace, fallback):
        context = f'我的花园（{image.width}×{image.height}）'
        if isinstance(self.vision, FarmVision):
            self.require_calibration_frame(image)
        if not self.vision.is_garden_frame(self.vision.bgr(image)):
            raise GardenPositionUnavailable('请打开自己的花园，关闭遮挡后再校准地块。')
        store = self.vision.outfit_positions()
        if store is None:
            raise GardenPositionUnavailable('无法验证手机身份，未保存装扮校准。请检查调试授权并重新连接。')
        legacy_records = getattr(self.device, 'legacy_farm_calibrations', None)
        legacy = self.vision.legacy_preview_layouts(image, legacy_records()) if legacy_records else []
        if legacy:
            self.log(f'{context}：旧校准已通过当前画面复核，优先展示供确认。')
        outline = None
        if use_model and not legacy:
            try:
                trace.observer = monitor.model_observer(image, 'garden_board', fallback)
                cloud = self._cloud_model_endpoint()
                if cloud is not None:
                    self.log(f'{context}：旧边缘无法确认，正在用云端视觉模型查找地块范围。')
                    outline = propose_garden_board(
                        image, base_url=cloud['base_url'], api_key=cloud['api_key'],
                        model=cloud['model'], timeout=cloud['timeout'],
                        fallback=cloud.get('fallback'), log=self.log, **trace.options())
                else:
                    self.log(f'{context}：旧边缘无法确认，正在用本地模型查找地块范围。')
                    with model_endpoint(self.data, self.stop, self.log) as (port, key):
                        outline = propose_garden_board(image, port=port, key=key, **trace.options())
            except (OSError, ValueError) as exc:
                self.log(f'{context}：模型未提供候选范围。{exc}')
        if self.stop.is_set():
            trace.decision('cancelled', '已暂停或取消，未保存地块范围')
            raise FarmStopped('地块校准已取消或超时。')
        candidates, used_model = self.vision.preview_layouts(image, outline)
        if used_model:
            trace.decision('pending', '模型缩小了候选范围；尚未通过用户确认和新截图复核')
        elif not candidates:
            trace.decision('rejected', '没有可安全复核的几何网格，未采用模型候选框')
        else:
            trace.decision('rejected', '模型候选框未能缩小几何候选范围，未采用该框')
        if use_model and not legacy:
            detail = ('本地模型缩小了网格候选范围，仍需确认编号预览' if used_model else
                      '本地模型未能缩小网格候选范围，使用接缝和几何候选')
            self.log(f'{context}：{detail}。')
        if not candidates and not legacy:
            if choose_corners is None:
                raise GardenPositionUnavailable('没有可安全校准的网格。请使用「重新检测地块」手动标记四个角落地块中心。')
            initial_frame = self.vision.bgr(image)
            if not self.vision.clear_garden_frame(image, initial_frame) or self.is_reward_popup(image):
                raise GardenPositionUnavailable('请关闭挡住地块的面板，再手动标记四个角落地块中心。')
            self.log(f'{context}：自动定位没有安全候选，改用四角地块中心；不要求底座外框完整。')
            for _ in range(3):
                corners = choose_corners(image)
                if corners is None or self.stop.is_set():
                    self.log(f'{context}：未保存地块校准。')
                    return
                adjusted = [tuple(round(coord * VIRTUAL[i] / image.size[i]) for i, coord in enumerate(point))
                            for point in corners]
                for layout in manual_board_fit(initial_frame, adjusted):
                    try:
                        plots = self.vision.detect_grid(image, layout=layout, calibrated=True)
                    except FarmStopped:
                        continue
                    if plots:
                        candidates.append((layout, plots))
                if candidates:
                    break
                self.log(f'{context}：四角未形成可验证的网格。请按上、右、下、左顺序重选地块中心。')
            if not candidates:
                raise GardenPositionUnavailable('四角定位仍未通过复核，未保存。请标记地块中心，不要选底座外缘。')
        if (choose_outline is not None and not legacy and len(candidates) > 1 and not candidates[0][0].manual
                and not all(same_plot_centers(candidates[0][0], layout, 7) for layout, _ in candidates[1:])):
            outline_hint = choose_outline(image)
            if self.stop.is_set():
                raise FarmStopped('地块校准已取消或超时。')
            if outline_hint is not None:
                hint = tuple(round(edge * VIRTUAL[i % 2] / image.size[i % 2])
                             for i, edge in enumerate(outline_hint))
                narrowed = narrow_layouts_with_manual_outline(candidates, (VIRTUAL[1], VIRTUAL[0]), hint)
                if len(narrowed) < len(candidates):
                    self.log(f'{context}：框选将网格候选从 {len(candidates)} 组缩小到 {len(narrowed)} 组。')
                    candidates = narrowed
                else:
                    self.log(f'{context}：框选未区分网格候选，请通过编号预览核对。')
        # Nearby fits put click centers on the same tiles. Show separate choices only for distinct fits.
        choices = []
        for index, (layout, plots) in enumerate(legacy + candidates):
            if any(plots == other_plots and all(max(abs(a - b) for a, b in zip(layout.point(*point), other.point(*point))) <= 18
                                                for point in plots) for other, other_plots, _ in choices):
                continue
            choices.append((layout, plots, index < len(legacy)))
        previews = []
        for layout, plots, from_legacy in choices:
            preview = self.grid_preview(image, plots, layout)
            top = max(0, round(layout.y - 3 * layout.dy))
            bottom = min(VIRTUAL[1], round(layout.y + 10 * layout.dy))
            preview = preview.crop((0, top, VIRTUAL[0], bottom))
            preview.info['legacy_outfit'] = from_legacy
            previews.append(preview)
        selected = confirm(previews)
        if selected is None or self.stop.is_set():
            trace.decision('cancelled', '用户未确认编号预览或任务已暂停，未保存校准')
            self.log(f'{context}：未保存地块校准。')
            return
        layout, plots, _ = choices[selected]
        trace.decision('pending', '用户已确认预览；新截图或写入校准尚未完成')
        fresh = self.screenshot()
        if self.stop.is_set():
            trace.decision('cancelled', '用户确认后任务已暂停，未保存校准')
            self.log(f'{context}：未保存地块校准。')
            return
        frame = self.vision.bgr(fresh)
        if isinstance(self.vision, FarmVision):
            try:
                self.require_calibration_frame(fresh)
            except FarmStopped:
                trace.decision('rejected', '新截图未通过地块校准画面检查，未保存')
                raise
        initial_outfit = outfit_signature(outfit_view(self.vision.bgr(image)))
        if (fresh.size != image.size or self.vision.outfit_positions() is not store or
                not self.vision.is_garden_frame(frame) or
                (layout.manual and (not self.vision.clear_garden_frame(fresh, frame, anchor_confirmed=True)
                                    or self.is_reward_popup(fresh))) or
                not matches_outfit(outfit_view(frame), initial_outfit) or
                not verify_open_layout(frame, layout) or self.vision.detect_grid(fresh, layout=layout, calibrated=True) != plots):
            trace.decision('rejected', '新截图与已确认的地块预览不一致，未保存校准')
            raise GardenPositionUnavailable('新截图与预览不一致。请保持花园视角不动，再点击「重新检测地块」。')
        self.vision.save_confirmed_outfit(frame, layout)
        self.save_detected_grid(fresh, plots, layout)
        trace.decision('accepted', '模型缩小候选范围，编号预览经用户确认且新截图复核通过，已保存校准')
        self.log(f'{context}：已复核并保存确认的地块位置。')
        return True

    def wait(self, seconds):
        if seconds >= 1:
            self.log(f'等待 {seconds:g} 秒（界面动画或操作间隔）。')
        if self.stop.wait(seconds):
            raise FarmStopped('已暂停。')

    def screenshot(self, *, timeout_for=None):
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        self._probe_capture = None
        if isinstance(self.vision, FarmVision):
            self.vision.clear_normalization_capture()
        started = time.monotonic()
        target = getattr(self.device, 'device', None)
        self.last_capture_started = started
        limits = {'timeout_for': timeout_for} if timeout_for is not None else {}
        self.last_image = self.device.screenshot('farm_current', **limits)
        self._page_in_capture = self._reward_in_capture = None
        if type(self.vision) is FarmVision:
            self.vision.bind_normalization_capture(self.last_image)
        if getattr(self, '_timer_measure_start', None) is not None:
            self._timer_snapshot_count += 1
        if isinstance(getattr(self.device, 'screen_size', None), tuple) and isinstance(self.vision, FarmVision):
            positions = self.device.page_positions('farm')
            if self.vision.positions is not positions:
                self.vision.calibrated_board = None
                self.vision.last_adaptive_image = None
                self.vision.verified_garden_frame = None
                self.vision.rimless_reference = None
                self.vision.repeated_board_reference = None
            self.vision.positions = positions
            self.vision.outfit_positions_provider = getattr(self.device, 'farm_outfit_positions', None)
            self.vision.seedbar_positions = self.device.page_positions('farm_seedbar')
            if target and self.device.device == target and self.last_image.size == self.device.screen_size:
                identity = self.daily_grid_identity()
                if identity and identity.get('fingerprint'):
                    self._probe_capture = (self.last_image, started, target, identity, positions)
        elapsed = time.monotonic() - started
        monitor.capture(self.last_image, getattr(self, 'phase', ''), elapsed)
        if elapsed >= 1:
            self.log(f'手机截图获取完成，耗时 {elapsed:.1f} 秒。')
        # Gate 17B（P0-4）：把设备层「拍照 / 传回 / 解码」毫秒拆分写进运行日志（紧凑单行），
        # 便于真机量化后续采集提速空间（不改任何采集逻辑与超时）。
        timing = getattr(self.device, 'last_screenshot_timing', None)
        if timing:
            self.log(f'截图分段耗时：{timing}')
        return self.last_image

    def slow_mode_enabled(self):
        return self.live_setting('slow_mode', self.slow_mode)

    @staticmethod
    def transition_sample(image, focus=None):
        width, height = image.size
        if focus is None:
            # Use most of the screen during page navigation, excluding system bars.
            box = (0, height//16, width, height*15//16)
        else:
            left, top, right, bottom = focus
            box = (round(left*width/VIRTUAL[0]), round(top*height/VIRTUAL[1]),
                   round(right*width/VIRTUAL[0]), round(bottom*height/VIRTUAL[1]))
        body = image.crop(box)
        return np.asarray(body.convert('L').resize((144, 240), Image.Resampling.BOX), dtype=np.int16)

    def transition_screenshot(self, *, focus=None):
        if not self.slow_mode_enabled():
            return self.screenshot()
        self.wait(1.0)
        previous = self.transition_sample(self.screenshot(), focus)
        for _ in range(4):
            self.wait(.5)
            image = self.screenshot()
            current = self.transition_sample(image, focus)
            changed = np.abs(current - previous) >= 18
            tiles = changed.reshape(8, 30, 6, 24).mean(axis=(1, 3))
            if changed.mean() <= .025 and tiles.max() <= .12:
                return image
            previous = current
        raise FarmNeedsReview('慢速兼容模式：连续截图仍有明显变化，请等手机画面稳定后复查。')

    def record_decision(self, stage, image, status, *, _monitor_ms=None, **facts):
        if not hasattr(self, '_decision_trace'):
            self._decision_trace = {}
        self._decision_trace[stage] = (image, dict(stage=stage, status=status, **facts))
        monitor.decision(image, self._decision_trace[stage][1], _monitor_ms)

    def diagnostic(self, reason):
        if self.last_image is not None:
            monitor.problem(self.last_image, reason)
            try:
                path = save_diagnostic(self.last_image, self.data)
                recorded = getattr(self, '_decision_trace', {})
                if recorded or self.phase != 'idle':
                    decisions = []
                    for stage in DECISION_STAGES:
                        if stage in recorded:
                            frame, entry = recorded[stage]
                            decisions.append(dict(entry, current_frame=frame is self.last_image))
                        else:
                            status = 'blocked' if stage == 'action' else 'not_attempted'
                            decisions.append(dict(stage=stage, status=status, current_frame=False))
                    if reason:
                        decisions[-1]['detail'] = str(reason)
                    details = []
                else:
                    # A manually requested diagnostic has no runtime trace.
                    decisions = []
                    details = self.vision.recognition_details(self.last_image)
                self.log(f'诊断原图：{path}；原因：{reason}')
                marked = self.vision.diagnostic_image(self.last_image, details, self.last_click, self.phase,
                                                      decisions=decisions)
                marked_path = path.with_name(path.stem + '_marked.jpg')
                marked.save(marked_path, 'JPEG', quality=75)
                report = dict(schema_version=2, reason=str(reason), phase=self.phase, pending_batch=self.pending_phase,
                              virtual_size=list(VIRTUAL), original_size=list(self.last_image.size),
                              last_click=self.last_click, decisions=decisions, matches=details,
                              matches_origin='standalone_recheck' if details else None)
                before_slide = getattr(self, 'seedbar_before_slide', None)
                if before_slide is not None:
                    before_path = path.with_name(path.stem + '_before_slide.jpg')
                    before_slide.convert('RGB').save(before_path, 'JPEG', quality=75)
                    report['seedbar_before_slide'] = before_path.name
                    self.log(f'作物栏滑动前截图：{before_path}')
                path.with_suffix('.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                if decisions:
                    summary = '｜'.join(decision_line(d) for d in decisions)
                else:
                    summary = '辅助复测（非运行决策）：' + '，'.join(
                        f"{MATCH_LABELS.get(d['name'], d['name'])} {d['score']:.3f}/{d['threshold']:.2f}"
                        for d in details)
                self.log(f'诊断标注图：{marked_path}；{summary}。')
                prune_diagnostics(self.data)
            except Exception as exc:
                self.log(f'保存诊断截图失败：{exc}')

    def countdown_text_visible(self, image):
        # An OCR-only timer cannot be confirmed closed from the clock score alone.
        try:
            return any(parse_crop_countdown(read(image), self.crop_name, self.minutes) is not None
                       for read in (self.popup_text, self.popup_countdown_text))
        except FarmStopped:
            raise
        except Exception as exc:
            raise FarmNeedsReview(f'无法核对上一次点击的倒计时是否已关闭：{exc}') from exc

    def confirmed_basket(self, image):
        if image is not self.confirmed_harvest_frame:
            return False
        basket, bar = self.vision.overlay_scores(image)
        return (basket >= .95 and bar < .72 and self.vision.countdown_popup_score(image) < .80
                and self.vision.harvest_label_score(image) >= .92 and not self.is_reward_popup(image))

    def prepare_batch_probe(self, image, batch, expected, *, previous_state=None):
        """Use current-frame plot coordinates and navigate only after a fresh recheck."""
        def unavailable(reason):
            if batch == '恢复抽查':
                return FarmBatchConflict(f'恢复抽查未完成，本轮未发送批量点击：{str(reason).rstrip("。")}。')
            return PostBatchGardenUnavailable(batch, reason)

        clock = self.vision.countdown_popup_score(image)
        check_timer_text = previous_state == 'growing' and clock < .80
        verify_closed_grid = False
        for attempt in range(2):
            basket, bar = self.vision.overlay_scores(image)
            panel_open = previous_state is not None or basket >= .80 or bar >= .72 or clock >= .80
            if attempt and check_timer_text and not panel_open:
                panel_open = self.countdown_text_visible(image)
            try:
                if panel_open:
                    harvest_response = previous_state == 'mature' and self.confirmed_basket(image)
                    if harvest_response:
                        self.confirmed_harvest_frame = None
                        verify_closed_grid = True
                        self.log('已确认本次抽查的收获篮和可收获提示，关闭面板后复核地块。')
                    elif image is not self.confirmed_countdown_frame:
                        try:
                            self.vision.board_position(image)
                        except GardenPositionUnavailable:
                            # Some outfits hide both the garden anchor and the
                            # board when a just-probed empty plot opens its tray.
                            # Only this exact response can authorize dismissal.
                            if (previous_state != 'empty' or image is not self.confirmed_seedbar_response
                                    or bar < .90 or basket >= .80 or clock >= .80
                                    or self.vision.seedbar_box(image) is None or self.is_reward_popup(image)):
                                raise
                            self.confirmed_seedbar_response = None
                            verify_closed_grid = True
                            self.log(f'{batch}后作物栏挡住花园定位；确认是刚才的抽查响应，先关闭再复核地块。')
                    self.log(f'{batch}后确认有面板，关闭后重新定位地块。')
                    image = (self.dismiss_garden_overlay(first_response=image) if harvest_response
                             else self.dismiss_garden_overlay())
                    if check_timer_text and self.countdown_text_visible(image):
                        raise FarmNeedsReview('上一次点击的倒计时仍未关闭，已保留待确认记录。')
                    check_timer_text = panel_open = False
                paired = getattr(self, '_paired_full_grid', None)
                if (isinstance(self.vision, FarmVision) and (paired is None or paired[0] is not image)
                        and self.reuse_stationary_full_grid(image, self.vision.bgr(image))):
                    paired = self._paired_full_grid
                same_proven_grid = (paired is not None and paired[0] is image
                                    and list(map(tuple, paired[2])) == expected)
                if verify_closed_grid and not same_proven_grid and list(self.vision.detect_grid(image)) != expected:
                    raise FarmNeedsReview('关闭面板后地块与本轮记录不一致，已保留待确认记录。')
                return self.probe_points(image)
            except PostBatchGardenUnavailable:
                raise  # Already classified for the scheduler's short post-batch retry.
            except GardenPositionUnavailable as exc:
                size = getattr(image, 'size', None)
                if attempt:
                    if panel_open or self.navigation(self.vision.bgr(image), 'go_space')[1] is None:
                        raise unavailable(exc) from exc
                    if isinstance(self.vision, FarmVision) and self.garden_page(image)[0] == 'garden':
                        self.log(f'{batch}后仍在自己的花园，原地复核，不复位、不重放批量点击。')
                        try:
                            image = self.recheck_home_grid(image)
                        except GardenCalibrationRequired:
                            recentered = self.recenter_pending_batch(self.last_image, expected, required_phase=batch)
                            if recentered is None:
                                raise
                            image = recentered
                        image = self.detect_daily_grid(image)
                        if list(self.vision.grid) != expected:
                            raise GardenCalibrationRequired('原地复核发现地块编号变化，未抽查，不重放批量操作。')
                        return self.probe_points(image)
                    self.log(f'{batch}后地块仍无法确认（截图 {size}）：{exc} '
                             '复位后重新定位，不重发批量点击。')
                    try:
                        image = self.detect_daily_grid(self.reset_garden(image))
                        if list(self.vision.grid) != expected:
                            raise FarmNeedsReview('复位后地块与本轮记录不一致，已保留待确认记录。')
                        return self.probe_points(image)
                    except GardenPositionUnavailable as reset_error:
                        raise unavailable(reset_error) from reset_error
                self.log(f'{batch}后暂未确认地块（截图 {size}）：{exc} 等待动画后重新截图。')
            self.wait(.75)
            image = self.transition_screenshot()
            previous_state = None
            clock = self.vision.countdown_popup_score(image)

    def recenter_pending_batch(self, image, expected=None, *, required_phase=None):
        """One proven off-screen recovery, without unlocking or replaying a batch."""
        if (image is None or not isinstance(self.vision, FarmVision)
                or self._pending_batch_recenter_grid is not None or self.stop.is_set()):
            return None
        try:
            pending = json.loads((self.data / 'farm_pending.json').read_text(encoding='utf-8'))
            grid = pending['grid']
            batch = pending['phase']
        except (OSError, KeyError, TypeError, ValueError):
            return None
        full_board = [(row, col) for row in range(6) for col in range(4)]
        if (not isinstance(grid, list) or any(not isinstance(p, list) or len(p) != 2
                or any(type(n) is not int for n in p) for p in grid)
                or sorted(map(tuple, grid)) != full_board
                or batch not in ('收获', '播种') or (required_phase is not None and required_phase != batch)
                or pending.get('crop') != self.crop_name
                or (expected is not None and list(map(tuple, grid)) != list(map(tuple, expected)))):
            return None

        def witness(shot):
            frame = self.vision.bgr(shot)
            if (self.garden_page(shot, normalized_frame=frame)[0] != 'garden'
                    or not self.vision.clear_garden_frame(shot, frame, anchor_confirmed=True)
                    or self.is_reward_popup(shot)):
                return None
            return clipped_corner_candidates(frame)

        before = witness(image)
        if before is None:
            return None
        self.wait(.3)
        fresh = self.transition_screenshot()
        if image is fresh or fresh.size != image.size:
            return None
        after = witness(fresh)
        if (after is None or before[0] != after[0]
                or not any(same_plot_centers(a, b, 7) for a in before[1] for b in after[1])
                or self.stop.is_set() or self.foreground_bundles() != {STAR_BUNDLE}):
            return None
        self._pending_batch_recenter_grid = list(map(tuple, grid))
        self.log(f'{batch}待确认：两张独立截图证实同一边的地块中心出屏；仅回园复位一次，随后抽查，不重发{batch}。')
        return self.reset_garden(fresh)

    def close_overlay(self, image, force=False, *, page_only=False):
        # The actual response to a verified plot tap can obscure the grid.
        # Do not require a grid under a known overlay, but never carry this
        # exception to another frame. Dismissal and the clean grid are rechecked.
        if image is not self.confirmed_countdown_frame and image is not self.confirmed_harvest_frame:
            self.vision.board_position(image)
        basket, bar = self.vision.overlay_scores(image)
        clock = self.vision.countdown_popup_score(image)
        if not force and basket < .80 and bar < .72 and clock < .80:
            return image
        self.log(f'检查界面：篮子 {basket:.3f}，作物栏 {bar:.3f}，倒计时图标 {clock:.3f}；关闭残留面板。')
        capture = getattr(self, '_probe_capture', None)
        options = {'page_only': True} if page_only else {}
        if (capture and capture[0] is image and self.last_image is image
                and image is self.confirmed_countdown_frame and not self.slow_mode_enabled()
                and capture[2] == getattr(self.device, 'device', None)
                and capture[3] == self.daily_grid_identity()
                and time.monotonic() - capture[1] <= CURRENT_PROBE_FRAME_SECONDS):
            options['first_response'] = image
        image = self.dismiss_garden_overlay(**options)
        if not page_only:
            self.vision.board_position(image)
        self.log('已确认回到花园操作画面。')
        return image

    def finish_countdown(self, image):
        if (getattr(self, 'defer_countdown_cleanup', False) is True
                and image is self.last_image and image is self.confirmed_countdown_frame):
            self.deferred_countdown_frame = image
        else:
            # A confirmed crop timer has already completed the gardening work.
            # Cleanup only needs to prove the panel closed on our garden; it
            # must not re-enumerate mature/seedling tiles before scheduling.
            timer_confirmed = (image is getattr(self, 'confirmed_countdown_frame', None)
                               and getattr(self, 'observed_maturity_at', None) is not None)
            self.close_overlay(image, force=True, **({'page_only': True} if timer_confirmed else {}))

    def review_timer_panel(self, image, bar, clock, basket, *, frame=None):
        """On conflict use only clock-local OCR. Never choose a tray from a timer."""
        if clock < .80 or not isinstance(self.vision, FarmVision):
            return None
        if not bar and not getattr(self.vision, 'seedbar_evidence', {}).get('cache_rejected'):
            return None
        if frame is None:
            frame = self.vision.bgr(image)
        review = self.vision.timer_tray_review(frame, bar, clock)
        if review is None:
            return None
        reason = (review['cache_rejected'] or {}).get('reason', '两个面板同时命中')
        self.log(f'作物栏与倒计时识别冲突：{reason}；忽略作物栏缓存复查，'
                 f'作物栏 {review["uncached_score"]:.3f}，时钟 {clock:.3f}。')
        # Gate 9B：同一轮内连续 2 次「无多个作物图标」冲突 → 自动清理脏的 runtime_tray 缓存
        if '没有多个作物图标' in str(reason):
            self._tray_conflict_streak = int(getattr(self, '_tray_conflict_streak', 0)) + 1
            if self._tray_conflict_streak >= 2:
                self._tray_conflict_streak = 0
                positions = getattr(self.vision, 'seedbar_positions', None)
                cleared = False
                try:
                    if positions is not None and hasattr(positions, 'clear_runtime_tray'):
                        cleared = bool(positions.clear_runtime_tray())
                except Exception as exc:
                    self.log(f'自动清除作物栏缓存失败（忽略）：{type(exc).__name__}: {exc}')
                if cleared:
                    self.log('连续 2 次作物栏与倒计时冲突（无多个作物图标），'
                             '已自动清除作物栏自动定位缓存。')
        try:
            remaining = parse_crop_countdown(self.popup_countdown_text(image), self.crop_name, self.minutes)
        except FarmStopped:
            raise
        except Exception as exc:
            self.log(f'冲突复核的倒计时 OCR 失败：{exc}')
            remaining = None
        if review['tray_confirmed'] or basket or remaining is None:
            reason = ('排除缓存后仍有多个面板' if review['tray_confirmed'] or basket
                      else '未读到唯一有效的倒计时')
            self.record_decision('structure', image, 'overlay_conflict', **review,
                                 remaining_seconds=remaining, detail=reason)
            raise PanelRecognitionConflict(reason)
        return remaining, review

    def dismiss_garden_overlay(self, *, page_only=False, first_response=None, timer_only=False):
        """Never tap a presumed blank part of a skin. Back is bounded and verified."""
        timers = []

        def panel(image):
            basket, bar = self.vision.overlay_scores(image)
            clock = self.vision.countdown_popup_score(image)
            review = self.review_timer_panel(image, bar >= .72, clock, basket >= .80)
            if review is not None:
                bar = 0.
            if timer_only and clock >= .80:
                if clock < .90 or basket >= .80:
                    raise PanelRecognitionConflict('残留倒计时面板无法唯一确认')
                try:
                    remaining = (review[0] if review is not None else
                                 parse_crop_countdown(self.popup_countdown_text(image), self.crop_name, self.minutes))
                except FarmStopped:
                    raise
                except Exception as exc:
                    raise PanelRecognitionConflict('残留面板的倒计时 OCR 失败') from exc
                now = time.monotonic()
                if remaining is None or (timers and abs(now + remaining - timers[0]) > 5):
                    raise PanelRecognitionConflict('两帧未确认同一个残留倒计时')
                timers.append(now + remaining)
            hits = [kind for kind, found in (('篮子', basket >= .80),
                    ('作物栏', bar >= .72), ('倒计时', clock >= .80)) if found]
            return hits[0] if len(hits) == 1 else ('不明确' if hits else None)

        def foreground():
            if self.stop.is_set():
                raise FarmStopped('已暂停。')
            if set(self.foreground_bundles()) != {STAR_BUNDLE}:
                if self.pending_phase:
                    raise recovery_error('未确认星空独占前台，保留待核对批次，不发送返回键。')
                raise FarmForegroundUnavailable('未确认星空独占前台；不发送返回键，交由恢复流程重新进入。')

        def clean_or_space(image):
            page, _, _ = self.garden_page(image)
            if page == 'garden':
                if page_only:
                    return image
                try:
                    self.check_home_grid(image)
                except GardenPositionUnavailable as exc:
                    try:
                        return self.recheck_home_grid(image, label='关闭面板后原地复核',
                                                      initial_error=exc, first_popup_checked=True)
                    except (GardenCalibrationRequired, GardenReturnRequired) as retry_error:
                        raise recovery_error(f'关闭面板后仍未确认同一花园网格；交由恢复流程复查：{retry_error}') from None
                return image
            if page == 'space':
                foreground()
                try:
                    return self.return_from_space(image, page_only=True) if page_only else self.return_from_space(image)
                except GardenReturnRequired as exc:
                    raise recovery_error(f'返回后仍未能确认回园，不继续导航：{exc}') from None

        def recovery_error(message):
            if self.pending_phase and getattr(self, 'phase', None) == 'inspect':
                return FarmBatchConflict(f'恢复抽查未完成，本轮未发送批量点击：{message}')
            if self.pending_phase:
                return PostBatchGardenUnavailable(self.pending_phase, message)
            return FarmNeedsReview(message)

        foreground()
        first = first_response if first_response is not None else self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
        kind = panel(first)
        if self.is_reward_popup(first):
            raise recovery_error('检测到奖励弹窗，不点击、不领取；交由恢复流程重新进入。')
        if not kind:
            clean = clean_or_space(first)
            if clean is not None:
                return clean
        if kind and kind != '不明确':
            fresh = self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
            fresh_kind = panel(fresh)
            stable_size = first is not fresh and first.size == fresh.size
            if stable_size and fresh_kind is None and not self.is_reward_popup(fresh):
                foreground()
                clean = clean_or_space(fresh)
                if clean is not None:
                    return clean
            if stable_size and fresh_kind == kind and not self.is_reward_popup(fresh):
                if timer_only and (kind != '倒计时' or len(timers) != 2):
                    raise PanelRecognitionConflict('没有两张独立截图确认残留倒计时')
                foreground()
                self.log(f'连续两帧确认{kind}面板，发送一次系统返回键，不点击推测位置。')
                if self.stop.is_set():
                    raise FarmStopped('已暂停。')
                self.garden_input((), 'shell', 'uitest', 'uiInput', 'keyEvent', 'Back')
                for delay in (.6, 1.0):
                    self.wait(delay)
                    foreground()
                    image = self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
                    if not panel(image) and not self.is_reward_popup(image):
                        clean = clean_or_space(image)
                        if clean is not None:
                            return clean
        if timer_only:
            raise PanelRecognitionConflict('残留面板或返回花园的结果未确认，请手动关闭面板后再试')
        raise recovery_error('面板状态未确认，不重复发键或补点；交由恢复流程重新进入，保留待核对批次。')

    def reuse_stationary_full_grid(self, image, frame):
        if not hasattr(self, 'device') or not hasattr(self, 'data'):
            return False
        scope = self.daily_grid_identity()
        if not scope or not scope.get('fingerprint') or self.slow_mode_enabled():
            return False
        old, legacy = self.read_daily_grid(scope)
        if legacy or not old or len(old) != MAX_DEVICE_BATCH:
            return False
        store = self.vision.outfit_positions()
        record = store.values.get('farm_runtime_layout') if store else None
        if not isinstance(record, list) or len(record) != 2:
            return False
        layout = confirmed_layout(record[1])
        if layout is None:
            return False
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        samples = store.values.get('farm_surface_samples')
        shift = match_surface_samples(gray, layout, samples)
        small_shift = (shift is not None and nearby_plot_centers(
            layout, layout.translated(*shift), horizontal=.18, vertical=.22)
            and matches_outfit(outfit_view(frame), record[0]))
        if not small_shift:
            # The app can reopen the same board at a translated camera pose.
            # Establish the displacement independently on both sides, then
            # require the translated scenery and current soil/rim to agree.
            shift = match_surface_samples(gray, layout, samples, wide_vertical=True)
            if shift is None or abs(shift[0]) > .18*layout.dx:
                return False
            aligned = cv2.warpAffine(frame, np.float32([[1, 0, -shift[0]], [0, 1, -shift[1]]]),
                                     (frame.shape[1], frame.shape[0]))
            if not matches_outfit(outfit_view(aligned), record[0]):
                return False
        layout = layout.translated(*shift)
        if (not board_centers_are_safe(layout, frame, clipped=not board_is_visible(layout, frame))
                or not self.vision.clear_garden_frame(image, frame)
                or self.is_reward_popup(image)):
            return False
        try:
            visible, unclear = self.vision.detect_grid(
                image, allow_uncertain=True, layout=layout, calibrated=True, normalized_frame=frame)
        except (FarmStopped, GardenPositionUnavailable):
            return False
        if len(visible) < MAX_DEVICE_BATCH // 2 or sorted(set(visible) | set(unclear)) != list(map(tuple, old)):
            return False
        if not small_shift and unclear:
            soil = soil_pixels(frame)
            if soil_support(soil, layout) < 21 or not front_edges_match(soil, layout):
                return False
        self._clean_probe_frame = image
        self._paired_full_grid = (image, scope, old)
        self.vision.remember_verified_frame(image, layout, from_outfit_profile=True,
                                            unchanged_pose=True, from_runtime_cache=True)
        self.log('命中自动定位缓存：底座两侧已对齐，复用同设备今日地块记录。')
        return True

    def check_home_grid(self, image, *, normalized_frame=None):
        if not isinstance(self.vision, FarmVision):
            self.vision.board_position(image)
            return
        frame = self.vision.bgr(image) if normalized_frame is None else normalized_frame
        if self.reuse_stationary_full_grid(image, frame):
            return
        layout = self.vision.board_layout(image, normalized_frame=frame)
        if any(not (0 <= x < VIRTUAL[0] and 0 <= y < VIRTUAL[1])
               for x, y in (layout.point(r, c) for r, c in ((0, 0), (0, 3), (5, 0), (5, 3)))):
            raise GardenViewportUnsafe('当前已定位的网格有实际地块中心出屏。')

    def recenter_edge_margin_pair(self, first, fresh):
        """Recover a proven edge-margin deadlock; never authorize plot touches."""
        if (getattr(self, '_edge_margin_recentered', False) or self.stop.is_set()
                or first is fresh or first.size != fresh.size
                or self.pending_phase or (self.data / 'farm_pending.json').exists()):
            return None
        witnesses = []
        for shot in (first, fresh):
            frame = self.vision.bgr(shot)
            if (self.garden_page(shot, normalized_frame=frame)[0] != 'garden'
                    or not self.vision.clear_garden_frame(shot, frame, anchor_confirmed=True)
                    or self.is_reward_popup(shot)):
                return None
            witness = clipped_corner_candidates(frame, include_margin=True)
            if witness is None:
                return None
            witnesses.append(witness)
        before, after = witnesses
        if (before[0] != after[0]
                or not any(same_plot_centers(a, b, 7) for a in before[1] for b in after[1])
                or self.stop.is_set() or self.foreground_bundles() != {STAR_BUNDLE}):
            return None
        self._edge_margin_recentered = True
        self.log('两张独立截图确认同侧边角地块安全余量不足；仅回园复位一次，再按新画面定位，不点击边角地块。')
        return self.reset_garden(fresh)

    def recheck_home_grid(self, image, *, label='花园原地复查', initial_error=None, retry_pair=True,
                          first_popup_checked=False, first_frame=None):
        """Page arrival is already known; do not navigate just to recover grid proof."""
        previous = None
        earlier = None
        options = []
        page = 'garden'
        error = initial_error
        for i in range(3):
            frame = first_frame if i == 0 else None
            if i:
                self.wait(.3)
                image = self.transition_screenshot()
                frame = self.vision.bgr(image)
                page, _, _ = self.garden_page(image, normalized_frame=frame)
                if page != 'garden':
                    previous = None
                    earlier = None
                    options = []
                    continue
                error = None
            if error is None:
                try:
                    self.check_home_grid(image, normalized_frame=frame)
                    return image
                except GardenPositionUnavailable as exc:
                    error = exc
            if label != '花园原地复查':
                self.log(f'{label}（{i+1}/3）：{str(error).split("。", 1)[0]}；核对地块网格。')
            if not (i == 0 and first_popup_checked) and self.is_reward_popup(image):
                raise FarmNeedsReview('检测到「图鉴等级奖励」弹窗，未点击地块。') from error
            if not isinstance(self.vision, FarmVision):
                raise error
            if frame is None:
                frame = self.vision.bgr(image)
            if not self.vision.clear_garden_frame(image, frame, anchor_confirmed=True):
                self.log(f'{label}（{i+1}/3）：当前帧无法确认花园无遮挡，不用于核对网格。')
                previous = None
                earlier = None
                options = []
                continue
            if i:
                self._clean_probe_frame = image
            if previous is image:
                continue
            if previous is not None and previous.size == image.size:
                if self.vision.confirm_edge_count_pair(previous, image):
                    self.log('两帧逐格露土确认 24 块地；边角仅计数，使用安全内侧地块抽查，不回园复位。')
                    return image
                recovered = self.recenter_edge_margin_pair(previous, image)
                if recovered is not None:
                    return recovered
                rimless = self.vision.confirm_rimless_pair(previous, image)
                if rimless and self.reuse_paired_grid(image, frame):
                    self.cache_verified_grid(image, frame)
                    return image
                if rimless and self.vision.complete_round_fit(image, frame, self.vision.verified_garden_frame[1]):
                    self.log('原地两帧复核：接缝和露土确认同一地块网格。')
                    return image
                if options and not rimless:
                    shift = board_surface_shift(self.vision.bgr(previous), frame, options[0])
                    if (shift is not None
                            and nearby_plot_centers(options[0], options[0].translated(*shift))
                            and self.vision.confirm_round_fit(image, options, shift) is not None):
                        self.log('原地两帧复核：同一网格确认 24 块地。')
                        return image
                if self.vision.confirm_repeated_pair(previous, image):
                    self.log('原地两帧复核：地块间距、接缝和露土一致，确认 24 块地。')
                    self.cache_verified_grid(image, frame)
                    return image
                if not rimless and (self.vision.confirm_expanded_front_pair(previous, image)
                                    or (earlier is not None
                                        and self.vision.confirm_expanded_front_pair(earlier, image))):
                    self.log('原地复核：两张截图的接缝、露土和前沿一致，确认网格。')
                    if self.reuse_paired_grid(image, frame):
                        self.cache_verified_grid(image, frame)
                    return image
                if rimless and (i == 2 or not retry_pair):
                    # A normal grid can have fewer than 24 unlocked plots.
                    # Give the full-grid path the remaining fresh frame first,
                    # but preserve partial-grid verification if it stays partial.
                    self.log('原地两帧复核：确认同一网格，继续核对已解锁地块。')
                    return image
                if not retry_pair:
                    break
            earlier, previous = previous, image
            if i < 2:
                options = self.vision.round_fit_candidates(image)
        if page == 'garden':
            raise GardenCalibrationRequired(
                '已确认在自己的花园，但无法唯一确认地块落点；没有离开花园。'
                '请点击「重新检测地块」，必要时标出四个角落地块中心。') from error
        raise GardenReturnRequired(
            '原地复核时画面已变化，未再自动导航。请回到自己的花园后重新启动。') from error

    def locate_open_garden(self, image, *, recover_basket=False):
        frame = self.vision.bgr(image) if isinstance(self.vision, FarmVision) else None
        try:
            self.check_home_grid(image, normalized_frame=frame)
            return image
        except GardenPositionUnavailable as error:
            if self.is_reward_popup(image):
                raise FarmNeedsReview('检测到“图鉴等级奖励”弹窗，暂未确认花园位置。') from error
            page, _, _ = self.garden_page(image, normalized_frame=frame)
            if page == 'space':
                return self.return_from_space(image)
            # An old failed probe can leave the timer covering both the grid and
            # the navigation button. Require two matching clock+OCR observations,
            # then use the same one-Back and clean-garden checks as other panels.
            if (frame is not None and self.vision.countdown_popup_score(image, normalized_frame=frame) >= .90):
                self.log('地块被倒计时面板遮挡，先复核两帧时钟与倒计时数字，不按旧地块坐标操作。')
                return self.dismiss_garden_overlay(first_response=image, timer_only=True)
            basket, bar = self.vision.overlay_scores(image) if recover_basket else (0, 0)
            recover = basket >= .95 and bar < .72 and self.vision.harvest_label_score(image) >= .92
            if not recover and page == 'garden':
                if isinstance(error, GardenViewportUnsafe):
                    self.log('实际落点出屏，取一张新截图确认是否需要复位。')
                    self.wait(.3)
                    fresh = self.transition_screenshot()
                    if fresh is image or fresh.size != image.size:
                        raise GardenCalibrationRequired('没有同一尺寸的独立截图确认落点出屏，未执行复位。') from error
                    image = fresh
                    page, _, _ = self.garden_page(image)
                    if page == 'space':
                        return self.return_from_space(image)
                    if page == 'garden':
                        try:
                            self.check_home_grid(image)
                            return image
                        except GardenViewportUnsafe:
                            return self.reset_garden(image)
                        except GardenPositionUnavailable as fresh_error:
                            return self.recheck_home_grid(image, initial_error=fresh_error)
                    raise GardenReturnRequired('画面变化后未确认花园；没有执行复位。') from error
                self.log('已确认在自己的花园；单帧未定位，原地复核两张独立截图，不离开花园。')
                return self.recheck_home_grid(image, initial_error=error, first_popup_checked=True,
                                              first_frame=frame)
            if not recover:
                raise
        self.log('已确认鸿蒙星空的收获篮和“可收获”标签，先关闭面板，再重新定位地块。')
        try:
            image = self.dismiss_garden_overlay()
        except PanelRecognitionConflict:
            raise
        except FarmNeedsReview as error:
            raise GardenPositionUnavailable(str(error)) from error
        return self.locate_open_garden(image)

    def require_calibration_frame(self, image):
        """A blank capture is not evidence of a missing board or of a lock."""
        gray = np.asarray(image.convert('L').resize((64, 96)))[4:90, 2:62]
        if float(np.percentile(gray, 99)) < 18 or int(gray.max()) - int(gray.min()) < 8:
            raise GardenPositionUnavailable('截图为空白或过暗，未校准、未点击。请检查手机是否锁屏，画面恢复后重试。')
        frame = self.vision.bgr(image)
        if (not self.vision.is_garden_frame(frame) or self.navigation(frame, 'return_garden')[1] is not None
                or self.is_reward_popup(image)):
            raise GardenPositionUnavailable('未确认是自己的花园，或有弹窗遮挡，未校准、未点击。请回到自己的花园后重试。')

    def locate_order_garden(self, image):
        page, _, _ = self.garden_page(image)
        if page == 'space':
            image = self.return_from_space(image, page_only=True)
            page = 'garden'
        if page != 'garden':
            raise GardenPositionUnavailable('未确认在自己的花园，未打开订单。')
        if self.is_reward_popup(image):
            raise FarmNeedsReview('检测到图鉴等级奖励弹窗，未打开订单。')
        basket, bar = self.vision.overlay_scores(image)
        if basket >= .80 or bar >= .72 or self.vision.countdown_popup_score(image) >= .80:
            raise FarmNeedsReview('收获篮、作物栏或倒计时面板仍在显示，未点击订单入口。请关闭面板后重试。')
        return image

    def prepare_order_garden(self):
        return self.prepare_garden(page_only=True)

    def prepare_garden(self, *, page_only=False):
        self.phase = 'prepare_garden'
        self._edge_margin_recentered = False
        self._prepared_foreground_frame = None
        if not page_only and getattr(self, '_timer_measure_start', None) is None:
            self._timer_measure_start = time.perf_counter()
            self._timer_snapshot_count = 0
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        self.last_image = None
        self.last_capture_started = None
        self.log('正在检查手机界面和花园位置。')
        if self.auto_open and self.overlay_when_star_closed:
            try:
                state = self.device.set_overlay_visibility(False)
                self.log(f'星空打开前悬浮窗：{state}；准备检查并打开鸿蒙星空。')
            except Exception as exc:
                self.log(f'悬浮窗临时隐藏未确认：{exc}；继续检查鸿蒙星空。')
        if self.auto_open:
            try:
                # Gate 20A：进园/切前台前先失效前台缓存，避免沿用上一轮旧判定
                current = self.refresh_foreground_bundles()
            except FarmDeviceLocked:
                raise
            except Exception as exc:
                raise FarmForegroundUnavailable(f'无法确认前台应用：{exc}') from exc
            launch_foreground_retries = 0
            if STAR_BUNDLE not in current:
                self.log('鸿蒙星空不在前台，尝试打开其元服务。')
                if not page_only:
                    self._timer_measure_start = time.perf_counter()
                    self._timer_snapshot_count = 0
                try:
                    self.device.start_star_service()
                    launch_foreground_retries = 2
                except FarmDeviceLocked:
                    raise
                except Exception as exc: self.log(f'直接启动未成功，将检查桌面卡片：{exc}')
                # Gate 20A：刚拉起/切换前台，前台判定必须重新查询（不复用切换前缓存）
                self.invalidate_foreground_cache()
                current = None
            else:
                self.log('已检测到鸿蒙星空在前台。')
            deadline = time.monotonic() + 40
            card_attempted = False
            last_boundary_error = None
            early_visual_retry_used = False
            while time.monotonic() < deadline:
                if current is None:
                    try:
                        # Gate 20A：等待前台切换期间每次重新查询，不复用旧缓存
                        current = self.refresh_foreground_bundles()
                    except FarmDeviceLocked:
                        raise
                    except Exception as exc:
                        self.log(f'前台应用检查暂未成功：{exc}')
                        current = set()
                if not current and launch_foreground_retries:
                    # A successful launch can briefly leave the foreground query empty.
                    # Retry only the query, never capture or tap an unconfirmed screen.
                    launch_foreground_retries -= 1
                    self.log('星空启动切换中，0.3 秒后快速复查前台；不额外截图。')
                    current = None
                    self.wait(.3)
                    continue
                if current:
                    launch_foreground_retries = 0
                if STAR_BUNDLE in current:
                    image = self.transition_screenshot()
                    captured = image
                    try:
                        image = (self.locate_order_garden(image) if page_only
                                 else self.locate_open_garden(image, recover_basket=True))
                    except GardenCalibrationRequired:
                        raise
                    except GardenReturnRequired:
                        raise
                    except GardenPositionUnavailable as exc:
                        last_boundary_error = exc
                        if self.last_image is not image:
                            # Recovery was already attempted on the original frame.
                            raise
                        if not page_only and not early_visual_retry_used:
                            # A cold-start frame may show the transition before the board.
                            # Keep the foreground check before any possible tap on the next frame.
                            early_visual_retry_used = True
                            self.log('星空已在前台，首帧尚未确认花园；稍候取新图。')
                            current = None
                            self.wait(.3)
                            continue
                    else:
                        if not page_only and image is captured and current == {STAR_BUNDLE}:
                            self._prepared_foreground_frame = image
                        break
                elif 'com.ohos.sceneboard.desktop' in current and not card_attempted:
                    card_attempted = True
                    if getattr(self.device, 'garden_capture', None) is not None:
                        raise CaptureUnavailable('未能自动打开鸿蒙星空。请打开花园后重新启动种植。')
                    # Check the current screen dimensions before using desktop card bounds.
                    self.screenshot()
                    try:
                        card = self.device.desktop_star_card()
                        if not card:
                            self.log('当前桌面未见星空卡片，尝试返回桌面首页。')
                            self.device.command('shell', 'uitest', 'uiInput', 'keyEvent', 'Home')
                            self.wait(1)
                            card = self.device.desktop_star_card()
                        if card and 'com.ohos.sceneboard.desktop' in self.foreground_bundles():
                            self.log('已确认桌面上的鸿蒙星空卡片，尝试打开。')
                            self.device.click(*card)
                        elif not card:
                            raise FarmStopped('桌面未找到鸿蒙星空卡片，请放置到桌面首页或手动打开。')
                    except FarmStopped:
                        raise
                    except Exception as exc:
                        raise FarmStopped(f'检查或打开桌面星空卡片失败：{exc}') from exc
                if STAR_BUNDLE in current:
                    self.log('鸿蒙星空已在前台，2 秒后重新定位花园。')
                else:
                    self.log('等待鸿蒙星空进入前台，2 秒后重新检查。')
                current = None
                self.wait(2)
            else:
                if self.last_image is None:
                    try:
                        self.screenshot()
                    except Exception as exc:
                        self.log(f'花园打开超时后无法取得诊断截图：{exc}')
                if last_boundary_error is not None:
                    raise GardenPositionUnavailable(
                        f'鸿蒙星空已进入过前台，但花园定位超时。{last_boundary_error} 请手动回到自己的花园并关闭面板。'
                    ) from last_boundary_error
                raise FarmStopped('已尝试打开星空，但未确认进入前台；请检查锁屏、登录或手机界面。')
        else:
            image = self.transition_screenshot()
            image = self.locate_order_garden(image) if page_only else self.locate_open_garden(image)
        if page_only:
            return image
        image = self.close_overlay(image)
        if isinstance(self.vision, FarmVision) and self.vision.last_adaptive_image is image:
            layout = self.vision.calibrated_board.layout
            self.log(f'已按当前画面确认花园布局，地块步长为 ({layout.dx:.1f}, {layout.dy:.1f})。')
        return image

    def phone_point(self, pos, reference=VIRTUAL):
        size = getattr(self.device, 'screen_size', None)
        return map_point(pos, reference, size if isinstance(size, tuple) else REFERENCE_SIZE)

    def swipe(self, start, end, speed, reference=VIRTUAL):
        points = (*self.phone_point(start, reference), *self.phone_point(end, reference))
        self.garden_input((points[:2], points[2:]), 'shell', 'uitest', 'uiInput', 'swipe',
                          *(str(value) for value in points), str(speed))

    def garden_input(self, points, *args, **kwargs):
        self._probe_capture = None
        self._page_in_capture = self._reward_in_capture = None
        if isinstance(self.vision, FarmVision):
            self.vision.clear_normalization_capture()
        if callable(getattr(type(self.device), 'garden_input', None)):
            return self.device.garden_input(points, *args, **kwargs)
        return self.device.command(*args, **kwargs)

    def click(self, pos, reference=VIRTUAL):
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        self._probe_capture = None
        self._page_in_capture = self._reward_in_capture = None
        if isinstance(self.vision, FarmVision):
            self.vision.clear_normalization_capture()
        self.last_click = map_point(pos, reference, VIRTUAL)
        target = self.phone_point(pos, reference)
        if self.phase in ('go_space', 'return_garden'):
            self.log(f'复位点击：{self.phase}，识别坐标 {pos}，手机坐标 {target}。')
        self.device.click(*target)
        monitor.tap(getattr(self, 'last_image', None), self.last_click)

    def live_setting(self, key, default):
        return self.settings_provider().get(key, default) if self.settings_provider else default

    def is_safe_harvest_point(self, pos):
        """Gate 12C：批量收获落点必须落在底部收获篮安全区域内（远离气泡小铲子）。"""
        if pos is None or len(pos) != 2:
            return False
        try:
            x, y = float(pos[0]), float(pos[1])
        except (TypeError, ValueError):
            return False
        left, top, right, bottom = HARVEST_SAFE_ZONE
        return left <= x <= right and top <= y <= bottom

    def safe_batch_harvest_point(self, image, basket):
        """Gate 12C：确认可用于批量收获的安全坐标；确认不了就返回 None（绝不盲点小铲子）。

        优先级：
          1. 底部收获篮模板实测坐标（vision.basket_position 且 icon_evidence 已接受）；
          2. 传入的 basket 仅当它本身就在底部安全区域内才放行；
          3. 气泡右侧小铲子推导坐标（maturity_bubble_button）一律不用于批量收获 ——
             实测会弹出「铲除确认」框，属于高危误触。
        """
        vision = self.vision
        bottom = None
        try:
            bottom = vision.basket_position(image)
        except Exception:  # noqa: BLE001 - 识别异常按未确认处理
            bottom = None
        if bottom is not None and self.is_safe_harvest_point(bottom):
            all_evidence = getattr(vision, 'icon_evidence', {}) or {}
            evidence = all_evidence.get('basket') or {}
            themed = all_evidence.get('basket_theme') or {}
            if evidence.get('accepted') is True or themed.get('accepted') is True:
                return bottom
        if basket is not None and self.is_safe_harvest_point(basket):
            return basket
        return None

    def is_uproot_confirm(self, image):
        """Gate 12C：是否出现「铲除确认」弹窗（OCR 命中铲除关键词）。

        只在画面上存在面板特征（底部篮子/可收获提示/作物栏）时才做 OCR，避免对纯花园
        画面每帧多跑一次 OCR；OCR 异常按「未检测到」处理，绝不因弹窗识别失败中断流程。
        """
        vision = self.vision
        try:
            frame = vision.bgr(image)
            basket, _ = vision.overlay_icon(frame, 'basket')
            label, _ = vision.overlay_icon(frame, 'harvest_label')
            if basket < .70 and label < .70:
                return False
        except Exception:  # noqa: BLE001 - 特征检测失败时仍按 OCR 结果为准
            pass
        try:
            text = self.popup_text(image) or ''
        except FarmStopped:
            raise
        except Exception:  # noqa: BLE001 - OCR 失败按未检测处理
            return False
        compact = re.sub(r'\s+', '', text)
        return any(keyword in compact for keyword in UPROOT_CONFIRM_KEYWORDS)

    def cancel_uproot_confirm(self, image):
        """Gate 12C：检测到铲除确认弹窗 → 立即发送系统 Back 取消关闭，绝不点击确认。

        返回 True 表示确实检测到并已发送 Back。
        """
        if not self.is_uproot_confirm(image):
            return False
        self.log('检测到「铲除确认」弹窗（误触小铲子），立即发送系统返回键（Back）取消关闭，绝不点击确认。')
        try:
            self.garden_input((), 'shell', 'uitest', 'uiInput', 'keyEvent', 'Back')
        except FarmStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - Back 发送失败要如实记录
            self.log(f'铲除确认弹窗取消失败：{type(exc).__name__}: {exc}')
            return True
        self.wait(1.0)
        self.log('已发送系统 Back 取消铲除确认弹窗。')
        return True

    def click_batch(self, pos, count, on_attempt=None, *, harvest=False, chunk_size=None):
        """Pace click start times; account for time spent in the HDC command.

        Gate 20E-Hotfix2：chunk_size 显式指定时按调用方给定批量发送（如满盘确切空地
        20 格一次连播 / 20 连收），底层不再二次切成 SOW_SAFE_CHUNK=4；缺省仍走原安全切分。
        """
        if harvest and not self.is_safe_harvest_point(pos):
            raise FarmNeedsReview(
                f'批量收获落点 {pos} 不在底部收获篮安全区域 {HARVEST_SAFE_ZONE} 内（疑似小铲子），'
                '已拒绝执行，避免误触铲除确认。')
        if isinstance(self.vision, FarmVision):
            self.vision.clear_normalization_capture()
        if self.live_setting('device_batch', self.device_batch):
            # Gate 18C-Hotfix：播种分段落点（每段 ≤4 次），段间复查作物栏是否仍展开；
            # 种完最后一块空地后作物栏自动收起 → 立即停手，绝不对下方「我的背包」继续点击。
            if chunk_size is None:
                chunk = (min(MAX_DEVICE_BATCH, SOW_SAFE_CHUNK)
                         if self.phase == 'sow' else MAX_DEVICE_BATCH)
            else:
                chunk = max(1, min(MAX_DEVICE_BATCH, int(chunk_size)))
            sent = 0
            for offset in range(0, count, chunk):
                if offset:
                    image = self.screenshot()
                    if self.phase == 'sow':
                        target = self.confirm_seed(image)
                        if target is None:
                            self.log(f'批量播种：作物栏已收起（空地已全部种完），提前结束本次播种：'
                                     f'已触摸 {sent}/{count} 次，不再对下方按钮点击。')
                            return sent
                    else:
                        target = self.vision.basket_position(image)
                    if target is None or abs(target[0]-pos[0]) > 12 or abs(target[1]-pos[1]) > 12:
                        raise FarmStopped('批量点击中界面或目标发生变化，请检查手机。')
                step = min(chunk, count - offset)
                self.click_batch_on_device(pos, step, on_attempt)
                sent += step
            return sent
        durations = []; starts = []
        try:
            for index in range(count):
                if self.stop.is_set(): raise FarmStopped('已暂停。')
                started = time.monotonic(); starts.append(started)
                try:
                    self.click(pos)
                finally:
                    durations.append(time.monotonic() - started)
                    if on_attempt:
                        on_attempt()
                if index + 1 < count:
                    interval = self.live_setting('click_interval_ms', self.click_interval * 1000) / 1000
                    self.wait(max(0, interval - (time.monotonic() - started)))
        finally:
            if durations:
                average = statistics.mean(durations)*1000
                actual = statistics.mean(b-a for a,b in zip(starts, starts[1:]))*1000 if len(starts)>1 else 0
                self.log(f'点击测速：已尝试 {len(durations)}/{count} 次，平均命令耗时 {average:.0f} 毫秒，平均起始间隔 {actual:.0f} 毫秒。')
        return len(durations)

    def click_batch_on_device(self, pos, count, on_attempt=None, interval_ms=None, *, reference=VIRTUAL):
        """Send one bounded uinput sequence; never replay if its outcome is uncertain."""
        if self.stop.is_set(): raise FarmStopped('已暂停。')
        if not 1 <= count <= MAX_DEVICE_BATCH:
            raise FarmStopped(f'单次设备端批量点击数量必须在 1 至 {MAX_DEVICE_BATCH} 之间。')
        try:
            x, y = self.phone_point(pos, reference)
        except ValueError as exc:
            raise FarmStopped('批量点击坐标超出屏幕。') from exc
        interval_ms = round(self.live_setting('click_interval_ms', self.click_interval * 1000)) if interval_ms is None else interval_ms
        if not 50 <= interval_ms <= 3000:
            raise FarmStopped('批量点击间隔必须为 50 至 3000 毫秒。')
        down_ms = 40
        args = ['shell', 'uinput', '-T']
        for index in range(count):
            args += ['-d', str(x), str(y), '-i', str(down_ms), '-u', str(x), str(y)]
            if index + 1 < count:
                args += ['-i', str(max(1, interval_ms - down_ms))]
        self.log(f'设备端批量点击：1 条 HDC 请求、{count} 次触摸，目标间隔 {interval_ms} 毫秒；暂停在本组完成后生效。')
        started = time.monotonic()
        if on_attempt: on_attempt()
        try:
            output = self.garden_input(((x, y),), *args, timeout=15 + count * (interval_ms / 1000 + 1))
            events = re.findall(r'(?mi)^[ \t]*touch (down|up)[ \t]+(\d+)[ \t]+(\d+)[ \t\r]*$', output)
            expected = [(action, str(x), str(y)) for _ in range(count) for action in ('down', 'up')]
            downs = sum(action == 'down' for action, _, _ in events)
            ups = sum(action == 'up' for action, _, _ in events)
            if events != expected:
                raise RuntimeError(f'手机端返回按下/抬起 {downs}/{ups} 次，次数、顺序或坐标与预期不一致。')
        except CaptureUnavailable:
            raise
        except Exception as exc:
            raise FarmStopped(f'批量点击结果不确定，未自动重试，请检查手机：{exc}') from exc
        finally:
            if on_attempt: on_attempt()
        self.log(f'设备端批量命令已返回：按下/抬起 {downs}/{ups}，总耗时 {(time.monotonic()-started)*1000:.0f} 毫秒；仍需检查画面。')
        self._full_batch_receipt = count
        monitor.tap(getattr(self, 'last_image', None), pos, count, reference)
        if self.stop.is_set():
            try: self.last_image = self.device.screenshot('farm_pause_after_batch')
            except Exception: pass
            raise FarmStopped('已暂停；当前一组已经发送，请检查画面后再继续。')

    def popup_text(self, image):
        normalized = image.resize(VIRTUAL, Image.Resampling.LANCZOS)
        region = normalized.crop((80, 800, 790, 1250)).resize((1420, 900))
        return self.device.recognize(region, 'farm_popup', 'chi_sim+eng', '11')

    def popup_countdown_text(self, image):
        frame, score, (x, y) = self.vision.locate_countdown(self.vision.bgr(image))
        region = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        if score >= .80:
            # The clock sits immediately before the timer in the moving popup.
            # Include only the digits, excluding the clock and shovel icons.
            left, top = x + 48, max(0, y - 12)
            right, bottom = min(region.width, x + 250), min(region.height, y + 55)
            if right - left >= 180 and bottom - top >= 55:
                try:
                    monitor.ocr_box(image, (COUNTDOWN_ROI[0] + left//2, COUNTDOWN_ROI[1] + top//2,
                                            COUNTDOWN_ROI[0] + right//2, COUNTDOWN_ROI[1] + bottom//2))
                    text = self.device.recognize(region.crop((left, top, right, bottom)),
                                                 'farm_countdown_digits', 'eng', '7')
                    if parse_crop_countdown(text, self.crop_name, self.minutes) is not None:
                        return text
                except FarmStopped:
                    raise
                except Exception:
                    pass  # Keep the existing wider OCR as a fallback.
            region = region.crop((max(0, x-100), max(0, y-190),
                                  min(region.width, x+350), min(region.height, y+70)))
        else:
            # Without a matching icon, limit fallback OCR to the original popup area.
            region = region.crop((0, 0, region.width, 900))
        return self.device.recognize(region, 'farm_countdown', 'chi_sim+eng', '6')

    def is_reward_popup(self, image):
        try:
            current = (type(self.vision) is FarmVision and image is getattr(self, 'last_image', None) and
                       image is getattr(self.vision, '_normalization_image', None))
            pixels = image.tobytes() if current else None
            saved = getattr(self, '_reward_in_capture', None)
            if current and saved is not None and saved[0] is image and saved[1] == pixels:
                return saved[2]
            frame = image.convert('RGB').resize(REFERENCE_SIZE, Image.Resampling.LANCZOS)
            title = frame.crop((370, 450, 890, 570)).resize((1040, 240))
            text = self.device.recognize(title, 'farm_modal_title', 'chi_sim+eng', '11')
            result = '图鉴' in text and '奖励' in text
            if current:
                self._reward_in_capture = (image, pixels, result)
            return result
        except Exception:
            return False



    def calibrate_seedbar(self, image, *, fallback=False):
        positions = getattr(self.vision, 'seedbar_positions', None)
        if (self.seedbar_model_attempted or positions is None or
                not self.live_setting('local_seedbar_model', self.local_seedbar_model)):
            return None
        self.seedbar_model_attempted = True
        with self._local_model_trace() as trace:
            trace.observer = monitor.model_observer(image, 'seed_tray', fallback)
            return self._calibrate_seedbar(image, positions, trace)

    def _calibrate_seedbar(self, image, positions, trace):
        size = getattr(self.device, 'screen_size', image.size)
        # Gate 19A-Hotfix：找作物栏位置用的云端调用单独计时（`_tray_vlm_at`），
        # 与 L2 种子图标兜底（`_l2_vlm_at`）的冷却互不误伤。
        self._tray_vlm_at = time.monotonic()
        context = f'作物栏（{size[0]}×{size[1]}）'
        hint = '请在自己的花园点击空地打开作物栏，关闭遮挡后重试。'
        try:
            preview = image.convert('RGB').resize(VIRTUAL, Image.Resampling.LANCZOS)
            cloud = self._cloud_model_endpoint()
            if cloud is not None:
                candidate = suggest_tray(
                    preview, base_url=cloud['base_url'], api_key=cloud['api_key'],
                    model=cloud['model'], timeout=cloud['timeout'],
                    fallback=cloud.get('fallback'), log=self.log, **trace.options())
            else:
                with model_endpoint(self.data, self.stop, self.log) as (port, key):
                    candidate = suggest_tray(preview, port=port, key=key, **trace.options())
            frame = self.vision.bgr(image)
            tray = None
            if candidate is not None:
                tray = verified_tray(frame, candidate)
                if tray is None or not tray_has_icon_row(frame, tray):
                    tray = refine_tray(frame, candidate)
            if tray is not None:
                if self.stop.is_set():
                    trace.decision('cancelled', '任务已暂停，未保存作物栏范围')
                    raise FarmStopped('已暂停。')
                trace.decision('pending', '当前画面已验证候选，等待新截图复核')
                fresh = self.screenshot()
                fresh_frame = self.vision.bgr(fresh) if fresh.size == image.size else None
                confirmed = verified_tray(fresh_frame, tray) if fresh_frame is not None else None
                if (confirmed is not None and all(abs(a - b) <= 12 for a, b in zip(tray, confirmed)) and
                        tray_has_icon_row(fresh_frame, confirmed) and
                        self.vision.basket_position(fresh) is None and
                        self.vision.countdown_popup_score(fresh) < .80):
                    positions.save(tray=confirmed)
                    self.record_decision('structure', fresh, 'seedbar', source='model_confirmation',
                                         box=confirmed)
                    trace.decision('accepted', '候选范围经当前画面和新截图复核，已保存作物栏范围')
                    self.log(f'{context}：已复核并保存本机模型校准范围 {confirmed}。')
                    return fresh
                trace.decision('rejected', '新截图尺寸、作物栏边界、作物图标行或遮挡复核未通过，未保存')
            else:
                trace.decision('rejected', '候选框未通过当前画面的边界和作物图标行复核，未采用')
        except (OSError, ValueError) as exc:
            trace.decision('error', '本机模型、截图复核或保存过程出错，未完成校准')
            self.log(f'{context}：校准失败。{exc} {hint}')
            return None
        self.log(f'{context}：模型给出的范围未通过当前画面复核。{hint}')
        return None

    def device_seed_path(self):
        positions = getattr(self.vision, 'seedbar_positions', None)
        return seed_template_path(positions, self.crop_name) if positions is not None else None

    def selected_seed(self, image):
        path = self.device_seed_path()
        if path is not None:
            try:
                stamp = path.stat().st_mtime_ns
                old_path, old_stamp, template = self.device_seed
                if (path, stamp) != (old_path, old_stamp):
                    with Image.open(path) as sample:
                        template = cv2.cvtColor(np.asarray(sample.convert('RGB')), cv2.COLOR_RGB2BGR)
                    self.device_seed = path, stamp, template
                return self.match_selected_seed(image, template, 'device_seed')
            except OSError:
                pass
        if self.seed_template is not None:
            return self.match_selected_seed(image, self.seed_template, 'built_in_seed')
        return None

    def match_selected_seed(self, image, template, source):
        started = time.perf_counter()
        point = self.vision.seed_position(image, template)
        if type(self.vision) is FarmVision:
            self.record_decision('target', image, 'found' if point is not None else 'not_found',
                                 crop=self.crop_name, source=source, point=point,
                                 _monitor_ms=(time.perf_counter()-started)*1000,
                                 **getattr(self.vision, 'seed_match_evidence', {}))
        return point

    def _seed_icon_patch(self, image, point):
        """Gate 20K-Hotfix5：按 L2 定位点裁剪 80×90 局部图标裁片（VIRTUAL 坐标）。"""
        try:
            frame = self.vision.bgr(image)
        except Exception:  # noqa: BLE001 - 取帧失败按无缓存处理
            return None
        if not isinstance(frame, np.ndarray) or frame.ndim != 3:
            return None
        try:
            cx, cy = int(point[0]), int(point[1])
        except (TypeError, ValueError, IndexError):
            return None
        x0, y0 = cx - L2_RECHECK_HALF_W, cy - L2_RECHECK_HALF_H
        x1, y1 = cx + L2_RECHECK_HALF_W, cy + L2_RECHECK_HALF_H
        if x0 < 0 or y0 < 0 or x1 > frame.shape[1] or y1 > frame.shape[0]:
            return None
        return frame[y0:y1, x0:x1]

    def _remember_l2_seed_anchor(self, image, candidate):
        """缓存 L2 定位点的灰度裁片（短时有效；翻页/关闭作物栏/换作物即清空）。"""
        point = candidate.get('point') if isinstance(candidate, dict) else None
        patch = self._seed_icon_patch(image, point) if point is not None else None
        if patch is None or patch.size == 0:
            self._l2_seed_anchor = None
            return
        self._l2_seed_anchor = {
            'point': (int(point[0]), int(point[1])),
            'crop': str(candidate.get('crop') or self.crop_name),
            'at': time.monotonic(),
            'gray': cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY).copy(),
            'bgr': patch.copy(),
        }

    def _clear_l2_seed_anchor(self):
        self._l2_seed_anchor = None
        self._l2_recheck_logged = False

    def _l2_seed_recheck(self, image):
        """Gate 20K-Hotfix5：未翻页语义复核 —— 比对当前帧同位置裁片与 L2 缓存裁片。

        4 格分段播种后作物栏仍开着、未滑动、未换作物时，同一位置局部图标的灰度结构
        与缓存裁片高度一致（选中高亮带来的整体亮度变化对 CCOEFF 归一化不敏感），
        直接判复核通过；不再调用 locate_seed 撞云端 VLM 120 秒冷却。
        """
        anchor = getattr(self, '_l2_seed_anchor', None)
        candidate = getattr(self, '_l2_seed_candidate', None)
        if not isinstance(anchor, dict) or not isinstance(candidate, dict):
            return False
        cached = anchor.get('gray')
        if not isinstance(cached, np.ndarray) or cached.size == 0 or cached.ndim != 2:
            return False
        if anchor.get('crop') and str(anchor['crop']) != str(candidate.get('crop') or self.crop_name):
            return False
        try:
            if time.monotonic() - float(anchor.get('at', 0.0)) > L2_RECHECK_MAX_AGE:
                self._clear_l2_seed_anchor()
                return False
            point = (int(candidate['point'][0]), int(candidate['point'][1]))
            anchor_point = (int(anchor['point'][0]), int(anchor['point'][1]))
        except (KeyError, TypeError, ValueError, IndexError):
            return False
        if abs(point[0] - anchor_point[0]) > 2 or abs(point[1] - anchor_point[1]) > 2:
            return False
        try:
            frame = self.vision.bgr(image)
        except Exception:  # noqa: BLE001 - 取帧失败按复核未通过处理
            return False
        if not isinstance(frame, np.ndarray) or frame.ndim != 3:
            return False
        height, width = cached.shape[:2]
        inset = L2_RECHECK_INSET
        if height <= 2 * inset + 4 or width <= 2 * inset + 4:
            return False
        core = cached[inset:height - inset, inset:width - inset]
        pad = 8
        x0 = anchor_point[0] - L2_RECHECK_HALF_W + inset - pad
        y0 = anchor_point[1] - L2_RECHECK_HALF_H + inset - pad
        x1 = anchor_point[0] + L2_RECHECK_HALF_W - inset + pad
        y1 = anchor_point[1] + L2_RECHECK_HALF_H - inset + pad
        if x0 < 0 or y0 < 0 or x1 > frame.shape[1] or y1 > frame.shape[0]:
            return False
        try:
            area = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
            result = cv2.matchTemplate(area, core, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(result)
        except cv2.error:
            return False
        if float(score) < L2_RECHECK_SCORE_MIN:
            return False
        # 形状之外必须颜色一致：防止滑到相邻外形几乎相同的彩色向日葵（灰度结构相似 ~0.87）
        # 时仅凭灰度误判复核通过；选中态高亮只改明度/轻微饱和度，色相仍一致。
        left = x0 + int(x)
        top = y0 + int(y)
        cached_bgr = anchor.get('bgr')
        if isinstance(cached_bgr, np.ndarray) and cached_bgr.shape[:2] == (height, width):
            current_bgr = frame[top:top + core.shape[0], left:left + core.shape[1]]
            cached_bgr_core = cached_bgr[inset:height - inset, inset:width - inset]
            if current_bgr.shape != cached_bgr_core.shape:
                return False
            agree, hue_med = _seed_color_consistency(cached_bgr_core, current_bgr)
            if agree < L2_RECHECK_COLOR_MIN or hue_med > L2_RECHECK_HUE_MAX:
                return False
        # 命中后刷新缓存裁片（选中态高亮/后续帧以当前外观为基准），翻页后位置改变自然失配
        current_core = area[int(y):int(y) + core.shape[0], int(x):int(x) + core.shape[1]]
        borders = (inset, height - inset - current_core.shape[0],
                   inset, width - inset - current_core.shape[1])
        anchor['gray'] = cv2.copyMakeBorder(current_core, *borders, cv2.BORDER_REPLICATE)
        if isinstance(cached_bgr, np.ndarray) and cached_bgr.shape[:2] == (height, width):
            current_bgr = frame[top:top + core.shape[0], left:left + core.shape[1]]
            anchor['bgr'] = cv2.copyMakeBorder(current_bgr, *borders, cv2.BORDER_REPLICATE)
        anchor['at'] = time.monotonic()
        self._l2_recheck_score = round(float(score), 3)
        return True

    def confirm_seed(self, image):
        if not self.vision.seedbar_visible(image):
            self._clear_l2_seed_anchor()
            return None
        pos = self.selected_seed(image)
        if pos is not None:
            self._clear_l2_seed_anchor()
            return pos
        # Gate 18B：L1 模板尚未就绪（本轮由 L2 定位）时，用同一次语义定位做
        # 「预选态复核」——新截图上必须仍能在同一位置找到该作物，才允许播种。
        candidate = getattr(self, '_l2_seed_candidate', None)
        if candidate is None:
            return None
        # Gate 20K-Hotfix5：4 格分段播种后未翻页语义复核 —— 局部图标裁片缓存仍与新截图
        # 同位置高度一致即判复核通过；不再重复调 locate_seed 撞 120 秒 VLM 冷却误报未定位。
        if self._l2_seed_recheck(image):
            if not getattr(self, '_l2_recheck_logged', False):
                self._l2_recheck_logged = True
                self.log(f'语义复核命中 L2 局部裁片缓存（灰度相似度 '
                         f'{getattr(self, "_l2_recheck_score", 0):.2f}，未翻页），'
                         f'沿用定位 {candidate["point"]}。')
            return candidate['point']
        try:
            from ..services import sample_autolearn as _learn
        except Exception:  # noqa: BLE001
            return None
        fresh = _learn.locate_seed(self, image, self.crop_name, log=self.log)
        if fresh is None:
            self.log('语义复核未在新截图再次定位到目标作物，本轮不播种。')
            return None
        if any(abs(a - b) > 8 for a, b in zip(fresh['point'], candidate['point'])):
            self.log('语义复核位置与首次定位不一致（>8 像素），本轮不播种。')
            return None
        candidate.update(point=fresh['point'], box=fresh['box'],
                         source=fresh.get('source') or candidate.get('source'),
                         text=fresh.get('text') or candidate.get('text') or '')
        self._remember_l2_seed_anchor(image, candidate)
        return fresh['point']

    def _crop_name_for_code(self, crop_code):
        """Gate 21H：作物编码 → 花名（数字孪生作物目录）。"""
        code = str(crop_code or '').strip().upper()
        if not code:
            return ''
        try:
            from ..services import digital_twin
            meta = digital_twin.get_crop(code)
            name = str((meta or {}).get('name') or '').strip()
            if name:
                return name
        except Exception:  # noqa: BLE001 - 目录不可用时按未解析处理
            pass
        return ''

    def _resolve_crop_seed_template(self, crop_name):
        """Gate 21H：解析目标作物种子模板（设备模板优先 → 样本字典/内置预设）。"""
        name = str(crop_name or '').strip()
        if not name:
            return '', None
        positions = getattr(self.vision, 'seedbar_positions', None)
        if positions is not None:
            try:
                path = seed_template_path(positions, name)
                if path.is_file():
                    with Image.open(path) as sample:
                        template = cv2.cvtColor(np.asarray(sample.convert('RGB')), cv2.COLOR_RGB2BGR)
                    return str(path), template
            except Exception:  # noqa: BLE001 - 设备模板读取失败继续走样本字典
                pass
        try:
            from ..services import sample_registry
            device = getattr(self, 'device', None)
            info = sample_registry.resolve_seed_template_info(
                int(getattr(self, 'owner_user_id', 0) or 0) or None,
                name, '',
                device_fp=str(getattr(device, 'verified_fingerprint', '') or ''))
            path_text = str(info.get('path') or '')
            if path_text and Path(path_text).is_file():
                with Image.open(path_text) as sample:
                    template = cv2.cvtColor(np.asarray(sample.convert('RGB')), cv2.COLOR_RGB2BGR)
                return path_text, template
        except Exception as exc:  # noqa: BLE001
            self.log(f'混种切换：解析目标作物『{name}』种子模板失败（忽略）：{type(exc).__name__}: {exc}')
        return '', None

    def select_plot_crop(self, crop_code, image):
        """Gate 21H：混种切花 —— 在已打开作物栏中定位并点选目标作物图标。

        复用现有作物栏识别与滑动定位（crop_position：L1 模板双向滑动 → L2 OCR/VLM）。
        成功返回 (目标图标坐标, 最新画面) 且已点击选中目标花种；失败返回 (None, image)。
        定位期间临时切换目标作物上下文，结束原样恢复，避免污染主配置/倒计时读秒。
        """
        code = str(crop_code or '').strip().upper()
        original = {
            'crop_name': self.crop_name,
            'minutes': self.minutes,
            'custom_name': getattr(self, 'custom_name', ''),
            'seed_template_path': getattr(self, 'seed_template_path', ''),
            'seed_template': getattr(self, 'seed_template', None),
        }
        name = self._crop_name_for_code(code)
        if not name:
            self.log(f'混种切换：未解析到作物编码 {code or "(空)"} 对应的花名，跳过该组。')
            return None, image
        try:
            template_path, template = self._resolve_crop_seed_template(name)
            self._clear_seed_match_cache()
            self.crop_name = name
            self.custom_name = ''
            self.seed_template_path = template_path
            self.seed_template = template
            pos = None
            try:
                pos, image = self.crop_position(image)
            except SeedBarUnavailable as exc:
                self.log(f'混种切换：作物栏扫描未定位到目标花种『{name}』（{code}）：{exc}')
                pos = None
            except FarmNeedsReview as exc:
                self.log(f'混种切换：目标花种『{name}』定位校验未通过：{exc}')
                pos = None
            if pos is None:
                # L2 语义兜底：OCR 找字 / 云端视觉模型直接定位目标花名
                candidate = None
                try:
                    from ..services import sample_autolearn as _learn
                    candidate = _learn.locate_seed(self, image, name, log=self.log)
                except Exception as exc:  # noqa: BLE001
                    self.log(f'混种切换：L2 语义定位『{name}』异常：{type(exc).__name__}: {exc}')
                if candidate is None:
                    self.log(f'混种切换：目标花种『{name}』（{code}）定位失败（模板与语义定位均未命中），'
                             '跳过该组并退避。')
                    return None, image
                pos = candidate['point']
                _learn.selection_track(self, candidate)
                self._remember_l2_seed_anchor(image, candidate)
            if not self.vision.seedbar_visible(image):
                self.log(f'混种切换：目标花种『{name}』定位后作物栏不可见，放弃切换。')
                return None, image
            self.phase = 'select_seed'
            self.click(pos)
            self.wait(.6)
            fresh = self.transition_screenshot()
            if not self.vision.seedbar_visible(fresh):
                self.log(f'混种切换：点选『{name}』后作物栏已收起，放弃该组。')
                return None, fresh
            current = None
            try:
                current = self.confirm_seed(fresh)
            except Exception:  # noqa: BLE001 - 预选态复核异常不阻塞切花
                current = None
            if current is not None and any(abs(a - b) > 12 for a, b in zip(pos, current)):
                self.log(f'混种切换：点选『{name}』后预选位置复核不一致（{pos} → {current}），'
                         '按新位置继续。')
                pos = current
            self._confirmed_seed = (name, pos)
            self.log(f'混种切换：已在作物栏定位并点选目标花种『{name}』（{code}），坐标 {pos}，准备批量补种。')
            return pos, fresh
        except FarmStopped:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log(f'混种切换：目标花种『{name}』（{code}）切换失败：{type(exc).__name__}: {exc}')
            return None, image
        finally:
            self.crop_name = original['crop_name']
            self.minutes = original['minutes']
            self.custom_name = original['custom_name']
            self.seed_template_path = original['seed_template_path']
            self.seed_template = original['seed_template']
            self._clear_seed_match_cache()

    def crop_position(self, image):
        # Search the current page first, then both directions. Never guess an icon.
        self.seedbar_before_slide = None
        self.phase = 'select_seed'
        # Gate 18B：每轮重开 L2 语义兜底预算与候选（避免上一轮残留）
        self._l2_attempts = 0
        self._l2_seed_candidate = None
        self._l2_seed_anchor = None
        self._l2_recheck_logged = False
        scanned = 0
        # Gate 19A-Hotfix：沿用原版「当前页 → 单向 → 反向」的滑动方向与坐标（17D 起已验证稳定），
        # 只在图标滚动带连续 2 次滑动无变化（MAD ≤ 阈值）时提前结束本方向；
        # L2 语义兜底只在两个方向全部扫完仍未命中后统一触发一次（不在扫描中途调用 VLM）。
        for direction, limit in ((0, 1), (-1, 8), (1, 16)):
            still = 0
            for _step in range(limit):
                diff = None
                if direction:
                    # Keep substantial overlap so an icon clipped at an edge can
                    # become fully visible on a subsequent frame.
                    x1, x2 = (550, 350) if direction < 0 else (350, 550)
                    offset = self.vision.seedbar_offset(image) if isinstance(self.vision, FarmVision) else (0, 0)
                    if offset is None:
                        refreshed = self.calibrate_seedbar(image, fallback=True)
                        if refreshed is not None:
                            image = refreshed
                            offset = self.vision.seedbar_offset(image)
                        if offset is None:
                            raise SeedBarUnavailable('无法确认作物栏的滑动范围。请关闭遮挡，并在自己的花园点击空地重新打开作物栏。')
                    dx, dy = offset
                    speed = self.live_setting('seedbar_scroll_speed', self.seedbar_scroll_speed)
                    self.seedbar_before_slide = image
                    previous = image
                    self.swipe((x1+dx, 1710+dy), (x2+dx, 1710+dy), speed)
                    self.wait(.7)
                    image = self.transition_screenshot(focus=SEEDBAR_AREA)
                    scanned += 1
                    diff = seedbar_diff(previous, image)
                    still = still + 1 if (diff is not None and diff <= SEEDBAR_STATIC_DIFF) else 0
                else:
                    scanned += 1
                for attempt in range(3):
                    if self.vision.seedbar_visible(image):
                        break
                    if attempt == 0:
                        self.log('暂未确认作物选择栏，停止滑动并重新截图复核。')
                    if attempt < 2:
                        self.wait(.3)
                        image = self.transition_screenshot(focus=SEEDBAR_AREA)
                else:
                    refreshed = self.calibrate_seedbar(image, fallback=True)
                    if refreshed is None:
                        raise SeedBarUnavailable('未识别到作物选择栏。请关闭遮挡，并在自己的花园点击空地确认作物栏。')
                    image = refreshed
                pos = self.selected_seed(image)
                if pos:
                    if getattr(self.vision, 'seed_match_adapted', False) is True:
                        fresh = self.transition_screenshot(focus=SEEDBAR_AREA)
                        current = (self.confirm_seed(fresh)
                                   if fresh is not image and fresh.size == image.size else None)
                        if current is None or any(abs(a - b) > 8 for a, b in zip(pos, current)):
                            raise FarmNeedsReview('按栏宽复核后，两张画面的预选作物位置未确认一致，本轮不播种。')
                        self.log('按当前作物栏宽度复核种子，已确认两张截图位置一致。')
                        pos, image = current, fresh
                    self.seedbar_before_slide = None
                    return pos, image
                if direction and still >= SEEDBAR_STATIC_STREAK:
                    mad = '不可比' if diff is None else f'{diff:.2f}'
                    self.log(f'作物栏已滑到底部（图标带连续 {still} 次滑动无变化，灰度差 MAD={mad}，共扫 {scanned} 步），本方向结束。')
                    break
        # Gate 18B/19A-Hotfix：L1 完整双方向扫完仍未命中 → 统一进入一次 L2 语义兜底（OCR 找字 → VLM）。
        # 命中后不立即入库：必须等「预选态复核 + 成功播种且画面确认」的正向回执。
        self.log(f'L1 模板双方向扫描结束仍未命中（共扫 {scanned} 步），统一进入 L2 语义兜底（OCR 找字 → 云端视觉模型）。')
        pos = self.semantic_seed_position(image)
        if pos:
            self.seedbar_before_slide = None
            return pos, image
        try:
            from ..services import sample_autolearn as _learn
            _learn.note_seed_miss(self, self.crop_name, log=self.log)
        except Exception as exc:  # noqa: BLE001 - 失配计数失败不影响原有报错
            self.log(f'样本失配计数回写失败（忽略）：{type(exc).__name__}: {exc}')
        raise SeedBarUnavailable(f'未找到预选作物“{self.crop_name}”，请检查作物栏是否有此图标。图标换样式时，请使用「从手机作物栏采集图标」。')

    def semantic_seed_position(self, image):
        """Gate 18B：L2 语义定位（OCR 找字 → 云端 VLM），每轮 crop_position 最多尝试 6 页。"""
        attempts = int(getattr(self, '_l2_attempts', 0) or 0)
        if attempts >= 6:
            self.log('L2 语义兜底本轮已达 6 次上限，跳过本次定位。')
            return None
        try:
            from ..services import sample_autolearn as _learn
        except Exception:  # noqa: BLE001
            return None
        self._l2_attempts = attempts + 1
        self.log(f'L2 语义兜底第 {self._l2_attempts} 次：先 OCR 找字，未命中且模型就绪时走云端视觉模型（目标作物『{self.crop_name}』）。')
        candidate = _learn.locate_seed(self, image, self.crop_name, log=self.log)
        if candidate is None:
            self.log(f'L2 语义兜底未定位到『{self.crop_name}』（OCR 与云端视觉模型均未命中）。')
            return None
        _learn.selection_track(self, candidate)
        # Gate 20K-Hotfix5：记住 VLM/OCR 定位点的图标局部裁片，后续分段播种复核免重复调 VLM
        self._remember_l2_seed_anchor(image, candidate)
        self._l2_recheck_logged = False
        how = 'OCR 找字' if candidate.get('source') == 'ocr' else '云端视觉模型'
        detail = f"（识别到『{candidate.get('text')}』）" if candidate.get('text') else ''
        self.log(f'模板匹配未命中，已用{how}语义兜底定位作物栏『{self.crop_name}』{detail}；'
                 '等待预选态复核与播种回执后再自动采集样本。')
        return candidate['point']

    # ---------------------------------------------------------------- Gate 17D：真实地块统计与空地补种
    def plot_census(self, image):
        """基于当前帧视觉分类统计已解锁地块状态（仅调度提示，权威判定仍是点击回执）。

        返回 {'total','growing','empty','unknown','empty_cells'}：
          · growing = 画面判定「已有作物」（含生长中/可收获）；
          · empty   = 画面判定为裸露空土（可补种）；
          · unknown = 无法判定 —— 宁缺毋滥，既不当作空地也不当作有作物。
        """
        grid = [tuple(p) for p in (getattr(self.vision, 'grid', None) or [])]
        result = {'total': len(grid), 'growing': 0, 'empty': 0, 'unknown': 0,
                  'empty_cells': [], 'empty_scores': {}}
        if not grid or not isinstance(self.vision, FarmVision):
            result['unknown'] = len(grid)
            return result
        try:
            frame = self.vision.bgr(image)
            points = self.vision.plot_points(image, grid)
            states = self.vision.classify_plots(frame, points)
        except FarmStopped:
            raise
        except Exception:  # noqa: BLE001 - 统计失败按全部未确认处理，不阻断主流程
            result['unknown'] = len(grid)
            return result
        # Gate 18B：先批量算出每格前景分（含泥土基底排除 + 相对离群度），再逐格判定
        empty_points = [point for state, point in states if state == 'empty']
        scores = iter(plot_foreground_scores(frame, empty_points) if empty_points else [])
        for cell, (state, point) in zip(grid, states):
            if state == 'empty':
                # Gate 17D-Hotfix：先看中心区域是否有明显幼苗前景（橙黄/绿/紫/白），
                # 避免刚播种的小苗因裸土占比高被误判为空地导致误点已种地块。
                score = next(scores, 0.0)
                if score >= PLOT_FOREGROUND_PLANT_SCORE:
                    result['growing'] += 1
                    continue
                result['empty'] += 1
                result['empty_cells'].append(cell)
                result['empty_scores'][cell] = score
            elif state == 'plant':
                result['growing'] += 1
            else:
                # Gate 18C-Hotfix：classify_plots 判 unknown 的格子再用绝对特征补判 ——
                # 成熟金花（高亮高饱和花冠）/ 深红幼苗 / 强纹理边缘一律算「有作物」，
                # 绝不让成熟作物落入未知或空地，导致空点数虚高点穿「我的背包」。
                feature = plot_visual_feature(frame, point)
                occupied = (feature['plant_fraction'] >= PLOT_FOREGROUND_PLANT_SCORE
                            or feature['flower_fraction'] >= PLOT_FOREGROUND_PLANT_SCORE
                            or feature['edge_density'] >= PLOT_STRONG_EDGE_DENSITY)
                if occupied:
                    result['growing'] += 1
                else:
                    result['unknown'] += 1
        return result

    def log_plot_census(self, census):
        census = census or {}
        grid = getattr(self.vision, 'grid', None) or []
        total = int(census.get('total') or len(grid))
        detail = (f"生长中 {int(census.get('growing') or 0)} 格、"
                  f"空地 {int(census.get('empty') or 0)} 格")
        unknown = int(census.get('unknown') or 0)
        if unknown:
            detail += f"、待确认 {unknown} 格"
        self.log(f"已解锁 {total} 格（{detail}）。")

    def _restore_earliest_maturity(self, earliest):
        """Gate 17D：混合补种后保留原批次更早的成熟时间（新作物更晚熟，不推迟旧批次唤醒）。"""
        if earliest is None:
            return
        current = getattr(self, 'observed_maturity_at', None)
        if current is None or current > earliest:
            self.observed_maturity_at = earliest

    def _supplement_panel_cleanup(self, frame=None, *, label='空地补种'):
        """Gate 17D-Hotfix：补种退出前无条件关闭已打开的残留面板（倒计时/收获篮/作物栏）。

        复用 close_overlay（按面板分数门控，绝不无条件发送返回键）；当面板遮挡导致网格
        定位不可用时退化为直接 dismiss_garden_overlay(page_only=True)。异常只记录日志。
        """
        candidate = frame if frame is not None else getattr(self, 'last_image', None)
        if candidate is None:
            try:
                candidate = self.transition_screenshot()
            except FarmStopped:
                raise
            except Exception:  # noqa: BLE001 - 取图失败时放弃清理并交由后续巡检
                candidate = None
        if candidate is None:
            return False
        try:
            self.close_overlay(candidate)
            return True
        except FarmStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - 关闭路径依赖网格定位时退化为直接按分数收面板
            try:
                basket, bar = self.vision.overlay_scores(candidate)
                clock = self.vision.countdown_popup_score(candidate)
                if basket < .80 and bar < .72 and clock < .80:
                    return False
                self.log(f'{label}退出前检测到残留面板（篮子 {basket:.3f}，作物栏 {bar:.3f}，'
                         f'倒计时 {clock:.3f}），直接关闭。')
                self.dismiss_garden_overlay(page_only=True)
                self.log('已确认回到花园操作画面。')
                return True
            except FarmStopped:
                raise
            except Exception as exc2:  # noqa: BLE001
                self.log(f'{label}退出前关闭残留面板失败（{type(exc).__name__}: {exc}；'
                         f'{type(exc2).__name__}: {exc2}），交由后续巡检继续关闭。')
                return False

    def dismiss_overlay_no_grid(self, image=None, *, max_tries: int = 2) -> bool:
        """Gate 20F：残留面板关闭不依赖 grid_guard / verify_open_layout。

        只按面板评分（收获篮 / 作物栏 / 倒计时）判断是否存在遮挡 → 发送系统 Back →
        取图复查评分归零。作物栏遮挡底部地块时不再触发网格定位异常（GardenViewportUnsafe）。
        返回 True 表示面板已确认关闭（或本就无面板）。
        """
        vision = self.vision

        def panel_open(shot) -> bool:
            if shot is None:
                return False
            try:
                basket, bar = vision.overlay_scores(shot)
                basket, bar = float(basket), float(bar)
            except Exception:  # noqa: BLE001 - 评分失败按无面板处理
                basket, bar = 0.0, 0.0
            try:
                clock = float(vision.countdown_popup_score(shot))
            except Exception:  # noqa: BLE001
                clock = 0.0
            return bool(basket >= .80 or bar >= .72 or clock >= .80)

        current = image if image is not None else getattr(self, 'last_image', None)
        if current is not None and not panel_open(current):
            return True
        for attempt in range(max(1, int(max_tries))):
            if self.stop.is_set():
                raise FarmStopped('已暂停。')
            self.garden_input((), 'shell', 'uitest', 'uiInput', 'keyEvent', 'Back')
            for delay in (.6, 1.0):
                self.wait(delay)
                try:
                    shot = self.transition_screenshot()
                except FarmStopped:
                    raise
                except Exception:  # noqa: BLE001 - 取图失败继续下一帧复查
                    shot = None
                if shot is not None and not panel_open(shot):
                    self.log(f'残留面板已关闭（第 {attempt + 1} 次返回键，面板评分归零）。')
                    return True
        return False

    def clear_newly_expanded_cells(self):
        """Gate 17D-Hotfix：扩增的新格信息消费完成后清理（不跨轮残留误导选点）。"""
        for target in (self, getattr(self, 'vision', None)):
            if target is None:
                continue
            try:
                target.newly_expanded_cells = []
            except Exception:  # noqa: BLE001 - 属性只读时忽略
                pass

    def _pick_supplement_cell(self, empty_cells, census, *, confirmed_growing=False):
        """Gate 17D-Hotfix：补种探测选点 —— 新扩增格位优先 + 裸土最纯（前景最少）优先。"""
        pool = [tuple(c) for c in (empty_cells or [])]
        if not pool:
            return None
        scores = (census or {}).get('empty_scores') or {}
        newly = [tuple(c) for c in (getattr(self, 'newly_expanded_cells', None)
                                    or getattr(self.vision, 'newly_expanded_cells', None)
                                    or [])]
        new_set = set(newly)
        prioritized = [c for c in pool if c in new_set]
        total = int((census or {}).get('total') or len(pool))
        reported_empty = int((census or {}).get('empty') or 0)
        reported_growing = int((census or {}).get('growing') or 0)
        # 主流程已确认本批为 growing，但统计误报「全部为空地」：只信本次新扩增的格位，
        # 避免对旧批次（其实是幼苗）的地块做无效抽查；没有新格位信息时宁缺毋滥。
        all_reported_empty = reported_growing == 0 and reported_empty >= total > 0
        if confirmed_growing and all_reported_empty:
            if prioritized:
                self.log('空地补种：统计疑似把旧批次幼苗判为空地，仅从本次新解锁格位中选点探测。')
                pool = prioritized
            else:
                self.log('空地补种：统计疑似把旧批次幼苗判为空地，按中心前景最少优先探测。')
                pool = sorted(pool, key=lambda c: (float(scores.get(c, 0.0)), c))[:max(1, len(pool) // 4)]
        elif prioritized:
            pool = prioritized
        else:
            pool = sorted(pool, key=lambda c: (float(scores.get(c, 0.0)), c))
        return pool[0] if pool else None

    def supplement_empty_plots(self, image, *, confirmed_growing=False):
        """Gate 17D：混合状态（部分生长中 + 新解锁空地）只补种空地数，不重复点击已种地块。

        安全护栏：
          1. 只认视觉明确为空地、且仍在当前已确认网格内的格子；点击后必须以游戏回执确认
             「作物栏已打开」；回执不是空地 → 立即放弃，不点种子、不碰已种地块；
          2. 点击次数 = 实际空地数（如 4），绝不对已解锁总数（如 20）盲点；
          3. 补种后只回查刚补种的那一块是否由空地变为有作物；核对异常只记日志留待下轮，
             绝不重复补种；
          4. 保留补种前读到的更早成熟时间，不丢失原有 16 块作物的成熟调度；
          5. Gate 17D-Hotfix：任何退出分支（回执 growing/mature/empty/异常）都无条件关闭
             残留面板，绝不把倒计时面板留给后续订单巡检；
          6. Gate 17D-Hotfix：优先从本次新扩增格位（如 17~20 格）选点，并按中心前景
             最少（裸土最纯）排序，避免把幼苗地误当空地点到第 11 格。
        """
        census = getattr(self, '_plot_census', None) or self.plot_census(image)
        empty_cells = [tuple(c) for c in (census.get('empty_cells') or [])]
        if not empty_cells:
            return 0
        if (self.data / 'farm_pending.json').exists():
            return 0
        earliest = getattr(self, 'observed_maturity_at', None)
        panel = {'open': False, 'frame': None}

        def panel_opened(frame=None):
            panel['open'] = True
            if frame is not None:
                panel['frame'] = frame

        def panel_closed():
            panel['open'] = False
            panel['frame'] = None

        try:
            fresh = self.transition_screenshot()
            frame = self.vision.bgr(fresh)
            if (self.garden_page(fresh, normalized_frame=frame)[0] != 'garden'
                    or not self.vision.clear_garden_frame(fresh, frame, anchor_confirmed=True)
                    or self.is_reward_popup(fresh)):
                self.log('空地补种跳过：当前画面不是无遮挡的自家花园。')
                return 0
            fresh_census = self.plot_census(fresh)
            allowed = set(empty_cells)
            empty_cells = [tuple(c) for c in (fresh_census.get('empty_cells') or []) if tuple(c) in allowed]
            if not empty_cells:
                self.log('空地补种跳过：新画面未确认到空地。')
                return 0
            grid = [tuple(p) for p in (self.vision.grid or [])]
            cell = self._pick_supplement_cell(empty_cells, fresh_census,
                                              confirmed_growing=confirmed_growing)
            if cell is None or cell not in grid:
                self.log('空地补种跳过：空地不在当前已确认网格内。')
                return 0
            index = grid.index(cell)
            points = self.probe_points(fresh)
            panel_opened()
            state, response, _basket = self.probe_plot(points, index, '空地补种检查', 'inspect')
            panel_opened(response)
            if state == 'mature':
                # Gate 18C-Hotfix：补种探针亲眼点出收获篮（成熟）——绝不丢弃该发现去睡 3 小时，
                # 记录成熟子批交回主循环执行「异构兜底」定向收种。
                self._supplement_mature_found = {
                    'cell': cell,
                    'cells': self._hetero_mature_from_hit(cell, _basket, response),
                    'basket': _basket,
                    'frame': response,
                }
                self.log(f'空地补种检查：第 {index + 1} 块命中收获篮（成熟），转交异构兜底定向收种。')
                return 0
            if state != 'empty':
                self.log(f'空地补种检查：第 {index + 1} 块并非空地（{state}），本轮不补种。')
                return 0
            image = response
            self.refresh_live_crop(before_sow=True)
            switched_path = self.device_seed_path()
            if self.seed_template is None and (switched_path is None or not switched_path.is_file()):
                self.log('空地补种跳过：当前作物尚未配置预选种子图标。')
                return 0
            position, image = self.crop_position(image)
            positions = getattr(self.vision, 'seedbar_positions', None)
            path = self.device_seed_path()
            if positions is not None and (positions.box('tray') is not None
                                          or (path is not None and path.is_file())):
                image = self.screenshot()
            current = self.confirm_seed(image)
            if current is None or any(abs(a - b) > 8 for a, b in zip(position, current)):
                self.log('空地补种准备未通过：未确认作物栏或预选种子，本轮不补种。')
                return 0
            position = current
            seed_image = image
            self._confirmed_seed = (self.crop_name, position)
            self.phase = 'sow'
            empty_count = len(empty_cells)
            self._probe_target_cells = [tuple(c) for c in empty_cells]
            self._replant_target_cells = [tuple(c) for c in empty_cells]
            self.log(f'已确认预选种子，按实际空地数 {empty_count} 块补种：{self.crop_name}。')
            planted = self.click_batch(position, empty_count)
            panel_opened(image)
            self.log(f'空地补种触摸回执 {planted}/{empty_count}。')
            try:
                check = self.transition_screenshot()
                panel_opened(check)
                frame2 = self.vision.bgr(check)
                if (self.garden_page(check, normalized_frame=frame2)[0] != 'garden'
                        or not self.vision.clear_garden_frame(check, frame2, anchor_confirmed=True)):
                    self.log('空地补种后未确认到无遮挡花园，结果留待下轮核对。')
                    self._restore_earliest_maturity(earliest)
                    return 0
                points2 = self.probe_points(check)
                panel_opened(check)
                state2, response2, _basket2 = self.probe_plot(points2, index, '空地补种后抽查', 'verify_sow')
                panel_opened(response2)
            except FarmStopped:
                raise
            except Exception as exc:  # noqa: BLE001 - 核对异常不影响已发生的补种，下轮复核
                self.log(f'空地补种后抽查未确认（{type(exc).__name__}: {exc}），结果留待下轮核对。')
                self._restore_earliest_maturity(earliest)
                return 0
            if state2 not in ('growing', 'mature'):
                self.log(f'空地补种后抽查结果异常（{state2}），不重复补种，留待下轮核对。')
                self._restore_earliest_maturity(earliest)
                return 0
            try:
                if type(self.vision) is FarmVision:
                    self.vision.remember_seedbar(seed_image)
            except (OSError, ValueError):
                pass
            try:
                self.finish_countdown(response2)
                panel_closed()
            except FarmStopped:
                raise
            except Exception:  # noqa: BLE001 - 关闭面板失败由 finally 兜底再关一次
                pass
            self.record_planting(confirmed=True)
            self._restore_earliest_maturity(earliest)
            self.clear_newly_expanded_cells()
            self.log(f'空地补种完成：{empty_count} 块新解锁空地已种下“{self.crop_name}”；'
                     '原批次更早的成熟调度保持不变。')
            return empty_count
        except FarmStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - 补种异常保守放弃，不影响已成熟批次调度
            self.log(f'空地补种中止（{type(exc).__name__}: {exc}），本轮不补种。')
            self._restore_earliest_maturity(earliest)
            return 0
        finally:
            if panel['open']:
                self._supplement_panel_cleanup(panel['frame'], label='空地补种')

    def inspect_plot(self, image, phase):
        """Probe the central plot, with one recovery probe if its response is unclear."""
        self.phase = 'inspect'
        # A crop-specific timer already open on the prepared garden is read-only
        # proof that this cycle should wait. Never tap through it to open it again.
        if (isinstance(self.vision, FarmVision) and not (self.data / 'farm_pending.json').exists()
                and self.vision.countdown_popup_score(image) >= .80):
            # Gate 9B：运行中热切作物或「停止→换作物→重启」时，地里可能仍是旧作物；
            # 先按原规则匹配目标作物；若未匹配且存在待生效/刚切换的新作物，则接受当前画面
            # 任意有效倒计时，按画面实际剩余时间等熟后收获，再在新空地上播种新作物。
            pending_switch = bool(getattr(self, '_pending_crop_target', None)) or bool(
                getattr(self, '_crop_switched_recently', False))
            for strict in (True, False) if pending_switch else (True,):
                for reader in (self.popup_countdown_text, self.popup_text):
                    try:
                        text = re.sub(r'\s+', '', reader(image) or '')
                        if strict and (not self.crop_name or self.crop_name not in text):
                            continue
                        if not strict and self.crop_name and self.crop_name in text:
                            continue
                        remaining = parse_crop_countdown(text, self.crop_name, self.minutes)
                    except FarmStopped:
                        raise
                    except Exception:
                        continue
                    if remaining is not None:
                        self.confirmed_countdown_frame = image
                        self.observed_maturity_at = time.time() + remaining + 2
                        self.maturity_placeholder = False
                        if strict:
                            self.log('当前花园已显示目标作物倒计时，本轮不再点击地块。')
                        else:
                            self.log('当前花园显示的是上一轮旧作物倒计时，'
                                     '按画面倒计时等待成熟后再换种新作物。')
                        return 'growing', image, None
        expected = list(self.vision.grid)
        try:
            points = self.probe_points(image)
        except GardenPositionUnavailable:
            if isinstance(self.vision, FarmVision) and self.garden_page(image)[0] == 'garden':
                self.log('已在自己的花园，原地核对地块；不重复批量操作。')
                image = self.recheck_home_grid(image)
            else:
                self.log('地块位置无法确认，复位后核对本轮地块；不重复批量操作。')
                image = self.reset_garden(image)
            image = self.detect_daily_grid(image)
            if list(self.vision.grid) != expected:
                raise FarmNeedsReview('复位后地块与本轮记录不一致，需重新确认。')
            points = self.probe_points(image)
        # Prefer the middle of the board to reduce camera panning when a plot
        # near the screen edge is selected, and keep diagnostics reproducible.
        cx = sum(x for x, _ in points) / len(points)
        cy = sum(y for _, y in points) / len(points)
        indices = sorted(range(len(points)), key=lambda i: (points[i][0]-cx)**2 + (points[i][1]-cy)**2)
        probe_cell = getattr(self, '_ledger_probe_cell', None)
        if probe_cell:
            try:
                grid = [tuple(point) for point in (self.vision.grid or [])]
                target = tuple(int(part) for part in str(probe_cell).split(','))
                if target in grid:
                    target_index = grid.index(target)
                    indices = [target_index] + [i for i in indices if i != target_index]
            except (TypeError, ValueError):
                pass
        for attempt in range(2):
            index = indices[min(attempt, len(indices)-1)]
            try:
                if (isinstance(self.vision, FarmVision) and not (self.data / 'farm_pending.json').exists()
                        and self.vision.verified_garden_frame is not None
                        and self.vision.verified_garden_frame[0] is self.last_image
                        and self.probe_reference[0] is self.last_image):
                    layout = self.vision.verified_garden_frame[1]
                    frame = self.vision.bgr(self.last_image)
                    soil = soil_pixels(frame)
                    index = next((i for i in indices[attempt:]
                                  if probe_tile_supported(frame, layout, self.vision.grid[i], soil=soil)
                                  and (getattr(self.vision, 'edge_count_frame', (None,))[0] is not self.last_image
                                       or self.vision.grid[i] in self.vision.edge_probe_cells)), index)
                return self.probe_plot(points, index, phase, 'inspect', allow_alternate=not attempt)
            except PlotResponseUnconfirmed:
                if attempt:
                    raise
                points = self.recover_plot_points(self.last_image, expected)
                if points is None:
                    raise

    def probe_points(self, image):
        points = self.vision.plot_points(image)
        self.probe_reference = (image, tuple(points))
        if type(self.vision) is FarmVision:
            traced = getattr(self, '_decision_trace', {}).get('structure')
            source = traced[1].get('source') if traced and traced[0] is image else 'board'
            self.record_decision('structure', image, 'grid', source=source, points=points)
        capture = getattr(self, '_probe_capture', None)
        self._batch_probe_reference = (
            (image, self.vision.board_layout(image), tuple(self.vision.grid), capture[2:])
            if isinstance(self.vision, FarmVision) and capture is not None and capture[0] is image else None)
        return points

    def cached_probe_point(self, image, layout, cell, *, allow_moved_pose=False, startup_probe=False):
        """Use the current workflow frame, not a historical screenshot or a moved fit."""
        capture = getattr(self, '_probe_capture', None)
        proof = self.vision.verified_garden_frame
        from_profile = self.vision.used_outfit_profile(image)
        if (capture is None or capture[0] is not image or self.last_image is not image
                or proof is None or proof[0] is not image or proof[1] != layout
                or (from_profile and not allow_moved_pose
                    and not getattr(self.vision, 'verified_unchanged_outfit_pose', False))
                or self.slow_mode_enabled()):
            return None
        _, started, target, identity, positions = capture

        def current():
            return (self._probe_capture is capture and self.last_image is image
                    and getattr(self.device, 'device', None) == target
                    and self.vision.positions is positions
                    and image.size == getattr(self.device, 'screen_size', None)
                    and self.daily_grid_identity() == identity
                    and time.monotonic() - started <= CURRENT_PROBE_FRAME_SECONDS)

        if not current():
            return None
        frame = self.vision.bgr(image)
        if (getattr(self.vision, 'edge_count_frame', (None,))[0] is image
                and cell not in self.vision.edge_probe_cells):
            return None
        if (getattr(self, '_clean_probe_frame', None) is not image
                and (self.garden_page(image, normalized_frame=frame)[0] != 'garden'
                     or not self.vision.clear_garden_frame(image, frame, anchor_confirmed=True)
                     or self.is_reward_popup(image))):
            return None
        if not probe_tile_supported(frame, layout, cell):
            return None
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        current_startup = startup_probe and getattr(self, '_prepared_foreground_frame', None) is image
        if (not current_startup and self.foreground_bundles() != {STAR_BUNDLE}) or not current():
            return None
        source = '命中已保存校准且无视角变化' if (
            from_profile and self.vision.verified_unchanged_outfit_pose) else '已通过本轮网格复核'
        self.log(f'抽查落点：当前画面{source}；复用落点，未额外取图。')
        return layout.point(*cell)

    def checked_probe_point(self, points, index):
        reference = getattr(self, 'probe_reference', None)
        if not reference or reference[1] != tuple(points):
            raise GardenCalibrationRequired('缺少本次抽查的原始网格截图，未点击。')
        before = reference[0]
        layout = self.vision.board_layout(before)
        cell = self.vision.grid[index]
        if layout.point(*cell) != points[index]:
            raise GardenCalibrationRequired('抽查地块编号和最新网格不一致，未点击。')
        initial_read = getattr(self, 'phase', None) == 'inspect'
        cached = (self.cached_probe_point(before, layout, cell, startup_probe=True)
                  if initial_read else self.cached_probe_point(before, layout, cell))
        if cached is not None:
            return cached
        prior = self.vision.bgr(before)
        elapsed = dict(capture=0, page=0, reward=0, align=0, verify=0)
        witnesses = []
        for attempt in range(2):
            if attempt:
                self.wait(.3)
            begun = time.perf_counter()
            fresh = self.transition_screenshot()
            elapsed['capture'] += time.perf_counter() - begun
            if (fresh is before or fresh.size != before.size
                    or any(fresh is previous for previous, _ in witnesses)):
                continue
            begun = time.perf_counter()
            frame = self.vision.bgr(fresh)
            clear = (self.garden_page(fresh, normalized_frame=frame)[0] == 'garden' and
                     self.vision.clear_garden_frame(fresh, frame, anchor_confirmed=True))
            elapsed['page'] += time.perf_counter() - begun
            if not clear:
                continue
            begun = time.perf_counter()
            reward = self.is_reward_popup(fresh)
            elapsed['reward'] += time.perf_counter() - begun
            if reward:
                continue
            witnesses.append((fresh, frame))
            begun = time.perf_counter()
            if (getattr(self.vision, 'edge_count_frame', (None,))[0] is before
                    and self.vision.confirm_edge_count_pair(before, fresh)):
                fresh_layout = self.vision.verified_garden_frame[1]
                candidates = [index]
                if initial_read and not (self.data / 'farm_pending.json').exists():
                    candidates += [i for i in range(len(self.vision.grid)) if i != index]
                chosen = next((i for i in candidates if self.vision.grid[i] in self.vision.edge_probe_cells), None)
                capture = getattr(self, '_probe_capture', None)
                reference = getattr(self, '_batch_probe_reference', None)
                same_device = (capture is not None and reference is not None
                               and capture[0] is fresh and capture[2:] == reference[3]
                               and capture[2] == getattr(self.device, 'device', None)
                               and capture[3] == self.daily_grid_identity()
                               and capture[4] is self.vision.positions)
                if (chosen is not None and same_device and self.last_image is fresh and not self.stop.is_set()
                        and self.foreground_bundles() == {STAR_BUNDLE}):
                    self._probe_selected_index = chosen
                    self.log('当前两帧网格与逐格露土一致，仅使用共识安全抽查点，边角不点击。')
                    return fresh_layout.point(*self.vision.grid[chosen])
            if self.reuse_stationary_full_grid(fresh, frame):
                fresh_layout = self.vision.verified_garden_frame[1]
                paired = self._paired_full_grid
                choices = [index]
                if initial_read and not (self.data/'farm_pending.json').exists():
                    x, y = fresh_layout.point(*cell)
                    choices += sorted((i for i in range(len(self.vision.grid)) if i != index),
                                      key=lambda i: sum((a-b)**2 for a, b in zip(
                                          fresh_layout.point(*self.vision.grid[i]), (x, y))))
                soil = soil_pixels(frame)
                chosen = next((i for i in choices if probe_tile_supported(
                    frame, fresh_layout, self.vision.grid[i], soil=soil)), None)
                if (list(map(tuple, paired[2])) == list(self.vision.grid)
                        and nearby_plot_centers(layout, fresh_layout, horizontal=.18, vertical=.22)
                        and chosen is not None
                        and self.foreground_bundles() == {STAR_BUNDLE}
                        and self.last_image is fresh and not self.stop.is_set()):
                    self._probe_selected_index = chosen
                    elapsed['verify'] += time.perf_counter() - begun
                    self.log(self.probe_timing_message(elapsed, attempt+1, True))
                    return fresh_layout.point(*self.vision.grid[chosen])
            elapsed['verify'] += time.perf_counter() - begun
            begun = time.perf_counter()
            surface_shift = board_surface_shift(prior, frame, layout)
            shift = surface_shift if surface_shift is not None else board_scenery_shift(prior, frame, layout)
            elapsed['align'] += time.perf_counter() - begun
            begun = time.perf_counter()
            if shift is None:
                if getattr(self, 'phase', None) == 'inspect' and not (self.data / 'farm_pending.json').exists():
                    local = self.current_plot_consensus(frame, layout, cell)
                    if local is not None:
                        if self.stop.is_set():
                            raise FarmStopped('已暂停。')
                        self.log('静态边缘未能对齐；当前同网格候选对本次抽查落点一致，不重扫整盘。')
                        elapsed['verify'] += time.perf_counter() - begun
                        self.log(self.probe_timing_message(elapsed, attempt+1, True))
                        return local
                # Under animation, static patches may abstain even with a
                # complete visible board. Re-find all 24 on BOTH frames rather
                # than assuming a zero shift or reusing the old touch point.
                pair = self.vision.confirm_repeated_pair(before, fresh)
                proof = self.vision.verified_garden_frame
                if (not pair or proof is None or proof[0] is not fresh
                        or not nearby_plot_centers(layout, proof[1])
                        or not same_plot_centers(layout, proof[1], 7)):
                    elapsed['verify'] += time.perf_counter() - begun
                    continue
                current, aligned = proof[1], proof[1]
            else:
                aligned = layout.translated(*shift)
                if not nearby_plot_centers(layout, aligned):
                    continue
                if (surface_shift is not None and max(map(abs, surface_shift)) <= 3
                        and getattr(self, 'phase', None) == 'inspect'
                        and not (self.data / 'farm_pending.json').exists()
                        and probe_tile_supported(frame, aligned, cell)
                        and self.foreground_bundles() == {STAR_BUNDLE}
                        and self.last_image is fresh and not self.stop.is_set()):
                    self.log('地块两侧静态边缘已对齐；只复核抽查这一格，不重扫整盘。')
                    elapsed['verify'] += time.perf_counter() - begun
                    self.log(self.probe_timing_message(elapsed, attempt+1, True))
                    return aligned.point(*cell)
                try:
                    current = self.vision.board_layout(fresh, normalized_frame=frame)
                except GardenPositionUnavailable:
                    if not verify_open_layout(frame, aligned, confirmed=True):
                        elapsed['verify'] += time.perf_counter() - begun
                        continue
                    current = aligned
            supported = same_plot_centers(current, aligned, 7) and probe_tile_supported(frame, current, cell)
            elapsed['verify'] += time.perf_counter() - begun
            if supported:
                self.log(self.probe_timing_message(elapsed, attempt+1, True))
                return current.point(*cell)
        self.log(self.probe_timing_message(elapsed, 2, False))
        raise ProbeLandingUnconfirmed(witnesses)

    @staticmethod
    def current_plot_consensus(frame, reference, cell):
        """Local geometry uses a known board; it supplies no unlock or batch evidence."""
        fits = [layout for layout, _ in fit_open_board(frame)
                if verify_open_layout(frame, layout, confirmed=True)]
        if not fits:
            return None
        x, y = fits[0].point(*cell)
        ref_x, ref_y = reference.point(*cell)
        if (abs(x-ref_x) > .20 * reference.dx or abs(y-ref_y) > .27 * reference.dy
                or any(abs(layout.dx-reference.dx) > .10 * reference.dx
                       or abs(layout.dy-reference.dy) > .10 * reference.dy for layout in fits)):
            return None
        soil = soil_pixels(frame)
        if all(abs(a-x) <= 6 and abs(b-y) <= 6 and probe_tile_supported(frame, layout, cell, soil=soil)
               for layout in fits for a, b in [layout.point(*cell)]):
            return x, y
        return None

    def recheck_probe_landing(self, points, index, witnesses, *, allow_alternate=False):
        """Re-anchor from two fresh guarded images, never the rejected old coordinates."""
        grid = self.vision.grid
        if len(points) != 24 or len(grid) != 24 or len(set(grid)) != 24 or len(witnesses) != 2:
            return None
        (first, earlier), (latest, frame) = witnesses
        if first is latest or first.size != latest.size or self.last_image is not latest:
            return None
        if not self.vision.confirm_repeated_pair(first, latest):
            return None
        proof = self.vision.verified_garden_frame
        if proof is None or proof[0] is not latest:
            return None
        layout = proof[1]
        if not (verify_open_layout(earlier, layout, confirmed=True)
                and verify_open_layout(frame, layout, confirmed=True)):
            return None
        cx, cy = layout.point(*grid[index])
        nearby = sorted(range(len(grid)), key=lambda i:
                        (layout.point(*grid[i])[0]-cx)**2 + (layout.point(*grid[i])[1]-cy)**2)
        candidates = nearby[:6] if allow_alternate else (index,)
        # Gate 20A：遍历多格前统一预计算两帧露土掩膜，避免每格重复 soil_pixels（10ms/次）
        soil_frame = soil_pixels(frame)
        soil_earlier = soil_pixels(earlier)
        for candidate in candidates:
            cell = grid[candidate]
            if (probe_tile_supported(frame, layout, cell, soil=soil_frame)
                    and probe_tile_supported(earlier, layout, cell, soil=soil_earlier)):
                if self.foreground_bundles() != {STAR_BUNDLE}:
                    return None
                return candidate, layout.point(*cell)
        return None

    @staticmethod
    def probe_timing_message(elapsed, frames, passed):
        return (f'抽查落点复核：{frames} 次取图，取图及稳定 {elapsed["capture"]*1000:.0f} 毫秒，'
                f'页面及遮挡 {elapsed["page"]*1000:.0f} 毫秒，奖励弹窗 OCR {elapsed["reward"]*1000:.0f} 毫秒，'
                f'静态对齐 {elapsed["align"]*1000:.0f} 毫秒，'
                f'网格及露土 {elapsed["verify"]*1000:.0f} 毫秒；{"通过" if passed else "未通过"}。')

    def probe_plot(self, points, index, label, phase, *, allow_alternate=False):
        self.phase = phase
        self._probe_selected_index = index
        # Gate 20A：同一抽查流程内固定前台判定（最多一次 dumpLayout，不随 TTL 过期重查）
        with self.foreground_cache_pin():
            try:
                point = self.checked_probe_point(points, index) if isinstance(self.vision, FarmVision) else points[index]
                index = self._probe_selected_index
            except ProbeLandingUnconfirmed as exc:
                may_switch = allow_alternate and not (self.data / 'farm_pending.json').exists()
                verified = self.recheck_probe_landing(points, index, exc.witnesses, allow_alternate=may_switch)
                if verified is None:
                    raise
                index, point = verified
                self.log('原落点未通过；用两张新图重新确认 24 块地及本次落点，未使用旧坐标。')
        self.log(f'{label}：点击第 {index+1}/{len(points)} 块地，坐标 {point}。')
        try:
            grid = [tuple(item) for item in (getattr(self.vision, 'grid', None) or [])]
            self._last_probe_cell = grid[index] if 0 <= index < len(grid) else None
        except Exception:  # noqa: BLE001 - 仅诊断用
            self._last_probe_cell = None
        pre_frame = getattr(self, 'last_image', None)
        self.click(point)
        self.wait(.8)
        state, response, basket = self.read_plot_response()
        # Gate 19C：成长阶段采样只用「点击前干净花园帧」+ 本次点击回执真值，0 额外截图/API
        self.observe_crop_stage(pre_frame, point, state,
                                getattr(self, '_last_probe_remaining', None))
        return state, response, basket

    def recover_garden_with_back(self, image, batch=None, *, attempts=2, delay=1.2):
        """Gate 9D 第一层：批量后误开覆盖页（如探索日志）时，最多 2 次 Back 回园，零重启。

        仅当鸿蒙星空仍独占前台、当前帧不是无遮挡自家花园（未见收获篮/作物栏/倒计时）时执行；
        每次 Back 后等待并复查 is_garden_frame，一旦回到花园立即返回新截图。
        初始画面本身已是花园、或存在已知面板、或非星空前台时返回 None（交给上层逻辑）。
        """
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        try:
            bundles = self.foreground_bundles()
        except Exception:
            return None
        if set(bundles) != {STAR_BUNDLE}:
            return None
        if not isinstance(self.vision, FarmVision):
            return None
        frame = self.vision.bgr(image)
        try:
            if self.vision.is_garden_frame(frame):
                return None
            if self.vision.overlay_scores(image, normalized_frame=frame)[0] >= .80:
                return None
            if self.vision.seedbar_visible(image, normalized_frame=frame):
                return None
            if self.vision.countdown_popup_score(image, normalized_frame=frame) >= .80:
                return None
        except FarmStopped:
            raise
        except Exception:
            return None
        label = f'{batch}后' if batch else '复查时'
        for attempt in range(1, max(1, int(attempts)) + 1):
            if self.stop.is_set():
                raise FarmStopped('已暂停。')
            try:
                if set(self.foreground_bundles()) != {STAR_BUNDLE}:
                    return None
            except Exception:
                return None
            self.log(f'{label}未见收获篮/作物栏/倒计时，判定为覆盖页；发送第 {attempt}/{attempts} 次系统返回键（Back）回园。')
            self.garden_input((), 'shell', 'uitest', 'uiInput', 'keyEvent', 'Back')
            # Gate 20A：发送系统返回键后前台可能变化，立刻失效缓存
            self.invalidate_foreground_cache()
            self.wait(delay)
            try:
                if self.stop.is_set():
                    raise FarmStopped('已暂停。')
                image = self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
                frame = self.vision.bgr(image)
                if self.vision.is_garden_frame(frame):
                    self.log(f'{label}已用 Back 返回自己的花园，继续本轮。')
                    return image
            except FarmStopped:
                raise
            except Exception as exc:
                self.log(f'{label}Back 后复查异常：{type(exc).__name__}: {exc}')
        return None

    def inspect_batch(self, image, batch, *, receipt_confirmed=False):
        """Verify separated plots before clearing the pending operation."""
        try:
            if receipt_confirmed:
                _, image, _ = self.inspect_batch_samples(image, batch, sample_limit=1)
            else:
                _, image, _ = self.inspect_batch_samples(image, batch)
        except ProbeLandingUnconfirmed as exc:
            # A dispatched batch with a temporarily unresolved tap location is
            # recoverable. Do not inherit the infinite calibration wait.
            if getattr(self, 'pending_phase', None) != batch:
                raise
            raise PostBatchGardenUnavailable(batch, exc) from None
        except PostBatchGardenUnavailable:
            # Gate 9D 第一层：批量后误开覆盖页（如探索日志）→ 最多 2 次 Back 回园，零重启继续本轮；
            # 回园后重新抽查一次确认本批结果（不再递归，避免 Back 死循环）。
            latest = getattr(self, 'last_image', None) or image
            recovered = self.recover_garden_with_back(latest, batch)
            if recovered is None:
                raise
            self.log(f'{batch}后已原地返回花园，跳过重启；继续抽查确认本批结果。')
            try:
                _, checked, _ = self.inspect_batch_samples(recovered, batch)
                return checked
            except PostBatchGardenUnavailable:
                raise
        return image

    def pending_sow_probe(self, image):
        """Keep the first observed cell so any second probe is on a different plot."""
        if not isinstance(self.vision, FarmVision):
            return None
        proof = self.vision.verified_garden_frame
        if proof is None or proof[0] is not image:
            return None
        layout = proof[1]
        cx, cy = layout.point(2.5, 1.5)
        cells = sorted(self.vision.grid,
                       key=lambda cell: sum((a-b)**2 for a, b in zip(layout.point(*cell), (cx, cy))))
        for cell in cells[:3]:
            point = self.cached_probe_point(image, layout, cell, allow_moved_pose=True)
            if point is not None:
                break
        else:
            return None
        self.phase = 'verify_sow'
        self.log(f'恢复上次播种：抽查中心地块 {point}，本轮不补播。')
        self.click(point)
        self.wait(.8)
        try:
            return cell, self.read_plot_response()
        except PlotResponseUnconfirmed as exc:
            raise PostBatchGardenUnavailable('播种', exc) from None

    def quick_batch_target(self, image, count):
        """Align the current frame to the known board, only verify the tile we tap."""
        reference = getattr(self, '_batch_probe_reference', None)
        capture = getattr(self, '_probe_capture', None)
        if (reference is None or capture is None or self.last_image is not image
                or capture[0] is not image or self.slow_mode_enabled()):
            return None
        before, layout, grid, scope = reference
        if before is image or before.size != image.size or len(grid) != count or tuple(self.vision.grid) != grid:
            return None
        _, started, target, identity, positions = capture

        def current():
            return (self._probe_capture is capture and self.last_image is image
                    and target == getattr(self.device, 'device', None)
                    and scope == capture[2:] and scope[2] is positions
                    and self.vision.positions is positions and self.daily_grid_identity() == identity
                    and image.size == getattr(self.device, 'screen_size', None)
                    and time.monotonic() - started <= BATCH_PROBE_FRAME_SECONDS)

        if not current():
            return None
        frame = self.vision.bgr(image)
        if self.reuse_stationary_full_grid(image, frame):
            _, _, previous_count = self._paired_full_grid
            aligned = self.vision.verified_garden_frame[1]
            if tuple(map(tuple, previous_count)) != grid:
                return None
            soil = soil_pixels(frame)
            cx, cy = aligned.point(2.5, 1.5)
            cells = sorted(grid, key=lambda rc: sum((a-b)**2 for a, b in zip(aligned.point(*rc), (cx, cy))))
            for cell in cells:
                if not probe_tile_supported(frame, aligned, cell, soil=soil):
                    continue
                if self.stop.is_set():
                    raise FarmStopped('已暂停。')
                if self.foreground_bundles() == {STAR_BUNDLE} and current():
                    return cell, aligned
                return None
            return None
        if (self.garden_page(image, normalized_frame=frame)[0] != 'garden'
                or not self.vision.clear_garden_frame(image, frame, anchor_confirmed=True)
                or self.is_reward_popup(image)):
            return None
        prior = self.vision.bgr(before)
        shift = board_surface_shift(prior, frame, layout)
        if shift is None:
            shift = board_scenery_shift(prior, frame, layout)
        if shift is None:
            # Plain rims may have no trackable patches (including the recorded
            # hand-overlay failure). Find unique current geometry in this same
            # frame, but do not re-enumerate or classify the 24 tiles.
            aligned = self.vision.rimless_candidate(image, frame)
        else:
            aligned = layout.translated(*shift)
        candidate = None
        if aligned is not None and (same_plot_centers(layout, aligned, 7) if shift is None
                                    else nearby_plot_centers(layout, aligned)):
            cx, cy = aligned.point(2.5, 1.5)
            cells = sorted(grid, key=lambda rc: sum((a-b)**2 for a, b in zip(aligned.point(*rc), (cx, cy))))
            # Gate 20A：24 格遍历共享同一帧露土掩膜（此前每格重算 soil_pixels）
            soil = soil_pixels(frame)
            candidate = next(((cell, aligned) for cell in cells
                              if probe_tile_supported(frame, aligned, cell, soil=soil)), None)
        if candidate is None and count == MAX_DEVICE_BATCH:
            candidate = self.clipped_cache_batch_target(frame, layout, grid)
            if candidate is None:
                candidate = self.clipped_local_batch_target(frame, layout, grid)
            if candidate is not None:
                self.log('当前边角地块出屏，按当前图一致的可见地块抽查，不回园复位。')
        if candidate is None:
            return None
        if self.stop.is_set():
            raise FarmStopped('已暂停。')
        return candidate if self.foreground_bundles() == {STAR_BUNDLE} and current() else None

    @staticmethod
    def read_clipped_cache(frame, record, samples, reference):
        if not isinstance(record, list) or len(record) != 2:
            return None
        layout = confirmed_layout(record[1])
        if (layout is None or abs(layout.dx-reference.dx) > .06*reference.dx
                or abs(layout.dy-reference.dy) > .06*reference.dy):
            return None
        shift = match_surface_samples(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), layout,
                                      samples, clipped_read=True, wide_vertical=True)
        if shift is None:
            return None
        current = layout.translated(*shift)
        width = frame.shape[1]
        if not (current.point(5, 0)[0] < 0 or current.point(0, 3)[0] >= width):
            return None
        restored = cv2.warpAffine(frame, np.float32([[1, 0, -shift[0]], [0, 1, -shift[1]]]),
                                  (width, frame.shape[0]))
        if not matches_outfit(outfit_view(restored), record[0]):
            return None
        return current

    def clipped_cache_batch_target(self, frame, reference, grid):
        store = self.vision.outfit_positions()
        if store is None:
            return None
        current = self.read_clipped_cache(frame, store.values.get('farm_runtime_layout'),
                                          store.values.get('farm_surface_samples'), reference)
        if current is None:
            return None
        clipped = clipped_corner_candidates(frame)
        side = 'left' if current.point(5, 0)[0] < 0 else 'right'
        if clipped is None or clipped[0] != side:
            return None
        soil = soil_pixels(frame)
        if soil_support(soil, current) < 21:
            return None
        mid = (frame.shape[1] / 2, current.point(2.5, 1.5)[1])
        cells = sorted((rc for rc in grid if 0 < rc[0] < 5 and 0 < rc[1] < 3),
                       key=lambda rc: sum((a-b)**2 for a,b in zip(current.point(*rc),mid)))
        for cell in cells:
            x,y = current.point(*cell)
            fits = [fit for fit in clipped[1]
                    if abs(fit.dx-current.dx) <= .06*current.dx and abs(fit.dy-current.dy) <= .06*current.dy
                    and abs(fit.point(*cell)[0]-x)/current.dx + abs(fit.point(*cell)[1]-y)/current.dy <= .35]
            if (len(fits) >= 3 and probe_tile_supported(frame, current, cell, soil=soil)
                    and all(probe_tile_supported(frame, fit, cell, soil=soil) for fit in fits)):
                return cell, current
        return None

    @staticmethod
    def clipped_local_batch_target(frame, reference, grid):
        clipped = clipped_corner_candidates(frame, include_margin=True)
        if clipped is None:
            return None
        _, alternatives = clipped
        fits = [fit for fit in alternatives
                if abs(fit.dx-reference.dx) <= .06*reference.dx
                and abs(fit.dy-reference.dy) <= .06*reference.dy]
        if len(fits) < 3:
            return None
        soil = soil_pixels(frame)
        mid_x, mid_y = frame.shape[1]/2, fits[0].point(2.5, 1.5)[1]
        interior = sorted((cell for cell in grid if 0 < cell[0] < 5 and 0 < cell[1] < 3),
                          key=lambda cell: sum((a-b)**2 for a, b in zip(fits[0].point(*cell), (mid_x,mid_y))))
        for cell in interior:
            coords = [fit.point(*cell) for fit in fits]
            if not all(probe_tile_supported(frame, fit, cell, soil=soil) for fit in fits):
                continue
            for fit, (x,y) in zip(fits, coords):
                if all(abs(a-x) <= .14*reference.dx and abs(b-y) <= .18*reference.dy for a,b in coords):
                    return cell, fit
        return None

    def verify_dispatched_batch(self, image, batch, count, sent):
        # Gate 12C：批量点击后若误触「铲除确认」弹窗，立刻发系统 Back 取消，绝不点确认。
        if self.cancel_uproot_confirm(image):
            self.wait(.8)
            image = self.transition_screenshot()
        receipt = getattr(self, '_full_batch_receipt', None)
        self._full_batch_receipt = None
        receipt_confirmed = (isinstance(self.vision, FarmVision) and sent == count == receipt
                             and count > 0 and self.pending_phase == batch)
        target = self.quick_batch_target(image, count) if receipt_confirmed else None
        targets = [self._cell_key(c) for c in (getattr(self, '_probe_target_cells', None) or [])]
        if target is not None and targets and tuple(target[0]) not in set(targets):
            # Gate 18C-Hotfix：单点快路径落在目标子集之外（如未收获幼苗格）→ 改走受限抽查
            self.log(f'{batch}后单点抽查候选格 {tuple(target[0])} 不在本次操作子集内，改用目标子集抽查。')
            target = None
        if receipt_confirmed and target is None and count == MAX_DEVICE_BATCH:
            capture = getattr(self, '_probe_capture', None)
            reference = getattr(self, '_batch_probe_reference', None)
            if (isinstance(image, Image.Image) and capture is not None and reference is not None and capture[0] is image
                    and self.last_image is image and reference[3] == capture[2:]
                    and capture[2] == getattr(self.device, 'device', None)
                    and capture[3] == self.daily_grid_identity()
                    and image.size == getattr(self.device, 'screen_size', None)
                    and self.vision.positions is capture[4]
                    and tuple(self.vision.grid or ()) == reference[2]):
                # A verified device receipt cannot prove game state. If this
                # current view is genuinely clipped, use the same guarded
                # two-frame recovery before the full-grid retry loop.
                relocated = self.recenter_pending_batch(image, reference[2], required_phase=batch)
                if relocated is not None:
                    return self.inspect_batch(relocated, batch, receipt_confirmed=True)
                current = self.last_image
                if current is not image and isinstance(current, Image.Image) and current.size == image.size:
                    image = current
                    target = self.quick_batch_target(image, count)
        if target is not None:
            cell, layout = target
            self.phase = 'verify_harvest' if batch == '收获' else 'verify_sow'
            point = layout.point(*cell)
            self.log(f'{batch}后复用本轮网格，抽查一块地 {point}，不重扫全盘。')
            self.click(point)
            self.wait(.35)
            try:
                state, response, _ = self.read_plot_response()
            except PlotResponseUnconfirmed as exc:
                recovered = self.recover_garden_with_back(self.last_image, batch)
                if recovered is not None:
                    self.log(f'{batch}后单点抽查时发现覆盖页，已 Back 回园，改走完整抽查复核。')
                    return self.inspect_batch(recovered, batch, receipt_confirmed=True)
                raise PostBatchGardenUnavailable(batch, exc) from None
            if (batch == '收获' and state == 'empty') or (batch == '播种' and state == 'growing'):
                self.log(f'{batch}后单点收到游戏回执。')
                if batch == '收获':
                    capture = self._batch_probe_reference[3]
                    self._batch_probe_reference = (image, layout, tuple(self.vision.grid), capture)
                else:
                    # Gate 19C：播后抽查拿到 growing 回执 → 从播后干净花园帧采集「幼苗」阶段样本
                    self.observe_crop_stage(image, point, state,
                                            getattr(self, '_last_probe_remaining', None))
                return response
            if batch == '播种' and state == 'mature':
                # 播种后抽查已成熟（极短周期或误判）：2 秒后复查，标记为占位值
                self.observed_maturity_at = time.time() + 2
                self.maturity_placeholder = True
                return response
            raise FarmBatchConflict(f'{batch}后抽查结果与预期不符，保留待确认记录，不重发批量操作。')
        if receipt_confirmed:
            return self.inspect_batch(image, batch, receipt_confirmed=True)
        return self.inspect_batch(image, batch)

    def inspect_batch_samples(self, image, batch=None, *, sample_limit=2, first_probe=None):
        expected = list(self.vision.grid)
        if batch is None:
            phase, label, valid = 'inspect', '恢复前抽查', None
        else:
            phase = 'verify_harvest' if batch == '收获' else 'verify_sow'
            label = PHASE_LABELS[phase]
            valid = ('empty',) if batch == '收获' else ('growing', 'mature')
        preparation_label = batch or '恢复抽查'
        # Gate 18C-Hotfix：收获/播种后抽查必须只在本次实际操作的格集合（target_cells）里选点，
        # 绝不去点未参与操作的幼苗格（否则误判 FarmBatchConflict 熔断）。
        targets = [self._cell_key(c) for c in (getattr(self, '_probe_target_cells', None) or [])]
        targets = [cell for cell in targets if cell is not None]
        allowed = [i for i, cell in enumerate(expected) if tuple(cell) in set(targets)] if targets else []
        if not allowed:
            allowed = list(range(len(expected)))
        sample_count = min(sample_limit, len(allowed)) if targets else min(sample_limit, len(expected))
        sample_count = max(1, sample_count)
        self.phase = phase
        if first_probe is None:
            points = self.prepare_batch_probe(image, preparation_label, expected)
            cx = sum(x for x, _ in points) / len(points)
            cy = sum(y for _, y in points) / len(points)
            by_center = sorted(allowed, key=lambda i: (points[i][0]-cx)**2 + (points[i][1]-cy)**2)
            first = by_center[0]
        else:
            first = expected.index(first_probe[0])
            by_center = sorted(allowed, key=lambda i: (expected[i][0]-2.5)**2 + (expected[i][1]-1.5)**2)
        indices = [first]
        if sample_count == 2 and len(by_center) > 1:
            row, col = expected[first]
            # Prefer a separation of at least two grid steps without favoring the corners.
            indices.append(max((i for i in by_center if i != first), key=lambda i: min(
                4, (expected[i][0]-row)**2 + (expected[i][1]-col)**2)))
        maturities = []
        previous_state = None
        for checked, index in enumerate(indices):
            if not checked and first_probe is not None:
                state, image, basket = first_probe[1]
                previous_state = state
                continue
            if checked:
                points = self.prepare_batch_probe(image, preparation_label, expected, previous_state=previous_state)
            try:
                state, image, basket = self.probe_plot(points, index, label, phase)
            except PlotResponseUnconfirmed:
                points = self.recover_plot_points(self.last_image, expected)
                if points is None:
                    raise
                state, image, basket = self.probe_plot(points, index, f'{label}复查', phase)
            if valid is None and previous_state is not None and state != previous_state:
                raise FarmBatchConflict('恢复前抽查发现地块状态不一致，未开始新的批量操作。')
            if valid is not None and state not in valid:
                actual = {'empty': '为空地', 'growing': '尚未成熟', 'mature': '已成熟'}[state]
                raise FarmBatchConflict(f'{label}未通过（{checked}/{sample_count} 符合预期）：第 {index+1} 块{actual}。'
                                        '不会重复点击或继续下一步。')
            previous_state = state
            if state == 'growing':
                maturities.append(self.observed_maturity_at)
        # 只采纳「真的读到了倒计时」的值：过滤 None 与 2 秒占位值，
        # 否则 max() 会把占位值当成熟时间（且含 None 时会抛 TypeError）。
        real = [m for m in maturities if isinstance(m, (int, float))
                and m > time.time() + 5]
        if real:
            self.observed_maturity_at = max(real)
            self.maturity_placeholder = False
        elif batch == '播种':
            # 播种后没读到倒计时：按作物周期估算，而不是 2 秒占位。
            estimated = time.time() + max(30, float(self.minutes) * 60)
            if self.observed_maturity_at is None or self.observed_maturity_at <= time.time() + 5:
                self.observed_maturity_at = estimated
                self.maturity_placeholder = False
                self.log(f'未读到倒计时，按作物周期估算成熟时间：'
                         f'{int(self.minutes * 60)} 秒后')
        if batch is not None:
            result_label = '为空地' if batch == '收获' else '已有作物'
            self.log(f'{batch}抽查 {sample_count}/{sample_count} 块{result_label}。')
        return state, image, basket

    def recover_plot_points(self, image, expected):
        self.log('首次抽查未确认，检查是否可以恢复花园并重新抽查；不重放批量操作。')
        clock = self.vision.countdown_popup_score(image)
        frame = self.vision.bgr(image)
        entry = self.navigation(frame, 'go_space')[0]
        if clock >= .80:
            try:
                image = self.close_overlay(image)
            except GardenPositionUnavailable:
                if entry < .88:
                    return None
                image = self.reset_garden(image)
        elif entry >= .88:
            if isinstance(self.vision, FarmVision) and self.garden_page(image)[0] == 'garden':
                self.log('仍在自己的花园，先原地确认抽查落点。')
                image = self.recheck_home_grid(image)
            else:
                image = self.reset_garden(image)
        else:
            self.log('当前画面缺少可确认的倒计时面板或花园入口，无法安全复查。')
            return None
        image = self.detect_daily_grid(image)
        if list(self.vision.grid) != expected:
            raise FarmNeedsReview('恢复后地块与本轮记录不一致，需重新确认。')
        return self.probe_points(image)

    def maturity_bubble_evidence(self, image):
        """成熟气泡的「可收获」标签模板证据：返回 (铲子按钮坐标, 匹配分)。"""
        return _maturity_bubble_evidence(self.vision, image)

    def maturity_bubble_button(self, image):
        """定位成熟气泡右侧的铲子（收获）按钮坐标（虚拟坐标系）；不足 0.85 分返回 None。"""
        return _maturity_bubble_evidence(self.vision, image)[0]

    def read_plot_response(self, *, max_frames=3):
        self.confirmed_countdown_frame = None
        self.confirmed_harvest_frame = None
        self.confirmed_seedbar_response = None
        self._last_probe_remaining = None
        last_ocr_error = None
        for attempt in range(max_frames):
            capture_start = time.perf_counter()
            image = self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
            # Gate 12C：一旦检测到「铲除确认」弹窗，立即发送系统 Back 取消关闭，绝不点确认；
            # 取消后重新取图再判读本次点击响应。
            if self.cancel_uproot_confirm(image):
                self.wait(.5)
                image = self.transition_screenshot(focus=PLOT_RESPONSE_AREA)
            observed_at = time.time()
            capture_ms = (time.perf_counter() - capture_start) * 1000
            signals_start = time.perf_counter()
            options = ({'normalized_frame': self.vision.bgr(image)}
                       if type(self.vision) is FarmVision and isinstance(image, Image.Image) else {})
            bar = self.vision.seedbar_visible(image, **options)
            seedbar_proof = getattr(self.vision, 'seedbar_evidence', {}) if type(self.vision) is FarmVision else {}
            basket = self.vision.basket_position(image, **options)
            clock = self.vision.countdown_popup_score(image, **options)
            signals_ms = (time.perf_counter() - signals_start) * 1000
            if clock >= .80:
                monitor.anchor(image, self.vision, 'countdown_clock', 'clock')
            if basket is not None:
                monitor.anchor(image, self.vision, 'basket', 'basket')
            timer_ms = None

            def log_timing():
                timings = (f'取图及稳定 {capture_ms:.0f} 毫秒，面板识别 {signals_ms:.0f} 毫秒')
                if timer_ms is not None:
                    timings += f'，倒计时 OCR {timer_ms:.0f} 毫秒'
                self.log(f'抽查点击回执（{attempt+1}/{max_frames}）：{timings}。')

            if bar and basket is None and clock < .80:
                self.confirmed_seedbar_response = image
                self.record_decision('structure', image, 'seedbar', _monitor_ms=signals_ms, **seedbar_proof)
                log_timing()
                self.log('点击结果：作物栏已打开，确认抽查地块为空地。')
                return 'empty', image, None
            remaining = None
            response_proof = dict(source='overlay_response')
            timer_start = time.perf_counter()
            try:
                review = self.review_timer_panel(image, bar, clock, basket is not None,
                                                 frame=options.get('normalized_frame'))
            except PanelRecognitionConflict as exc:
                timer_ms = (time.perf_counter() - timer_start) * 1000
                log_timing()
                if attempt + 1 == max_frames:
                    raise
                self.log(f'{exc} 等待新截图复查。')
                self.wait(.5)
                continue
            if review is not None:
                remaining, response_proof = review
                timer_ms = (time.perf_counter() - timer_start) * 1000
            elif not bar and (basket is None or clock >= .80):
                if clock < .80 and self.is_reward_popup(image):
                    raise FarmNeedsReview('检测到“图鉴等级奖励”弹窗，需重新核对批量操作结果。')
                timer_start = time.perf_counter()
                readers = (self.popup_countdown_text, self.popup_text) if clock >= .80 else (
                    self.popup_text, self.popup_countdown_text)
                for read in readers:
                    try:
                        text = read(image) or ''
                    except FarmStopped:
                        raise
                    except Exception as exc:
                        last_ocr_error = exc
                        self.log(f'倒计时识别失败：{exc}；尝试其他读法或重新截图。')
                        continue
                    remaining = parse_crop_countdown(text, self.crop_name, self.minutes)
                    if remaining is not None:
                        break
                timer_ms = (time.perf_counter() - timer_start) * 1000
            log_timing()
            if remaining is not None:
                if clock >= .80:
                    self.confirmed_countdown_frame = image
                self._last_probe_remaining = remaining
                self.observed_maturity_at = observed_at + remaining + 2
                self.maturity_placeholder = False
                self.record_decision('structure', image, 'growing', _monitor_ms=timer_ms, **response_proof,
                                     remaining_seconds=remaining, maturity_at=self.observed_maturity_at)
                self.log(f'点击结果：作物尚未成熟，剩余 {remaining} 秒，额外留 2 秒后检查。')
                start = getattr(self, '_timer_measure_start', None)
                if start is not None:
                    self.log(f'倒计时读数耗时 {time.perf_counter() - start:.1f} 秒；'
                             f'从本轮启动或进园检查起取图 {self._timer_snapshot_count} 张。')
                    self._timer_measure_start = None
                return 'growing', image, None
            if not bar and basket is not None and clock < .80:
                self.confirmed_harvest_frame = image
                self.record_decision('structure', image, 'mature', _monitor_ms=signals_ms,
                                     source='overlay_response', point=basket)
                self.log(f'点击结果：已识别收获篮，坐标 {basket}。')
                return 'mature', image, basket
            # 成熟态「作物名 / 成熟期 / 可收获」气泡：没有收获篮图标、没有倒计时图标，
            # 但 OCR 气泡文本含「可收获」且不含数字倒计时——这是明确的成熟响应，不能判未确认。
            # 收获按钮坐标必须来自模板实测：用 harvest_label 匹配框推导气泡右侧铲子圆钮，
            # 绝不使用任何编造/越界坐标（历史 (426,2100) 超出 VIRTUAL 高度 1920 会直接崩溃）。
            if not bar and basket is None and clock < .80 and remaining is None:
                bubble_text = ''
                try:
                    bubble_text = self.popup_text(image) or ''
                except FarmStopped:
                    raise
                except Exception:  # noqa: BLE001 - OCR 失败按原逻辑继续
                    bubble_text = ''
                compact = ''.join(str(bubble_text).split())
                mature_text = ('可收获' in compact or ('成熟' in compact and '收获' in compact)) \
                    and not any(ch.isdigit() for ch in compact)
                scoop, label_score = self.maturity_bubble_evidence(image)
                mature_bubble = (mature_text and scoop is not None) \
                    or (scoop is not None and label_score >= .88)
                if mature_bubble:
                    # Gate 20K-Hotfix4：气泡里的铲子坐标只作“已成熟”证据，绝不当作批量收获落点；
                    # 批量收获只认底部竹篮坐标（原整图模板 → 主题核心兜底），找不到就返回 None，
                    # 由 safe_batch_harvest_point 保持未确认，严格守住不误触铲除确认的安全红线。
                    harvest_point = None
                    try:
                        bottom = self.vision.basket_position(image)
                    except Exception:  # noqa: BLE001 - 底部定位失败按未确认处理
                        bottom = None
                    if bottom is not None and self.is_safe_harvest_point(bottom):
                        harvest_point = bottom
                    source = 'maturity_bubble' if mature_text else 'maturity_bubble_template'
                    self.confirmed_harvest_frame = image
                    self.record_decision('structure', image, 'mature', _monitor_ms=signals_ms,
                                         source=source, point=harvest_point or scoop)
                    if mature_text:
                        self.log(f'点击结果：已识别“可收获”成熟气泡，收获按钮坐标 {scoop}，判定已成熟；'
                                 f'底部收获篮坐标 {harvest_point}。')
                    else:
                        # Gate 20K-Hotfix3：真实雪景满花帧实测 tesseract 对奶油底气泡整段读空/乱码
                        # （farm_popup.png psm 11 输出 "as wer J - 量..."），但「可收获」文字模板稳定
                        # 命中 0.90+ 且铲子圆钮位置合法，属成熟气泡的直接视觉证据。
                        self.log(f'点击结果：气泡文字 OCR 未命中，但命中“可收获”标签模板'
                                 f'（{label_score:.2f}），收获按钮坐标 {scoop}，判定已成熟；'
                                 f'底部收获篮坐标 {harvest_point}。')
                    return 'mature', image, harvest_point
                if mature_text and scoop is None:
                    self.log('点击结果：已识别“可收获”成熟气泡，但未定位到铲子按钮，继续重试。')
            if attempt == 2 and not bar and basket is None and clock < .80 and self.phase != 'verify_sow':
                refreshed = self.calibrate_seedbar(image, fallback=True)
                if refreshed is not None:
                    self.log('点击结果：已校准作物栏，确认抽查地块为空地。')
                    return 'empty', refreshed, None
            self.record_decision('structure', image, 'unknown', _monitor_ms=signals_ms, **seedbar_proof)
            self.log(f'点击响应未确认（{attempt+1}/{max_frames}）：作物栏={bar}，篮子={basket is not None}，倒计时图标={clock:.3f}。')
            if attempt + 1 < max_frames:
                self.wait(.5)
        detail = f'（倒计时识别失败：{last_ocr_error}）' if last_ocr_error is not None else ''
        raise PlotResponseUnconfirmed(f'点击地块后无法确认倒计时、收获篮或作物栏{detail}，请检查诊断图。')

    def run_cycle(self):
        self.batch_retry_seconds = None
        self.seedbar_model_attempted = False
        self._tray_conflict_streak = 0
        # An interrupted cycle may already have changed the batch.
        maturity_path = self.data / 'farm_maturity.json'
        self._fast_timer_expected = False
        try:
            previous = json.loads(maturity_path.read_text(encoding='utf-8'))
            fingerprint = getattr(self.device, 'verified_fingerprint', None)
            self._fast_timer_expected = bool(
                fingerprint and previous.get('fingerprint') == fingerprint
                and previous.get('crop') == self.crop_name
                and float(previous.get('maturity_at', 0)) > time.time() + 12)
        except (OSError, AttributeError, TypeError, ValueError):
            pass
        maturity_path.unlink(missing_ok=True)
        self._last_cycle_was_blueprint = False
        harvested, planted = self._run_cycle()
        if ((harvested or planted)
                and not getattr(self, '_last_cycle_was_blueprint', False)):
            self._sync_twin_after_legacy_cycle(harvested, planted)
        target = getattr(self.device, 'device', None)
        if target and not self.retry_soon:
            maturity = self.observed_maturity_at
            if maturity is None and planted:
                maturity = confirmed_planting_maturity(self.data, self.crop_name, self.minutes, time.time())
            if maturity is not None:
                temporary = maturity_path.with_suffix('.tmp')
                try:
                    temporary.write_text(json.dumps({
                        'target': target, 'maturity_at': maturity,
                        'crop': self.crop_name,
                        'fingerprint': getattr(self.device, 'verified_fingerprint', None),
                    }, ensure_ascii=False), encoding='utf-8')
                    temporary.replace(maturity_path)
                except OSError as exc:
                    self.log(f'无法保存外出提醒所需的成熟时间：{exc}')
        return harvested, planted

    def try_cached_countdown(self, image):
        if (getattr(self, '_fast_timer_expected', False) is not True
                or not isinstance(self.vision, FarmVision)
                or getattr(self, '_prepared_foreground_frame', None) is not image):
            return None
        proof = self.vision.verified_garden_frame
        if proof is None or proof[0] is not image or not self.vision.used_outfit_profile(image):
            return None
        layout = proof[1]
        point = self.cached_probe_point(image, layout, (2, 1), startup_probe=True)
        if point is None:
            return None
        # Gate 17D：若首帧画面里还有未播种的已解锁空地（如新解锁的第 5 排），
        # 不能用倒计时快查直接收工，否则空地永远不会被补种；跳过快查走常规检查。
        census = self.plot_census(image)
        self._plot_census = census
        if int(census.get('empty') or 0) > 0:
            self.log(f'倒计时快查跳过：检测到 {census["empty"]} 块空地，进入常规检查补种空地。')
            return None
        self.phase = 'inspect'
        self.log('倒计时快查：利用进园当前图核对一块地，不清点整园，只取一张回执图。')
        self.click(point)
        self.wait(.3)
        try:
            state, response, _ = self.read_plot_response(max_frames=1)
        except PlotResponseUnconfirmed:
            return False
        if state != 'growing':
            return False
        self.observe_crop_stage(image, point, state,
                                getattr(self, '_last_probe_remaining', None))
        self.finish_countdown(response)
        self.log_plot_census(census)
        return True

    # ---------------------------------------------------------------- Gate 20B：蓝图引擎灰度
    def _blueprint_engine_mode(self):
        """Gate 20B/20G：执行引擎开关（blueprint 默认；legacy 经典兜底）。

        Gate 20G：runner 在蓝图连续异常 3 次时会为本任务实例设置
        `_engine_mode_override = "legacy"` 临时降级，不覆写全局持久化配置。
        """
        if getattr(self, "_engine_mode_override", None) == "legacy":
            return False
        try:
            from ..services import sample_registry
            mode = str(sample_registry.get_policy().get('farm_engine_mode') or 'blueprint').strip().lower()
            return mode == 'blueprint'
        except Exception:  # noqa: BLE001 - 策略读取失败一律走 legacy（绝不影响既有主流程）
            return False

    def _run_blueprint_cycle(self, image):
        """Gate 20G：把本轮委托给 24 格单帧蓝图引擎。

        蓝图模式不再观察 plot_ledger（Gate 20G）：避免矛盾的 [台账接管] 日志、
        重复 20 次视觉特征计算，以及把视觉猜测脏写进 plot_ledger_*.json。
        """
        image = self.detect_daily_grid(image)
        from . import blueprint_engine
        self.log('[蓝图引擎] 已接管本轮（farm_engine_mode=blueprint）')
        return blueprint_engine.BlueprintEngine(self).run_cycle(image)

    def _sync_twin_after_legacy_cycle(self, harvested, planted):
        """Gate 21G：经典引擎（含蓝图降级兜底）实际收种后同步地块台账。

        防止降级前的过期 mature 时间戳残留导致恢复后「实景空地、孪生绿色可收获」错位。
        """
        uid = int(getattr(self, 'owner_user_id', 0) or 0)
        if uid <= 0:
            return
        try:
            from ..services import digital_twin
            result = digital_twin.sync_plots_after_legacy(
                uid, observed_maturity_at=getattr(self, 'observed_maturity_at', None),
                now=int(time.time()))
            mode = result.get('mode')
            fallback = getattr(self, '_engine_mode_override', None) == 'legacy'
            self.log(f"[数字孪生] 经典引擎{'兜底' if fallback else ''}完成收种"
                     f"（收 {int(harvested or 0)} / 播 {int(planted or 0)}），"
                     f"台账 {result.get('plots_total', 0)} 格已同步为 {mode}，清除过期 mature 时间戳。")
        except Exception as exc:  # noqa: BLE001 - 同步失败不影响主流程
            self.log(f"[数字孪生] 经典引擎兜底后台账同步失败（忽略）：{type(exc).__name__}: {exc}")

    def _run_cycle(self):
        self._decision_trace = {}
        self.retry_soon = False
        self._timer_measure_start = None
        self.deferred_countdown_frame = None
        self._clean_probe_frame = None
        self._paired_full_grid = None
        self._batch_probe_reference = None
        self._full_batch_receipt = None
        self.observed_maturity_at = None
        self.confirmed_countdown_frame = None
        self.confirmed_harvest_frame = None
        self.seedbar_before_slide = None
        self._pending_batch_recenter_grid = None
        self.confirmed_seedbar_response = None
        # Gate 18C-Hotfix：每轮重置抽查/收获/补种子集与异构标志
        self._probe_target_cells = None
        self._hetero_target_cells = None
        self._replant_target_cells = None
        self._last_probe_cell = None
        self._supplement_mature_found = None
        # Gate 20A：每轮重新核对前台，不沿用上一轮（可能已切到桌面/其它应用）的缓存
        self.invalidate_foreground_cache()
        # Gate 9B：每轮开始前检查最新作物配置（只挂起切换，不打断生长中的旧作物）
        self.refresh_live_crop(before_sow=False)
        pending_path = self.data / 'farm_pending.json'
        if not pending_path.exists():
            self.pending_phase = None
            self.verify_pending_after_reconnect = False
        try:
            image = self.prepare_garden()
        except GardenCalibrationRequired:
            image = self.recenter_pending_batch(self.last_image)
            if image is None:
                raise
        path = self.device_seed_path()
        if self.seed_template is None and (path is None or not path.is_file()):
            raise SeedBarUnavailable('当前设备尚未配置预选种子的图标，请使用「从手机作物栏采集图标」。')
        # Gate 20B：24 格单帧蓝图引擎灰度 —— 默认 legacy 100% 走下方原路径；
        # blueprint 时在 prepare_garden() 之后把本轮委托给 BlueprintEngine。
        if self._blueprint_engine_mode():
            return self._run_blueprint_cycle(image)
        # Gate 17D：每轮新进园（唤醒 / 启动 / 新一轮检查）必须先基于首帧实时核验全部候选格位，
        # 动态刷新已解锁地块数（16 → 20 → 24）；同一轮内部的收后/播后抽查仍走已校准网格快路径。
        image = self.detect_daily_grid(image)
        # Gate 18C：进园首帧维护异构地块台账（0 额外截图；shadow 只打对账日志，active 接管调度）
        self._safe_observe_ledger(image)
        if not pending_path.exists():
            countdown = self.try_cached_countdown(image)
            if countdown is True:
                return 0, 0
            if countdown is False:
                self.log('倒计时快查未得到生长回执，回到正常检查；不按快查结果收种。')
                self.phase = 'prepare_garden'
                image = self.prepare_garden()
                image = self.detect_daily_grid(image)
        if (self._pending_batch_recenter_grid is not None
                and list(map(tuple, self.vision.grid)) != self._pending_batch_recenter_grid):
            # Gate 8F：复位后遮挡解除可能识别出更多地块（如 15 → 16），旧 pending 坐标已不适用；
            # 不抛 FarmBatchConflict 死锁，清理过期待确认记录，交回主循环按当前实测继续、不重放旧批次。
            self.log(f'复位后的网格编号与待确认批次不一致（记录 {len(self._pending_batch_recenter_grid)} 块，'
                     f'当前 {len(self.vision.grid)} 块）；已清理过期待确认记录，不重放旧批次，按当前画面继续。')
            self.clear_pending()
        count = len(self.vision.grid)
        if not 1 <= count <= MAX_DEVICE_BATCH:
            raise FarmNeedsReview('已解锁地块数量无效。')
        self.log(f'已确认 {count} 块已解锁地块；点击抽查状态，不按作物颜色或外观分类。')
        # Gate 17D：基于当前帧如实统计「已解锁总数 / 生长中 / 空地」，并作为后续补种的调度提示
        self._plot_census = self.plot_census(image)
        self.log_plot_census(self._plot_census)
        if pending_path.exists():
            try:
                pending = json.loads(pending_path.read_text(encoding='utf-8'))
                if pending['phase'] not in ('收获', '播种'):
                    raise ValueError('批量操作阶段无效')
                if not isinstance(pending['crop'], str) or not pending['crop'].strip():
                    raise ValueError('记录的作物名称无效')
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise FarmBatchConflict(f'上次批量操作记录无法确认：{exc}') from exc
            self.pending_phase = pending['phase']
            state, image, basket = self.resume_pending(image, pending)
            if self.stop.is_set():
                raise FarmStopped('已暂停。')
            if state == 'waiting':
                self.finish_countdown(image)
                return 0, 0
            if state == 'growing':
                if self.pending_phase == '播种' and pending['crop'] == self.crop_name:
                    self.record_planting(confirmed=True)
                self.clear_pending()
            # For a new action mark_pending atomically replaces the old record
            # only once the new target has actually been confirmed.
            self.log('已核实当前花园状态，根据本轮抽查结果继续。')
        else:
            state, image, basket = self.inspect_plot(image, '检查本批状态')
        if state == 'growing':
            self.finish_countdown(image)
            # 主抽查回执先写入台账（状态与剩余时间按视觉群扩散），再由代表格复核补齐其余群
            self.note_ledger_probe(getattr(self, '_last_probe_cell', None), 'growing',
                                   getattr(self, '_last_probe_remaining', None))
            # Gate 18C-Hotfix：异构双群代表格核验 —— 主抽查命中生长中时仍逐群复核其余代表格；
            # 任一代表格命中 mature（收获篮）→ 立即定向收获成熟子批，绝不按幼苗倒计时睡 3 小时。
            hetero = None
            if not self._ledger_defer_replant():
                hetero = self.hetero_probe_groups(
                    image, probed_state='growing',
                    probed_cell=getattr(self, '_last_probe_cell', None))
            if hetero and hetero.get('mature_cells'):
                state = 'mature'
                basket = hetero.get('basket')
                image = hetero.get('frame') or image
                self._hetero_target_cells = [tuple(c) for c in hetero['mature_cells']]
                self._probe_target_cells = list(self._hetero_target_cells)
                self._replant_target_cells = list(self._hetero_target_cells)
            else:
                if self._ledger_defer_replant():
                    self.log('本轮尚未成熟且触发齐步收敛，暂不零散补种。')
                    return 0, 0
                # Gate 17D：混合状态（部分地块生长中 + 新解锁空地）→ 只对空地补种，
                # 保留已生长作物的最早成熟调度，不重复点击已种地块。
                supplemented = self.supplement_empty_plots(image, confirmed_growing=True)
                mature_hit = getattr(self, '_supplement_mature_found', None)
                if mature_hit:
                    cells = [self._cell_key(c) for c in (mature_hit.get('cells') or [])]
                    cells = [c for c in cells if c]
                    self.log(f'[异构兜底] 补种探针命中成熟（收获篮），'
                             f'仅收获同视觉特征成熟子批 {len(cells)} 格。')
                    state = 'mature'
                    basket = mature_hit.get('basket')
                    image = mature_hit.get('frame') or image
                    self._hetero_target_cells = cells
                    self._probe_target_cells = list(cells)
                    self._replant_target_cells = list(cells)
                elif supplemented:
                    self.log(f'本批其余地块尚未成熟，本轮只补种 {supplemented} 块空地并保留原成熟调度。')
                    return 0, supplemented
                else:
                    self.log('本批尚未成熟，本轮只读取游戏剩余时间，不收获或播种。')
                    return 0, 0
        harvested = planted = 0
        if state == 'mature':
            self.phase = 'harvest'
            # Gate 12C：批量收获前必须确认底部收获篮的有效安全坐标（远离气泡右侧小铲子）。
            # 实测（21:48:47）识别到「可收获」气泡后按小铲子 (580,998) 连点 16 次会误触
            # 「铲除确认」弹窗；确认不了底部收获篮就拒绝批量点击。
            harvest_point = self.safe_batch_harvest_point(image, basket)
            if harvest_point is None:
                # Gate 19C：收获篮模板缺失/失配 → 轻量自愈定位（仅记录候选，待后续成功收获回执再入库）
                self.heal_ui_control(image, 'global_ui', 'basket')
                self.log('未确认底部收获篮有效安全坐标（仅气泡小铲子不用于批量收获），'
                         '本轮拒绝批量点击，避免误触铲除确认。')
                raise FarmNeedsReview('未确认底部收获篮安全坐标，未执行批量收获，请关闭气泡后重试。')
            self.confirm_ui_heal('global_ui', 'basket')
            basket = harvest_point
            # Gate 17D：若画面已明确区分出「空置的已解锁格」（如新解锁第 5 排 4 块空土），
            # 只按实际有作物的数量收获，避免对空土重复点收获篮。
            # Gate 18C-Hotfix：异构场景只收「已确认成熟子批」，绝不把幼苗/幽灵格算进收获次数
            plan = getattr(self, '_ledger_plan', None) or {}
            target_cells = [tuple(c) for c in (getattr(self, '_hetero_target_cells', None) or [])]
            if not target_cells and getattr(self, '_ledger_mode', 'off') != 'off':
                mature_keys = [self._cell_key(key) for key in (plan.get('harvest_cells') or [])]
                mature_keys = [key for key in mature_keys if key is not None]
                if 0 < len(mature_keys) < count:
                    target_cells = mature_keys
            if target_cells:
                self._hetero_target_cells = target_cells
                self._probe_target_cells = list(target_cells)
                self._replant_target_cells = list(target_cells)
                harvest_count = min(count, len(target_cells))
            elif self._ledger_active() and plan.get('harvest_cells'):
                # Gate 18C：active 模式按台账成熟子集数量收获（如催熟 5 株只收 5 株），绝不误触未熟地块
                harvest_count = min(count, len(plan['harvest_cells']))
            else:
                harvest_count = harvest_click_count(getattr(self, '_plot_census', None), count)
            if harvest_count != count:
                self.log(f'本批按实际可收获地块数执行：已解锁 {count} 块，其中空地 '
                         f'{count - harvest_count} 块不参与收获。')
            self.log(f'按同一批次的 {harvest_count} 块地连续点击收获篮 {harvest_count} 次。')
            self.mark_pending('收获')
            self.record_decision('action', image, 'dispatching', batch='收获', point=basket, count=harvest_count)
            harvested = self.click_batch(basket, harvest_count, harvest=True)
            self.record_decision('action', image, 'sent', batch='收获', point=basket, count=harvested)
            self.log(f'收获触摸回执 {harvested}/{harvest_count}。')
            image = self.verify_dispatched_batch(self.transition_screenshot(), '收获', harvest_count, harvested)
            self.record_decision('action', image, 'verified', batch='收获', device_touches=harvested)
            self._ledger_mark_harvested(harvest_count)
            state = 'empty'
            self.clear_pending()
        if state == 'empty':
            # Gate 17D：播种次数按真实空地数执行 —— 全盘空地（含 16 块收获后）按全部已解锁数
            # （如 20 块）播满，不再停留在旧缓存 16 块；混合状态只补空地。
            # 用本轮首帧统计推算：本轮空地 = 首帧空地 + 刚完成收获的地块数。
            if self._ledger_defer_replant():
                self.log(f'本轮结束：收获触摸 {harvested} 次，播种触摸 0 次；齐步收敛暂不零散补种。')
                return harvested, 0
            census_before = getattr(self, '_plot_census', None) or {}
            known_unknown = int(census_before.get('unknown') or 0)
            known_empty = int(census_before.get('empty') or 0)
            # Gate 18C-Hotfix：异构收种只补回「本次实际收获的空地」（成熟子批），
            # 绝不对未参与收获的幼苗格或幽灵锚点格多发播种点击（防点穿「我的背包」）。
            replant_targets = [tuple(c) for c in (getattr(self, '_replant_target_cells', None) or [])]
            if replant_targets:
                sow_count = min(count, len(replant_targets))
            elif census_before and known_unknown <= count // 4 and known_empty + harvested > 0:
                sow_count = min(count, known_empty + harvested)
            elif census_before:
                sow_count = sow_click_count(census_before, count)
            else:
                sow_count = count
            if sow_count != count:
                self.log(f'本轮播种按实际空地数执行：{sow_count} 块（已解锁 {count} 块，'
                         f'其中 {count - sow_count} 块已有作物）。')
            # Gate 9B：空地进入播种前热切换作物（清空预选种子缓存，重新选新作物图标）
            self.refresh_live_crop(before_sow=True)
            switched_path = self.device_seed_path()
            if self.seed_template is None and (switched_path is None or not switched_path.is_file()):
                raise SeedBarUnavailable(
                    f'切换后的作物“{self.crop_name}”尚未配置预选种子图标，'
                    '请使用「从手机作物栏采集图标」后再继续。')
            position, image = self.crop_position(image)
            positions = getattr(self.vision, 'seedbar_positions', None)
            path = self.device_seed_path()
            if positions is not None and (positions.box('tray') is not None or (path is not None and path.is_file())):
                image = self.screenshot()
            current = self.confirm_seed(image)
            if current is None or any(abs(a - b) > 8 for a, b in zip(position, current)):
                raise FarmNeedsReview('暂未确认作物栏或预选种子。')
            position = current
            seed_image = image
            self._confirmed_seed = (self.crop_name, position)
            self.phase = 'sow'
            self.log(f'已确认预选种子，按同一批次播种 {sow_count} 次：{self.crop_name}。')
            pending = self.mark_pending('播种')
            self.record_planting(confirmed=False)
            self.record_decision('action', image, 'dispatching', batch='播种', point=position, count=sow_count)
            self._full_batch_receipt = None
            planted = self.click_batch(position, sow_count)
            self.record_decision('action', image, 'sent', batch='播种', point=position, count=planted)
            if planted == sow_count:
                pending['dispatch_finished'] = True
                if self._full_batch_receipt == sow_count:
                    pending['receipt_count'] = sow_count
                pending['sow_count'] = sow_count
                self.save_pending(pending)
            self.log(f'播种触摸回执 {planted}/{sow_count}。')
            image = self.verify_dispatched_batch(self.transition_screenshot(), '播种', sow_count, planted)
            self.record_decision('action', image, 'verified', batch='播种', device_touches=planted)
            if type(self.vision) is FarmVision:
                try:
                    self.vision.remember_seedbar(seed_image)
                except OSError as exc:
                    self.log(f'保存作物栏位置缓存失败，本轮继续：{exc}')
            self._ledger_mark_replanted(planted or sow_count)
            self.sync_ledger_deadline()
            self._replant_target_cells = None
            self._hetero_target_cells = None
            self._probe_target_cells = None
            self.record_planting(confirmed=True)
            self.clear_pending()
            self._crop_switched_recently = False
            # Gate 18B：L3 实证入库 —— 只有「预选态复核一致 + 播种触摸全部回执 +
            # 画面确认已种下」才允许把该图标写入样本字典（候选）。
            l2_candidate = getattr(self, '_l2_seed_candidate', None)
            if l2_candidate is not None and planted == sow_count:
                try:
                    from ..services import sample_autolearn as _learn
                    _learn.commit_verified_seed(self, seed_image, l2_candidate, log=self.log)
                except Exception as exc:  # noqa: BLE001 - 采集失败不影响本轮播种结果
                    self.log(f'自动采集入库失败（忽略）：{type(exc).__name__}: {exc}')
            self._l2_seed_candidate = None
            self._l2_seed_anchor = None
            self.finish_countdown(image)
        self.clear_newly_expanded_cells()
        self.log(f'本轮结束：收获触摸 {harvested} 次，播种触摸 {planted} 次；结果按同批次抽查。')
        return harvested, planted

    def record_planting(self, confirmed):
        state = {'crop': self.crop_name, 'maturity_minutes': self.minutes,
                 'last_attempt_at': time.time(), 'confirmed': confirmed}
        temp = self.data / 'farm_state.tmp'
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(self.data / 'farm_state.json')

    def resume_pending(self, image, pending):
        phase = pending['phase']
        identity = self.daily_grid_identity() or {}
        fingerprint = pending.get('fingerprint')
        if fingerprint and fingerprint != identity.get('fingerprint'):
            raise FarmBatchConflict('当前设备与原批次不一致，暂不进行收种。')
        same_grid = pending.get('grid') == [list(p) for p in self.vision.grid]
        same_crop = pending['crop'] == self.crop_name
        if self.verify_pending_after_reconnect and (not same_grid or not same_crop):
            raise FarmBatchConflict('无线重连后，上次待确认批次与当前地块或作物设置不一致。')
        if not same_crop:
            # Gate 8F：作物配置已变化，旧批次不再适用；实地抽查后清理过期记录并交回主循环。
            state, response, basket = self.inspect_batch_samples(image)
            self.log(f'待确认记录作物（{pending["crop"]}）与当前配置（{self.crop_name}）不一致，'
                     '不重放旧批次；已清理过期记录，按当前画面继续。')
            self.clear_pending()
            return state, response, basket

        first = None
        if phase == '播种' and same_grid and same_crop:
            first = self.pending_sow_probe(image)
            if first:
                cell, (state, response, basket) = first
                now = time.time()
                scoped = (fingerprint and identity.get('size') == pending.get('size')
                          and type(pending.get('receipt_count')) is int
                          and pending['receipt_count'] == len(self.vision.grid)
                          and type(pending.get('started_at')) in (int, float)
                          and 0 < pending['started_at'] <= now)
                if state == 'growing' and self.observed_maturity_at and self.observed_maturity_at > now:
                    if scoped:
                        pending.update(maturity_at=self.observed_maturity_at, timer_cell=list(cell))
                        self.save_pending(pending)
                    self.log('已取得游戏倒计时，保留上次播种记录，到期再核对，不做第二次抽查。')
                    return 'waiting', response, None
                if (state == 'mature' and scoped and pending.get('timer_cell') == list(cell)
                        and type(pending.get('maturity_at')) in (int, float)
                        and pending['started_at'] < pending['maturity_at'] <= now
                        and self.confirmed_basket(response)):
                    self.log('同设备同地块的游戏倒计时已到期，本次抽查确认成熟，接续收获。')
                    return state, response, basket
        state, response, basket = self.inspect_batch_samples(image, first_probe=first)
        if not same_grid:
            # Gate 8F：仅因遮挡恢复导致当前识别地块数与旧记录不同（如 15 → 16）时，旧批次坐标不再适用；
            # 实地抽查已确认当前可操作状态（空地 / 生长中 / 已成熟），安全清理过期记录并按当前实测继续。
            state_label = {'empty': '空地', 'growing': '生长中', 'mature': '已成熟'}.get(state, state)
            recorded = len(pending.get('grid') or [])
            self.log(f'待确认批次地块数已变化（记录 {recorded} 块，当前 {len(self.vision.grid)} 块），'
                     f'实地抽查确认当前为{state_label}；不重放旧批次，已清理过期记录并按当前画面继续。')
            self.clear_pending()
            return state, response, basket
        if phase == '收获' and state == 'mature':
            raise FarmBatchConflict('当前状态仍可能重复收获，本轮不会重复点击。')
        if phase == '播种' and state == 'empty':
            count = len(self.vision.grid)
            receipt = pending.get('receipt_count')
            finished = (pending.get('dispatch_finished') is True
                        or (type(receipt) is int and receipt == count))
            if (not finished or not fingerprint or not same_grid or not identity.get('size')
                    or identity['size'] != pending.get('size')):
                raise FarmBatchConflict('旧播种尚不能确认已结束，或设备、画面尺寸、地块不一致；不重发旧批次。')
            response = self.confirm_empty_board_for_new_sow(response, identity)
            self.log(f'旧播种已结束，当前确认 {count}/{count} 块空地；按当前作物建立新批次，不重发旧批次。')
        return state, response, basket

    def recovery_empty_frame(self, image, expected):
        # Get current geometry and visible empty candidates, not historical count.
        vision = self.vision
        frame = vision.bgr(image)
        if (self.garden_page(image, normalized_frame=frame)[0] != 'garden'
                or not vision.clear_garden_frame(image, frame, anchor_confirmed=True)
                or self.is_reward_popup(image)):
            raise FarmBatchConflict('全盘复核未确认无面板的自家花园；不重发旧批次。')
        layout = vision.board_layout(image)
        visible, _ = vision.detect_grid(image, allow_uncertain=True, layout=layout, normalized_frame=frame)
        allowed = set(expected)
        if not set(visible) <= allowed:
            raise FarmBatchConflict('当前可见地块超出旧批次范围；不重发旧批次。')
        visible = [cell for cell in visible if probe_tile_supported(frame, layout, cell)]
        results = vision.classify_plots(frame, [layout.point(*cell) for cell in visible])
        return layout, {cell: state for cell, (state, _) in zip(visible, results)}

    def confirm_empty_board_for_new_sow(self, response, identity):
        # Verify the full board and return the live game seed-panel response.
        expected = list(map(tuple, self.vision.grid))

        def check_scope():
            if self.stop.is_set():
                raise FarmStopped('已暂停。')
            if (list(map(tuple, self.vision.grid)) != expected
                    or self.daily_grid_identity() != identity):
                raise FarmBatchConflict('全盘复核时设备或地块发生变化；不重发旧批次。')

        check_scope()
        self.prepare_batch_probe(response, '恢复抽查', expected, previous_state='empty')
        first = self.probe_reference[0]
        first_layout, first_states = self.recovery_empty_frame(first, expected)
        fresh = self.transition_screenshot()
        self.prepare_batch_probe(fresh, '恢复抽查', expected)
        fresh = self.probe_reference[0]
        fresh_layout, fresh_states = self.recovery_empty_frame(fresh, expected)
        if fresh is first or not same_plot_centers(first_layout, fresh_layout, 6):
            raise FarmBatchConflict('相邻新图的地块布局不一致，不能确认整园为空。')
        check_scope()
        if any(first_states.get(c) == fresh_states.get(c) == 'plant' for c in expected):
            raise FarmBatchConflict('全盘复核发现仍有作物，不开始新的整园播种。')
        unclear = [i for i, c in enumerate(expected)
                   if not (first_states.get(c) == fresh_states.get(c) == 'empty')]
        self.log(f'空地复核：{len(expected) - len(unclear)}/{len(expected)} 块双图确认，'
                 f'{len(unclear)} 块需游戏回执。')
        # A final real empty-plot response opens the seed panel for the existing
        # current-crop confirmation. If some cells were unclear, reuse the last
        # of those responses rather than opening the panel again.
        indices = unclear or [len(expected) // 2]
        for step, index in enumerate(indices):
            check_scope()
            points = self.prepare_batch_probe(fresh, '恢复抽查', expected,
                                              previous_state='empty' if step else None)
            current_layout = self.vision.board_layout(self.probe_reference[0])
            if not same_plot_centers(fresh_layout, current_layout, 6):
                raise FarmBatchConflict('补查空地时画面布局已变化，本轮不播种。')
            state, fresh, _ = self.probe_plot(points, index, '全盘空地复核', 'inspect')
            if state != 'empty':
                raise FarmBatchConflict(f'第 {index + 1} 块未确认空地，不开始新的整园播种。')
        check_scope()
        return fresh

    def save_pending(self, record):
        path = self.data / 'farm_pending.json'
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        temp.replace(path)

    def mark_pending(self, phase):
        identity = self.daily_grid_identity() or {}
        record = dict(phase=phase, crop=self.crop_name, started_at=time.time(),
                      fingerprint=identity.get('fingerprint'), size=identity.get('size'),
                      grid=[list(p) for p in self.vision.grid])
        self.save_pending(record)
        # Harvest and sow are two independently journaled batches, even when
        # dispatched in one run_cycle. A proven harvest recenter must not
        # consume the one allowed for a subsequently dispatched sow batch.
        self._pending_batch_recenter_grid = None
        self.pending_phase = phase
        return record

    def clear_pending(self):
        self.verify_pending_after_reconnect = False
        (self.data / 'farm_pending.json').unlink(missing_ok=True)
        self.pending_phase = None

    # ---------------------------------------------------------------- Gate 20B-Hotfix：空转熔断
    def measured_remaining_seconds(self):
        """本轮实测到的最小剩余时间（秒，>0 才算实测）；用于空转熔断保底等待。"""
        values = []
        for attr in ("_blueprint_remaining_seconds", "_last_probe_remaining"):
            raw = getattr(self, attr, None)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
                values.append(float(raw))
        observed = getattr(self, "observed_maturity_at", None)
        if (isinstance(observed, (int, float)) and not isinstance(observed, bool)
                and not getattr(self, "maturity_placeholder", False)):
            delta = float(observed) - time.time()
            if delta > 0:
                values.append(delta)
        return min(values) if values else None

    def idle_fuse_seconds(self, seconds, harvested, planted):
        """Gate 20B-Hotfix：本轮 0 收 0 播且存在实测 remaining>0 时，至少等实测最小剩余时间。

        杜绝「0 收 0 播却 2 秒死循环不熄屏」：保底 30 秒，且不低于实测最小剩余时间。
        """
        if harvested or planted:
            return seconds
        measured = self.measured_remaining_seconds()
        if not measured:
            return seconds
        floor = max(30.0, float(measured))
        try:
            current = float(seconds)
        except (TypeError, ValueError):
            current = 0.0
        if current < floor:
            self.log(f"空转熔断：本轮 0 收 0 播，按实测最小剩余 {int(measured)} 秒等待"
                     f"（保底 30 秒，原计划 {seconds:g} 秒）。")
            return floor
        return seconds

    def run(self):
        expected = getattr(self.device, 'device', None)
        first = True
        while not self.stop.is_set():
            try:
                if not first and expected and hasattr(self.device, 'reconnect_expected'):
                    self.device.reconnect_expected(expected)
                    self.log('已确认手机连接。')
                first = False
                harvested, planted = self.run_cycle()
                seconds = 2 if self.retry_soon else runner_next_check_seconds(self, planted)
                seconds = self.ledger_next_check_seconds(seconds)
                # Gate 20B-Hotfix：0 收 0 播空转熔断（存在实测剩余时不再 2 秒死循环）
                seconds = self.idle_fuse_seconds(seconds, harvested, planted)
                deadline = time.monotonic() + seconds
                self.log(f'等待 {seconds:g} 秒后再次检查；可随时暂停。')
                if self.friend_harvest and not self.retry_soon:
                    from friend_harvest import FriendHarvester
                    FriendHarvester(self).run(deadline)
                self.wait(max(0, deadline - time.monotonic()))
            except FarmStopped as exc:
                if not self.stop.is_set(): self.diagnostic(str(exc))
                raise
            except Exception as exc:
                self.diagnostic(str(exc))
                raise
