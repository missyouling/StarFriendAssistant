"""Gate 14E：全站本地确定性「扁平卡通 SVG 头像」生成器。

设计
----
- **零外部依赖 / 零外链**：不调用任何头像 API 或 CDN，完全由 `seed` 的 SHA-256 哈希
  确定性派生；相同 seed 输出逐字节一致，可被浏览器长期缓存（`public, max-age=86400`）。
- **普通用户**：柔和马卡龙圆底 + 圆润卡通脸 / 萌耳 + 多样眼睛、表情、腮红与头顶小配饰
  （星星 / 天线 / 小叶 / 发卡 / 花环），组合空间 > 20 万，数万用户不重样。
- **管理员专属**（`seed=admin` 或 `admin-*`）：扁平宇航员头盔 + 星光徽章，全群一眼辨识官方身份。
- **安全**：seed 仅允许 `[A-Za-z0-9_-]{1,64}`，其余一律拒绝（路由层返回 400），
  杜绝 XSS / 属性注入 / 路径穿越；SVG 内不含任何脚本、事件属性或外部引用。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

SEED_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
KIND_USER = "user"
KIND_ADMIN = "admin"

# 柔和马卡龙圆底色（背景 / 装饰气泡 / 耳朵 / 头发 / 皮肤 / 腮红）
BG_PALETTE: tuple[tuple[str, str], ...] = (
    ("#FFE1E6", "#FFC2CC"),  # 樱粉
    ("#E4F1FF", "#BBDCFF"),  # 晴蓝
    ("#E3F8EC", "#B8EDD0"),  # 薄荷
    ("#FFF3D6", "#FFE0A3"),  # 奶黄
    ("#EFE6FF", "#D6C4FF"),  # 薰衣草
    ("#FFE9D9", "#FFCBA8"),  # 蜜桃
    ("#E0F7F7", "#B3EBEB"),  # 湖水
    ("#FDE7F3", "#F7C6E2"),  # 莓果
)
EAR_PALETTE: tuple[str, ...] = ("#FFB8C6", "#A9D5FF", "#9BE3BF", "#FFD48A",
                                "#C9B6FF", "#FFB690", "#8FE0E0", "#F7AED6")
HAIR_PALETTE: tuple[str, ...] = ("#4A3B5C", "#5B4636", "#3E4A6B", "#6B3F4E",
                                 "#3F5B52", "#6A5340", "#54406E", "#2F3E4E")
SKIN_PALETTE: tuple[str, ...] = ("#FFE3D0", "#FFD9C2", "#FFEADB", "#F8D0B4", "#FFE0C8")
BLUSH_PALETTE: tuple[str, ...] = ("#FF9FB2", "#FFB59C", "#F79AC0", "#FFA98A")
EYE_COLORS: tuple[str, ...] = ("#2F2A3D", "#3B2F4A", "#2B3A55", "#40322B", "#2D4A45")

# 背景装饰气泡的候选位置（决定组合多样性，同时保持画面轻盈）
BUBBLE_SPOTS: tuple[tuple[int, int, int], ...] = (
    (11, 12, 4), (52, 10, 3), (54, 51, 5), (10, 50, 3),
    (49, 23, 2), (15, 33, 2), (33, 8, 2), (57, 36, 2),
)


def is_valid_seed(seed: str) -> bool:
    """严格 seed 校验：仅允许字母数字下划线短横线，1~64 位。"""
    return bool(SEED_RE.fullmatch(str(seed or "")))


def is_admin_seed(seed: str) -> bool:
    """管理员专属头像种子：`admin` 或 `admin-*`。"""
    text = str(seed or "").strip().lower()
    return text == KIND_ADMIN or text.startswith(KIND_ADMIN + "-")


def seed_for(user: dict[str, Any] | None) -> str:
    """由用户行生成确定性头像 seed：管理员 `admin`，普通用户 `u-<id>-<hash8>`。"""
    if not user:
        return "guest"
    uid = int(user.get("id") or 0)
    if str(user.get("role") or "") == "admin":
        return KIND_ADMIN
    name = str(user.get("nickname") or user.get("email") or uid)
    digest = hashlib.sha256(f"avatar:{uid}:{name}".encode()).hexdigest()[:10]
    return f"u-{uid}-{digest}"


def _digest(seed: str) -> bytes:
    return hashlib.sha256(("sfa-avatar:" + str(seed)).encode("utf-8")).digest()


def _pick(pool: tuple[Any, ...], byte: int, shift: int = 0) -> Any:
    return pool[((byte >> shift) & 0xFF) % len(pool)]


def _admin_svg(seed: str) -> str:
    """管理员专属：扁平宇航员头盔 + 星光徽章。"""
    d = _digest(seed)
    # 管理员头像固定星夜蓝紫马卡龙底，确保全群一眼辨识官方身份
    bg = "#E8ECFF"
    bg2 = "#C9D4FF"
    suit = "#5B6CFF"
    suit_dark = "#3F4FD6"
    spark = "#FFC94D"
    visor = "#2B3566"
    twist = (d[0] % 4) * 12
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" '
        f'width="64" height="64" class="avatar-admin" data-avatar-kind="{KIND_ADMIN}" '
        'role="img" aria-label="管理员头像">'
        '<defs><linearGradient id="ad-bg" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="{bg}"/><stop offset="1" stop-color="{bg2}"/>'
        '</linearGradient></defs>'
        '<rect width="64" height="64" rx="18" fill="url(#ad-bg)"/>'
        # 星点
        f'<circle cx="12" cy="14" r="1.6" fill="{spark}" opacity=".9"/>'
        '<circle cx="52" cy="12" r="1.3" fill="#FFFFFF" opacity=".95"/>'
        f'<circle cx="54" cy="48" r="1.7" fill="{spark}" opacity=".85"/>'
        '<circle cx="10" cy="47" r="1.2" fill="#FFFFFF" opacity=".9"/>'
        # 宇航服肩部
        f'<path d="M14 58c1.5-8 7.5-12 18-12s16.5 4 18 12Z" fill="{suit}"/>'
        f'<path d="M24 50.5h16v4.2a2 2 0 0 1-2 2H26a2 2 0 0 1-2-2Z" fill="{suit_dark}" opacity=".65"/>'
        # 头盔外圈
        '<circle cx="32" cy="30" r="19.5" fill="#FFFFFF"/>'
        '<circle cx="32" cy="30" r="19.5" fill="none" stroke="#D7DDFF" stroke-width="1.6"/>'
        # 面罩
        f'<circle cx="32" cy="30" r="14.4" fill="{visor}"/>'
        '<path d="M21 25c3-5 8-7.5 13-7.2 2.4.1 4.2 1.2 3.6 2.6-4.6-.6-10.2.8-13.4 5.4-1.2 1.7-3.8.6-3.2-.8Z" '
        'fill="#FFFFFF" opacity=".34"/>'
        # 面罩里的微笑眼睛 + 腮红
        '<path d="M25.4 31.2c1.2-1.5 3.2-1.5 4.4 0" fill="none" stroke="#FFFFFF" '
        'stroke-width="1.8" stroke-linecap="round"/>'
        '<path d="M34.2 31.2c1.2-1.5 3.2-1.5 4.4 0" fill="none" stroke="#FFFFFF" '
        'stroke-width="1.8" stroke-linecap="round"/>'
        '<path d="M28.6 35.6c1.9 1.7 4.9 1.7 6.8 0" fill="none" stroke="#FFFFFF" '
        'stroke-width="1.7" stroke-linecap="round"/>'
        '<circle cx="23.4" cy="34.6" r="1.6" fill="#FF9FB2" opacity=".7"/>'
        '<circle cx="40.6" cy="34.6" r="1.6" fill="#FF9FB2" opacity=".7"/>'
        # 头顶星光徽章
        f'<g transform="translate(32 9.5) rotate({twist})">'
        f'<path d="M0-5.2 1.5-1.6 5.2-1.4 2.3.9 3.2 4.6 0 2.6-3.2 4.6-2.3.9-5.2-1.4-1.5-1.6Z" fill="{spark}"/>'
        '<circle cx="0" cy="0" r="1.2" fill="#FFFFFF" opacity=".9"/></g>'
        # 头盔侧耳罩
        f'<rect x="9.5" y="25" width="4.6" height="10" rx="2.3" fill="{suit}"/>'
        f'<rect x="49.9" y="25" width="4.6" height="10" rx="2.3" fill="{suit}"/>'
        '</svg>'
    )


def _user_svg(seed: str) -> str:
    """普通用户：扁平萌系卡通角色（马卡龙圆底 + 圆脸 / 萌耳 / 多样表情与头顶小配饰）。"""
    d = _digest(seed)
    bg, bg_deep = _pick(BG_PALETTE, d[0])
    ear_color = _pick(EAR_PALETTE, d[1])
    hair_color = _pick(HAIR_PALETTE, d[2])
    skin = _pick(SKIN_PALETTE, d[3])
    blush = _pick(BLUSH_PALETTE, d[4])
    eye_color = _pick(EYE_COLORS, d[5])
    ear_kind = d[6] % 4          # 0 圆耳 1 猫耳 2 熊耳 3 无耳（发髻）
    eye_kind = d[7] % 5          # 0 圆眼 1 星星眼 2 眯眯眼 3 眨眼 4 豆豆眼
    mouth_kind = d[8] % 4        # 0 微笑 1 张嘴笑 2 猫嘴 3 小圆嘴
    hair_kind = d[9] % 5         # 0 齐刘海 1 中分 2 侧分 3 呆毛 4 双丸子
    acc_kind = d[10] % 6         # 0 星星 1 天线 2 小叶 3 发卡 4 小花 5 无（呼吸点）
    blush_on = (d[11] % 5) != 0  # 80% 带腮红
    # 背景装饰气泡：两个位置由哈希位决定（组合多样性）
    b1 = BUBBLE_SPOTS[d[12] % len(BUBBLE_SPOTS)]
    b2 = BUBBLE_SPOTS[(d[13] >> 2) % len(BUBBLE_SPOTS)]
    bubbles = (
        f'<circle cx="{b1[0]}" cy="{b1[1]}" r="{b1[2]}" fill="#FFFFFF" opacity=".42"/>'
        f'<circle cx="{b2[0]}" cy="{b2[1]}" r="{b2[2]}" fill="#FFFFFF" opacity=".30"/>'
    )

    parts: list[str] = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" '
        f'width="64" height="64" class="avatar-user" data-avatar-kind="{KIND_USER}" '
        'role="img" aria-label="卡通头像">',
        f'<rect width="64" height="64" rx="18" fill="{bg}"/>',
        bubbles,
    ]

    # 萌耳 / 发髻（在头部后方）
    if ear_kind == 0:  # 圆耳
        parts.append(
            f'<circle cx="17" cy="22" r="7.2" fill="{ear_color}"/>'
            f'<circle cx="47" cy="22" r="7.2" fill="{ear_color}"/>'
            '<circle cx="17" cy="22" r="3.6" fill="#FFFFFF" opacity=".55"/>'
            '<circle cx="47" cy="22" r="3.6" fill="#FFFFFF" opacity=".55"/>'
        )
    elif ear_kind == 1:  # 猫耳
        parts.append(
            f'<path d="M15 26 17 9.5 28.5 18Z" fill="{ear_color}"/>'
            f'<path d="M49 26 47 9.5 35.5 18Z" fill="{ear_color}"/>'
            '<path d="M18.2 22.4 19.2 14.2 25 18.8Z" fill="#FFFFFF" opacity=".5"/>'
            '<path d="M45.8 22.4 44.8 14.2 39 18.8Z" fill="#FFFFFF" opacity=".5"/>'
        )
    elif ear_kind == 2:  # 熊耳
        parts.append(
            f'<circle cx="16.5" cy="19" r="8.2" fill="{ear_color}"/>'
            f'<circle cx="47.5" cy="19" r="8.2" fill="{ear_color}"/>'
            '<circle cx="16.5" cy="19" r="4.2" fill="#FFFFFF" opacity=".5"/>'
            '<circle cx="47.5" cy="19" r="4.2" fill="#FFFFFF" opacity=".5"/>'
        )
    elif ear_kind == 3:  # 双丸子
        parts.append(
            f'<circle cx="14.5" cy="17.5" r="6.4" fill="{hair_color}"/>'
            f'<circle cx="49.5" cy="17.5" r="6.4" fill="{hair_color}"/>'
            '<circle cx="14.5" cy="17.5" r="2.6" fill="#FFFFFF" opacity=".28"/>'
            '<circle cx="49.5" cy="17.5" r="2.6" fill="#FFFFFF" opacity=".28"/>'
        )

    # 头部
    parts.append(f'<ellipse cx="32" cy="36.5" rx="18.5" ry="17.2" fill="{skin}"/>')
    # 头发（顶部发盖）
    if hair_kind == 0:  # 齐刘海
        parts.append(
            '<path d="M13.8 33c0-11 8-18.5 18.2-18.5S50.2 22 50.2 33c-3.4-5-8.6-6.6-11.4-5.2'
            f'-3.4 1.8-8.2 1.6-11.4-.6-2.6-1.8-9.2-1-13.6 5.8Z" fill="{hair_color}"/>'
        )
    elif hair_kind == 1:  # 中分
        parts.append(
            '<path d="M14 32.5c0-11 8-18 18-18s18 7 18 18c-3-6-7.6-9-11.4-8.2-2.6.6-4.6 2.8-6.6 2.8'
            f's-4-2.2-6.6-2.8C21.6 23.5 17 26.5 14 32.5Z" fill="{hair_color}"/>'
        )
    elif hair_kind == 2:  # 侧分
        parts.append(
            '<path d="M13.6 33.5c-.6-11.5 8-19 18.6-19 9.6 0 17.6 6.4 18.2 17.4-4.6-5.4-9.4-7.6-14-6.4'
            f'-2.2.6-4 2.6-6.6 2.2-6.2-1-11.6 1.6-16.2 5.8Z" fill="{hair_color}"/>'
        )
    elif hair_kind == 3:  # 呆毛
        parts.append(
            '<path d="M14 33c0-11 8-18 18-18s18 7 18 18c-4-5.6-9.4-7.2-13-5.4-2.4 1.2-4.6.8-6-1.2'
            f'-1.6 2-4.4 2.6-7 1.8-3.8-1.2-7.6.8-10 4.8Z" fill="{hair_color}"/>'
            f'<path d="M32 15.6c1.4-3.6 4.2-4.4 5.6-3.6-.6 2.6-2.6 4.2-5.6 4.8Z" fill="{hair_color}"/>'
        )
    else:  # 双丸子发盖
        parts.append(
            '<path d="M14 33c0-11 8-18.2 18-18.2S50 22 50 33c-3.2-4.6-8-6.4-11.6-5.2'
            f'-3 1-6 1-8.8-.4-3.4-1.6-10.2-.8-15.6 5.6Z" fill="{hair_color}"/>'
        )

    # 头顶小配饰
    if acc_kind == 0:  # 星星
        parts.append(
            '<g transform="translate(32 8.6)"><path d="M0-4.6 1.3-1.4 4.6-1.2 2 .8 2.8 4 0 2.2-2.8 4-2 .8-4.6-1.2-1.3-1.4Z" '
            'fill="#FFC94D"/><circle r="1" fill="#FFFFFF" opacity=".85"/></g>'
        )
    elif acc_kind == 1:  # 天线
        parts.append(
            f'<path d="M32 17.2V10" stroke="{hair_color}" stroke-width="1.8" stroke-linecap="round"/>'
            '<circle cx="32" cy="8.4" r="2.8" fill="#FF8FA3"/>'
            '<circle cx="31.2" cy="7.6" r=".9" fill="#FFFFFF" opacity=".85"/>'
        )
    elif acc_kind == 2:  # 小叶
        parts.append(
            '<path d="M32 16.8c.4-4.4 3.4-6.6 7.4-6.2-.4 4.4-3.4 6.6-7.4 6.2Z" fill="#7ED6A5"/>'
            '<path d="M32 16.8c-.3-3.2-2.2-4.8-5-4.8.2 3 1.8 4.6 5 4.8Z" fill="#9BE3BF"/>'
            '<path d="M32 17.6V11.4" stroke="#5DBE8A" stroke-width="1.2" stroke-linecap="round"/>'
        )
    elif acc_kind == 3:  # 发卡
        parts.append(
            '<rect x="38.4" y="19.6" width="9" height="3.4" rx="1.7" fill="#FFC94D" '
            'transform="rotate(22 42.9 21.3)"/>'
            '<circle cx="47.4" cy="23.2" r="1.6" fill="#FF8FA3"/>'
        )
    elif acc_kind == 4:  # 小花
        parts.append(
            '<g transform="translate(47 16.5)">'
            '<circle cx="0" cy="-3" r="2.2" fill="#FFFFFF"/><circle cx="2.9" cy="-.9" r="2.2" fill="#FFFFFF"/>'
            '<circle cx="1.8" cy="2.5" r="2.2" fill="#FFFFFF"/><circle cx="-1.8" cy="2.5" r="2.2" fill="#FFFFFF"/>'
            '<circle cx="-2.9" cy="-.9" r="2.2" fill="#FFFFFF"/><circle r="1.9" fill="#FFC94D"/></g>'
        )
    else:  # 无配饰：头顶轻呼吸点
        parts.append('<circle cx="32" cy="9.5" r="1.6" fill="#FFFFFF" opacity=".7"/>')

    # 腮红
    if blush_on:
        parts.append(
            f'<ellipse cx="20.4" cy="41.2" rx="3.4" ry="2.2" fill="{blush}" opacity=".62"/>'
            f'<ellipse cx="43.6" cy="41.2" rx="3.4" ry="2.2" fill="{blush}" opacity=".62"/>'
        )

    # 眼睛
    if eye_kind == 0:  # 圆眼
        parts.append(
            f'<circle cx="24.8" cy="35.6" r="2.5" fill="{eye_color}"/>'
            f'<circle cx="39.2" cy="35.6" r="2.5" fill="{eye_color}"/>'
            '<circle cx="25.6" cy="34.7" r=".85" fill="#FFFFFF"/>'
            '<circle cx="40" cy="34.7" r=".85" fill="#FFFFFF"/>'
        )
    elif eye_kind == 1:  # 星星眼
        parts.append(
            f'<circle cx="24.8" cy="35.6" r="2.9" fill="{eye_color}"/>'
            f'<circle cx="39.2" cy="35.6" r="2.9" fill="{eye_color}"/>'
            '<path d="M24.8 33.9l.5 1.2 1.2.4-1.2.5-.5 1.2-.5-1.2-1.2-.5 1.2-.4Z" fill="#FFFFFF"/>'
            '<path d="M39.2 33.9l.5 1.2 1.2.4-1.2.5-.5 1.2-.5-1.2-1.2-.5 1.2-.4Z" fill="#FFFFFF"/>'
        )
    elif eye_kind == 2:  # 眯眯眼
        parts.append(
            f'<path d="M22.2 36.2c1.6-2 3.6-2 5.2 0" fill="none" stroke="{eye_color}" '
            'stroke-width="2" stroke-linecap="round"/>'
            f'<path d="M36.6 36.2c1.6-2 3.6-2 5.2 0" fill="none" stroke="{eye_color}" '
            'stroke-width="2" stroke-linecap="round"/>'
        )
    elif eye_kind == 3:  # 眨眼
        parts.append(
            f'<circle cx="24.8" cy="35.6" r="2.5" fill="{eye_color}"/>'
            '<circle cx="25.6" cy="34.7" r=".85" fill="#FFFFFF"/>'
            f'<path d="M36.4 35.6h5.6" fill="none" stroke="{eye_color}" stroke-width="2" stroke-linecap="round"/>'
        )
    else:  # 豆豆眼
        parts.append(
            f'<circle cx="25" cy="35.8" r="1.8" fill="{eye_color}"/>'
            f'<circle cx="39" cy="35.8" r="1.8" fill="{eye_color}"/>'
        )

    # 嘴巴
    if mouth_kind == 0:  # 微笑
        parts.append(
            '<path d="M28.4 41.4c1.8 1.8 5.4 1.8 7.2 0" fill="none" stroke="#7A4B52" '
            'stroke-width="1.8" stroke-linecap="round"/>'
        )
    elif mouth_kind == 1:  # 张嘴笑
        parts.append(
            '<path d="M27.4 40.4h9.2c-.4 3-2.2 4.6-4.6 4.6s-4.2-1.6-4.6-4.6Z" fill="#8A4A55"/>'
            '<path d="M29.4 43.2c1.4.9 3.8.9 5.2 0-.8-1.4-4.4-1.4-5.2 0Z" fill="#FF8FA3"/>'
        )
    elif mouth_kind == 2:  # 猫嘴
        parts.append(
            '<path d="M27.8 41c1.4 1.4 2.8 1.4 4.2 0 1.4 1.4 2.8 1.4 4.2 0" fill="none" '
            'stroke="#7A4B52" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    else:  # 小圆嘴
        parts.append('<ellipse cx="32" cy="42.4" rx="2" ry="2.4" fill="#8A4A55"/>')

    parts.append("</svg>")
    return "".join(parts)


BOT_SEED = "bot"


def is_bot_seed(seed: str) -> bool:
    """Gate 16B：系统智能助手「星空小助手」专属头像种子。"""
    return str(seed or "").strip().lower() == BOT_SEED


def _bot_svg(_seed: str) -> str:
    """Gate 16B：星空小助手专属扁平头像 —— 晴蓝圆底 + 星形天线 + 对话气泡笑脸。"""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" role="img">'
        '<circle cx="32" cy="32" r="32" fill="#E4F1FF"/>'
        '<circle cx="50" cy="13" r="3" fill="#BBDCFF"/>'
        '<circle cx="12" cy="48" r="2.4" fill="#BBDCFF"/>'
        '<path d="M32 9.5l2.2 4.6 5 .7-3.6 3.5.9 5-4.5-2.4-4.5 2.4.9-5-3.6-3.5 5-.7L32 9.5Z" fill="#FFC857"/>'
        '<rect x="12" y="20" width="40" height="30" rx="12" fill="#0071E3"/>'
        '<path d="M21 48.5l-2.2 6.2 8.6-4.6Z" fill="#0071E3"/>'
        '<circle cx="24" cy="32" r="3" fill="#FFFFFF"/>'
        '<circle cx="40" cy="32" r="3" fill="#FFFFFF"/>'
        '<path d="M25.5 39c2 2.4 4.4 3.6 6.5 3.6s4.5-1.2 6.5-3.6" fill="none" stroke="#FFFFFF" '
        'stroke-width="2.4" stroke-linecap="round"/>'
        '</svg>'
    )


def render_svg(seed: str) -> str:
    """按 seed 生成确定性扁平卡通 SVG 字符串；非法 seed 抛 ValueError。"""
    text = str(seed or "")
    if not is_valid_seed(text):
        raise ValueError("头像标识不合法")
    if is_bot_seed(text):
        return _bot_svg(text)
    if is_admin_seed(text):
        return _admin_svg(text)
    return _user_svg(text)
