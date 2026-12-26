"""Gate 18C-Hotfix2：3+ 群全覆盖代表格复核 + 面板收尾关闭 + 样本页 Apple 站内确认弹窗。

覆盖：
  1. 3 群并存（12 高亮成熟金花 + 4 白花苞 + 4 橙幼苗）：排序「高亮花冠群优先 → 格数降序」，
     主抽查命中橙幼苗（7304s）后继续抽查并命中成熟金花群 → 定向收种 12 格，绝不漏收；
  2. 3 群全为 growing（7304/465/1800）：代表格全部抽查完毕，退出前关闭残留倒计时面板，
     全局唤醒按 min = 465 秒调度，并触发齐步收敛暂不零散补种；
  3. group_features 亮花冠聚类容差：同批成熟金花 4+12 拆分合并回 16 格同一群；
  4. samples.js 源码静态断言：零 window.confirm / 零 confirm( 调用，统一走 SfaConfirm 站内弹窗。
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image
from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import plot_ledger as pl
from sfa_web.services import sample_registry

ROOT = Path(__file__).resolve().parents[2]
GRID_20 = [(row, col) for row in range(4) for col in range(5)]
GOLDEN = tuple(GRID_20[:12])
BUDS = tuple(GRID_20[12:16])
SEEDLINGS = tuple(GRID_20[16:20])


def _hsv_bgr(h, s, v):
    return cv2.cvtColor(np.uint8([[[h, s, v]]]), cv2.COLOR_HSV2BGR)[0, 0]


def _points(cells=GRID_20):
    return {cell: (110 + cell[1] * 180, 380 + cell[0] * 190) for cell in cells}


def _three_group_frame():
    frame = np.zeros((1920, 852, 3), dtype=np.uint8)
    frame[:, :] = _hsv_bgr(15, 130, 130)
    points = _points()
    golden = _hsv_bgr(22, 220, 240)
    white = _hsv_bgr(20, 24, 240)
    red = _hsv_bgr(2, 180, 110)
    for cell, (x, y) in points.items():
        if cell in GOLDEN:
            frame[y - 26:y + 10, x - 18:x + 18] = golden
        elif cell in BUDS:
            frame[y - 24:y + 8, x - 20:x + 20] = white
        elif cell in SEEDLINGS:
            frame[y - 14:y + 2, x - 12:x + 4] = red
    return frame, points


def _vision(frame, points):
    vision = farm_mod.FarmVision.__new__(farm_mod.FarmVision)
    vision.grid = list(GRID_20)
    vision.bgr = lambda image: frame
    vision.plot_points = lambda image, grid=None: [points[cell] for cell in (grid or GRID_20)]
    vision.classify_plots = lambda fr, pts: [("empty", pt) for pt in pts]
    vision.remember_seedbar = lambda img: None
    return vision


def _runner(tmp_path, frame, points, image, *, remaining_by_group):
    runner = object.__new__(farm_mod.FarmRunner)
    runner.data = tmp_path
    runner.owner_user_id = 41
    runner.log_server = None
    logs: list[str] = []
    runner.logs = logs
    runner.log = logs.append
    runner.stop = threading.Event()
    runner.crop_name = "黄色时光珀"
    runner.minutes = 10
    runner.device = SimpleNamespace(verified_fingerprint="f" * 16)
    runner.vision = _vision(frame, points)
    runner.last_image = image
    runner.retry_soon = False
    runner.batch_retry_seconds = None
    runner.observed_maturity_at = None
    runner.maturity_placeholder = False
    runner.confirmed_countdown_frame = None
    runner.confirmed_harvest_frame = None
    runner.seedbar_before_slide = None
    runner.deferred_countdown_frame = None
    runner.seed_template = object()
    runner.device_seed_path = lambda: None
    runner.pending_phase = None
    runner.verify_pending_after_reconnect = False
    runner._last_probe_remaining = None
    runner._last_probe_cell = None
    runner._fast_timer_expected = False
    runner.now = int(time.time())
    runner.refresh_live_crop = lambda before_sow=False: None
    runner.prepare_garden = lambda: image
    runner.detect_daily_grid = lambda img, force=False: img
    runner.daily_grid_identity = lambda: {"fingerprint": "fp-3group"}
    runner.transition_screenshot = lambda *a, **k: image
    runner.screenshot = lambda *a, **k: image
    runner.garden_page = lambda img, normalized_frame=None: ("garden", 1.0, None)
    runner.is_reward_popup = lambda img: False
    runner.probe_points = lambda img: [points[cell] for cell in GRID_20]
    runner._ledger_identity = lambda: "fp-3group"

    probed: list[tuple[int, int]] = []
    states: list[str] = []
    finish_frames: list[object] = []

    def probe_plot(ppoints, index, label, phase, **kwargs):
        cell = tuple(GRID_20[index])
        probed.append(cell)
        runner._last_probe_cell = cell
        remaining = None
        for cells, value in remaining_by_group.items():
            if cell in cells:
                remaining = value
                break
        if remaining == "mature":
            runner._last_probe_remaining = None
            runner.observed_maturity_at = time.time() + 7304
            states.append("mature")
            return "mature", image, (450, 1700)
        runner._last_probe_remaining = remaining
        runner.observed_maturity_at = time.time() + (remaining or 0)
        states.append("growing")
        return "growing", image, None

    runner.probe_plot = probe_plot
    runner.inspect_plot = lambda img, phase: probe_plot([], 16, "检查本批状态", "inspect")
    runner.finish_countdown = lambda img: finish_frames.append(img)
    runner.safe_batch_harvest_point = lambda img, basket: (450, 1700)
    runner.confirm_ui_heal = lambda *a, **k: None
    runner.heal_ui_control = lambda *a, **k: None
    runner.mark_pending = lambda phase: {"phase": phase}
    runner.save_pending = lambda record: None
    runner.clear_pending = lambda: None
    runner.record_decision = lambda *a, **k: None
    runner.record_planting = lambda confirmed: None
    runner.cancel_uproot_confirm = lambda img: False
    runner.crop_position = lambda img: ((400, 1700), img)
    runner.confirm_seed = lambda img: (400, 1700)

    clicks: list[tuple[bool, int, list]] = []

    def click_batch(pos, count, on_attempt=None, *, harvest=False):
        if harvest:
            cells = [tuple(c) for c in (runner._hetero_target_cells or [])]
        else:
            cells = [tuple(c) for c in (runner._replant_target_cells or [])]
        clicks.append((harvest, count, cells))
        return count

    runner.click_batch = click_batch
    runner.verify_dispatched_batch = lambda img, batch, count, sent: img
    runner.probed = probed
    runner.probe_states = states
    runner.finish_frames = finish_frames
    runner.clicks = clicks
    return runner


# ================================================================ 1) 3 群并存：优先成熟金花群 + 定向收种 12 格
def test_three_groups_harvests_mature_golden_group_of_12(env, tmp_path):
    frame, points = _three_group_frame()
    image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    # 仅 12 块金花群为 mature，其余群按各自剩余秒数生长
    runner = _runner(tmp_path, frame, points, image, remaining_by_group={
        GOLDEN: "mature",
        BUDS: 465,
        SEEDLINGS: 7304,
    })
    sample_registry.update_policy({"farm_engine_mode": "legacy",
                                   "hetero_ledger_mode": "active",
                                   "hetero_convergence_minutes": 15})
    harvested, planted = farm_mod.FarmRunner._run_cycle(runner)
    assert harvested == 12, runner.logs[-12:]
    # 排序「成熟金花群优先」：主抽查（橙幼苗）后第一个代表格就是 12 块金花群
    assert runner.probed[0] in SEEDLINGS
    assert runner.probed[1] in GOLDEN, f"代表格复核应优先抽查成熟金花群：{runner.probed}"
    harvest_clicks = [item for item in runner.clicks if item[0]]
    assert harvest_clicks and harvest_clicks[0][1] == 12
    assert set(harvest_clicks[0][2]) == set(GOLDEN), "只对 12 格成熟金花群执行定向收种"
    assert not (set(harvest_clicks[0][2]) & set(SEEDLINGS)), "绝不动 4 格橙幼苗"
    assert not (set(harvest_clicks[0][2]) & set(BUDS)), "绝不动 4 格白花苞"
    assert planted == 12
    seed_clicks = [item for item in runner.clicks if not item[0]]
    assert seed_clicks and set(seed_clicks[0][2]) == set(GOLDEN)
    # 台账：金花群已被回写为收获，幼苗/花苞保持生长
    for cell in SEEDLINGS:
        assert runner._ledger.slots[f"{cell[0]},{cell[1]}"]["state"] == "growing"
    assert any("成熟子批 12 格" in line or "命中收获篮" in line for line in runner.logs), runner.logs


# ================================================================ 2) 3 群全 growing：全查完 + 关面板 + min=465s 唤醒
def test_three_groups_all_growing_probes_all_closes_panel_and_waits_min(env, tmp_path):
    frame, points = _three_group_frame()
    image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    runner = _runner(tmp_path, frame, points, image, remaining_by_group={
        GOLDEN: 1800,
        BUDS: 465,
        SEEDLINGS: 7304,
    })
    sample_registry.update_policy({"farm_engine_mode": "legacy",
                                   "hetero_ledger_mode": "active",
                                   "hetero_convergence_minutes": 15})
    harvested, planted = farm_mod.FarmRunner._run_cycle(runner)
    assert (harvested, planted) == (0, 0), runner.logs[-10:]
    # 3 群各 1 个代表格全部被抽查（主抽查 + 2 个代表格），绝不漏群
    assert len(runner.probed) == 3, runner.probed
    kinds = {"g" if cell in GOLDEN else ("b" if cell in BUDS else "s")
             for cell in runner.probed}
    assert kinds == {"g", "b", "s"}, runner.probed
    # 退出前关闭残留倒计时面板（finish_countdown 至少在收尾时再次调用）
    assert len(runner.finish_frames) >= 2, "代表格复核退出前必须关闭残留面板"
    assert any("已关闭残留面板" in line for line in runner.logs), runner.logs
    # 全局唤醒按最早成熟时间 min = 465 秒
    assert runner.observed_maturity_at is not None
    assert abs(runner.observed_maturity_at - (time.time() + 465)) < 15
    deadline = runner._ledger.next_maturity_deadline()
    assert deadline is not None and abs(deadline - (runner.now + 465)) < 15
    # 齐步收敛：465 秒 ≤ 15 分钟窗口 → 暂不零散补种
    assert any("触发齐步收敛" in line for line in runner.logs), runner.logs


# ================================================================ 3) 同批成熟花冠合并
def test_group_features_merges_same_batch_mature_crowns():
    cells = GRID_20
    features = {}
    for index, cell in enumerate(cells):
        key = f"{cell[0]},{cell[1]}"
        if index < 4:
            features[key] = {"plant_fraction": 0.7, "flower_fraction": 0.9}
        elif index < 16:
            features[key] = {"plant_fraction": 0.7, "flower_fraction": 0.45}
        else:
            features[key] = {"plant_fraction": 0.15, "flower_fraction": 0.0}
    groups = pl.group_features(cells, features)
    assert groups[0]["state"] == "mature", groups
    assert groups[0]["count"] == 16, "4+12 被阈值抖动拆开的同批成熟金花必须合并为 16 格同一群"
    assert len(groups) == 2
    assert groups[1]["state"] == "seedling" and groups[1]["count"] == 4


# ================================================================ 4) 样本页零原生确认框
def test_samples_js_has_no_native_confirm_or_alert():
    source = (ROOT / "sfa_web" / "static" / "samples.js").read_text(encoding="utf-8")
    assert "window.confirm(" not in source
    assert "window.alert(" not in source
    assert re.findall(r"\bconfirm\s*\(", source) == [], "samples.js 仍残留原生 confirm 调用"
    assert re.findall(r"\balert\s*\(", source) == [], "samples.js 仍残留原生 alert 调用"
    # 统一走 Apple 站内确认弹窗（全局 SfaConfirm）
    assert "window.SfaConfirm" in source
    for token in ("驳回候选样本", "隐藏内置样本", "恢复默认内置样本", "askDanger"):
        assert token in source, f"samples.js 缺少站内确认实现 {token}"
    base = (ROOT / "sfa_web" / "templates" / "base.html").read_text(encoding="utf-8")
    assert 'id="sfaConfirmModal"' in base and "site-ui.js" in base
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")
    for token in (".modal-mask", "backdrop-filter: blur", ".modal-card", ".modal-small"):
        assert token in css, f"app.css 缺少确认弹窗样式 {token}"
