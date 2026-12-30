"""Gate 19A-Hotfix：crop_position 提前误判滑到底（紫色听海铃失配回归）+ VLM 图标框解析 + L2 诊断日志。

覆盖：
  1. `seedbar_static` 只比作物栏「图标滚动带」，且按截图相对 VIRTUAL 的比例换算像素，
     设备原生分辨率（如 1260×2720）下不再因为裁到静态花园背景而误判静止；
  2. 正常滚动（上下静态边框 + 图标带变化）能一直扫到第 4 页命中 `紫色听海铃`；
  3. 真正滑到尽头（图标带连续 2 次无变化）才结束本方向，且 L2 只在 L1 双方向全部结束后统一执行一次；
  4. `propose_box` 兼容 [0..1] / [0..1000] / 像素坐标系，合理图标框不再被误判尺寸异常；
  5. L2 OCR 候选词、VLM 冷却/未配置/异常框都输出可读诊断日志，且校准（找作物栏）与 L2 冷却互不阻塞。
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageChops, ImageDraw, ImageStat
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import seedbar_calibration
from sfa_web.services import sample_autolearn

CROP = "紫色听海铃"
TRAY = (120, 1622, 760, 1796)
BAR = (120, 1617, 760, 1747)


# ---------------------------------------------------------------- 测试夹具
def _tsv(*lines) -> str:
    out = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for index, (word, left, top, width, height, conf) in enumerate(lines, start=1):
        out.append(f"5\t1\t1\t1\t{index}\t1\t{left}\t{top}\t{width}\t{height}\t{conf}\t{word}")
    return "\n".join(out) + "\n"


def _ocr_tsv_for_crop(name=CROP, left=420, top=40, width=140, height=26):
    return _tsv((name, left, top, width, height, 88.0))


def _icon_band_frame(size, page: int, *, background=(40, 70, 45)) -> Image.Image:
    """模拟真实截图：大片静态背景 + 只在「图标滚动带」里随页码变化的图标纹理。"""
    width, height = size
    frame = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(frame)
    # 顶部/底部固定 UI 装饰（静止）
    draw.rectangle([0, 0, width - 1, max(1, int(height * .08))], fill=(200, 180, 90))
    draw.rectangle([0, int(height * .93), width - 1, height - 1], fill=(30, 30, 40))
    band = farm_mod._scaled_band(size)
    assert band is not None
    left, top, right, bottom = band
    # 每一页用不同的彩色竖条（icon 图案随滚动整段替换）
    for offset in range(0, right - left):
        shade = (page * 53 + offset * 17) % 210 + 30
        draw.line([(left + offset, top), (left + offset, bottom)],
                  fill=((shade * 3) % 255, (shade * 7) % 255, 255 - shade))
    return frame


def _farm_runner(frames, *, logs, selected=None):
    """最小 FarmRunner 替身：只提供 crop_position 需要的属性与回调。"""
    runner = farm_mod.FarmRunner.__new__(farm_mod.FarmRunner)
    runner.crop_name = CROP
    runner.logs = logs
    runner.log = logs.append
    runner.settings_provider = None
    runner.seedbar_scroll_speed = 600
    runner._l2_attempts = 0
    runner._l2_seed_candidate = None
    runner.seedbar_before_slide = None
    runner.phase = "select_seed"
    runner.vision = SimpleNamespace(seedbar_visible=lambda image: True)
    swipes: list[tuple] = []
    queue = list(frames)

    def fake_swipe(start, end, speed, reference=None):
        swipes.append((start, end, speed))

    def fake_shot(*, focus=None):
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    runner.swipe = fake_swipe
    runner.wait = lambda seconds: None
    runner.transition_screenshot = fake_shot
    runner.selected_seed = selected or (lambda image: None)
    return runner, swipes


# ================================================================ 1) seedbar_static 只在图标带内判断
def test_seedbar_static_ignores_static_background_at_device_resolution():
    """设备原生分辨率（1260×2720）下：只有图标带变化也必须判「未静止」——
    旧实现用 VIRTUAL 坐标直接裁原图会裁到静态花园背景，永远判静止（滑 2 次就提前退出）。"""
    size = (1260, 2720)
    first = _icon_band_frame(size, 0)
    second = _icon_band_frame(size, 1)

    mad = farm_mod.seedbar_diff(first, second)
    assert mad is not None and mad > 20, f"图标带内变化应产生明显灰度差：{mad}"
    assert farm_mod.seedbar_static(first, second) is False

    # 反证旧实现：直接用 VIRTUAL 坐标裁原图，两次截图完全一致（误判静止）
    box = farm_mod.SEEDBAR_AREA
    before = first.crop(box).convert("L")
    after = second.crop(box).convert("L")
    legacy_mad = ImageStat.Stat(ImageChops.difference(before, after)).mean[0]
    assert legacy_mad <= farm_mod.SEEDBAR_STATIC_DIFF, "旧实现在原生分辨率下确实会误判静止"

    # 图标带完全没变（页面未滚动）→ 才判静止
    assert farm_mod.seedbar_static(first, first.copy()) is True


def test_seedbar_static_detects_still_page_at_virtual_resolution():
    size = (852, 1920)
    first = _icon_band_frame(size, 0)
    second = _icon_band_frame(size, 1)
    assert farm_mod.seedbar_static(first, second) is False
    assert farm_mod.seedbar_static(first, first.copy()) is True
    assert farm_mod.seedbar_diff(None, first) is None
    assert farm_mod.seedbar_static(None, first) is False


def test_crop_position_scrolls_to_later_page_and_finds_purple_bell(monkeypatch):
    """上下边框静止、图标带随滚动变化时，必须能扫到第 4 页的『紫色听海铃』并命中。"""
    size = (1260, 2720)
    pages = [_icon_band_frame(size, index) for index in range(8)]
    target = pages[4]

    def selected(image):
        return (400, 1700) if image is target else None

    logs: list[str] = []
    # 队列从第 2 页开始：每次滑动后截到的是下一页画面
    runner, swipes = _farm_runner(pages[1:], logs=logs, selected=selected)
    point, image = farm_mod.FarmRunner.crop_position(runner, pages[0])

    assert point == (400, 1700)
    assert image is target
    assert len(swipes) == 4, f"应滑 4 步后命中第 5 页：{len(swipes)}"
    assert not any("已滑到底部" in line for line in logs), logs


# ================================================================ 2) 真正到底才结束 + L2 只跑一次
def test_l2_runs_once_only_after_full_bidirectional_scan(monkeypatch):
    static = _icon_band_frame((852, 1920), 0)
    frames = [static.copy() for _ in range(40)]
    logs: list[str] = []
    calls: list[dict] = []

    def fake_locate(runner, image, crop_name, log=None):
        calls.append({"crop": crop_name, "swipes_before": len(swipes)})
        return None

    monkeypatch.setattr(sample_autolearn, "locate_seed", fake_locate)
    runner, swipes = _farm_runner(frames, logs=logs)
    with pytest.raises(farm_mod.SeedBarUnavailable):
        farm_mod.FarmRunner.crop_position(runner, frames[0])

    # 图标带始终不变：每个方向连续 2 次静止即结束（2 + 2 步），不再盲滑 24 轮
    assert len(swipes) == 4, f"静止时每个方向只应滑 2 步：{len(swipes)}"
    # L2 只在 L1 双方向全部扫完后统一调用一次，且从未在打开作物栏的首帧触发
    assert len(calls) == 1, f"L2 只能调用一次：{calls}"
    assert calls[0]["swipes_before"] == len(swipes) and calls[0]["swipes_before"] > 0
    assert calls[0]["crop"] == CROP
    assert sum("作物栏已滑到底部（图标带连续 2 次滑动无变化" in line for line in logs) == 2
    assert sum("统一进入 L2 语义兜底" in line for line in logs) == 1


def test_l2_candidate_is_used_after_full_scan(monkeypatch):
    static = _icon_band_frame((852, 1920), 0)
    frames = [static.copy() for _ in range(12)]
    target = {"crop": CROP, "point": (420, 1700), "box": (380, 1655, 460, 1745),
              "source": "ocr", "text": CROP, "similarity": 1.0}
    seen: list[int] = []

    def fake_locate(runner, image, crop_name, log=None):
        seen.append(len(swipes))
        return dict(target)

    logs: list[str] = []
    monkeypatch.setattr(sample_autolearn, "locate_seed", fake_locate)
    runner, swipes = _farm_runner(frames, logs=logs)
    point, image = farm_mod.FarmRunner.crop_position(runner, frames[0])
    assert point == target["point"]
    assert seen == [len(swipes)]
    assert runner._l2_seed_candidate is not None
    assert any("语义兜底定位作物栏" in line for line in logs)


# ================================================================ 3) propose_box 坐标系兼容
def _stub_cloud(monkeypatch, content: str):
    seen: list[dict] = []

    def fake_completion(base_url, api_key, model, data_url, prompt, subject, timeout):
        seen.append({"model": model, "prompt": prompt})
        return content

    monkeypatch.setattr(seedbar_calibration, "_cloud_completion", fake_completion)
    return seen


def test_propose_box_accepts_unit_and_thousand_normalized_boxes(monkeypatch):
    image = Image.new("RGB", (520, 130), (100, 100, 100))
    _stub_cloud(monkeypatch, json.dumps({"box": [0.1, 0.2, 0.5, 0.6]}))
    box_unit = seedbar_calibration.propose_box(
        image, "seed_icon", "find icon",
        base_url="https://vlm.example/v1", api_key="k", model="glm-4v-flash", timeout=5)
    assert box_unit == (52, 26, 260, 78)

    _stub_cloud(monkeypatch, json.dumps({"box": [100, 200, 500, 600]}))
    box_thousand = seedbar_calibration.propose_box(
        image, "seed_icon", "find icon",
        base_url="https://vlm.example/v1", api_key="k", model="glm-4v-flash", timeout=5)
    assert box_thousand == box_unit


def test_propose_box_accepts_pixel_boxes_and_disambiguates_small_views(monkeypatch):
    image = Image.new("RGB", (520, 130), (100, 100, 100))
    # 小图上像素坐标 [60,20,140,80] 与 0..1000 数值域重叠：面积占比消歧后应选像素坐标
    _stub_cloud(monkeypatch, json.dumps({"box": [60, 20, 140, 80]}))
    box = seedbar_calibration.propose_box(
        image, "seed_icon", "find icon",
        base_url="https://vlm.example/v1", api_key="k", model="glm-4v-flash", timeout=5,
        area_range=(0.02, 0.25))
    assert box == (60, 20, 140, 80)

    # 大图上峰值超过 1000 → 直接按像素坐标处理
    big = Image.new("RGB", (1000, 1300), (100, 100, 100))
    _stub_cloud(monkeypatch, json.dumps({"box": [120, 700, 900, 1200]}))
    box_big = seedbar_calibration.propose_box(
        big, "seed_icon", "find icon",
        base_url="https://vlm.example/v1", api_key="k", model="glm-4v-flash", timeout=5)
    assert box_big == (120, 700, 900, 1200)

    # 反向/零面积框 → None，并输出可读日志
    _stub_cloud(monkeypatch, json.dumps({"box": [500, 300, 100, 50]}))
    logs: list[str] = []
    assert seedbar_calibration.propose_box(
        image, "seed_icon", "find icon",
        base_url="https://vlm.example/v1", api_key="k", model="glm-4v-flash", timeout=5,
        log=logs.append) is None
    assert any("无法换算为有效像素框" in line for line in logs), logs


# ================================================================ 4) L2 OCR / VLM 诊断日志与冷却隔离
def _fake_vision(frame):
    vision = SimpleNamespace(seedbar_positions=object(),
                             bgr=lambda image: frame,
                             saved_seedbar=lambda fr, **kw: TRAY,
                             tray_icon_area=staticmethod(lambda tray: BAR))
    return vision


def _l2_runner(frame, *, endpoint=None, recognize=None):
    device = SimpleNamespace(verified_fingerprint="f" * 64,
                             recognize=recognize or (lambda *a, **k: ""))
    runner = SimpleNamespace(vision=_fake_vision(frame), crop_name=CROP, device=device,
                             logs=[], _l2_vlm_at=0.0, _tray_vlm_at=0.0,
                             live_setting=lambda key, default=False: True,
                             _cloud_model_endpoint=lambda: endpoint)
    runner.log = runner.logs.append
    return runner


def _frame_image():
    """L2 走的是 FarmVision.bgr 归一化后的 numpy 帧。"""
    return np.full((1920, 852, 3), 60, dtype=np.uint8)


def test_ocr_logs_candidates_and_uses_inverted_variant_as_second_pass():
    image = _frame_image()
    calls = {"n": 0}

    def recognize(region, name, language="eng", psm="6", whitelist=None, *, tsv=False):
        calls["n"] += 1
        if calls["n"] == 1:
            return _tsv(("听海铃紫", 420, 40, 140, 26, 55.0), ("其它花", 60, 40, 90, 24, 70.0))
        return _ocr_tsv_for_crop()

    runner = _l2_runner(image, recognize=recognize)
    candidate = sample_autolearn.locate_seed(runner, image, CROP, log=runner.log)
    assert candidate is not None, runner.logs
    assert candidate["source"] == "ocr"
    assert candidate["ocr_variant"] == sample_autolearn.OCR_VARIANTS[1]
    assert calls["n"] == 2, "第一遍未命中时必须跑反色增强变体"
    assert any("作物栏 OCR 候选词" in line for line in runner.logs), runner.logs


def test_l2_logs_ocr_miss_and_vlm_forced_off():
    image = _frame_image()
    runner = _l2_runner(image, recognize=lambda *a, **k: _tsv(("其它花", 60, 40, 90, 24, 70.0)))
    candidate = sample_autolearn.locate_seed(runner, image, CROP, log=runner.log)
    assert candidate is None
    assert any("作物栏 OCR 候选词" in line for line in runner.logs), runner.logs
    assert any("L2 语义兜底：OCR 未找到" in line for line in runner.logs), runner.logs
    # Gate 23A-fix：即使 live_setting 返回 cloud_vlm_assist=True 也强制不调用云端 VLM
    assert any("默认不依赖云端 VLM" in line for line in runner.logs), runner.logs


def test_vlm_forced_off_ignores_cooldown_and_calibration(monkeypatch):
    image = _frame_image()
    endpoint = {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m", "timeout": 5}
    called = []

    def fake_propose(image, subject, prompt, **kwargs):
        called.append(subject)
        return (10, 10, 60, 70)

    monkeypatch.setattr(seedbar_calibration, "propose_box", fake_propose)
    sample_autolearn.reset_vlm_budget()

    runner = _l2_runner(image, endpoint=endpoint,
                        recognize=lambda *a, **k: _tsv(("其它花", 60, 40, 90, 24, 70.0)))
    runner._l2_vlm_at = time.monotonic() - 5
    assert sample_autolearn.locate_by_vlm(runner, image, CROP, log=runner.log) is None
    assert any("默认不依赖云端 VLM" in line for line in runner.logs), runner.logs
    assert runner._l2_vlm_at > 0.0 and called == []

    fresh = _l2_runner(image, endpoint=endpoint,
                       recognize=lambda *a, **k: _tsv(("其它花", 60, 40, 90, 24, 70.0)))
    fresh._tray_vlm_at = time.monotonic()
    assert sample_autolearn.locate_by_vlm(fresh, image, CROP, log=fresh.log) is None
    assert any("默认不依赖云端 VLM" in line for line in fresh.logs), fresh.logs
    assert sample_autolearn.vlm_quota_state()["used"] == 0 and called == []


def test_vlm_forced_off_never_calls_propose_box_or_locks_attempts(monkeypatch):
    image = _frame_image()
    endpoint = {"base_url": "https://vlm.example/v1", "api_key": "k", "model": "m", "timeout": 5}
    sample_autolearn.reset_vlm_budget()
    called = []

    def fake_propose(image, subject, prompt, **kwargs):
        called.append(subject)
        return (10, 10, 60, 70)

    monkeypatch.setattr(seedbar_calibration, "propose_box", fake_propose)
    runner = _l2_runner(image, endpoint=endpoint)
    assert sample_autolearn.locate_by_vlm(runner, image, CROP, log=runner.log) is None
    assert any("默认不依赖云端 VLM" in line for line in runner.logs), runner.logs
    assert runner._l2_vlm_at == 0.0 and called == []
    assert sample_autolearn.locate_by_vlm(runner, image, CROP, log=runner.log) is None
    assert runner._l2_vlm_at == 0.0 and called == []
