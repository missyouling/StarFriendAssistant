"""用户设置（Gate 9A v7）：与 App 设置页字段 100% 对齐，双向实时同步。

字段：adb_host / adb_port / keep_alive_audio / keep_alive_location / auto_reconnect / theme /
show_onboarding_nav（Gate 14D：侧边栏是否显示「连接向导」，默认 true）。
show_invites_nav（Gate 17C：管理员侧边栏是否显示「邀请码管理」，默认 true）。
存储：`user_settings(user_id, value_json, revision, updated_by, updated_at)`；
写入采用字段级合并 + LWW（revision 单调递增，不因旧 expected_revision 拒绝），
事件广播由调用方通过 EventBus 发出 `user_settings_updated`（带 client_id 防回环）。
"""
from __future__ import annotations

import json
from typing import Any

from . import db

DEFAULTS: dict[str, Any] = {
    "adb_host": "",              # 留空表示默认 127.0.0.1
    "adb_port": 42555,
    "keep_alive_audio": True,
    "keep_alive_location": False,
    "auto_reconnect": True,
    "theme": "orbital",          # orbital（星穹温室）/ daylight（鸿蒙晴昼）/ auto（自动日夜）
    # Gate 12B：邮件通知订阅（仅邮件渠道；任务类通知默认全部关闭，用户按需开启）
    "notify_task_report": False,     # 每轮种植/订单任务完成后的精炼执行报告
    "notify_tunnel_offline": False,  # 隧道意外离线达到阈值告警
    "notify_tunnel_online": False,   # 隧道离线后恢复上线通知
    "notify_task_error": False,      # 任务异常 / 自愈连续失败进入退避告警
    # Gate 13C：系统维护通知（默认开启；仅此一项默认勾选，其余邮件通知默认保持关闭）
    "notify_maintenance": True,
    # Gate 13A：推送频率与离线告警阈值
    "notify_frequency": "instant",   # instant（每次触发时推送）/ hourly（每小时汇总）/ daily（每日汇总）
    "notify_daily_time": "21:00",    # 每日汇总发送时间（HH:MM）
    "notify_offline_seconds": 120,   # 离线告警延迟阈值（秒）：0 立即 / 60 / 120 默认 / 300
    # Gate 14D：界面显示 —— 侧边栏是否显示「连接向导」（默认显示；关闭后仍可直连 /app/onboarding）
    "show_onboarding_nav": True,
    # Gate 14I：界面显示 —— 侧边栏是否显示「使用手册」（默认显示；关闭后仍可直连 /manual 与页脚入口）
    "show_manual_nav": True,
    # Gate 17C：界面显示 —— 管理员侧边栏是否显示「邀请码管理」（默认显示；关闭后仍可直连 /app/invites）
    "show_invites_nav": True,
    # Gate 21G：运行日志条数上限（100~5000，默认 500；后端缓冲 / API / 前端展示三处同步）
    "log_lines_limit": 500,
}
BOOL_KEYS = {
    "keep_alive_audio", "keep_alive_location", "auto_reconnect",
    "notify_task_report", "notify_tunnel_offline", "notify_tunnel_online", "notify_task_error",
    "notify_maintenance", "show_onboarding_nav", "show_manual_nav", "show_invites_nav",
}
# Gate 13A：推送频率与离线告警阈值白名单
NOTIFY_FREQUENCIES = {"instant", "hourly", "daily"}
OFFLINE_THRESHOLD_CHOICES = (0, 60, 120, 300)
THEMES = {"orbital", "daylight", "auto"}
# 自动日夜主题的时段：06:00~18:59 浅色（daylight），19:00~05:59 深色（orbital）
AUTO_DAY_START_HOUR = 6
AUTO_DAY_END_HOUR = 19


def auto_theme_for_hour(hour: int) -> str:
    """Gate 11B：按本地小时数换算自动主题（白天浅色 / 夜间深色）。"""
    try:
        h = int(hour) % 24
    except (TypeError, ValueError):
        h = 0
    return "daylight" if AUTO_DAY_START_HOUR <= h < AUTO_DAY_END_HOUR else "orbital"


def _row(user_id: int) -> dict[str, Any] | None:
    return db.q1("SELECT * FROM user_settings WHERE user_id = ?", (int(user_id),))


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _validate(raw: dict[str, Any]) -> dict[str, Any]:
    """只保留已知字段并做类型/范围归一；非法值抛 ValueError（API 转 400）。"""
    cleaned: dict[str, Any] = {}
    if "adb_host" in raw and raw["adb_host"] is not None:
        host = str(raw["adb_host"]).strip()
        if len(host) > 255:
            raise ValueError("调试地址过长")
        if any(ch.isspace() for ch in host):
            raise ValueError("调试地址不能包含空白字符")
        cleaned["adb_host"] = host
    if "adb_port" in raw and raw["adb_port"] is not None:
        value = raw["adb_port"]
        if isinstance(value, str) and value.strip() == "":
            value = DEFAULTS["adb_port"]
        try:
            port = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("无线调试端口必须是整数") from exc
        if not 1024 <= port <= 65535:
            raise ValueError("无线调试端口必须在 1024~65535 之间")
        cleaned["adb_port"] = port
    for key in BOOL_KEYS:
        if key in raw and raw[key] is not None:
            cleaned[key] = _to_bool(raw[key])
    if "theme" in raw and raw["theme"] is not None:
        theme = str(raw["theme"]).strip()
        if theme not in THEMES:
            raise ValueError("外观主题只能是 orbital、daylight 或 auto")
        cleaned["theme"] = theme
    if "notify_frequency" in raw and raw["notify_frequency"] is not None:
        freq = str(raw["notify_frequency"]).strip().lower()
        if freq not in NOTIFY_FREQUENCIES:
            raise ValueError("推送频率只能是 instant、hourly 或 daily")
        cleaned["notify_frequency"] = freq
    if "notify_daily_time" in raw and raw["notify_daily_time"] is not None:
        text = str(raw["notify_daily_time"]).strip()
        parts = text.split(":")
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            raise ValueError("每日汇总时间格式应为 HH:MM")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("每日汇总时间超出范围（00:00~23:59）")
        cleaned["notify_daily_time"] = f"{hour:02d}:{minute:02d}"
    if "log_lines_limit" in raw and raw["log_lines_limit"] is not None:
        value = raw["log_lines_limit"]
        if isinstance(value, bool):
            raise ValueError("日志条数上限必须是 100~5000 的整数")
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("日志条数上限必须是 100~5000 的整数") from exc
        if not 100 <= number <= 5000:
            raise ValueError("日志条数上限必须在 100~5000 之间")
        cleaned["log_lines_limit"] = number
    if "notify_offline_seconds" in raw and raw["notify_offline_seconds"] is not None:
        value = raw["notify_offline_seconds"]
        if isinstance(value, str) and value.strip() == "":
            value = DEFAULTS["notify_offline_seconds"]
        try:
            seconds = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("离线告警阈值必须是整数秒") from exc
        if seconds not in OFFLINE_THRESHOLD_CHOICES:
            raise ValueError("离线告警阈值仅支持 0 / 60 / 120 / 300 秒")
        cleaned["notify_offline_seconds"] = seconds
    return cleaned


def get(user_id: int) -> dict[str, Any]:
    """读用户设置：默认值 + 已存值，附带 revision/updated_at/updated_by。"""
    row = _row(user_id)
    value = dict(DEFAULTS)
    revision = 0
    updated_at = 0
    updated_by = ""
    if row is not None:
        try:
            stored = json.loads(row["value_json"])
        except (TypeError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            value.update(_validate(stored))
        revision = int(row["revision"] or 0)
        updated_at = int(row["updated_at"] or 0)
        updated_by = str(row["updated_by"] or "")
    return {
        "settings": value,
        "revision": revision,
        "updated_at": updated_at,
        "updated_by": updated_by,
    }


def patch(user_id: int, values: dict[str, Any], *, source: str = "web") -> dict[str, Any]:
    """部分字段合并 + LWW：revision 自增，未知/未提交字段保持原值。"""
    if not isinstance(values, dict):
        raise ValueError("设置必须是对象")
    cleaned = _validate(values)
    stamp = db.now()
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM user_settings WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        current_revision = int(row["revision"]) if row else 0
        current: dict[str, Any] = dict(DEFAULTS)
        if row:
            try:
                stored = json.loads(row["value_json"])
            except (TypeError, ValueError):
                stored = {}
            if isinstance(stored, dict):
                try:
                    current.update(_validate(stored))
                except ValueError:
                    pass
        current.update(cleaned)
        new_revision = current_revision + 1
        payload = json.dumps(current, ensure_ascii=False, sort_keys=True)
        if row:
            conn.execute(
                "UPDATE user_settings SET value_json = ?, revision = ?, updated_by = ?,"
                " updated_at = ? WHERE user_id = ?",
                (payload, new_revision, str(source)[:32], stamp, int(user_id)),
            )
        else:
            conn.execute(
                "INSERT INTO user_settings(user_id, value_json, revision, updated_by, updated_at)"
                " VALUES (?,?,?,?,?)",
                (int(user_id), payload, new_revision, str(source)[:32], stamp),
            )
    return {
        "settings": dict(current),
        "revision": new_revision,
        "updated_at": stamp,
        "updated_by": str(source)[:32],
    }


def theme_for(user_id: int | None) -> str:
    """模板首屏主题：已登录按用户设置（缺省 orbital）。

    Gate 11B：auto 模式下按服务器本地时间换算实际主题，并把偏好值写回 data-theme-pref
    由前端 theme-boot.js / topbar.js 继续按本地小时滚动切换。
    """
    if not user_id:
        return "orbital"
    try:
        theme = str(get(int(user_id))["settings"].get("theme") or "orbital")
    except Exception:  # noqa: BLE001 - 渲染不能因设置读取失败而崩
        return "orbital"
    if theme == "auto":
        import time

        return auto_theme_for_hour(time.localtime().tm_hour)
    return theme if theme in THEMES else "orbital"


def theme_pref(user_id: int | None) -> str:
    """用户主题偏好原值（orbital / daylight / auto）。"""
    if not user_id:
        return "orbital"
    try:
        theme = str(get(int(user_id))["settings"].get("theme") or "orbital")
    except Exception:  # noqa: BLE001
        return "orbital"
    return theme if theme in THEMES else "orbital"


def show_manual_nav(user_id: int | None) -> bool:
    """Gate 14I：侧边栏是否显示「使用手册」（默认 True；读取失败按默认显示）。"""
    if not user_id:
        return True
    try:
        return bool(get(int(user_id))["settings"].get("show_manual_nav", True))
    except Exception:  # noqa: BLE001
        return True


def show_invites_nav(user_id: int | None) -> bool:
    """Gate 17C：管理员侧边栏是否显示「邀请码管理」（默认 True；读取失败按默认显示）。"""
    if not user_id:
        return True
    try:
        return bool(get(int(user_id))["settings"].get("show_invites_nav", True))
    except Exception:  # noqa: BLE001
        return True


def show_onboarding_nav(user_id: int | None) -> bool:
    """Gate 14D：侧边栏是否显示「连接向导」（默认 True；读取失败按默认显示）。"""
    if not user_id:
        return True
    try:
        return bool(get(int(user_id))["settings"].get("show_onboarding_nav", True))
    except Exception:  # noqa: BLE001
        return True
