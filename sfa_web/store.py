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
    """把配置收敛成 `FarmRunner` 能直接吃的参数。"""
    config = load(user_id)
    return {
        "crop_name": config["crop_name"],
        "minutes": config["minutes"],
        "click_interval_ms": config["click_interval_ms"],
        "auto_open": config["auto_open"],
        "device_batch": config["device_batch"],
        "friend_harvest": config["friend_harvest"],
        "friend_interval_ms": config["friend_interval_ms"],
        "slow_mode": config["slow_mode"],
        "grid_model_beta": config["grid_model_beta"],
        "resume_current_garden": config["resume_current_garden"],
    }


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