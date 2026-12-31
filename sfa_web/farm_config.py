"""自动种植配置：字段与 main 分支 farm_ui.json 一一对应。

唯一真相源是 device_config 表里的 farm 模块；这里只定义
「默认值 + 校验 + 与 FarmRunner 参数的映射」，不重复实现业务逻辑。
"""
from __future__ import annotations

from typing import Any

from .farm_core import crops as crops_mod

# 与 main 分支 desktop_ui 的默认值保持一致（逐项核对过）
DEFAULTS: dict[str, Any] = {
    "crop": "",
    "minutes": 0,
    "click_interval_ms": 600,          # 50~3000
    "seedbar_scroll_speed": 600,       # 像素/秒
    "order_scroll_speed": 500,
    "order_interval_ms": 600,          # 订单连点间隔 50~3000
    "order_auto_submit": True,         # 订单气泡出现绿勾时自动提交
    "custom_name": "",
    "device_batch": True,
    "auto_open": True,
    "auto_recover": True,
    # Gate 16C：默认开启「等待时关闭星空」，避免新用户/换绑后一直停在元服务亮屏不熄屏
    "close_star_after_planting": True,
    "slow_mode": False,
    # Gate 8F：重新开放 4.3 KB 超轻量线性分类器（180 维权重 + 毫秒级、零内存压力），
    # 在满作物遮挡导致原生检测不确定时补识别地块，减少 15/16 抖动。
    "grid_model_beta": True,
    # Gate 23A：游戏业务默认关闭且不依赖云端 VLM（系统模型配置仅服务聊天机器人与敏感词审核）；
    # 仅当管理员显式勾选时才会启用云端视觉模型辅助（默认 False，断外网/未配置模型照常运行）
    "cloud_vlm_assist": False,
    "running": False,                  # 运行态，不参与表单
}

# 13 种内置作物（crops.PRESETS 为内置样本目录的模板基准）；「自定义作物」选项已移除
CROP_CHOICES: list[dict[str, Any]] = [
    {"name": name, "minutes": preset[0], "template": preset[1]}
    for name, preset in crops_mod.PRESETS.items()
]
# Gate 19B：仅用于历史配置平滑归一（crop == '自定义作物' + custom_name → 归一为普通作物名）
CUSTOM_CROP = crops_mod.CUSTOM
_CROP_NAME_LIMIT = 30


def all_crop_choices() -> list[dict[str, Any]]:
    """Gate 19B：「循环作物」唯一数据源 —— 样本字典中全部生效的 crop_seed 样本。

    - active + (builtin | global)，同名去重时 global 覆盖 builtin；
    - 按成熟时间(minutes) 升序 + 名称排序；
    - 每项返回 {name, minutes, template, source, sample_id}（非 13 预设另带 extra 兼容标记）；
    - 不再包含「自定义作物」选项。
    """
    try:
        from .services import sample_registry

        items = sample_registry.active_crop_seed_choices()
    except Exception:  # noqa: BLE001 - 样本字典不可用（如未初始化）时回退内置预设
        items = []
    if not items:
        items = [{"name": name, "minutes": int(preset[0]), "source": "builtin",
                  "sample_id": None} for name, preset in crops_mod.PRESETS.items()]
        items.sort(key=lambda item: (int(item["minutes"]), str(item["name"])))
    preset_templates = {name: preset[1] for name, preset in crops_mod.PRESETS.items()}
    # Gate 22A-v2：好友采集手动目标清单需要 crop_code，按作物名从 crop_catalog 补齐
    code_by_name: dict[str, str] = {}
    unlocked_by_name: dict[str, bool] = {}
    try:
        from . import db as _db

        for row in _db.q("SELECT crop_code, name, is_unlocked FROM crop_catalog"):
            name_key = str(row.get("name") or "")
            code_by_name[name_key] = str(row.get("crop_code") or "")
            unlocked_by_name[name_key] = bool(int(row.get("is_unlocked") or 0))
    except Exception:  # noqa: BLE001 - 未初始化 DB 时保持空映射
        code_by_name = {}
        unlocked_by_name = {}
    out: list[dict[str, Any]] = []
    for item in items:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        entry: dict[str, Any] = {
            "name": name,
            "minutes": int(item.get("minutes") or 60),
            "template": preset_templates.get(name, ""),
            "source": str(item.get("source") or "builtin"),
            "sample_id": item.get("sample_id"),
            "crop_code": code_by_name.get(name, ""),
            # Gate 24B：App 单作物循环选择器据此只展示「已解锁」作物
            "unlocked": bool(unlocked_by_name.get(name, False)),
        }
        # Gate 18D-Hotfix 兼容：样本字典新增的作物（非 13 预设）标 extra
        if name not in preset_templates:
            entry["extra"] = True
        out.append(entry)
    return out


def extra_crop_choices() -> list[dict[str, Any]]:
    """样本字典新增且生效的作物（非 13 预设）；保留给旧调用方/兼容字段。"""
    return [item for item in all_crop_choices() if item.get("extra")]


def effective_crop_name(cfg: dict[str, Any] | None) -> str:
    """Gate 18D-Hotfix/19B：UI 徽章、任务启动与 runner 共用的「实际循环作物」唯一算法。"""
    norm = normalize(cfg)
    return str(norm.get("crop") or "").strip()


def _clean_crop_name(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    value = "".join(ch for ch in text if ch not in "\r\n\t").strip()
    return value[:_CROP_NAME_LIMIT]


def normalize(value: dict[str, Any] | None) -> dict[str, Any]:
    """把任意输入归一成合法配置：非法值回落到默认，越界夹紧。

    Gate 19B：作物名统一由 `crop` 承载（样本字典为唯一数据源，不再有隐藏的 custom_name）：
    - 历史配置 `crop == '自定义作物'`（或 crop 为空但填了 custom_name）→ 平滑归一为普通作物名；
    - 任意非空作物名都接受（未来新增的全局作物无需改代码），长度上限 30；
    - `custom_name` 一律归一为空串，杜绝旧字段劫持实际种植作物。
    """
    src = value if isinstance(value, dict) else {}
    out: dict[str, Any] = dict(DEFAULTS)

    crop_text = _clean_crop_name(src.get("crop"))
    name = _clean_crop_name(src.get("custom_name"))
    if not crop_text or crop_text == CUSTOM_CROP:
        # 平滑兼容历史「自定义作物」配置：作物名提升到 crop，不再保留隐藏字段
        crop_text = name
    out["crop"] = crop_text
    out["custom_name"] = ""

    out["minutes"] = _clamp_int(src.get("minutes"), 0, 1440, 0)
    out["click_interval_ms"] = _clamp_int(src.get("click_interval_ms"), 50, 3000, 600)
    out["seedbar_scroll_speed"] = _clamp_int(src.get("seedbar_scroll_speed"), 100, 2000, 600)
    out["order_scroll_speed"] = _clamp_int(src.get("order_scroll_speed"), 100, 2000, 500)
    out["order_interval_ms"] = _clamp_int(src.get("order_interval_ms"), 50, 3000, 600)

    for key in ("device_batch", "auto_open", "auto_recover", "close_star_after_planting",
                "slow_mode", "order_auto_submit", "grid_model_beta", "cloud_vlm_assist",
                "running"):
        out[key] = bool(src.get(key, DEFAULTS[key]))

    # 选了作物但没填成熟时间 → 内置预设用标准分钟数；样本字典新增作物兜底 60 分钟
    if out["minutes"] <= 0:
        if out["crop"] in crops_mod.PRESETS:
            out["minutes"] = crops_mod.PRESETS[out["crop"]][0]
        elif out["crop"]:
            out["minutes"] = 60

    return out


def crop_minutes_map() -> dict[str, int]:
    """13 种内置作物 → 默认成熟分钟数（供 App 选作物自动联动）。"""
    return {name: int(preset[0]) for name, preset in crops_mod.PRESETS.items()}


def _clamp_int(raw: Any, low: int, high: int, fallback: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, value))


def runner_kwargs(cfg: dict[str, Any]) -> dict[str, Any]:
    """映射成执行器参数（FarmRunner 构造 + live_setting + 订单/恢复开关）。

    返回的 dict 同时作为 TaskManager 的 options 与 settings_provider() 的返回值，
    所以必须包含全部保留键 —— 缺任何一个，执行器就会回落到旧默认值。
    """
    return {
        "crop_name": cfg.get("custom_name") or cfg.get("crop") or "",
        "minutes": cfg.get("minutes", 0),
        "click_interval_ms": cfg.get("click_interval_ms", 600),
        "click_interval": cfg.get("click_interval_ms", 600) / 1000.0,
        "seedbar_scroll_speed": cfg.get("seedbar_scroll_speed", 600),
        "order_scroll_speed": cfg.get("order_scroll_speed", 500),
        "order_interval_ms": cfg.get("order_interval_ms", 600),
        "order_auto_submit": cfg.get("order_auto_submit", True),
        "device_batch": cfg.get("device_batch", True),
        "auto_open": cfg.get("auto_open", True),
        "auto_recover": cfg.get("auto_recover", True),
        "close_star_after_planting": cfg.get("close_star_after_planting", True),
        "slow_mode": cfg.get("slow_mode", False),
        "grid_model_beta": cfg.get("grid_model_beta", True),
        # Gate 23A-fix：游戏业务运行时强制关闭云端 VLM 辅助（忽略老库历史 True）
        "cloud_vlm_assist": False,
    }
