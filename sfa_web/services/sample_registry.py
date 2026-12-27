"""Gate 18A：自进化样本字典服务。

职责：
  · DB `sample_assets` 元数据读写 + 持久化图片路径解析（防路径穿越）；
  · 启动幂等同步：包内唯一内置样本 + `users/<uid>/` 存量样本；
  · 种子模板解析（设备级 → 全局共享 → 用户存量命名/自定义 → 内置预设 → 预设兜底）；
  · 自动种植/采集样本的轻量命中/失配计数缓冲与批量回写；
  · 管理员样本 CRUD、图片替换、转正为全局共享、自进化策略读写。

约束：
  · 不修改任何模板匹配/OCR 阈值与原生兜底路径；
  · 内置样本只登记（file_path 形如 `builtin:assets/...`），不复制文件、不可删除；
  · 旧文件路径（`users/<uid>/farm_crop_templates/...` 等）保持只读兼容。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import threading
from pathlib import Path
from typing import Any

from .. import config, db

CATEGORIES = ("crop_seed", "crop_stage", "global_ui", "order_ui", "board", "page", "model")
CATEGORY_LABELS = {
    "crop_seed": "作物种子",
    "crop_stage": "成长阶段",
    "global_ui": "全局 UI",
    "order_ui": "订单 UI",
    "board": "底板边界",
    "page": "页面基准",
    "model": "视觉模型",
}
SCOPES = ("builtin", "global", "user")
SCOPE_LABELS = {"builtin": "内置", "global": "全局共享", "user": "用户私有"}
STATUSES = ("candidate", "active", "promoted", "deprecated", "rejected")
STATUS_LABELS = {"candidate": "待审候选", "active": "生效", "promoted": "已转正",
                 "deprecated": "已停用", "rejected": "已拒绝"}
SOURCES = ("builtin", "manual", "capture", "vlm", "ocr", "auto_learn")
SOURCE_LABELS = {
    "builtin": "内置",
    "manual": "人工",
    "capture": "采集",
    "vlm": "VLM",
    "ocr": "OCR",
    "auto_learn": "自动采集",
}
MAX_UPLOAD_BYTES = 8 * 1024 * 1024

POLICY_DEFAULTS = {
    "sample_auto_collect_enabled": True,
    "sample_auto_promote_mode": "manual",   # manual | auto
    "sample_auto_promote_hits": 3,
    "farm_grid_model_beta_default": True,
    "farm_vlm_assist_default": True,
    # Gate 18C / 20G：旧台账三档字段仅保留只读兼容（UI 已移除）；默认 off 走纯单批
    "hetero_ledger_mode": "off",            # off | shadow | active（旧字段兼容）
    "hetero_convergence_minutes": 15,       # 0 ~ 120（蓝图引擎与经典兜底共用）
    # Gate 20G：默认 24 格蓝图引擎；运行期连续异常 3 次自动临时降级经典引擎兜底
    "farm_engine_mode": "blueprint",        # blueprint（默认）| legacy（兜底兼容）
}
HETERO_LEDGER_MODES = ("off", "shadow", "active")
HETERO_CONVERGENCE_RANGE = (0, 120)
FARM_ENGINE_MODES = ("legacy", "blueprint")
DELETED_BUILTINS_KEY = "deleted_builtin_keys"
# Gate 18C：新增配置项写入既有 `system_settings`（不新增表 / 不改 DB 版本）
_SYSTEM_SETTING_KEYS = ("hetero_ledger_mode", "hetero_convergence_minutes",
                        "farm_engine_mode", DELETED_BUILTINS_KEY)


def _system_setting(key: str, default: str = "") -> str:
    row = db.q1("SELECT value FROM system_settings WHERE key = ?", (key,))
    if row is None or row.get("value") is None:
        return default
    return str(row["value"])


def _set_system_setting(key: str, value: str) -> None:
    db.ex(
        "INSERT INTO system_settings(key, value, updated_by, updated_at) VALUES (?, ?, 'sample_registry', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, str(value), _now()))
_POLICY_KEYS = tuple(POLICY_DEFAULTS)

_TYPE_ORDER_UI = (
    "entry", "entry_delivery", "timer", "ready", "panel", "close",
    "refreshing", "submit", "backpack",
)
_LABEL_ORDER_UI = {
    "entry": "花园订单 · 入口文字",
    "entry_delivery": "花园订单 · 入口文字（另一角度）",
    "timer": "花园订单 · 倒计时",
    "ready": "花园订单 · 提交绿勾",
    "panel": "花园订单 · 标题",
    "close": "花园订单 · 关闭按钮",
    "refreshing": "花园订单 · 刷新中",
    "submit": "花园订单 · 提交按钮",
    "backpack": "我的花园 · 背包",
}
_LABEL_GLOBAL_UI = {
    "basket": "收获 · 篮子",
    "seedbar_top": "作物栏顶部边界",
    "harvest_label": "收获 · 可收获提示",
    "countdown_clock": "作物 · 倒计时图标",
    "go_space": "花园 · 前往星空",
    "return_garden": "星空 · 返回花园",
    "seedbar": "作物栏（历史内置）",
    "garden_house": "花园小屋（历史内置）",
    "sign": "花园标识（历史内置）",
}
_LABEL_FRIEND_UI = {
    "friends_button": "我的花园 · 好友",
    "return_home": "好友花园 · 回家",
    "return_home_v2": "好友花园 · 回家（旧版）",
    "list_title": "好友列表 · 标题",
    "large_scissors": "好友列表 · 大剪刀",
    "small_scissors": "好友列表 · 小剪刀",
    "list_scissors": "好友列表 · 列表剪刀",
    "board_rim_1": "好友花园 · 底板边缘 1",
    "board_rim_2": "好友花园 · 底板边缘 2",
    "board_rim_wide_1": "好友花园 · 宽底板边缘 1",
    "board_rim_wide_2": "好友花园 · 宽底板边缘 2",
}
_LABEL_ROOT_UI = {
    "clear_icon": "样本预览 · 清除图标",
    "search_icon": "样本预览 · 搜索图标",
    "title_reference": "样本预览 · 标题参考图",
}
_LABEL_STAGE = {
    "white_sprout": "白色花 · 幼苗模板",
    "white_bud": "白色花 · 花苞模板",
    "white_mature": "白色花 · 成熟模板",
}
_LABEL_PAGES = {
    "own-garden": "我的花园",
    "garden-orders": "花园订单",
    "friend-garden": "好友花园",
    "friend-list": "好友列表",
    "star-search": "星空寻友",
    "douyin-comments": "抖音评论或消息（历史）",
}

FARM_REF = (852, 1920)
ORDER_REF = (1260, 2844)
FRIEND_REF = (1260, 1422)


def _now() -> int:
    return db.now()


def assets_root() -> Path:
    from ..adapter import core

    return core.assets_root()


def repo_root() -> Path:
    return assets_root().parent


def data_dir() -> Path:
    return Path(config.get().data_dir)


def samples_root() -> Path:
    return data_dir() / "samples"


def ensure_dirs() -> None:
    root = samples_root()
    for sub in ("global", "users", "candidates"):
        (root / sub).mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 路径编码与防穿越

def _encode_builtin(path: Path) -> str:
    rel = path.resolve().relative_to(repo_root().resolve()).as_posix()
    return "builtin:" + rel


def _encode_data(path: Path) -> str:
    rel = path.resolve().relative_to(data_dir().resolve()).as_posix()
    return "data:" + rel


def resolve_file_path(file_path: str) -> Path:
    """把 DB 中的 file_path 解析为真实路径，并拦截路径穿越与非白名单目录。"""
    token = str(file_path or "").strip()
    if token.startswith("builtin:"):
        rel = token[len("builtin:"):]
        root = assets_root().resolve()
        target = (repo_root() / rel).resolve()
        if not target.is_relative_to(root):
            raise ValueError("样本路径不在内置资源目录内")
        return target
    if token.startswith("data:"):
        rel = token[len("data:"):]
        root = data_dir().resolve()
        target = (root / rel).resolve()
        if not target.is_relative_to(root):
            raise ValueError("样本路径不在数据目录内")
        return target
    raise ValueError("样本路径格式无效")


# ---------------------------------------------------------------- 内置样本目录

def builtin_catalog() -> list[dict[str, Any]]:
    """枚举包内唯一内置样本（重复副本只登记 canonical 路径）。"""
    from ..farm_core import crops as crops_mod
    from ..farm_core import friend_icons as icons_api

    root = assets_root()
    items: list[dict[str, Any]] = []

    def add(category: str, name: str, rel: str, *, ref=FARM_REF, key: str = "",
            threshold: float | None = None, params: dict[str, Any] | None = None,
            note: str = "") -> None:
        path = root.parent / rel
        if not path.is_file():
            return
        width, height = ref
        if category not in ("model",):
            try:
                from PIL import Image

                with Image.open(path) as image:
                    width, height = image.size
            except Exception:  # noqa: BLE001 - 读取失败的样本不登记
                return
        roi: list[float] = []
        if key and key in icons_api.REGIONS:
            region = icons_api.REGIONS[key]
            ref_size = icons_api.reference(key)
            if region and ref_size[0] and ref_size[1]:
                roi = [round(region[0] / ref_size[0], 4), round(region[1] / ref_size[1], 4),
                       round(region[2] / ref_size[0], 4), round(region[3] / ref_size[1], 4)]
        items.append({
            "category": category,
            "name": name,
            "scope": "builtin",
            "owner_user_id": None,
            "status": "active",
            "source": "builtin",
            "file_path": "builtin:" + rel,
            "thumb_path": "",
            "width": width,
            "height": height,
            "ref_width": ref[0],
            "ref_height": ref[1],
            "roi": roi,
            "threshold": threshold,
            "params": {"key": key or Path(rel).stem, **(params or {})},
            "note": note,
        })

    # 1) 作物种子（13 预设）
    for name, (minutes, filename) in crops_mod.PRESETS.items():
        add("crop_seed", name, f"assets/farm/{filename}", ref=FARM_REF, key=Path(filename).stem,
            threshold=0.95, params={"crop": name, "minutes": int(minutes), "file": filename})

    # 2) 成长阶段（白花模板）
    for key, label in _LABEL_STAGE.items():
        add("crop_stage", label, f"assets/farm/{key}.png", ref=FARM_REF, key=key, threshold=None)

    # 3) 订单 UI
    for key in _TYPE_ORDER_UI:
        rel = f"assets/farm/{key}.png"
        if not (root.parent / rel).is_file():
            rel = f"assets/orders/{key}.png"
        add("order_ui", _LABEL_ORDER_UI[key], rel, ref=ORDER_REF, key=key,
            threshold=float(icons_api.THRESHOLDS.get(key, 0.88)))

    # 4) 全局 UI（farm / friend / 根目录诊断辅助）
    for key, label in _LABEL_GLOBAL_UI.items():
        add("global_ui", label, f"assets/farm/{key}.png", ref=FARM_REF, key=key,
            threshold=float(icons_api.THRESHOLDS[key]) if key in icons_api.THRESHOLDS else None)
    for key, label in _LABEL_FRIEND_UI.items():
        add("global_ui", label, f"assets/friend/{key}.png", ref=FRIEND_REF, key=key,
            threshold=float(icons_api.THRESHOLDS[key]) if key in icons_api.THRESHOLDS else None)
    for key, label in _LABEL_ROOT_UI.items():
        add("global_ui", label, f"assets/{key}.png", ref=FARM_REF, key=key)

    # 5) 底板边界
    add("board", "地块底板边界", "assets/farm/ground_edge.png", ref=FARM_REF, key="ground_edge",
        threshold=0.90)
    add("board", "地块底板边界掩码", "assets/farm/ground_edge_mask.png", ref=FARM_REF,
        key="ground_edge_mask")

    # 6) 页面基准
    page_dir = root / "page_redetect"
    if page_dir.is_dir():
        for path in sorted(page_dir.glob("*.jpg")):
            add("page", _LABEL_PAGES.get(path.stem, path.stem),
                f"assets/page_redetect/{path.name}", ref=(0, 0), key=path.stem)

    # 7) 地块线性模型
    add("model", "地块视觉补识别模型（Beta）", "assets/farm/grid_model.json",
        ref=(0, 0), key="grid_model", params={"features": 180,
                                              "threshold": 0.55, "soil_threshold": 0.15})
    return items


# ---------------------------------------------------------------- DB 基础

_FIELDS = (
    "id", "category", "name", "scope", "owner_user_id", "status", "source",
    "file_path", "thumb_path", "width", "height", "ref_width", "ref_height",
    "roi_json", "threshold", "params_json", "device_fingerprint", "screen_size",
    "hit_count", "miss_count", "last_hit_at", "last_miss_at", "promoted_from",
    "note", "created_by", "created_at", "updated_at",
)


def _row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    record = dict(row)
    try:
        record["roi"] = json.loads(record.get("roi_json") or "[]")
    except (TypeError, ValueError):
        record["roi"] = []
    try:
        record["params"] = json.loads(record.get("params_json") or "{}")
    except (TypeError, ValueError):
        record["params"] = {}
    if record.get("scope") != "builtin":
        record["owner_user_id"] = (int(record["owner_user_id"])
                                   if record.get("owner_user_id") else None)
    return record


def sample_to_dict(record: dict[str, Any] | None, *, include_path: bool = True) -> dict[str, Any] | None:
    if record is None:
        return None
    out = {
        "id": int(record["id"]),
        "category": record["category"],
        "category_label": CATEGORY_LABELS.get(record["category"], record["category"]),
        "name": record["name"],
        "scope": record["scope"],
        "scope_label": SCOPE_LABELS.get(record["scope"], record["scope"]),
        "owner_user_id": record.get("owner_user_id"),
        "status": record["status"],
        "status_label": STATUS_LABELS.get(record["status"], record["status"]),
        "source": record["source"],
        "source_label": SOURCE_LABELS.get(record["source"], record["source"]),
        "width": int(record.get("width") or 0),
        "height": int(record.get("height") or 0),
        "ref_width": int(record.get("ref_width") or 0),
        "ref_height": int(record.get("ref_height") or 0),
        "roi": record.get("roi") or [],
        "roi_json": record.get("roi_json") or "[]",
        "threshold": record.get("threshold"),
        "params": record.get("params") or {},
        "note": record.get("note") or "",
        "device_fingerprint": record.get("device_fingerprint") or "",
        "screen_size": record.get("screen_size") or "",
        "hit_count": int(record.get("hit_count") or 0),
        "miss_count": int(record.get("miss_count") or 0),
        "last_hit_at": int(record.get("last_hit_at") or 0),
        "last_miss_at": int(record.get("last_miss_at") or 0),
        "promoted_from": int(record.get("promoted_from") or 0),
        "created_at": int(record.get("created_at") or 0),
        "updated_at": int(record.get("updated_at") or 0),
        "image_url": f"/api/v1/admin/samples/{int(record['id'])}/image?v={int(record.get('updated_at') or 0)}",
    }
    if include_path:
        out["file_path"] = record.get("file_path") or ""
    return out


def _identity(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record["category"], record["name"], record["scope"],
        int(record.get("owner_user_id") or 0),
        str(record.get("device_fingerprint") or ""),
        str(record.get("screen_size") or ""),
        record["status"],
    )


def _record_file_defaults(record: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    if path is not None and path.is_file():
        try:
            from PIL import Image

            with Image.open(path) as image:
                record.setdefault("width", 0)
                record.setdefault("height", 0)
                if not record["width"] or not record["height"]:
                    record["width"], record["height"] = image.size
        except Exception:  # noqa: BLE001
            pass
    return record


def _insert_or_update(conn: Any, record: dict[str, Any]) -> int:
    path = None
    try:
        path = resolve_file_path(record["file_path"])
    except (KeyError, ValueError):
        path = None
    record = _record_file_defaults(record, path)
    existing = conn.execute(
        "SELECT * FROM sample_assets WHERE category=? AND name=? AND scope=?"
        " AND COALESCE(owner_user_id,0)=? AND device_fingerprint=? AND screen_size=?"
        " AND status=?",
        _identity(record),
    ).fetchone()
    now = _now()
    roi_json = record.get("roi_json")
    if roi_json is None:
        roi_json = json.dumps(record.get("roi") or [], ensure_ascii=False)
    params_json = record.get("params_json")
    if params_json is None:
        params_json = json.dumps(record.get("params") or {}, ensure_ascii=False)
    if existing is not None:
        # Gate 19B：内置/存量同步不得覆盖管理员自定义的成熟时间（params.minutes）
        try:
            incoming_params = json.loads(params_json)
            existing_params = json.loads(existing["params_json"] or "{}")
        except (TypeError, ValueError):
            incoming_params, existing_params = {}, {}
        if (isinstance(incoming_params, dict) and isinstance(existing_params, dict)
                and "minutes" in existing_params and "minutes" in incoming_params):
            incoming_params["minutes"] = existing_params["minutes"]
            params_json = json.dumps(incoming_params, ensure_ascii=False)
        conn.execute(
            "UPDATE sample_assets SET source=?, file_path=?, width=?, height=?,"
            " ref_width=?, ref_height=?, roi_json=?, threshold=?, params_json=?, note=?,"
            " updated_at=? WHERE id=?",
            (
                record.get("source") or existing["source"],
                record["file_path"],
                int(record.get("width") or 0),
                int(record.get("height") or 0),
                int(record.get("ref_width") or 0),
                int(record.get("ref_height") or 0),
                roi_json,
                record.get("threshold"),
                params_json,
                record.get("note") or "",
                now,
                int(existing["id"]),
            ),
        )
        return int(existing["id"])
    cursor = conn.execute(
        "INSERT INTO sample_assets(category, name, scope, owner_user_id, status, source,"
        " file_path, thumb_path, width, height, ref_width, ref_height, roi_json, threshold,"
        " params_json, device_fingerprint, screen_size, promoted_from, note, created_by,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            record["category"], record["name"], record["scope"],
            int(record["owner_user_id"]) if record.get("owner_user_id") else None,
            record.get("status") or "active",
            record.get("source") or "manual",
            record["file_path"],
            record.get("thumb_path") or "",
            int(record.get("width") or 0),
            int(record.get("height") or 0),
            int(record.get("ref_width") or 0),
            int(record.get("ref_height") or 0),
            roi_json,
            record.get("threshold"),
            params_json,
            str(record.get("device_fingerprint") or ""),
            str(record.get("screen_size") or ""),
            int(record.get("promoted_from") or 0),
            record.get("note") or "",
            int(record.get("created_by") or 0),
            now, now,
        ),
    )
    return int(cursor.lastrowid)


# ---------------------------------------------------------------- 启动幂等同步

def _sync_users(conn: Any) -> int:
    """扫描 users/<uid>/ 存量样本并幂等登记（不移动/不改写旧文件）。"""
    ensure_dirs()
    added = 0
    users_dir = data_dir() / "users"
    if not users_dir.is_dir():
        return 0
    from ..farm_core import crops as crops_mod

    preset_by_file = {filename: name for name, (_, filename) in crops_mod.PRESETS.items()}
    custom_hashes = {
        hashlib.sha256(name.encode("utf-8")).hexdigest()[:24]: name
        for name in (*crops_mod.PRESETS, crops_mod.CUSTOM)
    }
    for user_dir in sorted(users_dir.iterdir()):
        if not user_dir.is_dir() or not user_dir.name.isdigit():
            continue
        uid = int(user_dir.name)

        def register(record: dict[str, Any], uid: int = uid) -> None:
            nonlocal added
            try:
                path = resolve_file_path(record["file_path"])
            except ValueError:
                return
            if not path.is_file():
                return
            conn_record = dict(record)
            conn_record.setdefault("ref_width", FARM_REF[0])
            conn_record.setdefault("ref_height", FARM_REF[1])
            before = conn.execute(
                "SELECT id FROM sample_assets WHERE category=? AND name=? AND scope='user'"
                " AND COALESCE(owner_user_id,0)=? AND device_fingerprint='' AND screen_size=''"
                " AND status='active'",
                (conn_record["category"], conn_record["name"], uid),
            ).fetchone()
            _insert_or_update(conn, conn_record)
            if before is None:
                added += 1

        # 1) 自定义作物种子：farm_custom_seed.png
        custom_seed = user_dir / "farm_custom_seed.png"
        if custom_seed.is_file():
            register({
                "category": "crop_seed", "name": crops_mod.CUSTOM, "scope": "user",
                "owner_user_id": uid, "status": "active", "source": "capture",
                "file_path": _encode_data(custom_seed), "threshold": 0.95,
                "params": {"origin": "farm_custom_seed", "crop": crops_mod.CUSTOM},
                "ref_width": FARM_REF[0], "ref_height": FARM_REF[1],
            })
        # 2) farm_crop_templates/<filename> 与 named/crop-<名>.png
        templates = user_dir / "farm_crop_templates"
        if templates.is_dir():
            for path in sorted(templates.glob("*.png")):
                crop_name = preset_by_file.get(path.name)
                if not crop_name:
                    continue
                register({
                    "category": "crop_seed", "name": crop_name, "scope": "user",
                    "owner_user_id": uid, "status": "active", "source": "capture",
                    "file_path": _encode_data(path), "threshold": 0.95,
                    "params": {"origin": "farm_crop_templates", "crop": crop_name},
                })
            named = templates / "named"
            if named.is_dir():
                for path in sorted(named.glob("crop-*.png")):
                    crop_name = path.stem[len("crop-"):]
                    if not crop_name:
                        continue
                    register({
                        "category": "crop_seed", "name": crop_name, "scope": "user",
                        "owner_user_id": uid, "status": "active", "source": "capture",
                        "file_path": _encode_data(path), "threshold": 0.95,
                        "params": {"origin": "named", "crop": crop_name},
                    })
        # 3) 设备播种样本（page_positions/<hash64>-<cropHash24>.png）
        positions = user_dir / "page_positions"
        if positions.is_dir():
            for path in sorted(positions.glob("*.png")):
                stem = path.stem
                if len(stem) != 64 + 1 + 24 or stem[64] != "-":
                    continue
                crop_hash = stem.split("-", 1)[1]
                crop_name = custom_hashes.get(crop_hash, f"设备作物-{crop_hash[:8]}")
                register({
                    "category": "crop_seed", "name": crop_name, "scope": "user",
                    "owner_user_id": uid, "status": "active", "source": "capture",
                    "file_path": _encode_data(path), "threshold": 0.95,
                    "params": {"origin": "device_seed", "crop": crop_name},
                })
        # 4) friend_icons/*.json（按 base64 版本解码为 PNG 登记到用户目录）
        icons = user_dir / "friend_icons"
        if icons.is_dir():
            for path in sorted(icons.glob("*.json")):
                try:
                    versions = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(versions, list):
                        continue
                except (OSError, ValueError):
                    continue
                for index, raw in enumerate(versions, 1):
                    try:
                        patch = base64.b64decode(raw, validate=True)
                        from PIL import Image

                        with Image.open(io.BytesIO(patch)) as image:
                            width, height = image.size
                    except Exception:  # noqa: BLE001
                        continue
                    target = samples_root() / "users" / str(uid) / "global_ui" / (
                        f"friend-{path.stem[:12]}-v{index}.png")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not target.is_file():
                        target.write_bytes(patch)
                    register({
                        "category": "global_ui",
                        "name": f"自定义识别模板 {path.stem[:8]}-v{index}",
                        "scope": "user", "owner_user_id": uid, "status": "active",
                        "source": "manual", "file_path": _encode_data(target),
                        "width": width, "height": height,
                        "ref_width": FARM_REF[0], "ref_height": FARM_REF[1],
                        "params": {"origin": "friend_icons", "store": path.stem,
                                   "version": index},
                    })
        # 5) friend_crop_templates/**/*.png（成熟期/成长期采集作物样本）
        friend_templates = user_dir / "friend_crop_templates"
        if friend_templates.is_dir():
            for path in sorted(friend_templates.rglob("*.png")):
                if path.name == "custom.png":
                    title = crops_mod.CUSTOM
                elif path.stem.startswith("crop-"):
                    title = path.stem[len("crop-"):]
                else:
                    title = preset_by_file.get(path.name, path.stem)
                register({
                    "category": "crop_stage", "name": title, "scope": "user",
                    "owner_user_id": uid, "status": "active", "source": "capture",
                    "file_path": _encode_data(path), "ref_width": FARM_REF[0],
                    "ref_height": FARM_REF[1],
                    "params": {"origin": "friend_crop_templates"},
                })
    return added


def _builtin_stable_key(params: Any, file_path: Any) -> str:
    """Gate 18C：内置样本的稳定标识键（params.builtin_key / params.key / 内置文件名）。

    用于跨 `sync_catalog()` 识别同一条内置记录（即使管理员已改名、改分类、替换图片或停用）。
    """
    data = params if isinstance(params, dict) else {}
    for field in ("builtin_key", "key"):
        value = str(data.get(field) or "").strip()
        if value:
            return value
    token = str(file_path or "").strip()
    if token.startswith("builtin:"):
        rel = token[len("builtin:"):]
        return Path(rel).stem if rel else ""
    return ""


def deleted_builtin_keys() -> list[str]:
    """Gate 18C：管理员隐藏/删除的内置样本键抑制列表（存入 system_settings）。"""
    raw = _system_setting(DELETED_BUILTINS_KEY, "[]")
    try:
        data = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item).strip() for item in data if str(item).strip()]


def _save_deleted_builtin_keys(keys: list[str]) -> None:
    unique = sorted({str(item).strip() for item in keys if str(item).strip()})
    _set_system_setting(DELETED_BUILTINS_KEY, json.dumps(unique, ensure_ascii=False))


def suppress_builtin_key(key: str) -> None:
    key = str(key or "").strip()
    if not key:
        return
    keys = deleted_builtin_keys()
    if key not in keys:
        keys.append(key)
        _save_deleted_builtin_keys(keys)


def restore_builtin_defaults() -> dict[str, int]:
    """Gate 18C：清空内置样本抑制列表并重新同步（校准工具箱「恢复默认内置样本」）。"""
    _save_deleted_builtin_keys([])
    return sync_catalog(force=True)


def sync_catalog(*, force: bool = False) -> dict[str, int]:
    """启动幂等同步内置样本与用户存量样本。

    Gate 18C：内置样本行一旦存在则**保留管理员全部自定义修改**（改名/分类/状态/
    阈值/ROI/参数/备注/替换图片），同步只补缺失项；被删除的内置键记入抑制列表，
    后续同步不再复活（包内 `assets/` 原文件始终完好）。
    """
    ensure_dirs()
    builtins = builtin_catalog()
    suppressed = set(deleted_builtin_keys())
    with db.tx() as conn:
        before = conn.execute("SELECT count(*) FROM sample_assets").fetchone()[0]
        existing_builtins: dict[str, dict[str, Any]] = {}
        for row in conn.execute("SELECT * FROM sample_assets WHERE scope='builtin'").fetchall():
            record = _row(row)
            if record is None:
                continue
            key = _builtin_stable_key(record.get("params"), record.get("file_path"))
            if key and key not in existing_builtins:
                existing_builtins[key] = record
        now = _now()
        for record in builtins:
            record = dict(record)
            record.setdefault("owner_user_id", None)
            params = dict(record.get("params") or {})
            key = _builtin_stable_key(params, record.get("file_path"))
            if key and key in suppressed:
                stale = existing_builtins.pop(key, None)
                if stale is not None:
                    conn.execute("DELETE FROM sample_assets WHERE id = ?", (int(stale["id"]),))
                continue
            existing = existing_builtins.get(key) if key else None
            if existing is not None:
                # 保留管理员自定义修改，只补齐稳定键标记（不覆盖任何可编辑字段）
                current_params = dict(existing.get("params") or {})
                if current_params.get("builtin_key") != key:
                    current_params["builtin_key"] = key
                    conn.execute(
                        "UPDATE sample_assets SET params_json=?, updated_at=? WHERE id=?",
                        (json.dumps(current_params, ensure_ascii=False), now,
                         int(existing["id"])))
                continue
            if key:
                params["builtin_key"] = key
            record["params"] = params
            record["params_json"] = json.dumps(params, ensure_ascii=False)
            new_id = _insert_or_update(conn, record)
            if key:
                fresh = conn.execute("SELECT * FROM sample_assets WHERE id=?", (new_id,)).fetchone()
                row = _row(fresh) if fresh is not None else None
                if row is not None:
                    existing_builtins[key] = row
        added_users = _sync_users(conn)
        after = conn.execute("SELECT count(*) FROM sample_assets").fetchone()[0]
        builtin_count = conn.execute(
            "SELECT count(*) FROM sample_assets WHERE scope='builtin'").fetchone()[0]
    return {"builtin": int(builtin_count), "added": int(after - before),
            "user_added": int(added_users), "total": int(after)}


# ---------------------------------------------------------------- 查询与过滤

def list_samples(*, category: str = "", scope: str = "", status: str = "",
                 q: str = "", owner_user_id: int | None = None) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if category:
        cats = [item.strip() for item in str(category).split(",") if item.strip()]
        if cats:
            clauses.append(f"category IN ({','.join('?' for _ in cats)})")
            params.extend(cats)
    if scope:
        clauses.append("scope = ?")
        params.append(scope)
    if status:
        statuses = [item.strip() for item in str(status).split(",") if item.strip()]
        if statuses:
            clauses.append(f"status IN ({','.join('?' for _ in statuses)})")
            params.extend(statuses)
    if q:
        clauses.append("(name LIKE ? OR note LIKE ? OR params_json LIKE ?)")
        like = "%" + str(q).strip() + "%"
        params.extend([like, like, like])
    if owner_user_id is not None:
        clauses.append("(scope != 'user' OR owner_user_id = ? OR owner_user_id IS NULL)")
        params.append(int(owner_user_id))
    sql = "SELECT * FROM sample_assets"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += (" ORDER BY CASE category WHEN 'crop_seed' THEN 0 WHEN 'crop_stage' THEN 1"
            " WHEN 'global_ui' THEN 2 WHEN 'order_ui' THEN 3 WHEN 'board' THEN 4"
            " WHEN 'page' THEN 5 ELSE 6 END,"
            " CASE scope WHEN 'builtin' THEN 0 WHEN 'global' THEN 1 ELSE 2 END, name, id")
    rows = db.q(sql, tuple(params))
    out = []
    for row in rows:
        record = _row(row)
        if record is not None:
            out.append(sample_to_dict(record))
    return out


def get_sample(sample_id: int) -> dict[str, Any] | None:
    row = db.q1("SELECT * FROM sample_assets WHERE id = ?", (int(sample_id),))
    return _row(row)


def kpi_counts() -> dict[str, int]:
    rows = db.q("SELECT category, status, count(*) AS n FROM sample_assets GROUP BY category, status")
    total = crop_seed = ui = candidates = 0
    for row in rows:
        n = int(row["n"])
        total += n
        if row["category"] == "crop_seed":
            crop_seed += n
        if row["category"] in ("global_ui", "order_ui"):
            ui += n
        if row["status"] == "candidate":
            candidates += n
    return {"total": total, "crop_seed": crop_seed, "ui": ui, "candidates": candidates}


# ---------------------------------------------------------------- 命中/失配计数缓冲

_counter_lock = threading.Lock()
_counter_buffer: dict[int, dict[str, Any]] = {}


def _buffer_counter(sample_id: int | None, *, hit: bool) -> None:
    if not sample_id:
        return
    size = int(sample_id)
    now = _now()
    with _counter_lock:
        item = _counter_buffer.setdefault(size, {"hits": 0, "misses": 0, "at": 0})
        if hit:
            item["hits"] += 1
            item["at"] = now
        else:
            item["misses"] += 1
            item["at"] = now
        pending = sum(entry["hits"] + entry["misses"] for entry in _counter_buffer.values())
        if pending >= 25:
            _flush_counters_locked(now)


def flush_counters() -> None:
    with _counter_lock:
        _flush_counters_locked(_now())


def _flush_counters_locked(now: int) -> None:
    global _counter_buffer
    if not _counter_buffer:
        return
    items = _counter_buffer
    _counter_buffer = {}
    try:
        with db.tx() as conn:
            for sample_id, entry in items.items():
                hits = int(entry["hits"])
                misses = int(entry["misses"])
                stamp = int(entry["at"] or now)
                conn.execute(
                    "UPDATE sample_assets SET hit_count = hit_count + ?,"
                    " miss_count = miss_count + ?,"
                    " last_hit_at = CASE WHEN ? > 0 THEN ? ELSE last_hit_at END,"
                    " last_miss_at = CASE WHEN ? > 0 THEN ? ELSE last_miss_at END,"
                    " updated_at = updated_at WHERE id = ?",
                    (hits, misses, hits, stamp, misses, stamp, int(sample_id)),
                )
    except Exception:  # noqa: BLE001 - 计数回写失败不影响识别主链路
        pass


# ---------------------------------------------------------------- 解析

def _active_rows(category: str, name: str) -> list[dict[str, Any]]:
    rows = db.q(
        "SELECT * FROM sample_assets WHERE category=? AND name=? AND status='active'"
        " ORDER BY updated_at DESC, id DESC",
        (category, name),
    )
    return [record for row in rows if (record := _row(row)) is not None]


def _exists(record: dict[str, Any]) -> bool:
    try:
        return resolve_file_path(record["file_path"]).is_file()
    except ValueError:
        return False


def _select_seed_candidate(rows: list[dict[str, Any]], *, user_id: int | None,
                           device_fp: str, screen_size: str,
                           preset_crop: str) -> tuple[dict[str, Any] | None, str]:
    """按优先级从 active row 中选种子模板。返回 (record, source)。"""
    # 1) 设备级样本（匹配 crop_name + device + size）
    if device_fp or screen_size:
        for record in rows:
            if record["scope"] == "builtin":
                continue
            if (record.get("device_fingerprint") or "") != (device_fp or ""):
                continue
            if (record.get("screen_size") or "") != (screen_size or ""):
                continue
            if user_id is not None and record["scope"] == "user" and int(record.get("owner_user_id") or 0) != int(user_id):
                continue
            if _exists(record):
                return record, "device_sample"
    # 2) 全局共享样本
    for record in rows:
        if record["scope"] == "global" and _exists(record):
            return record, "global_sample"
    # 3) 用户私有样本
    if user_id is not None:
        for record in rows:
            if (record["scope"] == "user"
                    and int(record.get("owner_user_id") or 0) == int(user_id)
                    and _exists(record)):
                return record, "user_sample"
    # 4) 内置预设样本（仅当 crop_name 本身命中预设）
    for record in rows:
        if record["scope"] == "builtin" and _exists(record):
            return record, "builtin_sample"
    return None, ""


def _legacy_seed_file(user_id: int | None, crop_name: str, preset_crop: str) -> tuple[Path | None, str]:
    if user_id is None:
        return None, ""
    base = data_dir() / "users" / str(user_id)
    safe_name = Path(str(crop_name or "")).name
    if safe_name and safe_name == str(crop_name) and safe_name not in (".", ".."):
        named = base / "farm_crop_templates" / "named" / f"crop-{safe_name}.png"
        if named.is_file():
            return named, "user_named"
    if crop_name == "自定义作物" or preset_crop == "自定义作物":
        custom = base / "farm_custom_seed.png"
        if custom.is_file():
            return custom, "user_custom"
    from ..farm_core import crops as crops_mod

    preset = crops_mod.PRESETS.get(preset_crop) or crops_mod.PRESETS.get(crop_name)
    if preset:
        override = base / "farm_crop_templates" / preset[1]
        if override.is_file():
            return override, "user_override"
    return None, ""


def global_seed_crop_names() -> list[str]:
    """Gate 18D-Hotfix：样本字典中已转正生效（scope='global', status='active'）的作物种子名称。"""
    rows = db.q(
        "SELECT DISTINCT name FROM sample_assets WHERE category = 'crop_seed'"
        " AND scope = 'global' AND status = 'active' ORDER BY name")
    names: list[str] = []
    for row in rows:
        name = str(row.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def resolve_seed_template_info(user_id: int | None, crop_name: str, preset_crop: str = "",
                               device_fp: str = "", screen_size: str = "") -> dict[str, Any]:
    """解析种子模板绝对路径（Gate 18A 优先级）。"""
    crop_name = str(crop_name or "").strip()
    preset_crop = str(preset_crop or "").strip()
    result = {"path": "", "source": "none", "warning": "", "sample_id": None}
    if not crop_name:
        return result
    from ..farm_core import crops as crops_mod

    rows: list[dict[str, Any]] = []
    if crop_name:
        rows = _active_rows("crop_seed", crop_name)
    record, source = _select_seed_candidate(
        rows, user_id=user_id, device_fp=device_fp, screen_size=screen_size,
        preset_crop=preset_crop)
    if record is not None:
        result.update(path=str(resolve_file_path(record["file_path"])),
                      source=source, sample_id=int(record["id"]))
        _buffer_counter(int(record["id"]), hit=True)
        return result
    # 步骤 3 的文件系统兜底（未同步前也可用；兼容历史命名样本）
    legacy, legacy_source = _legacy_seed_file(user_id, crop_name, preset_crop)
    if legacy is not None:
        result.update(path=str(legacy), source=legacy_source)
        return result
    # 若 crop_name 本身是 13 预设之一，确保内置兜底
    if crop_name in crops_mod.PRESETS:
        preset = crops_mod.PRESETS[crop_name]
        builtin = assets_root() / "farm" / preset[1]
        if builtin.is_file():
            result.update(path=str(builtin), source="builtin_preset")
            return result
    # 最后才回退 preset_crop（例如 crop='黄色时光珀' + custom_name 无样本）
    if preset_crop in crops_mod.PRESETS and preset_crop != crop_name:
        preset = crops_mod.PRESETS[preset_crop]
        builtin = assets_root() / "farm" / preset[1]
        if builtin.is_file():
            result.update(path=str(builtin), source="preset_fallback",
                          warning=(f"样本字典暂未收录『{crop_name}』，等待系统自动采集或管理员维护；"
                                   f"暂用预设『{preset_crop}』模板兜底。"))
            return result
    result["warning"] = f"样本字典暂未收录『{crop_name}』，等待系统自动采集或管理员维护。"
    return result


def resolve_seed_template(user_id: int | None, crop_name: str, preset_crop: str = "",
                          device_fp: str = "", screen_size: str = "") -> str:
    """返回种子模板绝对路径；无可用样本返回空串。"""
    return str(resolve_seed_template_info(
        user_id, crop_name, preset_crop, device_fp=device_fp,
        screen_size=screen_size).get("path") or "")


def resolve_sample(category: str, name: str, *, user_id: int | None = None,
                   device_fp: str = "", screen_size: str = "") -> dict[str, Any] | None:
    """通用解析：设备/用户私有 → 全局共享 → 内置；命中则写计数缓冲。"""
    rows = _active_rows(category, name)
    if not rows:
        return None
    chosen: dict[str, Any] | None = None
    if device_fp or screen_size:
        for record in rows:
            if (record.get("device_fingerprint") or "") == (device_fp or "") \
                    and (record.get("screen_size") or "") == (screen_size or "") \
                    and _exists(record):
                chosen = record
                break
    if chosen is None and user_id is not None:
        for record in rows:
            if (record["scope"] == "user"
                    and int(record.get("owner_user_id") or 0) == int(user_id)
                    and _exists(record)):
                chosen = record
                break
    if chosen is None:
        for record in rows:
            if record["scope"] == "global" and _exists(record):
                chosen = record
                break
    if chosen is None:
        for record in rows:
            if record["scope"] == "builtin" and _exists(record):
                chosen = record
                break
    if chosen is None:
        return None
    _buffer_counter(int(chosen["id"]), hit=True)
    return chosen


def serve_sample_image(sample_id: int) -> tuple[bytes, str]:
    record = get_sample(sample_id)
    if record is None:
        raise FileNotFoundError("样本不存在")
    path = resolve_file_path(record["file_path"])
    if not path.is_file():
        raise FileNotFoundError("样本图片文件不存在")
    suffix = path.suffix.lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".bmp": "image/bmp"}.get(suffix, "application/octet-stream")
    return path.read_bytes(), mime


# ---------------------------------------------------------------- 上传 / 替换 / 转正 / 更新 / 删除

def _decode_image_base64(data: Any) -> tuple[bytes, int, int]:
    text = str(data or "").strip()
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("图片数据不是有效的 base64") from exc
    if not raw:
        raise ValueError("图片数据为空")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError("图片过大（最大 8 MB）")
    from PIL import Image

    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            width, height = image.size
            if not (4 <= width <= 4096 and 4 <= height <= 4096):
                raise ValueError("图片尺寸需在 4×4 ~ 4096×4096 之间")
            out = (image.convert("RGBA") if image.mode in ("RGBA", "LA", "P")
                   else image.convert("RGB"))
            buffer = io.BytesIO()
            out.save(buffer, format="PNG", optimize=True)
            payload = buffer.getvalue()
            return payload, width, height
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"无法解析图片：{type(exc).__name__}") from exc


def _valid_roi(value: Any) -> list[float]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except ValueError:
            value = [item.strip() for item in text.strip("[]").split(",") if item.strip()]
    if not isinstance(value, list | tuple):
        raise ValueError("ROI 必须是 4 个 0~1 之间的归一化数字")
    if len(value) == 0:
        return []
    if len(value) != 4:
        raise ValueError("ROI 必须包含 4 个值 [x1, y1, x2, y2]")
    out: list[float] = []
    for item in value:
        try:
            num = float(item)
        except (TypeError, ValueError) as exc:
            raise ValueError("ROI 必须是数字") from exc
        if not 0.0 <= num <= 1.0:
            raise ValueError("ROI 归一化坐标必须在 0~1 之间")
        out.append(round(num, 4))
    if out[2] < out[0] or out[3] < out[1]:
        raise ValueError("ROI 右下角必须不小于左上角")
    return out


def _validate_category(category: str) -> str:
    value = str(category or "").strip()
    if value not in CATEGORIES:
        raise ValueError("样本分类无效")
    return value


def _validate_name(name: str) -> str:
    value = str(name or "").strip()
    if not 1 <= len(value) <= 64:
        raise ValueError("样本名称长度必须在 1~64 个字符之间")
    if any(ch in value for ch in "\r\n\t"):
        raise ValueError("样本名称不能包含控制字符")
    return value


def _validate_threshold(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("阈值必须是数字") from exc
    if not 0.0 < num <= 1.0:
        raise ValueError("阈值必须在 0~1 之间")
    return round(num, 4)


def _safe_filename(category: str, name: str, payload: bytes) -> str:
    digest = hashlib.sha1(payload).hexdigest()[:12]
    return f"{category}-{digest}.png"


def _normalize_params(category: str, params: Any) -> dict[str, Any]:
    """Gate 19B：作物种子样本必须带「成熟时间（分钟）」—— 缺失/非法时补默认 60，范围夹紧 1~1440。"""
    data = dict(params) if isinstance(params, dict) else {}
    if str(category or "") == "crop_seed":
        raw = data.get("minutes")
        try:
            minutes = int(raw) if raw not in (None, "") else 0
        except (TypeError, ValueError):
            minutes = 0
        # 缺失 / 非法（<=0）→ 默认 60；超过上限 → 1440
        data["minutes"] = min(1440, minutes) if minutes > 0 else 60
    return data


def create_or_replace_sample(*, category: str, name: str, image_base64: str,
                             scope: str = "global", owner_user_id: int | None = None,
                             status: str = "active", source: str = "manual",
                             threshold: Any = None, roi: Any = None, note: str = "",
                             params: Any = None, ref_width: int = 0, ref_height: int = 0,
                             device_fingerprint: str = "", screen_size: str = "",
                             created_by: int = 0, shadow: bool = False) -> dict[str, Any]:
    category = _validate_category(category)
    name = _validate_name(name)
    if scope not in ("global", "user"):
        raise ValueError("只能上传到全局共享或用户私有作用域")
    if scope == "user":
        if not owner_user_id:
            raise ValueError("用户私有样本必须指定 owner_user_id")
    else:
        owner_user_id = None
    if status not in STATUSES:
        raise ValueError("样本状态无效")
    if source not in SOURCES or source == "builtin":
        raise ValueError("样本来源无效")
    payload, width, height = _decode_image_base64(image_base64)
    roi_list = _valid_roi(roi)
    threshold_value = _validate_threshold(threshold)
    params = _normalize_params(category, params)
    if ref_width <= 0 or ref_height <= 0:
        ref_width, ref_height = FARM_REF
    ensure_dirs()
    if shadow:
        # Gate 18B：自动采集候选用影子目录 samples/candidates/，转正时再复制到 global/
        folder = candidates_dir()
    elif scope == "global":
        folder = samples_root() / "global" / category
    else:
        folder = samples_root() / "users" / str(int(owner_user_id)) / category
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / _safe_filename(category, name, payload)
    target.write_bytes(payload)
    params_json = json.dumps(params, ensure_ascii=False)
    with db.tx() as conn:
        sample_id = _insert_or_update(conn, {
            "category": category, "name": name, "scope": scope,
            "owner_user_id": owner_user_id, "status": status, "source": source,
            "file_path": _encode_data(target), "width": width, "height": height,
            "ref_width": int(ref_width), "ref_height": int(ref_height),
            "roi_json": json.dumps(roi_list, ensure_ascii=False),
            "threshold": threshold_value, "params_json": params_json,
            "device_fingerprint": str(device_fingerprint or ""),
            "screen_size": str(screen_size or ""), "note": str(note or "")[:500],
            "created_by": int(created_by or 0), "promoted_from": 0,
        })
    return sample_to_dict(get_sample(sample_id)) or {}


def update_sample(sample_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    record = get_sample(sample_id)
    if record is None:
        raise FileNotFoundError("样本不存在")
    updates: dict[str, Any] = {}
    if "name" in fields:
        # Gate 18C：内置样本同样允许管理员改名 / 改分类（sync_catalog 以 builtin_key 识别，不会回滚）
        updates["name"] = _validate_name(fields["name"])
    if "category" in fields:
        updates["category"] = _validate_category(fields["category"])
    if "status" in fields:
        value = str(fields["status"] or "")
        if value not in STATUSES:
            raise ValueError("样本状态无效")
        updates["status"] = value
    if "threshold" in fields:
        updates["threshold"] = _validate_threshold(fields["threshold"])
    if "roi_json" in fields or "roi" in fields:
        roi = _valid_roi(fields.get("roi_json", fields.get("roi")))
        updates["roi_json"] = json.dumps(roi, ensure_ascii=False)
    if "note" in fields:
        updates["note"] = str(fields.get("note") or "")[:500]
    if "params_json" in fields or "params" in fields:
        params = fields.get("params_json", fields.get("params"))
        if isinstance(params, str):
            try:
                params = json.loads(params) if params.strip() else {}
            except ValueError as exc:
                raise ValueError("params 必须是 JSON 对象") from exc
        if not isinstance(params, dict):
            raise ValueError("params 必须是 JSON 对象")
        if record["scope"] == "builtin":
            # Gate 18C：保留内置样本稳定键（builtin_key / key），确保 sync_catalog 可继续识别
            existing_params = dict(record.get("params") or {})
            for marker in ("builtin_key", "key"):
                if marker not in params and marker in existing_params:
                    params[marker] = existing_params[marker]
        updates["params_json"] = json.dumps(params, ensure_ascii=False)
    final_category = str(updates.get("category") or record["category"])
    if final_category == "crop_seed":
        if "params_json" in updates:
            current = json.loads(updates["params_json"])
        else:
            current = dict(record.get("params") or {})
        normalized = _normalize_params("crop_seed", current)
        if json.dumps(normalized, ensure_ascii=False) != json.dumps(current, ensure_ascii=False):
            updates["params_json"] = json.dumps(normalized, ensure_ascii=False)
    if not updates:
        return sample_to_dict(record) or {}
    updates["updated_at"] = _now()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    try:
        with db.tx() as conn:
            conn.execute(f"UPDATE sample_assets SET {assignments} WHERE id = ?",
                         (*updates.values(), int(sample_id)))
    except Exception as exc:  # noqa: BLE001 - 唯一索引冲突转为用户可读错误
        raise ValueError("同分类/作用域/设备的样本名称已存在或更新冲突") from exc
    return sample_to_dict(get_sample(sample_id)) or {}


def replace_sample_image(sample_id: int, image_base64: str, *,
                         actor_id: int = 0) -> dict[str, Any]:
    """替换样本图片（Gate 18C：内置样本同样原位替换）。

    内置样本的新图写入 `samples/global/<category>/` 并更新该行 `file_path`（绝不改动
    包内 `sfa_web/assets/` 原文件）；`sync_catalog()` 以 builtin_key 识别该行，不会回滚。
    """
    record = get_sample(sample_id)
    if record is None:
        raise FileNotFoundError("样本不存在")
    payload, width, height = _decode_image_base64(image_base64)
    ensure_dirs()
    if record["scope"] == "builtin":
        folder = samples_root() / "global" / record["category"]
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / _safe_filename(record["category"], record["name"], payload)
        target.write_bytes(payload)
        old_token = str(record.get("file_path") or "").strip()
        with db.tx() as conn:
            conn.execute(
                "UPDATE sample_assets SET file_path=?, width=?, height=?, updated_at=? WHERE id=?",
                (_encode_data(target), width, height, _now(), int(sample_id)),
            )
            if old_token.startswith("data:"):
                _discard_unreferenced_files(conn, [old_token], exclude_id=int(sample_id))
        return sample_to_dict(get_sample(sample_id)) or {}
    try:
        old_path = resolve_file_path(record["file_path"])
    except ValueError as exc:
        raise ValueError("原样本路径不可用，请改用上传新样本") from exc
    target = old_path
    replaced_legacy = False
    if old_path.is_relative_to(samples_root().resolve()):
        old_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.write_bytes(payload)
    else:
        # 旧存量文件不在 samples 管理目录：把新图落到 samples/users/<uid>/<category>/
        if record["scope"] == "user" and record.get("owner_user_id"):
            folder = samples_root() / "users" / str(int(record["owner_user_id"])) / record["category"]
        else:
            folder = samples_root() / "global" / record["category"]
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / _safe_filename(record["category"], record["name"], payload)
        target.write_bytes(payload)
        replaced_legacy = target.resolve() != old_path.resolve()
    with db.tx() as conn:
        conn.execute(
            "UPDATE sample_assets SET file_path=?, width=?, height=?, updated_at=? WHERE id=?",
            (_encode_data(target), width, height, _now(), int(sample_id)),
        )
        if replaced_legacy:
            # Gate 19B：旧存量路径已不再引用 → 清理，避免重启同步扫描把它重新登记
            _discard_unreferenced_files(conn, [_encode_data(old_path)], exclude_id=int(sample_id))
    return sample_to_dict(get_sample(sample_id)) or {}


def _sync_theme_ui_activation(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Gate 21D：global_ui 样本转正/生效后同步回写激活 ui_theme_assets(theme, control)。"""
    if not record or str(record.get("category") or "") != "global_ui":
        return None
    params = record.get("params") if isinstance(record.get("params"), dict) else {}
    theme_id = str(params.get("theme_id") or "").strip()
    control_key = str(params.get("control_key") or "").strip()
    if not theme_id or not control_key:
        return None
    try:
        from . import digital_twin
        if not digital_twin.valid_ui_control(control_key):
            return None
        return digital_twin.activate_theme_ui_asset(
            theme_id, control_key,
            match_threshold=record.get("threshold"))
    except Exception:  # noqa: BLE001 - 主题激活失败不阻断样本转正
        return None


def promote_to_global(sample_id: int, *, actor_id: int = 0) -> dict[str, Any]:
    record = get_sample(sample_id)
    if record is None:
        raise FileNotFoundError("样本不存在")
    if record["scope"] == "builtin":
        raise ValueError("内置样本无需转正")
    if record["scope"] == "global":
        _sync_theme_ui_activation(record)
        return sample_to_dict(record) or {}
    path = resolve_file_path(record["file_path"])
    if not path.is_file():
        raise FileNotFoundError("样本图片文件不存在")
    payload = path.read_bytes()
    ensure_dirs()
    folder = samples_root() / "global" / record["category"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"from-{int(sample_id)}-{_safe_filename(record['category'], record['name'], payload)}"
    target.write_bytes(payload)
    with db.tx() as conn:
        existing = conn.execute(
            "SELECT id FROM sample_assets WHERE category=? AND name=? AND scope='global'"
            " AND COALESCE(owner_user_id,0)=0 AND device_fingerprint='' AND screen_size=''"
            " AND status='active'",
            (record["category"], record["name"]),
        ).fetchone()
        if existing is None:
            cursor = conn.execute(
                "INSERT INTO sample_assets(category, name, scope, owner_user_id, status, source,"
                " file_path, thumb_path, width, height, ref_width, ref_height, roi_json, threshold,"
                " params_json, device_fingerprint, screen_size, promoted_from, note, created_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record["category"], record["name"], "global", None, "active",
                    record.get("source") or "manual", _encode_data(target), "",
                    int(record.get("width") or 0), int(record.get("height") or 0),
                    int(record.get("ref_width") or FARM_REF[0]),
                    int(record.get("ref_height") or FARM_REF[1]),
                    record.get("roi_json") or "[]", record.get("threshold"),
                    record.get("params_json") or "{}", "", "",
                    int(sample_id), record.get("note") or "", int(actor_id or 0),
                    _now(), _now(),
                ),
            )
            global_id = int(cursor.lastrowid)
        else:
            global_id = int(existing["id"])
            conn.execute(
                "UPDATE sample_assets SET source=?, file_path=?, width=?, height=?,"
                " ref_width=?, ref_height=?, roi_json=?, threshold=?, params_json=?,"
                " promoted_from=?, note=?, updated_at=? WHERE id=?",
                (
                    record.get("source") or "manual", _encode_data(target),
                    int(record.get("width") or 0), int(record.get("height") or 0),
                    int(record.get("ref_width") or FARM_REF[0]),
                    int(record.get("ref_height") or FARM_REF[1]),
                    record.get("roi_json") or "[]", record.get("threshold"),
                    record.get("params_json") or "{}", int(sample_id),
                    record.get("note") or "", _now(), global_id,
                ),
            )
        # Gate 20J：转正成功即把原候选行归档为 promoted，待审候选计数立刻减 1，
        # 不再需要管理员转正后再手动驳回一次。
        if str(record.get("status") or "") == "candidate":
            conn.execute(
                "UPDATE sample_assets SET status='promoted', updated_at=? WHERE id=?",
                (_now(), int(sample_id)),
            )
    _sync_theme_ui_activation(record)
    return sample_to_dict(get_sample(global_id)) or {}


def _discard_unreferenced_files(conn: Any, tokens: list[str], *, exclude_id: int) -> list[str]:
    """Gate 19B：物理删除「仅被该样本引用」的磁盘源文件（含缩略图）。

    严格安全校验：
      · 只处理 `data:` 前缀（user/global/candidates 与 users/<uid>/ 存量目录），
        `builtin:` 包内资源目录及 data_dir 之外的路径一律不碰；
      · `resolve()` 后必须严格位于 data_dir 内部（防 .. / 符号链接穿越）；
      · 其它 sample_assets 行仍引用同一物理路径时保留文件；
      · 删除失败只忽略，不阻断数据库删除。
    """
    root = data_dir().resolve()
    removed: list[str] = []
    seen: set[Path] = set()
    others: list[Any] = []
    try:
        others = conn.execute(
            "SELECT id, file_path, thumb_path FROM sample_assets WHERE id != ?",
            (int(exclude_id),)).fetchall()
    except Exception:  # noqa: BLE001 - 引用查询失败时保守起见不删文件
        return removed
    referenced: set[Path] = set()
    for row in others:
        for key in (1, 2):
            token = str(row[key] or "").strip()
            if not token.startswith("data:"):
                continue
            try:
                referenced.add(resolve_file_path(token).resolve())
            except (ValueError, OSError):
                continue
    for token in tokens:
        token = str(token or "").strip()
        if not token.startswith("data:"):
            continue
        try:
            resolved = resolve_file_path(token).resolve()
        except (ValueError, OSError):
            continue
        if resolved in seen or not resolved.is_relative_to(root) or resolved == root:
            continue
        seen.add(resolved)
        if resolved in referenced or not resolved.is_file():
            continue
        try:
            resolved.unlink()
            removed.append(str(resolved))
        except OSError:
            continue
    return removed


def _drop_counter_buffer(sample_id: int) -> None:
    """Gate 19B：样本已删除 → 清掉内存里的待回写命中/失配计数。"""
    with _counter_lock:
        _counter_buffer.pop(int(sample_id), None)


def delete_sample(sample_id: int) -> dict[str, Any]:
    record = get_sample(sample_id)
    if record is None:
        raise FileNotFoundError("样本不存在")
    if record["scope"] == "builtin":
        # Gate 18C：删除内置字典记录 = 隐藏记录 + 记入抑制列表；绝不删除包内 assets 源文件，
        # 后续 sync_catalog() 不再复活（需要时可在校准工具箱「恢复默认内置样本」）。
        key = _builtin_stable_key(record.get("params"), record.get("file_path"))
        with db.tx() as conn:
            conn.execute("DELETE FROM sample_assets WHERE id = ?", (int(sample_id),))
        if key:
            suppress_builtin_key(key)
        _drop_counter_buffer(int(sample_id))
        return sample_to_dict(record) or {}
    tokens = [str(record.get("file_path") or ""), str(record.get("thumb_path") or "")]
    with db.tx() as conn:
        conn.execute("DELETE FROM sample_assets WHERE id = ?", (int(sample_id),))
        # Gate 19B：同步物理删除源文件，避免重启/同步扫描时被重新导入（僵尸样本复活）
        _discard_unreferenced_files(conn, tokens, exclude_id=int(sample_id))
    _drop_counter_buffer(int(sample_id))
    return sample_to_dict(record) or {}


# ---------------------------------------------------------------- 自进化策略

def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def get_policy() -> dict[str, Any]:
    policy: dict[str, Any] = {}
    for key, default in POLICY_DEFAULTS.items():
        if key in ("hetero_ledger_mode", "hetero_convergence_minutes", "farm_engine_mode"):
            raw = _system_setting(key, "")
        else:
            raw = db.setting("sample_policy_" + key, "")
        if key in ("sample_auto_collect_enabled", "farm_grid_model_beta_default",
                   "farm_vlm_assist_default"):
            policy[key] = _parse_bool(raw, bool(default)) if raw != "" else bool(default)
        elif key == "sample_auto_promote_hits":
            try:
                value = int(raw) if raw != "" else int(default)
            except (TypeError, ValueError):
                value = int(default)
            policy[key] = max(1, min(50, value))
        elif key == "hetero_ledger_mode":
            value = raw.strip().lower() if raw != "" else str(default)
            policy[key] = value if value in HETERO_LEDGER_MODES else str(default)
        elif key == "farm_engine_mode":
            value = raw.strip().lower() if raw != "" else str(default)
            policy[key] = value if value in FARM_ENGINE_MODES else str(default)
        elif key == "hetero_convergence_minutes":
            try:
                value = int(raw) if raw != "" else int(default)
            except (TypeError, ValueError):
                value = int(default)
            low, high = HETERO_CONVERGENCE_RANGE
            policy[key] = max(low, min(high, value))
        else:
            value = raw if raw in ("manual", "auto") else str(default)
            policy[key] = value
    return policy


def update_policy(values: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(values, dict):
        raise ValueError("策略参数必须是对象")
    unknown = set(values) - set(POLICY_DEFAULTS)
    if unknown:
        raise ValueError(f"未知策略键：{', '.join(sorted(unknown))}")
    current = get_policy()
    merged = dict(current)
    for key, value in values.items():
        if key in ("sample_auto_collect_enabled", "farm_grid_model_beta_default",
                   "farm_vlm_assist_default"):
            merged[key] = _parse_bool(value, bool(current[key]))
        elif key == "sample_auto_promote_hits":
            try:
                number = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("自动转正命中次数必须是整数") from exc
            if not 1 <= number <= 50:
                raise ValueError("自动转正命中次数必须在 1~50 之间")
            merged[key] = number
        elif key == "sample_auto_promote_mode":
            mode = str(value or "").strip()
            if mode not in ("manual", "auto"):
                raise ValueError("候选转正策略只能是 manual 或 auto")
            merged[key] = mode
        elif key == "hetero_ledger_mode":
            mode = str(value or "").strip().lower()
            if mode not in HETERO_LEDGER_MODES:
                raise ValueError("异构地块台账调度模式只能是 off / shadow / active")
            merged[key] = mode
        elif key == "farm_engine_mode":
            mode = str(value or "").strip().lower()
            if mode not in FARM_ENGINE_MODES:
                raise ValueError("自动种植执行引擎只能是 legacy 或 blueprint")
            merged[key] = mode
        elif key == "hetero_convergence_minutes":
            try:
                number = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("齐步收敛合并窗口必须是整数（分钟）") from exc
            low, high = HETERO_CONVERGENCE_RANGE
            if not low <= number <= high:
                raise ValueError(f"齐步收敛合并窗口必须在 {low}~{high} 分钟之间")
            merged[key] = number
    for key, value in merged.items():
        if key in ("sample_auto_collect_enabled", "farm_grid_model_beta_default",
                   "farm_vlm_assist_default"):
            raw = "1" if value else "0"
        else:
            raw = str(value)
        if key in ("hetero_ledger_mode", "hetero_convergence_minutes", "farm_engine_mode"):
            _set_system_setting(key, raw)
        else:
            db.set_setting("sample_policy_" + key, raw)
    return merged


def vlm_meta() -> dict[str, Any]:
    from .. import system_settings

    safe = system_settings.public_safe()
    return {
        "vlm_enabled": bool(safe.get("vlm_enabled")),
        "vlm_ready": bool(safe.get("vlm_ready")),
        "vlm_provider": str(safe.get("vlm_provider") or ""),
        "vlm_model": str(safe.get("vlm_model") or ""),
        "vlm_base_url": str(safe.get("vlm_base_url") or ""),
        "vlm_last_status": str(safe.get("vlm_last_status") or ""),
        "vlm_last_latency_ms": int(safe.get("vlm_last_latency_ms") or 0),
        "vision_fallback_enabled": bool(safe.get("vision_fallback_enabled")),
        "vision_fallback_ready": bool(safe.get("vision_fallback_ready")),
        "vision_fallback_model": str(safe.get("vision_fallback_model") or ""),
        "vision_fallback_last_status": str(safe.get("vision_fallback_last_status") or ""),
        "vision_fallback_last_latency_ms": int(safe.get("vision_fallback_last_latency_ms") or 0),
    }


def active_crop_seed_choices() -> list[dict[str, Any]]:
    """Gate 19B：「循环作物」唯一数据源 —— 样本字典里全部生效的 crop_seed 样本。

    纳入 `status='active'` 且作用域为 `builtin` 或 `global` 的作物种子；同名去重时
    `global` 覆盖 `builtin`；按 成熟时间(minutes) 升序 + 名称排序返回
    `{name, minutes, source, sample_id}`。
    """
    from ..farm_core import crops as crops_mod

    rows = db.q(
        "SELECT id, name, scope, params_json FROM sample_assets"
        " WHERE category = 'crop_seed' AND status = 'active'"
        " AND scope IN ('builtin', 'global')"
        " ORDER BY CASE scope WHEN 'builtin' THEN 0 ELSE 1 END, id")
    by_name: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        try:
            params = json.loads(row.get("params_json") or "{}")
        except (TypeError, ValueError):
            params = {}
        minutes = params.get("minutes") if isinstance(params, dict) else None
        try:
            minutes = int(minutes) if minutes not in (None, "") else None
        except (TypeError, ValueError):
            minutes = None
        if minutes is None:
            preset = crops_mod.PRESETS.get(name)
            minutes = int(preset[0]) if preset else 60
        # 按 builtin → global 顺序遍历，后者覆盖前者（全局覆盖内置）
        by_name[name] = {
            "name": name,
            "minutes": max(1, min(1440, int(minutes))),
            "source": str(row.get("scope") or "builtin"),
            "sample_id": int(row["id"]),
        }
    items = list(by_name.values())
    items.sort(key=lambda item: (int(item["minutes"]), str(item["name"])))
    return items


def crops_meta() -> list[str]:
    """生效中的作物名列表（内置预设 + 样本字典已转正的全局作物；不再含「自定义作物」）。"""
    from ..farm_core import crops as crops_mod

    names = [str(item["name"]) for item in active_crop_seed_choices()]
    if not names:
        names = [str(name) for name in crops_mod.PRESETS]
    return names


# ================================================================ Gate 18B：自进化闭环桥接

# 连续失配阈值：非内置样本累计连续失配达到该次数即自动降级，等待重新采集
MISS_STREAK_LIMIT = 3
# candidates/ 过期 TTL（天）：rejected / deprecated 且无引用的候选文件超过该天数即清理
CANDIDATE_TTL_DAYS = 14


def candidates_dir() -> Path:
    """Gate 18B：自动采集候选文件的影子目录（先落候选区，转正后再复用同一路径登记）。"""
    return samples_root() / "candidates"


def bump_counter(sample_id: int | None, *, hit: bool) -> None:
    """命中 / 失配计数（内存缓冲，批量回写，不阻塞识别主链路）。"""
    _buffer_counter(sample_id, hit=hit)


def telemetry(category: str, name: str, *, hit: bool, user_id: int | None = None,
              device_fp: str = "", screen_size: str = "") -> int | None:
    """Gate 18B：按 (分类, 名称) 记录一次命中/失配，返回命中的样本 id（无样本则不记）。"""
    name = str(name or "").strip()
    if not name:
        return None
    record, _source = _select_generic(category, name, user_id=user_id, device_fp=device_fp,
                                      screen_size=screen_size)
    if record is None:
        return None
    _buffer_counter(int(record["id"]), hit=hit)
    return int(record["id"])


def _select_generic(category: str, name: str, *, user_id: int | None,
                    device_fp: str = "", screen_size: str = "") -> tuple[dict[str, Any] | None, str]:
    """通用样本选择：设备级 → 用户私有 → 全局共享 → 内置（与 resolve_sample 同优先级）。"""
    rows = _active_rows(category, name)
    if not rows:
        return None, "none"
    if device_fp or screen_size:
        for record in rows:
            if record["scope"] == "builtin":
                continue
            if (record.get("device_fingerprint") or "") != (device_fp or ""):
                continue
            if (record.get("screen_size") or "") != (screen_size or ""):
                continue
            if user_id is not None and record["scope"] == "user" \
                    and int(record.get("owner_user_id") or 0) != int(user_id):
                continue
            if _exists(record):
                return record, "device_sample"
    if user_id is not None:
        for record in rows:
            if record["scope"] == "user" and int(record.get("owner_user_id") or 0) == int(user_id) \
                    and _exists(record):
                return record, "user_sample"
    for record in rows:
        if record["scope"] == "global" and _exists(record):
            return record, "global_sample"
    for record in rows:
        if record["scope"] == "builtin" and _exists(record):
            return record, "builtin_sample"
    return None, "none"


def live_sample_exists(category: str, name: str, *, include_builtin: bool = False) -> bool:
    """Gate 19C：同 (分类, 名称) 是否已存在生效或待审候选样本（防重复采集刷库）。

    默认不把内置基线算作「已存在」：内置样本是待纠正的旧基线，只有非内置的
    active / candidate 才算已采集过，避免新样式永远无法重新采集。
    """
    category = _validate_category(category)
    name = _validate_name(name)
    sql = ("SELECT id FROM sample_assets WHERE category=? AND name=?"
           " AND status IN ('active', 'candidate')")
    if not include_builtin:
        sql += " AND scope != 'builtin'"
    return db.q1(sql + " LIMIT 1", (category, name)) is not None


def live_sample_for(category: str, name: str) -> dict[str, Any] | None:
    """返回同 (分类, 名称) 已存在的非内置 active / candidate 记录（无则 None）。"""
    category = _validate_category(category)
    name = _validate_name(name)
    row = db.q1(
        "SELECT id FROM sample_assets WHERE category=? AND name=?"
        " AND status IN ('active', 'candidate') AND scope != 'builtin'"
        " ORDER BY CASE scope WHEN 'global' THEN 0 ELSE 1 END, id LIMIT 1",
        (category, name))
    return get_sample(int(row["id"])) if row is not None else None


def register_auto_candidate(*, category: str, name: str, image_base64: str, source: str,
                            user_id: int | None, device_fingerprint: str = "",
                            screen_size: str = "", threshold: Any = None, roi: Any = None,
                            params: Any = None, ref_width: int = 0, ref_height: int = 0,
                            note: str = "", actor_id: int = 0,
                            dedupe: bool = True) -> dict[str, Any]:
    """Gate 18B：登记自动采集的候选样本（status='candidate'，scope='user' 归属触发用户）。

    调用方必须先通过「游戏动作正向回执」验证，这里只负责落库与文件登记。
    Gate 19C：dedupe=True 时，同一 (category, name) 已有非内置 active / candidate
    记录直接返回既有记录，跳过重复采集（不刷爆磁盘与样本列表）。
    """
    if dedupe:
        existing = live_sample_for(category, name)
        if existing is not None:
            return existing
    return create_or_replace_sample(
        category=category, name=name, image_base64=image_base64, scope="user",
        owner_user_id=int(user_id) if user_id else None, status="candidate", source=source,
        threshold=threshold, roi=roi, note=note, params=params, ref_width=ref_width,
        ref_height=ref_height, device_fingerprint=device_fingerprint,
        screen_size=screen_size, created_by=int(actor_id or 0), shadow=True)


def note_miss(sample_id: int | None, *, limit: int = MISS_STREAK_LIMIT) -> dict[str, Any] | None:
    """记录一次失配；连续失配达到 limit 次且非内置样本时自动降级为 deprecated。"""
    if not sample_id:
        return None
    record = get_sample(int(sample_id))
    if record is None:
        return None
    _buffer_counter(int(sample_id), hit=False)
    if record["scope"] == "builtin":
        return None
    params = dict(record.get("params") or {})
    streak = int(params.get("miss_streak") or 0) + 1
    params["miss_streak"] = streak
    updates: dict[str, Any] = {"params_json": json.dumps(params, ensure_ascii=False)}
    if streak >= int(limit) and record["status"] != "deprecated":
        updates["status"] = "deprecated"
        params["deprecated_reason"] = f"连续失配 {streak} 次，已自动降级等待重新采集"
        updates["params_json"] = json.dumps(params, ensure_ascii=False)
    try:
        return update_sample(int(sample_id), updates)
    except (ValueError, FileNotFoundError):
        return None


def note_hit(sample_id: int | None) -> None:
    """记录一次命中：写入命中缓冲，并清零连续失配计数。"""
    if not sample_id:
        return
    _buffer_counter(int(sample_id), hit=True)
    record = get_sample(int(sample_id))
    if record is None or record["scope"] == "builtin":
        return
    params = dict(record.get("params") or {})
    if params.get("miss_streak"):
        params["miss_streak"] = 0
        try:
            update_sample(int(sample_id), {"params_json": json.dumps(params, ensure_ascii=False)})
        except (ValueError, FileNotFoundError):
            pass


def seed_sample_for(user_id: int | None, crop_name: str, *, device_fp: str = "",
                    screen_size: str = "") -> dict[str, Any] | None:
    """返回该作物当前生效的种子样本记录（含 id/scope/params），无则 None。"""
    rows = _active_rows("crop_seed", str(crop_name or "").strip())
    if not rows:
        return None
    record, _source = _select_seed_candidate(
        rows, user_id=user_id, device_fp=device_fp, screen_size=screen_size, preset_crop="")
    return record


def maybe_auto_promote(sample_id: int | None) -> dict[str, Any] | None:
    """自动转正：策略 mode=auto 且命中次数达到阈值时，把候选/用户样本晋升为全局共享。"""
    if not sample_id:
        return None
    policy = get_policy()
    if str(policy.get("sample_auto_promote_mode") or "manual") != "auto":
        return None
    record = get_sample(int(sample_id))
    if record is None or record["scope"] in ("builtin", "global"):
        return None
    hits = int(record.get("hit_count") or 0) + int(_pending_hits(int(sample_id)))
    if hits < int(policy.get("sample_auto_promote_hits") or 3):
        return None
    try:
        return promote_to_global(int(sample_id))
    except (ValueError, FileNotFoundError):
        return None


def _pending_hits(sample_id: int) -> int:
    with _counter_lock:
        item = _counter_buffer.get(int(sample_id)) or {}
        return int(item.get("hits") or 0)


def icon_patches(category: str, name: str, *, user_id: int | None = None,
                 device_fp: str = "", screen_size: str = "") -> list[Any]:
    """Gate 18B/20J：把样本字典里生效的 UI 图标转成 cv2 patch 列表，供 IconLibrary 运行时热生效。

    Gate 20J：查询同时支持 `name == key` 与 `params.key == key`（内置/上传样本中文展示名
    如「花园 · 前往星空」也能按 `go_space` 命中）。只返回**非内置**覆盖样本（内置图标仍走
    原生路径）；文件损坏或尺寸不合法的一律跳过，绝不影响原生匹配。
    """
    key = str(name or "").strip()
    if not key:
        return []
    rows: list[dict[str, Any]] = []
    for raw in db.q(
        "SELECT * FROM sample_assets WHERE category=? AND status='active'"
        " ORDER BY updated_at DESC, id DESC", (category,),
    ):
        record = _row(raw)
        if record is None:
            continue
        if record["scope"] == "builtin":
            continue
        params = record.get("params") or {}
        if record["name"] == key or str(params.get("key") or "") == key:
            rows.append(record)
    if not rows:
        return []
    record = None
    if device_fp or screen_size:
        for item in rows:
            if (item.get("device_fingerprint") or "") == (device_fp or "") \
                    and (item.get("screen_size") or "") == (screen_size or "") \
                    and _exists(item):
                record = item
                break
    if record is None and user_id is not None:
        for item in rows:
            if (item["scope"] == "user"
                    and int(item.get("owner_user_id") or 0) == int(user_id)
                    and _exists(item)):
                record = item
                break
    if record is None:
        for item in rows:
            if item["scope"] == "global" and _exists(item):
                record = item
                break
    if record is None:
        for item in rows:
            if item["scope"] == "user" and _exists(item):
                record = item
                break
    if record is None:
        return []
    try:
        import cv2
        import numpy as np

        path = resolve_file_path(record["file_path"])
        patch = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    except Exception:  # noqa: BLE001 - 读取/解码失败按无覆盖处理
        return []
    return [patch] if patch is not None else []


def register_captured_seed(owner_user_id: int, crop_name: str, image_path: Any, *,
                           click: list[Any] | None = None, actor_id: int = 0) -> dict[str, Any]:
    """Gate 20J：手动采集播种图标后立即登记为当前用户 active 样本（无需重启容器）。

    优先级高于 builtin（resolve_seed_template_info 用户样本 → 全局 → 内置），下一轮
    刷新种植配置即可热命中；同时保留 legacy user 文件作兼容兜底。
    """
    uid = int(owner_user_id or 0)
    name = str(crop_name or "").strip()
    if uid <= 0 or not name:
        raise ValueError("缺少用户或作物名")
    path = Path(str(image_path or ""))
    if not path.is_file():
        raise ValueError("采集的作物图标文件不存在")
    payload = base64.b64encode(path.read_bytes()).decode("ascii")
    from ..farm_core import crops as crops_mod

    preset = crops_mod.PRESETS.get(name)
    minutes = int(preset[0]) if preset else 60
    point = None
    if isinstance(click, list | tuple) and len(click) >= 2:
        try:
            point = [int(click[0]), int(click[1])]
        except (TypeError, ValueError):
            point = None
    roi: list[float] = []
    if point:
        half_w, half_h = 40.0, 45.0
        roi = [round(max(0.0, min(1.0, (point[0] - half_w) / FARM_REF[0])), 4),
               round(max(0.0, min(1.0, (point[1] - half_h) / FARM_REF[1])), 4),
               round(max(0.0, min(1.0, (point[0] + half_w) / FARM_REF[0])), 4),
               round(max(0.0, min(1.0, (point[1] + half_h) / FARM_REF[1])), 4)]
    params: dict[str, Any] = {"crop": name, "minutes": minutes, "origin": "manual_capture"}
    if point:
        params["click"] = point
    return create_or_replace_sample(
        category="crop_seed", name=name, image_base64="data:image/png;base64," + payload,
        scope="user", owner_user_id=uid, status="active", source="capture",
        threshold=0.95, roi=roi, params=params, ref_width=FARM_REF[0],
        ref_height=FARM_REF[1], note="管理员手动采集播种图标（立即热生效）",
        created_by=int(actor_id or uid))


def review_candidate(sample_id: int, action: str, *, actor_id: int = 0) -> dict[str, Any]:
    """Gate 18B：候选样本审核动作。

    · promote  → 转正为全局共享（scope=global, status=active）
    · device   → 仅保留为设备/用户私有生效（scope 不变, status=active）
    · reject   → 驳回并清理（删除记录与图片文件）
    """
    act = str(action or "").strip().lower()
    record = get_sample(int(sample_id))
    if record is None:
        raise FileNotFoundError("样本不存在")
    if act == "promote":
        if record["scope"] == "builtin":
            raise ValueError("内置样本无需转正")
        if record["scope"] != "global":
            promoted = promote_to_global(int(sample_id), actor_id=actor_id)
            promoted["promoted_from"] = int(sample_id)
            return promoted
        updated = update_sample(int(sample_id), {"status": "active"})
        _sync_theme_ui_activation(get_sample(int(sample_id)))
        return updated
    if act == "device":
        if record["scope"] == "builtin":
            raise ValueError("内置样本无需审核")
        if record["scope"] == "global":
            raise ValueError("全局样本请使用驳回或停用")
        return update_sample(int(sample_id), {"status": "active"})
    if act == "reject":
        if record["scope"] == "builtin":
            raise ValueError("内置样本不可删除")
        return delete_sample(int(sample_id))
    raise ValueError("审核动作只能是 promote / device / reject")


def purge_candidates(*, ttl_days: int = CANDIDATE_TTL_DAYS, now: int | None = None) -> int:
    """清理过期未转正的孤儿候选文件（rejected / deprecated 且更新时间早于 TTL）。

    同时清掉 candidates/ 目录里没有任何样本记录引用的残留图片，避免磁盘膨胀。
    """
    stamp = int(now if now is not None else _now())
    cutoff = stamp - int(ttl_days) * 86400
    removed = 0
    rows = db.q("SELECT id, file_path, status, updated_at FROM sample_assets"
                " WHERE scope != 'builtin' AND status IN ('rejected', 'deprecated')")
    for row in rows:
        if int(row["updated_at"] or 0) > cutoff:
            continue
        if str(row["status"] or "") != "rejected":
            continue  # deprecated 仅清理孤儿文件，保留记录与计数
        try:
            delete_sample(int(row["id"]))
            removed += 1
        except (ValueError, FileNotFoundError):
            pass
    shadow = candidates_dir()
    if shadow.is_dir():
        referenced = set()
        for row in db.q("SELECT file_path FROM sample_assets"):
            try:
                referenced.add(resolve_file_path(row["file_path"]).resolve())
            except (ValueError, OSError):
                continue
        for path in shadow.glob("*"):
            if not path.is_file():
                continue
            try:
                if path.resolve() in referenced:
                    continue
                if path.stat().st_mtime * 1 < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    return removed
