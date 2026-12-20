"""任务阶段中文化（Gate 11A）：界面绝不露出英文阶段枚举值。

后端任务 phase 可能来自两处：
  1. FarmRunner 的中文阶段标签（如「检查本批状态」「收获」）—— 原样返回；
  2. 适配层写入的英文代码（idle / waiting / waking / orders / inspect / starting /
     stopping / stopped / preparing / inspecting / harvesting / planting / ordering /
     recovering / …）—— 统一映射为规范中文。
"""
from __future__ import annotations

PHASE_ZH: dict[str, str] = {
    "idle": "空闲",
    "starting": "启动中",
    "preparing": "检查画面",
    "inspecting": "识别地块",
    "inspect": "识别地块",
    "harvesting": "收获中",
    "harvest": "收获中",
    "planting": "播种中",
    "sowing": "播种中",
    "sow": "播种中",
    "ordering": "清点订单",
    "orders": "清点订单",
    "waiting": "等待唤醒",
    "waking": "正在唤醒",
    "recovering": "自愈恢复",
    "stopping": "停止中",
    "stopped": "已停止",
    "failed": "执行失败",
    "running": "运行中",
    "select_seed": "选种",
    "go_space": "前往星空",
    "return_garden": "返回花园",
    "prepare_garden": "定位花园",
    "garden_ready": "花园就绪",
    "verify_harvest": "收获后抽查",
    "verify_sow": "播种后抽查",
}


def phase_label(phase: object, default: str = "") -> str:
    """把任意阶段值转成中文展示文案；未知值回退到默认（绝不原样暴露英文）。"""
    text = str(phase or "").strip()
    if not text:
        return default
    key = text.lower()
    if key in PHASE_ZH:
        return PHASE_ZH[key]
    # 已含中文（Runner 的 PHASE_LABELS）直接返回
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    # 含「排队中」等中文说明也直接返回
    return default or "处理中"
