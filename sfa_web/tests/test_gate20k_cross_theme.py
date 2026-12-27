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

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import farm_board
from sfa_web.farm_core.farm_board import BoardLayout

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
