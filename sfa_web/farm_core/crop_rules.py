"""Gate 21D：游戏客观种植规则纯常量与计算（为 Gate 21E 冲级策略打底）。

只包含游戏内客观玩法数值：
  · 3 套标准升阶档位曲线（地球 5 档 / 扶光星 9 档 / 千面星~积木星 9 档）；
  · 9 个星球 → 地块数映射；
  · 图鉴等级三段奖励曲线（经验 / 积分）。

不访问数据库、不写文件、不引入任何外部站点数据。
"""
from __future__ import annotations

EARTH_TIER_NEEDS: tuple[int, ...] = (30, 90, 240, 600, 900)
FUGUANG_TIER_NEEDS: tuple[int, ...] = (20, 40, 80, 200, 330, 450, 570, 690, 810)
QIANMIAN_TIER_NEEDS: tuple[int, ...] = (20, 40, 80, 200, 400, 600, 800, 1000, 1200)

TIER_CURVES: dict[str, tuple[int, ...]] = {
    "earth": EARTH_TIER_NEEDS,
    "fuguang": FUGUANG_TIER_NEEDS,
    "qianmian": QIANMIAN_TIER_NEEDS,
}
CURVE_TOTALS: dict[str, int] = {
    "earth": sum(EARTH_TIER_NEEDS),
    "fuguang": sum(FUGUANG_TIER_NEEDS),
    "qianmian": sum(QIANMIAN_TIER_NEEDS),
}

PLANET_CURVE_KEYS: dict[str, str] = {
    "地球": "earth",
    "扶光星": "fuguang",
    "千面星": "qianmian",
    "枕海星": "qianmian",
    "棉云星": "qianmian",
    "凝珀星": "qianmian",
    "织音茧": "qianmian",
    "碎晶山": "qianmian",
    "积木星": "qianmian",
}

PLANET_PLOT_COUNTS: dict[str, int] = {
    "地球": 6,
    "扶光星": 8,
    "千面星": 10,
    "枕海星": 12,
    "棉云星": 16,
    "凝珀星": 20,
    "织音茧": 24,
    "碎晶山": 24,
    "积木星": 24,
}

ALMANAC_LEVEL_RANGES: tuple[tuple[int, int, int, int], ...] = (
    (1, 9, 15, 300),
    (10, 39, 20, 500),
    (40, 300, 30, 1000),
)


def tier_curve_for_planet(planet: str) -> tuple[int, ...]:
    """按星球返回升阶每档所需朵数曲线；未知星球抛 ValueError。"""
    key = str(planet or "").strip()
    curve_key = PLANET_CURVE_KEYS.get(key)
    if curve_key is None:
        raise ValueError(f"未知星球：{planet!r}")
    return TIER_CURVES[curve_key]


def tier_curve_key_for_planet(planet: str) -> str:
    key = str(planet or "").strip()
    curve_key = PLANET_CURVE_KEYS.get(key)
    if curve_key is None:
        raise ValueError(f"未知星球：{planet!r}")
    return curve_key


def tier_total_for_planet(planet: str) -> int:
    """该星球满阶累计所需朵数（地球 1860 / 扶光星 3190 / 千面星~积木星 4340）。"""
    return sum(tier_curve_for_planet(planet))


def planet_plot_count(planet: str) -> int:
    """星球对应的标准地块数（6 / 8 / 10 / 12 / 16 / 20 / 24 / 24 / 24）。"""
    key = str(planet or "").strip()
    if key not in PLANET_PLOT_COUNTS:
        raise ValueError(f"未知星球：{planet!r}")
    return PLANET_PLOT_COUNTS[key]


def almanac_level_requirement(level: int) -> tuple[int, int]:
    """图鉴等级对应的奖励（经验, 积分）。

    1–9 级：15 经验 / 300 积分；
    10–39 级：20 经验 / 500 积分；
    40–300 级：30 经验 / 1000 积分。
    """
    if isinstance(level, bool):
        raise ValueError("图鉴等级必须是 1~300 之间的整数")
    try:
        number = int(level)
    except (TypeError, ValueError) as exc:
        raise ValueError("图鉴等级必须是 1~300 之间的整数") from exc
    if isinstance(level, float) and not level.is_integer():
        raise ValueError("图鉴等级必须是 1~300 之间的整数")
    if not 1 <= number <= 300:
        raise ValueError("图鉴等级必须在 1~300 之间")
    for low, high, exp, points in ALMANAC_LEVEL_RANGES:
        if low <= number <= high:
            return exp, points
    raise ValueError("图鉴等级必须在 1~300 之间")
