"""Gate 10A：设置页抽屉折叠 + 状态页四项精修 + 通道 A 全闭环 + 49 秒时间戳修复。

覆盖：
  1. 设置页：视觉模型 API / SMTP 默认折叠抽屉（收起态一行摘要 + 编辑按钮 + 旋转箭头），
     邀请码两张卡片有 16px 垂直间距（.settings-panel 为 flex 列且 gap 生效）；
  2. 状态页：第一张状态卡三栏数值字号与第二张任务指标卡一致（20px）；
     心跳竖条容器与 CPU 曲线面板等高（150px = 132 + 8*2 + 1*2）；
     下行流量接口返回 session_down_bytes（0 也显示 0 B，不再「—」）；
     活动任务分母恒为系统设置 max_parallel_tasks（不再被 SFA_MAX_TASKS 截成 0 / 8）；
  3. 顶部状态条每秒倒计时：后端返回绝对唤醒时间戳 wake_at（epoch 秒），
     task-countdown.js 提供 HH:MM:SS 格式化，monitor/farm/logs 每秒 setInterval 刷新；
  4. 通道 A 全闭环：GET /api/v1/app/release/download（登录态，401 未登录，404 无包，
     附件名 xingkong-assistant-v<ver>.hap）；一键安装星空助手.bat 打入 udid-helper.zip
     并支持 GET /api/v1/onboarding/install-bat；向导 A1~A4 重排 + 新设备体检迁至
     /app/onboarding 底部通栏、/app/recognition 移除该卡片；
  5. 49 秒绝对时间戳 Bug：进入 ≤60 秒免熄屏等待前按 observed_maturity_at - time.time()
     重算剩余，扣掉订单巡检耗时；剩余 ≤0 立即进入收割不多等；
  6. 手册 06 / 04 同步。
"""
from __future__ import annotations

import io
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

from sfa_web import db, system_settings, udid_helper
from sfa_web.adapter import runner as runner_module
from sfa_web.adapter.runner import TaskManager, TaskSession

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
    return invite


def _make_admin(email: str) -> None:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


def _bind_token(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


# ================================================================ 1) 设置页抽屉与间距
def test_settings_vlm_and_smtp_are_collapsed_drawers(client, helpers):
    _register(client, helpers, "g10a-set@example.com")
    _make_admin("g10a-set@example.com")
    html = client.get("/app/settings").text
    # 两张卡片默认折叠抽屉：drawer 类 + 隐藏 body + aria-expanded=false
    assert 'class="settings-card drawer" id="vlmBlock"' in html
    assert 'class="settings-card drawer" id="smtpBlock"' in html
    assert 'id="vlmBody" hidden' in html and 'id="smtpBody" hidden' in html
    assert 'data-drawer="vlm"' in html and 'data-drawer="smtp"' in html
    assert html.count('aria-expanded="false"') >= 4
    # 收起态一行摘要 + 编辑按钮（带旋转箭头）
    for marker in ('id="vlmSummary"', 'id="smtpSummary"', 'data-drawer-label="vlm"',
                   'data-drawer-label="smtp"', 'class="drawer-arrow"',
                   'data-drawer-btn="vlm"', 'data-drawer-btn="smtp"'):
        assert marker in html, f"设置页抽屉缺少 {marker}"
    # Gate 12A：系统设置 4 张卡片 + 邀请码列表卡片全部手风琴抽屉
    # Gate 12E：系统设置新增 CF-Server-Monitor 折叠卡片
    # Gate 13B：用户设置 5 张卡片（账号与安全 / 专属邀请码 / 调试连接 / 保活重连 / 邮件通知）也改为手风琴抽屉
    # Gate 14A：人员裂变树迁入「用户详情」模块 1 的裂变树视图，不再单独占抽屉
    # Gate 14B/13C：新增 S3 对象存储与聊天清理抽屉 + 系统维护抽屉（共 13 个抽屉）
    # Gate 14H：新增「站点页脚」抽屉；Gate 14I：新增「聊天安全与内容审核」抽屉（共 15 个抽屉）
    # Gate 17A/18A：6 个 Tab 共 22 张抽屉卡片（新增样本与识别策略/工具箱 2 卡）
    # Gate 20I：新增「中转流量守护与自动切回（阿里云 CDT）」抽屉（共 23 张）
    assert html.count('class="drawer-toggle"') == 23
    assert "编辑" in html and "展开" in html
    js = _static("settings.js")
    for token in ("setDrawer", "toggleDrawer", "bindDrawers", "vlmSummary", "smtpSummary",
                  "已就绪 · ", "已启用 · ", "data-drawer-toggle", "data-drawer-btn",
                  "aria-expanded"):
        assert token in js, f"settings.js 缺少抽屉逻辑 {token}"
    css = _static("app.css")
    for token in (".settings-card.drawer", ".drawer-head", ".drawer-summary",
                  ".drawer-toggle", ".drawer-arrow", ".drawer-body",
                  "rotate(180deg)"):
        assert token in css, f"app.css 缺少抽屉样式 {token}"


def test_settings_panels_have_uniform_vertical_gap():
    css = _static("app.css")
    block = css[css.index(".settings-panel {"):]
    block = block[:block.index("}")]
    assert "display: flex" in block and "flex-direction: column" in block
    assert "gap: var(--s4)" in block, "面板内卡片必须统一 16px 垂直间距（修复邀请码两张卡片紧贴）"
    # Gate 14C/14D：用户管理迁至 /app/users；邀请码管理独立面板重构为 KPI + 工具栏 + 常显列表
    html = _template("settings.html")
    assert 'id="panelUsers"' not in html and 'id="userModuleCard"' not in html
    # Gate 17A：邀请码管理迁至独立页 invites.html
    invites = _template("invites.html")
    assert 'id="inviteKpiGrid"' in invites and 'id="inviteListCard"' in invites
    assert 'id="inviteModal"' in invites
    users_html = _template("users.html")
    assert 'id="usersRoot"' in users_html and 'id="usersTable"' in users_html
    assert 'id="userTree"' in users_html and 'id="userDrawer"' in users_html


# ================================================================ 2) 状态页四项精修
def test_status_page_font_sizes_and_equal_height_hb_panel(client, helpers):
    _register(client, helpers, "g10a-status@example.com", bind=True)
    body = client.get("/app/status").text
    assert 'id="statusHero"' in body and 'id="taskStatusPanel"' in body
    css = _static("app.css")
    # Gate 10G：概览卡合并为 5 项等宽指标格，统一 .status-col .v 字号
    col_v = css[css.index(".status-col .v {"):]
    col_v = col_v[:col_v.index("}")]
    assert "font-size: 18px" in col_v and "font-weight: 600" in col_v
    cols = css[css.index(".status-cols {"):]
    cols = cols[:cols.index("}")]
    assert "repeat(5, minmax(0, 1fr))" in cols
    # 双图并排等宽 128px 平滑面积折线（废弃竖条栅栏）
    plots = css[css.index(".monitor-plots {"):]
    plots = plots[:plots.index("}")]
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in plots
    assert "height: 128px" in css
    assert ".hb-bars" not in css


def test_metrics_session_down_bytes_never_dash(client, helpers):
    token = _bind_token(client, helpers, "g10a-down@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    # 首跳无流量：session_down_bytes 必须为 0（不是缺失/None）
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert "session_down_bytes" in body and body["session_down_bytes"] == 0
    # 上报增量后本次会话下行同步增加
    client.post("/api/v1/link/ping", headers=headers,
                json={"online_seconds": 10, "down_bytes": 2048})
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["session_down_bytes"] == 2048
    assert body["total_down_bytes"] == 2048
    # 前端：0 也显示 0 B，不再显示「—」
    js = _static("monitor.js")
    assert "sessionDown.textContent = '↓ ' + fmtBytes(" in js
    assert "session_down_bytes" in js
    assert "fmtBytes(isFinite(sbytes) && sbytes > 0 ? sbytes : 0)" in js


def test_metrics_parallel_limit_ignores_legacy_max_tasks(env, client, helpers, monkeypatch):
    """线上 SFA_MAX_TASKS=8 曾把分母截成 0 / 8；Gate 10A 起分母恒为系统设置 20。"""
    token = _bind_token(client, helpers, "g10a-par@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    system_settings.update({"max_parallel_tasks": 20})
    # 模拟旧环境变量截断：manager.max_tasks = 8
    manager = client.app.state.tasks
    monkeypatch.setattr(manager, "max_tasks", 8)
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["parallel_limit"] == 20, "分母必须是系统设置的 max_parallel_tasks，不得被 SFA_MAX_TASKS 截断"
    # 高水位动态限流只体现在 parallel_max / parallel_capped，不影响分母
    system_settings.update({"max_parallel_tasks": 35})
    body2 = client.get("/api/v1/metrics", headers=headers).json()
    assert body2["parallel_limit"] == 35
    # 状态页服务端渲染分母同步
    _register(client, helpers, "g10a-par2@example.com", bind=True)
    page = client.get("/app/status").text
    assert "0 / 35<" in page


# ================================================================ 3) 顶部状态条每秒倒计时
def test_metrics_and_task_return_wake_at_and_frontend_ticks_every_second(client, helpers):
    token = _bind_token(client, helpers, "g10a-wake@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert "wake_at" in body and isinstance(body["wake_at"], int)
    task = client.get("/api/v1/task", headers=headers).json()["task"]
    assert "wake_at" in task and isinstance(task["wake_at"], int)
    # 绝对时间戳格式化与每秒刷新
    js = _static("task-countdown.js")
    for token_ in ("wake_at", "Date.now()", "formatMessage", "hms",
                   "约 ", "即将开始"):
        assert token_ in js, f"task-countdown.js 缺少 {token_}"
    base = _template("base.html")
    assert "/static/task-countdown.js?v=" in base
    monitor = _static("monitor.js")
    assert "setInterval(paintTaskAction, 1000)" in monitor and "wake_at" in monitor
    farm = _static("farm.js")
    assert "renderLiveCountdown" in farm and "setInterval(function () {\n      if (!document.hidden) { renderLiveCountdown(); }\n    }, 1000);" in farm
    logs = _static("logs.js")
    assert "paintTaskLive" in logs and "setInterval(function () {\n      if (!document.hidden) { paintTaskLive(); }\n    }, 1000);" in logs


# ================================================================ 4) 通道 A 全闭环
def test_release_download_requires_login_and_serves_latest_hap(env, client, helpers, tmp_path):
    # 未登录 401
    assert client.get("/api/v1/app/release/download").status_code == 401
    _register(client, helpers, "g10a-dl@example.com")
    # Gate 11A：未提交 UDID 禁止下载（409），不再给新用户下发历史包
    blocked = client.get("/api/v1/app/release/download")
    assert blocked.status_code == 409 and blocked.json()["udid_state"] == "none"
    # 模拟 UDID 已签发 → 版本库无包 404
    from sfa_web import db as _db

    uid = helpers.user_id("g10a-dl@example.com")
    _db.ex("INSERT INTO sign_requests(user_id, device_id, udid, status, message, created_at,"
           " updated_at) VALUES (?,?,?,?,?,?,?)",
           (uid, 0, "a" * 64, "signed", "ok", _db.now(), _db.now()))
    assert client.get("/api/v1/app/release/download").status_code == 404
    # 写入一个已登记版本包
    from sfa_web import app_release

    hap_bytes = b"PK\x03\x04fake-hap-payload"
    app_release.save_release(filename="sfa-harmony-signed.hap", data=hap_bytes,
                             version_code=1000011, version_name="0.2.10")
    resp = client.get("/api/v1/app/release/download")
    assert resp.status_code == 200
    assert resp.content == hap_bytes
    disposition = resp.headers["content-disposition"]
    assert "xingkong-assistant-v0.2.10.hap" in disposition
    assert "attachment" in disposition


def test_install_bat_in_zip_and_standalone_download(client):
    # 独立下载接口（公开只读）
    resp = client.get("/api/v1/onboarding/install-bat")
    assert resp.status_code == 200
    # Gate 18D：.bat 本体纯 ASCII 无 BOM（中文界面文案统一在 ui-text.txt），
    # 因此接口只校验脚本能力关键字，中文文案从工具包的 ui-text.txt 校验。
    text = resp.content.decode("ascii")
    assert text.startswith("@echo off\r\n")
    for token in ("hdc\\hdc.exe", "*.hap", "list targets", "install -r",
                  "com.mozuiapp.sfa", "curl.exe", "helper-config.txt",
                  "/api/v1/install-helper/submit-udid", "Get-FileHash -Algorithm SHA256"):
        assert token in text, f"一键安装脚本缺少 {token}"
    assert "sfat_" not in text and "SFA_FRP_TOKEN" not in text
    # udid-helper.zip 内一并打包
    zip_resp = client.get("/api/v1/tools/udid-helper.zip")
    archive = zipfile.ZipFile(io.BytesIO(zip_resp.content))
    names = set(archive.namelist())
    assert udid_helper.INSTALL_BAT_NAME in names
    assert "获取手机UDID.bat" in names and "使用说明.txt" in names
    bat = archive.read(udid_helper.INSTALL_BAT_NAME).decode("ascii")
    assert "install -r" in bat and "list targets" in bat
    ui_text = archive.read(udid_helper.UI_TEXT_NAME).decode("utf-8")
    for token in ("USB 数据线", "始终信任", "撤销 USB 调试授权", "星空助手", "接入码"):
        assert token in ui_text, f"一键安装文案缺少 {token}"
    readme = archive.read("使用说明.txt").decode("utf-8-sig")
    assert "一键安装星空助手.bat" in readme


def test_onboarding_restructured_and_preflight_migrated(client, helpers):
    _register(client, helpers, "g10a-onb@example.com")
    html = client.get("/app/onboarding").text
    # Gate 10C：顶部准备条 3 徽标 + 双通道切换 + 通道 A 三步 + 底部体检
    assert 'id="onboardingPrep"' in html
    for token in ("USB 数据线", "开启无线调试", "关闭锁屏密码",
                  'data-channel-tab="app"', 'data-channel-tab="frp"',
                  'id="channelAPanel"', 'id="channelBPanel"',
                  'id="btnUdidZip"', 'href="/api/v1/tools/udid-helper.zip"',
                  'id="btnHapDownload"', 'href="/api/v1/app/release/download"',
                  'id="btnBatDownload"', 'href="/api/v1/onboarding/install-bat"',
                  'id="panelPreflight"', 'id="btn-preflight"',
                  'id="preflight-logs"', 'id="preflight-badge"',
                  'id="preflight-remind"'):
        assert token in html, f"向导页缺少 {token}"
    # Gate 11A：体检卡片已删除「前往自动种植」按钮
    assert 'id="btnToFarm"' not in html and "前往自动种植</a>" not in html
    # 二维码迁入向导步骤 3
    assert 'id="bindQrBox"' in html and 'class="qr-plate"' in html
    # Gate 18A：旧识别页已退役（/app/recognition 重定向），体检只在连接向导
    rec = client.get("/app/recognition", follow_redirects=False)
    assert rec.status_code == 303 and rec.headers["location"] == "/app/farm"
    samples_tpl = _text(ROOT / "sfa_web" / "templates" / "_settings_samples.html")
    assert 'id="btn-preflight"' not in samples_tpl and 'id="preflight-logs"' not in samples_tpl
    assert 'id="panelPreflight"' not in samples_tpl
    # 脚本：体检逻辑在 onboarding.js，旧 recognition.js 已移除
    onb_js = _static("onboarding.js")
    for token in ("/api/v1/recognition/preflight", "btn-preflight", "preflight-badge",
                  "/api/v1/app/release/latest", "/api/v1/onboarding/status",
                  "btnHapDownload"):
        assert token in onb_js, f"onboarding.js 缺少 {token}"
    assert not (ROOT / "sfa_web" / "static" / "recognition.js").exists()
    samples_js = _static("samples.js")
    assert "preflight" not in samples_js


# ================================================================ 5) 49 秒绝对时间戳修复
class _Device:
    instances: list = []

    def __init__(self, *args, **kwargs):
        self.stop = kwargs.get("stop")
        self.screen_size = (1280, 2832)
        self.device = "127.0.0.1:10002"
        self.calls: list[tuple] = []
        self.closed = False
        _Device.instances.append(self)

    def connect(self):
        return "127.0.0.1:10002"

    def command(self, *args, **kwargs):
        self.calls.append(tuple(args))
        if self.closed or (self.stop is not None and self.stop.is_set()):
            raise InterruptedError("停止")
        return "ok"

    def close(self):
        self.closed = True

    def page_positions(self, _page):
        return None


class _Runner:
    def __init__(self, *args, **kwargs):
        self.data = Path(args[2])
        self.stop = args[6]
        self.log = args[7]
        self.vision = SimpleNamespace(seedbar_positions=None)
        self.observed_maturity_at = None
        self.maturity_placeholder = False
        self.pending_phase = None


def _install_runner(monkeypatch, *, cycle, next_check, orders_cls=None, options=None):
    class _Awake:
        def configure(self, enabled, interval):
            pass

        def stop(self):
            pass

    fake_awake = SimpleNamespace(acquire=lambda *a, **k: _Awake(), release=lambda *a: None)

    class _Orders:
        def __init__(self, runner, assets, publish, *, scroll_speed=500):
            self.due = 0.0
            self.order_deadlines = []

        def next_deadline_in(self):
            return None

        def step(self, image=None, started=None, *, manual=False, can_submit=lambda: True):
            return True

    fake_farm = SimpleNamespace(
        FarmRunner=_Runner, PHASE_LABELS={},
        STAR_BUNDLE="com.atomicservice.6917586830203553346",
        run_scheduled_cycle=cycle,
        runner_next_check_seconds=next_check,
    )

    def load(name):
        if name == "farm":
            return fake_farm
        if name == "screen_awake":
            return fake_awake
        if name == "garden_orders":
            return SimpleNamespace(GardenOrders=orders_cls or _Orders)
        raise AssertionError(name)

    monkeypatch.setattr(runner_module.core, "load", load)
    monkeypatch.setattr(TaskManager, "_device_module",
                        lambda self: SimpleNamespace(Device=_Device))
    monkeypatch.setattr(TaskManager, "_farm_options", lambda self, _uid: dict(options or {}))
    monkeypatch.setattr(TaskManager, "_tunnel_address", lambda self, _uid: "127.0.0.1:10002")
    _Device.instances.clear()


def test_stay_awake_recomputes_remaining_from_absolute_timestamp(tmp_path, monkeypatch):
    """49 秒 Bug：delay=60 是订单巡检前算出的相对值，巡检耗时后必须按绝对时间戳重算。"""
    waited: list[float] = []

    def cycle(runner):
        # 订单巡检耗时 49 秒：observed 原本只剩 60 秒，现在只剩 11 秒
        runner.observed_maturity_at = time.time() + 11
        return 0, 0

    _install_runner(monkeypatch, cycle=cycle, next_check=lambda r, p: 60,
                    options={"auto_recover": True, "close_star_after_planting": True})
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.01)

    def fake_enter_wait(self, seconds, **kwargs):
        waited.append(seconds)

    from sfa_web.adapter import power as power_module

    monkeypatch.setattr(power_module.PowerManager, "enter_wait", fake_enter_wait)
    session = TaskSession(user_id=601, data_dir=tmp_path)
    threading.Timer(0.2, session.stop.set).start()
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    # 按绝对时间戳重算为 11 秒，而不是旧的 60 秒
    assert "仅剩 11 秒" in logs or "仅剩 10 秒" in logs, logs
    assert "仅剩 60 秒" not in logs
    assert waited == []
    assert session.wake_at == 0, "任务结束后 wake_at 必须清零"


def test_absolute_timestamp_elapsed_triggers_immediate_harvest(tmp_path, monkeypatch):
    """订单巡检耗时把剩余时间吃光：remaining ≤ 0 立即进入收割，不再空等。"""
    events = {"n": 0}

    def cycle(runner):
        events["n"] += 1
        if events["n"] == 1:
            # 第一轮后把成熟时间设为已过去（模拟订单巡检耗时 70 秒 > 60 秒）
            runner.observed_maturity_at = time.time() - 5
            return 0, 0
        runner.stop.set()
        return 0, 0

    _install_runner(monkeypatch, cycle=cycle, next_check=lambda r, p: 60,
                    options={"auto_recover": True, "close_star_after_planting": True})
    monkeypatch.setattr(runner_module, "ORDER_POLL_SECONDS", 0.01)
    session = TaskSession(user_id=602, data_dir=tmp_path)
    threading.Timer(2.0, session.stop.set).start()
    TaskManager(data_root=tmp_path)._run(session, {"address": "127.0.0.1:10002"})
    logs = "\n".join(line["text"] for line in session.tail(0)["lines"])
    assert "倒计时已到点" in logs and "立即进入收割" in logs, logs
    assert "保持亮屏，约" not in logs
    assert events["n"] >= 2, "剩余 ≤ 0 必须立即进入下一轮收割"


# ================================================================ 6) 手册同步
def test_manual_06_and_04_synced_for_gate10a():
    doc6 = _text(ROOT / "docs" / "manual" / "06-新手向导与备用接入.md")
    for token in ("Gate 10A", "/api/v1/app/release/download", "一键安装星空助手.bat",
                  "install-bat", "新设备体检", "始终信任", "xingkong-assistant"):
        assert token in doc6, f"手册 06 缺少 {token}"
    doc4 = _text(ROOT / "docs" / "manual" / "04-识别与定位管理.md")
    for token in ("Gate 10A", "新设备体检", "/app/onboarding"):
        assert token in doc4, f"手册 04 缺少 {token}"
