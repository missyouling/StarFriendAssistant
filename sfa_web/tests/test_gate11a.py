"""Gate 11A：Web 隧道状态数据源根治 + 阶段汉化 + 通道 A UDID 状态机门禁 +
悬停引导与全站二次确认打磨。

覆盖：
  1. Web / App 共享权威在线判定：device_online() 优先 TCP 探测，瞬断回退设备心跳
     （HEARTBEAT_ONLINE_SECONDS）与 frps 插件登录（FRP_LOGIN_ONLINE_SECONDS）；
     线上「Web 未启动 / 在线人数 0 / 本次时长 00:00:00」根因回归；
  2. 本次在线时长 = now - 会话起点（session_start），离线归 0，在线持续累加；
  3. 阶段中文化：metrics.phase_label / task.phase_label 全中文，前端不露英文枚举；
  4. farm.js 矛盾红字消除：运行中/期望运行且隧道离线 → 柔和橙色自动续种提示；
  5. 通道 A UDID 状态机门禁：未提交/等待签发/签发中禁止下载 .hap（409），
     已签发或命中 SFA_UDID_WHITELIST 才放行；向导页 3 项准备气泡 + 无「前往自动种植」；
  6. 全站危险操作二次确认：统一 #sfaConfirmModal / SfaConfirm（解绑、切通道、停止种植、
     推送升级、撤销邀请码、清空日志、退出登录），零 window.confirm / onclick / 内联脚本；
  7. 底部免责声明统一页内弹窗；顶栏退出图标红色。
"""
from __future__ import annotations

import re
from pathlib import Path

from sfa_web import agc_signing, db, phases, tunnel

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


# ================================================================ 1) 权威在线数据源
def test_device_online_falls_back_to_heartbeat_when_probe_fails(env, monkeypatch):
    """根因回归：TCP 探测瞬断时，设备令牌心跳（/link/ping）仍判定在线，Web 与 App 同步。"""
    user_id = db.ex("INSERT INTO users(email, created_at) VALUES ('g11a-hb@example.com', 0)")
    device = tunnel.allocate_port(user_id)
    monkeypatch.setattr(tunnel, "online", lambda port: False)
    assert tunnel.device_online(device) is False
    # 设备令牌心跳到达 → 记为存活信号
    tunnel.mark_heartbeat(device["id"], "api")
    fresh = db.q1("SELECT * FROM devices WHERE id = ?", (device["id"],))
    assert tunnel.device_online(fresh) is True
    status = tunnel.link_status(user_id)
    assert status["online"] is True and status["state"] == "online"
    # 心跳过期后恢复离线
    db.set_setting(f"hb_seen_{device['id']}", str(db.now() - tunnel.HEARTBEAT_ONLINE_SECONDS - 5))
    assert tunnel.device_online(fresh) is False


def test_device_online_accepts_recent_frp_plugin_login(env, monkeypatch):
    user_id = db.ex("INSERT INTO users(email, created_at) VALUES ('g11a-frp@example.com', 0)")
    device = tunnel.allocate_port(user_id)
    monkeypatch.setattr(tunnel, "online", lambda port: False)
    tunnel.mark_heartbeat(device["id"], "frp")
    fresh = db.q1("SELECT * FROM devices WHERE id = ?", (device["id"],))
    assert tunnel.device_online(fresh) is True


def test_metrics_web_and_app_share_online_and_session_seconds(client, helpers, monkeypatch):
    """Web metrics 与 App link/status 同一真相源：在线人数 1、本次时长累加、离线归 0。"""
    token = _register(client, helpers, "g11a-metrics@example.com", bind=True)
    headers = {"Authorization": f"Bearer {token}"}
    user_id = helpers.user_id("g11a-metrics@example.com")
    device = tunnel.device_for(user_id)
    monkeypatch.setattr(tunnel, "online", lambda port: False)
    # 模拟会话 100 秒前开始且设备刚心跳过（探测瞬断但实际在线）
    now = db.now()
    db.set_setting(f"session_start_{device['id']}", str(now - 100))
    db.set_setting(f"down_base_{device['id']}", str(int(device["total_down_bytes"] or 0)))
    client.post("/api/v1/link/ping", headers=headers,
                json={"online_seconds": 5, "down_bytes": 1024})
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["tunnel_online"] is True
    assert body["online_devices"] == 1
    assert body["session_online_seconds"] >= 99, (
        f"本次时长应按会话起点累加，实际 {body['session_online_seconds']}")
    assert body["session_down_bytes"] >= 1024
    # App 端 link/status 同源
    status = client.get("/api/v1/link/status", headers=headers).json()
    assert status["online"] is True and status["state"] == "online"
    # 离线（心跳过期 + 探测失败）→ 在线人数 0、本次时长归 0
    db.set_setting(f"hb_seen_{device['id']}", str(now - tunnel.HEARTBEAT_ONLINE_SECONDS - 10))
    db.set_setting(f"frp_login_{device['id']}", "")
    off = client.get("/api/v1/metrics", headers=headers).json()
    assert off["tunnel_online"] is False and off["online_devices"] == 0
    assert off["session_online_seconds"] == 0


def test_status_page_renders_online_from_shared_source(client, helpers, monkeypatch):
    _register(client, helpers, "g11a-page@example.com", bind=True)
    user_id = helpers.user_id("g11a-page@example.com")
    device = tunnel.device_for(user_id)
    monkeypatch.setattr(tunnel, "online", lambda port: False)
    tunnel.mark_heartbeat(device["id"], "api")
    client.cookies.clear()
    code = helpers.code(client, "g11a-page@example.com", "login")
    client.post("/login", data={"email": "g11a-page@example.com", "code": code},
                follow_redirects=False)
    html = client.get("/app/status").text
    assert 'id="stateTitle">隧道在线<' in html
    assert 'id="stateLocal">运行中<' in html
    assert 'id="stateLocal">未启动<' not in html


# ================================================================ 2) 阶段中文化
def test_phase_label_maps_all_english_enums_to_chinese():
    expected = {
        "idle": "空闲", "starting": "启动中", "preparing": "检查画面",
        "inspecting": "识别地块", "harvesting": "收获中", "planting": "播种中",
        "ordering": "清点订单", "waiting": "等待唤醒", "recovering": "自愈恢复",
        "stopping": "停止中", "stopped": "已停止", "waking": "正在唤醒",
        "orders": "清点订单", "inspect": "识别地块",
    }
    for key, zh in expected.items():
        assert phases.phase_label(key) == zh, f"{key} 应映射为 {zh}"
    # 已含中文的阶段标签原样返回
    assert phases.phase_label("检查本批状态") == "检查本批状态"
    assert phases.phase_label("排队中（前方 1 位）") == "排队中（前方 1 位）"
    # 空值与未知英文值不露出英文
    assert phases.phase_label("") == ""
    assert phases.phase_label("weird_stage", "处理中") == "处理中"


def test_metrics_and_task_expose_chinese_phase_label(client, helpers):
    token = _register(client, helpers, "g11a-phase@example.com", bind=True)
    headers = {"Authorization": f"Bearer {token}"}
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["phase_label"] == "空闲"
    task = client.get("/api/v1/task", headers=headers).json()["task"]
    assert task["phase_label"] == "空闲"
    # 前端 monitor.js / logs.js 消费 phase_label 且带中文映射，不直接输出英文
    monitor = _static("monitor.js")
    assert "phase_label" in monitor and "等待唤醒" in monitor and "识别地块" in monitor
    logs = _static("logs.js")
    assert "phase_label" in logs and "等待唤醒" in logs
    assert "t.phase || 'idle'" not in logs


# ================================================================ 3) 种植页矛盾红字
def test_farm_js_never_shows_offline_when_running_and_online():
    js = _static("farm.js")
    # 运行中/期望运行且隧道离线 → 柔和橙色自动续种提示；未运行且离线才提示去状态页
    assert "隧道暂时离线，恢复后将自动续种" in js
    assert "if (isRunning || d.desired_running)" in js
    block = js[js.index("if (!tunnelOnline) {"):js.index("var action = d.current_action")]
    assert "隧道暂时离线" in block and "请先在「服务状态」页确认在线" in block
    # 停止种植二次确认
    assert "window.SfaConfirm.open" in js
    assert "关闭自动续种" in js and "确认停止" in js


# ================================================================ 4) 通道 A UDID 状态机门禁
def test_udid_state_machine_blocks_download_until_signed_or_whitelisted(env, client, helpers):
    from sfa_web import app_release

    token = _register(client, helpers, "g11a-udid@example.com", bind=True)
    headers = {"Authorization": f"Bearer {token}"}
    user_id = helpers.user_id("g11a-udid@example.com")
    app_release.save_release(filename="sfa-harmony-signed.hap", data=b"PK\x03\x04hap",
                             version_code=1000015, version_name="0.2.14")
    # 1) 未提交 UDID → 409 none
    ready, state, _ = agc_signing.download_ready(user_id)
    assert ready is False and state == "none"
    blocked = client.get("/api/v1/app/release/download", headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["udid_state"] == "none"
    assert "提交 64 位 UDID" in blocked.json()["msg"]
    # 2) 提交 UDID（未配置 AGC 凭证 → queued_manual 等待管理员签发）→ 仍禁止下载
    udid = "d" * 64
    submit = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": udid})
    assert submit.status_code == 200 and submit.json()["status"] == "queued_manual"
    blocked2 = client.get("/api/v1/app/release/download", headers=headers)
    assert blocked2.status_code == 409 and blocked2.json()["udid_state"] == "queued_manual"
    assert "等待管理员" in blocked2.json()["msg"]
    # 3) 签发中 → 仍禁止
    db.ex("UPDATE sign_requests SET status = 'signing' WHERE user_id = ?", (user_id,))
    blocked3 = client.get("/api/v1/app/release/download", headers=headers)
    assert blocked3.status_code == 409 and blocked3.json()["udid_state"] == "signing"
    # 4) 已签发 → 放行
    db.ex("UPDATE sign_requests SET status = 'signed' WHERE user_id = ?", (user_id,))
    ok = client.get("/api/v1/app/release/download", headers=headers)
    assert ok.status_code == 200 and ok.content == b"PK\x03\x04hap"


def test_udid_whitelist_allows_download_without_signing(env, client, helpers, monkeypatch):
    from sfa_web import app_release, config

    token = _register(client, helpers, "g11a-white@example.com", bind=True)
    headers = {"Authorization": f"Bearer {token}"}
    udid = "e" * 64
    monkeypatch.setenv("SFA_UDID_WHITELIST", udid)
    config.configure()
    app_release.save_release(filename="sfa-harmony-signed.hap", data=b"PK\x03\x04hap",
                             version_code=1000015, version_name="0.2.14")
    client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": udid})
    resp = client.get("/api/v1/app/release/download", headers=headers)
    assert resp.status_code == 200


def test_onboarding_udid_state_machine_markup_and_no_to_farm(client, helpers):
    _register(client, helpers, "g11a-onb@example.com")
    html = client.get("/app/onboarding").text
    # 状态机 DOM：默认未提交 → 下载行隐藏 + 门禁说明可见
    assert 'id="udidStatus"' in html and 'data-state="none"' in html
    assert 'id="udidBadge"' in html and "未提交" in html
    assert 'id="downloadRow" hidden' in html
    assert 'id="udidGateNote"' in html and "提交 64 位 UDID 后生成专属安装包" in html
    assert 'id="udidGateNote" hidden' in html
    assert 'id="signSteps" hidden' in html
    assert 'id="btnHapDownload"' in html and "下载专属安装包（.hap）" in html
    # 3 项准备悬停气泡
    for tip in ('data-prep-tip="usb"', 'data-prep-tip="debug"', 'data-prep-tip="lock"',
                'id="prepTipUsb"', 'id="prepTipDebug"', 'id="prepTipLock"',
                "第 1 步 · 开启 USB 调试并连接数据线", "第 2 步 · 开启无线调试", "第 3 步 · 关闭锁屏密码"):
        assert tip in html, f"向导页缺少准备气泡 {tip}"
    # 体检提醒 + 删除前往自动种植
    assert 'id="preflight-remind"' in html
    assert "请先在手机上打开「鸿蒙星空」元服务并保持在前台画面，再开始体检" in html
    assert 'id="btnToFarm"' not in html and "前往自动种植" not in html
    # 无内联脚本 / onclick
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    assert "onclick=" not in html


def test_agc_credentials_list_is_documented():
    """交付说明：AGC 全自动签发还差的 5 项 .env 变量。"""
    creds = agc_signing.credentials()
    assert set(creds) == {"client_id", "client_secret", "app_id", "profile_id", "resign_cmd"}
    src = _text(ROOT / "sfa_web" / "agc_signing.py")
    for env_name in ("AGC_CLIENT_ID", "AGC_CLIENT_SECRET", "AGC_APP_ID",
                     "AGC_PROFILE_ID", "AGC_RESIGN_CMD"):
        assert env_name in src


# ================================================================ 5) 全站危险操作确认弹窗
def test_global_confirm_modal_and_dangerous_actions_wired(client, helpers):
    _register(client, helpers, "g11a-confirm@example.com", bind=True)
    base = _template("base.html")
    for token in ('id="sfaConfirmModal"', 'id="sfaConfirmTitle"', 'id="sfaConfirmText"',
                  'id="sfaConfirmOk"', 'id="sfaConfirmCancel"', 'id="sfaConfirmClose"',
                  "/static/site-ui.js?v=", 'id="logoutForm" data-confirm-logout',
                  'class="icon-btn danger-icon"'):
        assert token in base, f"base.html 缺少 {token}"
    assert "确认退出当前账号？" in _static("site-ui.js")
    js = _static("site-ui.js")
    for token in ("window.SfaConfirm", "sfaConfirmModal", "btnDisclaimerFooter",
                  "siteDisclaimerModal", "data-confirm-logout", "确认退出当前账号？",
                  "data-open-disclaimer"):
        assert token in js, f"site-ui.js 缺少 {token}"
    # 全站零 window.confirm / window.alert / onclick
    for name in ("onboarding.js", "farm.js", "logs.js", "settings.js", "release.js",
                 "site-ui.js", "monitor.js", "connect.js"):
        body = _static(name)
        assert "window.confirm" not in body and "window.alert" not in body, (
            f"{name} 仍用原生确认框")
    for name in ("base.html", "status.html", "farm.html", "logs.html", "settings.html",
                 "onboarding.html"):
        assert "onclick=" not in _template(name), f"{name} 存在内联 onclick"
    # 各危险操作接入统一确认
    assert "window.SfaConfirm.open" in _static("farm.js")          # 停止种植
    assert "window.SfaConfirm.open" in _static("onboarding.js")    # 切通道 / 重置凭证 / 体检
    assert "window.SfaConfirm.open" in _static("release.js")       # 推送升级
    assert "window.SfaConfirm.open" in _static("invites.js")       # 撤销邀请码（Gate 17A 迁至独立页）
    assert "window.SfaConfirm.open" in _static("logs.js")          # 清空日志
    # 解绑仍走 data-confirm-unbind + 统一弹窗
    assert "data-confirm-unbind" in _template("status.html")
    assert "data-confirm-unbind" in _template("onboarding.html")


def test_footer_disclaimer_opens_modal_not_redirect(client, helpers):
    _register(client, helpers, "g11a-foot@example.com", bind=True)
    html = client.get("/app/status").text
    assert 'id="btnDisclaimerFooter"' in html
    assert 'id="siteDisclaimerModal"' in html
    assert 'href="/disclaimer"' not in html.split('class="site-foot"')[1].split("</footer>")[0]
    # 弹窗内含完整 7 条声明与上游仓库链接
    modal = html[html.index('id="siteDisclaimerModal"'):]
    for token in ("高权限远程控制", "仅限本人合法持有设备", "云端视觉模型", "硬件损耗",
                  "免费公益", "第三方应用规则", "开源致谢",
                  "https://github.com/weiv123/StarFriendAssistant"):
        assert token in modal, f"免责声明弹窗缺少 {token}"
    css = _static("app.css")
    for cls in (".icon-btn.danger-icon", ".prep-tip", ".prep-chip-wrap", ".udid-status",
                ".sign-steps", ".preflight-remind", ".modal-legal", ".confirm-text"):
        assert cls in css, f"app.css 缺少 {cls}"


def test_logout_requires_confirm_and_red_icon(client, helpers):
    _register(client, helpers, "g11a-logout@example.com", bind=True)
    html = client.get("/app/status").text
    topbar = html[html.index('<header class="topbar">'):html.index("</header>")]
    assert 'id="logoutBtn"' in topbar and "danger-icon" in topbar
    assert "data-confirm-logout" in topbar
    js = _static("site-ui.js")
    block = js[js.index("logoutForm.addEventListener"):js.index("底部免责声明弹窗")]
    assert "ev.preventDefault()" in block and "logoutForm.dataset.confirmed = '1'" in block
