"""Gate 20B：24 格单帧蓝图引擎 v2（零侵入灰度 `farm_engine_mode=blueprint`）。

「单帧感知 → 24 格蓝图 → 确定性规划 → 分段安全执行 → 蓝图固化」四阶段线性流水线，
通吃 24 格内（未解锁 + 成熟 + 未成熟 + 空地）任意组合：

  Stage 1  单帧 24 格感知：固定 6×4=24 槽位（索引 0..23 ↔ (row, col)），坐标由已校准
           BoardLayout 一次映射；共享单次 bgr / soil_pixels / plot_visual_feature 四分类
           （locked / empty / mature / growing）并按视觉特征分群。Gate 20C 起默认关闭
           VLM 24 格状态覆写（BLUEPRINT_VLM_ENABLED=False），纯本地 21ms 初稿交由点击回执纠偏；
           如需灰度开启仍保留 12 秒硬超时单帧结构化校核（不回退 74 秒备用慢通道）。
  Stage 2  收获成熟子批：1 格真值核验 → 收获篮确认 → 分段连点（HARVEST_SAFE_CHUNK=6，
           段间查收获篮是否收起 / 作物栏是否弹出，收起即停）；若点出倒计时面板 → 该视觉群
           全部格修正为 growing（零报错、不误收、不抛 FarmBatchConflict），继续检查其余成熟群。
  Stage 3  播种空地子批：齐步收敛（growing 距今 ≤ hetero_convergence_minutes 且空地未满盘
           → 暂不零散补种）→ 分段连点（SOW_SAFE_CHUNK=4，段间复查 confirm_seed，作物栏
           一收起立即停手，严防点穿「我的背包」）。Gate 20C 起点击空地开栏时读取完整回执：
           见收获篮即整群升格 mature 当场反手收完再播；见倒计时即整群修正 growing 并关面板。
  Stage 4  补齐未知倒计时：每个视觉群最多 1 个代表格（上限 4 群），读完在 finally 必关
           残留面板并确认回花园；蓝图原子落盘（同目录 .tmp + os.replace，损坏自动重建），
           下一轮继承未过期的 maturity_at，避免反复点击读秒。

老 farm.py 主流程零删改：`farm_engine_mode` 默认 `legacy` 时 100% 走原路径。
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import time
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from . import farm as farm_mod
from . import plot_ledger as ledger_mod
from . import farm_board
from . import planting_strategy
from . import twin_scheduler
from .farm_board import soil_pixels


def _reraise_if_stopped(exc: BaseException) -> None:
    """Gate 20K-Hotfix5：FarmStopped / InterruptedError 是用户暂停/任务停止信号。

    必须原样上抛给调度层立即结束本轮，绝不能被“忽略异常后继续/本轮不播种”的兜底吞掉，
    再空跑顺势补种循环（13:15:43 实测暂停后仍跑 2/2 轮补种）。
    """
    if isinstance(exc, (farm_mod.FarmStopped, InterruptedError)):
        raise exc

ROWS = 6
COLS = 4
CELL_COUNT = ROWS * COLS
STATES = ("locked", "empty", "mature", "growing")
CONFIDENCES = ("visual", "vlm", "receipt")
HARVEST_SAFE_CHUNK = 6
SOW_SAFE_CHUNK = 4
MAX_PROBE_GROUPS = 4
# Gate 20E：满盘到期一次性连收/连播 + 末株齐熟对齐
ALL_MATURE_BUFFER_S = 10
ALL_MATURE_SPAN_SECONDS = 120
BURST_EXTRA_TAPS = 4
# Gate 21H：切花/定位失败和安全收尾的最小退避（严禁 0 秒唤醒死循环）
SOW_RETRY_BACKOFF_SECONDS = 60
VLM_TIMEOUT_SECONDS = 12.0
VLM_MAX_TOKENS = 600
VLM_IMAGE_WIDTH = 640
VLM_ENDPOINT_TIMEOUT_CAP = 12.0
# Gate 20C：默认关闭 Stage 1 的 VLM 24 格状态覆写（真机 glm-4v-flash 曾把满盘 20 株
# 成熟白花连续 3 轮改写成「空地 20」）。本地 21ms 6 维视觉特征 + 分群作为蓝图初稿，
# 交由后续「单格真实点击回执」做 100% 准确纠偏；VLM 仍保留用于作物栏 L2 找种子。
# 如需灰度开启，可在 runner 侧设置 live_setting("blueprint_vlm_enabled", True)。
BLUEPRINT_VLM_ENABLED = False

# 视觉四分类阈值（与 plot_ledger 同一套绝对判据，不复用全盘中位数/离群）
EMPTY_PLANT_MAX = ledger_mod.EMPTY_PLANT_MAX
MATURE_FLOWER_MIN = ledger_mod.MATURE_FLOWER_MIN
BRIGHT_CROWN_MIN = ledger_mod.BRIGHT_CROWN_MIN
STRONG_EDGE_MIN = ledger_mod.STRONG_EDGE_MIN
# 本地强特征保护：土壤占比高且几乎无作物 → VLM 不得把该格推翻成有作物
STRONG_EMPTY_SOIL_MIN = 0.50
STRONG_EMPTY_PLANT_MAX = 0.02
# 无网格提示时的未解锁绿草皮兜底判据（有网格时直接以网格解锁集为准）
LOCKED_GREEN_MIN = 0.55
LOCKED_SOIL_MAX = 0.08
LOCKED_FLOWER_MAX = 0.05
# Gate 20K：未解锁格去绿草化 —— 与当前主题背景同色（雪白/粉樱/黄沙/夜色/绿草）且无耕地/作物
LOCKED_BACKGROUND_MIN = 0.40
LOCKED_BG_SOIL_MAX = 0.12
LOCKED_BG_PLANT_MAX = 0.10
# Gate 20K-Hotfix3：未解锁垫上叠放「未解锁」木牌/装饰时，牌面会带入少量土色/植物色像素；
# 只要背景主色仍占绝对多数（>=70%），且土色/植物色均 <=20%，依然判为未解锁垫。
LOCKED_BG_DOMINANT_MIN = 0.70
LOCKED_BG_SOIL_HIGH_MAX = 0.20
LOCKED_BG_PLANT_HIGH_MAX = 0.20
GROUP_SIGNATURE_MIN = 0.02
IDENTITY_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")

VLM_PROMPT = (
    "This image is a 6x4 (24 slots) farming game garden frame. Each plot center is marked with "
    "a number i from 1 to 24. Classify every slot i into exactly one state: "
    "locked (un-unlocked green lawn), empty (bare soil), mature (blooming/harvestable crop), "
    "growing (seedling/bud/any other crop). Return ONLY a JSON object with 24 items: "
    '{"cells":[{"i":1,"state":"locked|empty|mature|growing"}, ...]}. No explanation.'
)


def cell_index(row: int, col: int) -> int:
    return int(row) * COLS + int(col)


def _safe_identity(identity: Any) -> str:
    text = str(identity or "default").strip() or "default"
    return IDENTITY_SAFE_RE.sub("_", text)[:96] or "default"


def _user_data_dir(data_dir: Any, user_id: Any) -> Path:
    """统一用户数据根目录：runner.data 已是 users/<uid> 时不再重复追加（Gate 20J）。"""
    base = Path(data_dir)
    uid = str(int(user_id or 0))
    if base.name == uid and base.parent.name == "users":
        return base
    return base / "users" / uid


def blueprint_path(data_dir: Any, user_id: Any, identity: Any) -> Path:
    """Gate 20J：蓝图规范持久化路径（单层 users/<uid>/farm_blueprint_<identity>.json）。

    兼容历史调用：data_dir 为数据根时仍自动拼 users/<uid>；runner.data 已处于
    users/<uid> 时直接复用，避免 users/<uid>/users/<uid> 双重嵌套。
    """
    base = _user_data_dir(data_dir, user_id)
    return base / f"farm_blueprint_{_safe_identity(identity)}.json"


def legacy_blueprint_path(data_dir: Any, user_id: Any, identity: Any) -> Path | None:
    """Gate 20J：旧双重嵌套路径（users/<uid>/users/<uid>/farm_blueprint_*.json）只读兼容。"""
    base = Path(data_dir)
    uid = str(int(user_id or 0))
    if base.name == uid and base.parent.name == "users":
        return base / "users" / uid / f"farm_blueprint_{_safe_identity(identity)}.json"
    return None


def load_blueprint(data_dir: Any, user_id: Any, identity: Any) -> Blueprint | None:
    """读取蓝图：优先规范单层路径；缺失时回退旧嵌套路径并自动平滑迁移。"""
    canonical = blueprint_path(data_dir, user_id, identity)
    previous = Blueprint.load(canonical)
    legacy = legacy_blueprint_path(data_dir, user_id, identity)
    if legacy is None or not legacy.is_file():
        return previous
    if previous is not None:
        # 规范文件已存在：旧文件仅作兼容残留，读取规范版本后清理残留
        try:
            legacy.unlink()
        except OSError:
            pass
        return previous
    migrated = Blueprint.load(legacy)
    if migrated is None:
        return None
    try:
        canonical.parent.mkdir(parents=True, exist_ok=True)
        if canonical.exists():
            canonical.unlink()
        legacy.replace(canonical)
    except OSError:
        pass
    return migrated


@dataclass
class BlueprintCell:
    index: int
    row: int
    col: int
    center: tuple[int, int]
    state: str = "locked"
    group_id: int = 0
    crop: str = ""
    maturity_at: float | None = None
    confidence: str = "visual"

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": int(self.index),
            "row": int(self.row),
            "col": int(self.col),
            "center": [int(self.center[0]), int(self.center[1])],
            "state": self.state,
            "group_id": int(self.group_id),
            "crop": str(self.crop or ""),
            "maturity_at": self.maturity_at,
            "confidence": self.confidence,
        }

    @classmethod
    def from_dict(cls, data: Any) -> BlueprintCell:
        if not isinstance(data, dict):
            raise ValueError("cell 必须是对象")
        index = int(data["index"])
        row = int(data["row"])
        col = int(data["col"])
        if not (0 <= index < CELL_COUNT and 0 <= row < ROWS and 0 <= col < COLS):
            raise ValueError("cell 索引/行列越界")
        center = data.get("center") or [0, 0]
        state = str(data.get("state") or "locked")
        if state not in STATES:
            state = "locked"
        confidence = str(data.get("confidence") or "visual")
        if confidence not in CONFIDENCES:
            confidence = "visual"
        raw_maturity = data.get("maturity_at")
        try:
            maturity = float(raw_maturity) if raw_maturity is not None else None
        except (TypeError, ValueError):
            maturity = None
        return cls(index=index, row=row, col=col,
                   center=(int(center[0]), int(center[1])), state=state,
                   group_id=int(data.get("group_id") or 0),
                   crop=str(data.get("crop") or ""), maturity_at=maturity,
                   confidence=confidence)


@dataclass
class Blueprint:
    cells: list[BlueprintCell] = field(default_factory=list)
    identity: str = ""
    updated_at: float = 0.0
    source: str = "local"

    def by_state(self, state: str) -> list[BlueprintCell]:
        return [cell for cell in self.cells if cell.state == state]

    def cell_at(self, row: int, col: int) -> BlueprintCell | None:
        for cell in self.cells:
            if cell.row == row and cell.col == col:
                return cell
        return None

    def earliest_maturity(self, now: float | None = None) -> float | None:
        """未成熟格里最早的成熟时间；传入 now 时只采纳 > now 的未来时间戳（忽略僵尸过期值）。"""
        values = [cell.maturity_at for cell in self.cells
                  if cell.state == "growing" and cell.maturity_at is not None
                  and (now is None or cell.maturity_at > now)]
        return min(values) if values else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 2,
            "identity": self.identity,
            "updated_at": self.updated_at,
            "source": self.source,
            "rows": ROWS,
            "cols": COLS,
            "cells": [cell.to_dict() for cell in self.cells],
        }

    def save(self, path: Any) -> Path:
        """原子落盘：同目录 .tmp + os.replace（崩溃/断电不会留下半个 JSON）。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(json.dumps(self.to_dict(), ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, target)
        return target

    @classmethod
    def load(cls, path: Any) -> Blueprint | None:
        """读取蓝图；文件缺失/损坏/结构非法统一返回 None（调用方自动重建）。"""
        try:
            raw = Path(path).read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        items = data.get("cells")
        if not isinstance(items, list) or len(items) != CELL_COUNT:
            return None
        try:
            cells = [BlueprintCell.from_dict(item) for item in items]
        except (KeyError, TypeError, ValueError):
            return None
        if sorted(cell.index for cell in cells) != list(range(CELL_COUNT)):
            return None
        cells.sort(key=lambda cell: cell.index)
        try:
            updated_at = float(data.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            updated_at = 0.0
        return cls(cells=cells, identity=str(data.get("identity") or ""),
                   updated_at=updated_at, source=str(data.get("source") or "local"))


# ================================================================ Stage 1：单帧感知
def classify_cell_feature(feature: Any) -> str:
    """把单格绝对视觉特征归为 empty / mature / growing（locked 由网格解锁集判定）。"""
    data = feature if isinstance(feature, dict) else {}
    state = ledger_mod.classify_visual_feature(data)
    if state in ("mature", "empty"):
        return state
    if state in ("seedling", "growing"):
        return "growing"
    try:
        plant = float(data.get("plant_fraction", 0.0) or 0.0)
        soil = float(data.get("soil_fraction", 0.0) or 0.0)
    except (TypeError, ValueError):
        return "empty"
    if soil >= 0.25 and plant <= EMPTY_PLANT_MAX:
        return "empty"
    return "growing"


def _looks_locked(feature: Any) -> bool:
    """Gate 20K：未解锁格判定不再假设「绿草皮」。

    优先看「与当前主题背景主色同色占比」（background_ratio），绿草主题下保留 green 判据兼容；
    白雪/樱花/黄沙/深蓝夜色下的未解锁格与主题背景一致，同样稳定判为 locked。
    """
    data = feature if isinstance(feature, dict) else {}
    try:
        green = float(data.get("green", 0.0) or 0.0)
        soil = float(data.get("soil_fraction", 0.0) or 0.0)
        flower = float(data.get("flower_fraction", 0.0) or 0.0)
        plant = float(data.get("plant_fraction", 0.0) or 0.0)
        background = float(data.get("background_ratio", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    # Gate 20K-Hotfix2：雪景未解锁格实测（含「未解锁」木牌/白雪反光）：无棕色耕地、
    # 无高亮成熟花冠，且大面积为当前主题背景色即可判未解锁；牌面/雪花噪点不再否决。
    if (background >= LOCKED_BACKGROUND_MIN and soil <= LOCKED_BG_SOIL_MAX
            and flower <= LOCKED_FLOWER_MAX):
        return True
    if (background >= LOCKED_BG_DOMINANT_MIN and soil <= LOCKED_BG_SOIL_HIGH_MAX
            and plant <= LOCKED_BG_PLANT_HIGH_MAX and flower <= LOCKED_FLOWER_MAX):
        return True
    return green >= LOCKED_GREEN_MIN and soil <= LOCKED_SOIL_MAX and flower <= LOCKED_FLOWER_MAX


def _strong_empty(feature: Any) -> bool:
    data = feature if isinstance(feature, dict) else {}
    try:
        soil = float(data.get("soil_fraction", 0.0) or 0.0)
        plant = float(data.get("plant_fraction", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    return soil >= STRONG_EMPTY_SOIL_MIN and plant <= STRONG_EMPTY_PLANT_MAX


def _group_signature(state: str, feature: Any) -> str:
    """兼容保留：状态 + 主色系文本签名（诊断/日志用；实际分群走特征向量距离聚类）。"""
    data = feature if isinstance(feature, dict) else {}

    def value(key: str) -> float:
        try:
            return float(data.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    if state == "mature":
        for key, name in (("bright_fraction", "crown"), ("orange", "crown"),
                          ("white_crown_ratio", "white"), ("white", "white"),
                          ("purple", "purple")):
            if value(key) >= GROUP_SIGNATURE_MIN:
                return f"mature:{name}"
        return "mature:plain"
    if state == "growing":
        for key, name in (("red_fraction", "red"), ("purple", "purple"),
                          ("green", "green"), ("white_crown_ratio", "white"),
                          ("white", "white")):
            if value(key) >= GROUP_SIGNATURE_MIN:
                return f"growing:{name}"
        return "growing:plain"
    return f"{state}:plain"


def _feature_vector(feature: Any, state: str) -> tuple[float, ...]:
    """Gate 20B-Hotfix：颜色 + 亮度 + 冠幅联合特征向量（用于距离聚类分群）。

    维度：是否作物(is_crop) / 白花冠占比 / 高饱和花冠占比 / 平均色相 / 平均饱和度 / 冠幅占比。
    """
    data = feature if isinstance(feature, dict) else {}

    def value(key: str, default: float = 0.0) -> float:
        try:
            raw = data.get(key, default)
            return float(default if raw is None else raw)
        except (TypeError, ValueError):
            return float(default)

    white_crown = value("white_crown_ratio")
    bright_crown = value("bright_crown_ratio",
                         value("bright_fraction", value("flower_fraction")))
    crown_area = value("crown_area_ratio", value("flower_fraction"))
    return (
        0.0 if state == "empty" else 1.0,
        white_crown,
        bright_crown,
        value("mean_hue") / 180.0,
        value("mean_sat") / 255.0,
        crown_area,
    )


CLUSTER_WEIGHTS = (3.0, 1.3, 1.1, 1.0, 0.8, 1.2)
CLUSTER_MAX_DISTANCE = 0.28


def _cluster_distance(first: tuple[float, ...], second: tuple[float, ...]) -> float:
    total = 0.0
    for weight, left, right in zip(CLUSTER_WEIGHTS, first, second, strict=True):
        total += weight * (left - right) ** 2
    return total ** 0.5


def assign_groups(cells: list[BlueprintCell], features: dict[int, dict[str, Any]]) -> dict[int, int]:
    """Gate 20B-Hotfix：按特征向量距离聚类分群（不再仅按粗状态/单一主色一刀切）。

    同外观批次（如 4 株白花成熟冠 vs 16 株橙黄花苞）即使状态相同也会被拆成独立群；
    质心用增量均值更新，locked 固定 group_id=0。返回 {group_id: 格数}。
    """
    clusters: list[dict[str, Any]] = []
    next_id = 1
    sizes: dict[int, int] = {}
    for cell in sorted(cells, key=lambda item: item.index):
        if cell.state == "locked":
            cell.group_id = 0
            continue
        vector = _feature_vector(features.get(cell.index), cell.state)
        chosen = None
        best_distance = None
        for cluster in clusters:
            distance = _cluster_distance(vector, cluster["centroid"])
            if distance <= CLUSTER_MAX_DISTANCE and (best_distance is None
                                                     or distance < best_distance):
                chosen = cluster
                best_distance = distance
        if chosen is None:
            chosen = {"centroid": list(vector), "group_id": next_id, "count": 0}
            next_id += 1
            clusters.append(chosen)
        count = chosen["count"]
        chosen["centroid"] = [(old * count + new) / (count + 1)
                              for old, new in zip(chosen["centroid"], vector, strict=True)]
        chosen["count"] = count + 1
        cell.group_id = int(chosen["group_id"])
        sizes[cell.group_id] = sizes.get(cell.group_id, 0) + 1
    return sizes


def unlocked_cells(runner: Any) -> set[tuple[int, int]] | None:
    """本轮已解锁格集合（优先 vision.grid；无网格提示返回 None 走绿草皮兜底）。"""
    vision = getattr(runner, "vision", None)
    grid = getattr(vision, "grid", None) or []
    cells: set[tuple[int, int]] = set()
    for item in grid:
        try:
            row, col = int(item[0]), int(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= row < ROWS and 0 <= col < COLS:
            cells.add((row, col))
    return cells or None


def resolve_layout(runner: Any, image: Any = None) -> Any:
    """取已校准 BoardLayout（verified_garden_frame → calibrated_board → 缓存 → 兜底重算）。

    Gate 20E-Hotfix2：verified_garden_frame 必须与当前帧同一图像才可直接采用；否则
    先用当前帧重新定位（vision.board_layout(image)），禁止拿上一轮/旧视角的布局点击
    —— 否则会出现「检测确认 20 格但点击全落在格缝/空处」的确定性偏差。
    """
    vision = getattr(runner, "vision", None)
    proof = getattr(vision, "verified_garden_frame", None)
    if proof is not None and len(proof) > 1 and proof[1] is not None:
        if image is None or proof[0] is image:
            return proof[1]
        fresh = None
        if callable(getattr(vision, "board_layout", None)):
            try:
                fresh = vision.board_layout(image)
            except Exception:  # noqa: BLE001 - 当前帧无法定位时退回已验证布局
                fresh = None
        if fresh is not None:
            return fresh
        return proof[1]
    calibrated = getattr(vision, "calibrated_board", None)
    layout = getattr(calibrated, "layout", None) if calibrated is not None else None
    if layout is not None:
        return layout
    layout = getattr(runner, "_grid_guard_layout", None)
    if layout is not None:
        return layout
    if image is not None and callable(getattr(vision, "board_layout", None)):
        try:
            layout = vision.board_layout(image)
        except Exception:  # noqa: BLE001 - 定位失败交由外层复位/校准
            layout = None
        if layout is not None:
            return layout
    raise farm_mod.GardenCalibrationRequired("未定位到已校准地块网格，无法生成 24 格蓝图。")


def identity_of(runner: Any) -> str:
    fingerprint = ""
    try:
        identity = runner.daily_grid_identity() or {}
        fingerprint = str(identity.get("fingerprint") or "")
    except Exception:  # noqa: BLE001 - 身份获取失败退化为设备指纹
        fingerprint = ""
    if not fingerprint:
        fingerprint = str(getattr(getattr(runner, "device", None), "verified_fingerprint", "") or "")[:16]
    return fingerprint or "default"


def _inherit_maturity(blueprint: Blueprint, previous: Blueprint | None, *, now: float) -> int:
    """继承上一轮仍未过期的 growing 倒计时（避免每轮重复点击读秒）。"""
    if previous is None:
        return 0
    prev_map = {(cell.row, cell.col): cell for cell in previous.cells}
    inherited = 0
    for cell in blueprint.cells:
        if cell.state != "growing":
            continue
        old = prev_map.get((cell.row, cell.col))
        if old is None or old.state != "growing":
            continue
        if old.maturity_at is not None:
            cell.maturity_at = old.maturity_at
            cell.confidence = "receipt"
            inherited += 1
        if old.crop:
            cell.crop = old.crop
    return inherited


def _vlm_override_enabled(runner: Any) -> bool:
    """Gate 20C：默认关闭 24 格 VLM 状态覆写（常量或 runner 设置显式开启才生效）。"""
    if BLUEPRINT_VLM_ENABLED:
        return True
    try:
        return bool(runner.live_setting("blueprint_vlm_enabled", False))
    except Exception:  # noqa: BLE001 - 读取失败按关闭处理
        return False


def _vlm_should_run(runner: Any, blueprint: Blueprint, features: dict[int, dict[str, Any]]) -> bool:
    """Gate 23A-fix：游戏业务链路强制不调用云端 VLM（旧库 cloud_vlm_assist=True 同样忽略）。"""
    return False


def _numbered_grid_image(image: Any, blueprint: Blueprint, *, width: int = VLM_IMAGE_WIDTH) -> Image.Image:
    """缩至 640px 宽的副本并叠加 1~24 编号网格（只用于 VLM 单帧结构化校核）。"""
    view = image.convert("RGB") if isinstance(image, Image.Image) else Image.new("RGB", (852, 1920))
    if view.width > width:
        view = view.resize((width, max(1, round(view.height * width / view.width))),
                           Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(view)
    virtual = getattr(farm_mod, "VIRTUAL", (852, 1920))
    sx = view.width / float(virtual[0])
    sy = view.height / float(virtual[1])
    radius = max(6, round(10 * sx))
    for cell in blueprint.cells:
        x = cell.center[0] * sx
        y = cell.center[1] * sy
        draw.ellipse((x - radius, y - radius, x + radius, y + radius),
                     outline=(255, 255, 255), width=2)
        label = str(cell.index + 1)
        draw.text((x - 3 * len(label), y - 5), label, fill=(255, 255, 255))
    return view


def _png_data_url(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _post_vlm_json(url: str, api_key: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    """单次 OpenAI 兼容 chat/completions 请求（测试可 monkeypatch 本函数模拟超时/异常）。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": "Bearer " + str(api_key or ""),
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 用户配置的模型地址
        raw = response.read(512 * 1024)
        status = int(getattr(response, "status", 200) or 200)
    if status != 200:
        raise ValueError(f"VLM HTTP {status}")
    parsed = json.loads(raw.decode("utf-8", "replace"))
    if not isinstance(parsed, dict):
        raise ValueError("VLM 响应格式异常")
    return parsed


def _parse_vlm_cells(content: Any) -> dict[int, str]:
    """解析 {"cells":[{"i":1,"state":"..."}, ...]}（容忍 markdown 围栏与多余文本）。"""
    text = str(content or "").strip()
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start:end + 1])
    except (TypeError, ValueError):
        return {}
    items = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}
    out: dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("i")) - 1
        except (TypeError, ValueError):
            continue
        state = str(item.get("state") or "").strip().lower()
        if state in STATES and 0 <= index < CELL_COUNT:
            out[index] = state
    return out


def _refine_with_vlm(runner: Any, image: Any, blueprint: Blueprint,
                     features: dict[int, dict[str, Any]],
                     log: Any) -> tuple[bool, str]:
    """单帧结构化 VLM 校核：1 次请求、硬超时 12s、无备用慢通道；失败无缝降级本地四分类。"""
    endpoint = runner._cloud_model_endpoint() or {}
    base_url = str(endpoint.get("base_url") or "").rstrip("/")
    model = str(endpoint.get("model") or "")
    try:
        view = _numbered_grid_image(image, blueprint)
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": VLM_MAX_TOKENS,
            "stream": False,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": _png_data_url(view)}},
                {"type": "text", "text": VLM_PROMPT},
            ]}],
        }
        started = time.monotonic()
        data = _post_vlm_json(base_url + "/chat/completions", endpoint.get("api_key"),
                              payload, VLM_TIMEOUT_SECONDS)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        choices = data.get("choices") if isinstance(data, dict) else None
        message = choices[0].get("message") if isinstance(choices, list) and choices \
            and isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else ""
        cells = _parse_vlm_cells(content)
        if not cells:
            raise ValueError("VLM 未返回可用 cells")
    except Exception as exc:  # noqa: BLE001 - 超时/网络/解析失败一律无缝降级本地四分类
        log(f"[蓝图引擎] VLM 单帧校核不可用，已降级本地四分类（忽略）："
            f"{type(exc).__name__}: {str(exc)[:120]}")
        return False, "degraded"
    changed = 0
    for index, state in cells.items():
        if index < 0 or index >= len(blueprint.cells):
            continue
        cell = blueprint.cells[index]
        if cell.state == "locked":
            continue  # 未解锁格绝不被 VLM 推翻
        if cell.state == "empty" and _strong_empty(features.get(index)):
            continue  # 本地强特征裸土空地不被 VLM 推翻
        if state == cell.state:
            continue
        cell.state = state
        cell.confidence = "vlm"
        if state != "growing":
            cell.maturity_at = None
        if state == "empty":
            cell.crop = ""
        changed += 1
    assign_groups(blueprint.cells, features)
    log(f"[蓝图引擎] VLM 单帧校核完成：{elapsed_ms:.0f} ms，修正 {changed} 格"
        f"（硬超时 {VLM_TIMEOUT_SECONDS:.0f} 秒，未使用备用通道）。")
    return True, f"applied={changed}"


def perceive_blueprint(runner: Any, image: Any, *, layout: Any = None,
                       now: float | None = None, previous: Blueprint | None = None,
                       log: Any = None, clock=time.time,
                       identity: str | None = None, user_id: int | None = None):
    """Stage 1：单帧 24 格感知建图。返回 (Blueprint, source, elapsed_ms)。"""
    started = time.perf_counter()
    stamp = float(now if now is not None else clock())
    log = log or getattr(runner, "log", lambda *_: None)
    layout = layout or resolve_layout(runner, image)
    vision = getattr(runner, "vision", None)
    frame = None
    if vision is not None and callable(getattr(vision, "bgr", None)):
        try:
            frame = vision.bgr(image)
            # 单帧共享：露土掩膜只算一次（供后续分类/扩展判据复用）
            if frame is not None:
                soil_pixels(frame)
        except Exception:  # noqa: BLE001 - 取帧失败按无视觉特征处理
            frame = None
    if identity is None:
        identity = identity_of(runner)
    if previous is None:
        previous = load_blueprint(
            getattr(runner, "data", "."),
            user_id if user_id is not None else getattr(runner, "owner_user_id", 0),
            identity)
    # Gate 20K：采样当前主题棋盘外背景主色，供单格特征剔除背景干扰与未解锁格自适应判定
    theme_bg = None
    if frame is not None:
        try:
            profile = farm_board.theme_background(frame, layout)
            theme_bg = profile["bgr"] if profile else None
        except Exception:  # noqa: BLE001 - 背景采样失败按原绝对判据
            theme_bg = None
    unlocked = unlocked_cells(runner)
    features: dict[int, dict[str, Any]] = {}
    cells: list[BlueprintCell] = []
    for index in range(CELL_COUNT):
        row, col = divmod(index, COLS)
        center = layout.point(row, col)
        feature: dict[str, Any] = {}
        if frame is not None:
            try:
                feature = farm_mod.plot_visual_feature(frame, center, background=theme_bg)
            except Exception:  # noqa: BLE001 - 单格异常按未知处理
                feature = {}
        features[index] = feature
        cell = BlueprintCell(index=index, row=row, col=col,
                             center=(int(round(center[0])), int(round(center[1]))))
        if unlocked is not None:
            if (row, col) not in unlocked:
                cell.state = "locked"
            else:
                cell.state = classify_cell_feature(feature)
        else:
            cell.state = "locked" if _looks_locked(feature) else classify_cell_feature(feature)
        cells.append(cell)
    blueprint = Blueprint(cells=cells, identity=identity, updated_at=stamp, source="local")
    assign_groups(blueprint.cells, features)
    inherited = _inherit_maturity(blueprint, previous, now=stamp)
    source = "local"
    if _vlm_should_run(runner, blueprint, features):
        refined, _detail = _refine_with_vlm(runner, image, blueprint, features, log)
        if refined:
            source = "local+vlm"
    blueprint.source = source
    blueprint.updated_at = stamp
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    counts = {state: len(blueprint.by_state(state)) for state in STATES}
    log(f"[蓝图引擎] 24格感知：未解锁 {counts['locked']} / 成熟 {counts['mature']} / "
        f"未成熟 {counts['growing']} / 空地 {counts['empty']}"
        f"（耗时 {elapsed_ms:.0f} ms，来源：{source}）")
    return blueprint, source, elapsed_ms


# ================================================================ 引擎：四阶段流水线
class BlueprintEngine:
    """24 格单帧蓝图引擎（一轮 = 感知 → 收获 → 播种 → 读秒固化）。"""

    def __init__(self, runner: Any, *, log: Any = None, clock=time.time):
        self.runner = runner
        self.log = log or getattr(runner, "log", lambda *_: None)
        self.clock = clock
        self.blueprint: Blueprint | None = None
        self.harvested = 0
        self.planted = 0
        # Gate 20D：面板自终止「收清再播」状态
        self._recent_harvested = 0
        self._harvest_panel_open = False
        self.max_taps: int | None = None
        # Gate 20D-Hotfix：最大花冠 1 击探针状态
        self._harvest_confirmed = False
        self._receipt_groups: set[int] = set()
        # Gate 20E：收获篮关闭帧复用（全盘收清后直接交给 Stage 3 开栏，免多截 1 张图）
        self._fresh_image_for_sow = False
        # Gate 20F：探针/Stage 4 命中「作物栏已打开（state=empty）」—— 保留该帧复用已开作物栏顺势补种
        self._preset_seedbar_image = None
        self._seedbar_retained = False
        # Gate 21H：本轮播种复查两帧确认作物栏已收起（轮末绝不盲发 BACK）
        self._seedbar_closed_confirmed = False
        # Gate 21H：批次对齐停种等待时刻 / 补种失败退避时刻
        self._twin_batch_hold_at: int | None = None
        self._twin_retry_after: int | None = None
        # Gate 20E-Hotfix：连续点击无面板响应（PlotResponseUnconfirmed）快速止损
        self._unconfirmed_click_streak = 0
        self._clicks_unresponsive = False
        # Gate 20E-Hotfix2：本轮已落空（3/3 无面板响应）的格号；探针/空地选点/读秒跳过这些格换候选
        self._dead_cells: set[int] = set()
        # Gate 21C：1~24 号地块数字孪生驱动状态
        self._twin_uid = 0
        self._twin_active = False
        self._twin_rows: list[twin_scheduler.PlotTwin] = []
        self._twin_plan: twin_scheduler.PlotActionPlan | None = None
        # Gate 21E：智能种植策略决策（single_crop / day_night / fast_leveling / custom_blocks）
        self._strategy_plan: dict[int, str] = {}
        self._strategy_decision: Any = None

    # ---------------------------------------------------------------- 工具
    def _now(self) -> float:
        return float(self.clock())

    def _say(self, text: str) -> None:
        self.log(f"[蓝图引擎] {text}")

    def _fresh(self, fallback: Any = None) -> Any:
        try:
            shot = self._screenshot()
            if shot is not None:
                return shot
        except Exception:  # noqa: BLE001 - 取图失败沿用调用方画面
            pass
        if fallback is not None:
            return fallback
        return getattr(self.runner, "last_image", None)

    def _screenshot(self) -> Any:
        getter = getattr(self.runner, "transition_screenshot", None) \
            or getattr(self.runner, "screenshot")
        return getter()

    def _click(self, point: Any) -> None:
        self.runner.click(point)

    def _read_response(self, cell_index: int | None = None):
        try:
            state, response, basket = self.runner.read_plot_response()
        except Exception as exc:
            if self._is_plot_unconfirmed(exc):
                if cell_index is not None:
                    self._dead_cells.add(int(cell_index))
                self._unconfirmed_click_streak += 1
                if len(self._dead_cells) >= 2 or self._unconfirmed_click_streak >= 2:
                    if not self._clicks_unresponsive:
                        # Gate 20K-Hotfix3：连续 2 格探针无响应 → 清掉本会话运行期布局缓存，
                        # 让下一轮重新定位（换肤/视角漂移后不再沿用旧坐标）。
                        reset = getattr(self.runner, "reset_grid_runtime_layout", None)
                        if callable(reset):
                            try:
                                reset()
                            except Exception:  # noqa: BLE001 - 缓存清理异常不阻塞收尾
                                pass
                    self._clicks_unresponsive = True
                tail = "立即安全收尾本轮。" if self._clicks_unresponsive else "标记该格本轮跳过，改试下一候选格。"
                self._say(f"点击回执连续未确认（{self._unconfirmed_click_streak}/2，"
                          f"已落空格 {sorted(self._dead_cells)}，3/3 帧均无收获篮/作物栏/倒计时）："
                          f"{tail}")
            raise
        self._unconfirmed_click_streak = 0
        return state, response, basket

    def _last_remaining(self) -> float | None:
        value = getattr(self.runner, "_last_probe_remaining", None)
        return float(value) if isinstance(value, (int, float)) else None

    # ---------------------------------------------------------------- Gate 23B：弹窗花名与自动解锁
    def _twin_read_popup_crop(self, frame: Any) -> dict[str, Any]:
        """本地 RapidOCR 读取地块弹窗顶部花名并匹配 18 种标准作物。

        设备不支持 OCR（无 recognize/recognize_detailed）或画面为空时返回 {} 表示
        「未做观测」，保持旧逻辑；只有真正尝试识别后才返回含 reason 的结果，供
        reconcile_* 判断命中/置信度/诊断。
        """
        if frame is None:
            return {}
        try:
            from ..farm_core import plot_popup
            from ..services import digital_twin

            catalog = [(code, str(info.get("name") or ""))
                       for code, info in digital_twin.crop_catalog_map().items()]
            result = plot_popup.read_popup_crop_name(self.runner, frame, catalog=catalog)
        except Exception as exc:  # noqa: BLE001 - 花名识别失败不阻断主流程
            _reraise_if_stopped(exc)
            return {"text": "", "confidence": 0.0, "name": "", "crop_code": "",
                    "score": 0.0, "exact": False, "accepted": False,
                    "reason": f"error:{type(exc).__name__}"}
        if not isinstance(result, dict):
            return {}
        if str(result.get("reason") or "") in ("no_device", "no_frame"):
            return {}
        return result

    def _twin_autounlock_crop(self, crop_code: str, *, source: str, now: float) -> bool:
        """Gate 23B/23C：识别到未解锁作物时自动标记录入图鉴并立即重算推荐方案。

        Gate 23C：自动解锁受来源白名单（地块弹窗 / 作物栏扫描）与星球上限
        （个人资料 planets>0 → 最多 planets*2 种）约束；受限时仅打印 1 行诊断，保持未解锁。
        """
        code = str(crop_code or "").strip().upper()
        if not code:
            return False
        try:
            from ..services import digital_twin

            uid = self._twin_uid or self._twin_uid_of(self.runner)
            result = digital_twin.ensure_crop_unlocked(
                code, source=source, now=int(now), user_id=uid or None)
        except Exception as exc:  # noqa: BLE001 - 自动解锁失败不影响主流程
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 新作物自动解锁失败（忽略）：{type(exc).__name__}: {exc}")
            return False
        if result.get("blocked"):
            blocked = str(result.get("blocked") or "")
            seen = getattr(self, "_twin_blocked_unlock_logged", None)
            if not isinstance(seen, set):
                seen = set()
                self._twin_blocked_unlock_logged = seen
            key = f"{code}:{blocked}"
            if key not in seen:
                seen.add(key)
                if blocked == "planet_limit":
                    self._say(
                        f"[数字孪生] 自动解锁受阻：{result.get('crop_code')} "
                        f"{result.get('name')} 已达星球上限（已解锁 "
                        f"{result.get('unlocked_count')} / 上限 {result.get('planet_limit')} 种），"
                        "保持未解锁。")
                else:
                    self._say(
                        f"[数字孪生] 自动解锁受阻：{result.get('crop_code')} "
                        f"{result.get('name')} 来源「{source}」不允许自动解锁，保持未解锁。")
            return False
        if not result.get("newly_unlocked"):
            return False
        self._say(f"[数字孪生] 新作物自动解锁：{result.get('crop_code')} "
                  f"{result.get('name')}（来源：{source}），已纳入策略实时排行并立即重算推荐方案。")
        try:
            uid = uid or self._twin_uid_of(self.runner)
            rows = digital_twin.plot_twins(uid) if uid > 0 else []
            self._plan_strategy_for_rows(rows, now, announce=False,
                                         allow_backpack_recheck=False)
            if uid > 0:
                from ..services import planting_policy

                snap = planting_policy.recompute_strategy_after_crop_change(
                    uid, trigger="plot_popup", now=now)
                rank_text = "、".join(
                    f"{item['name']} {item['total_minutes']} 分钟"
                    for item in snap.get("fast_rank") or []) or "无"
                self._say(
                    f"[数字孪生] 策略已立即重算：已解锁作物 "
                    f"{int(snap.get('unlocked_count') or 0)} 种，极速升阶排行 {rank_text}。")
        except Exception as exc:  # noqa: BLE001 - 策略重算失败仅记录
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 新作物解锁后策略重算失败（忽略）：{type(exc).__name__}: {exc}")
        return True

    def _twin_log_popup_diagnostics(self, result: Any) -> None:
        if not isinstance(result, dict):
            return
        for line in result.get("popup_diagnostics") or []:
            if str(line or "").strip():
                self._say(str(line))
        for item in result.get("crop_updates") or []:
            if not isinstance(item, dict):
                continue
            old_code = str(item.get("from") or "空")
            new_code = str(item.get("to") or "")
            if not new_code or new_code == old_code:
                continue
            self._say(f"[数字孪生] 弹窗花名识别 {new_code} 与台账 {old_code} 不一致，"
                      f"已原子更新第 {item.get('plot_no')} 号地块 crop_code 与成熟时刻。")

    def _default_minutes(self) -> float:
        try:
            return max(0.0, float(getattr(self.runner, "minutes", 0) or 0))
        except (TypeError, ValueError):
            return 0.0

    def _convergence_minutes(self) -> int:
        # Gate 21K：唯一配置源 = /app/farm「运行选项」批次进度对齐（用户策略）；
        # 无用户上下文时回退旧 system_settings 兼容读取。
        try:
            from ..services import planting_policy

            uid = int(getattr(self.runner, "owner_user_id", 0) or 0) or int(self._twin_uid or 0)
            value = int(planting_policy.convergence_window_minutes(uid or None))
        except Exception:  # noqa: BLE001 - 策略读取失败按关闭收敛处理
            value = 0
        return max(0, min(120, value))

    def _seedbar_open(self, image: Any) -> bool:
        vision = getattr(self.runner, "vision", None)
        try:
            return bool(vision.seedbar_visible(image))
        except Exception:  # noqa: BLE001
            return False

    def _close_panel(self, image: Any = None) -> bool:
        """读完倒计时必关残留面板并确认回花园。

        Gate 20F：优先走不依赖 grid_guard/verify_open_layout 的面板评分 + 系统返回键关闭
        （作物栏遮挡底部地块时网格校验会抛 GardenViewportUnsafe 导致关不掉面板）；
        仅在 runner 未提供新方法时回退老引擎的评分门控清理。
        """
        runner = self.runner
        no_grid = getattr(runner, "dismiss_overlay_no_grid", None)
        if callable(no_grid):
            try:
                closed = bool(no_grid(image))
                self._say("残留面板已关闭（面板评分 + 系统返回键，未调用网格校验）。"
                          if closed else "残留面板关闭未确认（面板评分仍高）。")
                return closed
            except Exception as exc:  # noqa: BLE001 - 清理失败只记日志
                self._say(f"直接关闭残留面板失败（忽略）：{type(exc).__name__}: {exc}")
                return False
        cleanup = getattr(runner, "_supplement_panel_cleanup", None)
        if callable(cleanup):
            try:
                cleanup(frame=image, label="蓝图读秒")
                return True
            except Exception as exc:  # noqa: BLE001 - 清理失败只记日志
                self._say(f"关闭残留面板失败（忽略）：{type(exc).__name__}: {exc}")
                return False
        dismiss = getattr(runner, "dismiss_garden_overlay", None)
        if callable(dismiss):
            try:
                dismiss()
                return True
            except Exception as exc:  # noqa: BLE001
                self._say(f"关闭残留面板失败（忽略）：{type(exc).__name__}: {exc}")
                return False
        return False

    # ---------------------------------------------------------------- 主流程
    def run_cycle(self, image: Any = None):
        runner = self.runner
        # Gate 21G：标记本轮由蓝图引擎接管，经典引擎兜底同步台账时据此跳过重复写库
        try:
            runner._last_cycle_was_blueprint = True
        except Exception:  # noqa: BLE001 - 只读代理/假 runner 不影响主流程
            pass
        if image is None:
            image = self._fresh()
        now = self._now()
        self._recent_harvested = 0
        self._harvest_panel_open = False
        self._harvest_confirmed = False
        self._receipt_groups = set()
        self._fresh_image_for_sow = False
        self._unconfirmed_click_streak = 0
        self._clicks_unresponsive = False
        self._dead_cells = set()
        self._preset_seedbar_image = None
        self._seedbar_retained = False
        self._seedbar_closed_confirmed = False
        self._twin_batch_hold_at = None
        self._twin_retry_after = None
        self._twin_uid = 0
        self._twin_active = False
        self._twin_rows = []
        self._twin_plan = None
        self._strategy_plan = {}
        self._strategy_decision = None
        # Gate 21C：台账完整（1~24 号地块状态全部确定）时走数字孪生驱动调度；
        # 否则沿用原视觉流水线并在收尾将观测结果 bootstrap 回写台账。
        if self._twin_cycle(image, now):
            return self.harvested, self.planted
        blueprint, _source, _elapsed = perceive_blueprint(
            runner, image, now=now, log=self.log, clock=self.clock)
        self.blueprint = blueprint
        # Gate 21D：进园净帧确认后、收获/补种前自动采集三阶段真值样本（异常隔离）
        self._auto_capture_twin_samples(image, now)
        if blueprint.by_state("mature"):
            image = self.harvest_mature(image, blueprint)
        # Gate 20D-Hotfix：Stage 2 未确认收获（无成熟候选或成熟候选点击未命中收获篮）时，
        # 无论持久化蓝图里 growing 是否已有未来 maturity_at，都必须做 1 次最大花冠探针。
        if not self._harvest_panel_open and not self._harvest_confirmed:
            image = self._probe_largest_crown_for_harvest(image, blueprint)
        # Gate 20D/20E-Hotfix：收获篮未关闭或点击已连续无面板响应时，立即安全收尾本轮
        if self._clicks_unresponsive:
            self._say("点击连续无面板响应（上限 2 次），立即安全收尾本轮；保留既有未来倒计时调度，不再空点。")
        if not self._harvest_panel_open and not self._clicks_unresponsive:
            if blueprint.by_state("empty"):
                image = self.sow_empty(image, blueprint,
                                       image_is_fresh=self._fresh_image_for_sow)
        if not self._harvest_panel_open and not self._clicks_unresponsive:
            if self._stage4_needed(blueprint):
                image = self.fill_unknown_countdowns(image, blueprint)
            else:
                self._say("全部已解锁格倒计时已知，跳过 Stage 4 读秒点击，直接固化蓝图。")
        # Gate 20F：探针 / Stage 4 命中作物栏（实锤仍有空地）→ 复用已打开作物栏立即补种（≤2 轮）
        refill_rounds = 0
        while (self._seedbar_retained and not self._harvest_panel_open
               and not self._clicks_unresponsive and blueprint.by_state("empty")
               and refill_rounds < 2):
            refill_rounds += 1
            start_image = (self._preset_seedbar_image
                           if self._preset_seedbar_image is not None else image)
            self._preset_seedbar_image = None
            self._say(f"顺势补种第 {refill_rounds}/2 轮：复用已打开作物栏继续播到自动收起"
                      f"（剩余空地 {len(blueprint.by_state('empty'))} 格）。")
            image = self.sow_empty(start_image, blueprint, image_is_fresh=True)
            self._seedbar_retained = self._seedbar_open(image)
        # Gate 20B-Hotfix：本轮确认无成熟可收后，清空 <= now 的过期僵尸倒计时再固化
        self._clear_expired_maturity(blueprint)
        self.save(blueprint)
        self._schedule(blueprint)
        # Gate 21C：首轮真实用户把视觉观测结果写入 1~24 号地块台账（仅填充 unknown 格）
        self._bootstrap_twin_from_blueprint(blueprint, now)
        return self.harvested, self.planted

    # ================================================================ Gate 21C：数字孪生地块驱动
    @staticmethod
    def _twin_uid_of(runner: Any) -> int:
        try:
            return max(0, int(getattr(runner, "owner_user_id", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _twin_cycle(self, image: Any, now: float) -> bool:
        """台账完整时执行 1~24 号地块数字孪生闭环（否则返回 False 走原视觉流水线）。"""
        uid = self._twin_uid_of(self.runner)
        if uid <= 0:
            return False
        try:
            from ..services import digital_twin
            rows = digital_twin.plot_twins(uid)
        except Exception:  # noqa: BLE001 - 无真实用户/数据库未就绪时回退原路径
            return False
        if not twin_scheduler.complete_for_dispatch(rows):
            return False
        self._twin_uid = uid
        self._twin_active = True
        self._twin_rows = rows
        layout = resolve_layout(self.runner, image)
        # Gate 22A-v3：支线任务（个人资料/背包顺路同步）全部后置到本轮核心收种完成之后，
        # 严禁插队在收货/补种前；此处策略规划不做背包顺路复核。
        self._plan_strategy_for_rows(rows, now, image=image,
                                     allow_backpack_recheck=False)
        # Gate 21D：收获/补种前在净帧上自动采集三阶段真值候选（异常隔离）
        self._auto_capture_twin_samples(image, now, layout=layout, rows=rows)
        self._twin_last_image = image
        try:
            self._twin_last_image = self._run_twin_cycle(image, rows, layout, now) or image
        finally:
            try:
                self._force_close_residual_seedbar(
                    getattr(self, "_twin_last_image", None) or image)
            finally:
                self._twin_active = False
        # Gate 22A-v3：核心「收获 + 补种」完成后，再执行个人资料 / 背包顺路同步，
        # 并在退出前强制确认弹窗关闭、回到自家花园（成功或失败都清理）
        self._collect_game_profile_once(self._twin_last_image or image, now)
        return True

    def _collect_game_profile_once(self, image: Any, now: float) -> None:
        """Gate 21F/22A-v3：收种完成后采集游戏个人资料与背包真值（异常隔离 + 强制回花园）。

        不论识别成功还是失败，退出前都必须确认弹窗已关闭并回到自家花园：
        优先点击右上角 ×，未确认再发系统返回键并复查（底部栏/花园画面）。
        """
        uid = self._twin_uid or self._twin_uid_of(self.runner)
        if uid <= 0:
            return
        profile_touched = False
        try:
            from ..services import game_profile

            result = game_profile.collect_if_due(self, image, now=now)
            if isinstance(result, dict) and not result.get("skipped"):
                profile_touched = True
            if isinstance(result, dict) and result.get("collected"):
                self._say(f"[个人资料] 顺路同步完成（每 4 小时）：{result.get('summary') or ''}")
        except Exception as exc:  # noqa: BLE001 - 采集失败绝不影响正常收种
            profile_touched = True  # 可能已打开弹窗，仍需清理回花园
            _reraise_if_stopped(exc)
            self._say(f"[个人资料] 采集失败（忽略，不影响本轮收种）：{type(exc).__name__}: {exc}")
        finally:
            if profile_touched:
                BlueprintEngine._ensure_garden_after_side_task(self, "个人资料")
        # Gate 21L：个人资料完成后同窗口执行背包实时库存每日 1 次自动采集（异常隔离）
        backpack_touched = False
        try:
            from ..services import backpack_inventory

            bp_result = backpack_inventory.collect_if_due(self, image, now=now)
            if isinstance(bp_result, dict) and not bp_result.get("skipped"):
                backpack_touched = True
            if isinstance(bp_result, dict) and bp_result.get("collected"):
                self._say(f"[背包] 顺路校准完成：{bp_result.get('summary') or ''}")
        except Exception as exc:  # noqa: BLE001 - 背包采集失败绝不影响正常收种
            backpack_touched = True
            _reraise_if_stopped(exc)
            self._say(f"[背包] 采集失败（忽略，不影响本轮收种）：{type(exc).__name__}: {exc}")
        finally:
            if backpack_touched:
                BlueprintEngine._ensure_garden_after_side_task(self, "背包")

    def _ensure_garden_after_side_task(self, label: str = "支线") -> bool:
        """Gate 22A-v3：支线弹窗结束后强制关闭并确认回到自家花园。

        判定顺序：新一轮截图若已是花园 → 通过；否则优先点右上角 × 并复查；
        仍未退出则发送系统返回键（keyEvent Back）并再次复查。任何异常只记日志不抛出。
        """
        from ..services import game_profile

        def _looks_garden(frame: Any) -> bool:
            if frame is None:
                return False
            # 真机 FarmRunner：花园判定在 vision.is_garden_frame（需先归一化到 852×1920 BGR）
            vision = getattr(self.runner, "vision", None)
            checker = getattr(vision, "is_garden_frame", None)
            if callable(checker):
                try:
                    normalizer = getattr(vision, "bgr", None)
                    probe = normalizer(frame) if callable(normalizer) else frame
                    if bool(checker(probe)):
                        return True
                except Exception:  # noqa: BLE001 - 判定异常按未确认处理
                    pass
            # 兼容直接提供 is_garden_frame 的 runner / 测试替身
            checker = getattr(self.runner, "is_garden_frame", None)
            if callable(checker):
                try:
                    if bool(checker(frame)):
                        return True
                except Exception:  # noqa: BLE001 - 判定异常按未确认处理
                    pass
            return False

        def _shot() -> Any:
            try:
                return game_profile._engine_screenshot(self, self.runner)
            except Exception:  # noqa: BLE001
                return None

        for attempt in range(3):
            frame = _shot()
            if frame is None:
                return False
            if _looks_garden(frame):
                if attempt > 0:
                    self._say(f"[{label}] 已确认弹窗关闭并回到自家花园。")
                return True
            try:
                if attempt == 0:
                    # 优先点右上角 ×（个人资料与背包弹窗关闭按钮都在右上角同一区域）
                    game_profile._engine_click(self, self.runner, game_profile.PROFILE_CLOSE)
                    self._say(f"[{label}] 支线结束未见花园画面，优先点击右上角 × 尝试关闭弹窗。")
                else:
                    device = getattr(self.runner, "device", None)
                    sender = getattr(device, "_input", None)
                    if callable(sender):
                        sender("keyEvent", "Back")
                    self._say(f"[{label}] 点击 × 后仍未确认花园，发送系统返回键并复查。")
            except Exception as exc:  # noqa: BLE001 - 清理失败仅记录
                _reraise_if_stopped(exc)
                self._say(f"[{label}] 关闭弹窗动作失败（忽略）：{type(exc).__name__}: {exc}")
            try:
                waiter = getattr(self.runner, "wait", None)
                if callable(waiter):
                    waiter(0.8)
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
        frame = _shot()
        if _looks_garden(frame):
            self._say(f"[{label}] 已确认弹窗关闭并回到自家花园。")
            return True
        self._say(f"[{label}] 未能确认回到自家花园（已尽力关闭弹窗，后续主流程继续）。")
        return False

    def _backpack_truth_recheck(self, image: Any, now: float, *, reason: str) -> dict[str, Any]:
        """Gate 21M：保底接管前顺路扫背包刷新真值（异常隔离）。"""
        try:
            from ..services import backpack_inventory

            result = backpack_inventory.collect_now(self, image, now=now, reason=reason)
        except Exception as exc:  # noqa: BLE001 - 复核失败不影响主流程
            _reraise_if_stopped(exc)
            self._say(f"[背包] 保底接管前真值复核失败（忽略）：{type(exc).__name__}: {exc}")
            return {}
        if isinstance(result, dict) and result.get("collected"):
            self._say(f"[背包] 保底接管前真值复核完成：{result.get('summary') or ''}")
        return result if isinstance(result, dict) else {}

    def _plan_strategy_for_rows(self, rows: list[twin_scheduler.PlotTwin], now: float,
                                *, announce: bool = True, image: Any = None,
                                allow_backpack_recheck: bool = True) -> None:
        """Gate 21E/21M：读取 user_planting_policy 并生成当前空地的作物分配计划。"""
        uid = self._twin_uid or self._twin_uid_of(self.runner)
        if uid <= 0:
            self._strategy_plan = {}
            self._strategy_decision = None
            return
        try:
            from ..services import planting_policy

            # Gate 21M：库存触发低库存保底接管前，必须先顺路扫一次背包刷新真值
            frame = image if image is not None else getattr(self, "_twin_last_image", None)
            if (allow_backpack_recheck and frame is not None
                    and planting_policy.reserve_recheck_needed(uid)):
                self._backpack_truth_recheck(frame, now, reason="reserve_recheck")
            fallback = self._default_twin_crop_code()
            decision = planting_policy.decision_for_cycle(
                uid, fallback, plots=rows, now=now)
        except Exception as exc:  # noqa: BLE001 - 策略服务异常回退单作物兜底
            _reraise_if_stopped(exc)
            self._strategy_plan = {}
            self._strategy_decision = None
            if announce:
                self._say(f"[蓝图引擎] 策略规划回退单作物：{type(exc).__name__}: {exc}")
            return
        self._strategy_decision = decision
        self._strategy_plan = dict(decision.plot_crop_plan)
        if announce:
            self._say(f"[蓝图引擎] 策略规划（{decision.active_phase}）：{decision.summary_text}")
            # Gate 23A：低库存保底未接管时必须给出清晰跳过原因
            skip_reason = planting_strategy.reserve_skip_reason(decision)
            if skip_reason:
                self._say(f"[保底] 跳过接管：{skip_reason}")

    def _effective_twin_crop_plan(self) -> dict[int, str]:
        """策略计划 + runner 运行期显式覆盖（Gate 21C 测试/扩展接口）合并。"""
        merged = dict(getattr(self, "_strategy_plan", {}) or {})
        merged.update(self._twin_crop_plan())
        return merged

    def _auto_capture_twin_samples(self, image: Any, now: float, *,
                                   layout: Any = None,
                                   rows: list[twin_scheduler.PlotTwin] | None = None) -> None:
        """Gate 21D：非阻塞自动采样（三阶段花朵 + 主题标记），任何异常都不影响正常收种。"""
        uid = self._twin_uid_of(self.runner)
        if uid <= 0:
            return
        vision = getattr(self.runner, "vision", None)
        getter = getattr(vision, "bgr", None)
        if not callable(getter):
            return
        try:
            from ..services import digital_twin, twin_auto_sampler
            if not twin_auto_sampler._enabled():
                return
            frame = getter(image)
            if frame is None:
                return
            layout = layout or resolve_layout(self.runner, image)
            plots = rows if rows is not None else digital_twin.plot_twins(uid)
            crops = digital_twin.crop_catalog_map()
            theme_id = twin_auto_sampler.detect_garden_theme(frame, layout)
            try:
                overlay = bool(self._harvest_panel_open or self._seedbar_open(image))
            except Exception:  # noqa: BLE001 - 面板状态不可读时按净帧处理
                overlay = False
            result = twin_auto_sampler.capture_twin_crop_stages(
                frame, layout, plots, crops, theme_id, now,
                user_id=uid, overlay=overlay)
            if int(result.get("captured_count") or 0) > 0:
                names = "、".join(str((item.get("name") or item.get("id")))
                                 for item in result.get("captured", [])[:6])
                self._say(f"[数字孪生] 自动采样：主题 {theme_id} 下新增 "
                          f"{result.get('captured_count')} 条三阶段真值候选（{names}）。")
        except LookupError:
            return
        except Exception as exc:  # noqa: BLE001 - 采样异常隔离，绝不阻断收种
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 自动采样失败（忽略，不影响本轮收种）："
                      f"{type(exc).__name__}: {exc}")

    def _default_twin_crop_code(self) -> str:
        runner = self.runner
        explicit = str(getattr(runner, "crop_code", "") or "").strip().upper()
        if explicit:
            return explicit
        try:
            from ..services import digital_twin
            return digital_twin.resolve_crop_code(getattr(runner, "crop_name", ""))
        except Exception:  # noqa: BLE001 - 作物解析失败按未指定处理
            return ""

    def _twin_crop_plan(self) -> dict[int, str]:
        raw = getattr(self.runner, "plot_crop_plan", None)
        if callable(raw):
            try:
                raw = raw()
            except Exception:  # noqa: BLE001 - 配额映射读取失败按默认作物
                return {}
        if not isinstance(raw, dict):
            return {}
        plan: dict[int, str] = {}
        for key, value in raw.items():
            try:
                number = int(key)
            except (TypeError, ValueError):
                continue
            code = str(value or "").strip().upper()
            if 1 <= number <= CELL_COUNT and code:
                plan[number] = code
        return plan

    def _plan_twin(self, rows: list[twin_scheduler.PlotTwin], now: float,
                   crop_plan: dict[int, str] | None = None,
                   default_code: str | None = None) -> twin_scheduler.PlotActionPlan:
        return twin_scheduler.plan_plot_actions(
            rows, now,
            merge_window_sec=twin_scheduler.TWIN_MERGE_WINDOW_SECONDS,
            plot_crop_plan=(self._twin_crop_plan() if crop_plan is None else crop_plan),
            default_crop_code=(self._default_twin_crop_code()
                               if default_code is None else default_code),
        )

    def _blueprint_from_twin(self, rows: list[twin_scheduler.PlotTwin], layout: Any,
                             now: float) -> Blueprint:
        by_no = {int(row.plot_no): row for row in rows}
        cells: list[BlueprintCell] = []
        for index in range(CELL_COUNT):
            row, col = divmod(index, COLS)
            x, y = layout.point(row, col)
            twin = by_no.get(index + 1)
            state = "locked"
            crop = ""
            maturity: float | None = None
            if twin is not None and twin.is_unlocked and twin.state != "locked":
                crop = twin.crop_code
                if twin.state == "mature":
                    state, maturity = "mature", now
                elif twin.state == "growing":
                    if twin.mature_at is not None and float(twin.mature_at) <= now:
                        state, maturity = "mature", now
                    else:
                        state = "growing"
                        maturity = (float(twin.mature_at)
                                    if twin.mature_at is not None else None)
                elif twin.state == "empty":
                    state, crop = "empty", ""
                else:
                    state = "growing"
            cells.append(BlueprintCell(
                index=index, row=row, col=col,
                center=(int(round(x)), int(round(y))),
                state=state, crop=crop, maturity_at=maturity, confidence="receipt"))
        return Blueprint(cells=cells, identity=identity_of(self.runner),
                         updated_at=now, source="twin")

    @staticmethod
    def _set_blueprint_plot(blueprint: Blueprint, plot_no: int, state: str,
                            crop: str = "", maturity_at: float | None = None) -> None:
        index = int(plot_no) - 1
        if not 0 <= index < len(blueprint.cells):
            return
        cell = blueprint.cells[index]
        cell.state = state
        cell.crop = crop
        cell.maturity_at = maturity_at
        cell.confidence = "receipt"

    @staticmethod
    def _twin_unlocked_plot_nos(blueprint: Blueprint) -> list[int]:
        return sorted(int(cell.index + 1) for cell in blueprint.cells
                      if cell.state != "locked")

    def _twin_harvest_done_plots(self, blueprint: Blueprint, base_nos: list[int],
                                 total_taps: int) -> tuple[list[int], int]:
        """Gate 23A-fix：收获篮实际触摸次数可能大于台账 due_count（漂移补收）。

        返回 (应置空的地块编号, 台账登记外补收格数)。全部收完且触摸数达到已解锁格数时
        整盘置空；否则基础格 + 仅在实际触摸数超出基础格数时，按超出预算认领台账中仍标记
        mature/unknown 的额外格（其余触碰落在台账空地格上，收完仍为空地，不改台账）。
        """
        unlocked = self._twin_unlocked_plot_nos(blueprint)
        unlocked_set = set(unlocked)
        base = sorted({int(n) for n in base_nos if int(n) in unlocked_set})
        known = set(base)
        total = max(0, int(total_taps))
        if unlocked and total >= len(unlocked):
            extra = [n for n in unlocked if n not in known]
        else:
            extra_slots = max(0, total - len(base))
            extra = [n for n in unlocked
                     if n not in known and extra_slots > 0
                     and blueprint.cells[n - 1].state in ("mature", "unknown")][:extra_slots]
        done = sorted(known | set(extra))
        return done, max(0, total - len(base))

    def _twin_mark_harvest_drift(self, uid: int, drift_extra: int, total_taps: int,
                                 digital_twin: Any, now: float) -> None:
        if drift_extra <= 0:
            return
        self._say(f"[数字孪生] 收获台账漂移补收：本轮实际触摸收获 {total_taps} 格，"
                  f"超出到期台账 {drift_extra} 格，已置位 stock_dirty"
                  "（twin_harvest_drift）待背包校准。")
        try:
            digital_twin.mark_stock_dirty(uid, reason="twin_harvest_drift", now=int(now))
        except Exception as exc:  # noqa: BLE001 - 脏标记失败不阻塞后续播种
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 收获漂移 stock_dirty 置位失败（忽略）："
                      f"{type(exc).__name__}: {exc}")

    def _batch_align_hold(self, uid: int, rows: list[twin_scheduler.PlotTwin],
                          now: float) -> dict[str, Any] | None:
        """Gate 21H：读取策略，判定本轮有空地时是否停种等待下一批生长中地块成熟。"""
        try:
            from ..services import planting_policy

            policy = planting_policy.get_policy(uid)
        except Exception as exc:  # noqa: BLE001 - 策略读取失败按不等待处理
            _reraise_if_stopped(exc)
            return None
        try:
            decision = planting_strategy.batch_align_decision(policy, rows, now)
        except Exception:  # noqa: BLE001
            return None
        if decision.get("wait") and decision.get("wake_at") is not None:
            return decision
        return None

    def _run_twin_cycle(self, image: Any, rows: list[twin_scheduler.PlotTwin],
                        layout: Any, now: float) -> Any:
        from ..services import digital_twin
        uid = self._twin_uid
        crop_plan = self._effective_twin_crop_plan()
        default_code = self._default_twin_crop_code()
        plan = self._plan_twin(rows, now, crop_plan, default_code)
        self._twin_plan = plan
        blueprint = self._blueprint_from_twin(rows, layout, now)
        self.blueprint = blueprint
        self._twin_last_image = image
        self._twin_retry_after = None
        self._twin_batch_hold_at = None
        self._twin_skip_sow_cycle = False
        self._say(f"[数字孪生] 台账驱动调度：到期 {list(plan.due_plots)} / 空地 "
                  f"{list(plan.empty_plots)} / 待同步 {list(plan.unknown_plots)}，动作 {plan.action}。")
        # Gate 21N：用户手动点击「同步地块」→ 本轮进园强制执行同轮全盘逐格核对
        try:
            force_full_sync = bool(digital_twin.plots_needing_sync(uid))
        except Exception:  # noqa: BLE001 - 待同步标记读取失败按常规调度
            force_full_sync = False
        if plan.due_plots:
            image = self._twin_harvest(image, blueprint, list(plan.due_plots), rows, now,
                                       force_full_sync=force_full_sync)
            self._twin_last_image = image
        elif force_full_sync:
            unlocked_nos = [int(r.plot_no) for r in rows
                            if r.is_unlocked and r.state != "locked"]
            image = self._twin_full_reconcile(
                image, blueprint, unlocked_nos, rows, now, reason="manual_sync")
            self._twin_last_image = image
        else:
            self._note_twin_drift(False)
        try:
            fresh_rows = digital_twin.plot_twins(uid)
        except Exception:  # noqa: BLE001 - 回读失败沿用本轮内存行
            fresh_rows = rows
        fresh_now = self._now()
        # 收获后空地集合变化：按最新台账重新计算策略配额（静默，不重复刷策略日志）
        self._plan_strategy_for_rows(fresh_rows, fresh_now, announce=False)
        crop_plan = self._effective_twin_crop_plan()
        fresh_plan = self._plan_twin(fresh_rows, fresh_now, crop_plan, default_code)
        self._twin_plan = fresh_plan
        if (fresh_plan.empty_plots and not self._harvest_panel_open
                and not self._clicks_unresponsive
                and not getattr(self, "_twin_skip_sow_cycle", False)):
            hold = self._batch_align_hold(uid, fresh_rows, fresh_now)
            if hold is not None:
                self._twin_batch_hold_at = int(hold["wake_at"])
                batch_text = "、".join(str(no) for no in (hold.get("batch_plots") or ()))
                self._say(f"[数字孪生] 批次对齐：当前空地 {len(fresh_plan.empty_plots)} 格，"
                          f"生长中地块（{batch_text or '下一批'}）约 "
                          f"{float(hold.get('delta_min') or 0):.1f} 分钟后成熟"
                          f"（≤ 最大等待 {hold.get('max_wait_min')} 分钟），"
                          "本轮停种等待统一成熟后整批统一种植。")
            else:
                image = self._twin_sow(image, blueprint, list(fresh_plan.empty_plots),
                                       fresh_rows, crop_plan, default_code)
                self._twin_last_image = image
                # Gate 21H：补种后仍有空地（切花失败/未确认落种）→ 退避，杜绝 0 秒唤醒死循环
                try:
                    after_rows = digital_twin.plot_twins(uid)
                    after_empty = [int(r.plot_no) for r in after_rows
                                   if r.is_unlocked and r.state == "empty"]
                except Exception:  # noqa: BLE001
                    after_empty = [int(n) for n in fresh_plan.empty_plots]
                if after_empty:
                    if self._twin_retry_after is None:
                        self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
                    self._say(f"[数字孪生] 本轮补种后仍余 {len(after_empty)} 格空地"
                              f"（{', '.join(map(str, after_empty))}），已施加退避 "
                              f"{SOW_RETRY_BACKOFF_SECONDS} 秒后再试，严禁 0 秒唤醒。")
        override_at: int | None = None
        override_reason = ""
        if self._twin_batch_hold_at is not None:
            override_at, override_reason = self._twin_batch_hold_at, "批次对齐"
        elif self._twin_retry_after is not None:
            override_at, override_reason = self._twin_retry_after, "补种退避"
        self.save(blueprint)
        self._twin_schedule(uid, crop_plan, default_code,
                            plot_override_at=override_at, override_reason=override_reason)
        return image

    def _mark_seedbar_closed(self) -> None:
        """Gate 21H：两帧确认作物栏已收起 → 原子清零残留标记并记录确认态。"""
        self._seedbar_closed_confirmed = True
        self._seedbar_retained = False
        self._preset_seedbar_image = None

    def _foreground_is_star(self) -> bool:
        """Gate 21H：确认前台是否为鸿蒙星空独占（无法确认按否处理，绝不盲发 BACK）。"""
        bundle = str(getattr(farm_mod, "STAR_BUNDLE", "") or "")
        if not bundle:
            return False
        for owner in (self.runner, getattr(self.runner, "device", None)):
            getter = getattr(owner, "foreground_bundles", None) if owner is not None else None
            if callable(getter):
                try:
                    bundles = {str(item) for item in (getter() or ()) if item}
                except Exception as exc:  # noqa: BLE001 - 前台查询失败按未确认处理
                    _reraise_if_stopped(exc)
                    return False
                return bundles == {bundle}
        return False

    def _send_system_back(self) -> None:
        sender = getattr(self.runner, "garden_input", None)
        if callable(sender):
            sender((), "shell", "uitest", "uiInput", "keyEvent", "Back")

    def _force_close_residual_seedbar(self, image: Any) -> bool:
        """Gate 21G/21H：轮末收起残留作物栏（需前台确认 + 当前帧实见 + 关后复核前台）。"""
        if self._seedbar_closed_confirmed:
            self._seedbar_retained = False
            self._preset_seedbar_image = None
            self._say("[数字孪生] 本轮播种复查已两帧确认作物栏收起，原子清零残留标记并跳过轮末返回键。")
            return True
        if image is None:
            return True
        try:
            open_now = bool(self._seedbar_open(image) or self._seedbar_still_open(image))
        except Exception as exc:  # noqa: BLE001
            _reraise_if_stopped(exc)
            open_now = bool(self._seedbar_open(image))
        if not open_now:
            self._seedbar_retained = False
            self._preset_seedbar_image = None
            return True
        if not self._foreground_is_star():
            self._say("[数字孪生] 未确认鸿蒙星空独占前台，跳过轮末返回键动作（杜绝误退元服务）。")
            self._seedbar_retained = False
            self._preset_seedbar_image = None
            return False
        self._say("[数字孪生] 轮末检测到作物栏仍打开，发送系统返回键强制收起并复核。")
        closed = False
        closer = getattr(self.runner, "dismiss_overlay_no_grid", None)
        for attempt in range(2):
            try:
                if callable(closer):
                    closed = bool(closer(image, max_tries=1))
                else:
                    self._send_system_back()
                    self.runner.wait(0.8)
                    closed = False
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 轮末关闭作物栏异常（已中止重试）：{type(exc).__name__}: {exc}")
                break
            try:
                fresh = self._fresh(image)
            except Exception:  # noqa: BLE001
                fresh = image
            if not self._foreground_is_star():
                self._say(f"[数字孪生] 第 {attempt + 1} 次关闭后检测到鸿蒙星空不在前台，"
                          "立即中止重试（杜绝盲发 BACK 退出元服务）。")
                closed = False
                break
            try:
                still = bool(self._seedbar_open(fresh) or self._seedbar_still_open(fresh))
            except Exception:  # noqa: BLE001
                still = True
            image = fresh
            closed = bool(closed and not still)
            if closed or not still:
                closed = True
                break
        self._seedbar_retained = False
        self._preset_seedbar_image = None
        self._say("[数字孪生] 轮末作物栏已收起。" if closed
                  else "[数字孪生] 轮末作物栏关闭仍未确认，保留标记待下轮复核。")
        return closed

    def _twin_drift_streak(self) -> int:
        try:
            return int(getattr(self.runner, "_twin_drift_streak", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _note_twin_drift(self, occurred: bool, *, anchor_no: int = 0,
                         rows: Any = None, blueprint: Any = None,
                         now: float = 0.0) -> int:
        """Gate 21G：记录连续漂移轮数；连续 2 轮漂移时把其余过期 mature 降级为 unknown。"""
        runner = self.runner
        if not occurred:
            try:
                runner._twin_drift_streak = 0
            except Exception:  # noqa: BLE001
                pass
            return 0
        streak = self._twin_drift_streak() + 1
        try:
            runner._twin_drift_streak = streak
        except Exception:  # noqa: BLE001
            pass
        if streak >= 2 and rows is not None:
            try:
                from ..services import digital_twin
                result = digital_twin.downgrade_stale_mature_plots(
                    self._twin_uid, exclude=(anchor_no,), now=int(now or self._now()))
                targets = [int(n) for n in (result.get("plots") or [])]
                if targets:
                    if blueprint is not None:
                        for number in targets:
                            self._set_blueprint_plot(blueprint, number, "growing", "", None)
                    self._say(f"[数字孪生] 连续 {streak} 轮漂移（预期成熟实际未成熟），"
                              f"其余未核验的过期 mature 格已统一降级为 unknown 触发整盘重对齐"
                              f"（{len(targets)} 格：{', '.join(map(str, targets))}）。")
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 连续漂移降级台账失败（忽略）：{type(exc).__name__}: {exc}")
        return streak

    def _twin_harvest(self, image: Any, blueprint: Blueprint, due_nos: list[int],
                      rows: list[twin_scheduler.PlotTwin], now: float, *,
                      force_full_sync: bool = False) -> Any:
        from ..services import digital_twin
        uid = self._twin_uid
        alive = [no for no in due_nos if (no - 1) not in self._dead_cells]
        if not alive:
            return image
        if force_full_sync:
            # Gate 21N：手动同步地块优先走同轮全盘逐格核对（含本轮到期格）
            unlocked_nos = [int(cell.index + 1) for cell in blueprint.cells
                            if cell.state != "locked"]
            return self._twin_full_reconcile(
                image, blueprint, unlocked_nos, rows, now, reason="manual_sync")
        anchor_no = alive[0]
        anchor = blueprint.cells[anchor_no - 1]
        self.runner.phase = "harvest"
        self._click(anchor.center)
        state, response, basket = self._read_response(anchor.index)
        now = self._now()
        if state == "mature":
            self._harvest_confirmed = True
            self._note_twin_drift(False)
            point = self.runner.safe_batch_harvest_point(response, basket)
            if point is None:
                self._say("[数字孪生] 未确认底部收获篮安全坐标，本轮不批量收获。")
                return response
            count = len(alive)
            unlocked_total = max(1, len(self._twin_unlocked_plot_nos(blueprint)))
            # Gate 23A-fix：收获篮只要仍开着就说明地里还有成熟作物，安全上限放宽到已解锁总格数，
            # 绝不按台账 due_count（如 3 格）硬停手留下其余成熟花。
            total, closed, reason, closing_image = self._harvest_until_panel_closes(
                point, max(count, unlocked_total), burst_taps=count)
            self.harvested += total
            if not closed:
                self._harvest_panel_open = True
                self._say(f"[数字孪生] 收获篮在 {total} 次触摸后仍未关闭（{reason}，"
                          f"安全上限 {max(count, unlocked_total)} 次），"
                          "保留台账待下轮重试，不切播种。")
                return closing_image or response
            self._recent_harvested = total
            base = alive[:max(1, min(total, count))] if total > 0 else []
            done, drift_extra = (self._twin_harvest_done_plots(blueprint, base, total)
                                 if base else ([], 0))
            if done:
                result = digital_twin.mark_plots_harvested(
                    uid, done, now=int(now),
                    backpack_recheck=lambda: self._backpack_truth_recheck(
                        image, now, reason="reserve_reentry"))
                for number in done:
                    self._set_blueprint_plot(blueprint, number, "empty", "", None)
                by_crop = result.get("harvested_by_crop") or {}
                detail = "、".join(f"{code}×{qty}" for code, qty in sorted(by_crop.items()))
                self._say(f"[数字孪生] 精准收获 {len(done)} 格（{', '.join(map(str, done))}），"
                          f"累计 {result.get('harvested_total', 0)} 棵已累加 crop_catalog"
                          f"（{detail or '无作物编码'}），台账原子置为空地。")
                self._twin_mark_harvest_drift(uid, drift_extra, total, digital_twin, now)
                # Gate 21L：低库存保底临时接管状态机——达标即恢复用户原策略并写清晰运行日志
                override_result = result.get("reserve_override") or {}
                if override_result.get("restored"):
                    mode_label = override_result.get("original_mode_label") or ""
                    self._say(f"[数字孪生] 低库存保底达标：已退出临时保底补种，"
                              f"自动恢复原策略「{mode_label or override_result.get('original_mode', '')}」。")
                elif override_result.get("entered"):
                    self._say(f"[数字孪生] 低库存保底触发：临时切换为单作物补种"
                              f"「{override_result.get('crop_name', '')}」（达标后自动恢复原策略）。")
            return closing_image or response
        if state == "growing":
            row = next((item for item in rows if item.plot_no == anchor_no), None)
            remaining = self._last_remaining()
            frame = response if response is not None else image
            popup = self._twin_read_popup_crop(frame)
            if len(due_nos) >= 3:
                # Gate 21N：同批 ≥3 格到期且首格实际未成熟 → 首中尾探针 + 必要时同轮全盘核对
                return self._twin_two_level_reconcile(
                    frame, blueprint, alive, rows, anchor_no, state="growing",
                    remaining=remaining, frame=frame, now=now,
                    anchor_popup=popup)
            grow = int(row.grow_minutes) if row is not None and row.grow_minutes else 0
            fallback = max(1, grow or int(self._default_minutes() or 0))
            mature_at = (now + remaining if remaining is not None
                         else now + fallback * 60)
            row_code = str(getattr(row, "crop_code", "") or "") if row is not None else ""
            final_code = row_code
            if popup:
                popup_code = (str(popup.get("crop_code") or "")
                              if popup.get("accepted") else "")
                if popup_code:
                    self._twin_autounlock_crop(popup_code, source="地块弹窗", now=now)
                    final_code = popup_code
                drift_result: dict[str, Any] = {}
                try:
                    drift_result = digital_twin.reconcile_plot_scan(
                        uid, [{"plot_no": anchor_no, "state": "growing",
                               "crop_code": final_code,
                               "mature_at": int(round(mature_at)),
                               "popup_crop": popup}],
                        now=int(now), data_source="ocr_synced",
                        dirty_reason="plot_drift_popup") or {}
                except Exception as exc:  # noqa: BLE001 - 写库失败退回旧自愈入口
                    _reraise_if_stopped(exc)
                    self._say(f"[数字孪生] 弹窗花名同步台账失败（回退旧自愈）："
                              f"{type(exc).__name__}: {exc}")
                    drift_result = {}
                self._twin_log_popup_diagnostics(drift_result)
                final_code = str((drift_result.get("crop_codes") or {}).get(anchor_no)
                                 or final_code)
                if not drift_result:
                    digital_twin.mark_plot_drift(
                        uid, anchor_no, state="growing",
                        crop_code=(row_code or None),
                        mature_at=int(round(mature_at)), data_source="ocr_synced",
                        now=int(now))
            else:
                digital_twin.mark_plot_drift(
                    uid, anchor_no, state="growing",
                    crop_code=(row.crop_code if row is not None else None),
                    mature_at=int(round(mature_at)), data_source="ocr_synced",
                    now=int(now))
            self._set_blueprint_plot(
                blueprint, anchor_no, "growing", final_code, mature_at)
            remaining_text = "未知（按作物周期估算）" if remaining is None else f"{int(remaining)} 秒"
            self._say(f"[数字孪生] 漂移自愈：第 {anchor_no} 号地块实际未成熟（剩余 {remaining_text}），"
                      "修正该格台账为 growing。")
            self._note_twin_drift(True, anchor_no=anchor_no, rows=rows,
                                  blueprint=blueprint, now=now)
            self._close_panel(frame)
            return frame
        if state == "empty":
            frame = response if response is not None else image
            # Gate 21N：首位抽查为空地（作物栏已打开）沿用漂移批量补种：
            # 同一轮把同批全部到期格 + 空地一次性连播到作物栏自动收起，同样不反复进园
            digital_twin.mark_plot_drift(
                uid, anchor_no, state="empty", crop_code="", planted_at=None,
                mature_at=None, data_source="ocr_synced", now=int(now))
            self._set_blueprint_plot(blueprint, anchor_no, "empty", "", None)
            self._preset_seedbar_image = None
            self._seedbar_retained = True
            self._say(f"[数字孪生] 漂移自愈：第 {anchor_no} 号地块实际为空地（作物栏已打开），"
                      "按当前策略整盘对齐批量补种（不再单格空转）。")
            self._note_twin_drift(True, anchor_no=anchor_no, rows=rows,
                                  blueprint=blueprint, now=now)
            return self._twin_drift_sow(frame, blueprint, anchor_no, alive, rows, now)
        self._say(f"[数字孪生] 到期格 {anchor_no} 点击回执未确认（state={state}），保留台账待下轮重试。")
        self._close_panel(response if response is not None else image)
        return response if response is not None else image

    def _twin_mature_from_remaining(self, plot_no: int, row: Any,
                                    remaining: float | None, *, now: float) -> float:
        if remaining is not None:
            return float(now) + float(remaining)
        grow = int(getattr(row, "grow_minutes", 0) or 0) if row is not None else 0
        fallback = max(1, grow or int(self._default_minutes() or 0))
        return float(now) + fallback * 60.0

    def _twin_probe_one(self, blueprint: Blueprint, plot_no: int,
                        rows_by_no: dict[int, Any], *, now: float) -> dict[str, Any]:
        """Gate 21N：点击单个地块格位并读取真实回执（不写库，结果交调用方汇总）。"""
        number = int(plot_no)
        cell = blueprint.cells[number - 1]
        self.runner.phase = "harvest"
        self._click(cell.center)
        try:
            state, response, basket = self.runner.read_plot_response()
        except Exception as exc:  # noqa: BLE001 - 仅单格未确认可容错，其余上抛
            if self._is_plot_unconfirmed(exc):
                return {"state": "unconfirmed", "plot_no": number, "remaining": None,
                        "mature_at": None, "crop_code": "", "frame": None,
                        "basket": None, "now": now,
                        "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
            _reraise_if_stopped(exc)
            raise
        row = rows_by_no.get(number)
        crop_code = str(getattr(row, "crop_code", "") or "")
        remaining = self._last_remaining() if state == "growing" else None
        mature_at = (self._twin_mature_from_remaining(number, row, remaining, now=now)
                     if state == "growing" else None)
        frame = response if response is not None else self._fresh()
        popup: dict[str, Any] = {}
        if state in ("growing", "mature") and frame is not None:
            popup = self._twin_read_popup_crop(frame)
            if popup.get("accepted") and popup.get("crop_code"):
                crop_code = str(popup["crop_code"])
                self._twin_autounlock_crop(crop_code, source="地块弹窗", now=now)
        if state == "empty":
            crop_code = ""
        return {"state": state, "plot_no": number, "remaining": remaining,
                "mature_at": mature_at, "crop_code": crop_code, "frame": frame,
                "basket": basket, "now": now, "popup": popup}

    def _twin_two_level_reconcile(self, image: Any, blueprint: Blueprint,
                                  alive: list[int], rows: list[twin_scheduler.PlotTwin],
                                  anchor_no: int, *, state: str,
                                  remaining: float | None, frame: Any,
                                  now: float,
                                  anchor_popup: dict[str, Any] | None = None) -> Any:
        """Gate 21N/23B 两级人为介入自愈。

        第一级：同批 >=3 格到期且首格未成熟 → 同轮抽查首/尾/中 2~3 个探针格；
        探针全为 growing 且成熟时刻极差 <=90 秒 → 判定整批人为重种，一次性原子更新
        该批全部剩余地块并置位 stock_dirty=manual_batch_replant（Gate 23B：同步套用
        弹窗识别的合法花名，一致时整批原子更新 crop_code + maturity_at）。
        第二级：探针差异 >90 秒 / 出现成熟或空地 → 同轮保持前台顺序遍历全部待确认格，
        逐格写回真实状态后原子落库，再执行成熟收获与空地补种。
        """
        from ..services import digital_twin
        uid = self._twin_uid
        rows_by_no = {int(row.plot_no): row for row in rows}
        anchor_row = rows_by_no.get(int(anchor_no))
        anchor_crop = str(getattr(anchor_row, "crop_code", "") or "")
        cur_frame = frame if frame is not None else image
        known: dict[int, dict[str, Any]] = {}
        anchor_mature = (self._twin_mature_from_remaining(
            anchor_no, anchor_row, remaining, now=now) if state == "growing" else None)
        known[int(anchor_no)] = {
            "state": state, "plot_no": int(anchor_no), "remaining": remaining,
            "mature_at": anchor_mature, "crop_code": anchor_crop,
            "frame": cur_frame, "basket": None, "now": now,
            "popup": dict(anchor_popup or {}),
        }
        # 首格实际未成熟 / 空地：先关闭当前面板，再同轮抽查同批最后一格（>=6 格补中间格）
        self._close_panel(cur_frame)
        probes: list[int] = []
        if len(alive) >= 2:
            probes.append(int(alive[-1]))
        if len(alive) >= 6:
            mid = int(alive[len(alive) // 2])
            if mid != int(anchor_no) and mid not in probes:
                probes.append(mid)
        probe_abort = False
        for probe_no in probes:
            if probe_no == int(anchor_no) or probe_no in known:
                continue
            if (probe_no - 1) in self._dead_cells:
                continue
            res = self._twin_probe_one(blueprint, probe_no, rows_by_no, now=self._now())
            known[probe_no] = res
            if res["state"] == "unconfirmed":
                probe_abort = True
                self._say(f"[数字孪生] 首中尾探针第 {probe_no} 号地块点击回执未确认，"
                          "改走同轮全盘逐格核对。")
                break
            cur_frame = res.get("frame") or cur_frame
            self._close_panel(cur_frame)
            if res["state"] in ("mature", "empty"):
                # 探针出现成熟/空地 → 局部/混种人为介入，进入第二级全盘核对
                break
        probe_nos = sorted(known.keys())
        probed = [known[no] for no in probe_nos
                  if known[no].get("state") in ("growing", "mature", "empty", "unconfirmed")]
        all_growing = (not probe_abort and len(probed) >= 2 and all(
            item.get("state") == "growing" and item.get("mature_at") is not None
            for item in probed))
        if all_growing:
            maturities = [float(item["mature_at"]) for item in probed]
            spread = max(maturities) - min(maturities)
            if spread <= 90.0:
                batch_mature = max(maturities)
                # Gate 23B：汇总弹窗花名（锚点优先）；探针识别结果不一致视为混种，不批量套用
                popup_obs = [(no, known[no].get("popup")) for no in probe_nos
                             if isinstance(known[no].get("popup"), dict)
                             and known[no].get("popup")]
                accepted_popups = [(no, popup) for no, popup in popup_obs
                                   if popup.get("accepted") and popup.get("crop_code")]
                batch_popup: dict[str, Any] = {}
                if accepted_popups:
                    codes = {str(popup.get("crop_code") or "").upper()
                             for _no, popup in accepted_popups}
                    anchor_popup = known[int(anchor_no)].get("popup") or {}
                    if len(codes) == 1:
                        if (anchor_popup.get("accepted")
                                and str(anchor_popup.get("crop_code") or "").upper() in codes):
                            batch_popup = dict(anchor_popup)
                        else:
                            batch_popup = dict(accepted_popups[0][1])
                    else:
                        batch_popup = {
                            "accepted": False, "reason": "mixed_crops",
                            "text": "、".join(sorted(codes)), "name": "",
                            "crop_code": "", "confidence": 0.0,
                        }
                elif popup_obs:
                    batch_popup = dict(popup_obs[0][1])
                batch_popup_code = (
                    str(batch_popup.get("crop_code") or "").upper()
                    if batch_popup.get("accepted") else "")
                if batch_popup_code:
                    self._twin_autounlock_crop(batch_popup_code, source="地块弹窗",
                                               now=self._now())
                items = []
                for number in alive:
                    row = rows_by_no.get(int(number))
                    code = batch_popup_code or str(getattr(row, "crop_code", "") or anchor_crop)
                    items.append({"plot_no": int(number), "crop_code": code})
                result: dict[str, Any] = {}
                try:
                    result = digital_twin.reconcile_batch_replant(
                        uid, items, mature_at=int(round(batch_mature)),
                        now=int(self._now()), dirty_reason="manual_batch_replant",
                        popup_crop=batch_popup or None) or {}
                    total = int(result.get("total", len(items)))
                except Exception as exc:  # noqa: BLE001 - 写库失败不中断本轮，如实记录
                    _reraise_if_stopped(exc)
                    self._say(f"[数字孪生] 整批人为重种台账写回失败：{type(exc).__name__}: {exc}")
                    total = 0
                self._twin_log_popup_diagnostics(result)
                final_batch_code = (str(result.get("crop_code") or "")
                                    or batch_popup_code or anchor_crop)
                for number in alive:
                    self._set_blueprint_plot(
                        blueprint, int(number), "growing", final_batch_code, batch_mature)
                self._note_twin_drift(False)
                probe_text = "、".join(str(no) for no in probe_nos)
                batch_text = "、".join(str(no) for no in alive)
                self._say(
                    f"[数字孪生] 同批整批人为重种自愈：探针格 {probe_text} 均为未成熟，"
                    f"推算成熟时刻极差 {spread:.0f} 秒（≤90 秒），一次性将同批剩余 {total} 格"
                    f"（{batch_text}）原子更新为 growing（作物 {final_batch_code or '未识别'}），"
                    f"统一成熟时刻 {int(round(batch_mature))}，"
                    "已置位库存待校准（manual_batch_replant）。")
                return cur_frame
        # 第二级：同轮全盘逐格核对（复用 probe 已知结果，不重复点击）
        return self._twin_full_reconcile(
            cur_frame, blueprint, [int(no) for no in alive], rows, now,
            reason="mixed_intervention", prechecked=known,
            dirty_reason="manual_full_scan")

    def _twin_full_reconcile(self, image: Any, blueprint: Blueprint,
                             plot_nos: list[int], rows: list[twin_scheduler.PlotTwin],
                             now: float, *, reason: str = "manual_full_scan",
                             prechecked: dict[int, dict[str, Any]] | None = None,
                             dirty_reason: str = "manual_full_scan") -> Any:
        """Gate 21N 第二级：同轮保持前台顺序遍历待确认地块，逐格点击写回真实状态。"""
        from ..services import digital_twin
        uid = self._twin_uid
        rows_by_no = {int(row.plot_no): row for row in rows}
        known = dict(prechecked or {})
        candidates: list[int] = []
        for raw in plot_nos:
            try:
                number = int(raw)
            except (TypeError, ValueError):
                continue
            if not 1 <= number <= len(blueprint.cells):
                continue
            if blueprint.cells[number - 1].state == "locked":
                continue
            if number not in candidates:
                candidates.append(number)
        candidates.sort()
        results: dict[int, dict[str, Any]] = {}
        confirmed_ready: list[int] = []
        confirmed_empty: list[int] = []
        unconfirmed: list[int] = []
        consecutive = 0
        total_clicks = 0
        aborted = False
        cur_frame = image
        for number in candidates:
            pre = known.get(number)
            if pre and pre.get("state") in ("growing", "mature", "empty"):
                res = pre
            else:
                total_clicks += 1
                res = self._twin_probe_one(blueprint, number, rows_by_no, now=self._now())
                if res["state"] == "unconfirmed":
                    consecutive += 1
                    unconfirmed.append(number)
                    self._say(
                        f"[数字孪生] 全盘核对第 {number} 号地块点击回执未确认"
                        f"（连续 {consecutive}/3），记录跳过并继续下一格。")
                    if consecutive >= 3:
                        self._say("[数字孪生] 全盘核对连续 3 格无法确认点击回执，"
                                  "中止本轮全盘核对并走恢复（已核对结果先落库）。")
                        aborted = True
                        break
                    continue
                consecutive = 0
                cur_frame = res.get("frame") or cur_frame
                self._close_panel(cur_frame)
            if res.get("state") == "growing":
                results[number] = res
            elif res.get("state") == "mature":
                results[number] = res
                confirmed_ready.append(number)
            elif res.get("state") == "empty":
                results[number] = res
                confirmed_empty.append(number)
        updates: list[dict[str, Any]] = []
        for number in sorted(results):
            res = results[number]
            entry: dict[str, Any] = {
                "plot_no": number, "state": res["state"],
                "crop_code": res.get("crop_code") or "",
            }
            if isinstance(res.get("popup"), dict) and res.get("popup"):
                entry["popup_crop"] = res["popup"]
            if res.get("mature_at") is not None:
                entry["mature_at"] = int(round(float(res["mature_at"])))
            updates.append(entry)
        scan_result: dict[str, Any] = {}
        if updates:
            try:
                scan_result = digital_twin.reconcile_plot_scan(
                    uid, updates, now=int(self._now()), dirty_reason=dirty_reason) or {}
            except Exception as exc:  # noqa: BLE001 - 写库失败仅记录，不阻塞后续
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 全盘核对结果写回台账失败：{type(exc).__name__}: {exc}")
        self._twin_log_popup_diagnostics(scan_result)
        final_codes = scan_result.get("crop_codes") or {}
        for number in sorted(results):
            res = results[number]
            code_for_plot = str(final_codes.get(number) or res.get("crop_code") or "")
            if res["state"] == "growing":
                self._set_blueprint_plot(
                    blueprint, number, "growing", code_for_plot, res.get("mature_at"))
            elif res["state"] == "mature":
                self._set_blueprint_plot(
                    blueprint, number, "mature", code_for_plot, res.get("mature_at"))
            elif res["state"] == "empty":
                self._set_blueprint_plot(blueprint, number, "empty", "", None)
        grown_n = sum(1 for item in results.values() if item["state"] == "growing")
        label = ("用户手动同步地块触发全盘核对" if reason == "manual_sync"
                 else "同轮全盘逐格核对")
        detail = "、".join(map(str, sorted(results))) or "无"
        self._say(
            f"[数字孪生] {label}：逐格核对 {len(candidates)} 格（实际点击 {total_clicks} 次，"
            f"未成熟 {grown_n} / 成熟 {len(confirmed_ready)} / 空地 {len(confirmed_empty)} / "
            f"未确认 {len(unconfirmed)}），已一次性原子写回台账（{detail}）"
            + ("并置位库存待校准。" if updates else "。"))
        if aborted:
            self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
            self._clicks_unresponsive = True
            return cur_frame
        if confirmed_ready:
            cur_frame = self._twin_harvest_ready_batch(
                cur_frame, blueprint, confirmed_ready, rows, self._now())
        return cur_frame

    def _twin_harvest_ready_batch(self, image: Any, blueprint: Blueprint,
                                  ready_nos: list[int],
                                  rows: list[twin_scheduler.PlotTwin],
                                  now: float) -> Any:
        """Gate 21N：同轮全盘核对确认的成熟地块合并批量收获并原子置空台账。"""
        from ..services import digital_twin
        uid = self._twin_uid
        ready = sorted({int(no) for no in ready_nos
                        if 1 <= int(no) <= len(blueprint.cells)})
        if not ready:
            return image
        anchor_no = ready[0]
        anchor = blueprint.cells[anchor_no - 1]
        self.runner.phase = "harvest"
        self._click(anchor.center)
        try:
            state, response, basket = self.runner.read_plot_response()
        except Exception as exc:  # noqa: BLE001 - 重开收获篮失败保留下轮
            if not self._is_plot_unconfirmed(exc):
                _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 全盘核对后重开第 {anchor_no} 号成熟地块失败"
                      f"（{type(exc).__name__}），保留成熟台账待下轮。")
            return image
        frame = response if response is not None else self._fresh(image)
        if state != "mature":
            self._say(f"[数字孪生] 全盘核对后重开第 {anchor_no} 号地块回执为 {state}，"
                      "保留成熟台账待下轮。")
            self._close_panel(frame)
            return frame
        self._harvest_confirmed = True
        point = self.runner.safe_batch_harvest_point(response, basket)
        if point is None:
            self._say("[数字孪生] 未确认底部收获篮安全坐标，本轮不批量收获成熟格。")
            self._close_panel(frame)
            return frame
        count = len(ready)
        unlocked_total = max(1, len(self._twin_unlocked_plot_nos(blueprint)))
        total, closed, reason, closing = self._harvest_until_panel_closes(
            point, max(count, unlocked_total), burst_taps=count)
        self.harvested += total
        if not closed:
            self._harvest_panel_open = True
            self._say(f"[数字孪生] 同轮核对后收获篮在 {total} 次触摸后仍未关闭（{reason}，"
                      f"安全上限 {max(count, unlocked_total)} 次），"
                      "保留台账待下轮重试，不切播种。")
            return closing or frame
        self._recent_harvested = total
        base = ready[:max(1, min(total, count))] if total > 0 else []
        done, drift_extra = (self._twin_harvest_done_plots(blueprint, base, total)
                             if base else ([], 0))
        if done:
            now_ts = int(self._now())
            try:
                result = digital_twin.mark_plots_harvested(uid, done, now=now_ts)
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 全盘核对后收获台账写回失败：{type(exc).__name__}: {exc}")
                result = {"harvested_total": len(done), "harvested_by_crop": {}}
            for number in done:
                self._set_blueprint_plot(blueprint, number, "empty", "", None)
            by_crop = result.get("harvested_by_crop") or {}
            detail = "、".join(f"{code}×{qty}" for code, qty in sorted(by_crop.items()))
            self._say(f"[数字孪生] 全盘核对后精准收获 {len(done)} 格"
                      f"（{', '.join(map(str, done))}），累计 "
                      f"{result.get('harvested_total', 0)} 棵已累加 crop_catalog"
                      f"（{detail or '无作物编码'}），台账原子置为空地。")
            self._twin_mark_harvest_drift(uid, drift_extra, total, digital_twin, self._now())
        return closing or frame

    def _reconcile_batch_siblings(self, uid: int, digital_twin: Any,
                                  anchor_no: int, rows: Any, blueprint: Blueprint,
                                  anchor_row: Any, *, mature_at: float | None,
                                  now: float) -> None:
        """Gate 21H：单格失配时快速校准同批次关联地块（避免逐格空转/卡死）。"""
        try:
            batch = digital_twin.reconcile_batch_growing(
                uid, anchor_no, rows,
                mature_at=(int(round(mature_at)) if mature_at is not None else None),
                now=int(now))
        except Exception as exc:  # noqa: BLE001
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 同批关联地块校准失败（忽略）：{type(exc).__name__}: {exc}")
            return
        targets = [int(n) for n in (batch.get("plots") or [])]
        if not targets:
            return
        crop_code = str(getattr(anchor_row, "crop_code", "") or "") if anchor_row is not None else ""
        if batch.get("mode") == "growing" and mature_at is not None:
            for number in targets:
                self._set_blueprint_plot(blueprint, number, "growing", crop_code, mature_at)
            self._say(f"[数字孪生] 同批关联地块快速校准：第 {', '.join(map(str, targets))} 号"
                      f" 共 {batch.get('total', len(targets))} 格同步为生长中"
                      f"（成熟时刻 {int(round(mature_at))}）。")
        else:
            for number in targets:
                self._set_blueprint_plot(blueprint, number, "unknown", crop_code, None)
            self._say(f"[数字孪生] 同批关联地块标记待复核：第 {', '.join(map(str, targets))} 号"
                      f" 共 {batch.get('total', len(targets))} 格降级为 unknown，待真实画面重对齐。")

    def _twin_drift_sow(self, frame: Any, blueprint: Blueprint, anchor_no: int,
                        alive: list[int], rows: list[twin_scheduler.PlotTwin],
                        now: float) -> Any:
        """Gate 21G：漂移自愈命中空地（作物栏已开）→ 按当前策略整盘批量补种。

        - 同批单作物：复用已打开作物栏连续批量 + 单下安全补尾直到作物栏自动收起，
          把实际落种格统一写回同一成熟时刻；
        - 多作物混种：按策略分组依次精准点完本组并切花续种，全部完成后由轮末兜底收栏。
        """
        from ..services import digital_twin
        uid = self._twin_uid
        unlocked_nos = sorted(int(cell.index + 1) for cell in blueprint.cells
                              if cell.state != "locked")
        unlocked_total = max(1, len(unlocked_nos))
        candidates: list[int] = []
        for number in [int(anchor_no), *[int(n) for n in alive
                                         if int(n) != int(anchor_no)]]:
            if number in unlocked_nos and number not in candidates:
                candidates.append(number)
        for cell in blueprint.cells:
            number = int(cell.index + 1)
            if (cell.state == "empty" and number in unlocked_nos
                    and number not in candidates):
                candidates.append(number)
        if not candidates:
            return frame
        ledger_all_empty = bool(rows) and all(
            (not getattr(row, "is_unlocked", True))
            or str(getattr(row, "state", "")) == "empty"
            for row in rows)
        # 合成 rows 把候选格视为空地后再跑一次策略规划，得到逐格作物分组（含低库存保底）
        synthetic: list[twin_scheduler.PlotTwin] = []
        candidate_set = set(candidates)
        for row in rows:
            number = int(row.plot_no)
            if number in candidate_set:
                synthetic.append(twin_scheduler.PlotTwin(
                    plot_no=number, row=int(row.row), col=int(row.col),
                    is_unlocked=True, state="empty", crop_code="",
                    grow_minutes=int(row.grow_minutes or 0), planted_at=None,
                    mature_at=None, data_source="ocr_synced"))
            elif row.is_unlocked and row.state != "locked":
                synthetic.append(row)
        plan_map: dict[int, str] = {}
        try:
            from ..services import planting_policy
            fallback = self._default_twin_crop_code()
            decision = planting_policy.decision_for_cycle(
                uid, fallback, plots=synthetic, now=now)
            plan_map = {int(k): str(v or "").strip().upper()
                        for k, v in decision.plot_crop_plan.items()}
        except Exception as exc:  # noqa: BLE001 - 策略不可用时按默认作物整盘同种
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 漂移批量补种策略规划失败（按默认作物兜底）："
                      f"{type(exc).__name__}: {exc}")
        default_code = self._default_twin_crop_code()
        groups: dict[str, list[int]] = {}
        for number in candidates:
            code = str(plan_map.get(number) or default_code or "").strip().upper()
            groups.setdefault(code, []).append(number)
        single_group = len(groups) <= 1

        image = frame
        planted_items: list[dict[str, Any]] = []
        planted_nos: list[int] = []
        planted_grow: dict[int, int] = {}
        total_sent = 0
        still_open = bool(self._seedbar_open(image) or self._seedbar_still_open(image))
        t_end = float(now)
        for code in sorted(groups, key=lambda item: min(groups[item])):
            nos = groups[code]
            if self._clicks_unresponsive or not nos or not still_open:
                break
            pos, image = self._seed_position_for_crop(code, image)
            if pos is None:
                continue
            if single_group:
                est = len(candidates)
                sent, closed = self._sow_until_panel_closes(
                    pos, est, max(unlocked_total, est),
                    burst_taps=min(len(nos), unlocked_total),
                    capacity=unlocked_total)
            else:
                est = len(nos)
                sent, closed = self._sow_until_panel_closes(
                    pos, est, est, burst_taps=est, capacity=est)
            total_sent += sent
            take = min(sent, len(nos))
            planted_nos.extend(nos[:take])
            t_end = self._now()
            grow_minutes = int(digital_twin.crop_grow_minutes(code) or 0)
            if grow_minutes <= 0:
                grow_minutes = max(1, int(self._default_minutes() or 0))
            mature_at = int(round(t_end + grow_minutes * 60))
            for number in nos[:take]:
                planted_items.append({
                    "plot_no": number, "crop_code": code,
                    "planted_at": int(t_end), "mature_at": mature_at,
                })
                planted_grow[int(number)] = grow_minutes
            image = self._fresh(image)
            still_open = bool(self._seedbar_open(image) or self._seedbar_still_open(image))
            if not still_open:
                break
        # Gate 23A-fix：台账并非全部已确认空地时，作物栏一收起禁止直接假定整盘落种成功，
        # 抽查 1 格末尾/非首格地块（收获篮 / 倒计时周期 / 不一致对账）后再决定是否写回台账。
        if (planted_items and not still_open and len(candidates) > 1
                and not ledger_all_empty):
            probe_no = next((int(n) for n in reversed(unlocked_nos)
                             if int(n) != int(anchor_no)), int(unlocked_nos[-1]))
            self.runner.phase = "inspect"
            probe_state = "unconfirmed"
            probe_response = None
            probe_basket = None
            try:
                self._click(blueprint.cells[probe_no - 1].center)
                probe_state, probe_response, probe_basket = self._read_response(probe_no - 1)
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
                probe_state = "unconfirmed"
                self._say(f"[数字孪生] 漂移补种抽查第 {probe_no} 号地块点击回执异常"
                          f"（{type(exc).__name__}: {str(exc)[:80]}），不写回整盘落种。")
            probe_image = probe_response if probe_response is not None else self._fresh(image)
            # Gate 23B：抽查弹窗花名（仅 growing / mature 气泡有花名；未支持 OCR 时为空 dict）
            probe_popup = (self._twin_read_popup_crop(
                probe_response if probe_response is not None else probe_image)
                if probe_state in ("growing", "mature") else {})
            if probe_state == "mature":
                self._harvest_confirmed = True
                point = self.runner.safe_batch_harvest_point(probe_response, probe_basket)
                if point is None:
                    self._harvest_panel_open = True
                    self._preset_seedbar_image = None
                    self._seedbar_retained = False
                    self._say(f"[数字孪生] 漂移补种抽查第 {probe_no} 号地块弹出收获篮但未确认安全坐标，"
                              "不写回整盘落种，本轮安全退出待下轮。")
                    return probe_image
                h_total, h_closed, h_reason, h_image = self._harvest_until_panel_closes(
                    point, unlocked_total, burst_taps=1)
                self.harvested += h_total
                if not h_closed:
                    self._harvest_panel_open = True
                    self._preset_seedbar_image = None
                    self._seedbar_retained = False
                    self._say(f"[数字孪生] 漂移补种抽查第 {probe_no} 号地块仍有未收成熟格，"
                              f"续收在 {h_total} 次触摸后仍未关闭（{h_reason}），"
                              "不写回整盘落种，本轮安全退出。")
                    return h_image or probe_image
                self._recent_harvested = h_total
                done_h, drift_h = self._twin_harvest_done_plots(
                    blueprint, [probe_no], h_total)
                try:
                    digital_twin.mark_plots_harvested(uid, done_h, now=int(self._now()))
                except Exception as exc:  # noqa: BLE001
                    _reraise_if_stopped(exc)
                    self._say(f"[数字孪生] 漂移补种抽查后续收台账写回失败："
                              f"{type(exc).__name__}: {exc}")
                for number in done_h:
                    self._set_blueprint_plot(blueprint, number, "empty", "", None)
                self._twin_mark_harvest_drift(
                    uid, max(drift_h, 1), h_total, digital_twin, self._now())
                self._preset_seedbar_image = None
                self._seedbar_retained = False
                self._say(f"[数字孪生] 漂移补种抽查第 {probe_no} 号地块仍弹出收获篮："
                          f"实际还有未收成熟作物，立即续收 {h_total} 次并置空 {len(done_h)} 格台账；"
                          f"本次不写回整盘落种（拒绝谎报播种 {len(planted_nos)} 格），同轮继续补种新空地。")
                return h_image or probe_image
            if probe_state == "growing":
                remaining = self._last_remaining()
                grow_minutes = int(planted_grow.get(int(probe_no), 0) or 0)
                if grow_minutes <= 0:
                    code_for_probe = next(
                        (str(item["crop_code"]) for item in reversed(planted_items)
                         if int(item["plot_no"]) == int(probe_no)), "")
                    grow_minutes = int(digital_twin.crop_grow_minutes(code_for_probe) or 0)
                if grow_minutes <= 0:
                    grow_minutes = max(1, int(self._default_minutes() or 0))
                expected = grow_minutes * 60
                self._close_panel(probe_image)
                probe_image = self._fresh(probe_image)
                if remaining is not None and abs(float(remaining) - expected) <= 120:
                    self._say(f"[数字孪生] 漂移补种抽查第 {probe_no} 号地块：倒计时剩余 "
                              f"{int(remaining)} 秒与刚种作物周期 {expected} 秒一致"
                              "（误差 ≤120 秒），确认整盘已同步落种并写入台账。")
                    image = probe_image
                else:
                    remaining_text = "未知" if remaining is None else f"{int(remaining)} 秒"
                    self._say(f"[数字孪生] 漂移补种抽查第 {probe_no} 号地块倒计时不一致"
                              f"（剩余 {remaining_text}，预期 {expected}±120 秒）：不写回整盘落种，"
                              "立即触发本轮 reconcile_plot_scan 核对台账。")
                    self._reconcile_drift_spot_mismatch(
                        uid, digital_twin, blueprint, probe_no, "growing",
                        remaining=remaining, now=self._now(), popup=probe_popup)
                    self._preset_seedbar_image = None
                    self._seedbar_retained = False
                    return probe_image
            else:
                if probe_state == "empty":
                    self._close_panel(probe_image)
                    probe_image = self._fresh(probe_image)
                self._say(f"[数字孪生] 漂移补种抽查第 {probe_no} 号地块回执为 {probe_state}，"
                          "无法确认整盘落种，不谎报播种格数；立即触发本轮 reconcile_plot_scan 核对台账。")
                self._reconcile_drift_spot_mismatch(
                    uid, digital_twin, blueprint, probe_no, probe_state,
                    remaining=self._last_remaining(), now=self._now(),
                    popup=probe_popup if probe_state in ("growing", "mature") else {})
                self._preset_seedbar_image = None
                self._seedbar_retained = False
                return probe_image
        unplanted = [int(n) for n in candidates if int(n) not in set(planted_nos)]
        if unplanted:
            self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
            self._say(f"[数字孪生] 漂移补种后仍有 {len(unplanted)} 格未确认落种"
                      f"（{', '.join(map(str, unplanted))}），退避 {SOW_RETRY_BACKOFF_SECONDS} 秒后再试。")
        if planted_items:
            self.planted += len({int(item["plot_no"]) for item in planted_items})
            try:
                digital_twin.mark_plots_planted(
                    uid, planted_items, now=int(t_end), data_source="server_planted")
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 漂移批量补种台账写回失败：{type(exc).__name__}: {exc}")
            for item in planted_items:
                self._set_blueprint_plot(
                    blueprint, int(item["plot_no"]), "growing",
                    str(item["crop_code"]), float(item["mature_at"]))
        # 未落种的同批疑似空地：修正为空地，避免下轮继续按过期 mature 重试
        leftover = [int(n) for n in alive if int(n) not in planted_nos]
        for number in leftover:
            if number == int(anchor_no) or number not in unlocked_nos:
                continue
            self._set_blueprint_plot(blueprint, number, "empty", "", None)
            try:
                digital_twin.mark_plot_drift(
                    uid, number, state="empty", crop_code="", planted_at=None,
                    mature_at=None, data_source="ocr_synced", now=int(self._now()))
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
        detail = "、".join(map(str, planted_nos)) or "无"
        self._say(f"[数字孪生] 漂移自愈批量补种：连续补种 {total_sent} 下，实际落种 "
                  f"{len(planted_nos)} 格（{detail}），统一成熟时刻已原子写回台账；"
                  f"作物栏{'已自动收起' if not still_open else '仍打开，等待轮末强制收起'}。")
        self._preset_seedbar_image = image if still_open else None
        self._seedbar_retained = still_open
        return image

    def _reconcile_drift_spot_mismatch(self, uid: int, digital_twin: Any,
                                       blueprint: Blueprint, probe_no: int,
                                       probe_state: str, *, remaining: float | None,
                                       now: float,
                                       popup: dict[str, Any] | None = None) -> None:
        """Gate 23A-fix/23B：漂移补种抽查不一致 → 本轮 reconcile_plot_scan 对账 + 短退避，不谎报整盘落种。"""
        item: dict[str, Any] = {}
        popup_obs = popup if isinstance(popup, dict) else {}
        if probe_state in ("growing", "mature", "empty"):
            item = {"plot_no": int(probe_no), "state": probe_state}
            if probe_state == "empty":
                item["crop_code"] = ""
            else:
                if popup_obs.get("accepted") and popup_obs.get("crop_code"):
                    item["crop_code"] = str(popup_obs["crop_code"])
                    self._twin_autounlock_crop(item["crop_code"], source="地块弹窗", now=now)
                if popup_obs:
                    item["popup_crop"] = popup_obs
            if probe_state == "growing" and remaining is not None:
                item["mature_at"] = int(round(float(now) + float(remaining)))
        try:
            if item:
                scan_result = digital_twin.reconcile_plot_scan(
                    uid, [item], now=int(now), data_source="ocr_synced",
                    dirty_reason="twin_drift_spot_mismatch") or {}
                self._twin_log_popup_diagnostics(scan_result)
                final_code = str((scan_result.get("crop_codes") or {}).get(int(probe_no))
                                 or "")
                self._set_blueprint_plot(
                    blueprint, int(probe_no), probe_state,
                    "" if probe_state != "growing" else (
                        final_code or str(blueprint.cells[int(probe_no) - 1].crop or "")),
                    float(item["mature_at"]) if item.get("mature_at") is not None else None)
            else:
                digital_twin.mark_stock_dirty(
                    uid, reason="twin_drift_spot_mismatch", now=int(now))
        except Exception as exc:  # noqa: BLE001
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 漂移补种抽查对账写回失败（忽略）："
                      f"{type(exc).__name__}: {exc}")
        self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
        self._twin_skip_sow_cycle = True
        self._say(f"[数字孪生] 已调用 reconcile_plot_scan 核对抽查格 {probe_no} 并短退避 "
                  f"{SOW_RETRY_BACKOFF_SECONDS} 秒，严禁进入 60 分钟休眠。")

    def _seed_position_for_crop(self, crop_code: str, image: Any) -> tuple[Any, Any]:
        """Gate 21H：按目标作物编码定位并点选作物栏图标（复用 select_plot_crop 切花接口）。"""
        wanted = str(crop_code or "").strip().upper()
        hook = getattr(self.runner, "select_plot_crop", None)
        if callable(hook):
            try:
                result = hook(wanted, image)
            except Exception as exc:  # noqa: BLE001 - 混种切换失败只跳过该组并退避
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 混种切花异常：目标作物 {wanted or '默认'} 定位失败"
                          f"（{type(exc).__name__}: {exc}），跳过该组并退避 "
                          f"{SOW_RETRY_BACKOFF_SECONDS} 秒。")
                self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
                return None, image
            if isinstance(result, tuple) and len(result) == 2:
                first, second = result
                frame = second if second is not None else image
                if isinstance(first, (tuple, list)) and len(first) >= 2:
                    return first, frame
                if first is None:
                    self._say(f"[数字孪生] 混种切花失败：目标作物 {wanted or '默认'} 未在作物栏定位到，"
                              f"跳过该组并退避 {SOW_RETRY_BACKOFF_SECONDS} 秒。")
                    self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
                    return None, frame
            elif result is not None:
                return result, image
            else:
                self._say(f"[数字孪生] 混种切花失败：目标作物 {wanted or '默认'} 未在作物栏定位到，"
                          f"跳过该组并退避 {SOW_RETRY_BACKOFF_SECONDS} 秒。")
                self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
                return None, image
        current = str(getattr(self.runner, "crop_code", "") or "").strip().upper()
        if not current:
            try:
                from ..services import digital_twin
                current = digital_twin.resolve_crop_code(
                    getattr(self.runner, "crop_name", ""))
            except Exception:  # noqa: BLE001
                current = ""
        if wanted and current and wanted != current:
            self._say(f"[数字孪生] 目标作物 {wanted} 与当前预选 {current} 不一致，"
                      "且未提供可用的混种切花接口，跳过该组并退避。")
            self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
            return None, image
        pos, image = self._seed_position(image)
        if pos is None:
            self._say(f"[数字孪生] 目标作物 {wanted or current or '默认'} 预选种子未确认，"
                      f"跳过该组并退避 {SOW_RETRY_BACKOFF_SECONDS} 秒。")
            self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
        return pos, image

    def _twin_sow(self, image: Any, blueprint: Blueprint, empty_nos: list[int],
                  rows: list[twin_scheduler.PlotTwin], crop_plan: dict[int, str],
                  default_code: str) -> Any:
        from ..services import digital_twin
        uid = self._twin_uid
        remaining = {int(no) for no in empty_nos
                     if 0 < int(no) <= len(blueprint.cells)
                     and blueprint.cells[int(no) - 1].state == "empty"}
        if not remaining:
            return image
        opened = self._seedbar_open(image)
        if not opened and self._preset_seedbar_image is not None:
            candidate = self._preset_seedbar_image
            self._preset_seedbar_image = None
            if candidate is not None:
                image = candidate
                opened = self._seedbar_open(image)
        attempts = 0
        while not opened and attempts < 4 and remaining:
            attempts += 1
            anchor_no = min(remaining)
            anchor = blueprint.cells[anchor_no - 1]
            self.runner.phase = "sow"
            try:
                self._click(anchor.center)
                self.runner.wait(0.8)
                image = self._fresh(image)
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 点击空地打开作物栏失败：{type(exc).__name__}: {exc}")
                return image
            if self._seedbar_open(image):
                opened = True
                break
            try:
                state, response, basket = self._read_response(anchor.index)
            except Exception as exc:  # noqa: BLE001
                _reraise_if_stopped(exc)
                self._say(f"[数字孪生] 空地点击回执读取异常：{type(exc).__name__}: {exc}")
                return image
            if state == "empty" or self._seedbar_open(response):
                image = response if response is not None else image
                opened = True
                break
            if state == "growing":
                remaining.discard(anchor_no)
                now = self._now()
                row = next((item for item in rows if item.plot_no == anchor_no), None)
                grow = int(row.grow_minutes) if row is not None and row.grow_minutes else 0
                remaining_sec = self._last_remaining()
                fallback = max(1, grow or int(self._default_minutes() or 0))
                mature_at = (now + remaining_sec if remaining_sec is not None
                             else now + fallback * 60)
                popup = self._twin_read_popup_crop(
                    response if response is not None else image)
                row_code = str(getattr(row, "crop_code", "") or "") if row is not None else ""
                final_code = row_code
                if popup:
                    popup_code = (str(popup.get("crop_code") or "")
                                  if popup.get("accepted") else "")
                    if popup_code:
                        self._twin_autounlock_crop(popup_code, source="地块弹窗", now=now)
                        final_code = popup_code
                    drift_result: dict[str, Any] = {}
                    try:
                        drift_result = digital_twin.reconcile_plot_scan(
                            uid, [{"plot_no": anchor_no, "state": "growing",
                                   "crop_code": final_code,
                                   "mature_at": int(round(mature_at)),
                                   "popup_crop": popup}],
                            now=int(now), data_source="ocr_synced",
                            dirty_reason="plot_drift_popup") or {}
                    except Exception as exc:  # noqa: BLE001
                        _reraise_if_stopped(exc)
                        self._say(f"[数字孪生] 空地选点弹窗花名同步台账失败（回退旧自愈）："
                                  f"{type(exc).__name__}: {exc}")
                        drift_result = {}
                    self._twin_log_popup_diagnostics(drift_result)
                    final_code = str((drift_result.get("crop_codes") or {}).get(anchor_no)
                                     or final_code)
                    if not drift_result:
                        digital_twin.mark_plot_drift(
                            uid, anchor_no, state="growing",
                            crop_code=(row_code or None),
                            mature_at=int(round(mature_at)), data_source="ocr_synced",
                            now=int(now))
                else:
                    digital_twin.mark_plot_drift(
                        uid, anchor_no, state="growing",
                        crop_code=(row.crop_code if row is not None else None),
                        mature_at=int(round(mature_at)), data_source="ocr_synced",
                        now=int(now))
                self._set_blueprint_plot(
                    blueprint, anchor_no, "growing", final_code, mature_at)
                remaining_text = ("未知（按作物周期估算）" if remaining_sec is None
                                  else f"{int(remaining_sec)} 秒")
                self._say(f"[数字孪生] 漂移自愈：空地选点第 {anchor_no} 号地块实际未成熟"
                          f"（剩余 {remaining_text}），仅修正该格台账并移出空地队列、关闭倒计时。")
                self._note_twin_drift(True, anchor_no=anchor_no, rows=rows,
                                      blueprint=blueprint, now=now)
                self._reconcile_batch_siblings(
                    uid, digital_twin, anchor_no, rows, blueprint, row,
                    mature_at=mature_at, now=now)
                self._close_panel(response if response is not None else image)
                image = self._fresh(image)
                if not remaining:
                    return image
                continue
            if state == "mature":
                # Gate 21H：预期空地实际已成熟 → 立即收获并置空，再点击该格重开作物栏补种
                now = self._now()
                self._harvest_confirmed = True
                point = self.runner.safe_batch_harvest_point(response, basket)
                if point is None:
                    self._say(f"[数字孪生] 空地选点第 {anchor_no} 号地块命中收获篮但未确认安全坐标，"
                              "关闭面板待下轮精准收获。")
                    self._close_panel(response if response is not None else image)
                    return self._fresh(image)
                unlocked_total = max(1, sum(
                    1 for cell in blueprint.cells if cell.state != "locked"))
                total, closed_h, reason_h, closing_h = self._harvest_until_panel_closes(
                    point, unlocked_total, burst_taps=1)
                self.harvested += total
                if not closed_h:
                    self._harvest_panel_open = True
                    self._say(f"[数字孪生] 空地选点第 {anchor_no} 号地块实际已成熟，但收获篮在 {total} 次"
                              f"触摸后仍未关闭（{reason_h}，安全上限 {unlocked_total} 次），本轮先安全退出。")
                    return closing_h or response if response is not None else image
                self._recent_harvested = total
                done_h, drift_h = self._twin_harvest_done_plots(blueprint, [anchor_no], total)
                try:
                    digital_twin.mark_plots_harvested(uid, done_h or [anchor_no], now=int(now))
                except Exception as exc:  # noqa: BLE001
                    _reraise_if_stopped(exc)
                    self._say(f"[数字孪生] 成熟纠偏写回台账失败（忽略）：{type(exc).__name__}: {exc}")
                for number in (done_h or [anchor_no]):
                    self._set_blueprint_plot(blueprint, number, "empty", "", None)
                self._twin_mark_harvest_drift(uid, drift_h, total, digital_twin, now)
                self._say(f"[数字孪生] 漂移自愈：空地选点第 {anchor_no} 号地块实际已成熟（收获篮已打开），"
                          f"立即收获 {total} 次并置空，随后重开作物栏继续补种。")
                image = closing_h or response if response is not None else image
                image = self._fresh(image)
                if self._seedbar_open(image):
                    opened = True
                    break
                continue
            self._say(f"[数字孪生] 空地选点未确认回执（state={state}），改试下一个候选。")
            image = self._fresh(image)
        if not opened:
            self._say("[数字孪生] 未确认作物栏已打开，本轮不播种。")
            self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
            return image
        groups: dict[str, list[int]] = {}
        for number in sorted(remaining):
            code = str(crop_plan.get(number) or default_code or "").strip().upper()
            groups.setdefault(code, []).append(number)
        unlocked_total = max(1, sum(1 for cell in blueprint.cells if cell.state != "locked"))
        single_group = len(groups) <= 1
        still_open = bool(self._seedbar_open(image) or self._seedbar_still_open(image))
        for code in sorted(groups):
            nos = groups[code]
            if self._clicks_unresponsive:
                break
            pos, image = self._seed_position_for_crop(code, image)
            if pos is None:
                if not self._seedbar_open(image):
                    still_open = False
                    break
                continue
            if single_group:
                # Gate 21G：单作物整盘批量 → 安全补尾上限放到真实已解锁格数，
                # 允许作物栏多出空地时逐下试探直到自动收起。
                sent, closed = self._sow_until_panel_closes(
                    pos, len(nos), unlocked_total,
                    burst_taps=len(nos), capacity=unlocked_total)
            else:
                # Gate 21H：混种按作物分组依次精准补种本组格数，作物栏保持打开供下一组切花续种
                sent, closed = self._sow_until_panel_closes(
                    pos, len(nos), len(nos), burst_taps=len(nos), capacity=len(nos))
            self.planted += sent
            if sent > 0:
                planted_nos = nos[:min(sent, len(nos))]
                t_sow_end = self._now()
                grow_minutes = int(digital_twin.crop_grow_minutes(code) or 0)
                if grow_minutes <= 0:
                    grow_minutes = max(1, int(self._default_minutes() or 0))
                mature_at = int(round(t_sow_end + grow_minutes * 60))
                items = [{
                    "plot_no": number,
                    "crop_code": code,
                    "planted_at": int(t_sow_end),
                    "mature_at": mature_at,
                } for number in planted_nos]
                digital_twin.mark_plots_planted(
                    uid, items, now=int(t_sow_end), data_source="server_planted")
                for number in planted_nos:
                    self._set_blueprint_plot(blueprint, number, "growing", code, mature_at)
                detail = "、".join(str(number) for number in planted_nos)
                self._say(f"[数字孪生] 精准补种 {len(planted_nos)} 格（{detail}，作物 "
                          f"{code or '默认'}，{grow_minutes} 分钟），成熟时刻 {mature_at} 已原子写回台账"
                          "（无需 OCR 读秒）。")
            else:
                self._twin_retry_after = int(self._now() + SOW_RETRY_BACKOFF_SECONDS)
                self._say(f"[数字孪生] 作物 {code or '默认'} 补种未确认落种，"
                          f"退避 {SOW_RETRY_BACKOFF_SECONDS} 秒后重试。")
            image = self._fresh(image)
            still_open = bool(self._seedbar_open(image) or self._seedbar_still_open(image))
            if single_group and (closed or not still_open):
                still_open = False
                break
            if not single_group and not still_open:
                # Gate 21H：多作物混种继续尝试下一组切花；真实作物栏已收起时切花接口会失败并退避
                continue
        self._seedbar_retained = still_open
        self._preset_seedbar_image = image if still_open else None
        return image

    def _twin_schedule(self, uid: int, crop_plan: dict[int, str],
                       default_code: str, *, plot_override_at: int | None = None,
                       override_reason: str = "") -> None:
        from ..services import digital_twin
        try:
            rows = digital_twin.plot_twins(uid)
        except Exception:  # noqa: BLE001 - 回读失败按无未来唤醒处理
            rows = []
        now = self._now()
        plan = self._plan_twin(rows, now, crop_plan, default_code)
        self._twin_plan = plan
        plot_wake = plan.next_wakeup_at
        if plot_override_at is not None:
            try:
                override_value = float(plot_override_at)
            except (TypeError, ValueError):
                override_value = None
            if override_value is not None and (plot_wake is None or override_value >= now):
                # Gate 21H：批次对齐 / 补种退避时刻覆盖「有瞬时空地」的立即唤醒
                plot_wake = int(round(override_value))
        orders = getattr(self.runner, "orders", None)
        order_wake = getattr(orders, "_twin_wake_wall", None) if orders is not None else None
        if order_wake is None:
            order_wake = getattr(self.runner, "order_twin_wake_at", None)
        wake_at, reason = twin_scheduler.unified_wakeup_at(
            plot_wake, order_wake, now=now)
        try:
            self.runner.observed_maturity_at = (float(wake_at) if wake_at is not None else None)
        except Exception:  # noqa: BLE001
            pass
        remaining = max(0.0, float(wake_at) - now) if wake_at is not None else None
        try:
            self.runner._blueprint_remaining_seconds = remaining
        except Exception:  # noqa: BLE001
            pass
        if wake_at is None:
            self._say("[数字孪生] 下一轮唤醒：暂无未成熟倒计时与订单到期时间。")
            return
        reason_text = {"plot": "地块孪生", "order": "订单孪生"}.get(reason, reason)
        if reason == "plot" and override_reason:
            reason_text = override_reason
        self._say(f"[数字孪生] 下一轮唤醒：约 {int(remaining)} 秒后（统一取最早：{reason_text}；"
                  f"plot={plot_wake} / order={order_wake}）。")

    def _bootstrap_twin_from_blueprint(self, blueprint: Blueprint, now: float) -> None:
        """Gate 21C：真实用户首轮视觉观测落台账（只填充未确定格，避免覆盖已有台账）。"""
        uid = self._twin_uid_of(self.runner)
        if uid <= 0:
            return
        try:
            from ..services import digital_twin
            rows = digital_twin.plot_twins(uid)
            if twin_scheduler.complete_for_dispatch(rows):
                return
            by_no = {row.plot_no: row for row in rows}
            default_code = self._default_twin_crop_code()
            grow_default = max(1, int(self._default_minutes() or 0))
            items: list[dict[str, Any]] = []
            for cell in blueprint.cells:
                plot_no = cell.index + 1
                row = by_no.get(plot_no)
                if row is not None and row.is_unlocked and row.state != "unknown":
                    continue
                if cell.state == "locked":
                    items.append({"plot_no": plot_no, "state": "locked",
                                  "crop_code": "", "data_source": "unknown"})
                    continue
                if cell.state == "empty":
                    items.append({"plot_no": plot_no, "state": "empty",
                                  "crop_code": "", "data_source": "ocr_synced"})
                    continue
                code = default_code
                grow = int(digital_twin.crop_grow_minutes(code) or 0) or grow_default
                if cell.state == "mature":
                    items.append({"plot_no": plot_no, "state": "mature",
                                  "crop_code": code, "planted_at": int(now - grow * 60),
                                  "mature_at": int(now), "data_source": "ocr_synced"})
                    continue
                maturity = (float(cell.maturity_at) if cell.maturity_at is not None
                            else float(now) + grow * 60)
                items.append({
                    "plot_no": plot_no, "state": "growing", "crop_code": code,
                    "planted_at": int(max(0, maturity - grow * 60)),
                    "mature_at": int(round(maturity)),
                    "data_source": ("ocr_synced" if cell.maturity_at is not None
                                    else "server_planted"),
                })
            if items:
                result = digital_twin.sync_plot_states(uid, items, now=int(now))
                self._say(f"[数字孪生] 首轮视觉观测已写入地块台账 {result.get('updated_total', 0)} 格"
                          "（仅填充未确定格）。")
        except Exception as exc:  # noqa: BLE001 - 台账回写失败不影响种植主流程
            _reraise_if_stopped(exc)
            self._say(f"[数字孪生] 首轮台账回写失败（忽略）：{type(exc).__name__}: {exc}")

    def _stage4_needed(self, blueprint: Blueprint) -> bool:
        now = self._now()
        return any(cell.state == "growing"
                   and (cell.maturity_at is None or cell.maturity_at <= now)
                   for cell in blueprint.cells)

    def _max_taps(self, blueprint: Blueprint) -> int:
        """Gate 20D：安全硬上限 = 已解锁格数（默认 20），防面板卡死无限连点。"""
        if getattr(self, "max_taps", None) is not None:
            try:
                return max(1, int(self.max_taps))
            except (TypeError, ValueError):
                pass
        unlocked = sum(1 for cell in blueprint.cells if cell.state != "locked")
        return max(1, unlocked)

    def _harvest_plan(self, blueprint: Blueprint, image: Any = None) -> tuple[int, int]:
        """Gate 20E/Hotfix：满盘到期/全熟场景返回 (burst_taps, max_taps)。

        当前无已知未过期的未来 growing 格（全熟或到期/未知倒计时）→ 满盘一次性连收；
        Gate 20E-Hotfix：若当前帧本地视觉明确识别出 >=2 格纯裸土空地（用户已手动先收几株），
        首轮连点收窄为 max(HARVEST_SAFE_CHUNK, unlocked - bare_empty)，避免盲打多点误触面板；
        正常满花（bare_empty <= 1）仍一把 unlocked 连收，补尾硬上限 unlocked+4。
        存在已知未过期 growing（明确混批）→ 保持 HARVEST_SAFE_CHUNK=6 安全分段。
        """
        unlocked = sum(1 for cell in blueprint.cells if cell.state != "locked")
        if unlocked <= 0:
            return 0, self._max_taps(blueprint)
        now = self._now()
        future_growing = [cell for cell in blueprint.by_state("growing")
                          if cell.maturity_at is not None and cell.maturity_at > now]
        if future_growing:
            return 0, self._max_taps(blueprint)
        empty_cells = [cell for cell in blueprint.cells if cell.state == "empty"]
        bare_empty = 0
        if image is not None and empty_cells:
            features = self._empty_features(image, empty_cells)
            bare_empty = sum(1 for cell in empty_cells
                             if _strong_empty(features.get(cell.index)))
        elif empty_cells:
            bare_empty = len(empty_cells)
        burst_taps = unlocked
        if bare_empty >= 2:
            burst_taps = max(HARVEST_SAFE_CHUNK, unlocked - bare_empty)
        if getattr(self, "max_taps", None) is not None:
            return burst_taps, self._max_taps(blueprint)
        return burst_taps, unlocked + BURST_EXTRA_TAPS

    @staticmethod
    def _is_plot_unconfirmed(exc: BaseException) -> bool:
        return any(cls.__name__ == "PlotResponseUnconfirmed" for cls in type(exc).__mro__)

    def _phone_click_point(self, point: Any) -> tuple[int, int]:
        """把 VIRTUAL(852×1920) 坐标换算为设备屏幕坐标（供日志核对落点）。"""
        fn = getattr(self.runner, "phone_point", None)
        if callable(fn):
            try:
                mapped = fn(point)
                if mapped is not None and len(mapped) >= 2:
                    return (int(mapped[0]), int(mapped[1]))
            except Exception:  # noqa: BLE001
                pass
        try:
            return (int(point[0]), int(point[1]))
        except Exception:  # noqa: BLE001
            return (0, 0)

    def _crown_representative(self, image: Any, cells: list[BlueprintCell]) -> BlueprintCell:
        """Gate 20D-Hotfix：视觉群代表格优先选 (crown_area_ratio, crop_ratio) 最高的格子。"""
        if len(cells) <= 1:
            return cells[0]
        features = self._empty_features(image, cells)

        def score(cell: BlueprintCell):
            feature = features.get(cell.index) or {}
            crown = self._feature_value(feature, "crown_area_ratio")
            crop = max(crown, self._feature_value(feature, "plant_fraction"),
                       self._feature_value(feature, "bright_fraction"),
                       self._feature_value(feature, "red_fraction"))
            edge = self._feature_value(feature, "edge_density")
            return (crown, crop, edge, -cell.index)

        return max(cells, key=score)

    def _clear_expired_maturity(self, blueprint: Blueprint) -> int:
        """Gate 20B-Hotfix：把 growing 格里 maturity_at <= now 的过期僵尸值清空。"""
        now = self._now()
        cleared = 0
        for cell in blueprint.cells:
            if (cell.state == "growing" and cell.maturity_at is not None
                    and cell.maturity_at <= now):
                cell.maturity_at = None
                cleared += 1
        if cleared:
            self._say(f"清理过期倒计时：{cleared} 格 maturity_at <= now 已清空"
                      f"（不再用僵尸值调度，下一轮重新读秒）。")
        return cleared

    # ---------------------------------------------------------------- Stage 2：收获
    def harvest_mature(self, image: Any, blueprint: Blueprint, *,
                       group_ids: list[int] | None = None,
                       target_cells: list[BlueprintCell] | None = None,
                       confirmed: tuple[Any, Any] | None = None) -> Any:
        """Stage 2：收获成熟子批（Gate 20D：以收获篮消失为唯一完成信号）。

        一旦任意成熟代表格点击确认收获篮已打开，忽略视觉猜测的成熟格数，
        以 HARVEST_SAFE_CHUNK=6 分段连点直到收获篮从画面消失（硬上限 max_taps=已解锁格数）；
        收获篮消失后再同步蓝图（全盘 100% 收清直接全标空地，部分收清按最新画面重跑 19ms 感知）。
        """
        scope = set(group_ids) if group_ids is not None else None
        pool = list(target_cells) if target_cells is not None else blueprint.by_state("mature")
        mature_all = [cell for cell in pool if cell.state == "mature"
                      and (scope is None or cell.group_id in scope)]
        groups: list[int] = []
        for cell in mature_all:
            if cell.group_id not in groups:
                groups.append(cell.group_id)
        for group_id in groups:
            targets = [cell for cell in mature_all if cell.group_id == group_id]
            alive = [cell for cell in targets if cell.index not in self._dead_cells]
            if not alive:
                continue
            rep = self._crown_representative(image, alive)
            if confirmed is not None and group_id == groups[0]:
                response, basket = confirmed
                state = "mature"
            else:
                self.runner.phase = "harvest"
                self._click(rep.center)
                state, response, basket = self._read_response(rep.index)
            now = self._now()
            if state == "mature":
                self._harvest_confirmed = True
                point = self.runner.safe_batch_harvest_point(response, basket)
                if point is None:
                    self._say("未确认底部收获篮安全坐标，跳过批量收获，避免误触铲除确认。")
                    return response
                burst_taps, max_taps = self._harvest_plan(blueprint)
                total, closed, reason, closing_image = self._harvest_until_panel_closes(
                    point, max_taps, burst_taps=burst_taps)
                self.harvested += total
                if not closed:
                    self._harvest_panel_open = True
                    self._say(f"收获篮在 {total} 次触摸后仍未关闭（{reason}），"
                              f"本轮安全退出收获：不关闭收获篮、不切去播种（硬上限 {max_taps} 次）。")
                    return closing_image or response
                self._recent_harvested = total
                self._sync_after_harvest(closing_image or response, blueprint, total)
                return closing_image or response
            if state == "growing":
                remaining = self._last_remaining()
                maturity = None if remaining is None else now + remaining
                corrected = 0
                for cell in targets:
                    cell.state = "growing"
                    cell.maturity_at = maturity
                    cell.confidence = "receipt"
                    corrected += 1
                remaining_text = "未知" if remaining is None else f"{int(remaining)} 秒"
                self._receipt_groups.add(group_id)
                self._say(f"成熟校验命中倒计时面板：第 {rep.index + 1} 格实际未成熟，"
                          f"该群 {corrected} 格修正为未成熟（剩余 {remaining_text}），不误收获。")
                self._close_panel(response)
                continue
            self._say(f"成熟校验未得到收获/倒计时回执（state={state}），本轮不批量收获。")
            self._close_panel(response)
            return response
        return image

    def _basket_open_state(self, image: Any):
        """返回 True（收获篮仍在画面）/ False（已消失）/ None（无检测能力）。"""
        vision = getattr(self.runner, "vision", None)
        detector = getattr(vision, "basket_position", None)
        if not callable(detector):
            return None
        try:
            return detector(image) is not None
        except Exception:  # noqa: BLE001 - 检测异常按无法判定处理
            return None

    @staticmethod
    def _image_signature(image: Any):
        try:
            if isinstance(image, Image.Image):
                return (image.size, image.mode, zlib.crc32(image.tobytes()))
        except Exception:  # noqa: BLE001
            return None
        return None

    def _has_residual_panel(self, image: Any) -> bool:
        try:
            if self._seedbar_open(image):
                return True
        except Exception:  # noqa: BLE001
            pass
        if self._basket_open_state(image) is True:
            return True
        vision = getattr(self.runner, "vision", None)
        score = getattr(vision, "countdown_popup_score", None)
        if callable(score):
            try:
                if float(score(image)) >= 0.80:
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def _harvest_until_panel_closes(self, point: Any, max_taps: int, *,
                                    burst_taps: int = 0):
        """Gate 20D/20E：连点收获篮直到收获篮从画面消失或触发安全退出。

        burst_taps > 0（满盘到期）：首轮 1 条批量指令触摸 burst_taps 次，完成后截 1 张图复查；
        仍开着则切为安全补尾（每次 min(4, 剩余上限)），硬上限 unlocked+4，保留画面无变化保护。
        非满盘（明确混批）：沿用 HARVEST_SAFE_CHUNK=6 安全分段。
        返回 (total_tapped, closed, reason, latest_image)。
        """
        total = 0
        last_signature = None
        unchanged = 0
        image = None
        first = True
        while total < max_taps:
            if first and burst_taps > 0:
                step = min(int(burst_taps), max_taps)
            elif burst_taps > 0:
                step = min(4, max_taps - total)
            else:
                step = min(HARVEST_SAFE_CHUNK, max_taps - total)
            first = False
            try:
                self.runner.phase = "harvest"
                result = self.runner.click_batch(point, step, harvest=True,
                                                 chunk_size=step)
            except Exception as exc:  # noqa: BLE001 - 点击异常立即安全退出
                _reraise_if_stopped(exc)
                return total, False, f"点击异常 {type(exc).__name__}: {str(exc)[:80]}", image
            tapped = result if isinstance(result, int) and 0 < result <= step else step
            total += tapped
            image = self._fresh(None)
            visible = self._basket_open_state(image)
            if visible is not True:
                return total, True, "", image
            signature = self._image_signature(image)
            if signature is not None and signature == last_signature:
                unchanged += 1
                if unchanged >= 2:
                    return total, False, "连续 2 批点击画面完全无变化", image
            else:
                unchanged = 0
            last_signature = signature
        return total, False, f"达到安全硬上限 {max_taps} 次", image

    def _sync_after_harvest(self, image: Any, blueprint: Blueprint,
                            total_tapped: int) -> None:
        """Gate 20D：收获篮关闭后同步蓝图，绝不带着还开着的收获篮面板切去播种。"""
        unlocked = [cell for cell in blueprint.cells if cell.state != "locked"]
        unlocked_count = len(unlocked)
        if unlocked_count <= 0:
            return
        if total_tapped >= unlocked_count:
            for cell in unlocked:
                cell.state = "empty"
                cell.confidence = "receipt"
                cell.maturity_at = None
                cell.crop = ""
            self._fresh_image_for_sow = True
            self._say(f"全盘收获完成：共触摸 {total_tapped} 次（收获篮已自动关闭）。")
            return
        if self._has_residual_panel(image):
            self._say("收获后复检：检测到残留面板，先关闭面板再重新感知，防止误判空地 0。")
            self._close_panel(image)
            image = self._fresh(image)
        fresh_image = self._fresh(image)
        refreshed, _source, elapsed_ms = perceive_blueprint(
            self.runner, fresh_image, now=self._now(), previous=blueprint,
            log=self.log, clock=self.clock, identity=blueprint.identity)
        for cell, updated in zip(blueprint.cells, refreshed.cells, strict=True):
            cell.state = updated.state
            cell.group_id = updated.group_id
            cell.crop = updated.crop
            cell.maturity_at = updated.maturity_at
            cell.confidence = updated.confidence
        counts = {state: len(blueprint.by_state(state)) for state in STATES}
        self._say(f"收获后复检：共触摸 {total_tapped} 次（收获篮已自动关闭），"
                  f"重新感知 未解锁 {counts['locked']} / 成熟 {counts['mature']} / "
                  f"未成熟 {counts['growing']} / 空地 {counts['empty']}"
                  f"（耗时 {elapsed_ms:.0f} ms）。")

    # ------------------------------------------------ Stage 2 兜底：全盘最大花冠 1 击探针
    def _probe_largest_crown_for_harvest(self, image: Any,
                                         blueprint: Blueprint) -> Any:
        """Gate 20D-Hotfix：颜色无关的全盘最大花冠 1 击探针。

        Stage 2 未确认收获时（无成熟候选 / 成熟候选点击未命中收获篮），即使持久化蓝图里
        所有 growing 都带未来 maturity_at，也必须按当前帧重算特征、点击全盘最大花冠格 1 次：
          命中收获篮 → 走 _harvest_until_panel_closes 把全盘成熟花一把收光并刷新蓝图；
          命中倒计时 → 回填该视觉群 maturity_at 并关闭面板；
          未确认     → 忽略，若次大花冠属于不同视觉群最多顺延试 1 次。
        """
        cells = [cell for cell in blueprint.cells if cell.state != "locked"]
        if not cells:
            return image
        features = self._empty_features(image, cells)
        candidates = []
        for cell in cells:
            feature = features.get(cell.index) or {}
            crown = self._feature_value(feature, "crown_area_ratio")
            crop = max(crown, self._feature_value(feature, "plant_fraction"),
                       self._feature_value(feature, "bright_fraction"),
                       self._feature_value(feature, "red_fraction"))
            if crop <= 0.08:
                continue
            if cell.group_id in self._receipt_groups:
                continue  # 本轮 Stage 2 刚用真实回执修正过的群不再重复点击
            edge = self._feature_value(feature, "edge_density")
            candidates.append((crown, crop, edge, cell))
        if not candidates:
            return image
        candidates = [item for item in candidates
                      if item[3].index not in self._dead_cells]
        candidates.sort(key=lambda item: (item[0], item[1], item[2], -item[3].index),
                        reverse=True)
        tried_cells = set(self._dead_cells)
        for attempt in range(2):
            pick = next((item for item in candidates
                         if item[3].index not in tried_cells), None)
            if pick is None:
                break
            _crown, _crop, _edge, cell = pick
            tried_cells.add(cell.index)
            self.runner.phase = "inspect"
            response = None
            px, py = self._phone_click_point(cell.center)
            self._say(f"最大花冠探针点击第 {cell.index + 1} 格，屏幕坐标 ({px}, {py})"
                      f"（第 {attempt + 1}/2 次候选）。")
            try:
                self._click(cell.center)
                state, response, basket = self._read_response(cell.index)
            except Exception as exc:  # noqa: BLE001 - 探针异常不阻塞主流程
                _reraise_if_stopped(exc)
                if self._is_plot_unconfirmed(exc):
                    self._say(f"最大花冠探针第 {cell.index + 1} 格 ({px}, {py}) 无面板响应，"
                              f"标记该格本轮跳过。")
                    if self._clicks_unresponsive:
                        self._say("连续 2 格无面板响应，判定画面或坐标异常，停止继续换格空点。")
                        return image
                    continue  # 改试下一个最高置信度已解锁格
                self._say(f"最大花冠探针点击失败（忽略）：{type(exc).__name__}: {exc}")
                return image
            if state == "mature":
                self._harvest_confirmed = True
                point = self.runner.safe_batch_harvest_point(response, basket)
                if point is None:
                    self._harvest_panel_open = True
                    self._say("最大花冠探针命中收获篮但未确认底部安全坐标，本轮不切播种。")
                    return response
                burst_taps, max_taps = self._harvest_plan(blueprint, image)
                total, closed, reason, closing_image = self._harvest_until_panel_closes(
                    point, max_taps, burst_taps=burst_taps)
                self.harvested += total
                if not closed:
                    self._harvest_panel_open = True
                    self._say(f"最大花冠探针命中收获篮，但收获篮在 {total} 次触摸后仍未关闭"
                              f"（{reason}），安全退出本轮收获，不切播种。")
                    return closing_image or response
                self._recent_harvested = total
                self._say(f"最大花冠探针命中收获篮：第 {cell.index + 1} 格为全盘最大花冠"
                          f"（crown={_crown:.3f}），全盘收获 {total} 次（收获篮已自动关闭）。")
                self._sync_after_harvest(closing_image or response, blueprint, total)
                return closing_image or response
            if state == "growing":
                now = self._now()
                remaining = self._last_remaining()
                maturity = (now + remaining if remaining is not None
                            else now + self._default_minutes() * 60)
                related = [item for item in blueprint.cells
                           if item.group_id == cell.group_id
                           and item.state in ("growing", "empty")]
                if not related:
                    related = [cell]
                for item in related:
                    item.state = "growing"
                    item.maturity_at = maturity
                    item.confidence = "receipt"
                remaining_text = "未知（按作物周期估算）" if remaining is None                     else f"{int(remaining)} 秒"
                self._say(f"最大花冠探针命中倒计时：第 {cell.index + 1} 格（全盘最大花冠"
                          f" crown={_crown:.3f}）实际未成熟，剩余 {remaining_text}，"
                          f"已回填该群 {len(related)} 格并关闭面板。")
                self._close_panel(response if response is not None else image)
                return response
            if state == "empty":
                # Gate 20F：探针点开的是作物栏 —— 实锤该格（及其视觉群）是空地，绝不忽略！
                related = [item for item in blueprint.cells
                           if item.group_id == cell.group_id and item.state != "locked"]
                if not related:
                    related = [cell]
                corrected = 0
                for item in related:
                    item.state = "empty"
                    item.maturity_at = None
                    item.crop = ""
                    item.confidence = "receipt"
                    corrected += 1
                frame = response if response is not None else image
                self._preset_seedbar_image = frame
                self._seedbar_retained = True
                self._say(f"最大花冠探针命中作物栏：第 {cell.index + 1} 格实为空地（作物栏已打开），"
                          f"该视觉群 {corrected} 格修正为空地，保留作物栏直接进入补种。")
                return frame
            self._say(f"最大花冠探针第 {attempt + 1} 次未确认回执（state={state}），忽略。")
            try:
                self._close_panel(response if response is not None else image)
            except Exception:  # noqa: BLE001
                pass
        return image

    # ---------------------------------------------------------------- Stage 3：播种
    def _convergence_wait(self, growing: list[BlueprintCell], now: float) -> float | None:
        deadlines = [cell.maturity_at for cell in growing if cell.maturity_at is not None]
        if not deadlines:
            return None
        return min(deadlines) - now

    @staticmethod
    def _feature_value(feature: Any, *keys: str) -> float:
        data = feature if isinstance(feature, dict) else {}
        for key in keys:
            try:
                value = data.get(key)
                if value is not None:
                    return float(value)
            except (TypeError, ValueError):
                continue
        return 0.0

    def _empty_features(self, image: Any, cells: list[BlueprintCell]) -> dict[int, dict[str, Any]]:
        """Gate 20C-Hotfix：按当前帧重算候选空地的单格视觉特征（用于挑最像纯裸土的代表格）。"""
        features: dict[int, dict[str, Any]] = {}
        vision = getattr(self.runner, "vision", None)
        if vision is None or not callable(getattr(vision, "bgr", None)):
            return features
        try:
            frame = vision.bgr(image)
        except Exception:  # noqa: BLE001 - 取帧失败按无特征（纯裸土）处理
            return features
        if frame is None:
            return features
        for cell in cells:
            try:
                features[cell.index] = farm_mod.plot_visual_feature(frame, cell.center)
            except Exception:  # noqa: BLE001 - 单格异常按零特征处理
                features[cell.index] = {}
        return features

    def _empty_group_plan(self, image: Any, empties: list[BlueprintCell]):
        """Gate 20C-Hotfix：空地视觉群按「平均 crop_ratio → 平均 edge_density → 首格索引」排序。

        每个视觉群内代表格取该群 crop_ratio 最低（其次 edge_density 最低）的格子，
        确保优先点在最干净的纯裸土上，避开刚发芽的两叶小嫩芽（高 crop_ratio 伪空地）。
        返回 [(avg_crop, avg_edge, rep_index, group_id, rep, group_cells)]。
        """
        features = self._empty_features(image, empties)
        groups: dict[int, list[BlueprintCell]] = {}
        for cell in empties:
            groups.setdefault(cell.group_id, []).append(cell)
        plans = []
        for group_id, cells in groups.items():
            scored = []
            for cell in cells:
                if cell.index in self._dead_cells:
                    continue  # Gate 20E-Hotfix2：本轮已落空的格不再作为候选
                feature = features.get(cell.index) or {}
                crop = max(self._feature_value(feature, "plant_fraction"),
                           self._feature_value(feature, "crown_area_ratio"),
                           self._feature_value(feature, "bright_fraction"),
                           self._feature_value(feature, "red_fraction"))
                edge = self._feature_value(feature, "edge_density")
                scored.append((crop, edge, cell.index, cell))
            if not scored:
                continue
            scored.sort(key=lambda item: (item[0], item[1], item[2]))
            count = len(scored) or 1
            avg_crop = sum(item[0] for item in scored) / count
            avg_edge = sum(item[1] for item in scored) / count
            rep = scored[0][3]
            plans.append((avg_crop, avg_edge, rep.index, group_id, rep, cells))
        plans.sort(key=lambda item: (item[0], item[1], item[2]))
        return plans

    def _open_seedbar_receipt(self, image: Any, blueprint: Blueprint,
                              anchor: BlueprintCell,
                              group_cells: list[BlueprintCell] | None = None):
        """Gate 20C：点空地后读完整点击回执（作物栏 / 收获篮 / 倒计时）全状态自适应。

        返回 (image, opened, outcome, response)：
          outcome == ""          → opened 表示作物栏是否已打开；
          outcome == "growing"   → 已把该视觉群修正为 growing 并关闭残留面板；
          outcome == "harvested" → 已反手收完该视觉群成熟格（蓝图内变 empty），调用方接着播种。
        """
        response = None
        for attempt in range(2):
            try:
                self.runner.phase = "sow"
                self._click(anchor.center)
                self.runner.wait(0.8)
                image = self._fresh(image)
            except Exception as exc:  # noqa: BLE001 - 点击失败按本轮不播种处理
                _reraise_if_stopped(exc)
                self._say(f"点击空地打开作物栏失败（忽略）：{type(exc).__name__}: {exc}")
                return image, False, "", None
            if self._seedbar_open(image):
                return image, True, "", None
            # 未检测到作物栏 → 读取完整点击回执（收获篮 / 倒计时 / 作物栏）
            state, response, basket = "", None, None
            try:
                state, response, basket = self._read_response(anchor.index)
            except Exception as exc:  # noqa: BLE001 - 单格落空不再重复点同一格，交由调用方换候选
                _reraise_if_stopped(exc)
                if self._is_plot_unconfirmed(exc):
                    px, py = self._phone_click_point(anchor.center)
                    self._say(f"空地选点第 {anchor.index + 1} 格 ({px}, {py}) 3/3 无面板响应，"
                              f"标记该格本轮跳过并改试下一个候选格。")
                    return image, False, "dead", None
                self._say(f"空地点击回执识别失败（忽略）：{type(exc).__name__}: {exc}")
            if state == "empty" or self._seedbar_open(
                    response if response is not None else image):
                return (response if response is not None else image), True, "", response
            related = list(group_cells) if group_cells else [
                cell for cell in blueprint.by_state("empty")
                if cell.group_id == anchor.group_id] or [anchor]
            if state == "mature":
                now = self._now()
                for cell in related:
                    cell.state = "mature"
                    cell.maturity_at = now
                    cell.confidence = "receipt"
                self._say(f"空地点击回执命中收获篮：第 {anchor.index + 1} 格实际已成熟，"
                          f"该视觉群 {len(related)} 格修正为成熟，立即反手收获并补种。")
                image = self.harvest_mature(image, blueprint, target_cells=related,
                                            confirmed=(response, basket))
                if self._harvest_panel_open:
                    return image, False, "stalled", response
                return image, False, "harvested", response
            if state == "growing":
                now = self._now()
                remaining = self._last_remaining()
                maturity = (now + remaining if remaining is not None
                            else now + self._default_minutes() * 60)
                for cell in related:
                    cell.state = "growing"
                    cell.maturity_at = maturity
                    cell.confidence = "receipt"
                remaining_text = "未知（按作物周期估算）" if remaining is None \
                    else f"{int(remaining)} 秒"
                self._say(f"空地点击回执命中倒计时：第 {anchor.index + 1} 格实际未成熟，"
                          f"该视觉群 {len(related)} 格修正为未成熟（剩余 {remaining_text}），"
                          f"已关闭倒计时面板。")
                self._close_panel(response if response is not None else image)
                return image, False, "growing", response
            # 未确认回执：间隔 0.5 秒最多重试 1 次
            if attempt == 0:
                self.runner.wait(0.5)
                continue
        return image, False, "", response

    def sow_empty(self, image: Any, blueprint: Blueprint, *,
                  only_cells: list[BlueprintCell] | None = None,
                  _recovered: bool = False, image_is_fresh: bool = False) -> Any:
        """Stage 3：分段安全播种空地（only_cells 非空时只补种指定格，Stage 4 反手补种用）。

        Gate 20C：点空地打开作物栏时读取完整点击回执 —— 见收获篮即整群升格 mature 并
        当场反手收完紧接着播种（单轮一次完成收 N + 播 N）；见倒计时即整群修正 growing
        并按实测倒计时休眠；见作物栏才正常分段播种。
        """
        all_empties = blueprint.by_state("empty")
        unlocked_total = sum(1 for cell in blueprint.cells if cell.state != "locked")
        # Gate 20E-Hotfix（修复 08:04:52）：只要本轮已确认全盘收清（含 Stage 4 定向
        # only_cells 路径），全部已解锁格必为空地，必须忽略局部子集限定走满盘一次性连播。
        if unlocked_total > 0 and int(getattr(self, "_recent_harvested", 0) or 0) >= unlocked_total:
            only_cells = None
        allowed = {cell.index for cell in only_cells} if only_cells is not None else None
        empties = [cell for cell in all_empties
                   if allowed is None or cell.index in allowed]
        if not empties:
            return image
        now = self._now()
        growing = blueprint.by_state("growing")
        unlocked = unlocked_total or (len(all_empties) + len(growing)
                                      + len(blueprint.by_state("mature")))
        window_minutes = self._convergence_minutes()
        wait_seconds = self._convergence_wait(growing, now)
        if (window_minutes > 0 and wait_seconds is not None
                and 0 < wait_seconds <= window_minutes * 60):
            # Gate 20C-Hotfix：仅当空地是少数派（等待大部队成熟）时才齐步收敛；
            # 空地占多数（如 16 块空地 vs 4 株刚种小苗）必须直接补满，不能整轮弃种。
            if len(all_empties) < len(growing) and len(empties) < unlocked:
                self._say(f"触发齐步收敛：剩余批次将在 {int(wait_seconds)} 秒后成熟"
                          f"（≤{window_minutes} 分钟），本次暂不零散补种，待整盘成熟后统一满种 {unlocked} 块。")
                return image
            if len(growing) and len(all_empties) >= len(growing):
                self._say(f"空地占多数（空地 {len(all_empties)} ≥ 未成熟 {len(growing)}），"
                          f"跳过齐步收敛直接补种。")
        if not image_is_fresh:
            image = self._fresh(image)
        opened = self._seedbar_open(image)
        tried_groups: set[int] = set()
        if not opened:
            for attempt in range(3):
                remaining = [cell for cell in blueprint.by_state("empty")
                             if allowed is None or cell.index in allowed]
                if not remaining:
                    return image
                plans = [item for item in self._empty_group_plan(image, remaining)
                         if item[3] not in tried_groups]
                if not plans:
                    break
                avg_crop, _avg_edge, _rep_index, group_id, rep, group_cells = plans[0]
                tried_groups.add(group_id)
                px, py = self._phone_click_point(rep.center)
                self._say(f"空地选点：优先点击第 {rep.index + 1} 格，屏幕坐标 ({px}, {py})"
                          f"（视觉群 {group_id}，视觉群平均 crop_ratio={avg_crop:.3f}，最接近纯裸土）。")
                image, opened, outcome, _response = self._open_seedbar_receipt(
                    image, blueprint, rep, group_cells)
                if opened:
                    break
                if outcome == "dead":
                    if self._clicks_unresponsive:
                        self._say("连续 2 格无面板响应，判定画面或坐标异常，立即安全收尾本轮。")
                        return image
                    image = self._fresh(image)
                    continue
                if outcome == "stalled":
                    return image
                if outcome == "harvested":
                    if _recovered:
                        return image
                    # 收完最后 1 格：作物栏已自动打开则直接播；未弹则允许再点 1 次空地重试
                    next_scope = None if only_cells is None else [
                        cell for cell in only_cells if cell.state == "empty"]
                    return self.sow_empty(image, blueprint, only_cells=next_scope,
                                          _recovered=True,
                                          image_is_fresh=self._fresh_image_for_sow)
                if outcome == "growing":
                    remaining_after = [cell for cell in blueprint.by_state("empty")
                                       if allowed is None or cell.index in allowed]
                    if remaining_after and attempt < 2:
                        self._say(f"该视觉群已修正为未成熟，继续尝试下一 empty 视觉群续播"
                                  f"（剩余空地 {len(remaining_after)} 格）。")
                        image = self._fresh(image)
                        continue
                    self._say("所有候选空地视觉群已修正为未成熟或达到 3 群尝试上限，本轮不播种。")
                    return image
                break
            if not opened:
                self._say("未确认作物栏已打开，本轮不播种。")
                return image
        # 修正倒计时群后重新统计真正剩余的空地（跨群续播时只播未被修正的格子）
        empties = [cell for cell in blueprint.by_state("empty")
                   if allowed is None or cell.index in allowed]
        if not empties:
            return image
        # Gate 20J：清空上一轮残留的 L2 候选，仅当本次定位确实走过 L2 时才允许提交采集
        try:
            self.runner._l2_seed_candidate = None
            self.runner._l2_seed_anchor = None
            self.runner._l2_recheck_logged = False
        except Exception:  # noqa: BLE001 - 只读替身无法挂载时忽略
            pass
        pos, image = self._seed_position(image)
        if pos is None:
            return image
        seed_image = image  # 保留开栏画面，供播种成功回执后裁剪 L2 种子样本
        # Gate 20D/20E：预估空地数 = max(当前 empty 格数, 本轮刚收获数)，上限已解锁格数；
        # 本轮有确切收获 H 格时，已知至少 H 块地为空地（known_empty），可一次性批量连播。
        recent = int(getattr(self, "_recent_harvested", 0) or 0)
        est_empty = len(empties)
        if allowed is None:
            est_empty = max(est_empty, recent)
        est_empty = max(1, min(unlocked_total, est_empty))
        known_empty = min(unlocked_total, recent) if recent > 0 else 0
        if known_empty > 0:
            burst_taps = known_empty
            max_taps = (max(1, int(self.max_taps)) if getattr(self, "max_taps", None) is not None
                        else unlocked_total + BURST_EXTRA_TAPS)
            self._say(f"播种模式：确切空地 {known_empty} 格，首轮一次性连播 {known_empty} 次。")
        else:
            burst_taps = 0
            max_taps = self._max_taps(blueprint)
            self._say(f"播种模式：视觉估算空地 {est_empty} 格，保守按 {SOW_SAFE_CHUNK} 格分段补种。")
        sent, closed = self._sow_until_panel_closes(pos, est_empty, max_taps,
                                                   burst_taps=burst_taps,
                                                   capacity=unlocked_total)
        self.planted += sent
        self._commit_l2_seed_after_sow(seed_image, closed=closed, sent=sent)
        # Gate 20E：以作物栏收起后的落种结束时刻 t_sow_end 为统一计时锚点
        t_sow_end = self._now()
        maturity = t_sow_end + self._default_minutes() * 60
        crop = str(getattr(self.runner, "crop_name", "") or "")
        if closed and sent >= unlocked_total:
            # Gate 20E：播满全盘统一回写全部已解锁格（修复 06:39:45「播 20 只标 6」缺口）
            for cell in blueprint.cells:
                if cell.state == "locked":
                    continue
                cell.state = "growing"
                cell.crop = crop
                cell.maturity_at = maturity
                cell.confidence = "receipt"
            self._say(f"全盘播种完成：共触摸 {sent} 次（作物栏已自动收起），"
                      f"全部 {unlocked_total} 格标记为 growing（成熟时刻锚定落种结束 + {int(maturity - t_sow_end)} 秒）。")
            return image
        for cell in empties[:sent]:
            cell.state = "growing"
            cell.crop = crop
            cell.maturity_at = maturity
            cell.confidence = "receipt"
        early = "（作物栏已收起，已停手）" if sent < est_empty else ""
        mode_text = "一次性连播" if burst_taps else f"{SOW_SAFE_CHUNK} 格批量 + 安全补尾"
        self._say(f"空地播种：预估 {est_empty} 格，{mode_text}连点作物栏，"
                  f"已触摸 {sent} 次{early}。")
        return image

    def _commit_l2_seed_after_sow(self, seed_image: Any, *, closed: bool,
                                  sent: int) -> Any:
        """Gate 20J：播种成功回执后提交 L2 种子候选（与经典 farm.py:6483 条件一致）。

        仅当本次定位走过 L2 兜底（runner._l2_seed_candidate 存在）、作物栏已收起确认
        播种成功且开启 auto_collect 时，调用 commit_verified_seed 写设备模板 + crop_seed 候选。
        """
        candidate = getattr(self.runner, "_l2_seed_candidate", None)
        if candidate is None:
            return None
        try:
            self.runner._l2_seed_candidate = None
            self.runner._l2_seed_anchor = None
            self.runner._l2_recheck_logged = False
        except Exception:  # noqa: BLE001
            pass
        if not closed or int(sent or 0) < 1:
            return None
        try:
            from ..services import sample_autolearn, sample_registry

            if not sample_registry.get_policy().get("sample_auto_collect_enabled", True):
                self._say("自动采集策略已关闭（sample_auto_collect_enabled=false），本次不提交种子候选。")
                return None
            record = sample_autolearn.commit_verified_seed(
                self.runner, seed_image, candidate, log=self.log)
            if record is not None:
                self._say(f"蓝图播种成功回执已提交 L2 种子候选：id={record.get('id')}（{record.get('name')}），"
                          "已写设备模板并登记待审候选。")
            return record
        except Exception as exc:  # noqa: BLE001 - 采集失败绝不影响本轮播种结果
            _reraise_if_stopped(exc)
            self._say(f"蓝图自动采集提交失败（忽略）：{type(exc).__name__}: {exc}")
            return None

    def _seed_position(self, image: Any) -> tuple[Any, Any]:
        runner = self.runner
        pos = None
        try:
            pos = runner.confirm_seed(image)
        except Exception as exc:  # noqa: BLE001 - 预选态确认失败退回完整定位
            _reraise_if_stopped(exc)
            pos = None
        if pos is not None:
            return pos, image
        locator = getattr(runner, "crop_position", None)
        if callable(locator):
            try:
                result = locator(image)
                if isinstance(result, tuple) and len(result) >= 1:
                    fresh = result[1] if len(result) > 1 and result[1] is not None else image
                    return result[0], fresh
            except Exception as exc:  # noqa: BLE001 - 定位失败本轮不播种
                _reraise_if_stopped(exc)
                self._say(f"定位目标作物失败（本轮不播种）：{type(exc).__name__}: {exc}")
                return None, image
        self._say("未确认预选作物位置，本轮不播种。")
        return None, image

    def _seedbar_still_open(self, image: Any) -> bool:
        try:
            if self.runner.confirm_seed(image) is not None:
                return True
        except Exception as exc:  # noqa: BLE001 - confirm_seed 异常时退回面板评分
            _reraise_if_stopped(exc)
        try:
            vision = getattr(self.runner, "vision", None)
            scores = getattr(vision, "overlay_scores", None)
            if callable(scores):
                _basket, bar = scores(image)
                if float(bar) >= .72:
                    return True
        except Exception as exc:  # noqa: BLE001
            _reraise_if_stopped(exc)
            pass
        return False

    def _sow_until_panel_closes(self, point: Any, est_empty: int, max_taps: int, *,
                                burst_taps: int = 0, capacity: int = 0):
        """Gate 20D/20E/20F：连点作物栏直到作物栏收起或达到硬上限。

        Gate 20F：
          · 容量上限以真实已解锁格数 capacity（unlocked_total）为准，不被视觉低估的
            est_empty 截断（17:19:27「还有 8 格空地却在 12 次后停手」）；
          · 复查作物栏收起时若累计触摸数 < capacity，再取一帧轻量复核，避免单帧误判提前停手。
        burst_taps > 0（空地有确切下界）：首轮 1 条批量指令触摸 burst_taps 次，完成后截 1 张图复查；
        作物栏仍开着则切为每次 1 下安全补尾直到收起（保留画面无变化保护）。
        返回 (total_tapped, closed)。
        """
        capacity = max(int(capacity or 0), int(est_empty or 0), 1)
        max_taps = max(int(max_taps or 0), capacity)
        total = 0
        tail_announced = False
        last_signature = None
        unchanged = 0
        first = True
        while total < max_taps:
            # 步长仍以视觉估算 est_empty 分档（超出估算后一律 1 下/次安全补尾，防点穿背包）；
            # 上限与停手判据用真实容量 capacity（Gate 20F）。
            remaining = est_empty - total
            if first and burst_taps > 0:
                step = min(int(burst_taps), max_taps)
            elif burst_taps > 0:
                step = 1
            elif remaining >= SOW_SAFE_CHUNK:
                step = SOW_SAFE_CHUNK
            elif remaining > 0:
                step = remaining
            else:
                step = 1
            step = min(step, max_taps - total)
            first = False
            try:
                self.runner.phase = "sow"
                # Gate 20E-Hotfix2：显式 chunk_size=step 穿透到底层 click_batch，
                # 确切空地一次性连播（如 20）不再被 farm 按 SOW_SAFE_CHUNK=4 二次切分。
                result = self.runner.click_batch(point, step, chunk_size=step)
            except Exception as exc:  # noqa: BLE001 - 点击异常立即安全退出
                _reraise_if_stopped(exc)
                self._say(f"批量播种点击异常，已安全退出（已触摸 {total} 次）："
                          f"{type(exc).__name__}: {exc}")
                return total, False
            tapped = result if isinstance(result, int) and 0 < result <= step else step
            total += tapped
            image = self._fresh(None)
            still_open = self._seedbar_still_open(image)
            if not still_open:
                if total < capacity:
                    # Gate 20F：单帧未检到作物栏但远未达到真实容量 → 再取一帧轻量复核
                    recheck = self._fresh(None)
                    if self._seedbar_still_open(recheck):
                        self._say(f"播种复查：首帧未检到作物栏（已触摸 {total} 次 / 容量 {capacity} 格），"
                                  f"第二帧复核确认作物栏仍开着，继续补种。")
                        image = recheck
                        still_open = True
                    else:
                        self._say(f"播种复查：两帧确认作物栏已收起，停手（已触摸 {total} 次）。")
                        self._mark_seedbar_closed()
                        return total, True
                else:
                    self._say(f"播种复查：作物栏已收起，停手（已触摸 {total} 次）。")
                    self._mark_seedbar_closed()
                    return total, True
            if burst_taps > 0 and step > 1:
                # 仅对批量连播做画面无变化保护；单下安全补尾允许在静帧上继续试探到硬上限
                signature = self._image_signature(image)
                if signature is not None and signature == last_signature:
                    unchanged += 1
                    if unchanged >= 2:
                        self._say("播种安全补尾：连续 2 批画面无变化，安全停止避免死循环。")
                        return total, False
                else:
                    unchanged = 0
                last_signature = signature
            else:
                unchanged = 0
            if (not tail_announced and total < max_taps
                    and ((burst_taps > 0 and total >= int(burst_taps))
                         or remaining <= SOW_SAFE_CHUNK)):
                self._say(f"播种安全补尾：已触摸 {total} 次（预估 {est_empty} 格），"
                          f"作物栏仍开着，切换为每次 1 下试探直到收起（上限 {max_taps} 下）。")
                tail_announced = True
        return total, False

    # ---------------------------------------------------------------- Stage 4：读秒固化
    def fill_unknown_countdowns(self, image: Any, blueprint: Blueprint) -> Any:
        now = self._now()
        unknown = [cell for cell in blueprint.by_state("growing")
                   if cell.maturity_at is None or cell.maturity_at <= now]
        if not unknown:
            return image
        groups: list[int] = []
        for cell in unknown:
            if cell.group_id not in groups:
                groups.append(cell.group_id)
        probed = 0
        features = (self._empty_features(image, unknown) if not self.harvested else {})
        for group_id in groups[:MAX_PROBE_GROUPS]:
            if self._clicks_unresponsive:
                break
            group_unknown = [cell for cell in unknown
                             if cell.group_id == group_id and cell.index not in self._dead_cells]
            if not group_unknown:
                continue
            if not self.harvested:
                # Gate 20E：重启/中途接管读未知倒计时优先点群内最晚种植/最嫩格
                # （crop_ratio 从低到高，再按地块序号从大到小），不影响 Stage 2 最大花冠收获探针。
                def _tender_key(cell: BlueprintCell):
                    feature = features.get(cell.index) or {}
                    crown = self._feature_value(feature, "crown_area_ratio")
                    crop = max(crown, self._feature_value(feature, "plant_fraction"),
                               self._feature_value(feature, "bright_fraction"),
                               self._feature_value(feature, "red_fraction"))
                    return (crop, -cell.index)

                rep = min(group_unknown, key=_tender_key)
            else:
                rep = self._crown_representative(image, group_unknown)
            self.runner.phase = "inspect"
            response = None
            keep_open = False
            px, py = self._phone_click_point(rep.center)
            self._say(f"代表格续读点击第 {rep.index + 1} 格，屏幕坐标 ({px}, {py})。")
            try:
                self._click(rep.center)
                state, response, basket = self._read_response(rep.index)
                remaining = self._last_remaining()
                now = self._now()
                if state == "growing":
                    maturity = (now + remaining if remaining is not None
                                else now + self._default_minutes() * 60)
                    filled = 0
                    for cell in blueprint.cells:
                        if cell.group_id == group_id and cell.state == "growing":
                            cell.maturity_at = maturity
                            cell.confidence = "receipt"
                            filled += 1
                    probed += 1
                    remaining_text = "未知（按作物周期估算）" if remaining is None \
                        else f"{int(remaining)} 秒"
                    self._say(f"代表格续读：第 {rep.index + 1} 格剩余 {remaining_text}，"
                              f"已回填该群 {filled} 格。")
                elif state == "mature":
                    # Gate 20B-Hotfix：全新未知品种命中「收获篮」→ 整群升格 mature，
                    # 当场衔接 Stage 2 定向收获 → Stage 3 定向补种（双保险，绝不漏收）。
                    promoted = [cell for cell in blueprint.cells
                                if cell.group_id == group_id and cell.state == "growing"]
                    for cell in promoted:
                        cell.state = "mature"
                        cell.maturity_at = now
                        cell.confidence = "receipt"
                    self._say(f"代表格续读命中收获篮：第 {rep.index + 1} 格实际已成熟，"
                              f"该群 {len(promoted)} 格升格为成熟，立即定向收种。")
                    image = self.harvest_mature(
                        image, blueprint, group_ids=[group_id],
                        confirmed=(response, basket))
                    targeted = [cell for cell in promoted if cell.state == "empty"]
                    if targeted:
                        image = self.sow_empty(image, blueprint, only_cells=targeted)
                elif state == "empty":
                    # Gate 20F：代表格续读命中作物栏 = 实锤该群是空地 → 改写并保留面板顺势补种
                    targets = [cell for cell in blueprint.cells
                               if cell.group_id == group_id and cell.state == "growing"]
                    if not targets:
                        targets = [rep]
                    for cell in targets:
                        cell.state = "empty"
                        cell.maturity_at = None
                        cell.crop = ""
                        cell.confidence = "receipt"
                    frame = response if response is not None else image
                    self._preset_seedbar_image = frame
                    self._seedbar_retained = True
                    keep_open = True
                    image = frame
                    probed += 1
                    self._say(f"代表格续读命中作物栏：第 {rep.index + 1} 格实为空地（作物栏已打开），"
                              f"该视觉群 {len(targets)} 格修正为空地，立即顺势补种。")
                    break
                else:
                    self._say(f"代表格续读未确认倒计时（state={state}），保留原状态。")
            except Exception as exc:  # noqa: BLE001 - 单群读秒失败不影响整轮
                _reraise_if_stopped(exc)
                if self._is_plot_unconfirmed(exc):
                    self._say(f"代表格续读第 {rep.index + 1} 格 ({px}, {py}) 无面板响应"
                              f"（PlotResponseUnconfirmed）；连续无响应达到上限时立即安全收尾。")
                else:
                    self._say(f"代表格续读失败（忽略）：{type(exc).__name__}: {exc}")
            finally:
                if not keep_open:
                    self._close_panel(response if response is not None else image)
        return image

    def save(self, blueprint: Blueprint) -> Path | None:
        try:
            path = blueprint_path(getattr(self.runner, "data", "."),
                                  getattr(self.runner, "owner_user_id", 0),
                                  blueprint.identity)
            blueprint.updated_at = self._now()
            blueprint.save(path)
            self._say(f"蓝图已固化：{path.name}（未解锁 {len(blueprint.by_state('locked'))} / "
                      f"成熟 {len(blueprint.by_state('mature'))} / "
                      f"未成熟 {len(blueprint.by_state('growing'))} / "
                      f"空地 {len(blueprint.by_state('empty'))}）。")
            return path
        except Exception as exc:  # noqa: BLE001 - 落盘失败不阻断本轮
            self._say(f"蓝图落盘失败（忽略）：{type(exc).__name__}: {exc}")
            return None

    def _schedule(self, blueprint: Blueprint) -> None:
        now = self._now()
        future = [float(cell.maturity_at) for cell in blueprint.by_state("growing")
                  if cell.maturity_at is not None and cell.maturity_at > now]
        target = None
        mode_text = "min growing.maturity_at"
        if future:
            t_min = min(future)
            t_max = max(future)
            if t_max - t_min <= ALL_MATURE_SPAN_SECONDS:
                target = t_max + ALL_MATURE_BUFFER_S
                mode_text = f"按末株齐熟对齐（最晚成熟 +{ALL_MATURE_BUFFER_S}s 缓冲）"
            else:
                target = t_min + ALL_MATURE_BUFFER_S
                mode_text = f"异构双批按先熟批次（最早成熟 +{ALL_MATURE_BUFFER_S}s 缓冲）"
        try:
            self.runner.observed_maturity_at = target
        except Exception:  # noqa: BLE001
            pass
        remaining = max(0.0, target - now) if target is not None else None
        try:
            # Gate 20B-Hotfix：把实测剩余交给外层空转熔断（避免 0 收 0 播 2 秒死循环）
            self.runner._blueprint_remaining_seconds = remaining
        except Exception:  # noqa: BLE001
            pass
        if target is None:
            self._say("下一轮唤醒：暂无未成熟倒计时（按默认节奏）。")
        else:
            self._say(f"下一轮唤醒：约 {int(remaining)} 秒后（{mode_text}）。")
