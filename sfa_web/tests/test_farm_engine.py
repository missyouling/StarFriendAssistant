"""自动种植状态机与 13 个业务异常的单测。"""
from __future__ import annotations

import pytest
from sfa_web import farm_engine as fe


# ---------------------------------------------------------------- 常量一致性
def test_constants_match_main_branch():
    """这些数值必须与 main 分支 farm.py 完全一致，改动会点偏地块。"""
    assert fe.VIRTUAL_SIZE == (852, 1920)
    assert fe.MAX_DEVICE_BATCH == 24
    assert fe.BATCH_CLICK_INTERVAL == 0.6
    assert fe.SEEDBAR_SCROLL_SPEED == 600
    assert fe.COUNTDOWN_ROI == (80, 800, 790, 1700)
    assert fe.PLOT_RESPONSE_AREA == (0, 790, 852, 1840)
    assert fe.SEEDBAR_AREA == (0, 1510, 852, 1840)


def test_phase_order_matches_real_flow():
    """阶段枚举顺序即真实执行顺序，不允许乱序。"""
    order = [p.value for p in fe.Phase]
    assert order.index("select_seed") < order.index("go_space")
    assert order.index("go_space") < order.index("return_garden")
    assert order.index("prepare_garden") < order.index("garden_ready")
    assert order.index("inspect") < order.index("harvest")
    assert order.index("harvest") < order.index("verify_harvest")
    assert order.index("verify_harvest") < order.index("sow")
    assert order.index("sow") < order.index("verify_sow")


def test_all_phases_have_labels():
    for phase in fe.Phase:
        assert phase in fe.PHASE_LABELS
        assert fe.PHASE_LABELS[phase]


# ---------------------------------------------------------------- 13 个异常
def test_thirteen_business_errors_defined():
    """13 个业务异常必须全部存在且有恢复提示。"""
    expected = [
        fe.FarmStopped, fe.FarmForegroundUnavailable, fe.FarmDeviceLocked,
        fe.SeedBarUnavailable, fe.FarmNeedsReview, fe.PlotResponseUnconfirmed,
        fe.FarmBatchConflict, fe.GardenPositionUnavailable,
        fe.GardenCalibrationRequired, fe.ProbeLandingUnconfirmed,
        fe.GardenReturnRequired, fe.GardenViewportUnsafe,
        fe.PostBatchGardenUnavailable,
    ]
    assert len(expected) == 13
    for cls in expected:
        assert issubclass(cls, Exception)
        assert cls.recover_hint, f"{cls.__name__} 缺少 recover_hint"


def test_error_hierarchy():
    """继承关系决定上层捕获顺序，不能改。"""
    assert issubclass(fe.FarmDeviceLocked, fe.FarmStopped)
    assert issubclass(fe.SeedBarUnavailable, fe.FarmStopped)
    assert issubclass(fe.PlotResponseUnconfirmed, fe.FarmNeedsReview)
    assert issubclass(fe.FarmBatchConflict, fe.FarmNeedsReview)
    assert issubclass(fe.GardenCalibrationRequired, fe.GardenPositionUnavailable)
    assert issubclass(fe.ProbeLandingUnconfirmed, fe.GardenCalibrationRequired)
    assert issubclass(fe.GardenReturnRequired, fe.GardenPositionUnavailable)
    assert issubclass(fe.GardenViewportUnsafe, fe.GardenPositionUnavailable)
    assert issubclass(fe.PostBatchGardenUnavailable, fe.GardenPositionUnavailable)


def test_classify_locked_is_fatal():
    info = fe.classify_error(fe.FarmDeviceLocked(code=5))
    assert info["kind"] == "locked"
    assert info["fatal"] == "true"


def test_classify_foreground_is_recoverable():
    info = fe.classify_error(fe.FarmForegroundUnavailable())
    assert info["kind"] == "foreground"
    assert info["fatal"] == "false"


def test_classify_calibration_is_fatal():
    info = fe.classify_error(fe.GardenCalibrationRequired())
    assert info["kind"] == "calibration"
    assert info["fatal"] == "true"


def test_classify_review_is_fatal():
    info = fe.classify_error(fe.PlotResponseUnconfirmed())
    assert info["kind"] == "review"
    assert info["fatal"] == "true"


def test_classify_garden_is_recoverable():
    info = fe.classify_error(fe.GardenReturnRequired())
    assert info["kind"] == "garden"
    assert info["fatal"] == "false"


def test_classify_unknown():
    info = fe.classify_error(ValueError("boom"))
    assert info["kind"] == "unknown"
    assert "boom" in info["message"]


def test_batch_conflict_carries_detail():
    exc = fe.FarmBatchConflict("第 3 批不一致")
    assert exc.detail == "第 3 批不一致"


def test_probe_landing_carries_witnesses():
    exc = fe.ProbeLandingUnconfirmed(["地块边界", "倒计时图标"])
    assert exc.witnesses == ["地块边界", "倒计时图标"]


def test_post_batch_garden_carries_batch_and_reason():
    exc = fe.PostBatchGardenUnavailable(3, "视口被裁切")
    assert exc.batch == 3
    assert "视口被裁切" in exc.reason


# ---------------------------------------------------------------- 时间计算
def test_next_check_seconds_clamped():
    assert fe.next_check_seconds(120) == 1800.0   # 120min/3 = 2400s → 夹到 1800
    assert fe.next_check_seconds(3) == 60.0       # 3min/3 = 60s
    assert fe.next_check_seconds(0) == 60.0
    assert fe.next_check_seconds(-5) == 60.0
    assert fe.next_check_seconds(30) == 600.0     # 30min/3 = 600s


@pytest.mark.parametrize("text,expected", [
    ("1小时23分", 4980),
    ("45分12秒", 2712),
    ("59秒", 59),
    ("2小时", 7200),
    ("30分", 1800),
    ("12", 720),          # 纯数字按分钟
    ("", None),
    ("无倒计时", None),
])
def test_parse_crop_countdown(text, expected):
    assert fe.parse_crop_countdown(text) == expected


# ---------------------------------------------------------------- 状态机
def _plots(mature: list[int], empty: list[int]) -> list[fe.Plot]:
    plots = []
    idx = 1
    for row in range(4):
        for col in range(6):
            p = fe.Plot(index=idx, row=row, column=col)
            if idx in mature:
                p.mature = True
                p.crop = "向日葵"
            elif idx in empty:
                p.empty = True
            else:
                p.crop = "向日葵"
            plots.append(p)
            idx += 1
    return plots


def test_sm_initial_24_plots():
    sm = fe.FarmStateMachine()
    assert len(sm.snapshot.plots) == 24
    assert all(p.empty for p in sm.snapshot.plots)


def test_sm_disabled_returns_idle():
    sm = fe.FarmStateMachine({"enabled": False})
    sm.apply_observation(_plots(mature=[1, 2], empty=[3]))
    assert sm.next_action() == "idle"


def test_sm_harvest_before_sow():
    """同时有成熟和空地时，必须先收获后播种（与 main 分支一致）。"""
    sm = fe.FarmStateMachine({"enabled": True})
    sm.apply_observation(_plots(mature=[1, 2], empty=[3, 4]))
    assert sm.next_action() == "harvest"


def test_sm_sow_when_no_mature():
    sm = fe.FarmStateMachine({"enabled": True})
    sm.apply_observation(_plots(mature=[], empty=[3, 4]))
    assert sm.next_action() == "sow"


def test_sm_idle_when_all_growing():
    sm = fe.FarmStateMachine({"enabled": True})
    sm.apply_observation(_plots(mature=[], empty=[]))
    assert sm.next_action() == "idle"


def test_sm_batch_size_clamped():
    assert fe.FarmStateMachine({"batch_size": 999}).batch_size() == 24
    assert fe.FarmStateMachine({"batch_size": 0}).batch_size() == 1
    assert fe.FarmStateMachine({"batch_size": "abc"}).batch_size() == 24
    assert fe.FarmStateMachine({"batch_size": 12}).batch_size() == 12


def test_sm_harvest_batch_limited_by_batch_size():
    sm = fe.FarmStateMachine({"enabled": True, "batch_size": 3})
    sm.apply_observation(_plots(mature=list(range(1, 11)), empty=[]))
    batch = sm.plan_harvest_batch()
    assert len(batch) == 3
    assert batch == [1, 2, 3]


def test_sm_sow_batch_limited():
    sm = fe.FarmStateMachine({"enabled": True, "batch_size": 2})
    sm.apply_observation(_plots(mature=[], empty=[5, 6, 7]))
    assert sm.plan_sow_batch() == [5, 6]


def test_sm_auto_harvest_off_skips():
    sm = fe.FarmStateMachine({"enabled": True, "auto_harvest": False, "auto_sow": True})
    sm.apply_observation(_plots(mature=[1], empty=[2]))
    assert sm.next_action() == "sow"


def test_sm_mark_error_sets_hint():
    sm = fe.FarmStateMachine()
    info = sm.mark_error(fe.FarmDeviceLocked())
    assert info["kind"] == "locked"
    assert sm.snapshot.last_error_hint == fe.FarmDeviceLocked.recover_hint
    assert sm.snapshot.last_error


def test_sm_snapshot_serializable():
    sm = fe.FarmStateMachine({"enabled": True})
    sm.apply_observation(_plots(mature=[1], empty=[2]))
    sm.set_phase(fe.Phase.HARVEST, "收获第 1 批")
    data = sm.snapshot.as_dict()
    assert data["phase"] == "harvest"
    assert data["phase_label"] == "收获"
    assert data["current_action"] == "收获第 1 批"
    assert len(data["plots"]) == 24
    assert isinstance(data["plots"][0], dict)


def test_sm_reset():
    sm = fe.FarmStateMachine({"enabled": True})
    sm.apply_observation(_plots(mature=[1, 2], empty=[]))
    sm.set_phase(fe.Phase.HARVEST)
    sm.reset()
    assert sm.snapshot.phase == fe.Phase.IDLE
    assert all(p.empty for p in sm.snapshot.plots)


def test_sm_config_defaults():
    sm = fe.FarmStateMachine()
    assert sm.config["enabled"] is False
    assert sm.config["crop"] == "向日葵"
    assert sm.config["maturity_minutes"] == 120
    assert sm.config["keep_screen_awake"] is False
