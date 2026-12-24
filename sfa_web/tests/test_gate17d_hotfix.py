"""Gate 17D-Hotfix：补种退出必关残留面板 + 订单 OrderViewUnavailable 退避熔断 + 幼苗识别与选点。

覆盖：
  1. supplement_empty_plots 抽查回执为 growing（倒计时面板）/ empty（作物栏）等
     任何退出分支，返回前必然调用关闭面板逻辑（close_overlay），不把面板留给订单巡检；
  2. 订单巡检连续 2 次 OrderViewUnavailable → 下次订单检查间隔强制 ≥300 秒（>60 秒），
     先主动尝试关闭残留面板；恢复成功后连续失败计数清零；
  3. 16→20 扩锚时即使前 16 格为小幼苗被误判为空地，plot_census 能借中心前景信号
     修正，且 supplement_empty_plots 优先探测新增的第 17~20 格而非第 11 格。
"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image
from sfa_web.adapter import core
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession
from sfa_web.farm_core import farm as farm_mod

ROWS_16 = [(row, col) for row in range(4) for col in range(4)]
ROW5_NEW = [(4, col) for col in range(4)]
GRID_20 = sorted(ROWS_16 + ROW5_NEW)
NEW_INDEXES = [GRID_20.index(cell) for cell in ROW5_NEW]


# ================================================================ 1) 补种退出必关残留面板
def _supplement_runner(tmp_path: Path, census: dict, *, first_state: str = "growing",
                       seed_missing: bool = False, newly=None):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.log_server = None
    logs: list[str] = []
    runner.log = logs.append
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    vision = SimpleNamespace(
        grid=list(GRID_20),
        bgr=lambda image: frame,
        clear_garden_frame=lambda image, frame_, anchor_confirmed=False: True,
        seedbar_positions=None,
    )
    if newly is not None:
        vision.newly_expanded_cells = list(newly)
        runner.newly_expanded_cells = list(newly)
    runner.vision = vision
    runner.seed_template = None if seed_missing else object()
    runner.crop_name = "黄色时光珀"
    runner.phase = "inspect"
    runner.observed_maturity_at = 1000.0
    runner._plot_census = census
    runner.plot_census = lambda image: census
    runner.transition_screenshot = lambda *a, **k: Image.new("RGB", (852, 1920), (12, 34, 56))
    runner.garden_page = lambda image, normalized_frame=None: ("garden", 1.0, None)
    runner.is_reward_popup = lambda image: False
    runner.refresh_live_crop = lambda before_sow=False: None
    runner.device_seed_path = lambda: None
    runner.crop_position = lambda image: ((400, 1700), image)
    runner.confirm_seed = lambda image: (400, 1700)
    runner.finish_countdown = lambda image: None
    runner.record_planting = lambda confirmed: None
    runner.probe_points = lambda image: [(10, 10)] * 20
    response_image = Image.new("RGB", (852, 1920), (77, 88, 99))
    post_image = Image.new("RGB", (852, 1920), (33, 44, 55))
    state = {"probes": 0}
    probes: list[int] = []
    clicks: list[tuple] = []
    closed: list[tuple] = []
    dismissed: list[bool] = []

    def probe_plot(points, index, label, phase, **kwargs):
        probes.append(index)
        state["probes"] += 1
        if state["probes"] == 1:
            return first_state, response_image, None
        runner.observed_maturity_at = 5000.0
        return "growing", post_image, None

    def click_batch(position, count, on_attempt=None, *, harvest=False):
        clicks.append((position, count, harvest))
        return count

    def close_overlay(image, force=False, *, page_only=False):
        closed.append((image, force, page_only))
        return image

    def dismiss_garden_overlay(*, page_only=False, **kwargs):
        dismissed.append(bool(page_only))
        return None

    runner.probe_plot = probe_plot
    runner.click_batch = click_batch
    runner.close_overlay = close_overlay
    runner.dismiss_garden_overlay = dismiss_garden_overlay
    return SimpleNamespace(runner=runner, logs=logs, probes=probes, clicks=clicks,
                           closed=closed, dismissed=dismissed,
                           response=response_image, post=post_image)


def test_supplement_closes_countdown_panel_when_probe_is_growing(tmp_path):
    mixed = {"total": 20, "growing": 16, "empty": 4, "unknown": 0, "empty_cells": list(ROW5_NEW)}
    ctx = _supplement_runner(tmp_path, mixed, first_state="growing")

    planted = farm_mod.FarmRunner.supplement_empty_plots(ctx.runner, Image.new("RGB", (852, 1920)))

    assert planted == 0
    assert ctx.clicks == [], "回执非空地时绝不点击种子"
    assert any("并非空地（growing）" in line for line in ctx.logs), ctx.logs
    # 止血核心：退出前必须关闭已弹出的倒计时面板，绝不留给后续订单巡检
    assert ctx.closed, "supplement_empty_plots 退出前必须调用关闭残留面板逻辑"
    assert ctx.closed[0][0] is ctx.response, "应关闭本次抽查回执对应的倒计时面板帧"


def test_supplement_closes_crop_bar_when_seed_missing_aborts(tmp_path):
    mixed = {"total": 20, "growing": 16, "empty": 4, "unknown": 0, "empty_cells": list(ROW5_NEW)}
    ctx = _supplement_runner(tmp_path, mixed, first_state="empty", seed_missing=True)

    planted = farm_mod.FarmRunner.supplement_empty_plots(ctx.runner, Image.new("RGB", (852, 1920)))

    assert planted == 0
    assert any("尚未配置预选种子图标" in line for line in ctx.logs), ctx.logs
    assert ctx.closed and ctx.closed[0][0] is ctx.response, "作物栏打开后中止也必须关闭面板"


def test_supplement_success_path_does_not_double_close_after_finish_countdown(tmp_path):
    mixed = {"total": 20, "growing": 16, "empty": 4, "unknown": 0, "empty_cells": list(ROW5_NEW)}
    ctx = _supplement_runner(tmp_path, mixed, first_state="empty")

    planted = farm_mod.FarmRunner.supplement_empty_plots(ctx.runner, Image.new("RGB", (852, 1920)))

    assert planted == 4
    assert len(ctx.clicks) == 1 and ctx.clicks[0][1] == 4
    assert ctx.closed == [], "成功路径已由 finish_countdown 关闭面板，不应重复关闭"


# ================================================================ 2) 订单拍屏死循环：退避与熔断
def test_order_view_backoff_seconds_never_locks_bright_screen_loop():
    # 第 1 次失败允许短重试（15~30 秒）
    first = runner_module.order_view_backoff_seconds(1)
    assert 15.0 <= first <= 30.0
    # 连续 >=2 次失败：退避 >= 300 秒（或与作物成熟对齐取较小值，但绝不 <= 60 秒）
    for crop_left in (None, 0.0, 30.0, 60.0, 900.0, 3600.0):
        delay = runner_module.order_view_backoff_seconds(2, crop_left)
        assert delay > runner_module.STAY_AWAKE_SECONDS, (crop_left, delay)
    assert runner_module.order_view_backoff_seconds(2, None) >= 300.0
    assert runner_module.order_view_backoff_seconds(2, 3600.0) >= 300.0
    # 作物成熟在 61~300 秒之间 → 与成熟唤醒对齐但仍 > 60 秒
    aligned = runner_module.order_view_backoff_seconds(2, 120.0)
    assert 60.0 < aligned <= 120.0
    # 连续更多次失败仍是 300 秒级退避
    assert runner_module.order_view_backoff_seconds(5, None) >= 300.0


def test_postpone_orders_due_pushes_due_and_existing_deadlines():
    now = 1000.0
    orders = SimpleNamespace(due=0.0, order_deadlines=[now + 5, now + 3600, now - 10])
    target = runner_module.postpone_orders_due(orders, 300.0, now=now)
    assert target == now + 300.0
    assert orders.due == now + 300.0
    assert orders.order_deadlines and min(orders.order_deadlines) >= target, orders.order_deadlines


# ================================================================ 2b) runner 集成：自愈 + 连续退避 + 计数清零
class _Device:
    instances: list = []

    def __init__(self, *args, **kwargs):
        self.stop = kwargs.get("stop")
        self.screen_size = (1280, 2832)
        self.device = "127.0.0.1:10002"
        self.calls: list[tuple] = []
        self.closed = False
        _Device.instances.append(self)

    def connect(self):
        return "127.0.0.1:10002"

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if self.closed or (self.stop is not None and self.stop.is_set()):
            raise InterruptedError("停止")
        return "ok"

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None

    def foreground_bundles(self):
        return {_STAR}


_STAR = "com.atomicservice.6917586830203553346"
_DISMISSED: list[bool] = []


class _Runner:
    def __init__(self, *args, **kwargs):
        self.data = Path(args[2])
        self.stop = args[6]
        self.log = args[7]
        self.vision = SimpleNamespace(seedbar_positions=None)
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self.pending_phase = None
        self.last_image = None
        self.last_capture_started = None

    def dismiss_garden_overlay(self, *, page_only=False, **kwargs):
        _DISMISSED.append(bool(page_only))
        return None


def _install(monkeypatch, *, cycle, orders_cls, next_check):
    class _Awake:
        def configure(self, enabled, interval):
            pass

        def stop(self):
            pass

    fake_awake = SimpleNamespace(acquire=lambda *a, **k: _Awake(), release=lambda *a: None)
    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={}, STAR_BUNDLE=_STAR,
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=next_check,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=orders_cls)
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_Device))
    monkeypatch.setattr(TaskManager, "_farm_options",
                        lambda self, _uid: {"auto_recover": True, "close_star_after_planting": True})
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    _Device.instances.clear()
    _DISMISSED.clear()


def _logs(session):
    return "\n".join(line["text"] for line in session.tail(0)["lines"])


def test_runner_backs_off_300s_after_two_order_view_unavailable_and_heals(tmp_path, monkeypatch):
    unavailable = core.load("garden_orders").OrderViewUnavailable
    events: list[str] = []
    ref: dict = {}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = 0.0
            self.order_deadlines = []
            self.steps = 0
            ref["orders"] = self

        def next_deadline_in(self):
            if self.order_deadlines:
                return self.order_deadlines[0] - time.monotonic()
            return None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            self.steps += 1
            events.append("order")
            raise unavailable("未确认自己的花园。请回到自己的花园并关闭遮挡。")

    def cycle(runner):
        events.append("crop")
        runner.observed_maturity_at = time.time() + 3600
        return 0, 0

    _install(monkeypatch, cycle=cycle, orders_cls=_Orders, next_check=lambda r, p: 3600)
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.02)
    monkeypatch.setattr(runner_module, "ORDER_VIEW_FIRST_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(runner_module, "STAY_AWAKE_SECONDS", 0.06)

    from sfa_web.adapter import power as power_module

    waits: list[float] = []
    holder: dict = {}

    def fake_enter_wait(self, seconds, **kwargs):
        waits.append(seconds)
        holder["session"].stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=431, data_dir=tmp_path)
    holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    logs = _logs(session)
    orders = ref["orders"]
    assert orders.steps >= 2, orders.steps
    assert "首次未确认花园画面，已尝试清理遮挡" in logs, logs
    assert "连续 2 次未确认花园画面" in logs, logs
    assert "订单检查退避 300 秒，避免持续亮屏" in logs, logs
    # 遇到 OrderViewUnavailable 先主动尝试关闭残留面板
    assert _DISMISSED, "遇到 OrderViewUnavailable 必须先尝试关闭残留面板自愈"
    # 下次订单检查确实被推到 >=300 秒后，不会再落入 4~10 秒亮屏死循环
    assert orders.due - time.monotonic() > 250.0, orders.due - time.monotonic()
    assert orders.steps <= 6, f"订单失败不应高频重试：{orders.steps}"
    assert any(seconds >= 290.0 for seconds in waits), waits


def test_order_view_fail_streak_resets_after_success(tmp_path, monkeypatch):
    unavailable = core.load("garden_orders").OrderViewUnavailable
    ref: dict = {}

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = 0.0
            self.order_deadlines = []
            self.steps = 0
            ref["orders"] = self

        def next_deadline_in(self):
            if self.order_deadlines:
                return self.order_deadlines[0] - time.monotonic()
            return None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            self.steps += 1
            if self.steps in (1, 3):
                raise unavailable("未确认自己的花园。")
            # 中间成功一次 → 连续计数清零；随后再失败只算第 1 次短重试
            self.order_deadlines = [time.monotonic() + 3600]
            return True

    holder: dict = {}

    def cycle(runner):
        runner.observed_maturity_at = time.time() + 3600
        return 0, 0

    _install(monkeypatch, cycle=cycle, orders_cls=_Orders, next_check=lambda r, p: 3600)
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runner_module, "ORDER_VIEW_FIRST_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(runner_module, "STAY_AWAKE_SECONDS", 0.03)

    from sfa_web.adapter import power as power_module

    waits: list[float] = []

    def fake_enter_wait(self, seconds, **kwargs):
        waits.append(seconds)
        holder["session"].stop.set()

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=432, data_dir=tmp_path)
    holder["session"] = session
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})

    logs = _logs(session)
    assert ref["orders"].steps >= 2
    # 成功巡检后计数清零（日志出现清零记录）
    assert "连续未确认计数清零" in logs, logs
    # 清零后的再次失败只按首次处理（短重试），不会直接跳到 300 秒退避日志
    assert "连续 2 次未确认花园画面" not in logs, logs


# ================================================================ 3) 幼苗识别与选点
def _seedling_frame(points_by_cell):
    soil = cv2.cvtColor(np.uint8([[[15, 130, 130]]]), cv2.COLOR_HSV2BGR)[0, 0]
    sprout = cv2.cvtColor(np.uint8([[[15, 200, 230]]]), cv2.COLOR_HSV2BGR)[0, 0]
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    frame[:, :] = soil
    for cell, point in points_by_cell.items():
        x, y = point
        if cell in ROWS_16:
            frame[y - 6:y + 6, x - 6:x + 6] = sprout
    return frame


def _vision_with_seedlings():
    cells = GRID_20
    points = {cell: (110 + cell[1] * 180, 380 + cell[0] * 190) for cell in cells}
    frame = _seedling_frame(points)
    vision = farm_mod.FarmVision.__new__(farm_mod.FarmVision)
    vision.grid = list(cells)
    vision.bgr = lambda image: frame
    vision.plot_points = lambda image, grid=None: [points[cell] for cell in (grid or cells)]
    vision.classify_plots = lambda fr, pts: [("empty", pt) for pt in pts]
    return vision


def test_plot_foreground_score_distinguishes_sprout_from_soil():
    soil = cv2.cvtColor(np.uint8([[[15, 130, 130]]]), cv2.COLOR_HSV2BGR)[0, 0]
    sprout = cv2.cvtColor(np.uint8([[[15, 200, 230]]]), cv2.COLOR_HSV2BGR)[0, 0]
    frame = np.zeros((200, 200, 3), dtype=np.uint8)
    frame[:, :] = soil
    assert farm_mod.plot_foreground_score(frame, (100, 120)) < farm_mod.PLOT_FOREGROUND_PLANT_SCORE
    frame[110:128, 88:112] = sprout
    assert farm_mod.plot_foreground_score(frame, (100, 120)) >= farm_mod.PLOT_FOREGROUND_PLANT_SCORE


def test_plot_census_flags_seedlings_as_growing_and_keeps_row5_empty():
    vision = _vision_with_seedlings()
    runner = SimpleNamespace(vision=vision, log=lambda *_: None)
    census = farm_mod.FarmRunner.plot_census(runner, Image.new("RGB", (852, 1920)))

    assert census["total"] == 20
    assert census["growing"] == 16, "16 块小幼苗必须识别为已有作物，不得计入空地"
    assert census["empty"] == 4 and census["empty_cells"] == ROW5_NEW
    assert census["empty_scores"][ROW5_NEW[0]] < farm_mod.PLOT_FOREGROUND_PLANT_SCORE


def test_supplement_probes_newly_expanded_row_not_plot_11(tmp_path):
    # 现场 07:52 场景：前 16 格为刚种下 1 小时的小幼苗，仅第 17~20 格为空土
    census = {"total": 20, "growing": 16, "empty": 4, "unknown": 0,
              "empty_cells": list(ROW5_NEW), "empty_scores": {c: 0.0 for c in ROW5_NEW}}
    ctx = _supplement_runner(tmp_path, census, first_state="growing", newly=ROW5_NEW)
    image = Image.new("RGB", (852, 1920))

    planted = farm_mod.FarmRunner.supplement_empty_plots(ctx.runner, image, confirmed_growing=True)

    assert planted == 0
    assert ctx.probes and ctx.probes[0] in NEW_INDEXES, ctx.probes
    assert ctx.probes[0] != GRID_20.index((2, 2)), "绝不能选中全部 20 格的中位第 11 格（旧批次幼苗）"
    assert ctx.closed and ctx.closed[0][0] is ctx.response


def test_supplement_ignores_old_seedlings_when_census_misreports_all_empty(tmp_path):
    # 即使 plot_census 因旧阈值误报 20 格全为空地，confirmed_growing + 新扩增格位也要收敛到 17~20
    census = {"total": 20, "growing": 0, "empty": 20, "unknown": 0,
              "empty_cells": list(GRID_20), "empty_scores": {c: 0.0 for c in GRID_20}}
    ctx = _supplement_runner(tmp_path, census, first_state="growing", newly=ROW5_NEW)
    image = Image.new("RGB", (852, 1920))

    planted = farm_mod.FarmRunner.supplement_empty_plots(ctx.runner, image, confirmed_growing=True)

    assert planted == 0
    assert ctx.probes and ctx.probes[0] in NEW_INDEXES, ctx.probes
    assert ctx.probes[0] != GRID_20.index((2, 2))
    assert any("仅从本次新解锁格位中选点探测" in line for line in ctx.logs), ctx.logs
    assert ctx.closed, "回执 growing 退出前必须关闭倒计时面板"


# ================================================================ 4) 源码守卫
def test_gate17d_hotfix_source_tokens():
    root = Path(__file__).resolve().parents[1]
    farm_src = (root / "farm_core" / "farm.py").read_text(encoding="utf-8")
    runner_src = (root / "adapter" / "runner.py").read_text(encoding="utf-8")
    for token in ("_supplement_panel_cleanup", "plot_foreground_score", "newly_expanded_cells",
                  "confirmed_growing", "panel_closed", "finally:"):
        assert token in farm_src, token
    for token in ("order_view_backoff_seconds", "postpone_orders_due", "order_view_fail_streak",
                  "heal_order_view_block", "避免持续亮屏", "先尝试关闭残留面板",
                  "newly_expanded_cells"):
        assert token in runner_src, token
