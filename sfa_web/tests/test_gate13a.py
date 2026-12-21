"""Gate 13A：状态页 5 卡重组 + 双端统一任务时长落盘 + 邮件通知全面升级。

覆盖：
  1. 任务在线时长持久化（task_duration）：
     - 任务启动记会话起点、运行每 60 秒结算增量、停止/重启后 total 累加不丢失；
     - Web 与 App 状态接口（metrics）返回同源字段 task_session_seconds /
       task_total_seconds / task_session_started_at；任务未运行时本次为 0。
  2. 状态页 5 张新卡片结构（在线时长 / 隧道流量 / CPU / 节点网络 / 负载）与三主题样式。
  3. 离线/上线成对一致：
     - 离线 68 秒（< 120 秒阈值）既不发离线告警也不发恢复上线邮件；
     - 超过阈值先发离线，恢复后成对发上线（含离线时间点与恢复时间点）；
     - 用户可配置离线阈值（0/60/120/300 秒）。
  4. 纯巡检空报告（收获 0 / 播种 0 / 订单 0）不发种植报告；有收获/播种/订单时发出细化报告。
  5. 异常告警含中文解读、排查建议，有截图字节时生成 multipart/related CID 内联图片（无图正常发送）。
  6. 推送频率（即时 / 每小时汇总 / 每日汇总）与每日汇总时间配置持久化及汇总发信逻辑。
"""
from __future__ import annotations

import io
import json
import re
import time
from email import message_from_string
from pathlib import Path

from PIL import Image
from sfa_web import config, db, mailer, notifier, task_duration, user_settings

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
        return claim.json()["device_token"]
    return ""


def _user(helpers, email: str) -> int:
    return helpers.user_id(email)


def _enable_notify(uid: int, **extra):
    values = {
        "notify_task_report": True, "notify_tunnel_offline": True,
        "notify_tunnel_online": True, "notify_task_error": True,
    }
    values.update(extra)
    user_settings.patch(uid, values)


def _capture_mail(monkeypatch):
    sent: list[dict] = []

    def fake_send(email, subject, body, html="", inline_images=None):
        sent.append({"email": email, "subject": subject, "body": body,
                     "html": html, "inline_images": inline_images or []})

    monkeypatch.setattr(notifier.mailer, "send", fake_send)
    monkeypatch.setattr(notifier, "smtp_ready", lambda: True)
    return sent


def _wait(sent: list, count: int = 1, timeout: float = 2.0):
    deadline = time.time() + timeout
    while time.time() < deadline and len(sent) < count:
        time.sleep(0.02)


# ================================================================ 1) 任务在线时长持久化
def test_task_duration_persist_settle_stop_and_restart(env):
    config.configure()
    db.init()
    task_duration.reset()
    uid = 9001
    # 启动：记录会话起点
    snap = task_duration.observe(uid, True, now=1000)
    assert snap["task_session_seconds"] == 0
    assert snap["task_total_seconds"] == 0
    assert snap["task_session_started_at"] == 1000
    row = db.q1("SELECT * FROM task_duration WHERE user_id = ?", (uid,))
    assert int(row["session_started_at"]) == 1000
    # 运行 65 秒：满 60 秒结算增量进 total_seconds
    snap2 = task_duration.observe(uid, True, now=1065)
    assert snap2["task_session_seconds"] == 65
    assert snap2["task_total_seconds"] == 65
    row = db.q1("SELECT * FROM task_duration WHERE user_id = ?", (uid,))
    assert int(row["total_seconds"]) == 65
    assert int(row["last_settle_at"]) == 1065
    # 再运行 40 秒（未满 60 不落盘，但展示值实时累计）
    snap3 = task_duration.observe(uid, True, now=1105)
    assert snap3["task_session_seconds"] == 105
    assert snap3["task_total_seconds"] == 105
    row = db.q1("SELECT * FROM task_duration WHERE user_id = ?", (uid,))
    assert int(row["total_seconds"]) == 65
    # 停止：最终结算（105-65=40 秒补记），session 归 0、started_at 归 0
    stop = task_duration.observe(uid, False, now=1110)
    assert stop["task_session_seconds"] == 0
    assert stop["task_session_started_at"] == 0
    assert stop["task_total_seconds"] == 110  # 65 + (1110-1065)
    row = db.q1("SELECT * FROM task_duration WHERE user_id = ?", (uid,))
    assert int(row["session_started_at"]) == 0 and int(row["total_seconds"]) == 110
    # 容器重启后（模拟再次读取）累计不丢失；再次启动新会话继续累加
    restarted = task_duration.observe(uid, True, now=2000)
    assert restarted["task_total_seconds"] == 110
    assert restarted["task_session_started_at"] == 2000
    later = task_duration.observe(uid, True, now=2060)
    assert later["task_session_seconds"] == 60
    assert later["task_total_seconds"] == 170
    # 最终结算单次封顶 FINAL_SETTLE_CAP_SECONDS（防容器长时间停机被误计入）
    task_duration.observe(uid, False, now=999999)
    row = db.q1("SELECT total_seconds FROM task_duration WHERE user_id = ?", (uid,))
    assert int(row["total_seconds"]) == 170 + task_duration.FINAL_SETTLE_CAP_SECONDS


def test_metrics_returns_unified_task_duration_fields(client, helpers):
    token = _register(client, helpers, "g13a-duration@example.com", bind=True)
    headers = {"Authorization": f"Bearer {token}"}
    body = client.get("/api/v1/metrics", headers=headers).json()
    for key in ("task_session_seconds", "task_total_seconds", "task_session_started_at"):
        assert key in body, f"metrics 缺少任务时长同源字段 {key}"
    # 未运行任务：本次时长为 0
    assert body["task_session_seconds"] == 0
    uid = _user(helpers, "g13a-duration@example.com")
    # 模拟任务启动 125 秒前开始且已运行
    db.ex("INSERT OR REPLACE INTO task_duration"
          " (user_id, session_started_at, last_settle_at, total_seconds, updated_at)"
          " VALUES (?,?,?,?,?)", (uid, db.now() - 125, db.now() - 65, 300, db.now()))
    manager = client.app.state.tasks
    original = manager.status

    def fake_status(user_id):
        return {"status": "running", "running": True, "phase": "inspect", "user_id": user_id}

    manager.status = fake_status
    try:
        body = client.get("/api/v1/metrics", headers=headers).json()
    finally:
        manager.status = original
    assert body["task_session_seconds"] >= 125
    assert body["task_total_seconds"] >= 365
    assert body["task_session_started_at"] > 0
    # Web 模板与脚本使用同源字段做 1 秒平滑递增（不再各自独立计时）
    html = client.get("/app/status").text
    assert 'id="monSessionValue"' in html and 'id="monTotal"' in html
    js = _static("monitor.js")
    for token_ in ("task_session_seconds", "task_total_seconds", "task_session_started_at",
                   "paintDuration", "taskDuration"):
        assert token_ in js, f"monitor.js 缺少任务时长平滑递增逻辑 {token_}"
    # App 端只读同源字段（sfa_harmony 冻结，不修改）
    models = _text(ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets" / "model" / "Models.ets")
    assert "session_online_seconds" in models and "total_online_seconds" in models


# ================================================================ 2) 状态页 5 张新卡片结构
def test_status_page_five_cards_structure_and_themes(client, helpers):
    _register(client, helpers, "g13a-status@example.com", bind=True)
    html = client.get("/app/status").text
    # 5 张新卡：在线时长 / 隧道流量 / CPU / 节点网络 / 负载（顺序从左到右）
    for marker in ('id="kpiGrid"', 'id="kpiDurationCard"', 'id="kpiTunnelCard"',
                   'id="cfCpuCard"', 'id="cfNetCard"', 'id="cfLoadCard"'):
        assert marker in html, f"状态页缺少 5 卡结构 {marker}"
    # 5 卡顺序（按卡片 id 定位，避免注释/脚本里的同名词干扰）
    order = ['id="kpiDurationCard"', 'id="kpiTunnelCard"', 'id="cfCpuCard"',
             'id="cfNetCard"', 'id="cfLoadCard"']
    positions = [html.index(marker) for marker in order]
    assert positions == sorted(positions), f"5 卡顺序不符：{positions}"
    for label in ("在线时长", "隧道流量", "节点网络", "负载"):
        assert label in html
    # 合并后的旧卡不再存在
    assert 'id="monMem"' not in html
    assert ">内存占用<" not in html and ">累计时长<" not in html
    assert ">下行流量<" not in html and ">累计流量<" not in html
    # 在线时长卡：主值本次 + 副文累计；隧道流量卡：主值 ↓ 本次下行 + 副文累计
    assert 'id="monSessionValue"' in html and 'id="monTotal"' in html
    assert "累计 <span id=\"monTotal\">" in html
    assert 'id="monSessionDown"' in html and 'id="monDown"' in html
    assert "累计 <span id=\"monDown\">" in html
    # 仍为 5 列等高对称网格
    assert 'class="kpi-grid kpi-five"' in html
    css = _static("app.css")
    for token in (".kpi-grid.kpi-five", "grid-template-columns: repeat(5, minmax(0, 1fr))",
                  ".kpi-duration .kpi-value", ".kpi-tunnel .kpi-value",
                  ".kpi-sub", ".kpi-bar", "--cf-load1", "--cf-ct", '[data-theme="daylight"]'):
        assert token in css, f"app.css 缺少 5 卡/主题样式 {token}"
    # 零内联脚本（严格 CSP）
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    # CF 启用时 CPU/节点网络/负载由 cf-monitor.js 写入；未启用时 CPU 回退本机采样
    mon = _static("monitor.js")
    assert "paintLocalCpu" in mon
    cfjs = _static("cf-monitor.js")
    assert "paintCards" in cfjs and "cfNetValue" in cfjs and "cfLoadValue" in cfjs


# ================================================================ 3) 离线 / 上线成对一致
def test_tunnel_offline_short_blip_no_alert_no_online_mail(env, monkeypatch):
    config.configure()
    db.init()
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g13a-blip@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g13a-blip@example.com",))["id"])
    _enable_notify(uid)
    notifier.reset()
    sent = _capture_mail(monkeypatch)
    # 离线 68 秒（< 120 秒阈值）→ 不发离线告警
    notifier.observe_tunnel_state(uid, False, now=1000.0)
    notifier.observe_tunnel_state(uid, False, now=1068.0)
    _wait(sent, 1, 0.2)
    assert sent == [], "离线未达阈值不应发送离线告警"
    # 恢复上线：因为没发过离线告警，也不发恢复上线邮件
    notifier.observe_tunnel_state(uid, True, now=1100.0)
    _wait(sent, 1, 0.2)
    assert sent == [], "短暂抖动恢复后不应发送上线邮件"


def test_tunnel_offline_above_threshold_pairs_offline_then_online(env, monkeypatch):
    config.configure()
    db.init()
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g13a-pair@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g13a-pair@example.com",))["id"])
    _enable_notify(uid)
    notifier.reset()
    sent = _capture_mail(monkeypatch)
    notifier.observe_tunnel_state(uid, False, now=2000.0)
    notifier.observe_tunnel_state(uid, False, now=2130.0)
    _wait(sent, 1)
    assert len(sent) == 1, "达到阈值应发送离线告警"
    offline = sent[0]
    assert "手机隧道离线告警" in offline["subject"]
    for token in ("设备名", "通道类型", "离线时间点", "已离线时长", "自动续种状态"):
        assert token in offline["html"], f"离线告警 HTML 缺少 {token}"
    assert "<!DOCTYPE html>" in offline["html"] and "#b91c1c" in offline["html"]
    # 已发过离线告警 → 恢复上线发送成对邮件（含离线时间点与恢复时间点）
    notifier.observe_tunnel_state(uid, True, now=2300.0)
    _wait(sent, 2)
    assert len(sent) == 2, "离线告警后恢复应发送上线邮件"
    online = sent[1]
    assert "手机隧道已恢复上线" in online["subject"]
    for token in ("设备名", "通道类型", "离线时间点", "恢复时间点", "本次离线总时长",
                  "自动续种恢复状态"):
        assert token in online["html"], f"上线邮件 HTML 缺少 {token}"
    # 持续在线不重复发送
    notifier.observe_tunnel_state(uid, True, now=2400.0)
    _wait(sent, 3, 0.2)
    assert len(sent) == 2


def test_offline_threshold_configurable_in_user_settings(client, helpers, monkeypatch):
    token = _register(client, helpers, "g13a-thr@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    body = client.get("/api/v1/settings/user", headers=headers).json()
    settings = body["settings"]
    assert settings["notify_offline_seconds"] == 120
    assert settings["notify_frequency"] == "instant"
    assert settings["notify_daily_time"] == "21:00"
    # 合法值持久化
    patched = client.patch("/api/v1/settings/user", headers=headers,
                           json={"notify_offline_seconds": 60, "notify_frequency": "hourly",
                                 "notify_daily_time": "08:30"}).json()
    assert patched["ok"] is True
    assert patched["settings"]["notify_offline_seconds"] == 60
    assert patched["settings"]["notify_frequency"] == "hourly"
    assert patched["settings"]["notify_daily_time"] == "08:30"
    # 非法值 400
    assert client.patch("/api/v1/settings/user", headers=headers,
                        json={"notify_offline_seconds": 45}).status_code == 400
    assert client.patch("/api/v1/settings/user", headers=headers,
                        json={"notify_frequency": "weekly"}).status_code == 400
    assert client.patch("/api/v1/settings/user", headers=headers,
                        json={"notify_daily_time": "25:99"}).status_code == 400
    # 设置页控件存在且脚本绑定自动保存
    html = client.get("/app/settings").text
    for marker in ('id="u-notify-frequency"', 'id="u-notify-daily-time"',
                   'id="u-notify-offline-seconds"', 'id="notifyDailyTimeField"'):
        assert marker in html, f"设置页缺少通知频率/阈值控件 {marker}"
    for label in ("每次触发时推送", "每小时汇总 1 次", "每日汇总 1 次",
                  "立即", "1 分钟", "2 分钟（默认）", "5 分钟"):
        assert label in html, f"设置页缺少选项文案 {label}"
    js = _static("settings.js")
    for token_ in ("u-notify-frequency", "u-notify-daily-time", "u-notify-offline-seconds",
                   "notify_frequency", "notify_daily_time", "notify_offline_seconds",
                   "syncNotifyFrequencyUi"):
        assert token_ in js, f"settings.js 缺少通知频率/阈值逻辑 {token_}"
    # 用户配置阈值生效：60 秒阈值 → 70 秒即发离线告警
    uid = _user(helpers, "g13a-thr@example.com")
    _enable_notify(uid, notify_offline_seconds=60, notify_frequency="instant")
    notifier.reset()
    sent = _capture_mail(monkeypatch)
    notifier.observe_tunnel_state(uid, False, now=1000.0)
    notifier.observe_tunnel_state(uid, False, now=1070.0)
    _wait(sent, 1)
    assert len(sent) == 1 and "离线" in sent[0]["subject"]


# ================================================================ 4) 纯巡检空报告不发
def test_task_report_skips_empty_inspection_round(env, monkeypatch):
    config.configure()
    db.init()
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g13a-empty@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g13a-empty@example.com",))["id"])
    _enable_notify(uid)
    notifier.reset()
    sent = _capture_mail(monkeypatch)
    # 纯巡检：收获 0 / 播种 0 / 订单 0 → 不发
    assert notifier.notify_task_report(uid, crop="向日葵", harvested=0, planted=0,
                                       orders_submitted=0, duration_seconds=12) is False
    _wait(sent, 1, 0.2)
    assert sent == [], "纯巡检空报告不应发送种植报告邮件"
    # 有收获 → 发送细化 HTML 报告（4 格数据卡 + 今日累计 + 订单清点明细 + 下次唤醒）
    assert notifier.notify_task_report(
        uid, crop="白色初心蕊", harvested=12, planted=12, orders_submitted=3,
        duration_seconds=185, next_wake_at=int(time.time()) + 900,
        started_at=int(time.time()) - 185, ended_at=int(time.time()),
        today_harvested=20, today_planted=24, order_ready=2, order_refreshing=1,
        next_order_at=int(time.time()) + 600) is True
    _wait(sent, 1)
    assert len(sent) == 1
    mail = sent[0]
    assert "本轮种植执行报告" in mail["subject"]
    for token in ("白色初心蕊", "执行时间窗", "收获数", "播种数", "订单提交数", "本轮耗时",
                  "今日累计收获", "今日累计播种", "订单清点明细", "下次唤醒", "3 分钟",
                  "可提交：2 条", "刷新中：1 条"):
        assert token in mail["html"], f"种植报告 HTML 缺少 {token}"
    assert "<!DOCTYPE html>" in mail["html"]
    # 纯订单提交轮次（收获 0 / 播种 0 / 订单 2）也要发
    notifier.reset()
    sent.clear()
    assert notifier.notify_task_report(uid, crop="向日葵", harvested=0, planted=0,
                                       orders_submitted=2, duration_seconds=40) is True
    _wait(sent, 1)
    assert len(sent) == 1 and "订单提交数" in sent[0]["html"]


# ================================================================ 5) 异常告警中文解读 + CID 内联图
def test_task_error_chinese_hint_and_inline_image(env, monkeypatch):
    config.configure()
    db.init()
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g13a-err@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g13a-err@example.com",))["id"])
    _enable_notify(uid)
    notifier.reset()
    sent = _capture_mail(monkeypatch)
    # 生成一张 960x540 的测试截图字节（验证会缩放到宽 ≤ 480px JPEG）
    buffer = io.BytesIO()
    Image.new("RGB", (960, 540), (20, 40, 80)).save(buffer, "JPEG")
    frame_bytes = buffer.getvalue()
    assert notifier.notify_task_error(
        uid, error="SeedBarUnavailable: 作物栏不可见", backoff_seconds=180,
        consecutive_failures=3, image_bytes=frame_bytes) is True
    _wait(sent, 1)
    assert len(sent) == 1
    mail = sent[0]
    assert "种植任务异常告警" in mail["subject"]
    for token in ("发生时间", "异常类型", "作物栏不可见", "排查建议", "连续失败次数",
                  "退避等待", "cid:sfa_error_frame"):
        assert token in mail["html"], f"异常告警 HTML 缺少 {token}"
    assert mail["inline_images"], "应生成 CID 内联图片"
    cid, data, subtype = mail["inline_images"][0]
    assert cid == "sfa_error_frame" and subtype == "jpeg"
    with Image.open(io.BytesIO(data)) as img:
        assert img.size[0] <= 480 and img.format == "JPEG"
    # 中文异常映射：OrderViewUnavailable / FarmBatchConflict
    label, hint = notifier.describe_error("OrderViewUnavailable: 未能确认花园订单气泡")
    assert label == "花园订单视图不可读" and "前台" in hint
    label2, _ = notifier.describe_error("FarmBatchConflict: batch mismatch")
    assert label2 == "地块批次结果冲突"
    # 无图时正常发送（不带 inline_images，绝不因缺图失败）
    notifier.reset()
    sent.clear()
    assert notifier.notify_task_error(uid, error="OrderViewUnavailable: 遮挡",
                                      backoff_seconds=0, consecutive_failures=1) is True
    _wait(sent, 1)
    assert len(sent) == 1
    assert sent[0]["inline_images"] == []
    assert "cid:sfa_error_frame" not in sent[0]["html"]
    assert "花园订单视图不可读" in sent[0]["html"]


def test_mailer_builds_multipart_related_with_cid(env, monkeypatch):
    from sfa_web import system_settings

    config.configure()
    db.init()
    captured: list[str] = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, *args):
            pass

        def sendmail(self, from_addr, to_addrs, msg):
            captured.append(msg)

    monkeypatch.setattr(system_settings, "smtp_settings", lambda: {
        "enabled": True, "host": "smtp.example.test", "port": 465,
        "from_addr": "bot@example.test", "username": "u", "password": "p",
        "tls_mode": "ssl", "source": "db",
    })
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    mailer.send("to@example.test", "主题", "纯文本", html="<html><body><img src=\"cid:pic1\"></body></html>",
                inline_images=[("pic1", b"\xff\xd8\xff\xd9", "jpeg")])
    assert len(captured) == 1
    parsed = message_from_string(captured[0])
    assert parsed.get_content_type() == "multipart/related"
    parts = [part.get_content_type() for part in parsed.walk()]
    assert "multipart/alternative" in parts and "image/jpeg" in parts
    assert "text/plain" in parts and "text/html" in parts


# ================================================================ 6) 推送频率与汇总
def test_frequency_hourly_queues_and_flushes_summary(env, monkeypatch):
    config.configure()
    db.init()
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g13a-sum@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g13a-sum@example.com",))["id"])
    _enable_notify(uid, notify_frequency="hourly")
    notifier.reset()
    db.ex("DELETE FROM notify_queue")
    sent = _capture_mail(monkeypatch)
    # 汇总模式：事件入队，不立即发信（同小时内不到点）
    assert notifier.notify_task_report(uid, crop="向日葵", harvested=5, planted=6,
                                       orders_submitted=1, duration_seconds=60) is True
    _wait(sent, 1, 0.2)
    assert sent == [], "每小时汇总模式下同小时内不应立即发信"
    rows = db.q("SELECT kind, created_at FROM notify_queue WHERE user_id = ?", (uid,))
    assert len(rows) == 1 and rows[0]["kind"] == "task_report"
    first_at = float(rows[0]["created_at"])
    # 入队第二个事件（异常）
    assert notifier.notify_task_error(uid, error="SeedBarUnavailable: 不可见",
                                      backoff_seconds=60, consecutive_failures=2) is True
    assert len(db.q("SELECT id FROM notify_queue WHERE user_id = ?", (uid,))) == 2
    # 同一小时内 flush 不发
    assert notifier.flush_due(uid, now=first_at + 30) is False
    # 跨过整点 → flush_due 到点合并发一封结构化汇总
    assert notifier.flush_due(uid, now=first_at + 3600 + 60) is True
    _wait(sent, 1)
    assert len(sent) == 1
    mail = sent[0]
    assert "通知汇总" in mail["subject"]
    for token in ("汇总事件数", "总收获", "总播种", "总订单提交", "隧道离线", "任务异常",
                  "事件明细", "2 条"):
        assert token in mail["html"], f"汇总邮件缺少 {token}"
    assert db.q("SELECT id FROM notify_queue WHERE user_id = ?", (uid,)) == []
    # 清空后再 flush 不发
    assert notifier.flush_due(uid, now=first_at + 7200) is False


def test_frequency_daily_respects_configured_time(env, monkeypatch):
    config.configure()
    db.init()
    db.ex("INSERT INTO users(email, role, created_at) VALUES (?,?,?)",
          ("g13a-daily@example.com", "user", db.now()))
    uid = int(db.q1("SELECT id FROM users WHERE email = ?", ("g13a-daily@example.com",))["id"])
    _enable_notify(uid, notify_frequency="daily", notify_daily_time="21:00")
    notifier.reset()
    db.ex("DELETE FROM notify_queue")
    db.set_setting(f"notify_summary_daily_{uid}", "")
    sent = _capture_mail(monkeypatch)
    # 构造本地时间 10:00（未到 21:00）→ 不入发；到 21:30 → 发。
    # 入队瞬间的 flush_due 走真实时钟：若当前本地时间已过 21:00 会立刻发信导致误报，
    # 这里临时屏蔽入队时的自动 flush，随后的显式 flush_due(now=...) 仍使用真实实现。
    base_day = time.mktime((2026, 12, 21, 10, 0, 0, 0, 0, -1))
    real_flush_due = notifier.flush_due
    monkeypatch.setattr(notifier, "flush_due", lambda *args, **kwargs: False)
    assert notifier.notify_task_report(uid, crop="向日葵", harvested=2, planted=3,
                                       orders_submitted=0, duration_seconds=30) is True
    monkeypatch.setattr(notifier, "flush_due", real_flush_due)
    _wait(sent, 1, 0.2)
    assert sent == []
    assert notifier.flush_due(uid, now=base_day + 600) is False  # 10:10 未到 21:00
    assert notifier.flush_due(uid, now=base_day + 11 * 3600 + 1800) is True  # 21:30
    _wait(sent, 1)
    assert len(sent) == 1 and "通知汇总" in sent[0]["subject"]
    # 当天已发过，不再重复
    db.ex("INSERT INTO notify_queue(user_id, kind, payload_json, created_at) VALUES (?,?,?,?)",
          (uid, "task_report", json.dumps({"title": "本轮种植执行报告", "rows": []}, ensure_ascii=False),
           int(base_day + 12 * 3600)))
    assert notifier.flush_due(uid, now=base_day + 13 * 3600) is False


def test_notifier_source_guards_html_templates_and_cid():
    src = _text(ROOT / "sfa_web" / "notifier.py")
    for token in ("_render_shell", "_metric_grid", "_detail_box", "inline_images",
                  "ERROR_HINTS", "prepare_inline_image", "max_width: int = 480",
                  "describe_error", "flush_due", "notify_queue", "record_round_stats",
                  "offline_alert_sent", "notify_offline_seconds"):
        assert token in src, f"notifier.py 缺少 Gate 13A 逻辑 {token}"
    # 邮件外壳为卡片式（状态徽章 + 直达控制台按钮）
    for token in ("border-radius:16px", "border-radius:999px", "打开控制台", "查看免责声明"):
        assert token in src, f"notifier.py 缺少卡片式模板元素 {token}"
    # mailer 支持 CID 内联图片
    mailer_src = _text(ROOT / "sfa_web" / "mailer.py")
    for token in ("MIMEImage", 'MIMEMultipart("related")', "Content-ID", "inline_images"):
        assert token in mailer_src, f"mailer.py 缺少 CID 内联图片支持 {token}"


def test_runner_notify_hooks_pass_recent_frame_and_skip_empty_report():
    """Gate 13A：runner 仅作钩子接入（不改收种核心）——报告带订单提交计数、异常告警附带最近一帧。"""
    src = _text(ROOT / "sfa_web" / "adapter" / "runner.py")
    for token in ("task_duration.observe(user_id, True)", "task_duration.observe(user_id, False)",
                  "task_duration.observe(session.user_id, False)", "round_submitted",
                  "record_round_stats", "today_harvested=today[\"harvested\"]",
                  "image=getattr(runner, \"last_image\", None)", "image=last_frame"):
        assert token in src, f"runner.py 缺少 Gate 13A 通知/时长钩子 {token}"
    # 纯巡检空报告跳过逻辑在 notifier 内兜底（runner 不做业务判断）
    nsrc = _text(ROOT / "sfa_web" / "notifier.py")
    assert "if harvested_i == 0 and planted_i == 0 and orders_i == 0:" in nsrc
    assert "return False" in nsrc
