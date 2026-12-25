"""Gate 19D：连接向导页（Onboarding）Apple 极简高级感重构（静态契约 + 双态渲染）。

覆盖：
  1. 未绑定态：安装主卡片默认展开（横向 3 步时间轴 + 单一主操作行 + 极简辅助行）、
     扫码绑定独立成卡、手动提交 UDID 默认折叠；
  2. 已绑定态：顶部设备状态栏置顶（含设备名/通道胶囊/重新扫码/解除绑定），
     安装引导默认收起为一行轻量展开条；
  3. 彻底消灭 ①②③ 重复编号与旧版冗长脚注/SmartScreen 边框盒，手动区取消套娃子框；
  4. 双主题零硬编码色值 + 输入框单线 1px 细聚焦边框；
  5. 功能零回归：全部既有交互入口与接口目标仍在。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "sfa_web" / "templates"
STATIC = ROOT / "sfa_web" / "static"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _register(client, helpers, email="g19d@example.com", **kwargs):
    helpers.register(client, email, **kwargs)


# ================================================================ 1) 未绑定态
def test_unbound_onboarding_install_card_bind_card_and_folded_manual(client, helpers):
    _register(client, helpers, "g19d-unbound@example.com")
    html = client.get("/app/onboarding").text

    # 状态优先：未绑定不渲染状态栏（保留隐藏占位以兼容解绑后刷新）
    assert 'id="bindStatus" hidden' in html

    # 主卡片：一键安装星空助手（默认展开、横向三步时间轴）
    assert 'id="autoInstallCard"' in html and 'id="autoInstallBody">' in html
    assert 'id="installGuideToggle"' not in html, "未绑定态不渲染折叠展开条（默认展开）"
    assert "一键安装星空助手" in html and "全程 1~3 分钟 · 自动签发侧载" in html
    for token in ("01", "下载运行", "双击 .exe，免解压自动识别",
                  "02", "连接手机", "USB 或无线调试，自动读 UDID",
                  "03", "自动侧载", "云端签发校验，装完扫码即用"):
        assert token in html, f"安装三步时间轴缺少 {token}"

    # 单一主操作行：主按钮 + 复制接入码 + ? 气泡
    assert "下载一键安装器（Windows 64位）" in html
    assert 'id="btnInstallExe"' in html and 'href="/api/v1/tools/install-helper.exe"' in html
    assert 'id="btnGenCode"' in html and ">复制接入码<" in html
    assert 'data-tip="接入码 10 分钟内有效' in html and 'id="helperCodeHelp"' in html
    # 旧版冗长脚注 / SmartScreen 边框警告盒已删除
    assert 'class="auto-note"' not in html
    assert "仅用于本次「提交 UDID + 轮询签发 + 下载安装包」闭环" not in html
    assert 'class="auto-tip"' not in html
    # 极简辅助单行：分隔线承接 + 弱化文字 + 备用 .zip 轻链接
    assert "首次运行若弹出安全提示，点「更多信息 → 仍要运行」" in html
    assert 'id="btnInstallZip"' in html and "备用批处理版 (.zip)" in html
    assert 'href="/api/v1/tools/install-helper.zip"' in html

    # 彻底消灭 ①②③ 重复编号
    for symbol in ("①", "②", "③"):
        assert symbol not in html, f"向导页仍残留重复编号 {symbol}"

    # 扫码绑定独立成卡（安装卡之后）
    assert 'id="bindCard"' in html and 'id="bindCard" hidden' not in html
    assert html.index('id="autoInstallCard"') < html.index('id="bindCard"') < html.index('id="manualUdidFold"')
    assert 'id="stepBindTitle">扫码绑定' in html
    assert 'id="bindQrBox"' in html and 'class="qr-plate"' in html and "<svg" in html

    # 底部统一收口：手动提交 UDID 默认折叠、无蓝圈编号、两行紧凑分组
    assert '<details class="manual-fold" id="manualUdidFold">' in html
    fold = html[html.index('id="manualUdidFold"'):]
    fold = fold[:fold.index("</details>")]
    assert "flow-no" not in fold and "flow-step" not in fold
    for gone in ("① 获取 UDID", "② 录入 UDID 并安装"):
        assert gone not in html
    for token in ("获取设备 UDID", "录入 UDID 并安装", 'id="btnUdidZip"', 'id="udidInput"',
                  'id="btnUdidSubmit"', 'id="udidStatus"', 'id="udidBadge"',
                  'id="downloadRow" hidden', 'id="signSteps" hidden', 'id="udidGateNote"',
                  'id="btnHapDownload"', 'id="btnBatDownload"'):
        assert token in fold, f"折叠手动区缺少 {token}"

    # 功能零回归：准备条 / 双通道 / 体检 / 接入码行
    for token in ('id="onboardingPrep"', 'data-channel-tab="app"', 'data-channel-tab="frp"',
                  'id="channelAPanel"', 'id="channelBPanel"', 'id="helperCodeRow"',
                  'id="helperCodeValue"', 'id="helperCodeCountdown"', 'id="btnCopyCode"',
                  'id="panelPreflight"', 'id="btn-preflight"'):
        assert token in html, f"向导页缺少既有入口 {token}"
    # 零内联脚本 / 零 onclick
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    assert "onclick=" not in html


# ================================================================ 2) 已绑定态
def test_bound_onboarding_status_bar_top_and_collapsed_install_guide(client, helpers):
    _register(client, helpers, "g19d-bound@example.com")
    client.post("/api/v1/bind/claim",
                json={"ticket": helpers.ticket("g19d-bound@example.com")})
    html = client.get("/app/onboarding").text

    # 顶部设备状态栏置顶（在准备条之前），不出现 hidden
    assert 'id="bindStatus" hidden' not in html
    assert html.index('id="bindStatus"') < html.index('id="onboardingPrep"')
    for token in ('id="bindDeviceName"', 'id="bindChannelBadge"', 'id="btnRebind"',
                  'id="btnUnbind"', 'data-confirm-rebind data-channel', 'data-confirm-unbind',
                  'id="rebindForm"', 'id="unbindForm"'):
        assert token in html, f"设备状态栏缺少 {token}"
    assert "重新扫码" in html and "解除绑定" in html

    # 已绑定自动折叠安装引导：一行轻量展开条 + 主体 hidden
    assert 'id="installGuideToggle"' in html and 'aria-expanded="false"' in html
    assert "需要更新或重装星空助手 App？" in html and "展开安装引导" in html
    assert 'id="autoInstallBody" hidden' in html
    # 扫码卡隐藏，不占位
    assert 'id="bindCard" hidden' in html
    assert 'id="stepBindTitle">已绑定' in html
    assert 'id="bindQrBox" data-expires="0" hidden' in html


# ================================================================ 3) 样式契约（Apple 极简 / 令牌 / 单线焦点）
def test_onboarding_gate19d_styles_and_js_contracts():
    css = _text(STATIC / "app.css")
    js = _text(STATIC / "onboarding.js")
    template = _text(TEMPLATES / "onboarding.html")

    section = css[css.index("Gate 19D"):]
    # 双主题零硬编码：新样式段不得出现 hex 色值
    assert re.findall(r"#[0-9a-fA-F]{3,6}\b", section) == [], "Gate 19D 样式出现硬编码 hex 色值"
    for token in (".device-status-bar", ".install-card", ".install-steps",
                  ".install-fold-bar", ".install-foot", ".ob-help",
                  ".bind-card", ".manual-group", ".manual-input-row", ".ob-visually-hidden"):
        assert token in section, f"Gate 19D 样式缺少 {token}"
    # 横向三步（桌面 3 列等宽）+ 移动端折行
    steps_css = css[css.index(".install-steps {"):]
    steps_css = steps_css[:steps_css.index("}")]
    assert "grid-template-columns: repeat(3, minmax(0, 1fr))" in steps_css
    assert "@media (max-width: 760px)" in section
    # 卡片留白 24px、卡片间距 20px、圆角 / 胶囊令牌
    assert "--r-card" in section and "--r-pill" in section and "--r-field" in section
    card_css = css[css.index(".install-card {"):]
    card_css = card_css[:card_css.index("}")]
    assert "padding: 24px" in card_css and "var(--surface-card)" in card_css
    stack_css = css[css.index("#channelAPanel > .panel-body.onb-stack {"):]
    stack_css = stack_css[:stack_css.index("}")]
    assert "gap: 20px" in stack_css
    # 输入框单线 1px 细聚焦边框（无 outline / 光晕叠加）
    focus_css = css[css.index(".manual-input-row .input:focus"):]
    focus_css = focus_css[:focus_css.index("}")]
    assert "outline: none" in focus_css and "box-shadow: none" in focus_css
    assert "border-color: var(--accent)" in focus_css

    # JS：折叠交互 + 既有行为保留
    for token in ("installGuideToggle", "autoInstallBody", "is-collapsed",
                  "展开安装引导", "收起安装引导",
                  "/api/v1/install-helper/token", "helperCodeCountdown", "helperCodeRow",
                  "btnGenCode", "navigator.clipboard", "btnInstallExe",
                  "installerExeHint", "data-installer-exe-available", "/api/v1/recognition/preflight"):
        assert token in js, f"onboarding.js 缺少 {token}"
    assert "Math.random" not in js
    # 模板：旧蓝圈编号 / 旧脚注彻底移除
    for gone in ("auto-note", "auto-tip", "③ 已绑定", "单独生成 / 复制接入码",
                 "一键自动签发并安装", "Windows 已保护你的电脑", "①", "②", "③"):
        assert gone not in template, f"onboarding.html 仍残留旧结构/旧文案：{gone}"
