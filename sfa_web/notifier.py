"""Gate 12B：邮件通知订阅（仅邮件渠道，异步发送 + 冷却防刷屏）。

四类通知（均默认关闭，用户可在「设置 → 用户设置 → 邮件通知」按需开启）：
  1. notify_task_report     每轮种植/订单任务完成后发送精炼 HTML 执行报告；
  2. notify_tunnel_offline  隧道意外离线持续 ≥ 2 分钟后发送下线告警（防 5G 瞬断误报）；
  3. notify_tunnel_online   隧道离线后恢复上线时发送恢复通知；
  4. notify_task_error      任务异常或自愈连续失败进入退避时发送告警邮件。

设计约束：
  - 统一复用系统已配置的 SMTP 邮件服务（system_settings.smtp_settings / mailer.send）；
  - 所有发送都在后台 daemon 线程执行，绝不阻塞种植主线程或请求线程；
  - 每类通知带冷却时间（按 user_id + kind 记录最近发送时间），防止刷屏；
  - SMTP 未配置或用户未开启对应开关时静默跳过，不产生任何异常。
"""
from __future__ import annotations

import html
import threading
import time
from typing import Any

from . import config, db, mailer, system_settings, user_settings

# 冷却秒数：同一用户同一类通知在该窗口内最多发一封
COOLDOWN_SECONDS: dict[str, int] = {
    "task_report": 30,
    "tunnel_offline": 600,
    "tunnel_online": 60,
    "task_error": 300,
}
# 隧道离线告警阈值：持续离线达到该秒数才发告警（防 5G 瞬断误报）
TUNNEL_OFFLINE_THRESHOLD_SECONDS = 120

_lock = threading.Lock()
_last_sent: dict[tuple[int, str], float] = {}
# 隧道在线态记忆：user_id -> bool（用于判定「离线→恢复上线」边沿）
_tunnel_state: dict[int, bool] = {}
# 隧道离线起点：user_id -> monotonic 时间戳
_offline_since: dict[int, float] = {}

# 偏好字段 → 通知类型
PREF_FOR_KIND: dict[str, str] = {
    "task_report": "notify_task_report",
    "tunnel_offline": "notify_tunnel_offline",
    "tunnel_online": "notify_tunnel_online",
    "task_error": "notify_task_error",
}


def reset() -> None:
    """测试用：清空冷却与隧道态记忆。"""
    with _lock:
        _last_sent.clear()
        _tunnel_state.clear()
        _offline_since.clear()


def _enabled(user_id: int, kind: str) -> bool:
    pref_key = PREF_FOR_KIND.get(kind, "")
    if not pref_key:
        return False
    try:
        settings = user_settings.get(int(user_id))["settings"]
    except Exception:  # noqa: BLE001 - 设置读取失败按关闭处理
        return False
    return bool(settings.get(pref_key))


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


def smtp_ready() -> bool:
    """SMTP 是否已配置（数据库系统设置或 .env 兜底）。"""
    try:
        return bool(mailer.ready())
    except Exception:  # noqa: BLE001
        return False


def _send_async(email: str, subject: str, body: str, html_body: str) -> None:
    """后台线程发送：绝不阻塞调用方（种植主线程 / 请求线程）。"""
    def _run() -> None:
        try:
            mailer.send(email, subject, body, html=html_body)
        except Exception:  # noqa: BLE001 - 通知失败绝不向上抛
            try:
                db.audit("notify.failed", actor_type="system", target=email,
                         detail=subject[:80])
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_run, name="sfa-notify", daemon=True).start()


def _wrap_html(title: str, rows: list[tuple[str, str]], footer: str = "") -> str:
    """统一的通知邮件 HTML 外壳（内联样式，兼容主流邮件客户端）。"""
    cfg = config.get()
    items = "".join(
        "<tr>"
        f"<td style=\"padding:8px 12px;color:#64748b;font-size:13px;white-space:nowrap\">{html.escape(k)}</td>"
        f"<td style=\"padding:8px 12px;color:#0f172a;font-size:14px;font-weight:600\">{html.escape(v)}</td>"
        "</tr>"
        for k, v in rows
    )
    disclaimer_url = (cfg.public_url or "").rstrip("/") + "/disclaimer"
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><body style=\"margin:0;padding:24px;"
        "background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif\">"
        "<div style=\"max-width:520px;margin:0 auto;background:#ffffff;border-radius:16px;"
        "overflow:hidden;border:1px solid #e2e8f0\">"
        "<div style=\"padding:20px 24px;background:linear-gradient(135deg,#1e3a8a,#2563eb);color:#fff\">"
        f"<div style=\"font-size:18px;font-weight:700\">{html.escape(cfg.app_name)}</div>"
        f"<div style=\"font-size:13px;opacity:.85;margin-top:4px\">{html.escape(title)}</div>"
        "</div>"
        f"<div style=\"padding:20px 24px\"><table style=\"width:100%;border-collapse:collapse\">{items}</table>"
        f"{footer}</div>"
        "<div style=\"padding:16px 24px;background:#f8fafc;color:#94a3b8;font-size:12px;line-height:1.6\">"
        f"本邮件由你订阅的星空助手通知自动发送。<a href=\"{html.escape(disclaimer_url)}\" "
        "style=\"color:#2563eb;text-decoration:none\">查看免责声明</a></div>"
        "</div></body></html>"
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


def _deliver(user_id: int, kind: str, title: str, rows: list[tuple[str, str]],
             footer: str = "") -> bool:
    """统一投递入口：开关 → 冷却 → SMTP → 异步发送。返回是否已派发。"""
    if not _enabled(user_id, kind):
        return False
    email = _user_email(user_id)
    if not email:
        return False
    if not smtp_ready():
        return False
    if not _cooldown_ok(user_id, kind):
        return False
    cfg = config.get()
    subject = f"{cfg.app_name} · {title}"
    _send_async(email, subject, _plain(title, rows, footer), _wrap_html(title, rows, footer))
    try:
        db.audit("notify.sent", actor_type="system", actor_id=int(user_id),
                 target=email, detail=f"{kind}")
    except Exception:  # noqa: BLE001
        pass
    return True


# ---------------------------------------------------------------- 四类通知


def notify_task_report(user_id: int, *, crop: str = "", harvested: int = 0,
                       planted: int = 0, orders_submitted: int = 0,
                       duration_seconds: int = 0, next_wake_at: int = 0) -> bool:
    """每轮种植/订单任务完成后的精炼执行报告。"""
    wake_text = "暂无"
    if next_wake_at and next_wake_at > 0:
        wake_text = time.strftime("%m-%d %H:%M:%S", time.localtime(int(next_wake_at)))
    minutes = max(0, int(duration_seconds or 0)) // 60
    rows = [
        ("作物", crop or "未指定"),
        ("收获数量", str(int(harvested or 0))),
        ("播种数量", str(int(planted or 0))),
        ("订单提交", str(int(orders_submitted or 0))),
        ("本轮耗时", f"{minutes} 分钟" if minutes > 0 else f"{int(duration_seconds or 0)} 秒"),
        ("下次唤醒", wake_text),
    ]
    return _deliver(user_id, "task_report", "本轮种植执行报告", rows)


def notify_tunnel_offline(user_id: int, *, offline_seconds: int = 0) -> bool:
    """隧道意外离线持续 ≥ 2 分钟告警。"""
    rows = [
        ("设备状态", "隧道已离线"),
        ("已离线时长", f"{max(0, int(offline_seconds or 0))} 秒"),
        ("说明", "请检查手机端星空助手是否被系统清理或网络是否异常"),
    ]
    return _deliver(user_id, "tunnel_offline", "手机隧道离线告警", rows)


def notify_tunnel_online(user_id: int, *, offline_seconds: int = 0) -> bool:
    """隧道离线后恢复上线通知。"""
    rows = [
        ("设备状态", "隧道已恢复上线"),
        ("本次离线时长", f"{max(0, int(offline_seconds or 0))} 秒"),
        ("说明", "若开启了自动种植期望状态，系统将自动恢复续种"),
    ]
    return _deliver(user_id, "tunnel_online", "手机隧道已恢复上线", rows)


def notify_task_error(user_id: int, *, error: str = "", backoff_seconds: int = 0,
                      consecutive_failures: int = 0) -> bool:
    """任务异常或自愈连续失败进入退避时的告警。"""
    rows = [
        ("异常信息", (error or "未知异常")[:200]),
        ("连续失败次数", str(int(consecutive_failures or 0))),
        ("退避等待", f"{max(0, int(backoff_seconds or 0))} 秒" if backoff_seconds else "无"),
    ]
    return _deliver(user_id, "task_error", "种植任务异常告警", rows)


# ---------------------------------------------------------------- 隧道在线边沿追踪


def observe_tunnel_state(user_id: int, online: bool, *, now: float | None = None) -> None:
    """记录隧道在线态并触发离线/恢复通知（由轮询/心跳路径调用，幂等且带冷却）。"""
    stamp = time.monotonic() if now is None else now
    uid = int(user_id)
    with _lock:
        previous = _tunnel_state.get(uid)
        _tunnel_state[uid] = bool(online)
        if not online:
            if previous is None or previous:
                _offline_since[uid] = stamp
            since = _offline_since.get(uid, stamp)
        else:
            since = _offline_since.pop(uid, stamp)
    if not online:
        elapsed = stamp - since
        if elapsed >= TUNNEL_OFFLINE_THRESHOLD_SECONDS:
            notify_tunnel_offline(uid, offline_seconds=int(elapsed))
        return
    if previous is False:
        # 离线 → 在线边沿：仅在确实经历过离线时发恢复通知
        notify_tunnel_online(uid, offline_seconds=int(max(0.0, stamp - since)))


def smtp_status_for_settings() -> dict[str, Any]:
    """给用户设置接口返回的 SMTP 就绪状态（前端据此提示「管理员未配置 SMTP」）。"""
    return {"smtp_ready": smtp_ready()}


def notification_defaults() -> dict[str, bool]:
    """四个通知开关的默认值（全部关闭）。"""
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
