"""每用户配置的读写：落 `app_settings` 的 `farm:<user_id>`，值是一段 JSON。

为什么不单独建表：配置只是一份键值集合，键集合由 `features.py` 唯一决定，
建表会把白名单分散到两处，改一个开关要动两个文件。
"""
from __future__ import annotations

import json
from typing import Any

from . import db, features

KEY = "farm:{}"


def load(user_id: int) -> dict[str, Any]:
    raw = db.setting(KEY.format(user_id), "")
    if not raw:
        return features.defaults()
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        stored = {}
    return features.merged(stored if isinstance(stored, dict) else {})


def save(user_id: int, patch: dict[str, Any]) -> dict[str, Any]:
    cleaned = features.sanitize(patch)
    merged = load(user_id)
    merged.update(cleaned)
    db.set_setting(KEY.format(user_id), json.dumps(merged, ensure_ascii=False, sort_keys=True))
    return merged


def run_options(user_id: int) -> dict[str, Any]:
    """运行期启动指令。

    业务参数一律以配置中心（device_config 的 farm 模块）为唯一真相源，
    这里不再携带任何种植参数，避免历史默认值（白晶 / 600ms 等）覆盖用户配置。
    返回空 dict 表示「只走配置中心」。
    """
    return {}


def short_links() -> dict[str, str]:
    return {
        "app": db.setting("download_app_url", ""),
        "conf": db.setting("download_conf_url", ""),
    }


def set_short_links(app_url: str = "", conf_url: str = "") -> None:
    if app_url:
        db.set_setting("download_app_url", app_url.strip())
    if conf_url:
        db.set_setting("download_conf_url", conf_url.strip())