"""Gate 17C：5 处 Web UI 交互精修 + 单线细焦点框写入设计规范。

覆盖：
  1. 邀请码管理页 KPI 网格与列表卡片 16px 垂直间距；
  2. 视觉模型弹窗 Apple 风格可搜索 Combobox（移除原生 <datalist>，精确匹配也展示全部模型）；
  3. 全站文本输入控件单线 1px 细焦点框（app.css / auth.css 无 outline 叠加或光晕）；
     docs/DESIGN_SYSTEM.md 永久写入该硬性规则；
  4. 设置页 ? 说明图标改用 data-tip 自定义即时 Tooltip（无原生 title 重叠）；
  5. 管理员专属「侧边栏显示『邀请码管理』」开关 show_invites_nav（默认 true、持久化、普通用户隔离）。
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import db, nicknames, security, user_settings
from sfa_web.services import runtime_env

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"
DOCS = ROOT / "docs"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(STATIC / name)


def _template(name: str) -> str:
    return _text(TEMPLATES / name)


def _register(client, helpers, email: str):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text


def _make_admin(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin', allowed_channel = 'any', nickname = ? WHERE id = ?",
          (nicknames.ADMIN_NICKNAME, row["id"]))
    return int(row["id"])


def _insert_admin(email: str = "g17c-admin@example.com") -> int:
    from sfa_web import config

    stamp = db.now()
    return int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname, disclaimer_version,"
        " disclaimer_at, disclaimer_accepted_at, active_channel, allowed_channel, password_hash,"
        " created_at) VALUES (?, 'admin', 1, 'active', '星海管理员', ?, ?, ?, '', 'any', '', ?)",
        (email, config.get().disclaimer_version, stamp, stamp, stamp)))


def _client_as(app, user_id: int) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE id = ?", (user_id,))
    assert row
    client = TestClient(app)
    client.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return client


def _rail(html: str) -> str:
    return html[html.index('<aside class="rail"'):html.index("</aside>")]


# ================================================================ 1) 邀请码 KPI / 列表间距
def test_invites_kpi_grid_and_list_card_have_standard_gap():
    html = _template("invites.html")
    assert 'class="invites-layout"' in html and 'class="invites-page"' in html
    css = _static("app.css")
    block = css[css.index(".invites-page {"):]
    block = block[:block.index("}")]
    assert "display: flex" in block and "flex-direction: column" in block
    assert "gap: 16px" in block, "KPI 网格与列表卡片之间必须保留标准 16px 垂直间距"
    # 外壳容器不再叠加第二个垂直间距（避免双倍边距）
    layout_block = css[css.index(".invites-layout {"):]
    layout_block = layout_block[:layout_block.index("}")]
    assert "gap: 16px" in layout_block
    # KPI 网格与列表卡片是邀请码页内的直接兄弟节点
    assert 'id="inviteKpiGrid"' in html and 'id="inviteListCard"' in html
    assert html.index('id="inviteKpiGrid"') < html.index('id="inviteListCard"')


# ================================================================ 2) 视觉模型 Combobox
def test_vlm_model_combobox_replaces_native_datalist():
    html = _template("settings.html")
    assert "<datalist" not in html and 'list="vlmModelList"' not in html
    assert 'list="vlmFbModelList"' not in html
    for token in ('role="combobox"', 'class="combo" data-combo="primary"',
                  'class="combo" data-combo="fallback"',
                  'data-combo-toggle="primary"', 'data-combo-toggle="fallback"',
                  'aria-controls="vlmComboList"', 'class="combo-input"'):
        assert token in html, f"settings.html 缺少 Combobox 结构 {token}"
    assert html.count('class="combo-arrow"') == 2, "主/备模型槽位都要有矢量下拉箭头按钮"


def test_vlm_model_combobox_js_logic():
    js = _static("settings.js")
    for token in ("VLM_MODEL_CACHE", "comboValuesFor", "ensureComboList", "paintComboList",
                  "openCombo", "closeCombo", "moveComboActive", "pickComboValue",
                  "setVlmModels", "bindVlmCombos", "data-tip", "ArrowDown", "ArrowUp",
                  "Escape", "vlmComboList", "combo-item"):
        assert token in js, f"settings.js 缺少 Combobox 逻辑 {token}"
    # 精确命中已选模型名时不筛选，直接展示全部已获取模型
    fn = js[js.index("function comboValuesFor"):]
    fn = fn[:fn.index("function positionComboList")]
    assert "toLowerCase() === q" in fn
    assert "return all.slice();" in fn
    assert "indexOf(q) >= 0" in fn
    # 原生 datalist 回填逻辑已移除
    assert "fillModelOptions" not in js
    # 刷新模型成功后同步缓存并更新下拉
    assert "setVlmModels(role, d.models)" in js
    css = _static("app.css")
    combo = css[css.index(".combo-list {"):]
    combo = combo[:combo.index("}")]
    assert "position: fixed" in combo and "max-height: 220px" in combo
    assert "z-index: 260" in combo, "下拉浮层需高 z-index 且不被弹窗 overflow 裁切"
    assert ".combo-list[hidden] { display: none; }" in css


# ================================================================ 3) 单线细焦点框 + 设计规范
def test_design_system_doc_declares_single_line_focus():
    doc = _text(DOCS / "DESIGN_SYSTEM.md")
    for token in ("Gate 17C", "单线细框线", "必须使用单线细框线", "outline: none; box-shadow: none",
                  "严禁叠加 `outline-offset`", "双线框", "非输入类交互控件", ":focus-visible"):
        assert token in doc, f"DESIGN_SYSTEM.md 缺少单线焦点规范 {token}"
    assert "4.1.1 输入控件焦点硬性规则" in doc


def _css_rules(css: str):
    """粗粒度提取 (selector, body) 规则块（先移除注释）。"""
    clean = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for match in re.finditer(r"([^{}@]+)\{([^{}]*)\}", clean):
        selector = " ".join(match.group(1).split())
        body = " ".join(match.group(2).split())
        yield selector, body


def test_no_double_line_focus_rules_for_text_inputs():
    offending = []
    for name in ("theme.css", "app.css", "auth.css"):
        for selector, body in _css_rules(_static(name)):
            if "focus" not in selector:
                continue
            if not re.search(r"(^|[,\s>+~(])(input|select|textarea)\b", selector):
                continue
            # 复选框图标自身的轨道指示（非文本输入框）不在此列
            if ".toggle" in selector:
                continue
            if ("outline: 2px" in body or "outline-offset: 1px" in body
                    or "outline-offset: 2px" in body or "box-shadow: 0 0 0" in body
                    or "box-shadow: 0 0 0 3px" in body):
                offending.append((name, selector, body))
    assert not offending, f"仍存在输入控件双线/光晕焦点规则：{offending}"
    app_css = _static("app.css")
    # 最终兜底：文本输入控件统一单线 1px 细焦点框
    assert "单线细焦点框最终兜底" in app_css
    assert "border-color: var(--accent);" in app_css
    # auth.css 认证页输入框同样单线
    auth_css = _static("auth.css")
    assert "Gate 17C：单线 1px 细焦点框" in auth_css
    assert ".auth-input:focus-visible {\n  outline: none;" in auth_css


# ================================================================ 4) ? 帮助图标 Tooltip
def test_help_icon_uses_custom_tooltip_without_native_title():
    js = _static("settings.js")
    # 问号图标带 data-tip + tabindex，且不再输出原生 title 属性（避免与自定义浮层重叠）
    assert 'class="env-q q" data-tip=' in js
    assert "title=\"" not in js[js.index("var tip = it.hint"):js.index("var tip = it.hint") + 400]
    assert 'tabindex="0"' in js
    assert 'aria-label="' in js
    # site-ui.js 对任何 [data-tip] 提供 hover + focus 即时浮层
    ui = _static("site-ui.js")
    assert "node.closest('[data-tip], .q[title]')" in ui
    assert "placeTip" in ui and "hideTip" in ui
    assert "focusin" in ui and "mouseover" in ui
    css = _static("app.css")
    tip = css[css.index(".q-tip {"):]
    tip = tip[:tip.index("}")]
    assert "position: fixed" in tip
    # 浮层 z-index 高于弹窗（90~130）且不被弹窗裁剪
    assert ".q-tip { z-index: 300; }" in css
    assert "setAttribute('role', 'tooltip')" in ui


def test_runtime_env_every_field_has_chinese_help_text():
    specs = list(runtime_env.EDITABLE) + list(runtime_env.READONLY)
    assert len(specs) >= 40
    for spec in specs:
        hint = str(spec.get("hint") or "").strip()
        assert hint, f"{spec['key']} 缺少 ? 悬浮说明文案"
        assert re.search(r"[\u4e00-\u9fff]", hint), f"{spec['key']} 的说明必须是中文：{hint}"
        assert len(hint) >= 6, f"{spec['key']} 说明过短：{hint}"


# ================================================================ 5) show_invites_nav 开关
def test_show_invites_nav_defaults_and_admin_toggle(env, client):
    admin_id = _insert_admin()
    admin_c = _client_as(client.app, admin_id)
    assert user_settings.DEFAULTS["show_invites_nav"] is True
    assert user_settings.show_invites_nav(admin_id) is True
    settings = admin_c.get("/api/v1/settings/user").json()["settings"]
    assert settings["show_invites_nav"] is True

    # 管理员设置页渲染 3 个界面显示开关；侧栏默认含「邀请码管理」
    page = admin_c.get("/app/settings").text
    for token in ('id="u-show-invites"', 'for="u-show-invites"', "侧边栏显示「邀请码管理」"):
        assert token in page, f"管理员设置页缺少邀请码管理开关 {token}"
    display_block = page[page.index('id="displayCard"'):page.index('id="notifyCard"')]
    assert display_block.count('class="toggle"') == 3
    rail = _rail(admin_c.get("/app/status").text)
    assert 'href="/app/invites"' in rail and "邀请码管理" in rail

    # 关闭 → 左侧导航实时隐藏，/app/invites 仍可直连
    patched = admin_c.patch("/api/v1/settings/user", json={"show_invites_nav": False}).json()
    assert patched["ok"] is True and patched["settings"]["show_invites_nav"] is False
    assert user_settings.show_invites_nav(admin_id) is False
    hidden = admin_c.get("/app/status").text
    assert 'href="/app/invites"' not in _rail(hidden)
    assert admin_c.get("/app/invites").status_code == 200

    # 重新开启 → 恢复显示；非法类型按布尔归一
    patched2 = admin_c.patch("/api/v1/settings/user", json={"show_invites_nav": True}).json()
    assert patched2["settings"]["show_invites_nav"] is True
    assert 'href="/app/invites"' in _rail(admin_c.get("/app/status").text)
    patched3 = admin_c.patch("/api/v1/settings/user", json={"show_invites_nav": "off"}).json()
    assert patched3["settings"]["show_invites_nav"] is False


def test_show_invites_nav_hidden_from_normal_user(env, client, helpers):
    _register(client, helpers, "g17c-normal@example.com")
    page = client.get("/app/settings").text
    assert 'id="u-show-invites"' not in page
    assert "侧边栏显示「邀请码管理」" not in page
    display_block = page[page.index('id="displayCard"'):page.index('id="notifyCard"')]
    assert display_block.count('class="toggle"') == 2
    # 普通用户侧边栏本就没有邀请码管理入口，也没有该开关的 JS 节点
    assert 'id="railInvitesLink"' not in client.get("/app/status").text
    # 隔离：普通用户即使直接 PATCH 也写不进管理员专属偏好
    user_id = helpers.user_id("g17c-normal@example.com")
    resp = client.patch("/api/v1/settings/user", json={"show_invites_nav": False}).json()
    assert resp["settings"]["show_invites_nav"] is True
    assert user_settings.show_invites_nav(user_id) is True
    # 前端已绑定开关逻辑与摘要（普通用户不渲染第三个开关但共享同一套代码）
    js = _static("settings.js")
    for token in ("u-show-invites", "'u-show-invites': 'show_invites_nav'", "applySidebarInvites",
                  "railInvitesLink", "侧边栏菜单全部显示", "侧边栏已隐藏"):
        assert token in js, f"settings.js 缺少邀请码侧栏开关逻辑 {token}"


def test_show_invites_nav_isolated_between_admins(env, client):
    first = _insert_admin("g17c-admin-a@example.com")
    second = _insert_admin("g17c-admin-b@example.com")
    a = _client_as(client.app, first)
    b = _client_as(client.app, second)
    a.patch("/api/v1/settings/user", json={"show_invites_nav": False})
    assert 'href="/app/invites"' not in _rail(a.get("/app/status").text)
    assert 'href="/app/invites"' in _rail(b.get("/app/status").text)
