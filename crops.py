"""Known crops, maturity times and non-conflicting image-template paths."""
from pathlib import Path
import numpy as np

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
}
CUSTOM = '自定义作物'
CHOICES = tuple(PRESETS) + (CUSTOM,)

def template_path(root, data, crop):
    root, data = Path(root), Path(data)
    if crop == CUSTOM:
        return data / 'farm_custom_seed.png'
    if crop not in PRESETS:
        raise ValueError('未知作物：' + str(crop))
    filename = PRESETS[crop][1]
    override = data / 'farm_crop_templates' / filename
    return override if override.is_file() else root / 'assets' / 'farm' / filename

def save_template(image, data, crop, x, y):
    if crop == CUSTOM:
        path = Path(data) / 'farm_custom_seed.png'
    elif crop in PRESETS:
        path = Path(data) / 'farm_crop_templates' / PRESETS[crop][1]
    else:
        raise ValueError('请先选择作物。')
    # Icons at either edge may be clipped by the scrolling viewport.  Keep the
    # entire template inside it, and use a consistent vertical crop so the
    # seed count below the icon is not captured when the user clicks low.
    if not 135 <= x <= 715:
        raise ValueError('作物图标太靠近作物栏边缘，请先滑动到中间再采集。')
    y = 1685
    icon = image.crop((x-40, y-45, x+40, y+45))
    # Locked items in the seed bar are grey and overlaid by a lock. Reject
    # visibly desaturated icons rather than using them as clickable templates.
    hsv = np.asarray(icon.crop((10, 10, 70, 80)).convert('HSV'))
    saturation, value = hsv[:, :, 1], hsv[:, :, 2]
    grey = ((saturation < 35) & (value > 65)).mean()
    colourful = ((saturation > 60) & (value > 80)).mean()
    if grey > .45 and colourful < .15:
        raise ValueError('该作物图标显示为灰色锁定；请先在游戏中解锁后再采集。')
    path.parent.mkdir(parents=True, exist_ok=True)
    icon.save(path)
    return path
