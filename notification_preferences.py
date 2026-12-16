# Shared notification options for both UIs and scheduled Windows tasks.
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

DOWNLOAD_URL = 'https://appgallery.huawei.com/app/detail?channelId=SHARE&id=com.weiv.wol&source=appshare'
DOWNLOAD_HELP = '普通种植无需配套应用。若想接收手机通知或云推送，请先从华为应用市场安装鸿蒙应用「电脑唤醒」，再按需启用并配对。'
DEFAULTS = {'windows': True, 'phone': False, 'cloud': False}


def read_notification_preferences(data):
    try:
        saved = json.loads((Path(data) / 'notification_preferences.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return DEFAULTS.copy()
    if not isinstance(saved, dict):
        return DEFAULTS.copy()
    return {name: saved[name] if type(saved.get(name)) is bool else default
            for name, default in DEFAULTS.items()}


def save_notification_preferences(data, values):
    data = Path(data)
    data.mkdir(parents=True, exist_ok=True)
    result = {name: values.get(name, default) is True for name, default in DEFAULTS.items()}
    with NamedTemporaryFile(dir=data, mode='w', encoding='utf-8', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(result, stream)
        finally:
            stream.flush()
    try:
        os.replace(temporary, data / 'notification_preferences.json')
    finally:
        temporary.unlink(missing_ok=True)
    return result
