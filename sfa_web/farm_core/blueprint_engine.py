"""Gate 20B：24 格单帧蓝图引擎 v2（零侵入灰度 `farm_engine_mode=blueprint`）。

「单帧感知 → 24 格蓝图 → 确定性规划 → 分段安全执行 → 蓝图固化」四阶段线性流水线，
通吃 24 格内（未解锁 + 成熟 + 未成熟 + 空地）任意组合：

  Stage 1  单帧 24 格感知：固定 6×4=24 槽位（索引 0..23 ↔ (row, col)），坐标由已校准
           BoardLayout 一次映射；共享单次 bgr / soil_pixels / plot_visual_feature 四分类
           （locked / empty / mature / growing）并按视觉特征分群；可选 VLM 单帧结构化校核
           （混合有作物群或边界不确定格才触发，max_tokens=600、硬超时 12 秒、绝不回退
           74 秒备用慢通道；本地强特征 locked/empty 不被推翻）。
  Stage 2  收获成熟子批：1 格真值核验 → 收获篮确认 → 分段连点（HARVEST_SAFE_CHUNK=6，
           段间查收获篮是否收起 / 作物栏是否弹出，收起即停）；若点出倒计时面板 → 该视觉群
           全部格修正为 growing（零报错、不误收、不抛 FarmBatchConflict），继续检查其余成熟群。
  Stage 3  播种空地子批：齐步收敛（growing 距今 ≤ hetero_convergence_minutes 且空地未满盘
           → 暂不零散补种）→ 分段连点（SOW_SAFE_CHUNK=4，段间复查 confirm_seed，作物栏
           一收起立即停手，严防点穿「我的背包」）。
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from . import farm as farm_mod
from . import plot_ledger as ledger_mod
from .farm_board import soil_pixels

ROWS = 6
COLS = 4
CELL_COUNT = ROWS * COLS
STATES = ("locked", "empty", "mature", "growing")
CONFIDENCES = ("visual", "vlm", "receipt")
HARVEST_SAFE_CHUNK = 6
SOW_SAFE_CHUNK = 4
MAX_PROBE_GROUPS = 4
VLM_TIMEOUT_SECONDS = 12.0
VLM_MAX_TOKENS = 600
VLM_IMAGE_WIDTH = 640
VLM_ENDPOINT_TIMEOUT_CAP = 12.0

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


def blueprint_path(data_dir: Any, user_id: Any, identity: Any) -> Path:
    """蓝图原子持久化路径：users/<uid>/farm_blueprint_<identity>.json。"""
    base = Path(data_dir) / "users" / str(int(user_id or 0))
    return base / f"farm_blueprint_{_safe_identity(identity)}.json"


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
    def from_dict(cls, data: Any) -> "BlueprintCell":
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

    def earliest_maturity(self) -> float | None:
        values = [cell.maturity_at for cell in self.cells
                  if cell.state == "growing" and cell.maturity_at is not None]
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
    def load(cls, path: Any) -> "Blueprint | None":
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
    data = feature if isinstance(feature, dict) else {}
    try:
        green = float(data.get("green", 0.0) or 0.0)
        soil = float(data.get("soil_fraction", 0.0) or 0.0)
        flower = float(data.get("flower_fraction", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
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
    """同外观批次键：状态 + 主色系（红苗/紫/绿/白/亮花冠…）→ 同群同步回执。"""
    data = feature if isinstance(feature, dict) else {}

    def value(key: str) -> float:
        try:
            return float(data.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    if state == "mature":
        for key, name in (("bright_fraction", "crown"), ("orange", "crown"),
                          ("white", "white"), ("purple", "purple")):
            if value(key) >= GROUP_SIGNATURE_MIN:
                return f"mature:{name}"
        return "mature:plain"
    if state == "growing":
        for key, name in (("red_fraction", "red"), ("purple", "purple"),
                          ("green", "green"), ("white", "white")):
            if value(key) >= GROUP_SIGNATURE_MIN:
                return f"growing:{name}"
        return "growing:plain"
    return f"{state}:plain"


def assign_groups(cells: list[BlueprintCell], features: dict[int, dict[str, Any]]) -> dict[str, int]:
    """按视觉特征给 24 格分群（locked 固定 group_id=0）。"""
    bucket: dict[str, int] = {}
    next_id = 1
    for cell in sorted(cells, key=lambda item: item.index):
        if cell.state == "locked":
            cell.group_id = 0
            continue
        signature = _group_signature(cell.state, features.get(cell.index))
        group_id = bucket.get(signature)
        if group_id is None:
            group_id = next_id
            next_id += 1
            bucket[signature] = group_id
        cell.group_id = group_id
    return bucket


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
    """取已校准 BoardLayout（verified_garden_frame → calibrated_board → 缓存 → 兜底重算）。"""
    vision = getattr(runner, "vision", None)
    proof = getattr(vision, "verified_garden_frame", None)
    if proof is not None and len(proof) > 1 and proof[1] is not None:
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


def _vlm_should_run(runner: Any, blueprint: Blueprint, features: dict[int, dict[str, Any]]) -> bool:
    try:
        if not runner.live_setting("cloud_vlm_assist", True):
            return False
    except Exception:  # noqa: BLE001 - 读取失败按关闭处理
        return False
    try:
        endpoint = runner._cloud_model_endpoint()
    except Exception:  # noqa: BLE001
        endpoint = None
    if not endpoint or not endpoint.get("base_url") or not endpoint.get("api_key") \
            or not endpoint.get("model"):
        return False
    growing_groups = {cell.group_id for cell in blueprint.by_state("growing")}
    if len(growing_groups) >= 2:
        return True
    for cell in blueprint.cells:
        if cell.state in ("locked", "empty"):
            continue
        feature = features.get(cell.index) or {}
        try:
            plant = float(feature.get("plant_fraction", 0.0) or 0.0)
            flower = float(feature.get("flower_fraction", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(plant - EMPTY_PLANT_MAX) <= 0.02 or abs(flower - MATURE_FLOWER_MIN) <= 0.06:
            return True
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
        previous = Blueprint.load(blueprint_path(
            getattr(runner, "data", "."),
            user_id if user_id is not None else getattr(runner, "owner_user_id", 0),
            identity))
    unlocked = unlocked_cells(runner)
    features: dict[int, dict[str, Any]] = {}
    cells: list[BlueprintCell] = []
    for index in range(CELL_COUNT):
        row, col = divmod(index, COLS)
        center = layout.point(row, col)
        feature: dict[str, Any] = {}
        if frame is not None:
            try:
                feature = farm_mod.plot_visual_feature(frame, center)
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

    def _read_response(self):
        state, response, basket = self.runner.read_plot_response()
        return state, response, basket

    def _last_remaining(self) -> float | None:
        value = getattr(self.runner, "_last_probe_remaining", None)
        return float(value) if isinstance(value, (int, float)) else None

    def _default_minutes(self) -> float:
        try:
            return max(0.0, float(getattr(self.runner, "minutes", 0) or 0))
        except (TypeError, ValueError):
            return 0.0

    def _convergence_minutes(self) -> int:
        try:
            from ..services import sample_registry
            policy = sample_registry.get_policy()
            value = int(policy.get("hetero_convergence_minutes", 15))
        except Exception:  # noqa: BLE001 - 策略读取失败按默认 15 分钟
            value = 15
        return max(0, min(120, value))

    def _seedbar_open(self, image: Any) -> bool:
        vision = getattr(self.runner, "vision", None)
        try:
            return bool(vision.seedbar_visible(image))
        except Exception:  # noqa: BLE001
            return False

    def _close_panel(self, image: Any = None) -> bool:
        """读完倒计时必关残留面板并确认回花园（优先复用老引擎的评分门控清理）。"""
        runner = self.runner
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
        if image is None:
            image = self._fresh()
        now = self._now()
        blueprint, _source, _elapsed = perceive_blueprint(
            runner, image, now=now, log=self.log, clock=self.clock)
        self.blueprint = blueprint
        if blueprint.by_state("mature"):
            image = self.harvest_mature(image, blueprint)
        if blueprint.by_state("empty"):
            image = self.sow_empty(image, blueprint)
        self.fill_unknown_countdowns(image, blueprint)
        self.save(blueprint)
        self._schedule(blueprint)
        return self.harvested, self.planted

    # ---------------------------------------------------------------- Stage 2：收获
    def harvest_mature(self, image: Any, blueprint: Blueprint) -> Any:
        groups: list[int] = []
        for cell in blueprint.by_state("mature"):
            if cell.group_id not in groups:
                groups.append(cell.group_id)
        for group_id in groups:
            targets = [cell for cell in blueprint.by_state("mature")
                       if cell.group_id == group_id]
            if not targets:
                continue
            rep = targets[0]
            self.runner.phase = "harvest"
            self._click(rep.center)
            state, response, basket = self._read_response()
            now = self._now()
            if state == "mature":
                point = self.runner.safe_batch_harvest_point(response, basket)
                if point is None:
                    self._say("未确认底部收获篮安全坐标，跳过批量收获，避免误触铲除确认。")
                    return response
                mature_cells = blueprint.by_state("mature")
                sent = self._click_harvest_chunks(point, len(mature_cells))
                self.harvested += sent
                for cell in mature_cells:
                    cell.state = "empty"
                    cell.confidence = "receipt"
                    cell.maturity_at = None
                    cell.crop = ""
                self._say(f"成熟确认：按 {len(mature_cells)} 格分段连点收获篮，已触摸 {sent} 次。")
                return response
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
                self._say(f"成熟校验命中倒计时面板：第 {rep.index + 1} 格实际未成熟，"
                          f"该群 {corrected} 格修正为未成熟（剩余 {remaining_text}），不误收获。")
                self._close_panel(response)
                continue
            self._say(f"成熟校验未得到收获/倒计时回执（state={state}），本轮不批量收获。")
            self._close_panel(response)
            return response
        return image

    def _harvest_finished(self, image: Any) -> bool:
        """段间复查：收获篮已收起（None）或作物栏已弹出 → 视为本批收获完成，立即停手。"""
        vision = getattr(self.runner, "vision", None)
        basket = getattr(vision, "basket_position", None)
        if callable(basket):
            try:
                if basket(image) is None:
                    return True
            except Exception:  # noqa: BLE001
                pass
        try:
            if self._seedbar_open(image):
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _click_harvest_chunks(self, point: Any, count: int) -> int:
        sent = 0
        for offset in range(0, count, HARVEST_SAFE_CHUNK):
            if offset:
                image = self._fresh(None)
                if self._harvest_finished(image):
                    self._say(f"收获分段复查：收获篮已收起或作物栏已弹出，提前结束本次收获"
                              f"（已触摸 {sent}/{count} 次）。")
                    break
            step = min(HARVEST_SAFE_CHUNK, count - offset)
            self.runner.phase = "harvest"
            self.runner.click_batch(point, step, harvest=True)
            sent += step
        return sent

    # ---------------------------------------------------------------- Stage 3：播种
    def _convergence_wait(self, growing: list[BlueprintCell], now: float) -> float | None:
        deadlines = [cell.maturity_at for cell in growing if cell.maturity_at is not None]
        if not deadlines:
            return None
        return min(deadlines) - now

    def sow_empty(self, image: Any, blueprint: Blueprint) -> Any:
        empties = blueprint.by_state("empty")
        if not empties:
            return image
        now = self._now()
        growing = blueprint.by_state("growing")
        unlocked = len(empties) + len(growing) + len(blueprint.by_state("mature"))
        window_minutes = self._convergence_minutes()
        wait_seconds = self._convergence_wait(growing, now)
        if (window_minutes > 0 and wait_seconds is not None
                and 0 < wait_seconds <= window_minutes * 60
                and len(empties) < unlocked):
            self._say(f"触发齐步收敛：剩余批次将在 {int(wait_seconds)} 秒后成熟"
                      f"（≤{window_minutes} 分钟），本次暂不零散补种，待整盘成熟后统一满种 {unlocked} 块。")
            return image
        image = self._fresh(image)
        if not self._seedbar_open(image):
            opened = False
            try:
                self.runner.phase = "sow"
                self._click(empties[0].center)
                self.runner.wait(0.8)
                image = self._fresh(image)
                opened = self._seedbar_open(image)
            except Exception as exc:  # noqa: BLE001 - 打开作物栏失败按本轮不播种处理
                self._say(f"点击空地打开作物栏失败（忽略）：{type(exc).__name__}: {exc}")
            if not opened:
                self._say("未确认作物栏已打开，本轮不播种。")
                return image
        pos, image = self._seed_position(image)
        if pos is None:
            return image
        count = len(empties)
        sent = self._click_sow_chunks(pos, count)
        self.planted += sent
        maturity = self._now() + self._default_minutes() * 60
        crop = str(getattr(self.runner, "crop_name", "") or "")
        for cell in empties[:sent]:
            cell.state = "growing"
            cell.crop = crop
            cell.maturity_at = maturity
            cell.confidence = "receipt"
        early = "（作物栏提前收起，已停手）" if sent < count else ""
        self._say(f"空地播种：按 {count} 格分段连点作物栏，已触摸 {sent} 次{early}。")
        return image

    def _seed_position(self, image: Any) -> tuple[Any, Any]:
        runner = self.runner
        pos = None
        try:
            pos = runner.confirm_seed(image)
        except Exception:  # noqa: BLE001 - 预选态确认失败退回完整定位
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
                self._say(f"定位目标作物失败（本轮不播种）：{type(exc).__name__}: {exc}")
                return None, image
        self._say("未确认预选作物位置，本轮不播种。")
        return None, image

    def _click_sow_chunks(self, point: Any, count: int) -> int:
        sent = 0
        for offset in range(0, count, SOW_SAFE_CHUNK):
            if offset:
                image = self._fresh(None)
                try:
                    still_open = self.runner.confirm_seed(image) is not None
                except Exception:  # noqa: BLE001 - 确认异常按已收起处理，宁停勿点穿
                    still_open = False
                if not still_open:
                    self._say(f"播种分段复查：作物栏已收起，提前停手（已触摸 {sent}/{count} 次），"
                              f"不再对下方按钮点击。")
                    break
            step = min(SOW_SAFE_CHUNK, count - offset)
            self.runner.phase = "sow"
            self.runner.click_batch(point, step)
            sent += step
        return sent

    # ---------------------------------------------------------------- Stage 4：读秒固化
    def fill_unknown_countdowns(self, image: Any, blueprint: Blueprint) -> int:
        now = self._now()
        unknown = [cell for cell in blueprint.by_state("growing")
                   if cell.maturity_at is None or cell.maturity_at <= now]
        if not unknown:
            return 0
        groups: list[int] = []
        for cell in unknown:
            if cell.group_id not in groups:
                groups.append(cell.group_id)
        probed = 0
        for group_id in groups[:MAX_PROBE_GROUPS]:
            rep = next(cell for cell in unknown if cell.group_id == group_id)
            self.runner.phase = "inspect"
            response = None
            try:
                self._click(rep.center)
                state, response, _basket = self._read_response()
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
                    rep.state = "mature"
                    rep.maturity_at = now
                    rep.confidence = "receipt"
                    self._say(f"代表格续读命中收获篮：第 {rep.index + 1} 格实际已成熟，留待下一轮收获。")
                else:
                    self._say(f"代表格续读未确认倒计时（state={state}），保留原状态。")
            except Exception as exc:  # noqa: BLE001 - 单群读秒失败不影响整轮
                self._say(f"代表格续读失败（忽略）：{type(exc).__name__}: {exc}")
            finally:
                self._close_panel(response if response is not None else image)
        return probed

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
        earliest = blueprint.earliest_maturity()
        try:
            self.runner.observed_maturity_at = earliest
        except Exception:  # noqa: BLE001
            pass
        if earliest is None:
            self._say("下一轮唤醒：暂无未成熟倒计时（按默认节奏）。")
        else:
            remaining = max(0.0, earliest - self._now())
            self._say(f"下一轮唤醒：约 {int(remaining)} 秒后（min growing.maturity_at）。")
