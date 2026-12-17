"""Mate 80 真实截图离线基线（v0.2.55 原生引擎的真实跑分）。

为什么单独做这个文件：
  真机一轮 6 分钟、5G 隧道每张截图 5 秒。这些分数是「引擎在真实画面上的
  实际表现」，改任何判据前先跑这里，确认变化符合预期再上真机。

铁律：本文件只记录基线，不修改上游阈值来凑绿。
  若某张图的分数低于阈值（例如面板遮挡导致 go_space=0.374），
  那是真实缺陷的证据，测试照样通过——它只断言「分数没变差」。

耗时控制：只用固定尺度的 raw match + 面板分数（各约 0.3 秒），
不走 navigation 的多尺度兜底（那一步单张要 5 秒以上）。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from PIL import Image

from sfa_web.adapter import core

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# 基线：v0.2.55 原生引擎在 4 张真实截图上的实测分数（2026-12-17 记录）
# 允许 ±0.02 抖动（JPEG 解码差异），超出说明判据被改动了，需要复核。
BASELINE = {
    "mate80_empty_standard": {
        "go_space": 0.886, "basket": 0.298, "seedbar": 0.093,
    },
    "mate80_mature_16": {
        "go_space": 0.886, "basket": 0.298, "seedbar": 0.093,
    },
    "mate80_seedbar_panel": {
        "go_space": 0.374, "basket": 0.541, "seedbar": 0.226,
    },
    "mate80_viewport_shift": {
        "go_space": 0.891, "basket": 0.375, "seedbar": 0.168,
    },
}

TOLERANCE = 0.02


@pytest.fixture(scope="module")
def vision():
    farm = core.load("farm")
    return farm.FarmVision(core.farm_assets())


def _load(name: str):
    path = FIXTURES / f"{name}.jpg"
    with Image.open(path) as raw:
        return raw.convert("RGB")


def test_fixture_files_exist():
    """4 张 Mate 80 真实截图必须都在（缺了基线就失去意义）。"""
    for name in BASELINE:
        assert (FIXTURES / f"{name}.jpg").is_file(), f"缺少 fixture: {name}.jpg"


@pytest.mark.parametrize("name", sorted(BASELINE))
def test_go_space_score_matches_baseline(vision, name):
    """go_space 原始匹配分与基线一致（阈值 0.88）。"""
    image = _load(name)
    frame = vision.bgr(image)
    score, _loc = vision.match(frame, vision.go_space)
    expected = BASELINE[name]["go_space"]
    assert abs(score - expected) <= TOLERANCE, (
        f"{name}: go_space={score:.3f}，基线 {expected:.3f}（±{TOLERANCE}）")


@pytest.mark.parametrize("name", sorted(BASELINE))
def test_overlay_scores_match_baseline(vision, name):
    """收获篮 / 作物栏面板分数与基线一致。"""
    image = _load(name)
    basket, seedbar = vision.overlay_scores(image)
    expected = BASELINE[name]
    assert abs(basket - expected["basket"]) <= TOLERANCE, (
        f"{name}: basket={basket:.3f}，基线 {expected['basket']:.3f}")
    assert abs(seedbar - expected["seedbar"]) <= TOLERANCE, (
        f"{name}: seedbar={seedbar:.3f}，基线 {expected['seedbar']:.3f}")


def test_fixture_total_runtime_under_2s(vision):
    """整组基线跑分必须 < 2 秒（离线回归要快到能每次改动都跑）。"""
    started = time.perf_counter()
    for name in BASELINE:
        image = _load(name)
        frame = vision.bgr(image)
        vision.match(frame, vision.go_space)
        vision.overlay_scores(image)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"离线基线耗时 {elapsed:.2f}s，超过 2 秒上限"
