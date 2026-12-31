"""Gate 23B：18 种标准作物名称表与弹窗花名模糊匹配（纯函数，无 IO）。

弹窗/列表 OCR 文本常夹带空格、图标噪声或全角符号；这里统一做 NFKC 归一化 +
去空白去标点，再按「精确 → 包含 → 字符相似度」三级匹配到图鉴标准名与 crop_code。
"""
from __future__ import annotations

import difflib
import re
import unicodedata

# 与 digital_twin.CROP_SEEDS 保持一致的 18 种标准作物（图鉴顺序）
STANDARD_CROPS: tuple[tuple[str, str], ...] = (
    ("C01", "黄色向日葵"), ("C02", "彩色向日葵"),
    ("C03", "白色初心蕊"), ("C04", "粉色初心蕊"),
    ("C05", "粉色筑梦花"), ("C06", "蓝色筑梦花"),
    ("C07", "紫色听海铃"), ("C08", "蓝色听海铃"),
    ("C09", "珊瑚星云球"), ("C10", "彩色星云球"),
    ("C11", "黄色时光珀"), ("C12", "红色时光珀"),
    ("C13", "草莓毛绒绒"), ("C14", "芋泥毛茸茸"),
    ("C15", "霞汐水晶莲"), ("C16", "鎏金水晶莲"),
    ("C17", "桃汐发条葵"), ("C18", "绮幻发条葵"),
)
LEGACY_ALIASES: dict[str, str] = {
    "金色蝴蝶花（暂名）": "黄色时光珀",
    "红色蝴蝶花（暂名）": "红色时光珀",
    "粉色猫脸花（暂名）": "草莓毛绒绒",
}
DEFAULT_MIN_SCORE = 0.72


def normalize_crop_text(text: object) -> str:
    """NFKC 归一化 + 去除全部空白与标点符号（保留汉字/字母/数字），并映射旧暂名。"""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    raw = re.sub(r"[\s\u3000]+", "", raw)
    for old, new in LEGACY_ALIASES.items():
        raw = raw.replace(old, new)
    raw = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", raw)
    # NFKC 会把「（暂名）」变成半角括号，标点去除后只剩「暂名」：按归一化别名再映射一次
    for old, new in LEGACY_ALIASES.items():
        old_norm = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", unicodedata.normalize("NFKC", old))
        if old_norm:
            raw = raw.replace(old_norm, new)
    return raw


def match_crop_name(text: object, catalog: object = None,
                    *, min_score: float = DEFAULT_MIN_SCORE) -> dict[str, object]:
    """把 OCR 文本匹配到标准作物名。

    ``catalog`` 可为 [(crop_code, name), ...] 或 [{"crop_code","name"}, ...]；
    缺省使用 18 种标准作物表。返回 ``{"crop_code","name","score","exact"}``，
    未达阈值时 crop_code/name 为空串。
    """
    entries: list[tuple[str, str]] = []
    if catalog:
        for item in catalog:
            if isinstance(item, dict):
                code = str(item.get("crop_code") or "").strip().upper()
                name = str(item.get("name") or "").strip()
            else:
                code = str(item[0] or "").strip().upper()
                name = str(item[1] or "").strip()
            if code and name:
                entries.append((code, name))
    if not entries:
        entries = list(STANDARD_CROPS)
    raw = normalize_crop_text(text)
    if not raw:
        return {"crop_code": "", "name": "", "score": 0.0, "exact": False}
    best: tuple[str, str, float, bool] | None = None
    for code, name in entries:
        canonical = normalize_crop_text(name)
        if not canonical:
            continue
        if raw == canonical:
            score, exact = 1.0, True
        elif canonical in raw:
            # OCR 文本带多余图标噪声（如「成长期」/半截图标字符）
            score, exact = 0.95, False
        elif raw in canonical and len(raw) >= 3:
            score, exact = 0.88, False
        else:
            score = difflib.SequenceMatcher(None, raw, canonical).ratio()
            exact = False
        if best is None or score > best[2]:
            best = (code, name, score, exact)
    if best is None or best[2] < float(min_score):
        return {"crop_code": "", "name": "",
                "score": round(float(best[2]), 3) if best else 0.0, "exact": False}
    return {"crop_code": best[0], "name": best[1],
            "score": round(float(best[2]), 3), "exact": bool(best[3])}
