"""Gate 9E：设置页三标签彻底重做 + 向日葵图标去黑底重制 + App 同步更名「星空助手」（v0.2.10 / 1000011）。

覆盖：
  1. 图标：Web 纯透明向日葵（512×512 RGBA，四角 alpha=0）；App 半透明白底
     rgba(255,255,255,0.86)（1024×1024 RGBA，四角 alpha≈219）；抠图脚本可复现；
  2. 全局 CSS 去污染：文本输入框严格限定 input:not([type="checkbox"]):not([type="radio"])，
     复选框/单选框不再被拉宽 100%；设置页无大号 H1/副标题，首行为分段胶囊标签栏 +
     自动保存状态胶囊；所有布尔开关为水平设置行 + Toggle Switch；多列表单
     align-items: start 网格与 38px 等高输入框；双主题令牌沿用；
  3. 设置页三标签内容：用户设置三张卡片（调试连接 / 后台保活与重连 / 外观主题双选卡）；
     系统设置三张卡片（视觉模型 API / SMTP 邮件发信 / 注册与并发策略）与 8 个 Toggle；
     邀请码管理生成网格 align-items: start、按钮与输入框顶边对齐、0 = 永久有效在输入框下方；
  4. 鸿蒙 App：versionCode 1000011 / versionName 0.2.10；bundleName 保持 com.mozuiapp.sfa；
     string.json 与 KeepAlive 全部更名「星空助手」，sfa_harmony 内无旧品牌名；
     bridge.go 显式设置 transport.tcpMuxKeepaliveInterval = 15 且有 Go 测试断言；
  5. 手册同步 Gate 9E。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from PIL import Image
from sfa_web import db

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str):
    response, invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    return invite


def _make_admin(email: str) -> None:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


# ================================================================ 1) 图标去黑底重制
def test_web_icon_is_transparent_sunflower():
    path = ROOT / "sfa_web" / "static" / "app_icon.png"
    data = path.read_bytes()
    assert len(data) > 10000
    with Image.open(path) as img:
        assert img.size == (512, 512)
        assert img.mode == "RGBA"
        px = img.convert("RGBA")
        # 四角完全透明（无黑底、无黑框）
        for xy in ((0, 0), (511, 0), (0, 511), (511, 511)):
            assert px.getpixel(xy)[3] == 0, f"Web 图标 {xy} 仍非透明"
        # 主体中心不透明且为暖色（向日葵花瓣/花盘）
        r, g, b, a = px.getpixel((256, 256))
        assert a > 200 and (r + g) > b
        # 透明像素占比 > 40%，说明背景确实被去除
        alpha = px.getchannel("A")
        transparent = sum(1 for v in alpha.get_flattened_data() if v == 0)
        assert transparent / (512 * 512) > 0.40
        # 边缘无大面积黑色毛边：半透明像素中暗像素占比极低
        px_data = list(px.get_flattened_data())
        semi = [p for p in px_data if 10 < p[3] < 245]
        assert semi, "应存在抗锯齿半透明边缘像素"
        dark = [p for p in semi if max(p[0], p[1], p[2]) < 40]
        assert len(dark) / len(semi) < 0.05, "半透明边缘仍残留黑边"


def test_app_icon_is_semi_transparent_white_background():
    paths = [
        HARMONY / "AppScope" / "resources" / "base" / "media" / "app_icon.png",
        HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media" / "app_icon.png",
    ]
    payloads = []
    for path in paths:
        data = path.read_bytes()
        payloads.append(data)
        assert len(data) > 10000
        with Image.open(path) as img:
            assert img.size == (1024, 1024)
            assert img.mode == "RGBA"
            px = img.convert("RGBA")
            for xy in ((0, 0), (1023, 0), (0, 1023), (1023, 1023)):
                r, g, b, a = px.getpixel(xy)
                assert (r, g, b) == (255, 255, 255), f"App 图标 {xy} 应为纯白底"
                assert 200 <= a <= 235, f"App 图标 {xy} 半透明 alpha 应为 ~219，实际 {a}"
            # 中心为向日葵主体（不透明）
            assert px.getpixel((512, 512))[3] == 255
    assert payloads[0] == payloads[1], "AppScope 与 entry 两份 app_icon.png 必须一致"


def test_icon_script_exists_and_reproducible():
    script = ROOT / "tools" / "icon" / "make_sunflower_icon.py"
    assert script.exists()
    src = _text(script)
    for token in ("fit_background", "largest_component", "extract_foreground",
                  "(255, 255, 255, 219)", "sfa_web", "AppScope", "entry",
                  "sfa_web/static/app_icon.png" if False else "app_icon.png"):
        assert token in src, f"抠图脚本缺少 {token}"


# ================================================================ 2) CSS 去污染与设计系统
def test_global_css_no_checkbox_pollution():
    css = _static("app.css")
    # 文本类输入框选择器严格排除 checkbox / radio
    assert 'input:not([type="checkbox"]):not([type="radio"])' in css
    assert 'input[type="text"], input[type="number"]' not in css, \
        "旧的全类型 input 选择器会污染 checkbox，必须移除"
    # 全局规则块内不得再出现裸 input { width: 100% }
    block = css[css.index('input:not([type="checkbox"]):not([type="radio"]), select {'):]
    block = block[:block.index("}")]
    assert "height: 38px" in block and "width: 100%" in block
    # checkbox 自身样式为固定尺寸，不被拉伸
    assert ".toggle input[type=\"checkbox\"]" in css
    toggle_block = css[css.index(".toggle {"):]
    toggle_block = toggle_block[:toggle_block.index("}")]
    assert "width: 46px" in toggle_block and "flex: 0 0 auto" in toggle_block


def test_settings_css_design_system_rules():
    css = _static("app.css")
    # 顶部结构：分段胶囊标签栏 + 自动保存状态胶囊
    for cls in (".settings-bar", ".settings-tabs", ".settings-tab", ".settings-status",
                ".settings-card", ".settings-card-head", ".settings-field",
                ".settings-rows", ".setting-row", ".setting-row-text", ".setting-row-title",
                ".setting-row-desc", ".toggle", ".toggle-track", ".theme-cards",
                ".theme-card", ".theme-swatch", ".settings-action-row", ".invite-create"):
        assert cls in css, f"app.css 缺少 {cls}"
    # Toggle Switch 固定宽度、文字不折行不重叠
    for token in ("width: 46px", "height: 26px", "white-space: nowrap",
                  "text-overflow: ellipsis", "flex: 0 0 auto"):
        assert token in css, f"app.css 缺少 {token}"
    # 多列表单网格 align-items: start；输入框 38px 等高
    grid = css[css.index(".settings-grid {"):]
    grid = grid[:grid.index("}")]
    assert "align-items: start" in grid
    assert "height: 38px" in css
    # 邀请码生成网格同样 align-items: start，按钮顶部对齐输入框
    invite = css[css.index(".invite-create {"):]
    invite = invite[:invite.index("}")]
    assert "align-items: start" in invite
    # 旧设置页样式类彻底移除
    for gone in (".settings-head", ".seg-btn", ".check-line", ".settings-block",
                 ".settings-switches", ".settings-divider"):
        assert gone not in css, f"app.css 仍残留旧设置页样式 {gone}"


# ================================================================ 3) 设置页 HTML 结构
def test_settings_page_top_structure_and_no_big_heading(client, helpers):
    _register(client, helpers, "g9e-user@example.com")
    page = client.get("/app/settings")
    assert page.status_code == 200
    html = page.text
    assert "<h1" not in html
    # 首行为分段胶囊标签栏 + 自动保存状态胶囊（Gate 11B：胶囊平时隐藏，保存成功后瞬时提示），
    # 没有「设置」大标题与副标题
    assert 'class="settings-bar"' in html
    assert 'id="settingsStatus"' in html
    assert "settings-head" not in html
    # 普通用户仅见「账号」一个标签，无系统设置/邀请码
    tabs = re.findall(r'data-settings-tab="([a-z]+)"', html)
    assert tabs == ["account"], tabs
    assert 'id="panelSite"' not in html and 'id="panelInvites"' not in html
    # Gate 17A：账号 Tab 4 张折叠抽屉（账号与安全 / 连接与设备 / 界面显示 / 邮件通知）
    for head in ("账号与安全", "连接与设备", "界面显示", "邮件通知"):
        assert head in html, f"账号 Tab 缺少卡片 {head}"
    assert "后台保活与重连" not in html and "我的专属邀请码" not in html
    # Gate 13B：删除「外观主题」冗余卡片（主题由右上角图标切换）
    assert "外观主题" not in html
    assert 'data-theme-card="orbital"' not in html
    for name in ("account", "debug", "display", "notify"):
        assert f'data-drawer="{name}"' in html, f"账号 Tab 缺少抽屉 {name}"
        assert f'id="{name}Body" hidden' in html, f"{name} 抽屉必须默认折叠"
    # Gate 16A：用户设置 Toggle（自动重连隧道移入调试连接 + 5 邮件通知 + 2 界面显示）
    rows = re.findall(r'<label class="toggle" for="(u-[a-z0-9-]+)"', html)
    assert rows == [
        "u-reconnect",
        "u-show-onboarding", "u-show-manual",
        "u-notify-maintenance",
        "u-notify-task-report", "u-notify-tunnel-offline",
        "u-notify-tunnel-online", "u-notify-task-error",
    ], rows
    assert html.count('class="toggle"') == 8


def test_settings_page_admin_tabs_and_cards(client, helpers):
    _register(client, helpers, "g9e-admin@example.com")
    _make_admin("g9e-admin@example.com")
    html = client.get("/app/settings").text
    # Gate 17A：5 个一级 Tab（账号 / 站点 / 能力接入 / 数据与审核 / 运行环境）
    tabs = re.findall(r'data-settings-tab="([a-z]+)"', html)
    assert tabs == ["account", "site", "capability", "data", "samples", "env"], tabs
    panels = re.findall(r'data-settings-panel="([a-z]+)"', html)
    assert panels == ["account", "site", "capability", "data", "samples", "env"], panels
    admin_panel = html[html.index('id="panelSite"'):]
    for head in ("站点信息", "赞赏入口", "注册与邀请", "并发与调度", "系统维护",
                 "视觉模型 API", "总群智能助手", "SMTP 邮件发信", "AGC 自动签发",
                 "CF-Server-Monitor 监控接入", "中转流量守护与自动切回（阿里云 CDT）",
                 "聊天存储与清理", "发言限频与敏感词",
                 "图片内容审核", "可热改运行参数", "只读基线", "生效来源对照"):
        assert head in admin_panel, f"设置页缺少卡片 {head}"
    # Gate 12B/12E/14B/14D/13C：9 用户（含维护通知与界面显示）+ 5 管理 + CF 启用 + S3 启用 / Path-Style
    # + 系统维护模式开关 / 豁免管理员设备（共 19 个 Toggle Switch）
    toggle_rows = re.findall(r'<label class="toggle" for="([a-z0-9-]+)"', html)
    assert toggle_rows == [
        "u-reconnect",
        "u-show-onboarding", "u-show-manual", "u-show-invites",
        "u-notify-maintenance",
        "u-notify-task-report", "u-notify-tunnel-offline",
        "u-notify-tunnel-online", "u-notify-task-error",
        # 站点 Tab
        "a-reg-enabled", "a-invite-required", "a-device-busy-defer-enabled",
        "a-maint-enabled", "a-maint-exempt",
        # 能力接入 Tab
        "a-vlm-enabled", "a-vlm-fb-enabled",
        "a-chat-bot-enabled", "a-chat-bot-welcome",
        "a-smtp-enabled", "a-smtp-tls", "a-cf-enabled",
        # 能力接入 Tab（Gate 20I 中转流量守护）
        "a-rg-enabled", "a-rg-dry-run",
        # 数据与审核 Tab
        "a-s3-enabled", "a-s3-path-style", "a-chat-sensitive", "a-chat-mod-enabled",
        # 样本与识别 Tab（Gate 18A）
        "s-auto-collect",
    ], toggle_rows
    # Gate 17A/17C/18A：账号 9 + 站点 5 + 能力接入 7 + 数据与审核 4 + 样本与识别 2 = 27 个 Toggle Switch
    # Gate 20I：能力接入新增中转流量守护 2 个 Toggle（共 29 个）
    # Gate 20J：移除死开关「地块视觉补识别 Beta」→ 28 个
    assert html.count('class="toggle"') == 28
    # 所有旧原生复选框样式类已清理
    assert "check-line" not in html and "opt-grid" not in html
    # Gate 23A：无预设胶囊按钮（供应商目录改由接口下发，弹窗内可搜索选择）
    assert 'data-vlm-preset=' not in html
    # 字段网格结构：label → input → tip（模型弹窗字段迁至页面级弹窗）
    for field_id in ("vlmBaseUrl", "vlmModelInput", "vlmApiKey", "vlmTimeout",
                     "vlmProviderSearch"):
        assert f'for="{field_id}"' in html and f'id="{field_id}"' in html
    assert 'id="vlmTestResult"' in html
    for field_id in ("a-smtp-host", "a-smtp-port", "a-smtp-user", "a-smtp-from",
                     "a-smtp-pass", "a-max-parallel"):
        assert f'for="{field_id}"' in admin_panel and f'id="{field_id}"' in admin_panel
    # 测试按钮与结果同行展示
    assert 'id="btn-test-vlm"' in admin_panel and 'id="vlmTestResult"' in html
    assert 'id="btn-test-smtp"' in admin_panel and 'id="smtpTestResult"' in admin_panel
    assert 'id="a-smtp-test-to"' in admin_panel
    # Gate 17A：邀请码管理迁至独立页 /app/invites
    invites = client.get("/app/invites").text
    for token in ("生成邀请码", 'id="inv-count"', 'id="inv-uses"', 'id="inv-days"',
                  'id="inv-note"', 'id="btn-create-invites"', "0 = 永久有效",
                  'id="inviteResult"', 'id="invites-table"', 'id="inviteListBadge"'):
        assert token in invites, f"邀请码管理缺少 {token}"
    # 「0 = 永久有效」在输入框下方的 tip 中，不在 label 里顶偏输入框
    days_field = invites[invites.rindex('class="settings-field"', 0, invites.index('for="inv-days"')):]
    days_field = days_field[:days_field.index("</div>")]
    assert "0 = 永久有效" in days_field and "0 = 永久有效</label>" not in days_field
    assert '<span class="tip">0 = 永久有效</span>' in days_field


def test_settings_js_uses_new_switch_and_theme_card_hooks():
    js = _static("settings.js")
    for token in ("settingsStatus", "flashStatus", "paintStatus",
                  "paintThemeCards",
                  "saveSystemField", "bindAutoField", "flashSaved",
                  "kind === 'secret' && !text", "data-settings-tab", "data-settings-panel",
                  "loadRuntimeEnv", "/api/v1/admin/runtime-env"):
        assert token in js, f"settings.js 缺少 {token}"
    # Gate 17A：邀请码脚本（含 inviteResult / invite-result）迁至 invites.js
    invites_js = _static("invites.js")
    assert "inviteResult" in invites_js and "invite-result" in invites_js
    # 旧下拉框 u-theme select 逻辑已替换为双选项卡片
    assert "u-theme').value = s.theme" not in js
    # 无内联脚本
    for name in ("settings.html", "base.html"):
        assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", _template(name)) == []


def test_settings_page_renders_without_inline_script_and_assets_loaded(client, helpers):
    _register(client, helpers, "g9e-assets@example.com")
    html = client.get("/app/settings").text
    assert "/static/settings.js?v=" in html
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    assert client.get("/static/app_icon.png").status_code == 200


# ================================================================ 4) 鸿蒙 App v0.2.10
def test_harmony_version_bump_and_bundle_unchanged():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    assert app["app"]["versionCode"] >= 1000011
    assert app["app"]["versionName"]
    assert app["app"]["icon"] == "$media:app_icon"


def test_harmony_renamed_to_xingkong_shizhu():
    app_strings = json.loads(_text(HARMONY / "AppScope" / "resources" / "base" / "element" / "string.json"))
    names = {item["name"]: item["value"] for item in app_strings["string"]}
    assert names["app_name"] == "星空助手"
    entry_strings = json.loads(
        _text(HARMONY / "entry" / "src" / "main" / "resources" / "base" / "element" / "string.json"))
    entry_names = {item["name"]: item["value"] for item in entry_strings["string"]}
    assert entry_names["EntryAbility_label"] == "星空助手"
    assert entry_names["EntryAbility_desc"] == "星空助手"
    assert "星空助手" in entry_names["module_desc"]
    # 通知栏长任务文案
    keepalive = _text(HARMONY / "entry" / "src" / "main" / "ets" / "service" / "KeepAlive.ets")
    assert keepalive.count("title: '星空助手'") == 2
    assert "星友助手" not in keepalive
    # 整个 sfa_harmony 目录不得残留旧品牌名
    for path in HARMONY.rglob("*"):
        if not path.is_file() or path.suffix.lower() in (".png", ".jpg", ".so", ".hap", ".a", ".abc"):
            continue
        if "node_modules" in path.parts or "build" in path.parts or ".hvigor" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert "星友助手" not in text, f"{path.relative_to(ROOT)} 仍含旧品牌名"


def test_harmony_bridge_sets_tcp_mux_keepalive_interval():
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert 'transport.tcpMuxKeepaliveInterval = 15' in bridge
    # 与 heartbeat/poolCount 一样由 renderConfig 统一写出
    idx = bridge.index("func renderConfig(")
    body = bridge[idx:]
    assert "tcpMuxKeepaliveInterval = 15" in body
    test_src = _text(HARMONY / "native" / "frpcbridge" / "bridge_test.go")
    assert "TestRenderConfigSetsTcpMuxKeepaliveInterval15" in test_src
    assert "transport.tcpMuxKeepaliveInterval = 15" in test_src


# ================================================================ 5) 手册同步
def test_manual_synced_for_gate9e():
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("Gate 9E", "Toggle", "纯透明", "半透明白底", "0.2.10", "1000011"):
        assert token in readme, f"手册 README 缺少 {token}"
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 9E", "tcpMuxKeepaliveInterval", "0.2.10", "1000011"):
        assert token in doc1, f"手册 01 缺少 {token}"
