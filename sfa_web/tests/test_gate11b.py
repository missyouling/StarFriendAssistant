"""Gate 11B：Web 全站细节抛光 + 活泼双模板邮件 + 自动日夜主题 + 自定义作物核查 + 仓库清理。

覆盖：
  1. 认证门面：/login 与 /register 同页无刷新切换（共用外壳 + pushState）；
     注册态「获取验证码」默认 disabled，勾选免责声明后激活、取消勾选重新禁用；
  2. 邮件双模板：注册（欢迎加入星空花园）与登录（欢迎回到星空花园）HTML+纯文本文案不同，
     醒目 6 位验证码卡片 + 风险提示 + 免责声明链接；
  3. 服务状态页未连隧道空态：-- 与空画布（HTML 初始 + monitor.js 空态逻辑）；
     未绑定时隐藏「解除绑定」；通道 B 远程升级「不适用」；未绑定不残留升级完成文案；
  4. 自动种植自定义作物：输入框不再被置灰；先输入名称再采集的提示与校验；
  5. 识别页未连隧道友好提示（拦截 tconn 技术报错）；
  6. 日志页顶栏瘦身：中文阶段徽标、删除时区/行数文案、纯图标暂停按钮；
  7. 三态主题：orbital / daylight / auto（后端校验 + theme_for 日夜换算 + 顶栏三态循环 +
     设置页第三张卡片 + 保存胶囊瞬时提示 + 去重未使用文案 + frp 保活禁用 + 调试连接 ? 气泡）；
  8. 全站 ? 即时气泡（site-ui.js 无 title 延迟）；清理上游无用文件 + README 重写。
"""
from __future__ import annotations

import re
from pathlib import Path

from sfa_web import mailer, user_settings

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


def _make_admin(email: str) -> None:
    from sfa_web import db

    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


# ================================================================ 1) 认证门面同页切换 + 先勾后发码
def test_login_register_share_single_shell_for_in_page_switch(client):
    login_html = client.get("/login").text
    reg_html = client.get("/register").text
    # 两个路由都渲染同一套外壳：同时包含登录与注册两个面板
    for html in (login_html, reg_html):
        assert 'id="authCard"' in html and 'data-auth-mode=' in html
        assert 'data-auth-panel="login"' in html and 'data-auth-panel="register"' in html
        assert 'data-auth-tab="login"' in html and 'data-auth-tab="register"' in html
        assert "/static/cosmos.js?v=" in html and "/static/auth.js?v=" in html
        # 2K 背景只加载一次
        assert html.count("auth_bg_2k.webp") == 1
    # 当前态区分：/login 显示登录面板，/register 显示注册面板
    assert 'data-auth-mode="login"' in login_html
    assert 'data-auth-mode="register"' in reg_html
    # 同页切换：auth.js 使用 history.pushState，不整页重载
    js = _static("auth.js")
    for token in ("history.pushState", "popstate", "data-auth-panel", "data-auth-tab",
                  "switchMode", "preventDefault()"):
        assert token in js, f"auth.js 缺少同页切换逻辑 {token}"
    # 仍保持零内联脚本 / 零 onclick / 零外部 CDN
    for name in ("_auth_shell.html", "login.html", "register.html"):
        body = _template(name)
        assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body) == []
        assert "onclick=" not in body
        assert re.findall(r'(?:src|href)="(https?://[^"]+)"', body) == []


def test_register_code_button_disabled_until_disclaimer_checked(client):
    html = client.get("/register").text
    btn = re.search(r'<button[^>]*id="registerCodeBtn"[^>]*>', html).group(0)
    assert "disabled" in btn, "注册态获取验证码按钮必须默认禁用"
    assert 'data-purpose="register"' in btn
    # 登录面板的获取验证码按钮不默认禁用
    login_btn = re.search(r'<button[^>]*id="loginCodeBtn"[^>]*>', html).group(0)
    assert "disabled" not in login_btn
    # 勾选免责声明立即激活、取消勾选重新禁用
    js = _static("auth.js")
    for token in ("syncRegisterGate", "agreeBox.checked", "registerCodeBtn",
                  "agreeBox.addEventListener('change'", "codeBtn.disabled = false",
                  "codeBtn.disabled = true", "btnDisclaimerAgree"):
        assert token in js, f"auth.js 缺少先勾后发码逻辑 {token}"


def test_disclaimer_modal_agree_enables_register_code_button(client):
    html = client.get("/register").text
    assert 'id="btnDisclaimerAgree"' in html and "我已阅读并同意" in html
    # 弹窗同意按钮会勾选 agreeBox 并触发 syncRegisterGate
    js = _static("auth.js")
    block = js[js.index("btnDisclaimerAgree"):js.index("donateOpen")]
    assert "agreeBox.checked = true" in block and "syncRegisterGate()" in block


# ================================================================ 2) 双模板邮件
def test_mail_templates_differ_between_register_and_login():
    reg_html = mailer.render_code_html("123456", "register", 10,
                                       "https://sky.example.com/disclaimer", "星空助手")
    login_html = mailer.render_code_html("123456", "login", 10,
                                         "https://sky.example.com/disclaimer", "星空助手")
    reg_text = mailer.render_code_text("123456", "register", 10,
                                       "https://sky.example.com/disclaimer", "星空助手")
    login_text = mailer.render_code_text("123456", "login", 10,
                                         "https://sky.example.com/disclaimer", "星空助手")
    # 场景区分：注册活泼游戏风 / 登录轻松快捷风
    assert "欢迎加入星空花园" in reg_html and "欢迎加入星空花园" in reg_text
    assert "欢迎回到星空花园" in login_html and "欢迎回到星空花园" in login_text
    assert "欢迎加入星空花园" not in login_html and "欢迎加入星空花园" not in login_text
    assert reg_html != login_html
    # 验证码醒目展示：大号加粗等宽数字卡片
    for html in (reg_html, login_html):
        assert "123456" in html
        assert "font-size:40px" in html and "font-weight:800" in html
        assert "letter-spacing:.22em" in html
        assert "风险提示" in html and "免责声明" in html
        assert "https://sky.example.com/disclaimer" in html
    # 纯文本 fallback 同样区分场景并保留验证码与风险提示
    for text in (reg_text, login_text):
        assert "123456" in text and "风险提示" in text and "/disclaimer" in text


def test_send_code_uses_html_template_and_keeps_plain_fallback(env, monkeypatch):
    delivered: list[dict] = []

    def fake_send(email, subject, body, html=""):
        delivered.append({"email": email, "subject": subject, "body": body, "html": html})

    monkeypatch.setattr(mailer, "send", fake_send)
    mailer.send_code("u@example.com", "654321", "register")
    mailer.send_code("u@example.com", "654321", "login")
    assert len(delivered) == 2
    reg, login = delivered
    assert "注册验证码" in reg["subject"] and "登录验证码" in login["subject"]
    assert "欢迎加入星空花园" in reg["html"] and "欢迎回到星空花园" in login["html"]
    assert reg["html"] != login["html"]
    assert "654321" in reg["body"] and "654321" in login["body"]
    # 邮件为 multipart/alternative（纯文本 fallback + HTML）
    source = _text(ROOT / "sfa_web" / "mailer.py")
    assert "MIMEMultipart(\"alternative\")" in source
    assert 'MIMEText(body, "plain", "utf-8")' in source
    assert 'MIMEText(html, "html", "utf-8")' in source


# ================================================================ 3) 状态页空态与状态显隐
def test_status_page_offline_monitor_is_empty_state(client, helpers):
    helpers.register(client, "g11b-unbound@example.com")
    html = client.get("/app/status").text
    assert 'id="monitorPanel" data-online="0"' in html
    # 未连隧道：所有监测值为 --，不显示 0.0 MB / 00:00:00 / 100.0%
    for empty in ('id="monSessionValue">--<', 'id="monTotal">--<',
                  'id="monDown">--<', 'id="cfCpuValue">--<', 'id="monCpuLegend">--%<',
                  'id="hbRtt">RTT -- ms<', 'id="hbUptime">在线率 --%<',
                  'id="monSession">本次时长 --<'):
        assert empty in html, f"未连隧道状态页缺少空态 {empty}"
    down = re.search(r'<span[^>]*id="monSessionDown"[^>]*>([^<]*)</span>', html).group(1)
    assert down == "--", f"下行流量空态应为 --，实际 {down!r}"
    assert 'id="monMem">0.0 MB<' not in html
    assert 'id="monSessionValue">00:00:00<' not in html
    assert "在线率 100.0%" not in html
    # monitor.js：离线清空画布 + 空态赋值
    js = _static("monitor.js")
    for token in ("paintOffline", "clearCanvas", "tunnel_online === true",
                  "data-online", "本次时长 --", "在线率 --%", "隧道未连接，连接后将展示实时监测数据"):
        assert token in js, f"monitor.js 缺少空态逻辑 {token}"


def test_status_page_hides_unbind_when_unbound_and_release_card_state(client, helpers):
    helpers.register(client, "g11b-status-unbound@example.com")
    html = client.get("/app/status").text
    # 未绑定：解除绑定按钮隐藏
    form = re.search(r'<form[^>]*id="unbindForm"[^>]*>', html).group(0)
    assert "hidden" in form, "未绑定时必须隐藏解除绑定按钮"
    assert 'id="clientReleasePanel" data-bound="0"' in html
    # 已绑定：解除绑定按钮可见
    _register(client, helpers, "g11b-status-bound@example.com", bind=True)
    bound_html = client.get("/app/status").text
    form2 = re.search(r'<form[^>]*id="unbindForm"[^>]*>', bound_html).group(0)
    assert "hidden" not in form2
    assert 'id="clientReleasePanel" data-bound="1"' in bound_html


def test_status_page_frp_channel_release_not_applicable(client, helpers):
    token = _register(client, helpers, "g11b-frp@example.com", bind=True)
    headers = {"Authorization": f"Bearer {token}"}
    # 切到通道 B（frp）：轮换凭证 + active_channel=frp
    toml = client.get("/api/v1/link/frp-toml?local_port=42555&confirm_switch=true",
                      headers=headers)
    assert toml.status_code == 200, toml.text
    # 重新登录网页查看状态页
    client.cookies.clear()
    code = helpers.code(client, "g11b-frp@example.com", "login")
    client.post("/login", data={"email": "g11b-frp@example.com", "code": code},
                follow_redirects=False)
    html = client.get("/app/status").text
    assert 'id="clientReleasePanel"' in html and 'data-channel="frp"' in html
    assert 'id="relBadge">不适用<' in html
    assert "frp助手无需无线推送升级" in html
    # release.js：通道 B 不适用、未绑定不残留升级完成文案
    js = _static("release.js")
    for token in ("paintNotApplicable", "frp助手无需无线推送升级", "paintUnbound",
                  "tunnel_channel", "tunnel_bound", "不适用"):
        assert token in js, f"release.js 缺少通道 B 状态处理 {token}"
    # metrics 暴露 tunnel_bound / tunnel_channel
    body = client.get("/api/v1/metrics").json()
    assert "tunnel_bound" in body and "tunnel_channel" in body
    assert body["tunnel_channel"] == "frp"


# ================================================================ 4) 自动种植自定义作物
def test_farm_custom_crop_input_editable_and_order_hint(client, helpers):
    _register(client, helpers, "g11b-farm@example.com", bind=True)
    # Gate 18A：自定义作物/按作物名采集播种图标迁入设置页「样本与识别」工具箱（管理员专属）
    partial = _template("_settings_samples.html")
    tag = re.search(r'<input[^>]*id="sample-seed-crop"[^>]*>', partial).group(0)
    assert "disabled" not in tag and "作物名" in partial
    assert 'id="btnSampleSeedCapture"' in partial
    js = _static("samples.js")
    assert "sample-seed-crop" in js and "SfaCalibrate.seed(name)" in js
    farm_js = _static("farm.js")
    # Gate 19B：彻底移除「自定义作物」选项与隐藏 custom_name —— 循环作物统一来自样本字典，
    # f-custom 输入框与其可编辑逻辑（syncCustomInput）一并退役
    assert "customLabel" not in farm_js and "co.value = customLabel" not in farm_js
    assert "syncCustomInput" not in farm_js
    assert "$('f-custom').disabled = !isCustom" not in farm_js
    assert "$('f-custom').disabled = (v.crop !== customLabel)" not in farm_js
    cal = _static("calibrate.js")
    assert "请先输入自定义作物名称，再采集播种图标" in cal
    assert "display = customName" in cal
    # Gate 18A：支持按指定作物名采集（覆盖预设或写入 named/crop-<名称>.png）
    assert "cropOverride" in cal


# ================================================================ 5) 识别页未连隧道友好提示
def test_recognition_icons_friendly_message_when_tunnel_offline(env, client, helpers, monkeypatch):
    from sfa_web.routes import recognition

    _register(client, helpers, "g11b-recog@example.com", bind=True)
    from sfa_web import db as _db

    _db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("g11b-recog@example.com",))

    def boom(uid, row):
        raise RuntimeError("tconn 连接隧道失败（已尝试 3 次）：Connect failed")

    monkeypatch.setattr(recognition, "_open_device", boom)
    body = client.get("/api/v1/recognition/icons").json()
    assert body["ok"] is True and body["device_connected"] is False
    assert body["tunnel_offline"] is True
    assert body["warning"] == recognition.TUNNEL_OFFLINE_MESSAGE
    assert body["friendly_message"] == (
        "当前手机隧道未连接，请先在『连接向导』完成绑定并启动隧道后再读取设备模板")
    assert "tconn" not in body["warning"] and "RuntimeError" not in body["warning"]
    # 非隧道类异常仍保留技术细节
    def other(uid, row):
        raise RuntimeError("未知内部错误")

    monkeypatch.setattr(recognition, "_open_device", other)
    body2 = client.get("/api/v1/recognition/icons").json()
    assert body2["tunnel_offline"] is False
    assert "未知内部错误" in body2["warning"]
    # Gate 18A：旧 recognition.js 已移除，样本字典统一走管理员设置页 samples.js
    assert not (ROOT / "sfa_web" / "static" / "recognition.js").exists()


# ================================================================ 6) 日志页顶栏瘦身
def test_logs_toolbar_slimmed_chinese_badge_and_icon_pause(client, helpers):
    _register(client, helpers, "g11b-logs@example.com", bind=True)
    html = client.get("/app/logs").text
    # 阶段徽标中文、删除时区与行数冗余文案
    assert 'id="log-phase">空闲<' in html
    assert "东八区（UTC+8）" not in html and "最多 500 行" not in html
    assert 'id="log-phase">idle<' not in html
    # 暂停滚动改为纯图标按钮（无文字标签），与复制/清屏图标统一排在右上角
    pause = re.search(r'<button[^>]*id="btn-log-pause"[^>]*>(.*?)</button>', html, re.S).group(0)
    assert "暂停滚动" not in re.sub(r'title="[^"]*"|aria-label="[^"]*"', "", pause)
    assert "<svg" in pause and 'class="icon-btn log-pause-btn"' in pause
    tools = html[html.index('class="log-tools"'):html.index("</div>", html.index('class="log-tools"'))]
    assert tools.index('id="btn-log-pause"') < tools.index('id="btn-log-copy"') < tools.index(
        'id="btn-log-clear"')
    # logs.js：用 aria-pressed 切换暂停/继续图标，不再改文字
    js = _static("logs.js")
    assert "aria-pressed" in js and "继续滚动" in js and "暂停滚动" in js
    assert "this.textContent = paused ? '恢复滚动' : '暂停滚动'" not in js
    css = _static("app.css")
    assert ".log-tools .log-pause-btn" in css and "aria-pressed=\"true\"" in css


# ================================================================ 7) 三态主题与设置页
def test_user_settings_accepts_auto_theme_and_day_night_conversion(client, helpers):
    _register(client, helpers, "g11b-theme@example.com")
    assert user_settings.auto_theme_for_hour(6) == "daylight"
    assert user_settings.auto_theme_for_hour(18) == "daylight"
    assert user_settings.auto_theme_for_hour(19) == "orbital"
    assert user_settings.auto_theme_for_hour(5) == "orbital"
    resp = client.patch("/api/v1/settings/user",
                        json={"theme": "auto", "client_id": "web-t"}).json()
    assert resp["ok"] is True and resp["settings"]["theme"] == "auto"
    uid = helpers.user_id("g11b-theme@example.com")
    assert user_settings.theme_for(uid) in ("orbital", "daylight")
    assert user_settings.theme_pref(uid) == "auto"
    # 非法值仍拒绝
    bad = client.patch("/api/v1/settings/user", json={"theme": "neon"})
    assert bad.status_code == 400
    # 页面注入 data-theme-pref=auto
    page = client.get("/app/status").text
    assert 'data-theme-pref="auto"' in page


def test_topbar_three_state_cycle_and_auto_tick():
    js = _static("topbar.js")
    for token in ("CYCLE = ['daylight', 'orbital', 'auto']", "nextPref", "effectiveTheme",
                  "hour >= 6 && hour < 19", "setInterval(autoTick, 60000)",
                  "data-theme-pref", "自动切换", "星穹温室", "鸿蒙晴昼",
                  "sfa-theme-change", "visibilitychange"):
        assert token in js, f"topbar.js 缺少三态主题逻辑 {token}"
    base = _template("base.html")
    assert "data-theme-pref=" in base
    assert 'class="glyph-auto"' in base and 'class="glyph-auto-half"' in base
    boot = _static("theme-boot.js")
    assert "'auto'" in boot and "hour >= 6 && hour < 19" in boot
    css = _static("app.css")
    assert '[data-theme-pref="auto"]' in css and ".glyph-auto" in css


def test_settings_page_three_theme_cards_status_capsule_and_dedupe(client, helpers):
    _register(client, helpers, "g11b-settings@example.com")
    html = client.get("/app/settings").text
    # Gate 13B：设置页「外观主题」卡片已删除，三态主题仅保留页面右上角切换图标
    assert "外观主题" not in html and 'data-theme-card="orbital"' not in html
    base = _template("base.html")
    assert 'data-theme-toggle' in base and "切换主题" in base
    # 保存状态胶囊平时隐藏（hidden），保存成功后瞬时提示
    status = re.search(r'<span[^>]*id="settingsStatus"[^>]*>', html).group(0)
    assert "hidden" in status
    js = _static("settings.js")
    for token in ("normalizeTheme", "hideStatus", "el.hidden = !text", "已保存 · 修订 ",
                  "fade-out", "flashStatus", "data-theme-card", "auto"):
        assert token in js, f"settings.js 缺少 {token}"
    # 清理重复文案：删除复制按钮右侧灰色「未使用」
    assert 'id="personalInviteStatus"' not in html
    assert "personalInviteStatus" not in js
    css = _static("app.css")
    assert ".settings-status.fade-out" in css
    assert "repeat(3, minmax(0, 1fr))" in css and ".theme-swatch.auto" in css


def test_settings_frp_keepalive_disabled_and_debug_tooltip(client, helpers):
    token = _register(client, helpers, "g11b-frpset@example.com", bind=True)
    headers = {"Authorization": f"Bearer {token}"}
    toml = client.get("/api/v1/link/frp-toml?local_port=42555&confirm_switch=true",
                      headers=headers)
    assert toml.status_code == 200, toml.text
    client.cookies.clear()
    code = helpers.code(client, "g11b-frpset@example.com", "login")
    client.post("/login", data={"email": "g11b-frpset@example.com", "code": code},
                follow_redirects=False)
    html = client.get("/app/settings").text
    assert 'data-channel="frp"' in html
    # Gate 16A：Web 端不再展示 App 专属保活开关（API 字段与 App 同步逻辑保留）
    assert "后台保活与重连" not in html and 'id="u-audio"' not in html
    assert "当前使用 frp助手，请直接在手机端 frp助手内开启自带的长音频或虚拟定位保活开关" not in html
    js = _static("settings.js")
    for token in ("paintUserSummaries", "u-reconnect"):
        assert token in js, f"settings.js 缺少用户设置逻辑 {token}"
    # Gate 14G/17A：冗余 ? 提示已移除；卡片更名为「连接与设备」（归入账号 Tab）
    assert '<h3>连接与设备</h3>' in html
    assert 'class="q"' not in html
    assert "127.0.0.1" in html


def test_q_tooltip_is_instant_without_native_title_delay():
    js = _static("site-ui.js")
    for token in ("q-tip", "mouseover", "mouseout", "focusin", "focusout",
                  "data-tip", "removeAttribute('title')", "placeTip", "hideTip"):
        assert token in js, f"site-ui.js 缺少即时气泡逻辑 {token}"
    # Gate 14G：farm / settings 中与副文案重复的 ? 图标与冗余 data-tip 全部移除
    for name in ("farm.html", "settings.html"):
        body = _template(name)
        assert 'class="q"' not in body, f"{name} 仍存在 ? 图标"
        assert "data-tip" not in body, f"{name} 仍存在冗余 data-tip"
    css = _static("app.css")
    assert ".q-tip" in css and ".q-tip.show" in css


# ================================================================ 8) 清理与 README
def test_upstream_windows_legacy_files_removed():
    for gone in ("app.py", "desktop_ui.py", "desktop_style.py", "desktop_support.py",
                 "desktop_session.py", "farm.py", "farm_board.py", "page_positions.py",
                 "garden_orders.py", "garden_control.py", "friend_harvest.py",
                 "douyin_monitor.py", "extreme_farm.py", "wol_push.py", "wol_control.py",
                 "package.ps1", "start.bat", "version.py", "更新说明.md", "发布版使用说明.txt",
                 "supporters-public.json", "linux_push_sender", "phone_capture", "openspec",
                 "windows"):
        assert not (ROOT / gone).exists(), f"上游废弃文件/目录仍存在：{gone}"
    # 有效资产与目录必须保留
    for keep in ("sfa_web", "sfa_harmony", "tools", "docs/manual",
                 "sfa_web/assets/orders", "sfa_web/assets/farm",
                 "sfa_web/tests/fixtures/garden_caravan.jpg", "deploy/frps.toml.example"):
        assert (ROOT / keep).exists(), f"误删了有效路径 {keep}"
    # farm_core 仍可独立运行（不依赖根目录上游模块）
    assert (ROOT / "sfa_web" / "farm_core" / "farm.py").is_file()


def test_readme_rewritten_for_cloud_architecture():
    readme = _text(ROOT / "README.md")
    # Gate 14I：README 全面重构（与 /about 对齐并核对真实源码）
    for token in ("星空助手", "Web 控制台", "鸿蒙原生", "FRP 助手", "双通道",
                  "期望状态", "并发", "HDC", "白名单", "倒计时", "熄屏省电",
                  "Docker", "docker compose", "SFA_SECRET_KEY", "SFA_PUBLIC_URL",
                  "SFA_FRP_SERVER", "deploy/frps.toml", "httpPlugins",
                  "docker-compose.yml", "Cloudflare Tunnel", "反向代理", "防火墙",
                  "数据持久化", "./data:/data", "weiv123/StarFriendAssistant", "致谢", "免责"):
        assert token in readme, f"README 缺少 {token}"
    # 不再保留原 Windows 桌面版下载与教程描述
    assert "StarFriendAssistant.exe" not in readme
    assert "夸克网盘" not in readme
