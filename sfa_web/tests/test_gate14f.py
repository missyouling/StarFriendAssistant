"""Gate 14F：全站 Apple 设计语言视觉统一精修（纯前端样式 / 视觉层，零后端逻辑与 DB 改动）。

覆盖：
  1. 权威 Token（theme.css）：浅色 #F5F5F7 画布 / #1D1D1F 墨色 / #0071E3 品牌蓝 / 高对比语义徽章；
     深色 #0B0B0D 纯黑基底 / #2997FF Night Link；兼容 data-theme="light" / "dark" 别名；
  2. 旧灰蓝 / Tailwind 硬编码色值（#F2F5FA、#0F172A、#2563EB、#5B8DEF、#64748b、#94a3b8 …）全站清零；
  3. 字体清晰度：双端统一无衬线栈 + 等宽仅限代码 / 日志 / TOML / UDID；浅色不全局强制抗锯齿；
     正文 14px / 1.5，数字统一 tabular-nums；
  4. 胶囊按钮体系：Primary #0071E3 + 纯白字、Secondary 描边翻转、Neutral 浅灰、Danger 浅红实心翻转、
     统一焦点环 outline 2px #0071E3 offset 2px、r-pill 980px；
  5. 输入框纯白底 + #D2D2D7 细边 + 10px 圆角 + 聚焦蓝边与柔和光圈；
  6. Apple 分段控件（.settings-tab.on 白滑块）、纯白导航栏（未选中 #1D1D1F / 选中 #0071E3）；
  7. 聊天自己气泡 #0071E3、表格 / KPI / 状态徽章 / 图表 Token 与 auth.css 登录页主按钮统一；
  8. 零外链（无 Google Fonts / CDN）、隐藏滚动条列表保持 scrollbar-width: none。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _block(css: str, selector: str) -> str:
    """取 CSS 中某个选择器的首个规则块（含大括号内内容）。"""
    idx = css.index(selector)
    start = css.index("{", idx)
    end = css.index("}", start)
    return css[start:end + 1]


# ================================================================ 1) 权威 Apple Design Tokens
def test_theme_tokens_apple_palette():
    theme = _static("theme.css")
    # 浅色（daylight / light 别名）
    light_start = theme.index('[data-theme="daylight"]')
    light_end = theme.index("/* 字体与尺度", light_start)
    light = theme[light_start:light_end]
    for token in (
        "--canvas:            #F5F5F7",
        "--surface:           #FFFFFF",
        "--surface-sunken:    #FAFAFC",
        "--label:             #1D1D1F",
        "--label-secondary:   #424245",
        "--label-tertiary:    #6E6E73",
        "--placeholder:       #86868B",
        "--divider:           #E8E8ED",
        "--line-strong:       #D2D2D7",
        "--accent:            #0066CC",
        "--accent-fill:       #0071E3",
        "--accent-fill-hover: #0077ED",
        "--accent-fill-active:#0066CC",
        "--accent-soft:       rgba(0, 113, 227, 0.10)",
        "--ok:                #248A3D",
        "--ok-soft:           #EAF7EE",
        "--gold:              #B25000",
        "--gold-soft:         #FFF4E5",
        "--danger:            #D70015",
        "--danger-soft:       #FFF0F0",
        "--hairline:          rgba(0, 0, 0, 0.06)",
        "--card-shadow:       0 2px 12px rgba(0, 0, 0, 0.04)",
    ):
        assert token in light, f"浅色 Token 缺失或不符：{token}"
    # 深色（orbital / dark 别名）
    dark = theme[:light_start]
    for token in (
        '[data-theme="dark"]',
        "--canvas:            #0B0B0D",
        "--surface:           #1D1D1F",
        "--surface-raised:    #2C2C2E",
        "--label:             #F5F5F7",
        "--label-secondary:   #D2D2D7",
        "--label-tertiary:    #98989D",
        "--line-strong:       #38383A",
        "--accent:            #2997FF",
        "--accent-fill:       #0071E3",
        "--accent-soft:       rgba(41, 151, 255, 0.16)",
        "--ok:                #30D158",
        "--gold:              #FF9F0A",
        "--danger:            #FF453A",
    ):
        assert token in dark, f"深色 Token 缺失或不符：{token}"
    assert '[data-theme="light"]' in theme, "缺少 light 别名选择器"
    assert "--r-pill: 980px" in theme


def test_no_legacy_gray_blue_hardcoded_colors():
    """旧灰蓝 / Tailwind 硬编码色值在样式与模板中全部清零（统一走变量）。"""
    legacy = (
        "#F2F5FA", "#0F172A", "#4A5670", "#7A8699", "#070B18", "#101828",
        "#9AA8C2", "#63708C", "#2563EB", "#5B8DEF", "#E9EEF7", "#0B1226",
        "#64748b", "#94a3b8", "#cbd5e1", "#f1f5f9",
    )
    for name in ("theme.css", "app.css", "auth.css"):
        css = _static(name)
        for color in legacy:
            assert color.lower() not in css.lower(), f"{name} 残留旧色 {color}"
    for path in (ROOT / "sfa_web" / "templates").glob("*.html"):
        html = path.read_text(encoding="utf-8").lower()
        for color in legacy:
            assert color.lower() not in html, f"{path.name} 残留旧色 {color}"


# ================================================================ 2) 字体清晰度与 Windows 防发虚
def test_typography_stack_and_light_smoothing():
    theme = _static("theme.css")
    css = _static("app.css")
    for font in ('"SF Pro SC"', '"SF Pro Text"', '"PingFang SC"', '"Segoe UI"',
                 '"Microsoft YaHei UI"', '"Microsoft YaHei"', "-apple-system"):
        assert font in theme, f"无衬线字体栈缺少 {font}"
    for mono in ('"SF Mono"', "ui-monospace", "Menlo", "Consolas", '"Cascadia Mono"'):
        assert mono in theme, f"等宽字体栈缺少 {mono}"
    # 基础 body：14px / 1.5 / tabular-nums，且不全局强制抗锯齿
    body_blk = _block(css, "\nbody {")
    assert "font-size: 14px" in body_blk and "line-height: 1.5" in body_blk
    assert "font-variant-numeric: tabular-nums" in body_blk
    assert "-webkit-font-smoothing" not in body_blk, "浅色 base body 不得全局强制抗锯齿"
    # 仅深色启用抗锯齿，浅色显式 auto（保留 Windows ClearType）
    assert '[data-theme="daylight"] body' in css and "-webkit-font-smoothing: auto" in css
    # 禁止用 opacity 在可读文字上制造灰字：新增层里不应把 label 类文字配 opacity
    gate = css[css.index("Gate 14F · Apple 设计语言"):]
    assert "color: var(--label-tertiary)" in gate
    # 用户邮箱 / 用户表 / 邀请码表格保持无衬线
    for cls in (".user-mail", ".user-nick", ".invite-table td", ".data-table td"):
        assert cls in gate
    assert "font-family: var(--font-sans)" in gate


# ================================================================ 3) 胶囊按钮体系与焦点环
def test_pill_button_system_and_focus_ring():
    css = _static("app.css")
    gate = css[css.index("Gate 14F · Apple 设计语言"):]
    # Primary：实心 #0071E3 + 纯白字，Hover #0077ED，Active #0066CC
    assert ".btn.primary, .btn.primary-solid, button.primary {" in gate
    primary = _block(gate, ".btn.primary, .btn.primary-solid, button.primary {")
    assert "background: var(--accent-fill)" in primary and "color: #FFFFFF" in primary
    assert "background: var(--accent-fill-hover)" in gate
    assert "background: var(--accent-fill-active)" in gate
    # Secondary：描边 + 蓝字，Hover 翻转为实心蓝白字
    secondary = _block(gate, ".btn.secondary, .btn.outline {")
    assert "border-color: var(--accent)" in secondary and "color: var(--accent)" in secondary
    sec_hover = _block(gate, ".btn.secondary:hover, .btn.outline:hover {")
    assert "background: var(--accent-fill)" in sec_hover and "color: #FFFFFF" in sec_hover
    # Neutral / Ghost：浅灰底 + 深墨字，无脏灰边框
    neutral = _block(gate, ".btn, .btn.ghost, .drawer-toggle {")
    assert "background: var(--ctrl-bg)" in neutral and "color: var(--label)" in neutral
    assert "border-color: transparent" in neutral
    # Danger：浅红底 + 深红字，Hover 实心
    danger = _block(gate, ".btn.danger {")
    assert "background: var(--danger-soft)" in danger and "color: var(--danger)" in danger
    danger_hover = _block(gate, ".btn.danger:hover {")
    assert "background: var(--danger-fill)" in danger_hover and "color: #FFFFFF" in danger_hover
    # 胶囊圆角 + 紧凑尺寸
    assert "border-radius: var(--r-pill)" in gate
    assert "padding: 9px 20px" in gate and "padding: 6px 14px" in gate
    # 统一焦点环
    assert ":focus-visible {\n  outline: 2px solid var(--focus-ring);\n  outline-offset: 2px;\n}" in gate


def test_inputs_segmented_nav_and_cards():
    css = _static("app.css")
    gate = css[css.index("Gate 14F · Apple 设计语言"):]
    # 输入框 / 下拉：纯白底 + #D2D2D7 细边 + 10px 圆角 + 聚焦蓝边与柔和光圈
    field = _block(gate, 'input:not([type="checkbox"]):not([type="radio"]), select {')
    assert "background-color: var(--field-bg)" in field
    assert "border: 1px solid var(--line-strong)" in field
    assert "border-radius: 10px" in field
    focus_blk = gate[gate.index("input:not([type=\"checkbox\"]):not([type=\"radio\"]):focus, select:focus, textarea:focus {"):]
    assert "border-color: var(--accent-fill)" in focus_blk[:400]
    assert "box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent-fill) 16%, transparent)" in focus_blk[:500]
    # 分段 Tab：胶囊轨道 + 白色滑块 + 清晰选中字
    seg = _block(gate, ".settings-tabs, .cf-range-pills {")
    assert "background: var(--seg-track)" in seg and "border-radius: var(--r-pill)" in seg
    seg_on = _block(gate, ".settings-tab.on, .cf-range-pill.on {")
    assert "background: var(--seg-thumb)" in seg_on and "color: var(--label)" in seg_on
    # 左侧导航：纯白侧栏 + 未选中深墨字 + 选中蓝字淡蓝底
    rail = _block(gate, ".rail {")
    assert "background: var(--nav-bg)" in rail and "box-shadow: var(--card-shadow)" in rail
    rail_link = _block(gate, ".rail a {")
    assert "color: var(--label)" in rail_link
    rail_on = _block(gate, ".rail a.on {")
    assert "background: var(--accent-soft)" in rail_on and "color: var(--accent-fill)" in rail_on
    # 纯白表面 + 轻阴影卡片
    panels = _block(gate, ".panel, .card, .chat-side, .chat-main, .settings-card, .status-hero {")
    assert "background: var(--surface-card)" in panels and "box-shadow: var(--card-shadow)" in panels
    assert "backdrop-filter: none" in panels


# ================================================================ 4) 聊天 / 表格 / KPI / 图表
def test_chat_tables_kpi_and_chart_tokens():
    css = _static("app.css")
    gate = css[css.index("Gate 14F · Apple 设计语言"):]
    # 自己气泡统一 #0071E3 纯白字；对方气泡主题变量
    self_bubble = _block(gate, ".chat-msg.self .chat-bubble {")
    assert "background: var(--accent-fill)" in self_bubble and "color: #FFFFFF" in self_bubble
    assert "background: var(--bubble-peer-bg)" in gate
    assert ".chat-stream { background: var(--chat-bg); }" in gate
    # 表格：表头次级墨色、正文墨色、行分割 #E8E8ED（变量）
    th_blk = _block(gate, ".data-table th {")
    assert "color: var(--label-secondary)" in th_blk and "border-bottom: 1px solid var(--divider)" in th_blk
    td_blk = _block(gate, "\n.data-table td {")
    assert "color: var(--label)" in td_blk and "border-bottom: 1px solid var(--divider)" in td_blk
    # KPI：纯白 + 轻阴影 + 选中蓝描边微光
    kpi = _block(gate, ".user-kpi {")
    assert "background: var(--surface-card)" in kpi and "box-shadow: var(--card-shadow)" in kpi
    kpi_on = _block(gate, ".user-kpi.on {")
    assert "border-color: var(--accent-fill)" in kpi_on
    assert "color-mix(in srgb, var(--accent-fill) 14%, transparent)" in kpi_on
    # 图表提示层与 Canvas 脚本读取最新主题 Token
    tip = _block(gate, ".chart-tip {")
    assert "background: var(--chart-tip-bg)" in tip and "border: 1px solid var(--chart-tip-bd)" in tip
    cfjs = _static("cf-monitor.js")
    for token in ("--chart-grid", "--chart-axis"):
        assert token in cfjs, f"cf-monitor.js 缺少 {token}"
    assert "--chart-grid" in _static("monitor.js")
    # 隐藏滚动条列表保持隐藏（不因精修回归）
    for marker in (".chat-stream {", ".chat-rooms {", ".chat-members-list {", ".user-list-scroll {"):
        assert "scrollbar-width: none" in _block(css, marker)


# ================================================================ 5) 认证页（/login /admin /register）
def test_auth_pages_apple_buttons_and_fonts():
    auth = _static("auth.css")
    assert '"SF Pro SC"' in auth and '"Segoe UI"' in auth
    submit = _block(auth, ".auth-submit {")
    assert "border-radius: 980px" in submit
    assert "background: #0071E3" in submit
    assert "color: #FFFFFF" in submit
    assert "linear-gradient" not in submit, "主按钮必须为实心纯色，不得使用渐变"
    assert "background: #0077ED" in auth and "background: #0066CC" in auth
    agree = _block(auth, ".auth-modal-agree {")
    assert "border-radius: 980px" in agree and "background: #0071E3" in agree
    tab_on = _block(auth, ".auth-tab.on {")
    assert "background: #0071E3" in tab_on and "color: #FFFFFF" in tab_on
    # 保持既有深空主视觉（背景与毛玻璃卡不被破坏）
    assert "backdrop-filter: blur(22px) saturate(135%)" in auth
    assert "auth_bg" not in auth and "auth-stage" in auth


# ================================================================ 6) 零外链与模板引入
def test_zero_external_cdn_and_stylesheets_wired():
    for name in ("theme.css", "app.css", "auth.css"):
        css = _static(name)
        assert "fonts.googleapis" not in css and "cdn.jsdelivr" not in css and "unpkg.com" not in css
        assert "@import" not in css
    base = (ROOT / "sfa_web" / "templates" / "base.html").read_text(encoding="utf-8")
    assert '/static/theme.css?v=' in base and '/static/app.css?v=' in base
    auth_shell = (ROOT / "sfa_web" / "templates" / "_auth_shell.html").read_text(encoding="utf-8")
    assert '/static/auth.css?v=' in auth_shell
    # 冻结红线：本轮为纯前端样式，不得触碰适配层 / 种植核心
    assert (ROOT / "sfa_web" / "adapter").is_dir()
    assert (ROOT / "sfa_web" / "farm_core").is_dir()
