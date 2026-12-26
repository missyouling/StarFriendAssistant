"""Gate 20F：手动提前收光后「半盘漏种（只种 12/20）」三连锁 Bug 回归。

真机现场（17:19）：
  1. 20 格实际全空但本地视觉误判 growing=8 / empty=12；最大花冠探针命中 state=empty
     （作物栏打开）却被当「未确认回执」忽略并关面板；
  2. 播种 12 次后单帧误判作物栏收起提前停手（还有 8 格空地），Stage 4 代表格续读命中
     state=empty 又保留 growing → 固化成「未成熟 20」直接休眠 30 分钟；
  3. 作物栏遮挡底部地块时关闭残留面板走 grid_guard → GardenViewportUnsafe，面板关不掉。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest
from sfa_web.farm_core import blueprint_engine as be
from sfa_web.farm_core import farm as farm_mod
from sfa_web.services import sample_registry

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gate20e_all_mature_fast_cycle import (  # noqa: E402
    GRID_20,
    NOW,
    FakeRunner,
    FakeVision,
    _frame,
)


@pytest.fixture()
def blueprint_policy(env):
    sample_registry.update_policy({"farm_engine_mode": "blueprint",
                                   "hetero_convergence_minutes": 15})
    yield


# ================================================================ 1) 视觉误判 growing=8 / empty=12
def test_probe_empty_receipt_marks_group_empty_and_sows_all_20(
        env, blueprint_policy, tmp_path):
    """20 格实际全空但视觉误判 growing=8 / empty=12：探针命中作物栏后修正空地并种满 20。"""
    visual_growing = GRID_20[:8]
    visual_empty = GRID_20[8:20]
    frame = _frame({**{c: "growing" for c in visual_growing},
                    **{c: "empty" for c in visual_empty}})
    runner = FakeRunner(tmp_path, frame,
                        responses=[("empty", None, None)],   # 探针点开作物栏
                        sow_close_after=20)
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    assert harvested == 0
    assert planted == 20, f"命中作物栏后必须种满 20 格（不得停在 12 格）：{runner.logs}"
    assert len(blueprint.by_state("empty")) == 0
    assert len(blueprint.by_state("growing")) == 20
    assert all(abs(c.maturity_at - (NOW + 600)) < 1 for c in blueprint.by_state("growing"))
    assert any("最大花冠探针命中作物栏" in line and "修正为空地" in line
               for line in runner.logs), runner.logs
    assert any("全盘播种完成：共触摸 20 次" in line for line in runner.logs), runner.logs
    # 探针没有把已打开的作物栏关掉（_close_panel 未被调用）
    assert runner.cleaned == 0, f"命中作物栏后不得关面板再重开：{runner.logs}"


# ================================================================ 2) Stage 4 代表格续读命中 empty
def test_stage4_empty_receipt_converts_group_and_refills_immediately(
        env, blueprint_policy, tmp_path):
    """Stage 4 代表格续读命中 state=empty → 改写该群为空地并顺势补种，绝不固化后休眠。"""
    frame = _frame({cell: "growing" for cell in GRID_20})
    runner = FakeRunner(tmp_path, frame,
                        responses=[
                            ("unknown", None, None),   # 最大花冠探针第 1 候选未确认回执
                            ("unknown", None, None),   # 最大花冠探针第 2 候选未确认回执
                            ("empty", None, None),     # Stage 4 代表格续读命中作物栏
                        ],
                        sow_close_after=20)
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    harvested, planted = engine.run_cycle(runner.last_image)
    blueprint = engine.blueprint

    assert harvested == 0
    assert planted == 20, f"Stage 4 命中作物栏后必须立即补种 20 格：{runner.logs}"
    assert len(blueprint.by_state("empty")) == 0
    assert len(blueprint.by_state("growing")) == 20
    assert all(abs(c.maturity_at - (NOW + 600)) < 1 for c in blueprint.by_state("growing"))
    assert any("代表格续读命中作物栏" in line and "立即顺势补种" in line
               for line in runner.logs), runner.logs
    assert any("顺势补种第 1/2 轮" in line for line in runner.logs), runner.logs
    assert any("全盘播种完成：共触摸 20 次" in line for line in runner.logs), runner.logs
    # 唤醒按新播成熟时刻调度，而不是保留未知后盲目休眠
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (NOW + 610)) < 1


# ================================================================ 2b) 单帧误判作物栏收起
def test_single_frame_false_closed_does_not_stop_sowing_early(
        env, blueprint_policy, tmp_path):
    """单帧 confirm_seed 误判关栏（实际还有空地）：轻量复核第二帧后继续播到 20 格。"""
    frame = _frame({cell: "empty" for cell in GRID_20})
    runner = FakeRunner(tmp_path, frame, sow_close_after=20, sow_opens_seedbar=True)
    # 前 3 批（12 次触摸）后第一帧 confirm_seed 返回 None（单帧误判），第二帧恢复可见
    real_confirm = runner.confirm_seed
    state = {"calls_after_12": 0}

    def flaky_confirm(image):
        if runner.sow_sent == 12:
            state["calls_after_12"] += 1
            if state["calls_after_12"] == 1:
                return None   # 第一帧误判作物栏已收起
        return real_confirm(image)

    runner.confirm_seed = flaky_confirm
    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    _harvested, planted = engine.run_cycle(runner.last_image)

    assert planted == 20, f"单帧误判不得截断在 12 次：{runner.logs}"
    assert engine.blueprint and len(engine.blueprint.by_state("growing")) == 20
    assert any("第二帧复核确认作物栏仍开着" in line for line in runner.logs), runner.logs


# ================================================================ 3) 关面板不依赖 grid_guard
class _GridSafeVision(FakeVision):
    """作物栏遮挡底部地块时 grid 校验会抛异常；面板评分可识别作物栏。"""

    def overlay_scores(self, image, normalized_frame=None):
        return (0.10, 0.95 if self.seedbar else 0.05)

    def countdown_popup_score(self, image, normalized_frame=None):
        return 0.10

    def board_position(self, image):
        raise RuntimeError("GardenViewportUnsafe")

    def board_layout(self, image, force=False, normalized_frame=None):
        raise RuntimeError("GardenViewportUnsafe")


def test_close_panel_sends_back_without_grid_guard_even_if_old_cleanup_raises(
        env, blueprint_policy):
    """作物栏遮挡导致 grid_guard 抛 GardenViewportUnsafe 时，仍能发返回键关闭残留面板。"""
    frame = _frame({cell: "empty" for cell in GRID_20})
    runner = FakeRunner(Path("/tmp"), frame)
    runner.vision = _GridSafeVision(frame)
    runner.vision.seedbar = True          # 作物栏打开遮挡
    runner.vision.basket = False
    runner.back_calls = []
    runner.old_cleanup_calls = 0

    def garden_input(points, *args, **kwargs):
        runner.back_calls.append((tuple(points), args))
        if args and args[-1] == "Back":
            runner.vision.seedbar = False   # 模拟返回键关闭作物栏
        return ""

    runner.garden_input = garden_input
    runner.dismiss_overlay_no_grid = types.MethodType(
        farm_mod.FarmRunner.dismiss_overlay_no_grid, runner)

    def old_cleanup(frame=None, label=""):
        runner.old_cleanup_calls += 1
        raise RuntimeError("GardenViewportUnsafe")

    runner._supplement_panel_cleanup = old_cleanup
    runner.dismiss_garden_overlay = None  # 模拟旧路径不可用

    engine = be.BlueprintEngine(runner, clock=lambda: runner.clock_ref["t"])
    closed = engine._close_panel(runner.last_image)

    assert closed is True
    assert len(runner.back_calls) == 1, "必须直接发送系统返回键关闭面板"
    assert runner.back_calls[0][1][-2:] == ("keyEvent", "Back")
    assert runner.vision.seedbar is False
    assert runner.old_cleanup_calls == 0, "不得前置调用依赖 grid_guard 的旧清理路径"
    assert any("残留面板已关闭（面板评分 + 系统返回键" in line for line in runner.logs), runner.logs

    # 面板确认关闭后，再次关闭为幂等成功（无面板不重复发 Back）
    assert engine._close_panel(runner.last_image) is True
    assert len(runner.back_calls) == 1


# ================================================================ 4) 收起安装引导样式契约
def test_install_fold_bar_light_and_dark_have_no_gray_block():
    """Gate 20F：「收起/展开安装引导」头部条双主题不得出现灰底色块/对齐错位。"""
    from pathlib import Path

    css = (Path(__file__).resolve().parents[1] / "static" / "app.css").read_text(encoding="utf-8")
    bar = css[css.index(".install-fold-bar {"):css.index(".install-head {")]
    # 默认/Hover/Active 一律透明底，不再用 --ctrl-bg 铺整块灰
    assert "background: transparent" in bar
    assert "var(--ctrl-bg)" not in bar, "折叠条 Hover 不得再铺灰底色块"
    assert ".install-fold-bar:hover,\n.install-fold-bar:active" in bar
    assert "color: var(--label)" in bar
    expanded = css[css.index(".install-card:not(.is-collapsed) .install-fold-bar {"):]
    expanded = expanded[:expanded.index("}")]
    # 展开态与卡片内容同基准对齐（左 0 内边距 + 去圆角），不再左移错位
    assert "padding: 0 0 16px" in expanded
    assert "border-radius: 0" in expanded
    assert "var(--surface-card)" not in bar and "var(--ctrl-bg" not in expanded
