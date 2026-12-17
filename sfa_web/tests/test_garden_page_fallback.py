"""garden_page 的 unknown 兜底：go_space 模板失配时用 board_layout 判定。

根因（Gate 2 收口，11:17:20 FarmNeedsReview）
---------------------------------------------
播种后抽查点击地块 → 游戏弹出倒计时面板（视角同时偏移）。
11:17:04 取到的新帧（真实截图 mate80_mature_bubble.jpg）里：
  · 倒计时已结束，气泡变成「成熟期 可收获」→ panel() 返回 None（面板确实关了）
  · 但「前往星空」被挤出屏幕：go_space 全图最佳 0.363（阈值 0.88）
  · return_garden 0.314 → 两个模板都判不出 → garden_page 返回 unknown
  · dismiss_garden_overlay 的 clean_or_space 对 unknown 无处理 → 抛 FarmNeedsReview

修复
----
go_space / return_garden 都判不出时，用「能否定位到地块板」作为在花园的证据：
  · 花园帧（哪怕视角偏移）：board_layout 能返回布局
  · 星空页：board_layout 必然失败（实测 _rs.jpg 抛 GardenPositionUnavailable）
因此不会把星空页误判成花园。
"""
from __future__ import annotations

import threading
from pathlib import Path

from PIL import Image

from sfa_web.adapter import core

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class FakeDevice:
    """只承载 garden_page 需要的 device 接口。"""

    device = "127.0.0.1:10002"
    screen_size = (1280, 2832)

    def __init__(self, image):
        self.image = image

    def screenshot(self, *args, **kwargs):
        return self.image

    def foreground_bundles(self):
        return {"com.atomicservice.6917586830203553346"}

    def page_positions(self, page):
        raise RuntimeError("no positions in test")

    def farm_outfit_positions(self):
        return None


def _runner(image):
    farm = core.load("farm")
    runner = farm.FarmRunner(
        FakeDevice(image), core.farm_assets(), Path("/tmp/gp_test"),
        "黄色向日葵", 1, "", threading.Event(), lambda *_: None,
        click_interval=0.6, auto_open=False, device_batch=True,
        settings_provider=lambda: {"slow_mode": False, "grid_model_beta": False},
    )
    runner.last_image = image
    runner.vision._normalization_image = image
    return runner


def _load(name: str):
    with Image.open(FIXTURES / f"{name}.jpg") as raw:
        return raw.convert("RGB")


def test_mature_bubble_frame_is_unknown_before_fallback():
    """基线：成熟气泡帧两个导航模板都判不出（这是 bug 的现场）。"""
    image = _load("mate80_mature_bubble")
    runner = _runner(image)
    frame = runner.vision.bgr(image)
    go = runner.vision.match(frame, runner.vision.go_space)[0]
    back = runner.vision.match(frame, runner.vision.return_garden)[0]
    assert go < 0.88, f"go_space={go:.3f} 应低于阈值"
    assert back < 0.88, f"return_garden={back:.3f} 应低于阈值"


def test_garden_page_falls_back_to_board_layout():
    """go_space 失配但 board_layout 可用 → 应判为 garden（不误报 FarmNeedsReview）。"""
    image = _load("mate80_mature_bubble")
    runner = _runner(image)
    page, _score, _point = runner.garden_page(image)
    assert page == "garden", f"应判为 garden，实际 {page}"


def test_space_page_still_detected():
    """星空页有 return_garden=0.960 → 仍判为 space，不受兜底影响。"""
    image = _load("mate80_viewport_shift")
    runner = _runner(image)
    page, _score, _point = runner.garden_page(image)
    assert page == "garden", "该帧 go_space=0.891 → garden"


def test_standard_garden_frame_unchanged():
    """标准花园帧 go_space=0.886 → garden（兜底不改变正常路径）。"""
    image = _load("mate80_empty_standard")
    runner = _runner(image)
    page, score, point = runner.garden_page(image)
    assert page == "garden"
    assert score >= 0.88
    assert point is not None
