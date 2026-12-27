"""Gate 20K：跨主题通用识别增强（消除绿草主题耦合）。

合成 4 套不同主题背景（绿草 / 雪景白底 / 樱花粉底 / 夜景深蓝底）的 852x1920 花园帧：
  · 20 格棕色耕地 + 4 格与主题同色的未解锁格，等轴测菱形布局与格缝一致；
  · verify_open_layout 在 4 种主题下均通过；弹窗遮挡帧 / 非花园帧 / 严重偏移布局仍被拦截；
  · perceive_blueprint 在 4 种主题下均准确识别 locked=4（白雪未解锁格绝不误判成熟白花/空地），
    20 个已解锁格分类不受背景色影响；
  · reset_garden 在静态模板 score=0.84 但 OCR/VLM 自愈已定位「前往星空」时复用坐标完成复位，
    不再抛 FarmStopped。
"""
from __future__ import annotations

import types
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import farm_board
from sfa_web.farm_core.farm_board import BoardLayout
from sfa_web.services import sample_autolearn

LAYOUT = BoardLayout(520.0, 1127.0, 90.0, 42.0, manual=True)
GRID_20 = [(row, col) for row in range(5) for col in range(4)]
LOCKED_4 = [(5, col) for col in range(4)]
NOW = 1_800_000_000.0


def _hsv_bgr(h, s, v):
    return tuple(int(x) for x in cv2.cvtColor(np.uint8([[[h, s, v]]]),
                                              cv2.COLOR_HSV2BGR)[0, 0])


SOIL = _hsv_bgr(15, 130, 120)
RIDGE = _hsv_bgr(20, 95, 190)
GOLD = _hsv_bgr(22, 220, 240)
RED = _hsv_bgr(2, 180, 110)
# 主题背景：绿草 / 雪景白底 / 樱花粉底 / 夜景深蓝底
THEMES = {
    "grass": _hsv_bgr(60, 140, 120),
    "snow": _hsv_bgr(0, 0, 240),
    "sakura": _hsv_bgr(165, 60, 240),
    "night": _hsv_bgr(110, 200, 70),
}


def _diamond(cx, cy, dx, dy, grow=0):
    pts = np.array([
        [cx, cy - dy - grow],
        [cx + dx + grow, cy],
        [cx, cy + dy + grow],
        [cx - dx - grow, cy],
    ], dtype=np.int32)
    return pts.reshape(-1, 1, 2)


def _theme_frame(theme, states=None, *, locked=LOCKED_4, dx=90.0, dy=42.0):
    """合成主题花园帧：主题背景 + 20 格棕色菱形耕地 + 全 24 格菱形格缝 + 作物色块。"""
    states = states or {}
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = THEMES[theme]
    # 先铺 20 格耕地菱形
    for row, col in GRID_20:
        if (row, col) in locked:
            continue
        cx, cy = LAYOUT.point(row, col)
        cv2.fillPoly(frame, [_diamond(cx, cy, dx - 1, dy - 1)], SOIL)
    # 所有 24 格菱形格缝（主题无关的几何骨架）
    for row in range(6):
        for col in range(4):
            cx, cy = LAYOUT.point(row, col)
            cv2.polylines(frame, [_diamond(cx, cy, dx - 1, dy - 1)], True, RIDGE, 13)
    for cell, state in states.items():
        x, y = LAYOUT.point(*cell)
        if state == "mature":
            frame[y - 30:y + 8, x - 18:x + 18] = GOLD
        elif state == "growing":
            frame[y - 16:y + 2, x - 9:x + 9] = RED
    return frame


def _realistic_snow_frame(states=None):
    """Gate 20K-Hotfix：真机雪景特征重建（4 格白雪未解锁 + 20 格棕色耕地幼苗 +
    立体白雪包边 + 粉白雪地 + 周边小屋/装饰/按钮覆盖多处背景采样点）。"""
    frame = _theme_frame("snow", states or {}).copy()
    pink = _hsv_bgr(170, 18, 250)
    snow_white = _hsv_bgr(0, 0, 255)
    mask = np.all(frame == np.array(THEMES["snow"], np.uint8), axis=2)
    frame[mask] = pink
    for row in range(6):
        for col in range(4):
            cx, cy = LAYOUT.point(row, col)
            cv2.polylines(frame, [_diamond(cx, cy, 89, 41)], True, snow_white, 14)
    # 外围立体积雪包边与平滑装饰（旧 8 点采样会被污染成 None）
    frame[1000:1072, 250:650] = _hsv_bgr(25, 70, 130)       # 上方小屋/装饰
    frame[1080:1350, 0:46] = _hsv_bgr(80, 90, 90)           # 左侧树木（不侵入最左格）
    frame[1080:1200, 816:852] = _hsv_bgr(15, 130, 170)      # 右侧装饰（不侵入最右格）
    return frame


def _realistic_snow_frame(states=None):
    """Gate 20K-Hotfix：真机雪景特征重建（4 格白雪未解锁 + 20 格棕色耕地幼苗 +
    立体白雪包边 + 粉白雪地 + 周边小屋/装饰/按钮覆盖多处背景采样点）。"""
    frame = _theme_frame("snow", states or {}).copy()
    pink = _hsv_bgr(170, 18, 250)
    snow_white = _hsv_bgr(0, 0, 255)
    mask = np.all(frame == np.array(THEMES["snow"], np.uint8), axis=2)
    frame[mask] = pink
    for row in range(6):
        for col in range(4):
            cx, cy = LAYOUT.point(row, col)
            cv2.polylines(frame, [_diamond(cx, cy, 89, 41)], True, snow_white, 14)
    # 外围立体积雪包边与平滑装饰（旧 8 点采样会被污染成 None）
    frame[1000:1072, 250:650] = _hsv_bgr(25, 70, 130)       # 上方小屋/装饰
    frame[1080:1350, 0:46] = _hsv_bgr(80, 90, 90)           # 左侧树木（不侵入最左格）
    frame[1080:1200, 816:852] = _hsv_bgr(15, 130, 170)      # 右侧装饰（不侵入最右格）
    return frame


def _image():
    return Image.new("RGB", (852, 1920), (30, 60, 30))


# ================================================================ 1) 跨主题布局校验
def test_verify_open_layout_accepts_all_four_themes():
    for theme in THEMES:
        frame = _theme_frame(theme, {tuple(cell): "growing" for cell in GRID_20})
        assert farm_board.verify_open_layout(frame, LAYOUT, confirmed=True), f"{theme} 主题应通过校验"


def test_verify_open_layout_still_rejects_overlay_non_garden_and_shifted():
    # 弹窗遮挡：整块地块被不透明面板盖住
    covered = _theme_frame("snow", {tuple(cell): "growing" for cell in GRID_20})
    covered[980:1540, 60:800] = _hsv_bgr(0, 0, 245)
    assert not farm_board.verify_open_layout(covered, LAYOUT, confirmed=True)

    # 非花园页面：纯色 UI 页面（无菱形格缝）
    other_page = np.zeros((1920, 852, 3), np.uint8)
    other_page[:, :] = _hsv_bgr(210, 90, 60)
    assert not farm_board.verify_open_layout(other_page, LAYOUT, confirmed=True)

    # 视角严重偏移：布局四角出屏
    shifted = BoardLayout(360.0, 1127.0, 90.0, 42.0, manual=True)
    frame = _theme_frame("night", {tuple(cell): "growing" for cell in GRID_20})
    assert not farm_board.verify_open_layout(frame, shifted, confirmed=True)


def test_fit_open_board_geometry_fallback_works_in_snow_theme():
    """彩色底板模板失配时，几何（耕地掩码 + 格缝）拟合在雪景白底同样能找到棋盘。"""
    frame = _theme_frame("snow", {tuple(cell): "growing" for cell in GRID_20})
    fits = list(farm_board.fit_open_board(frame))
    assert fits, "雪景白底应能通过几何拟合找到棋盘"
    assert any(farm_board.nearby_plot_centers(layout, LAYOUT) for layout, _clipped in fits)


# ================================================================ 2) 跨主题蓝图感知
class FakeVision:
    def __init__(self, frame, unlocked=()):
        self.frame = frame.copy()
        self.grid = [tuple(cell) for cell in unlocked]
        self.calibrated_board = SimpleNamespace(layout=LAYOUT)
        self.verified_garden_frame = None

    def bgr(self, image):
        return self.frame


class FakeRunner:
    def __init__(self, tmp_path, frame, unlocked=()):
        self.data = Path(tmp_path)
        self.owner_user_id = 1
        self.vision = FakeVision(frame, unlocked)
        self.last_image = _image()
        self.logs = []
        self.settings = {"cloud_vlm_assist": True}

    def log(self, text):
        self.logs.append(text)

    def live_setting(self, key, default=None):
        return self.settings.get(key, default)

    def daily_grid_identity(self):
        return {"fingerprint": "fp-gate20k"}


def test_perceive_blueprint_locked_and_classification_across_themes(env, tmp_path):
    empties = GRID_20[:8]
    matures = GRID_20[8:14]
    sprouts = GRID_20[14:20]
    states = {**{cell: "empty" for cell in empties},
              **{cell: "mature" for cell in matures},
              **{cell: "growing" for cell in sprouts}}
    for theme in THEMES:
        frame = _theme_frame(theme, states)
        runner = FakeRunner(tmp_path, frame, unlocked=())
        blueprint, _source, _elapsed = be.perceive_blueprint(
            runner, runner.last_image, now=NOW, log=runner.log, clock=lambda: NOW)
        counts = {state: len(blueprint.by_state(state)) for state in be.STATES}
        assert counts["locked"] == 4, f"{theme}: locked 应为 4，实际 {counts}"
        assert counts["mature"] == 6, f"{theme}: mature 应为 6，实际 {counts}"
        assert counts["empty"] == 8, f"{theme}: empty 应为 8，实际 {counts}"
        assert counts["growing"] == 6, f"{theme}: growing 应为 6，实际 {counts}"
        locked_cells = {(c.row, c.col) for c in blueprint.by_state("locked")}
        assert locked_cells == set(LOCKED_4), f"{theme}: 未解锁格定位错误 {locked_cells}"


# ================================================================ 3) reset_garden 复用自愈定位
def _farm_runner_stub(monkeypatch, *, navigation_result, healed):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.vision = SimpleNamespace(bgr=lambda image: np.zeros((1920, 852, 3), np.uint8),
                                    overlay_scores=lambda image, normalized_frame=None: (0.1, 0.1),
                                    go_space=None, return_garden=None)
    runner.clicks = []
    runner.logs = []
    runner.phase = "idle"
    runner.log = runner.logs.append
    runner.click = lambda point: runner.clicks.append(tuple(point))
    runner.is_reward_popup = lambda image: False
    runner.dismiss_garden_overlay = lambda **kwargs: _image()
    runner.heal_calls = []

    def navigation(frame, name):
        if name == "go_space":
            return navigation_result
        return 0.3, None

    runner.navigation = navigation
    runner.return_from_space = lambda first=None, **kwargs: "returned"

    def heal_ui_control(image, category, name, **kwargs):
        runner.heal_calls.append((category, name))
        return healed

    runner.heal_ui_control = heal_ui_control
    return runner


def test_reset_garden_reuses_ocr_or_vlm_heal_point(monkeypatch):
    image = _image()
    healed = {"label": "花园 · 前往星空", "point": (426, 860), "source": "ocr",
              "similarity": 0.0, "category": "global_ui", "name": "go_space"}
    runner = _farm_runner_stub(monkeypatch, navigation_result=(0.84, None), healed=healed)
    assert runner.reset_garden(image) == "returned"
    assert runner.clicks == [(426, 860)], runner.clicks
    assert runner.heal_calls == [("global_ui", "go_space")]


def test_reset_garden_does_not_click_when_no_entry_found(monkeypatch):
    image = _image()
    runner = _farm_runner_stub(monkeypatch, navigation_result=(0.40, None), healed=None)
    try:
        runner.reset_garden(image)
    except farm_mod.FarmStopped:
        pass
    else:
        raise AssertionError("未定位到入口应抛 FarmStopped")
    assert runner.clicks == []


def test_reset_garden_reuses_cached_ocr_heal_from_earlier_cycle(monkeypatch):
    """07:27:42 OCR 已命中「前往星空」并缓存 → 07:27:56 复位直接复用，不再重复调 OCR/VLM。"""
    image = _image()
    runner = _farm_runner_stub(monkeypatch, navigation_result=(0.84, None), healed=None)
    assert farm_mod.FarmRunner.remember_ui_heal.__get__(runner) is not None
    farm_mod.FarmRunner.remember_ui_heal(
        runner, "global_ui", "go_space",
        {"label": "花园 · 前往星空", "point": (428, 862), "source": "ocr",
         "similarity": 0.0})
    assert runner.reset_garden(image) == "returned"
    assert runner.clicks == [(428, 862)], runner.clicks
    assert runner.heal_calls == [], "应复用缓存，不再重复触发 OCR/VLM"


def test_center_cropped_navigation_ignores_theme_border():
    """模板外围是主题背景边、中心是按钮内容：中心裁剪灰度匹配仍能定位到按钮中心。"""
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = _hsv_bgr(0, 0, 240)  # 雪景白底
    template = np.zeros((40, 60, 3), np.uint8)
    template[:, :] = _hsv_bgr(60, 140, 120)  # 外围是旧绿草主题边
    template[10:30, 15:45] = _hsv_bgr(0, 0, 235)
    cv2.rectangle(template, (20, 16), (24, 24), (30, 30, 30), -1)
    cv2.rectangle(template, (32, 16), (36, 24), (30, 30, 30), -1)
    frame[300:340, 200:260] = template
    vision = object.__new__(farm_mod.FarmVision)
    vision.go_space = template
    hit = vision._center_cropped_navigation(frame, "go_space")
    assert hit is not None
    score, point = hit
    assert score >= 0.84
    assert abs(point[0] - 230) <= 3 and abs(point[1] - 320) <= 3, point


# ================================================================ 4) Gate 20K-Hotfix 回归
def test_builtin_navigation_accepts_center_crop_point_without_unpack_crash():
    """P0：_builtin_navigation 兼容 locate_template 的 4 元组框与中心裁剪的 2 元组点。"""
    frame = _theme_frame("snow", {tuple(cell): "growing" for cell in GRID_20})
    template = np.zeros((40, 60, 3), np.uint8)
    template[:, :] = _hsv_bgr(60, 140, 120)  # 外围旧绿草边 → 整图模板失配
    template[10:30, 15:45] = _hsv_bgr(0, 0, 235)
    cv2.rectangle(template, (20, 16), (24, 24), (30, 30, 30), -1)
    cv2.rectangle(template, (32, 16), (36, 24), (30, 30, 30), -1)
    # 只粘贴模板中心裁剪区（去掉主题背景边），使整图模板失配、中心裁剪命中
    inset_y, inset_x = int(40 * 0.18), int(60 * 0.18)
    crop = template[inset_y:40 - inset_y, inset_x:60 - inset_x]
    frame[300:300 + crop.shape[0], 215:215 + crop.shape[1]] = crop
    vision = object.__new__(farm_mod.FarmVision)
    vision.go_space = template
    vision._center_cropped_navigation = types.MethodType(
        farm_mod.FarmVision._center_cropped_navigation, vision)
    score, point = farm_mod.FarmVision._builtin_navigation(
        vision, frame, "go_space", 0.84, (0, 0))
    assert isinstance(point, tuple) and len(point) == 2, point
    expect = (215 + crop.shape[1] // 2, 300 + crop.shape[0] // 2)
    assert abs(point[0] - expect[0]) <= 4 and abs(point[1] - expect[1]) <= 4, point
    assert score >= 0.84


def test_reset_garden_center_crop_fallback_does_not_crash(monkeypatch):
    image = _image()
    frame = _theme_frame("snow", {tuple(cell): "growing" for cell in GRID_20})
    template = np.zeros((40, 60, 3), np.uint8)
    template[:, :] = _hsv_bgr(60, 140, 120)
    template[10:30, 15:45] = _hsv_bgr(0, 0, 235)
    cv2.rectangle(template, (20, 16), (24, 24), (30, 30, 30), -1)
    cv2.rectangle(template, (32, 16), (36, 24), (30, 30, 30), -1)
    inset_y, inset_x = int(40 * 0.18), int(60 * 0.18)
    crop = template[inset_y:40 - inset_y, inset_x:60 - inset_x]
    frame[300:300 + crop.shape[0], 215:215 + crop.shape[1]] = crop
    runner = _farm_runner_stub(monkeypatch, navigation_result=(0.84, None), healed=None)
    vision = SimpleNamespace(bgr=lambda img: frame,
                             overlay_scores=lambda img, normalized_frame=None: (0.1, 0.1),
                             go_space=template, return_garden=None)
    vision._center_cropped_navigation = types.MethodType(
        farm_mod.FarmVision._center_cropped_navigation, vision)
    runner.vision = vision
    assert runner.reset_garden(image) == "returned"
    assert len(runner.clicks) == 1
    cx, cy = runner.clicks[0]
    expect = (215 + crop.shape[1] // 2, 300 + crop.shape[0] // 2)
    assert abs(cx - expect[0]) <= 4 and abs(cy - expect[1]) <= 4, runner.clicks


def test_realistic_snow_negatives_remain_rejected():
    """真实雪景同底色下：弹窗遮挡 / 非花园 / 网格偏移出屏 3 个负例必须继续拒绝。"""
    base = _realistic_snow_frame({tuple(cell): "growing" for cell in GRID_20})
    covered = base.copy()
    covered[1050:1560, 40:820] = _hsv_bgr(0, 0, 245)
    assert not farm_board.verify_open_layout(covered, LAYOUT, confirmed=True)

    other = np.zeros((1920, 852, 3), np.uint8)
    other[:, :] = _hsv_bgr(210, 90, 60)
    assert not farm_board.verify_open_layout(other, LAYOUT, confirmed=True)

    shifted = BoardLayout(360.0, 1127.0, 90.0, 42.0, manual=True)
    assert not farm_board.verify_open_layout(base, shifted, confirmed=True)


def test_realistic_snow_frame_passes_verify_with_decorated_background():
    frame = _realistic_snow_frame({tuple(cell): "growing" for cell in GRID_20})
    profile = farm_board.theme_background(frame, LAYOUT)
    assert profile is not None, "立体雪边+装饰背景下仍应拿到主题背景主色"
    assert farm_board.theme_plot_support(frame, LAYOUT, background=profile) >= 20
    assert farm_board.verify_open_layout(frame, LAYOUT, confirmed=True)


def test_realistic_snow_perceive_keeps_locked_four():
    frame = _realistic_snow_frame({tuple(cell): "growing" for cell in GRID_20})
    runner = FakeRunner(Path("."), frame, unlocked=())
    blueprint, _source, _elapsed = be.perceive_blueprint(
        runner, runner.last_image, now=NOW, log=runner.log, clock=lambda: NOW)
    counts = {state: len(blueprint.by_state(state)) for state in be.STATES}
    assert counts["locked"] == 4, counts


def test_heal_ui_control_reuses_short_cache_during_vlm_cooldown(monkeypatch):
    """P1：VLM 定位一次后进入冷却，17 秒内再次 heal_ui_control 直接命中 5 分钟缓存。"""
    image = _image()
    calls = []

    def fake_heal(runner, image, category, name, **kwargs):
        calls.append((category, name))
        return {"label": "花园 · 前往星空", "point": (416, 470), "source": "vlm",
                "similarity": 0.0, "category": category, "name": name}

    monkeypatch.setattr(sample_autolearn, "heal_missing_control", fake_heal)
    runner = _farm_runner_stub(monkeypatch, navigation_result=(0.84, None), healed=None)
    for attr in ("heal_ui_control", "remember_ui_heal", "cached_ui_heal"):
        setattr(runner, attr, types.MethodType(getattr(farm_mod.FarmRunner, attr), runner))
    runner._control_heal_cache = {}

    first = runner.heal_ui_control(image, "global_ui", "go_space")
    assert first["point"] == (416, 470)
    assert len(calls) == 1

    # 模拟 VLM 冷却 101 秒：第二次若再走上游会返回 None/报错；必须命中缓存
    monkeypatch.setattr(sample_autolearn, "heal_missing_control",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应再次调用 OCR/VLM")))
    second = runner.heal_ui_control(image, "global_ui", "go_space")
    assert second["point"] == (416, 470)
    assert second.get("cached") is True
    assert len(calls) == 1
    # 复位链路同样复用缓存坐标完成点击，不再 GardenReturnRequired
    assert runner.reset_garden(image) == "returned"
    assert runner.clicks == [(416, 470)]


# ================================================================ 5) Gate 20K-Hotfix2：真机雪景参数回归
REAL_SNOW_LAYOUT = BoardLayout(515.0, 1050.0, 90.0, 42.0, manual=True)
REAL_SNOW_BG = (234, 216, 243)      # 真机雪景外圈粉白雪地实测 BGR
REAL_LOCKED_SNOW = (238, 244, 255)  # 真机白雪未解锁块实测 BGR


def _real_snow_frame(kind: str):
    """按真机 Mate 80 雪景实测参数合成：格心(515,1050) dx=90 dy=42，20 格棕色耕地 +
    4 格白雪未解锁（含第 5 行第 0 格木牌噪点）+ 立体白雪包边 + 粉白雪地。"""
    frame = np.zeros((1920, 852, 3), np.uint8)
    frame[:, :] = REAL_SNOW_BG
    L = REAL_SNOW_LAYOUT
    dx, dy = L.dx, L.dy
    # 整盘 24 格菱形连成一体（略放大 1px 保证格与格无缝连通，贴近真机整块耕地）
    for row in range(6):
        for col in range(4):
            cx, cy = L.point(row, col)
            cv2.fillPoly(frame, [_diamond(cx, cy, dx + 1, dy + 1)], SOIL)
    # 第 5 行 4 格为白雪未解锁地块（保留外圈棕色木框）
    for col in range(4):
        cx, cy = L.point(5, col)
        cv2.fillPoly(frame, [_diamond(cx, cy, dx - 8, dy - 6)], REAL_LOCKED_SNOW)
    # 立体白雪包边（棋盘外圈一圈白色雪边）
    for row in range(6):
        for col in range(4):
            cx, cy = L.point(row, col)
            cv2.polylines(frame, [_diamond(cx, cy, dx - 25, dy - 10)], True,
                          _hsv_bgr(20, 110, 150), 2)
    outer = np.array([
        [L.x, L.y - dy],
        [L.x + 4 * dx, L.y + 3 * dy],
        [L.x - 2 * dx, L.y + 9 * dy],
        [L.x - 6 * dx, L.y + 5 * dy],
    ], np.int32).reshape(-1, 1, 2)
    cv2.polylines(frame, [outer], True, _hsv_bgr(0, 0, 252), 11)
    # 第 5 行第 0 格「未解锁」木牌噪点（真机 bg ratio 被压低到 ~0.42~0.54）
    x0, y0 = L.point(5, 0)
    cv2.rectangle(frame, (x0 - 38, y0 - 34), (x0 - 8, y0 - 12), _hsv_bgr(30, 140, 170), -1)
    cv2.rectangle(frame, (x0 - 34, y0 - 30), (x0 - 12, y0 - 16), _hsv_bgr(120, 80, 180), -1)
    if kind == "full":
        for row in range(5):
            for col in range(4):
                x, y = L.point(row, col)
                # 真机满花粉花冠位于格心上方约 55~67px，粉紫色高亮低饱和
                frame[y - 72:y - 38, x - 18:x + 18] = _hsv_bgr(170, 90, 240)
    else:
        for row in range(5):
            for col in range(4):
                x, y = L.point(row, col)
                frame[y - 16:y + 2, x - 9:x + 9] = _hsv_bgr(60, 180, 170)
    return frame


class _SnowRunner:
    def __init__(self, frame, layout):
        self.data = Path(".")
        self.owner_user_id = 1
        self.logs = []
        self.settings = {}
        self.vision = SimpleNamespace(
            bgr=lambda image: frame, grid=[],
            calibrated_board=SimpleNamespace(layout=layout),
            verified_garden_frame=None)

    def log(self, text):
        self.logs.append(text)

    def live_setting(self, key, default=None):
        return self.settings.get(key, default)

    def daily_grid_identity(self):
        return {"fingerprint": "fp-real-snow"}


def test_real_snow_layout_fit_verify_and_perceive():
    """真机雪景参数：满花/幼苗两套都定位到 (515,1050) 附近，校验通过，locked=4。"""
    expect_class = {"full": ("mature", 20), "seed": ("growing", 20)}
    for kind, (state, count) in expect_class.items():
        frame = _real_snow_frame(kind)
        fit = farm_board.theme_board_fit(frame)
        assert fit is not None, f"{kind}: 主题无关定位失败"
        assert abs(fit.x - 515) <= 6 and abs(fit.y - 1050) <= 8, fit
        assert abs(fit.dx - 90) <= 2 and abs(fit.dy - 42) <= 2, fit
        ok, reason = farm_board.verify_open_layout_detail(frame, fit, confirmed=True)
        assert ok and reason == "", (kind, reason)
        runner = _SnowRunner(frame, fit)
        blueprint, _source, _elapsed = be.perceive_blueprint(
            runner, Image.new("RGB", (852, 1920)), layout=fit, now=NOW,
            log=runner.log, clock=lambda: NOW)
        counts = {st: len(blueprint.by_state(st)) for st in be.STATES}
        assert counts["locked"] == 4, (kind, counts)
        assert counts[state] == count, (kind, counts)
        assert counts["empty"] == 0, (kind, counts)


def test_real_snow_stale_layout_and_negatives_rejected_with_reason():
    frame = _real_snow_frame("seed")
    stale = BoardLayout(520.0, 1127.0, 90.0, 42.0, manual=True)
    ok, reason = farm_board.verify_open_layout_detail(frame, stale, confirmed=True)
    assert not ok
    assert "seam(" in reason and "theme_soil_cells=" in reason, reason

    fit = farm_board.theme_board_fit(frame)
    assert fit is not None
    # 弹窗遮挡：整盘盖住
    covered = frame.copy()
    covered[1000:1450, 40:820] = REAL_SNOW_BG
    ok, reason = farm_board.verify_open_layout_detail(covered, fit, confirmed=True)
    assert not ok and "seam(" in reason, reason
    # 非花园页面
    other = np.zeros((1920, 852, 3), np.uint8)
    other[:, :] = _hsv_bgr(210, 90, 60)
    ok, reason = farm_board.verify_open_layout_detail(other, fit, confirmed=True)
    assert not ok, reason
    # 网格明显偏移/出屏
    shifted = BoardLayout(360.0, 1127.0, 90.0, 42.0, manual=True)
    ok, reason = farm_board.verify_open_layout_detail(frame, shifted, confirmed=True)
    assert not ok and "centers_outside_safe" in reason, reason


def test_grid_guard_reject_log_includes_reason(monkeypatch):
    from sfa_web.adapter import core, grid_guard

    frame = _real_snow_frame("seed")
    covered = frame.copy()
    covered[1000:1450, 40:820] = REAL_SNOW_BG
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    farm_mod_errors = core.load("farm")
    board = [520.0, 1127.0, 90.0, 42.0]

    class _Vision:
        verified_garden_frame = None

        def bgr(self, img):
            return covered

        def board_layout(self, img, force=False, normalized_frame=None):
            raise farm_mod_errors.GardenPositionUnavailable("原生定位出屏")

        def track_confirmed_layout(self, fr, prev):
            return None

        def remember_verified_frame(self, img, chosen):
            self.verified_garden_frame = (img, chosen)

    logs: list[str] = []
    runner = SimpleNamespace(vision=_Vision())
    monkeypatch.setattr(grid_guard, "_board_module", lambda: farm_board)
    assert grid_guard.apply(runner, _FakePositionsLocal({"confirmed_board": board}), logs.append)
    with pytest.raises(Exception) as caught:
        runner.vision.board_layout(image)
    assert type(caught.value).__name__ == "GardenViewportUnsafe"
    reject = [line for line in logs if "未通过当前帧接缝/露土校验" in line]
    assert reject and "reason=" in reject[-1], logs


class _FakePositionsLocal:
    def __init__(self, values):
        self.values = values


# ================================================================ 6) Gate 20K-Hotfix3：落点精度与缓存清理
def _petal_polluted_snow_frame():
    """真实 10:05 雪景满花帧的特征复刻：顶行上方叠了「会被旧土壤掩膜误命中」的黄橙花瓣/花影。

    旧 theme_board_fit 用「首段密集耕地行」当顶行顶点 → top_y 被拉高约 0.8 行（实测 34px），
    点击落到格上沿/花冠；未解锁垫链锚点法必须完全不为此漂移。
    """
    frame = _real_snow_frame("seed").copy()
    pollen = _hsv_bgr(20, 150, 170)  # 旧 soil_pixels 区间内的向日葵暗部/叶影色
    frame[940:1006, 470:560] = pollen
    frame[1020:1040, 610:700] = pollen
    frame[1090:1108, 280:360] = pollen
    return frame


@pytest.mark.parametrize("kind", ["full", "seed", "polluted"])
def test_theme_board_fit_click_points_centered_strict(kind):
    """20 个已解锁格心必须命中耕地/作物、4 个未解锁格心必须落背景，且坐标按像素紧卡（<半格）。"""
    frame = _petal_polluted_snow_frame() if kind == "polluted" else _real_snow_frame(kind)
    fit = farm_board.theme_board_fit(frame)
    assert fit is not None, kind
    # 半格 dy≈21px；容差 4px（≈0.1 行），整体偏移半格以上必定失败
    assert abs(fit.x - 515.0) <= 4.0, (kind, fit)
    assert abs(fit.y - 1050.0) <= 4.0, (kind, fit)
    assert abs(fit.dx - 90.0) <= 1.0 and abs(fit.dy - 42.0) <= 1.0, (kind, fit)
    background = farm_board.theme_background(frame, fit)["bgr"]
    precision = farm_board.theme_click_precision(frame, fit, background=background)
    assert precision["available"] is True
    assert precision["unlocked_hits"] == 20, (kind, precision)
    assert precision["locked_clear"] == 4, (kind, precision)
    # 逐格像素级核对：已解锁格心 7x7 邻域为耕地/作物，未解锁格心 7x7 邻域为垫子/背景
    content = farm_board._theme_content_mask(frame, background)
    for row in range(5):
        for col in range(4):
            x, y = fit.point(row, col)
            patch = content[y - 3:y + 4, x - 3:x + 4]
            assert float(patch.mean()) >= 0.70, (kind, "unlocked", row, col, float(patch.mean()))
    for col in range(4):
        x, y = fit.point(5, col)
        patch = content[y - 3:y + 4, x - 3:x + 4]
        assert float(patch.mean()) <= 0.30, (kind, "locked", col, float(patch.mean()))


def test_hotfix3_wrong_offset_layouts_rejected_with_precision_reason():
    """旧错位布局（上移 34px 的 518,1018,89,43 与下移 2.5 行的旧标定 520,1127）必须被拒。"""
    frame = _real_snow_frame("full")
    shifted_up = BoardLayout(518.0, 1018.0, 89.0, 43.0)
    ok, reason = farm_board.verify_open_layout_detail(frame, shifted_up, confirmed=True)
    assert not ok and "click_precision=" in reason, reason
    stale = BoardLayout(520.0, 1127.0, 90.0, 42.0, manual=True)
    ok, reason = farm_board.verify_open_layout_detail(frame, stale, confirmed=True)
    assert not ok, reason
    # 上移半行（21px≈0.5dy）同样必须被拒：未解锁行压到已解锁格上
    shifted_half_up = BoardLayout(515.0, 1029.0, 90.0, 42.0)
    ok, reason = farm_board.verify_open_layout_detail(frame, shifted_half_up, confirmed=True)
    assert not ok and "click_precision=" in reason, reason
    # 真值布局仍放行
    fit = farm_board.theme_board_fit(frame)
    assert fit is not None
    ok, reason = farm_board.verify_open_layout_detail(frame, fit, confirmed=True)
    assert ok and reason == "", reason


def test_grid_guard_runtime_layout_cleared_after_two_unresponsive_probes(monkeypatch):
    """连续 2 格探针无响应 → blueprint 引擎调用 reset hook 清掉 grid_guard 运行期布局缓存。"""
    from sfa_web.adapter import core, grid_guard

    frame = _real_snow_frame("seed")
    image = Image.new("RGB", (852, 1920), (10, 20, 30))
    farm_errors = core.load("farm")

    class _Vision:
        verified_garden_frame = None
        calibrated_board = None

        def __init__(self):
            self.native_calls = 0

        def bgr(self, img):
            return frame

        def board_layout(self, img, force=False, normalized_frame=None):
            self.native_calls += 1
            return farm_board.theme_board_fit(frame)

        def track_confirmed_layout(self, fr, previous):
            return None

        def remember_verified_frame(self, img, layout):
            self.verified_garden_frame = (img, layout)

    vision = _Vision()
    logs: list[str] = []
    runner = SimpleNamespace(vision=vision)
    monkeypatch.setattr(grid_guard, "_board_module", lambda: farm_board)
    # 旧标定（下移 2.5 行）必须被落点精度拒绝，转而走原生/主题拟合
    assert grid_guard.apply(runner, _FakePositionsLocal({"confirmed_board": [520.0, 1127.0, 90.0, 42.0]}),
                            logs.append)
    first = vision.board_layout(image)
    assert first is not None and abs(first.y - 1050.0) <= 4.0
    assert vision.native_calls == 1
    # 第二次命中本会话 runtime_layout 快路径，不再重跑原生
    second = vision.board_layout(image)
    assert second is not None and abs(second.y - 1050.0) <= 4.0
    assert vision.native_calls == 1
    # 连续 2 格探针无响应 → 引擎调用 reset hook 清理缓存
    assert callable(runner.reset_grid_runtime_layout)
    runner.actions: list[int] = []
    runner.log = logs.append
    engine = be.BlueprintEngine(runner, log=logs.append, clock=lambda: NOW)

    def _unconfirmed():
        raise farm_errors.PlotResponseUnconfirmed("点击响应未确认")

    runner.read_plot_response = _unconfirmed
    for index in (0, 1):
        with pytest.raises(farm_errors.PlotResponseUnconfirmed):
            engine._read_response(index)
    assert engine._clicks_unresponsive is True
    # 缓存已清：下一帧必须重新走原生/主题定位
    third = vision.board_layout(image)
    assert third is not None and abs(third.y - 1050.0) <= 4.0
    assert vision.native_calls == 2


def test_snow_mature_bubble_recognized_when_ocr_blind():
    """真机雪景满花：tesseract 对奶油底气泡读空/乱码，但「可收获」标签模板 0.90+ 命中应判成熟。"""
    runner = farm_mod.FarmRunner.__new__(farm_mod.FarmRunner)
    logs: list[str] = []
    runner.log = logs.append
    runner.phase = "inspect"
    runner.crop_name = "黄色向日葵"
    runner.minutes = 1
    runner.wait = lambda *a, **k: None
    runner.record_decision = lambda *a, **k: None
    image = object()
    runner.transition_screenshot = lambda **kwargs: image
    runner.cancel_uproot_confirm = lambda img: False
    runner.review_timer_panel = lambda *a, **k: None
    runner.popup_text = lambda img: "as wer J - 量 Re wo & 2"
    runner.popup_countdown_text = lambda img: ""
    runner.is_reward_popup = lambda img: False
    runner.calibrate_seedbar = lambda *a, **k: None
    runner.vision = SimpleNamespace(
        seedbar_visible=lambda img, **k: False,
        basket_position=lambda img, **k: None,
        countdown_popup_score=lambda img, **k: 0.509,
        bgr=lambda img: img,
        overlay_icon=lambda frame, name: ((0.909, (550, 946, 628, 977))
                                          if name == "harvest_label" else (0.10, None)),
    )
    state, response, basket = runner.read_plot_response(max_frames=1)
    assert state == "mature" and response is image
    # Gate 20K-Hotfix4：气泡里的铲子 (662,957) 只是“已成熟”证据，绝不当作收获篮坐标返回
    assert basket is None
    assert any("可收获" in line and "模板" in line for line in logs), logs
    # 模板置信度 <0.88 时仍不得仅凭模板误判成熟
    runner.vision.overlay_icon = lambda frame, name: ((0.86, (550, 946, 628, 977))
                                                      if name == "harvest_label" else (0.10, None))
    with pytest.raises(farm_mod.PlotResponseUnconfirmed):
        runner.read_plot_response(max_frames=1)


# ================================================================ 7) Gate 20K-Hotfix4：雪景收获篮 + 花园订单
FIXTURES = Path(__file__).resolve().parent / "fixtures"
ASSETS = Path(__file__).resolve().parents[1] / "assets" / "farm"


def _snow_basket_frame(with_basket=True):
    """12:04 真机雪景底部半透明灰底竹篮（真实裁片 480×300 嵌回 852×1920 虚拟帧）。"""
    canvas = np.zeros((1920, 852, 3), np.uint8)
    canvas[:, :] = (240, 225, 244)          # RGB 粉白雪地
    if with_basket:
        patch = np.asarray(Image.open(FIXTURES / "snow_basket_1204.jpg").convert("RGB"))
        assert patch.shape == (300, 480, 3)
        canvas[1560:1860, 180:660] = patch
    return Image.fromarray(canvas)


def _snow_mature_blueprint(layout):
    cells = []
    for index in range(24):
        row, col = divmod(index, 4)
        cells.append(be.BlueprintCell(
            index=index, row=row, col=col, center=layout.point(row, col),
            state="mature" if row < 5 else "locked",
            group_id=1 if row < 5 else 0))
    return be.Blueprint(cells=cells, identity="snow-1204", updated_at=NOW, source="local")


def test_snow_basket_core_fallback_returns_bottom_safe_point(env):
    """雪景白底半透明灰框：整图模板失配(<0.80)，竹篮本体核心兜底命中底部安全区 (429,1727)。"""
    from sfa_web.farm_core import farm as farm_module

    vision = farm_module.FarmVision(ASSETS)
    frame_bgr = cv2.cvtColor(np.asarray(_snow_basket_frame()), cv2.COLOR_RGB2BGR)
    raw_score, _box = vision.overlay_icon(frame_bgr, "basket")
    assert raw_score < .80, f"12:04 真机整图收获篮模板本应失配，实测 {raw_score:.3f}"
    point = vision.basket_position(_snow_basket_frame())
    assert point is not None and point[1] >= 1550, point
    assert abs(point[0] - 429) <= 4 and abs(point[1] - 1727) <= 4, point
    evidence = vision.icon_evidence["basket_theme"]
    assert evidence["accepted"] is True and evidence["score"] >= .82, evidence
    assert evidence["warm_ratio"] >= .55, evidence
    # 干净雪地（无竹篮）绝不误命中
    clean = farm_module.FarmVision(ASSETS)
    assert clean.basket_position(_snow_basket_frame(with_basket=False)) is None


def test_snow_basket_fallback_triggers_20_tap_batch_harvest(env):
    """蓝图引擎拿到真实安全坐标后正常触发 20 次批量收获，不再报未确认底部收获篮。"""
    from sfa_web.farm_core import farm as farm_module

    layout = BoardLayout(515.0, 1050.0, 90.0, 42.0)
    basket_image = _snow_basket_frame(with_basket=True)
    clean_image = _snow_basket_frame(with_basket=False)
    vision = farm_module.FarmVision(ASSETS)
    runner = farm_module.FarmRunner.__new__(farm_module.FarmRunner)
    logs: list[str] = []
    runner.vision = vision
    runner.log = logs.append
    runner.phase = "harvest"
    runner.last_image = basket_image
    state = {"tapped": 0}
    calls: list[tuple] = []

    def click_batch(point, count, on_attempt=None, *, harvest=False, chunk_size=None):
        calls.append((tuple(point), int(count), bool(harvest), chunk_size))
        state["tapped"] += int(count)
        return int(count)

    runner.click_batch = click_batch
    runner.transition_screenshot = lambda *a, **k: (
        basket_image if state["tapped"] < 20 else clean_image)
    engine = be.BlueprintEngine(runner, clock=lambda: NOW)
    blueprint = _snow_mature_blueprint(layout)
    # 只给中部气泡铲子坐标 (662,1040)：安全护栏必须改用底部竹篮本体兜底坐标
    result = engine.harvest_mature(basket_image, blueprint, confirmed=(basket_image, (662, 1040)))
    assert result is not None
    assert state["tapped"] == 20 and engine.harvested == 20, (state, engine.harvested)
    assert calls == [((429, 1727), 20, True, 20)], calls
    assert not any("未确认底部收获篮安全坐标" in line for line in logs), logs
    assert any("全盘收获完成：共触摸 20 次" in line for line in logs), logs
    assert len(blueprint.by_state("empty")) == 20


def test_middle_bubble_only_never_used_as_harvest_point(env):
    """仅有中部「可收获」气泡、无底部竹篮：状态判成熟但不返回中部坐标去点击。"""
    from sfa_web.farm_core import farm as farm_module

    runner = farm_module.FarmRunner.__new__(farm_module.FarmRunner)
    logs: list[str] = []
    runner.log = logs.append
    runner.phase = "inspect"
    runner.crop_name = "彩色向日葵"
    runner.minutes = 1
    runner.wait = lambda *a, **k: None
    runner.record_decision = lambda *a, **k: None
    image = object()
    runner.transition_screenshot = lambda **kwargs: image
    runner.cancel_uproot_confirm = lambda img: False
    runner.review_timer_panel = lambda *a, **k: None
    runner.popup_text = lambda img: "彩色向日葵 成熟期 可收获"
    runner.popup_countdown_text = lambda img: ""
    runner.is_reward_popup = lambda img: False
    runner.calibrate_seedbar = lambda *a, **k: None
    runner.vision = SimpleNamespace(
        seedbar_visible=lambda img, **k: False,
        basket_position=lambda img, **k: None,
        countdown_popup_score=lambda img, **k: 0.509,
        bgr=lambda img: img,
        overlay_icon=lambda frame, name: ((0.94, (550, 1006, 628, 1037))
                                          if name == "harvest_label" else (0.10, None)),
    )
    state, response, basket = runner.read_plot_response(max_frames=1)
    assert state == "mature" and response is image
    assert basket is None, f"绝不把中部气泡铲子坐标当收获篮：{basket}"
    # 即便上游硬塞中部坐标，安全护栏也不会放行
    assert runner.safe_batch_harvest_point(image, (662, 1040)) is None
    assert any("底部收获篮坐标 None" in line for line in logs), logs


def test_snow_garden_orders_home_layout_confirms_garden(monkeypatch):
    """幼苗雪景（整图 go_space 模板 0.785<0.84）：中心裁剪灰度兜底确认自己的花园。"""
    from sfa_web.farm_core import garden_orders as go

    vision = go.OrderVision(ASSETS)
    frame = go.OrderVision.frame(Image.open(FIXTURES / "snow_garden_home_0815.jpg"))
    anchors = vision.home_layout(frame)
    assert anchors is not None
    navigation, friends = anchors
    assert navigation is not None and friends is not None and friends[0] > navigation[2]
    go_evidence = vision.evidence["go_space"]
    fallback = [item for item in go_evidence if item.get("center_cropped")]
    assert fallback and fallback[-1]["accepted"] is True, go_evidence
    assert fallback[-1]["score"] >= .84, fallback[-1]
    # 直连整图匹配确实全部低于阈值（证明确实走了跨主题兜底，而不是放宽原阈值）
    direct = [item for item in go_evidence if not item.get("center_cropped")]
    assert direct and all(item["score"] < .84 for item in direct), direct
    assert all(item["accepted"] is not True for item in direct), direct
    friends_evidence = vision.evidence["friends_button"]
    assert friends_evidence[-1]["accepted"] is True


def test_snow_garden_orders_rejects_non_garden_frame(monkeypatch):
    """无「前往星空」与底部好友按钮的遮挡/非花园页仍准确拒绝。"""
    from sfa_web.farm_core import garden_orders as go

    vision = go.OrderVision(ASSETS)
    frame = go.OrderVision.frame(Image.open(FIXTURES / "snow_garden_home_0815.jpg")).copy()
    bg = frame[40, 40].copy()
    frame[355:1279, 210:1050] = bg
    frame[1990:2844, 756:1260] = bg
    monkeypatch.setattr(vision, "panel", lambda fr: None)  # 跳过 15s 面板全屏扫描
    assert vision.home_layout(frame) is None


# ================================================================ 8) Gate 20K-Hotfix5：作物栏 L1 核心兜底 / L2 裁片复核 / 停止透传
def _icon_rgb(name):
    with Image.open(ASSETS / f"{name}.png") as source:
        return np.asarray(source.convert("RGB"))


def _icon_bgr(name):
    return cv2.cvtColor(_icon_rgb(name), cv2.COLOR_RGB2BGR)


def _icon_fg_mask(icon_rgb):
    """去绿色底板：以四角底色为背景，只保留不透明花冠/叶片前景（模拟雪景主题图标渲染）。"""
    corners = np.concatenate([icon_rgb[:8, :8].reshape(-1, 3), icon_rgb[:8, -8:].reshape(-1, 3),
                              icon_rgb[-8:, :8].reshape(-1, 3), icon_rgb[-8:, -8:].reshape(-1, 3)])
    background = np.median(corners, axis=0)
    distance = np.linalg.norm(icon_rgb.astype(np.float32) - background, axis=2)
    mask = (distance > 38).astype(np.uint8) * 255
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))


def _snow_seedbar_frame(icons, centers):
    """合成雪景半透明作物栏帧：冷白雪底 + 浅灰条 + 亮边框线，图标去底板后贴入。"""
    frame = np.empty((1920, 852, 3), np.uint8)
    frame[:, :] = (240, 228, 238)                       # RGB 雪景底
    frame[1620:1801, 95:756] = (206, 200, 205)          # 半透明灰底作物栏
    frame[1620:1624, 100:751] = (250, 250, 250)         # 上亮边线（供 _locate_seedbar）
    frame[1797:1801, 100:751] = (250, 250, 250)         # 下亮边线
    out = frame.copy()
    for icon, (cx, cy) in zip(icons, centers, strict=True):
        mask = _icon_fg_mask(icon).astype(np.float32) / 255.0
        height, width = icon.shape[:2]
        x0, y0 = cx - width // 2, cy - height // 2
        for channel in range(3):
            out[y0:y0 + height, x0:x0 + width, channel] = (
                icon[..., channel] * mask
                + out[y0:y0 + height, x0:x0 + width, channel] * (1 - mask)).astype(np.uint8)
    return Image.fromarray(out)


def test_snow_seedbar_l1_core_match_first_frame_not_swipe(env):
    """雪景作物栏：整图模板失配（<0.95），核心花朵本体首帧直中黄色向日葵，不盲滑。"""
    yellow, rainbow, pink, white = (_icon_rgb(n) for n in
                                    ("yellow", "rainbow", "pink_chuxin", "white_chuxin"))
    centers = [(158, 1664), (318, 1664), (478, 1664), (638, 1664)]
    frame = _snow_seedbar_frame([yellow, rainbow, pink, white], centers)
    vision = farm_mod.FarmVision(ASSETS)
    bgr_frame = vision.bgr(frame)
    bar = vision._locate_seedbar(bgr_frame)[1]
    assert bar is not None
    full_roi = bgr_frame[bar[1]:bar[3], bar[0]:bar[2]]
    full_score = float(cv2.matchTemplate(full_roi, _icon_bgr("yellow"), cv2.TM_CCOEFF_NORMED).max())
    assert full_score < .95, f"合成雪景整图模板应失配：{full_score:.3f}"

    point = vision.seed_position(frame, _icon_bgr("yellow"))
    assert point is not None, vision.seed_match_evidence
    assert abs(point[0] - 158) <= 2 and abs(point[1] - 1664) <= 2, point
    evidence = vision.seed_match_evidence
    assert vision.seed_match_core is True and evidence.get("core_match") is True, evidence
    assert evidence["score"] >= .88 and evidence["color_agreement"] >= .82, evidence
    assert evidence["hue_median"] <= 10, evidence


def test_snow_seedbar_l1_core_rejects_distractors_and_duplicates(env):
    """相似干扰花朵（彩色向日葵）与同分重复图标：颜色一致/margin 拦截，绝不误选。"""
    rainbow, pink, white = (_icon_rgb(n) for n in ("rainbow", "pink_chuxin", "white_chuxin"))
    centers = [(158, 1664), (318, 1664), (478, 1664), (638, 1664)]
    # 1) 只有彩色向日葵/粉花/白花（无黄色向日葵）：结构相似也不得误命中
    frame = _snow_seedbar_frame([rainbow, pink, white, pink], centers)
    vision = farm_mod.FarmVision(ASSETS)
    assert vision.seed_position(frame, _icon_bgr("yellow")) is None, vision.seed_match_evidence
    # 2) 两个完全相同的黄色向日葵（并列最高分，无唯一性 margin）→ 拒绝而不乱选
    yellow = _icon_rgb("yellow")
    dup = _snow_seedbar_frame([yellow, yellow, pink, white], centers)
    vision2 = farm_mod.FarmVision(ASSETS)
    assert vision2.seed_position(dup, _icon_bgr("yellow")) is None, vision2.seed_match_evidence


def _l2_patch_frame(icon_bgr, point):
    frame = np.full((1920, 852, 3), (240, 230, 242), np.uint8)
    height, width = icon_bgr.shape[:2]
    x0, y0 = point[0] - width // 2, point[1] - height // 2
    frame[y0:y0 + height, x0:x0 + width] = icon_bgr
    return frame


def test_l2_semantic_recheck_uses_patch_cache_without_vlm_cooldown(env, monkeypatch):
    """L2 VLM 定位后 5 秒内冷却期：未翻页分段复核命中局部裁片缓存，不再撞冷却失败。"""
    point = (238, 1664)
    yellow = _icon_bgr("yellow")
    hsv = cv2.cvtColor(yellow, cv2.COLOR_BGR2HSV).astype(np.int16)
    hsv[..., 1] = np.clip(hsv[..., 1] * .82, 0, 255)      # 选中态高亮：偏亮、饱和度略降
    hsv[..., 2] = np.clip(hsv[..., 2] * 1.06, 0, 255)
    selected = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    frames = {
        "first": _l2_patch_frame(yellow, point),
        "selected": _l2_patch_frame(selected, point),
        "scrolled": _l2_patch_frame(_icon_bgr("rainbow"), point),
    }
    visibility = {"first": True, "selected": True, "scrolled": True}
    images = {idx: object() for idx in frames}
    by_id = {id(images[idx]): frames[idx] for idx in frames}
    vis_by_id = {id(images[idx]): visibility[idx] for idx in frames}

    runner = farm_mod.FarmRunner.__new__(farm_mod.FarmRunner)
    logs: list[str] = []
    runner.log = logs.append
    runner.crop_name = "黄色向日葵"
    runner.seed_template = None
    runner.seed_template_path = ""
    runner.device_seed = (None, None, None)
    runner._l2_attempts = 0
    runner._l2_seed_candidate = None
    runner._l2_seed_anchor = None
    runner._l2_recheck_logged = False
    runner.vision = SimpleNamespace(
        bgr=lambda image: by_id[id(image)],
        seedbar_visible=lambda image: vis_by_id[id(image)],
    )
    calls: list[str] = []

    def fake_locate(runner_, image, crop_name, log=None):
        calls.append(crop_name)
        if len(calls) == 1:
            return {"crop": crop_name, "point": point,
                    "box": (point[0] - 40, point[1] - 45, point[0] + 40, point[1] + 45),
                    "source": "vlm", "text": "", "similarity": 0.0}
        return None  # 模拟冷却期 VLM 无法再定位

    monkeypatch.setattr(sample_autolearn, "locate_seed", fake_locate)
    assert runner.semantic_seed_position(images["first"]) == point
    assert calls == ["黄色向日葵"] and runner._l2_seed_anchor is not None
    # 4 格播种后（冷却 113 秒内）未翻页复核：命中局部裁片缓存，不再调 locate_seed
    assert runner.confirm_seed(images["selected"]) == point
    assert calls == ["黄色向日葵"], f"冷却期不得重复触发 locate_seed：{calls}"
    assert any("局部裁片缓存" in line and "未翻页" in line for line in logs), logs
    # 相邻同形不同色图标（彩色向日葵）出现：颜色一致拦截 → 回落 locate_seed（冷却失败）→ 拒播
    assert runner.confirm_seed(images["scrolled"]) is None
    assert len(calls) == 2
    assert any("语义复核未在新截图再次定位到目标作物" in line for line in logs), logs
    # 作物栏关闭 → 清理缓存，之后不再命中
    vis_by_id[id(images["selected"])] = False
    assert runner.confirm_seed(images["selected"]) is None
    assert runner._l2_seed_anchor is None
    assert len(calls) == 2


def test_blueprint_engine_propagates_stop_signals_and_skips_refill(env, monkeypatch):
    """蓝图引擎定位作物遇到 FarmStopped / InterruptedError 必须立刻上抛，绝不吞掉再跑顺势补种。"""
    layout = BoardLayout(515.0, 1050.0, 90.0, 42.0)
    logs: list[str] = []
    stopped = farm_mod.FarmStopped("已暂停。")
    interrupted = InterruptedError("任务已停止")

    class _StopRunner:
        def __init__(self, exc):
            self.exc = exc
            self.phase = "inspect"
            self.log = logs.append
            self.vision = SimpleNamespace(bgr=lambda image: np.zeros((1920, 852, 3), np.uint8),
                                          seedbar_visible=lambda image: True,
                                          overlay_scores=lambda image: (None, 1.0))

        def confirm_seed(self, image):
            raise self.exc

        def crop_position(self, image):
            raise self.exc

    for exc in (stopped, interrupted):
        engine = be.BlueprintEngine(_StopRunner(exc), clock=lambda: NOW)
        image = Image.new("RGB", (852, 1920), (20, 30, 40))
        with pytest.raises(type(exc)):
            engine._seed_position(image)
        with pytest.raises(type(exc)):
            engine._seedbar_still_open(image)
        assert not any("定位目标作物失败" in line for line in logs), logs

    class _BatchStopRunner:
        phase = "sow"
        log = staticmethod(logs.append)

        def click_batch(self, *args, **kwargs):
            raise stopped

    engine = be.BlueprintEngine(_BatchStopRunner(), clock=lambda: NOW)
    with pytest.raises(farm_mod.FarmStopped):
        engine._sow_until_panel_closes((158, 1664), 20, 20, burst_taps=0, capacity=20)

    # 暂停发生在 sow_empty 定位阶段：run_cycle 立即中断，不再空跑顺势补种 1/2、2/2 轮
    cells = []
    for index in range(24):
        row, col = divmod(index, 4)
        cells.append(be.BlueprintCell(index=index, row=row, col=col, center=layout.point(row, col),
                                      state="empty" if row < 5 else "locked",
                                      group_id=1 if row < 5 else 0))
    blueprint = be.Blueprint(cells=cells, identity="stop-test", updated_at=NOW, source="local")
    logs.clear()
    engine = be.BlueprintEngine(_StopRunner(stopped), clock=lambda: NOW)
    monkeypatch.setattr(be, "perceive_blueprint", lambda *a, **k: (blueprint, "local", 1.0))

    def _probe(image, blueprint_, *args, **kwargs):
        engine._seedbar_retained = True
        return image

    engine._probe_largest_crown_for_harvest = _probe

    def _sow_stopped(image, blueprint_, **kwargs):
        raise farm_mod.FarmStopped("已暂停。")

    engine.sow_empty = _sow_stopped
    with pytest.raises(farm_mod.FarmStopped):
        engine.run_cycle(Image.new("RGB", (852, 1920), (20, 30, 40)))
    assert not any("顺势补种" in line for line in logs), logs
