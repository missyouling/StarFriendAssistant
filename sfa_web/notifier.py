"""Gate 12B / 13A：邮件通知订阅（仅邮件渠道，异步发送 + 冷却防刷屏 + 汇总队列）。

四类通知（均默认关闭，用户可在「设置 → 用户设置 → 邮件通知」按需开启）：
  1. notify_task_report     每轮种植/订单任务完成后发送 HTML 执行报告
                            （Gate 13A：纯巡检空报告「收获 0 / 播种 0 / 订单 0」不发）；
  2. notify_tunnel_offline  隧道意外离线达到阈值后发送下线告警（阈值可由用户配置 0/60/120/300 秒）；
  3. notify_tunnel_online   仅在**确实发送过离线告警**后恢复上线时发送成对恢复通知；
  4. notify_task_error      任务异常或自愈连续失败进入退避时发送告警邮件
                            （Gate 13A：含中文异常名称与排查建议，可取到最近一帧时以 CID 内联图片）。

Gate 13A 新增：
  - 推送频率：instant（每次触发时推送，默认）/ hourly（每小时汇总 1 次）/ daily（每日汇总 1 次，可设时间）；
  - 汇总模式下事件暂存 notify_queue，到点合并发送一封结构化汇总邮件；
  - 四类 HTML 模板统一卡片式外壳（状态徽章 + 指标块 + 直达控制台按钮），兼容主流邮箱客户端。

设计约束：
  - 统一复用系统已配置的 SMTP 邮件服务（system_settings.smtp_settings / mailer.send）；
  - 所有发送都在后台 daemon 线程执行，绝不阻塞种植主线程或请求线程；
  - 每类通知带冷却时间（按 user_id + kind 记录最近发送时间），防止刷屏；
  - SMTP 未配置或用户未开启对应开关时静默跳过，不产生任何异常。
"""
from __future__ import annotations

import html
import io
import json
import os
import threading
import time
from typing import Any

from . import channels, config, db, mailer, system_settings, user_settings

# 冷却秒数：同一用户同一类通知在该窗口内最多发一封
COOLDOWN_SECONDS: dict[str, int] = {
    "task_report": 30,
    "tunnel_offline": 600,
    "tunnel_online": 60,
    "task_error": 300,
    "summary": 30,
    "maintenance_start": 0,
    "maintenance_resume": 0,
}
# 隧道离线告警默认阈值：持续离线达到该秒数才发告警（防 5G 瞬断误报）
TUNNEL_OFFLINE_THRESHOLD_SECONDS = 120
# 汇总队列最多保留条数（防异常堆积）
QUEUE_MAX_ROWS = 500

_lock = threading.Lock()
_last_sent: dict[tuple[int, str], float] = {}
# 隧道在线态记忆：user_id -> bool（用于判定「离线→恢复上线」边沿）
_tunnel_state: dict[int, bool] = {}
# 隧道离线起点：user_id -> monotonic 时间戳
_offline_since: dict[int, float] = {}
# Gate 13A：离线起点墙钟时间（epoch 秒，用于告警/恢复邮件里的精确时间点）
_offline_started_wall: dict[int, float] = {}
# Gate 13A：是否已实际发送过离线告警（仅此时恢复上线才发成对恢复邮件）
_offline_alert_sent: dict[int, bool] = {}
# Gate 13A：后台汇总调度线程
_scheduler_thread: threading.Thread | None = None
_scheduler_started = False

# 偏好字段 → 通知类型
PREF_FOR_KIND: dict[str, str] = {
    "task_report": "notify_task_report",
    "tunnel_offline": "notify_tunnel_offline",
    "tunnel_online": "notify_tunnel_online",
    "task_error": "notify_task_error",
    # Gate 13C：系统维护通知（默认开启，群发不受用户冷却与推送频率限制）
    "maintenance_start": "notify_maintenance",
    "maintenance_resume": "notify_maintenance",
}

# Gate 13A：常见异常的中文名称与排查建议
ERROR_HINTS: dict[str, tuple[str, str]] = {
    "SeedBarUnavailable": (
        "作物栏不可见",
        "请确认手机端已打开鸿蒙星空并进入自己的花园，作物栏完整可见；若被弹窗遮挡，手动关闭后会自动恢复。",
    ),
    "OrderViewUnavailable": (
        "花园订单视图不可读",
        "请确认鸿蒙星空在前台且停留在自己的花园，订单气泡未被弹窗遮挡；检查网络后会自动重试。",
    ),
    "OrderEntryUnavailable": (
        "未确认花园订单入口",
        "请手动打开一次花园订单面板并关闭其他弹窗，再等待系统自动重试。",
    ),
    "OrderPanelBlocked": (
        "花园订单面板无法安全恢复",
        "订单面板可能卡住，请手动关闭订单面板并确认回到花园主界面。",
    ),
    "OrderScrollUnconfirmed": (
        "订单列表滚动结果未确认",
        "请检查手机是否卡顿或误触，稍后系统会自动重新清点订单。",
    ),
    "FarmBatchConflict": (
        "地块批次结果冲突",
        "本轮地块状态与记录不一致，系统已清理待确认批次；如反复出现请检查花园布局或重新识别地块。",
    ),
    "PlotResponseUnconfirmed": (
        "地块点击无响应",
        "请确认手机未锁屏、鸿蒙星空可正常点击；系统会重新识别地块状态后继续。",
    ),
    "ProbeLandingUnconfirmed": (
        "试探落点未确认",
        "请检查手机屏幕尺寸与坐标映射是否变化（是否改过分辨率/显示大小），必要时重新标定。",
    ),
    "FarmForegroundUnavailable": (
        "无法确认鸿蒙星空独占前台",
        "请关闭其他悬浮窗/弹窗，确认鸿蒙星空处于前台后系统会自动重新拉起。",
    ),
    "FarmDeviceLocked": (
        "设备已锁屏",
        "手机处于密码锁屏状态，请人工解锁后重新开启种植任务。",
    ),
    "GardenCalibrationRequired": (
        "需要重新标定花园几何",
        "花园位置或视口发生变化，请到「识别与定位管理」重新识别地块与标定位置。",
    ),
    "GardenPositionUnavailable": (
        "花园位置不可用",
        "请确认鸿蒙星空已进入自己的花园并等待页面加载完成，系统会自动重新定位。",
    ),
    "PostBatchGardenUnavailable": (
        "批处理后花园不可用",
        "收获/播种后页面可能未回到花园，系统会自动重新进入花园；若持续出现请检查网络。",
    ),
    "DeviceNotReady": (
        "手机通道未就绪",
        "请检查手机端星空助手是否在线、隧道是否连通，隧道恢复后会自动续种。",
    ),
    # Gate 14B：HDC 调试通道短暂断开（hdc 命令失败 / need connect-key / Device not founded）
    "hdc 命令失败": (
        "HDC 调试通道短暂断开",
        "请确认手机端星空助手在线且无线调试未关闭；系统会自动重连隧道与 hdc 通道，持续失败请到服务状态页检查隧道。",
    ),
    "need connect-key": (
        "HDC 调试通道短暂断开",
        "HDC 需要重新鉴权（need connect-key）：请确认手机已信任当前调试密钥，等待系统自动重连或重新连接一次无线调试。",
    ),
    "Device not founded": (
        "HDC 调试通道短暂断开",
        "HDC 暂时找不到目标设备（Device not founded）：通常是手机熄屏/隧道瞬断导致，恢复在线后系统会自动重连并继续任务。",
    ),
    "FarmStopped": (
        "种植任务已停止",
        "若为手动停止可忽略；否则请查看运行日志确认停止原因。",
    ),
}


def reset() -> None:
    """测试用：清空冷却与隧道态记忆。"""
    with _lock:
        _last_sent.clear()
        _tunnel_state.clear()
        _offline_since.clear()
        _offline_started_wall.clear()
        _offline_alert_sent.clear()


def _enabled(user_id: int, kind: str) -> bool:
    pref_key = PREF_FOR_KIND.get(kind, "")
    if not pref_key:
        return False
    try:
        settings = user_settings.get(int(user_id))["settings"]
    except Exception:  # noqa: BLE001 - 设置读取失败按关闭处理
        return False
    return bool(settings.get(pref_key))


def _user_settings(user_id: int) -> dict[str, Any]:
    try:
        return dict(user_settings.get(int(user_id))["settings"])
    except Exception:  # noqa: BLE001
        return dict(user_settings.DEFAULTS)


def _cooldown_ok(user_id: int, kind: str, *, now: float | None = None) -> bool:
    stamp = time.monotonic() if now is None else now
    window = COOLDOWN_SECONDS.get(kind, 60)
    with _lock:
        last = _last_sent.get((int(user_id), kind), 0.0)
        if last > 0 and (stamp - last) < window:
            return False
        _last_sent[(int(user_id), kind)] = stamp
        return True


def _user_email(user_id: int) -> str:
    try:
        row = db.q1("SELECT email FROM users WHERE id = ?", (int(user_id),))
        return str((row or {}).get("email") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _user_device(user_id: int) -> dict[str, Any]:
    try:
        row = db.q1(
            "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0 ORDER BY id DESC LIMIT 1",
            (int(user_id),),
        )
        return dict(row or {})
    except Exception:  # noqa: BLE001
        return {}


def smtp_ready() -> bool:
    """SMTP 是否已配置（数据库系统设置或 .env 兜底）。"""
    try:
        return bool(mailer.ready())
    except Exception:  # noqa: BLE001
        return False


def _send_async(email: str, subject: str, body: str, html_body: str,
                inline_images: list[tuple[str, bytes, str]] | None = None) -> None:
    """后台线程发送：绝不阻塞调用方（种植主线程 / 请求线程）。"""
    def _run() -> None:
        try:
            if inline_images:
                try:
                    mailer.send(email, subject, body, html=html_body,
                                inline_images=inline_images)
                except TypeError as exc:
                    # 兼容旧测试/调用方 monkeypatch 的 4 参 send
                    if "inline_images" not in str(exc):
                        raise
                    mailer.send(email, subject, body, html=html_body)
            else:
                mailer.send(email, subject, body, html=html_body)
        except Exception:  # noqa: BLE001 - 通知失败绝不向上抛
            try:
                db.audit("notify.failed", actor_type="system", target=email,
                         detail=subject[:80])
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_run, name="sfa-notify", daemon=True).start()


# ---------------------------------------------------------------- 时间格式化


def _fmt_ts(value: Any, *, with_date: bool = False) -> str:
    try:
        stamp = int(float(value or 0))
    except (TypeError, ValueError):
        stamp = 0
    if stamp <= 0:
        return "未知"
    fmt = "%Y-%m-%d %H:%M:%S" if with_date else "%H:%M:%S"
    return time.strftime(fmt, time.localtime(stamp))


def _fmt_duration(seconds: Any) -> str:
    total = max(0, int(float(seconds or 0)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} 小时 {minutes} 分 {secs} 秒"
    if minutes > 0:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def _fmt_seconds_short(seconds: Any) -> str:
    """用于执行报告「本轮耗时」：>=60 秒显示 `N 分钟`（兼容旧断言），否则 `N 秒`。"""
    total = max(0, int(float(seconds or 0)))
    minutes = total // 60
    if minutes > 0:
        return f"{minutes} 分钟"
    return f"{total} 秒"


# ---------------------------------------------------------------- HTML 邮件模板


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def _console_url() -> str:
    cfg = config.get()
    return (cfg.public_url or "").rstrip("/") + "/app/status"


def _render_shell(title: str, badge: str, badge_bg: str, badge_fg: str,
                  content_html: str, cta_label: str = "打开控制台",
                  cta_url: str = "") -> str:
    """Gate 13A：统一卡片式邮件外壳（内联样式，兼容主流邮箱客户端）。"""
    cfg = config.get()
    disclaimer_url = (cfg.public_url or "").rstrip("/") + "/disclaimer"
    button_url = cta_url or _console_url()
    cta = ""
    if cta_label and button_url:
        cta = (
            '<table role="presentation" cellspacing="0" cellpadding="0" border="0" '
            'style="margin:22px 0 4px;"><tr>'
            f'<td style="border-radius:10px;background:#2563EB;">'
            f'<a href="{_esc(button_url)}" target="_blank" style="display:inline-block;'
            'padding:11px 22px;font-size:14px;font-weight:600;color:#FFFFFF;'
            f'text-decoration:none;border-radius:10px;">{_esc(cta_label)}</a>'
            '</td></tr></table>'
        )
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<title>{_esc(title)}</title></head>'
        '<body style="margin:0;padding:24px 12px;background:#f1f5f9;'
        "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;\">"
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">'
        '<tr><td align="center">'
        '<table role="presentation" width="560" cellspacing="0" cellpadding="0" border="0" '
        'style="max-width:560px;width:100%;background:#ffffff;border-radius:16px;'
        'border:1px solid #e2e8f0;overflow:hidden;">'
        # 顶部渐变横幅
        '<tr><td style="padding:22px 26px;background:linear-gradient(135deg,#1B3A6B 0%,#5B8DEF 100%);">'
        f'<div style="font-size:13px;letter-spacing:.05em;color:#EAF3FF;opacity:.9;">{_esc(cfg.app_name)} · 自动通知</div>'
        '<div style="margin-top:8px;">'
        f'<span style="font-size:21px;font-weight:700;color:#FFFFFF;">{_esc(title)}</span>'
        f'<span style="display:inline-block;margin-left:10px;padding:3px 10px;border-radius:999px;'
        f'background:{badge_bg};color:{badge_fg};font-size:12px;font-weight:600;'
        f'vertical-align:middle;">{_esc(badge)}</span>'
        '</div></td></tr>'
        # 正文
        f'<tr><td style="padding:22px 26px 8px;">{content_html}{cta}</td></tr>'
        # 页脚
        '<tr><td style="padding:16px 26px 20px;border-top:1px solid #e2e8f0;'
        'font-size:12px;line-height:1.7;color:#94a3b8;">'
        f'本邮件由你订阅的{_esc(cfg.app_name)}通知自动发送。'
        f'<a href="{_esc(disclaimer_url)}" style="color:#2563EB;text-decoration:none;">查看免责声明</a>'
        '</td></tr>'
        '</table></td></tr></table></body></html>'
    )


def _kv_rows(rows: list[tuple[str, str]]) -> str:
    cells = []
    for key, value in rows:
        cells.append(
            '<tr>'
            f'<td style="padding:7px 0;width:110px;color:#64748b;font-size:13px;'
            f'vertical-align:top;white-space:nowrap;">{_esc(key)}</td>'
            f'<td style="padding:7px 0;color:#0f172a;font-size:13.5px;font-weight:600;'
            f'word-break:break-all;">{_esc(value)}</td>'
            '</tr>'
        )
    return (
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" '
        f'style="border-collapse:collapse;">{"".join(cells)}</table>'
    )


def _metric_grid(items: list[tuple[str, str, str]]) -> str:
    """4 格视觉化数据卡：[(label, value, color), ...]；两行两列（每行 2 格）兼容窄屏。"""
    if not items:
        return ""
    cells = []
    for label, value, color in items:
        cells.append(
            '<td width="50%" style="padding:6px;">'
            '<div style="padding:14px 12px;border-radius:12px;background:#f8fafc;'
            'border:1px solid #e2e8f0;">'
            f'<div style="font-size:12px;color:#64748b;">{_esc(label)}</div>'
            f'<div style="margin-top:4px;font-size:22px;font-weight:700;color:{color};'
            f'font-variant-numeric:tabular-nums;">{_esc(value)}</div>'
            '</div></td>'
        )
    rows = []
    for i in range(0, len(cells), 2):
        pair = cells[i:i + 2]
        if len(pair) == 1:
            pair.append('<td width="50%" style="padding:6px;"></td>')
        rows.append("<tr>" + "".join(pair) + "</tr>")
    return (
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" '
        'style="border-collapse:collapse;margin:2px -6px 10px;width:calc(100% + 12px);">'
        f'{"".join(rows)}</table>'
    )


def _detail_box(title: str, lines: list[str]) -> str:
    if not lines:
        return ""
    body = "".join(
        f'<div style="padding:3px 0;color:#334155;font-size:12.5px;line-height:1.65;">{_esc(line)}</div>'
        for line in lines
    )
    return (
        '<div style="margin:12px 0 4px;padding:12px 14px;border-radius:10px;background:#f8fafc;'
        'border:1px solid #e2e8f0;">'
        f'<div style="font-size:12px;font-weight:600;color:#475569;margin-bottom:4px;">{_esc(title)}</div>'
        f'{body}</div>'
    )


def _plain(title: str, rows: list[tuple[str, str]], footer: str = "") -> str:
    cfg = config.get()
    lines = [f"{cfg.app_name} · {title}", ""]
    for k, v in rows:
        lines.append(f"{k}：{v}")
    if footer:
        lines.append("")
        lines.append(footer.strip())
    lines.append("")
    lines.append(f"免责声明：{(cfg.public_url or '').rstrip('/')}/disclaimer")
    return "\n".join(lines)


def _rows_to_html(rows: list[tuple[str, str]], footer: str = "") -> str:
    extra = ""
    if footer:
        extra = (
            '<div style="margin-top:14px;padding:11px 13px;border-radius:10px;'
            'background:#fffbeb;border-left:3px solid #f59e0b;color:#475569;'
            f'font-size:12.5px;line-height:1.7;">{_esc(footer)}</div>'
        )
    return _kv_rows(rows) + extra


# ---------------------------------------------------------------- 频率 / 汇总队列


def _frequency(user_id: int) -> str:
    freq = str(_user_settings(user_id).get("notify_frequency") or "instant").strip().lower()
    return freq if freq in user_settings.NOTIFY_FREQUENCIES else "instant"


def _enqueue(user_id: int, kind: str, title: str, rows: list[tuple[str, str]],
             footer: str = "") -> bool:
    """汇总模式下把事件暂存 notify_queue（同一事件不重复发送）。"""
    try:
        db.ex(
            "INSERT INTO notify_queue(user_id, kind, payload_json, created_at) VALUES (?,?,?,?)",
            (int(user_id), kind,
             json.dumps({"title": title, "rows": rows, "footer": footer},
                        ensure_ascii=False), db.now()),
        )
        db.ex(
            "DELETE FROM notify_queue WHERE user_id = ? AND id NOT IN"
            " (SELECT id FROM notify_queue WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
            (int(user_id), int(user_id), QUEUE_MAX_ROWS),
        )
    except Exception:  # noqa: BLE001 - 入队失败按未发送处理
        return False
    return True


def _queued_events(user_id: int) -> list[dict[str, Any]]:
    rows = db.q("SELECT id, kind, payload_json, created_at FROM notify_queue"
                " WHERE user_id = ? ORDER BY id ASC", (int(user_id),))
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        out.append({
            "id": int(row["id"]),
            "kind": str(row["kind"]),
            "title": str(payload.get("title") or row["kind"]),
            "rows": payload.get("rows") or [],
            "footer": str(payload.get("footer") or ""),
            "created_at": int(row["created_at"] or 0),
        })
    return out


def _summary_due(user_id: int, settings: dict[str, Any], *, now: float | None = None) -> bool:
    """判断汇总是否到点：每小时按整点（距上次汇总 ≥ 1 小时）；每日按配置时间（当天未发）。"""
    stamp = time.time() if now is None else float(now)
    freq = str(settings.get("notify_frequency") or "instant").strip().lower()
    if freq == "hourly":
        # 整点汇总：队列里最早一条事件所在小时与当前小时不同（跨过整点）即到点
        try:
            row = db.q1("SELECT MIN(created_at) AS first_at FROM notify_queue WHERE user_id = ?",
                        (int(user_id),))
            first_at = float((row or {}).get("first_at") or 0)
        except Exception:  # noqa: BLE001
            return False
        if first_at <= 0:
            return False
        return int(stamp // 3600) > int(first_at // 3600)
    if freq == "daily":
        want = str(settings.get("notify_daily_time") or "21:00")
        try:
            hour, minute = (int(part) for part in want.split(":", 1))
        except (TypeError, ValueError):
            hour, minute = 21, 0
        local = time.localtime(stamp)
        day_key = time.strftime("%Y-%m-%d", local)
        last_day = db.setting(f"notify_summary_daily_{int(user_id)}", "")
        if last_day == day_key:
            return False
        return (local.tm_hour, local.tm_min) >= (hour, minute)
    return False


def _mark_summary_sent(user_id: int, settings: dict[str, Any], *, now: float | None = None) -> None:
    stamp = time.time() if now is None else float(now)
    freq = str(settings.get("notify_frequency") or "instant").strip().lower()
    if freq == "hourly":
        db.set_setting(f"notify_summary_hourly_{int(user_id)}", str(stamp))
    elif freq == "daily":
        db.set_setting(f"notify_summary_daily_{int(user_id)}",
                       time.strftime("%Y-%m-%d", time.localtime(stamp)))


def build_summary(events: list[dict[str, Any]]) -> tuple[str, str, list[tuple[str, str]], str]:
    """把汇总队列渲染成一封结构化汇总邮件：(title, badge, rows, detail_text)。"""
    harvested = planted = orders = 0
    offline_count = error_count = online_count = report_count = 0
    details: list[str] = []
    for ev in events:
        kind = ev["kind"]
        rows = {str(k): str(v) for k, v in (ev.get("rows") or [])}
        if kind == "task_report":
            report_count += 1
            try:
                harvested += int(str(rows.get("收获数量", "0")).split()[0])
                planted += int(str(rows.get("播种数量", "0")).split()[0])
                orders += int(str(rows.get("订单提交", "0")).split()[0])
            except (ValueError, IndexError):
                pass
        elif kind == "tunnel_offline":
            offline_count += 1
        elif kind == "tunnel_online":
            online_count += 1
        elif kind == "task_error":
            error_count += 1
        stamp = _fmt_ts(ev.get("created_at"), with_date=True)
        brief = " · ".join(f"{k} {v}" for k, v in list(rows.items())[:2])
        details.append(f"[{stamp}] {ev.get('title', kind)}：{brief}")
    title = "通知汇总"
    rows = [
        ("汇总事件数", f"{len(events)} 条"),
        ("种植报告", f"{report_count} 轮"),
        ("总收获", str(harvested)),
        ("总播种", str(planted)),
        ("总订单提交", str(orders)),
        ("隧道离线", f"{offline_count} 次"),
        ("恢复上线", f"{online_count} 次"),
        ("任务异常", f"{error_count} 次"),
    ]
    return title, "汇总", rows, "\n".join(details)


def flush_due(user_id: int, *, now: float | None = None, force: bool = False) -> bool:
    """若到点（或 force）则把队列合并发送一封汇总邮件；返回是否发送。"""
    uid = int(user_id)
    settings = _user_settings(uid)
    if not force and not _summary_due(uid, settings, now=now):
        return False
    events = _queued_events(uid)
    if not events:
        return False
    email = _user_email(uid)
    if not email or not smtp_ready():
        return False
    title, badge, rows, details = build_summary(events)
    footer = details
    body = _plain(title, rows, footer)
    html_body = _render_shell(
        title, badge, "#e0edff", "#1d4ed8",
        _metric_grid([
            ("总收获", str(rows[2][1]), "#16a34a"),
            ("总播种", str(rows[3][1]), "#2563eb"),
            ("总订单提交", str(rows[4][1]), "#7c3aed"),
            ("异常 / 离线", f"{rows[7][1]} / {rows[5][1]}", "#dc2626"),
        ])
        + _kv_rows(rows)
        + _detail_box("事件明细", details.splitlines()),
        cta_label="打开控制台",
    )
    cfg = config.get()
    subject = f"{cfg.app_name} · {title}"
    _send_async(email, subject, body, html_body)
    try:
        db.ex("DELETE FROM notify_queue WHERE user_id = ? AND id <= ?",
              (uid, events[-1]["id"]))
        _mark_summary_sent(uid, settings, now=now)
        db.audit("notify.sent", actor_type="system", actor_id=uid,
                 target=email, detail=f"summary events={len(events)}")
    except Exception:  # noqa: BLE001
        pass
    return True


def flush_all_due(*, now: float | None = None) -> int:
    """遍历有队列事件的用户并按频率规则发送汇总。返回发送数量。"""
    sent = 0
    try:
        rows = db.q("SELECT DISTINCT user_id FROM notify_queue")
    except Exception:  # noqa: BLE001
        return 0
    for row in rows:
        try:
            if flush_due(int(row["user_id"]), now=now):
                sent += 1
        except Exception:  # noqa: BLE001
            pass
    return sent


def _summary_loop() -> None:
    while True:
        time.sleep(60.0)
        try:
            flush_all_due()
        except Exception:  # noqa: BLE001 - 后台线程绝不崩
            pass


def maybe_start_scheduler_from_env() -> bool:
    """生产环境启动汇总调度线程；pytest 环境默认不启。"""
    global _scheduler_thread, _scheduler_started
    if os.environ.get("SFA_NOTIFY_SCHEDULER", "1") == "0":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    if _scheduler_started:
        return True
    _scheduler_started = True
    _scheduler_thread = threading.Thread(target=_summary_loop, name="sfa-notify-sched",
                                         daemon=True)
    _scheduler_thread.start()
    return True


def _deliver(user_id: int, kind: str, title: str, rows: list[tuple[str, str]],
             footer: str = "", *, badge: str = "", badge_bg: str = "#e0edff",
             badge_fg: str = "#1d4ed8", content_html: str = "",
             inline_images: list[tuple[str, bytes, str]] | None = None,
             cta_label: str = "打开控制台") -> bool:
    """统一投递入口：开关 → 冷却 → SMTP →（即时发送 / 汇总入队）。返回是否已派发。"""
    if not _enabled(user_id, kind):
        return False
    email = _user_email(user_id)
    if not email:
        return False
    if not smtp_ready():
        return False
    if not _cooldown_ok(user_id, kind):
        return False
    uid = int(user_id)
    settings = _user_settings(uid)
    freq = str(settings.get("notify_frequency") or "instant").strip().lower()
    if freq in {"hourly", "daily"}:
        # 汇总模式：事件入队，到点合并发送
        if not _enqueue(uid, kind, title, rows, footer):
            return False
        try:
            flush_due(uid)
        except Exception:  # noqa: BLE001
            pass
        return True
    cfg = config.get()
    subject = f"{cfg.app_name} · {title}"
    body = _plain(title, rows, footer)
    if not content_html:
        content_html = _rows_to_html(rows, footer)
    html_body = _render_shell(title, badge or kind, badge_bg, badge_fg,
                              content_html, cta_label=cta_label)
    _send_async(email, subject, body, html_body, inline_images=inline_images)
    try:
        db.audit("notify.sent", actor_type="system", actor_id=uid,
                 target=email, detail=f"{kind}")
    except Exception:  # noqa: BLE001
        pass
    return True


# ---------------------------------------------------------------- 四类通知


def record_round_stats(user_id: int, harvested: int, planted: int, *,
                       now: float | None = None) -> dict[str, int]:
    """Gate 13A：累计「今日收获 / 今日播种」（供执行报告展示），跨日自动归零。"""
    stamp = time.time() if now is None else float(now)
    day_key = time.strftime("%Y-%m-%d", time.localtime(stamp))
    key = f"farm_daily_stats_{int(user_id)}"
    try:
        raw = db.setting(key, "")
        state = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        state = {}
    if not isinstance(state, dict) or state.get("day") != day_key:
        state = {"day": day_key, "harvested": 0, "planted": 0}
    state["harvested"] = int(state.get("harvested") or 0) + max(0, int(harvested or 0))
    state["planted"] = int(state.get("planted") or 0) + max(0, int(planted or 0))
    try:
        db.set_setting(key, json.dumps(state, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass
    return {"harvested": int(state["harvested"]), "planted": int(state["planted"])}


def today_totals(user_id: int, *, now: float | None = None) -> dict[str, int]:
    stamp = time.time() if now is None else float(now)
    day_key = time.strftime("%Y-%m-%d", time.localtime(stamp))
    try:
        raw = db.setting(f"farm_daily_stats_{int(user_id)}", "")
        state = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        state = {}
    if not isinstance(state, dict) or state.get("day") != day_key:
        return {"harvested": 0, "planted": 0}
    return {"harvested": int(state.get("harvested") or 0),
            "planted": int(state.get("planted") or 0)}


def notify_task_report(user_id: int, *, crop: str = "", harvested: int = 0,
                       planted: int = 0, orders_submitted: int = 0,
                       duration_seconds: int = 0, next_wake_at: int = 0,
                       started_at: int = 0, ended_at: int = 0,
                       today_harvested: int | None = None,
                       today_planted: int | None = None,
                       order_ready: int = 0, order_refreshing: int = 0,
                       next_order_at: int = 0) -> bool:
    """每轮种植/订单任务完成后的 HTML 执行报告。

    Gate 13A：纯巡检空报告（收获 == 0 且 播种 == 0 且 订单提交 == 0）直接跳过不发送。
    """
    harvested_i = max(0, int(harvested or 0))
    planted_i = max(0, int(planted or 0))
    orders_i = max(0, int(orders_submitted or 0))
    if harvested_i == 0 and planted_i == 0 and orders_i == 0:
        return False
    wake_text = "暂无"
    if next_wake_at and next_wake_at > 0:
        wake_text = time.strftime("%m-%d %H:%M:%S", time.localtime(int(next_wake_at)))
    start_text = _fmt_ts(started_at, with_date=True) if started_at else "本轮开始"
    end_text = _fmt_ts(ended_at, with_date=True) if ended_at else "本轮结束"
    duration_text = _fmt_seconds_short(duration_seconds)
    today = today_totals(user_id)
    t_harvest = today["harvested"] if today_harvested is None else max(0, int(today_harvested))
    t_plant = today["planted"] if today_planted is None else max(0, int(today_planted))
    next_order_text = "暂无"
    if next_order_at and next_order_at > 0:
        next_order_text = _fmt_ts(next_order_at)
    rows = [
        ("作物", crop or "未指定"),
        ("执行时间窗", f"{start_text} → {end_text}"),
        ("收获数量", str(harvested_i)),
        ("播种数量", str(planted_i)),
        ("订单提交", str(orders_i)),
        ("本轮耗时", duration_text),
        ("今日累计收获", str(t_harvest)),
        ("今日累计播种", str(t_plant)),
        ("订单清点明细", f"可提交 {int(order_ready or 0)} / 刷新中 {int(order_refreshing or 0)}"),
        ("下次订单时间", next_order_text),
        ("下次唤醒", wake_text),
    ]
    content = (
        _metric_grid([
            ("收获数", str(harvested_i), "#16a34a"),
            ("播种数", str(planted_i), "#2563eb"),
            ("订单提交数", str(orders_i), "#7c3aed"),
            ("本轮耗时", duration_text, "#d97706"),
        ])
        + _kv_rows([
            ("作物", crop or "未指定"),
            ("执行时间窗", f"{start_text} → {end_text}"),
            ("今日累计收获", str(t_harvest)),
            ("今日累计播种", str(t_plant)),
        ])
        + _detail_box("订单清点明细", [
            f"可提交：{int(order_ready or 0)} 条",
            f"刷新中：{int(order_refreshing or 0)} 条",
            f"下次订单时间：{next_order_text}",
        ])
        + _detail_box("下次唤醒", [f"系统将在 {wake_text} 自动唤醒检查"])
    )
    return _deliver(user_id, "task_report", "本轮种植执行报告", rows,
                    badge="种植报告", badge_bg="#dcfce7", badge_fg="#15803d",
                    content_html=content)


def notify_tunnel_offline(user_id: int, *, offline_seconds: int = 0,
                          offline_at: float | None = None) -> bool:
    """隧道意外离线达到阈值后的告警（精确时间点 + 已离线时长 + 自动续种状态）。"""
    uid = int(user_id)
    device = _user_device(uid)
    device_name = str(device.get("name") or "我的手机")
    channel_key = channels.channel_of(uid)
    channel_label = channels.channel_label_for_device(channel_key, device)
    if channel_key == "frp":
        channel_label = "FRP 助手"
    elif channel_key == "app":
        channel_label = "星空助手"
    elif not channel_key:
        channel_label = "星空助手（默认）"
    start_wall = offline_at or _offline_started_wall.get(uid) or (time.time() - max(0, int(offline_seconds or 0)))
    offline_text = _fmt_ts(start_wall, with_date=True)
    elapsed_text = _fmt_duration(offline_seconds)
    try:
        from . import desired_state

        desired = bool(desired_state.get(uid).get("desired_running"))
    except Exception:  # noqa: BLE001
        desired = False
    resume_text = "已开启自动续种：等待隧道恢复后自动继续种植" if desired else "未开启自动续种：隧道恢复后需手动启动任务"
    rows = [
        ("设备名", device_name),
        ("通道类型", channel_label),
        ("离线时间点", offline_text),
        ("已离线时长", elapsed_text),
        ("自动续种状态", resume_text),
        ("说明", "请检查手机端星空助手是否被系统清理或网络是否异常"),
    ]
    content = (
        _kv_rows([
            ("设备名", device_name),
            ("通道类型", channel_label),
            ("离线时间点", offline_text),
            ("已离线时长", elapsed_text),
            ("自动续种状态", resume_text),
        ])
        + _detail_box("排查建议", ["请检查手机端是否在线、隧道进程是否存活、网络是否正常。"])
    )
    return _deliver(uid, "tunnel_offline", "手机隧道离线告警", rows,
                    badge="离线", badge_bg="#fee2e2", badge_fg="#b91c1c",
                    content_html=content)


def notify_tunnel_online(user_id: int, *, offline_seconds: int = 0,
                         offline_at: float | None = None,
                         online_at: float | None = None) -> bool:
    """隧道离线后恢复上线通知（与离线告警成对：仅实际发送过离线告警才发）。"""
    uid = int(user_id)
    device = _user_device(uid)
    device_name = str(device.get("name") or "我的手机")
    channel_key = channels.channel_of(uid)
    channel_label = channels.channel_label_for_device(channel_key, device)
    if channel_key == "frp":
        channel_label = "FRP 助手"
    elif channel_key == "app":
        channel_label = "星空助手"
    elif not channel_key:
        channel_label = "星空助手（默认）"
    now_wall = online_at or time.time()
    start_wall = offline_at or _offline_started_wall.get(uid) or (now_wall - max(0, int(offline_seconds or 0)))
    offline_text = _fmt_ts(start_wall, with_date=True)
    online_text = _fmt_ts(now_wall, with_date=True)
    elapsed_text = _fmt_duration(offline_seconds)
    try:
        from . import desired_state

        desired = bool(desired_state.get(uid).get("desired_running"))
    except Exception:  # noqa: BLE001
        desired = False
    resume_text = ("自动续种已恢复：系统会自动恢复种植任务" if desired
                   else "当前未开启自动续种；如需继续种植请手动启动任务")
    rows = [
        ("设备名", device_name),
        ("通道类型", channel_label),
        ("离线时间点", offline_text),
        ("恢复时间点", online_text),
        ("本次离线总时长", elapsed_text),
        ("自动续种恢复状态", resume_text),
    ]
    content = (
        _kv_rows([
            ("设备名", device_name),
            ("通道类型", channel_label),
            ("离线时间点", offline_text),
            ("恢复时间点", online_text),
            ("本次离线总时长", elapsed_text),
            ("自动续种恢复状态", resume_text),
        ])
        + _detail_box("说明", [resume_text])
    )
    return _deliver(uid, "tunnel_online", "手机隧道已恢复上线", rows,
                    badge="已恢复", badge_bg="#dcfce7", badge_fg="#15803d",
                    content_html=content)


def describe_error(error: str) -> tuple[str, str]:
    """Gate 13A：把异常文本映射成（中文名称, 排查建议）。"""
    text = str(error or "")
    for name, (label, hint) in ERROR_HINTS.items():
        if name in text:
            return label, hint
    return "未分类任务异常", "请查看控制台运行日志中的最近记录；若反复出现请联系管理员排查。"


def prepare_inline_image(source: Any = None, *, max_width: int = 480,
                         max_bytes: int = 400_000) -> tuple[bytes, str] | None:
    """Gate 13A：把异常帧（PIL Image / bytes / 路径）缩放成宽 ≤ 480px JPEG。

    任何失败返回 None（绝不因缺图导致邮件发送失败）。
    """
    try:
        from PIL import Image

        image = None
        if source is None:
            return None
        if isinstance(source, str | os.PathLike):
            if not os.path.isfile(str(source)):
                return None
            image = Image.open(str(source))
        elif isinstance(source, bytes | bytearray):
            if not source:
                return None
            image = Image.open(io.BytesIO(bytes(source)))
        elif hasattr(source, "convert"):
            image = source
        if image is None:
            return None
        if image.mode != "RGB":
            image = image.convert("RGB")
        width, height = image.size
        if width > max_width and width > 0:
            ratio = max_width / float(width)
            image = image.resize((max_width, max(1, int(height * ratio))))
        buffer = io.BytesIO()
        quality = 78
        image.save(buffer, "JPEG", quality=quality, optimize=True)
        data = buffer.getvalue()
        while len(data) > max_bytes and quality > 40:
            quality -= 10
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=quality, optimize=True)
            data = buffer.getvalue()
        return data, "jpeg"
    except Exception:  # noqa: BLE001
        return None


def notify_task_error(user_id: int, *, error: str = "", backoff_seconds: int = 0,
                      consecutive_failures: int = 0, image: Any = None,
                      image_bytes: bytes | None = None) -> bool:
    """任务异常或自愈连续失败进入退避时的告警（中文名称 + 排查建议 + 可选内联截图）。"""
    label, hint = describe_error(error)
    occurred_at = _fmt_ts(time.time(), with_date=True)
    backoff_text = f"{max(0, int(backoff_seconds or 0))} 秒" if backoff_seconds else "无"
    rows = [
        ("发生时间", occurred_at),
        ("异常类型", label),
        ("排查建议", hint),
        ("异常信息", (error or "未知异常")[:200]),
        ("连续失败次数", str(int(consecutive_failures or 0))),
        ("退避等待", backoff_text),
    ]
    inline: list[tuple[str, bytes, str]] = []
    prepared = prepare_inline_image(image_bytes if image_bytes is not None else image)
    if prepared is not None:
        data, subtype = prepared
        inline.append(("sfa_error_frame", data, subtype))
    content = (
        '<div style="margin:0 0 12px;padding:13px 14px;border-radius:10px;background:#fef2f2;'
        'border:1px solid #fecaca;">'
        f'<div style="font-size:15px;font-weight:700;color:#b91c1c;">{_esc(label)}</div>'
        f'<div style="margin-top:6px;font-size:13px;line-height:1.7;color:#7f1d1d;">'
        f'排查建议：{_esc(hint)}</div></div>'
        + _kv_rows([
            ("发生时间", occurred_at),
            ("异常类型", label),
            ("原始错误", (error or "未知异常")[:300]),
            ("连续失败次数", str(int(consecutive_failures or 0))),
            ("退避等待", backoff_text),
        ])
    )
    if inline:
        content += (
            '<div style="margin-top:14px;">'
            '<div style="font-size:12px;color:#64748b;margin-bottom:6px;">触发异常时最近一帧截图：</div>'
            '<img src="cid:sfa_error_frame" width="480" alt="异常截图" '
            'style="display:block;max-width:100%;border-radius:10px;border:1px solid #e2e8f0;">'
            '</div>'
        )
    return _deliver(user_id, "task_error", "种植任务异常告警", rows,
                    badge="异常", badge_bg="#fee2e2", badge_fg="#b91c1c",
                    content_html=content, inline_images=inline or None)


# ---------------------------------------------------------------- 隧道在线边沿追踪


def _offline_threshold(user_id: int) -> int:
    settings = _user_settings(user_id)
    try:
        value = int(settings.get("notify_offline_seconds", TUNNEL_OFFLINE_THRESHOLD_SECONDS))
    except (TypeError, ValueError):
        value = TUNNEL_OFFLINE_THRESHOLD_SECONDS
    return value if value in user_settings.OFFLINE_THRESHOLD_CHOICES else TUNNEL_OFFLINE_THRESHOLD_SECONDS


def _persist_offline_alert(user_id: int, sent: bool) -> None:
    try:
        db.set_setting(f"notify_offline_alert_{int(user_id)}", "1" if sent else "0")
    except Exception:  # noqa: BLE001
        pass


def _load_offline_alert(user_id: int) -> bool:
    try:
        return db.setting(f"notify_offline_alert_{int(user_id)}", "") == "1"
    except Exception:  # noqa: BLE001
        return False


def observe_tunnel_state(user_id: int, online: bool, *, now: float | None = None) -> None:
    """记录隧道在线态并触发离线/恢复通知（由轮询/心跳路径调用，幂等且带冷却）。

    Gate 13A：
      - 离线阈值取用户设置 `notify_offline_seconds`（0/60/120/300，默认 120）；
      - 仅当离线告警**实际发送成功**后，恢复上线才发送成对恢复邮件；
        短暂抖动（未达阈值或未开启离线开关）恢复时不发上线邮件。
    """
    stamp = time.monotonic() if now is None else now
    uid = int(user_id)
    with _lock:
        previous = _tunnel_state.get(uid)
        _tunnel_state[uid] = bool(online)
        if not online:
            if previous is None or previous:
                _offline_since[uid] = stamp
                _offline_started_wall[uid] = time.time()
                if previous is None:
                    # 首次观测即离线：从持久化状态恢复是否已发过离线告警
                    _offline_alert_sent.setdefault(uid, _load_offline_alert(uid))
            since = _offline_since.get(uid, stamp)
            alert_sent = bool(_offline_alert_sent.get(uid, False))
        else:
            since = _offline_since.pop(uid, stamp)
            alert_sent = bool(_offline_alert_sent.get(uid, False))
            if previous is not True:
                # 离线 → 在线边沿：清掉持久化标记，供下一轮离线重新判定
                _offline_alert_sent.pop(uid, None)
                _persist_offline_alert(uid, False)
    if not online:
        elapsed = stamp - since
        threshold = _offline_threshold(uid)
        if elapsed >= threshold and not alert_sent:
            # 精确离线起点已记录在 _offline_started_wall，告警函数内部读取
            sent = bool(notify_tunnel_offline(uid, offline_seconds=int(elapsed)))
            if sent:
                with _lock:
                    _offline_alert_sent[uid] = True
                _persist_offline_alert(uid, True)
        return
    if previous is False and alert_sent:
        # 只有实际发过离线告警，恢复时才发成对上线邮件
        try:
            notify_tunnel_online(uid, offline_seconds=int(max(0.0, stamp - since)))
        finally:
            with _lock:
                _offline_started_wall.pop(uid, None)


# ---------------------------------------------------------------- Gate 13C：系统维护通知


def _fmt_resume_text(resume_at: Any) -> str:
    """预计恢复时间展示文本：`2026-12-22 02:00`；未设定返回「以维护完成时间为准」。"""
    raw = "" if resume_at is None else str(resume_at).strip()
    if not raw:
        return "以维护完成时间为准（恢复后将自动放行）"
    return raw.replace("T", " ")


def _maintenance_shell(title: str, badge: str, badge_bg: str, badge_fg: str,
                       content_html: str, cta_label: str = "前往控制台") -> str:
    """Gate 13C：维护通知卡片外壳（与现有邮件同一套卡片风格，Apple 蓝 #0071E3 主按钮）。"""
    cfg = config.get()
    disclaimer_url = (cfg.public_url or "").rstrip("/") + "/disclaimer"
    button_url = _console_url()
    cta = (
        '<table role="presentation" cellspacing="0" cellpadding="0" border="0" '
        'style="margin:22px 0 4px;"><tr>'
        '<td style="border-radius:980px;background:#0071E3;">'
        f'<a href="{_esc(button_url)}" target="_blank" style="display:inline-block;'
        'padding:11px 24px;font-size:14px;font-weight:500;color:#FFFFFF;'
        f'text-decoration:none;border-radius:980px;">{_esc(cta_label)}</a>'
        '</td></tr></table>'
    )
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<title>{_esc(title)}</title></head>'
        '<body style="margin:0;padding:24px 12px;background:#F5F5F7;'
        "font-family:'SF Pro SC','PingFang SC','Segoe UI','Microsoft YaHei',"
        '-apple-system,BlinkMacSystemFont,sans-serif;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">'
        '<tr><td align="center">'
        '<table role="presentation" width="560" cellspacing="0" cellpadding="0" border="0" '
        'style="max-width:560px;width:100%;background:#FFFFFF;border-radius:18px;'
        'border:1px solid rgba(0,0,0,0.06);overflow:hidden;">'
        '<tr><td style="padding:22px 26px;background:#FFFFFF;border-bottom:1px solid #E8E8ED;">'
        f'<div style="font-size:13px;letter-spacing:.02em;color:#6E6E73;">{_esc(cfg.app_name)} · 系统通知</div>'
        '<div style="margin-top:8px;">'
        f'<span style="font-size:21px;font-weight:600;letter-spacing:-0.02em;color:#1D1D1F;">{_esc(title)}</span>'
        f'<span style="display:inline-block;margin-left:10px;padding:3px 10px;border-radius:980px;'
        f'background:{badge_bg};color:{badge_fg};font-size:12px;font-weight:600;'
        f'vertical-align:middle;">{_esc(badge)}</span>'
        '</div></td></tr>'
        f'<tr><td style="padding:22px 26px 8px;">{content_html}{cta}</td></tr>'
        '<tr><td style="padding:16px 26px 20px;border-top:1px solid #E8E8ED;'
        'font-size:12px;line-height:1.7;color:#6E6E73;">'
        f'本邮件由你订阅的{_esc(cfg.app_name)}「系统维护通知」自动发送，可在「设置 → 邮件通知」中关闭。'
        f'<a href="{_esc(disclaimer_url)}" style="color:#0066CC;text-decoration:none;">查看免责声明</a>'
        '</td></tr>'
        '</table></td></tr></table></body></html>'
    )


def build_maintenance_email(kind: str, *, resume_at: str = "", message: str = "",
                            now: float | None = None) -> tuple[str, str, str]:
    """渲染维护通知邮件：返回 (subject, text_body, html_body)。

    kind = "start"（维护开始通知）/ "resume"（服务已恢复）。
    """
    cfg = config.get()
    stamp = time.time() if now is None else float(now)
    when_text = _fmt_ts(stamp, with_date=True)
    if str(kind) == "resume":
        title = "服务已恢复"
        subject = f"{cfg.app_name} · 服务已恢复"
        rows = [
            ("恢复时间", when_text),
            ("当前状态", "维护已完成，服务已恢复正常访问"),
        ]
        content = _kv_rows(rows) + (
            '<div style="margin-top:14px;padding:12px 14px;border-radius:10px;background:#EAF7EE;'
            'border-left:3px solid #248A3D;color:#248A3D;font-size:13px;line-height:1.7;">'
            '隧道接入与种植任务已自动恢复，无需手动操作；如之前已开启自动种植，系统会按期望状态为你继续运行。'
            '</div>'
        )
        html_body = _maintenance_shell(title, "已恢复", "#EAF7EE", "#248A3D", content,
                                       cta_label="前往控制台")
        text_body = _plain(title, rows, "维护已完成，服务已恢复正常访问。")
        return subject, text_body, html_body

    title = "系统维护通知"
    subject = f"{cfg.app_name} · 系统维护通知"
    message_text = str(message or "").strip() or "系统正在进行例行升级与维护，预计完成后自动恢复服务。"
    resume_text = _fmt_resume_text(resume_at)
    content = (
        '<div style="padding:14px 16px;border-radius:12px;background:#FFF4E5;'
        'border-left:3px solid #B25000;color:#424245;font-size:14px;line-height:1.75;'
        f'margin-bottom:14px;">{_esc(message_text)}</div>'
        + _kv_rows([
            ("开始时间", when_text),
            ("预计恢复", resume_text),
        ])
        + (
            '<div style="margin-top:14px;padding:12px 14px;border-radius:10px;background:#F5F5F7;'
            'border:1px solid #E8E8ED;color:#424245;font-size:13px;line-height:1.7;">'
            '温馨提示：维护结束后服务将自动恢复，无需手动重新开启任务；期间控制台暂时无法访问，给你带来不便敬请谅解。'
            '</div>'
        )
    )
    html_body = _maintenance_shell(title, "维护中", "#FFF4E5", "#B25000", content,
                                   cta_label="查看服务状态")
    rows = [("维护说明", message_text), ("开始时间", when_text), ("预计恢复", resume_text)]
    text_body = _plain(title, rows, "维护结束后将自动恢复，无需手动重新开启任务。")
    return subject, text_body, html_body


def maintenance_recipients() -> list[tuple[int, str]]:
    """维护通知收件人：订阅 notify_maintenance 且未封禁、状态正常的用户。"""
    try:
        rows = db.q("SELECT * FROM users ORDER BY id")
    except Exception:  # noqa: BLE001
        return []
    from . import moderation

    out: list[tuple[int, str]] = []
    for row in rows:
        try:
            if str(row.get("status") or "active") != "active":
                continue
            if moderation.is_banned(row):
                continue
            settings = user_settings.get(int(row["id"]))["settings"]
            if not bool(settings.get("notify_maintenance", True)):
                continue
            email = str(row.get("email") or "").strip()
            if not email:
                continue
            out.append((int(row["id"]), email))
        except Exception:  # noqa: BLE001 - 单个用户解析失败跳过
            continue
    return out


def send_maintenance_broadcast(kind: str, *, resume_at: str = "", message: str = "",
                               now: float | None = None, sleep_seconds: float = 0.0,
                               batch_size: int = 20) -> dict[str, Any]:
    """同步分批群发维护通知（由 queue_maintenance_broadcast 在后台线程调用）。

    单个收件人失败只记录审计日志，不影响其余收件人与维护状态切换。
    """
    subject, text_body, html_body = build_maintenance_email(
        kind, resume_at=resume_at, message=message, now=now)
    recipients = maintenance_recipients()
    sent = failed = 0
    for index, (uid, email) in enumerate(recipients):
        try:
            mailer.send(email, subject, text_body, html=html_body)
            sent += 1
            try:
                db.audit("notify.sent", actor_type="system", actor_id=uid,
                         target=email, detail=f"maintenance_{kind}")
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001 - 发送失败不影响后续收件人
            failed += 1
            try:
                db.audit("notify.failed", actor_type="system", target=email,
                         detail=f"maintenance_{kind}:{type(exc).__name__}")
            except Exception:  # noqa: BLE001
                pass
        if (sleep_seconds > 0 and batch_size > 0 and (index + 1) % batch_size == 0
                and (index + 1) < len(recipients)):
            time.sleep(sleep_seconds)
    return {"kind": kind, "total": len(recipients), "sent": sent, "failed": failed}


# 分批节流：每批 20 封之间停顿（秒），可通过环境变量覆盖以便测试 / 大批量调优
MAINTENANCE_BROADCAST_BATCH = 20


def maintenance_broadcast_delay() -> float:
    try:
        return max(0.0, float(os.environ.get("SFA_MAINTENANCE_MAIL_DELAY", "0.2")))
    except (TypeError, ValueError):
        return 0.2


def queue_maintenance_broadcast(kind: str, *, resume_at: str = "", message: str = "",
                                now: float | None = None) -> None:
    """异步分批群发入口：后台 daemon 线程执行，绝不阻塞管理员请求。"""
    def _run() -> None:
        try:
            send_maintenance_broadcast(
                kind, resume_at=resume_at, message=message, now=now,
                sleep_seconds=maintenance_broadcast_delay(),
                batch_size=MAINTENANCE_BROADCAST_BATCH)
        except Exception:  # noqa: BLE001 - 通知线程静默失败
            pass

    threading.Thread(target=_run, name="sfa-maintenance-mail", daemon=True).start()


def smtp_status_for_settings() -> dict[str, Any]:
    """给用户设置接口返回的 SMTP 就绪状态（前端据此提示「管理员未配置 SMTP」）。"""
    return {"smtp_ready": smtp_ready()}


def notification_defaults() -> dict[str, bool]:
    """全部邮件通知开关的默认值（Gate 13C 起仅系统维护通知默认开启，其余关闭）。"""
    return {key: bool(user_settings.DEFAULTS.get(key, False)) for key in PREF_FOR_KIND.values()}


def smtp_settings_snapshot() -> dict[str, Any]:
    """当前生效 SMTP 配置摘要（不含明文密钥，供前端提示）。"""
    try:
        smtp = system_settings.smtp_settings()
    except Exception:  # noqa: BLE001
        smtp = {}
    return {
        "ready": smtp_ready(),
        "host": str(smtp.get("host") or ""),
        "from": str(smtp.get("from_addr") or ""),
        "source": str(smtp.get("source") or ""),
    }
