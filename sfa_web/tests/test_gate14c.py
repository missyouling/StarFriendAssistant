"""Gate 14C：下线「系统状态」+「用户管理」迁至侧边栏独立页（双栏裂变树抽屉 + KPI 筛选 + 排序 + 三点菜单）。

覆盖：
  1. /app/sys-status 与 /api/v1/admin/system-status 已彻底移除（404）；sys_status.py / sys_status.html /
     sys-status.js 已删除，侧边栏无「系统状态」，/app/status 的 CF-Server-Monitor 不受影响；
  2. /app/users 仅管理员可访问（普通用户 403，侧边栏普通用户无「用户管理」，管理员「用户管理」位于
     「运行日志」正上方）；
  3. /app/settings 管理员仅剩 3 个 Tab（用户设置 / 系统设置 / 邀请码管理）；
  4. 用户管理列表排序（在线时长 / 累计流量 / 注册日期 / 裂变人数 升/降序）与筛选（含未绑定）、
     KPI 点击联动、双栏抽屉结构（左裂变树 + 右详情）与 ⋯ 菜单（封禁 / 启封 / 聊天 /app/chat?dm=）。
"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import db, nicknames, security, user_admin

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


def _make_admin(email: str) -> int:
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin', allowed_channel = 'any', nickname = ? WHERE id = ?",
          (nicknames.ADMIN_NICKNAME, row["id"]))
    return int(row["id"])


def _client_as(app, email: str) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


# ================================================================ 1) 系统状态彻底下线
def test_sys_status_removed_everywhere(client, helpers):
    _register(client, helpers, "g14c-rm-admin@example.com")
    _make_admin("g14c-rm-admin@example.com")
    # 页面路由与聚合接口已删除（管理员访问同样 404）
    assert client.get("/app/sys-status").status_code == 404
    assert client.get("/api/v1/admin/system-status").status_code == 404
    assert client.get("/api/v1/admin/system-status?refresh=1").status_code == 404
    # 死代码文件已删除
    assert not (ROOT / "sfa_web" / "sys_status.py").exists()
    assert not (ROOT / "sfa_web" / "templates" / "sys_status.html").exists()
    assert not (ROOT / "sfa_web" / "static" / "sys-status.js").exists()
    # 侧边栏 / 模板 / 脚本 / 样式零残留
    base = _template("base.html")
    assert "/app/sys-status" not in base and "sys_status" not in base and "系统状态" not in base
    assert "sysStatusRoot" not in base
    console = _text(ROOT / "sfa_web" / "routes" / "console.py")
    assert "sys-status" not in console and "sys_status" not in console
    routes_settings = _text(ROOT / "sfa_web" / "routes" / "settings.py")
    assert "system-status" not in routes_settings and "sys_status" not in routes_settings
    app_py = _text(ROOT / "sfa_web" / "app.py")
    assert "sys_status" not in app_py
    css = _static("app.css")
    for token in ("sys-status-page", "health-banner", "sys-card-grid", "sys-metric-value"):
        assert token not in css, f"app.css 仍残留系统状态样式 {token}"
    # 管理员侧边栏无「系统状态」
    html = client.get("/app/status").text
    rail = html[html.index('<aside class="rail"'):html.index("</aside>")]
    assert "/app/sys-status" not in rail and "系统状态" not in rail
    # 保留 /app/status 的 CF-Server-Monitor 接入与 cf_monitor 模块
    assert (ROOT / "sfa_web" / "cf_monitor.py").is_file()
    assert (ROOT / "sfa_web" / "routes" / "cf_monitor.py").is_file()
    assert 'id="cfMonitorPlots"' in html and "/static/cf-monitor.js?v=" in html


# ================================================================ 2) /app/users 权限与侧边栏位置
def test_users_page_admin_only_and_sidebar_order(client, helpers):
    _register(client, helpers, "g14c-um-normal@example.com")
    normal = _client_as(client.app, "g14c-um-normal@example.com")
    # 普通用户访问 /app/users 返回 403（不渲染任何用户数据）
    page = normal.get("/app/users")
    assert page.status_code == 403
    assert "usersRoot" not in page.text and "usersTable" not in page.text
    assert "无权访问" in page.text
    # 普通用户侧边栏完全不渲染「用户管理」
    normal_html = normal.get("/app/status").text
    n_rail = normal_html[normal_html.index('<aside class="rail"'):normal_html.index("</aside>")]
    assert "/app/users" not in n_rail and "用户管理" not in n_rail
    assert n_rail.index('href="/app/logs"') > 0
    # 未登录访问 /app/users 重定向
    anon = TestClient(client.app)
    anon.cookies.clear()
    resp = anon.get("/app/users", follow_redirects=False)
    assert resp.status_code in (302, 303)

    # 管理员侧边栏：「用户管理」位于「运行日志」正上方
    _register(client, helpers, "g14c-um-admin@example.com")
    _make_admin("g14c-um-admin@example.com")
    admin = _client_as(client.app, "g14c-um-admin@example.com")
    admin_html = admin.get("/app/status").text
    a_rail = admin_html[admin_html.index('<aside class="rail"'):admin_html.index("</aside>")]
    anchors = re.findall(r'<a href="(/app[^"]*)"[^>]*>(.*?)</a>', a_rail, re.S)
    hrefs = [h for h, _ in anchors]
    assert "/app/users" in hrefs
    labels = [re.sub(r"<[^>]+>", "", re.sub(r"<span class=\"chat-unread\"[^>]*>.*?</span>", "", t)).strip()
              for _, t in anchors]
    assert "用户管理" in labels
    # Gate 14D：侧边栏重排 —— 用户管理 / 聊天交流 / 运行日志（聊天交流位于用户管理下方、运行日志正上方）
    # Gate 17A：邀请码管理从设置页升格为管理员一级入口，紧随用户管理、位于聊天交流之上
    assert hrefs[hrefs.index("/app/users") + 1] == "/app/invites", hrefs
    assert hrefs.index("/app/invites") + 1 == hrefs.index("/app/chat"), hrefs
    assert hrefs.index("/app/chat") + 1 == hrefs.index("/app/logs"), hrefs
    assert labels.index("邀请码管理") + 1 == labels.index("聊天交流"), labels
    assert labels.index("聊天交流") + 1 == labels.index("运行日志"), labels
    assert "系统状态" not in labels
    # 页面 200：顶部 KPI / 工具栏 / 列表 / 三点菜单 / 双栏抽屉结构
    page2 = admin.get("/app/users")
    assert page2.status_code == 200
    body = page2.text
    for marker in ('id="usersRoot"', 'id="userKpiGrid"', 'id="userKpiTotal"', 'id="userKpiOnline"',
                   'id="userKpiAnomaly"', 'id="userKpiBanned"', 'data-kpi-filter="all"',
                   'data-kpi-filter="online"', 'data-kpi-filter="anomaly"',
                   'data-kpi-filter="banned"', 'id="userSearch"', 'id="userFilterSelect"',
                   'id="userSortSelect"', 'id="btnUserSortDir"', 'id="userListScroll"',
                   'id="usersTable"', 'id="userActionMenu"', 'data-menu-action="ban"',
                   'data-menu-action="unban"', 'id="userMenuChat"', 'id="userDrawer"',
                   'id="userTreePane"', 'id="userTreeScroll"', 'id="userTree"',
                   'id="userDrawerBody"', 'id="banModal"', 'id="banReasonTags"',
                   '/static/user-admin.js?v='):
        assert marker in body, f"用户管理独立页缺少 {marker}"
    # 取消「列表视图 | 裂变树视图」切换按钮
    assert "列表视图" not in body and "裂变树视图" not in body
    assert "btnUserViewList" not in body and "btnUserViewTree" not in body
    # 筛选下拉包含 7 项（全部/在线/异常标签/已封禁/星空助手/FRP助手/未绑定）
    for value, label in (("all", "全部"), ("online", "在线"), ("anomaly", "异常标签"),
                         ("banned", "已封禁"), ("app", "星空助手"), ("frp", "FRP助手"),
                         ("unbound", "未绑定")):
        assert f'<option value="{value}">{label}</option>' in body, f"筛选下拉缺少 {value}/{label}"
    # 排序下拉包含 4 项
    for value, label in (("created_at", "注册日期"), ("total_seconds", "在线时长"),
                         ("total_down_bytes", "累计流量"), ("downstream_count", "下游裂变人数")):
        assert f'<option value="{value}">{label}</option>' in body, f"排序下拉缺少 {value}/{label}"
    # 封禁弹窗时长四选一 + 原因快捷标签
    for label in ("1 天", "3 天", "1 个月（30 天）", "永久", "流量用量异常过大",
                  "账号违规共享或滥用", "频繁异常触发风控", "违反免责声明条款"):
        assert label in body, f"封禁弹窗缺少文案 {label}"
    # 零内联脚本（严格 CSP）与唯一顶栏标题
    assert body.count('<div class="topbar-title"') == 1
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body) == []
    # 普通用户仍然无法调用用户管理接口
    assert normal.get("/api/v1/admin/users").status_code == 403
    assert anon.get("/api/v1/admin/users").status_code == 401


# ================================================================ 3) 设置页回归 3 Tab
def test_settings_back_to_three_tabs(client, helpers):
    _register(client, helpers, "g14c-set-admin@example.com")
    _make_admin("g14c-set-admin@example.com")
    admin = _client_as(client.app, "g14c-set-admin@example.com")
    html = admin.get("/app/settings").text
    # Gate 17A：设置页重组为 5 个职责一一对应的一级 Tab（邀请码管理升格为独立导航入口）
    tabs = re.findall(r'data-settings-tab="([a-z]+)"', html)
    assert tabs == ["account", "site", "capability", "data", "samples", "env"], tabs
    labels = re.findall(r'data-settings-tab="[a-z]+">([^<]+)</button>', html)
    assert labels == ["账号", "站点", "能力接入", "数据与审核", "样本与识别", "运行环境"], labels
    panels = re.findall(r'data-settings-panel="([a-z]+)"', html)
    assert panels == ["account", "site", "capability", "data", "samples", "env"], panels
    # 用户管理面板与脚本已从设置页彻底移除
    assert 'id="panelUsers"' not in html and 'id="userModuleCard"' not in html
    assert "user-admin.js" not in html
    assert "用户详情" not in html
    # 邀请码管理已迁出到独立页面 /app/invites（零功能丢失）
    assert 'id="panelInvites"' not in html and 'id="invites-table"' not in html
    invites_html = admin.get("/app/invites").text
    assert 'id="panelInvites"' in invites_html and 'id="invites-table"' in invites_html
    assert 'id="btn-create-invites"' in invites_html
    js = _static("settings.js")
    assert "usersLoaded" not in js and "SfaUserAdmin" not in js
    # 普通用户设置页仅 1 个 Tab（账号）
    _register(client, helpers, "g14c-set-normal@example.com")
    normal = _client_as(client.app, "g14c-set-normal@example.com")
    n_html = normal.get("/app/settings").text
    n_tabs = re.findall(r'data-settings-tab="([a-z]+)"', n_html)
    assert n_tabs == ["account"], n_tabs


# ================================================================ 4) 列表排序、筛选与前端交互钩子
def test_users_list_sorting_filtering_and_frontend_hooks(env, client, helpers):
    # 管理员 + 三个普通用户：不同注册时间 / 在线时长 / 流量 / 下游裂变人数
    _register(client, helpers, "g14c-sort-admin@example.com")
    admin_id = _make_admin("g14c-sort-admin@example.com")
    now = db.now()
    db.ex("UPDATE users SET created_at = ? WHERE id = ?", (now - 300 * 86400, admin_id))

    _register(client, helpers, "g14c-sort-a@example.com")
    a_id = helpers.user_id("g14c-sort-a@example.com")
    _register(client, helpers, "g14c-sort-b@example.com")
    b_id = helpers.user_id("g14c-sort-b@example.com")
    # 测试端口池仅 3 个端口（admin/a/b 已占满），其余用户直接落库（无设备）
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}

    def _insert_user(email: str) -> int:
        nick = nicknames.pick_nickname(email, taken)
        taken.add(nick)
        return int(db.ex(
            "INSERT INTO users(email, role, status, disclaimer_version, disclaimer_at,"
            " disclaimer_accepted_at, active_channel, allowed_channel, nickname, created_at)"
            " VALUES (?, 'user', 'active', ?, ?, ?, '', 'any', ?, ?)",
            (email, "2026-12-15", now - 86400, now - 86400, nick, now - 86400)))

    c_id = _insert_user("g14c-sort-c@example.com")
    d_id = _insert_user("g14c-sort-d@example.com")
    # d 注册最早于普通用户（但晚于管理员），避免与 c 同时间戳干扰排序断言
    db.ex("UPDATE users SET created_at = ? WHERE id = ?", (now - 250 * 86400, d_id))
    # 注册时间：admin 最早，c 最新
    db.ex("UPDATE users SET created_at = ? WHERE id = ?", (now - 200 * 86400, a_id))
    db.ex("UPDATE users SET created_at = ? WHERE id = ?", (now - 100 * 86400, b_id))
    db.ex("UPDATE users SET created_at = ? WHERE id = ?", (now - 10 * 86400, c_id))
    # 在线时长（task_duration.total_seconds，无未结束会话）
    for uid, total in ((a_id, 5000), (b_id, 90000), (c_id, 30000)):
        db.ex("INSERT INTO task_duration(user_id, session_started_at, last_settle_at, total_seconds,"
              " updated_at) VALUES (?, 0, 0, ?, ?) ON CONFLICT(user_id) DO UPDATE SET"
              " session_started_at = 0, last_settle_at = 0, total_seconds = excluded.total_seconds",
              (uid, total, now))
    # 累计流量（注册时可能已自动落一条设备，统一 upsert 避免 frp_user 唯一约束冲突）
    for uid, port, down in ((a_id, 10211, 2 * 1024 ** 3), (b_id, 10212, 9 * 1024 ** 3),
                            (c_id, 10213, 4 * 1024 ** 3)):
        if db.q1("SELECT 1 FROM devices WHERE user_id = ? AND revoked_at = 0", (uid,)):
            db.ex("UPDATE devices SET total_down_bytes = ?, last_seen_at = ? WHERE user_id = ?",
                  (down, now - 120, uid))
        else:
            db.ex("INSERT INTO devices(user_id, name, platform, token_hash, secret_hash, frp_user,"
                  " remote_port, last_seen_at, total_down_bytes, created_at)"
                  " VALUES (?, '我的手机', 'harmony', ?, ?, ?, ?, ?, ?, ?)",
                  (uid, security.digest(f"tok{uid}"), security.digest(f"sec{uid}"), f"sort{uid}",
                   port, now - 120, down, now - 86400))
    # 客户端通道：a=app, b=frp, c 未绑定
    db.ex("UPDATE users SET active_channel = 'app' WHERE id = ?", (a_id,))
    db.ex("UPDATE users SET active_channel = 'frp' WHERE id = ?", (b_id,))
    # 下游裂变人数：a 邀请 2 人（b、c），b 邀请 1 人（新用户），c 0 人
    def _invite(owner, child, code):
        db.ex("INSERT INTO invite_codes(code, max_uses, used_count, expires_at, created_by,"
              " owner_user_id, used_by_user_id, used_at, source, created_at)"
              " VALUES (?, 1, 1, 0, ?, ?, ?, ?, 'user_personal', ?)",
              (code, owner, owner, child, now - 1000, now - 2000))

    _invite(a_id, b_id, "G14C-SORT-0001")
    _invite(a_id, c_id, "G14C-SORT-0002")
    _invite(b_id, d_id, "G14C-SORT-0003")
    db.ex("UPDATE users SET active_channel = '' WHERE id = ?", (c_id,))

    admin = _client_as(client.app, "g14c-sort-admin@example.com")
    # 排序：注册日期 降序 → c, b, a, admin
    r = admin.get("/api/v1/admin/users?sort_by=created_at&order=desc").json()
    assert r["ok"] is True and r["sort_by"] == "created_at" and r["order"] == "desc"
    created_desc = [it["id"] for it in r["items"]]
    assert created_desc[:3] == [c_id, b_id, a_id]
    assert created_desc.index(admin_id) == len(created_desc) - 1
    # 注册日期 升序 → admin 最前
    r = admin.get("/api/v1/admin/users?sort_by=created_at&order=asc").json()
    created_asc = [it["id"] for it in r["items"]]
    assert created_asc[0] == admin_id
    assert created_asc.index(a_id) < created_asc.index(b_id) < created_asc.index(c_id)
    # 在线时长 降序 / 升序
    desc = [it["id"] for it in admin.get(
        "/api/v1/admin/users?sort_by=total_seconds&order=desc").json()["items"]]
    assert desc.index(b_id) < desc.index(c_id) < desc.index(a_id)
    asc = [it["id"] for it in admin.get(
        "/api/v1/admin/users?sort_by=total_seconds&order=asc").json()["items"]]
    assert asc.index(a_id) < asc.index(c_id) < asc.index(b_id)
    # 累计流量 降序 / 升序
    desc = [it["id"] for it in admin.get(
        "/api/v1/admin/users?sort_by=total_down_bytes&order=desc").json()["items"]]
    assert desc.index(b_id) < desc.index(c_id) < desc.index(a_id)
    asc = [it["id"] for it in admin.get(
        "/api/v1/admin/users?sort_by=total_down_bytes&order=asc").json()["items"]]
    assert asc.index(a_id) < asc.index(c_id) < asc.index(b_id)
    # 下游裂变人数 降序 / 升序（a 直邀 2 → b 直邀 1 → c/admin 0）
    desc_items = admin.get("/api/v1/admin/users?sort_by=downstream_count&order=desc").json()["items"]
    desc = [it["id"] for it in desc_items]
    assert desc.index(a_id) < desc.index(b_id) < desc.index(c_id)
    assert desc_items[0]["id"] == a_id and desc_items[0]["downstream_count"] == 2
    asc = [it["id"] for it in admin.get(
        "/api/v1/admin/users?sort_by=downstream_count&order=asc").json()["items"]]
    assert asc.index(c_id) < asc.index(b_id) < asc.index(a_id)
    # 非法 sort_by / order 回退到安全默认
    fallback = admin.get("/api/v1/admin/users?sort_by=drop_table&order=sideways").json()
    assert fallback["sort_by"] == "created_at" and fallback["order"] == "desc"
    # 筛选：星空助手 / FRP助手 / 未绑定 / 在线 / 异常标签 / 已封禁
    app_items = admin.get("/api/v1/admin/users?status=app").json()["items"]
    assert [it["id"] for it in app_items] == [a_id]
    frp_items = admin.get("/api/v1/admin/users?status=frp").json()["items"]
    assert [it["id"] for it in frp_items] == [b_id]
    unbound_items = admin.get("/api/v1/admin/users?status=unbound").json()["items"]
    unbound_ids = {it["id"] for it in unbound_items}
    assert c_id in unbound_ids and a_id not in unbound_ids and b_id not in unbound_ids
    assert admin.get("/api/v1/admin/users?status=banned").json()["items"] == []
    assert admin.get("/api/v1/admin/users?status=bogus").json()["status"] == "all"
    # 搜索 + 排序组合
    combined = admin.get(
        "/api/v1/admin/users?q=g14c-sort-a@example.com&sort_by=total_seconds&order=desc").json()
    assert [it["id"] for it in combined["items"]] == [a_id]
    # 封禁 a 后：已封禁筛选命中、KPI 汇总封禁数 +1、异常筛选联动（已封禁不要求标签）
    db.ex("UPDATE users SET banned_until = -1, ban_reason = '违规', banned_at = ? WHERE id = ?",
          (now, a_id))
    banned_items = admin.get("/api/v1/admin/users?status=banned").json()["items"]
    assert [it["id"] for it in banned_items] == [a_id]
    assert banned_items[0]["banned"] is True and banned_items[0]["ban"]["permanent"] is True
    summary = admin.get("/api/v1/admin/users").json()["summary"]
    assert summary["total"] >= 5 and summary["banned"] == 1
    # 聚合层直调：未绑定筛选与排序字段白名单
    assert user_admin.list_users(status="unbound")["status"] == "unbound"
    assert user_admin.list_users(sort_by="bogus")["sort_by"] == "created_at"
    assert user_admin.list_users(sort_by="total_seconds", order="asc")["order"] == "asc"

    # 前端脚本关键钩子（KPI 筛选联动 / 排序 / ⋯ 菜单 / 聊天链接 / 双栏抽屉 / 隐藏滚动条）
    js = _static("user-admin.js")
    for token in ("data-kpi-filter", "setFilter", "syncKpiActive", "userFilterSelect",
                  "userSortSelect", "btnUserSortDir", "setSort", "sort_by", "order=",
                  "data-user-menu", "openActionMenu", "closeActionMenu", "userActionMenu",
                  "data-menu-action", "/app/chat?dm=", "data-tree-node", "selectDetail",
                  "paintTree", "paintDetail", "paintQuickActions", "userDrawerQuick",
                  "data-drawer-ban", "data-drawer-unban", "openDrawer", "openBanModal",
                  "window.SfaConfirm.open", "ai-diagnose"):
        assert token in js, f"user-admin.js 缺少 {token}"
    # 模板：三点菜单按钮 + 双栏结构 + 隐藏滚动条
    tpl = _template("users.html")
    assert "⋯" in tpl
    assert 'class="user-drawer-split"' in tpl
    assert 'id="userTreePane"' in tpl and 'id="userDrawerBody"' in tpl
    assert 'id="userListScroll"' in tpl
    assert tpl.count("data-kpi-filter=") == 4
    css = _static("app.css")
    for token in (".user-list-scroll", ".user-tree-scroll", ".user-drawer-body",
                  "scrollbar-width: none", "::-webkit-scrollbar", ".user-kpi.on",
                  ".user-kpi:hover", "translateY(-2px)", ".user-action-menu",
                  ".node-tree-item.active", ".user-drawer-split"):
        assert token in css, f"app.css 缺少 {token}"
    # 列表滚动容器与双栏两栏均隐藏原生滚动条
    for cls in (".user-list-scroll", ".user-tree-scroll", ".user-drawer-body"):
        block = css[css.index(cls + " {"):]
        block = block[:block.index("}")]
        assert "scrollbar-width: none" in block, f"{cls} 必须隐藏原生滚动条"
    # 双栏抽屉宽度约 820px~900px（桌面端 860px）
    drawer = css[css.index(".user-drawer {"):]
    drawer = drawer[:drawer.index("}")]
    assert "width: min(860px" in drawer
    # 聊天页支持 ?dm=<user_id> 直达私聊
    chat_js = _static("chat.js")
    assert "URLSearchParams" in chat_js and "get('dm')" in chat_js
    assert "'dm:' + dmId" in chat_js
    # Gate 17A：私聊「查看用户」不再跳页，改为本页打开与群名片一致的用户详情弹窗
    assert "/app/users#users-" not in chat_js
    assert "openMemberCard(peerId)" in chat_js
    # 设置页脚本不再引用用户管理
    settings_js = _static("settings.js")
    assert "SfaUserAdmin" not in settings_js
    # 保留既有封禁 API 行为（门禁回归）
    normal = _client_as(client.app, "g14c-sort-b@example.com")
    assert normal.get("/api/v1/admin/users").status_code == 403
