"""自动种植状态机（从 main 分支 farm.py 移植的纯逻辑部分）。

刻意与设备/图像解耦：本模块只做「该做什么、什么时候做、异常怎么判」，
真正点击与识图由 adapter 注入。这样状态机可以完整单测，
不依赖真机、不依赖 OpenCV。

13 个业务异常与 main 分支一一对应，恢复策略写在各异常的 recover_hint。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class FarmStopped(Exception):
    """业务正常终止（用户停止 / 任务结束），不算错误。"""

    recover_hint = "任务已停止"


class FarmForegroundUnavailable(FarmStopped):
    recover_hint = "元服务不在前台：重新拉起 com.atomicservice.6917586830203553346"


class FarmDeviceLocked(FarmStopped):
    recover_hint = "设备处于密码锁屏：需人工解锁，不可循环重试"

    def __init__(self, code: int | None = None):
        super().__init__("设备已锁定")
        self.code = code


class SeedBarUnavailable(FarmStopped):
    recover_hint = "作物栏不可见：先滚动到种子栏再重试"


class FarmNeedsReview(FarmStopped):
    recover_hint = "需人工复核：自动流程已暂停"


class PlotResponseUnconfirmed(FarmNeedsReview):
    recover_hint = "地块点击无响应：重新识别地块状态"


class FarmBatchConflict(FarmNeedsReview):
    recover_hint = "批次冲突：本批地块状态与预期不符"

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class GardenPositionUnavailable(FarmStopped):
    recover_hint = "花园位置不可用：重新定位花园"


class GardenCalibrationRequired(GardenPositionUnavailable):
    recover_hint = "需要重新标定花园几何"


class ProbeLandingUnconfirmed(GardenCalibrationRequired):
    recover_hint = "试探落点未确认：检查屏幕尺寸与坐标映射"

    def __init__(self, witnesses: list[str]):
        super().__init__("试探落点未确认")
        self.witnesses = witnesses


class GardenReturnRequired(GardenPositionUnavailable):
    recover_hint = "需要先返回花园再继续"


class GardenViewportUnsafe(GardenPositionUnavailable):
    recover_hint = "花园视口不安全（地块被裁切）：调整缩放或滚动"


class PostBatchGardenUnavailable(GardenPositionUnavailable):
    recover_hint = "批处理后花园不可用：重新进入花园"

    def __init__(self, batch: int, reason: str):
        super().__init__(f"批次 {batch} 后花园不可用：{reason}")
        self.batch = batch
        self.reason = reason


# 所有业务异常的公共基类引用表，供上层统一捕获与分类上报
BUSINESS_ERRORS: tuple[type[BaseException], ...] = (
    FarmStopped, FarmForegroundUnavailable, FarmDeviceLocked, SeedBarUnavailable,
    FarmNeedsReview, PlotResponseUnconfirmed, FarmBatchConflict,
    GardenPositionUnavailable, GardenCalibrationRequired, ProbeLandingUnconfirmed,
    GardenReturnRequired, GardenViewportUnsafe, PostBatchGardenUnavailable,
)


class Phase(str, Enum):
    """与 main 分支 PHASE_LABELS 一致，顺序即真实执行顺序。"""

    IDLE = "idle"
    SELECT_SEED = "select_seed"
    GO_SPACE = "go_space"
    RETURN_GARDEN = "return_garden"
    PREPARE_GARDEN = "prepare_garden"
    GARDEN_READY = "garden_ready"
    INSPECT = "inspect"
    HARVEST = "harvest"
    VERIFY_HARVEST = "verify_harvest"
    SOW = "sow"
    VERIFY_SOW = "verify_sow"


PHASE_LABELS: dict[Phase, str] = {
    Phase.IDLE: "待机",
    Phase.SELECT_SEED: "选种",
    Phase.GO_SPACE: "前往星空",
    Phase.RETURN_GARDEN: "返回花园",
    Phase.PREPARE_GARDEN: "定位花园",
    Phase.GARDEN_READY: "花园就绪",
    Phase.INSPECT: "检查本批状态",
    Phase.HARVEST: "收获",
    Phase.VERIFY_HARVEST: "收获后抽查",
    Phase.SOW: "播种",
    Phase.VERIFY_SOW: "播种后抽查",
}

# 与 main 分支一致的硬常量
VIRTUAL_SIZE: tuple[int, int] = (852, 1920)
MAX_DEVICE_BATCH: int = 24          # 4×6 花园
BATCH_CLICK_INTERVAL: float = 0.6
SEEDBAR_SCROLL_SPEED: int = 600
CURRENT_PROBE_FRAME_SECONDS: float = 5.0
BATCH_PROBE_FRAME_SECONDS: float = 7.0
COUNTDOWN_ROI: tuple[int, int, int, int] = (80, 800, 790, 1700)
PLOT_RESPONSE_AREA: tuple[int, int, int, int] = (0, 790, 852, 1840)
SEEDBAR_AREA: tuple[int, int, int, int] = (0, 1510, 852, 1840)

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "crop": "向日葵",
    "maturity_minutes": 120,
    "batch_size": 24,
    "auto_harvest": True,
    "auto_sow": True,
    "keep_screen_awake": False,   # 默认不常驻亮屏，只在轮次内亮
}


@dataclass
class Plot:
    index: int          # 1..24
    row: int
    column: int
    crop: str = ""
    mature: bool = False
    countdown_seconds: int = 0
    empty: bool = False


@dataclass
class FarmSnapshot:
    """对外暴露的运行态，Web 与 App 共用同一结构。"""

    phase: Phase = Phase.IDLE
    phase_label: str = "待机"
    running: bool = False
    batch: int = 0
    plots: list[Plot] = field(default_factory=list)
    current_action: str = ""
    last_error: str = ""
    last_error_hint: str = ""
    updated_at: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase.value,
            "phase_label": self.phase_label,
            "running": self.running,
            "batch": self.batch,
            "plots": [
                {
                    "index": p.index, "row": p.row, "column": p.column,
                    "crop": p.crop, "mature": p.mature,
                    "countdown_seconds": p.countdown_seconds, "empty": p.empty,
                }
                for p in self.plots
            ],
            "current_action": self.current_action,
            "last_error": self.last_error,
            "last_error_hint": self.last_error_hint,
            "updated_at": self.updated_at,
        }


def next_check_seconds(maturity_minutes: float, *, now: float | None = None) -> float:
    """下一轮检查间隔。

    main 分支的做法：按成熟时间的三分之一轮询，并夹在 60s–1800s 之间，
    避免刚种下就频繁唤醒，也避免成熟了还睡太久。
    """
    if maturity_minutes <= 0:
        return 60.0
    interval = maturity_minutes * 60.0 / 3.0
    return max(60.0, min(1800.0, interval))


def parse_crop_countdown(text: str) -> int | None:
    """把「1小时23分」「45分12秒」「59秒」解析为秒数；失败返回 None。

    真机 OCR 常带全角字符与空格，这里统一归一后再匹配。
    """
    import re
    if not text:
        return None
    normalized = (
        text.replace("：", ":").replace("，", "").replace(" ", "")
        .replace("小", "小").replace("时", "时")
    )
    hours = re.search(r"(\d+)\s*小时", normalized)
    minutes = re.search(r"(\d+)\s*分", normalized)
    seconds = re.search(r"(\d+)\s*秒", normalized)
    total = 0
    found = False
    if hours:
        total += int(hours.group(1)) * 3600
        found = True
    if minutes:
        total += int(minutes.group(1)) * 60
        found = True
    if seconds:
        total += int(seconds.group(1))
        found = True
    if not found:
        # 纯数字：按分钟理解（元服务倒计时常见形式）
        digits = re.fullmatch(r"(\d+)", normalized)
        if digits:
            return int(digits.group(1)) * 60
        return None
    return total


def classify_error(exc: BaseException) -> dict[str, str]:
    """把异常归一成「是否致命 / 恢复提示」，供双端操作栏展示。"""
    if isinstance(exc, FarmDeviceLocked):
        return {
            "kind": "locked", "fatal": "true",
            "message": str(exc), "hint": FarmDeviceLocked.recover_hint,
        }
    if isinstance(exc, FarmForegroundUnavailable):
        return {
            "kind": "foreground", "fatal": "false",
            "message": str(exc), "hint": FarmForegroundUnavailable.recover_hint,
        }
    if isinstance(exc, GardenCalibrationRequired):
        return {
            "kind": "calibration", "fatal": "true",
            "message": str(exc), "hint": exc.recover_hint,
        }
    if isinstance(exc, FarmNeedsReview):
        return {
            "kind": "review", "fatal": "true",
            "message": str(exc), "hint": exc.recover_hint,
        }
    if isinstance(exc, GardenPositionUnavailable):
        return {
            "kind": "garden", "fatal": "false",
            "message": str(exc), "hint": exc.recover_hint,
        }
    if isinstance(exc, SeedBarUnavailable):
        return {
            "kind": "seedbar", "fatal": "false",
            "message": str(exc), "hint": SeedBarUnavailable.recover_hint,
        }
    if isinstance(exc, FarmStopped):
        return {
            "kind": "stopped", "fatal": "false",
            "message": str(exc), "hint": exc.recover_hint,
        }
    return {
        "kind": "unknown", "fatal": "false",
        "message": str(exc), "hint": "未分类异常，已记录日志",
    }


class FarmStateMachine:
    """纯逻辑状态机：给定当前快照与观测结果，决定下一步动作。

    不执行任何 IO，便于完整单测。真实执行由 runner 调用这里拿到动作后实施。
    """

    def __init__(self, config: dict[str, Any] | None = None):
        self.config: dict[str, Any] = {**DEFAULT_CONFIG, **(config or {})}
        self.snapshot: FarmSnapshot = FarmSnapshot()
        self.snapshot.plots = self._empty_plots()

    def _empty_plots(self) -> list[Plot]:
        plots: list[Plot] = []
        index = 1
        for row in range(4):
            for column in range(6):
                plots.append(Plot(index=index, row=row, column=column, empty=True))
                index += 1
        return plots

    def batch_size(self) -> int:
        raw = self.config.get("batch_size", MAX_DEVICE_BATCH)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = MAX_DEVICE_BATCH
        return max(1, min(MAX_DEVICE_BATCH, value))

    def set_phase(self, phase: Phase, action: str = "") -> None:
        self.snapshot.phase = phase
        self.snapshot.phase_label = PHASE_LABELS.get(phase, phase.value)
        self.snapshot.current_action = action
        self.snapshot.updated_at = int(time.time())

    def apply_observation(self, plots: list[Plot]) -> None:
        """写入一轮识别结果。"""
        self.snapshot.plots = plots
        self.snapshot.updated_at = int(time.time())

    def mature_plots(self) -> list[Plot]:
        return [p for p in self.snapshot.plots if p.mature and not p.empty]

    def empty_plots(self) -> list[Plot]:
        return [p for p in self.snapshot.plots if p.empty]

    def next_action(self) -> str:
        """决定下一步。返回动作名，由 runner 实施。

        优先级：收获 > 播种 > 待机。
        与 main 分支一致：先把所有成熟地块收完，再统一种一批。
        """
        if not self.config.get("enabled", False):
            return "idle"
        if self.config.get("auto_harvest", True) and self.mature_plots():
            return "harvest"
        if self.config.get("auto_sow", True) and self.empty_plots():
            return "sow"
        return "idle"

    def plan_harvest_batch(self) -> list[int]:
        """收获批次：最多 batch_size 块成熟地块的编号。"""
        return [p.index for p in self.mature_plots()[: self.batch_size()]]

    def plan_sow_batch(self) -> list[int]:
        """播种批次：最多 batch_size 块空地。"""
        return [p.index for p in self.empty_plots()[: self.batch_size()]]

    def mark_error(self, exc: BaseException) -> dict[str, str]:
        info = classify_error(exc)
        self.snapshot.last_error = info["message"]
        self.snapshot.last_error_hint = info["hint"]
        self.snapshot.updated_at = int(time.time())
        return info

    def reset(self) -> None:
        self.snapshot = FarmSnapshot()
        self.snapshot.plots = self._empty_plots()
