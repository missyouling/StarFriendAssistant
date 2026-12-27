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
