"""Known crops, maturity times and non-conflicting image-template paths."""
from pathlib import Path
import numpy as np
from .seedbar_calibration import save_device_seed

PRESETS = {
    '黄色向日葵': (1, 'yellow.png'),
    '彩色向日葵': (3, 'rainbow.png'),
    '白色初心蕊': (15, 'white_chuxin.png'),
    '粉色初心蕊': (15, 'pink_chuxin.png'),
    '粉色筑梦花': (30, 'pink_zhumeng.png'),
    '蓝色筑梦花': (30, 'blue_zhumeng.png'),
    '紫色听海铃': (60, 'purple_tinghai.png'),
    '蓝色听海铃': (60, 'blue_tinghai.png'),
    '珊瑚星云球': (120, 'coral_xingyun.png'),
    '彩色星云球': (120, 'rainbow_xingyun.png'),
    '黄色时光珀': (180, 'gold_butterfly.png'),
    '红色时光珀': (180, 'red_butterfly.png'),
    '草莓毛绒绒': (240, 'pink_cat_flower.png'),
}
CUSTOM = '自定义作物'
CHOICES = (*PRESETS, CUSTOM)
ALL_FRIEND_CROPS = '全部作物'
CUSTOM_FRIEND_CROP = '自定义采集作物'
FRIEND_CROP_CHOICES = (ALL_FRIEND_CROPS, *PRESETS, CUSTOM_FRIEND_CROP)

LEGACY_CROP_NAMES = {
    '金色蝴蝶花（暂名）': '黄色时光珀',
    '红色蝴蝶花（暂名）': '红色时光珀',
    '粉色猫脸花（暂名）': '草莓毛绒绒',
}


def canonical_crop_name(name):
    if isinstance(name, str):
        return LEGACY_CROP_NAMES.get(name, name)
    return name


def named_friend_crop(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 30 or name != name.strip() or
            not all(c.isalnum() or c in ' _-·（）()' for c in name) or
            name in (*FRIEND_CROP_CHOICES, CUSTOM) or canonical_crop_name(name) != name):
        raise ValueError('请输入 1～30 个字符的新品种名称，可用文字、数字、空格、括号、横线、下划线和间隔号。')
    return name


def friend_crop_sample_path(data, crop):
    directory = Path(data) / 'friend_crop_templates'
    if crop == CUSTOM_FRIEND_CROP:
        return directory / 'custom.png'
    if crop in PRESETS:
        return directory / PRESETS[crop][1]
    return directory / 'named' / f'crop-{named_friend_crop(crop)}.png'


def friend_crop_choices(data):
    directory = Path(data) / 'friend_crop_templates' / 'named'
    names = []
    for path in sorted(directory.glob('crop-*.png')):
        if path.is_file():
            try:
                names.append(named_friend_crop(path.stem[5:]))
            except ValueError:
                continue
    builtins = FRIEND_CROP_CHOICES if friend_crop_sample_path(data, CUSTOM_FRIEND_CROP).is_file() else FRIEND_CROP_CHOICES[:-1]
    return (*builtins, *names)


def farm_catalog(settings):
    entries = settings.get('farm_catalog')
    result = {}
    if isinstance(entries, dict):
        for name, minutes in entries.items():
            try:
                named_friend_crop(name)
                if type(minutes) in (int, float) and .1 <= minutes <= 1440:
                    result[name] = minutes
            except ValueError:
                continue
    return result


def named_seed_path(data, crop):
    return Path(data) / 'farm_crop_templates' / 'named' / f'crop-{named_friend_crop(crop)}.png'


def template_path(root, data, crop):
    root, data = Path(root), Path(data)
    if crop == CUSTOM:
        return data / 'farm_custom_seed.png'
    if crop not in PRESETS:
        return named_seed_path(data, crop)
    filename = PRESETS[crop][1]
    override = data / 'farm_crop_templates' / filename
    return override if override.is_file() else root / 'assets' / 'farm' / filename

def save_template(image, data, crop, x, y, *, bar=(80, 1620, 790, 1750), path=None):
    if crop not in CHOICES:
        named_friend_crop(crop)
    device_sample = path is not None
    if path is None:
        path = (Path(data) / 'farm_custom_seed.png' if crop == CUSTOM else
                Path(data) / 'farm_crop_templates' / PRESETS[crop][1] if crop in PRESETS else
                named_seed_path(data, crop))
    # Icons at either edge may be clipped by the scrolling viewport.  Keep the
    # entire template inside it, and use a consistent vertical crop so the
    # seed count below the icon is not captured when the user clicks low.
    left, top, right, bottom = bar
    ratio = (bottom - top) / 130 if device_sample else 1.
    if not left + 55 * ratio <= x <= right - 75 * ratio:
        raise ValueError('作物图标太靠近作物栏边缘，请先滑动到中间再采集。')
    y = top + round(65 * ratio)
    dx, dy = round(40 * ratio), round(45 * ratio)
    icon = image.crop((x-dx, y-dy, x+dx, y+dy))
    # Locked items in the seed bar are grey and overlaid by a lock. Reject
    # visibly desaturated icons rather than using them as clickable templates.
    hsv = np.asarray(icon.crop((round(dx/4), round(2*dy/9), round(7*dx/4), round(16*dy/9))).convert('HSV'))
    saturation, value = hsv[:, :, 1], hsv[:, :, 2]
    grey = ((saturation < 35) & (value > 65)).mean()
    colourful = ((saturation > 60) & (value > 80)).mean()
    if grey > .45 and colourful < .15:
        raise ValueError('该作物图标显示为灰色锁定；请先在游戏中解锁后再采集。')
    save_device_seed(icon, path)
    return path
