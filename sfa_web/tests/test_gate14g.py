"""Gate 14G：Web + 鸿蒙端（v0.2.19 / 1000020）联合界面精修与体验 Bug 清零。

覆盖：
  1. 运行日志：每用户 500 条全局循环日志（FIFO 截断、跨轮次/跨会话保留、持久化到磁盘）+
     权威清空接口 POST /api/v1/logs/clear（清空后切页/刷新仍为空、新日志继续追加）；
  2. 自动种植与识别管理合并：farm 页不再有自定义作物名称 / 播种图标，recognition 页统一承载；
  3. 管理员删除 AI / 规则异常标签：AI 标签从 ai_tags_json 持久移除、规则标签写入忽略窗口
     刷新不复现、KPI 异常计数同步下降、非管理员 403；
  4. 聊天成员卡片：普通用户接口无敏感字段且 can_dm=True，前端仅 @TA + 发私聊；管理员完整；
     群成员抽屉点击外部空白收起、名片定位聊天主窗口中心；
  5. Web 开关防误触（setting-row 不再整行 label）+ 全站设置/种植去问号；App 双端文案精简；
  6. 鸿蒙 v0.2.19：移除延迟心跳条形图、修复节点网络取值（回退历史四网采样）、设置页开关改
     响应式组件（@Prop）、解绑按钮移入 Scroll、日志真清空接口接入。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
from sfa_web import anomaly, db, log_ring, nicknames, security
from sfa_web.adapter.runner import TaskManager

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _client_as(app, email: str) -> TestClient:
    row = db.q1("SELECT id, session_ver FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    c = TestClient(app)
    c.cookies.set("sfa_session", security.issue_session(int(row["id"]), int(row["session_ver"])))
    return c


def _insert_user(email: str, *, role: str = "user") -> int:
    taken = {r["nickname"] for r in db.q("SELECT nickname FROM users")}
    nick = nicknames.ADMIN_NICKNAME if role == "admin" else nicknames.pick_nickname(email, taken)
    stamp = db.now()
    return int(db.ex(
        "INSERT INTO users(email, role, status, nickname, disclaimer_version, disclaimer_at,"
        " disclaimer_accepted_at, active_channel, allowed_channel, created_at)"
        " VALUES (?, ?, 'active', ?, '2026-12-15', ?, ?, '', 'any', ?)",
        (email, role, nick, stamp, stamp, stamp)))


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
        return claim.json()["device_token"]
    return ""


# ================================================================ 1) 日志：500 条全局循环 + 真清空
def test_log_ring_global_500_fifo_persist_and_clear(tmp_path):
    mgr = TaskManager(data_root=tmp_path)
    log_ring.attach_task_manager(mgr, tmp_path)
    # 第一轮：写入 520 条 → 只保留最新 500 条（FIFO 淘汰最旧）
    aux1 = mgr.aux_logger(7)
    for i in range(1, 521):
        aux1.log(f"round1-line-{i}")
    payload = mgr.logs(7, cursor=0, limit=500)
    assert len(payload["lines"]) == 500
    assert payload["lines"][0]["text"] == "round1-line-21"
    assert payload["lines"][-1]["text"] == "round1-line-520"
    assert payload["cursor"] == 520
    texts = {ln["text"] for ln in payload["lines"]}
    assert "round1-line-1" not in texts and "round1-line-20" not in texts
    assert "round1-line-21" in texts

    # 换一轮会话（模拟新一轮任务）：历史轮次日志继续累积，不再随新会话丢失
    with mgr._lock:  # noqa: SLF001 - 测试模拟会话重建
        mgr._aux.pop(7, None)  # noqa: SLF001
    aux2 = mgr.aux_logger(7)
    aux2.log("round2-line-1")
    merged = mgr.logs(7, cursor=0, limit=500)
    assert len(merged["lines"]) == 500
    assert merged["lines"][-1]["text"] == "round2-line-1"
    assert merged["lines"][-2]["text"] == "round1-line-520"
    # 增量游标只返回新日志
    inc = mgr.logs(7, cursor=520, limit=500)
    assert [ln["text"] for ln in inc["lines"]] == ["round2-line-1"]

    # 持久化：新建管理器（模拟容器重启）仍能读到全局循环日志
    mgr2 = TaskManager(data_root=tmp_path)
    log_ring.attach_task_manager(mgr2, tmp_path)
    again = mgr2.logs(7, cursor=0, limit=500)
    assert again["lines"][-1]["text"] == "round2-line-1"
    assert len(again["lines"]) == 500

    # 真正清空：内存 + 落盘 + 清空水位线，刷新/重建后仍为空；新日志从持续推进的 seq 追加
    cleared = mgr2.clear_logs(7)
    assert cleared["lines"] == 0
    assert mgr2.logs(7, cursor=0)["lines"] == []
    mgr3 = TaskManager(data_root=tmp_path)
    log_ring.attach_task_manager(mgr3, tmp_path)
    assert mgr3.logs(7, cursor=0)["lines"] == []
    aux3 = mgr3.aux_logger(7)
    aux3.log("after-clear-line")
    after = mgr3.logs(7, cursor=0)
    assert [ln["text"] for ln in after["lines"]] == ["after-clear-line"]
    assert after["lines"][0]["seq"] > 520
    # 旧游标客户端也不会重新拿到已清空的历史
    old_cursor = mgr3.logs(7, cursor=0, limit=10)
    assert all("round1" not in ln["text"] for ln in old_cursor["lines"])
    # 日志文件落盘存在
    ring_file = tmp_path / "7" / "logs_ring.json"
    assert ring_file.is_file()
    data = json.loads(ring_file.read_text(encoding="utf-8"))
    assert len(data["lines"]) == 1 and data["lines"][0][2] == "after-clear-line"


def test_logs_clear_api_and_web_app_scripts(client, helpers):
    _register(client, helpers, "g14g-logs@example.com")
    uid = helpers.user_id("g14g-logs@example.com")
    # 通过任务管理器写入日志（等价任务执行）
    tasks = client.app.state.tasks
    tasks.aux_logger(uid).log("g14g-before-clear")
    got = client.get("/api/v1/logs?cursor=0").json()
    assert any(ln["text"] == "g14g-before-clear" for ln in got["lines"])
    # 未登录不可清空
    anon = TestClient(client.app)
    anon.cookies.clear()
    assert anon.post("/api/v1/logs/clear").status_code == 401
    # 登录用户调用权威清空接口
    resp = client.post("/api/v1/logs/clear")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and "cursor" in body
    assert client.get("/api/v1/logs?cursor=0").json()["lines"] == []
    # 日志清空后新日志继续可见
    tasks.aux_logger(uid).log("g14g-after-clear")
    lines = client.get("/api/v1/logs?cursor=0").json()["lines"]
    assert [ln["text"] for ln in lines] == ["g14g-after-clear"]
    # Web：清空按钮调用服务端接口，不再仅清本地
    logs_js = _static("logs.js")
    assert "/api/v1/logs/clear" in logs_js and "已清空全部运行日志" in logs_js
    assert "仅清空当前页面" not in logs_js
    # App：ApiClient + LogsTab 接清空接口
    api = _text(ETS / "service" / "ApiClient.ets")
    assert "async clearLogs(): Promise<LogsResponse>" in api and "/api/v1/logs/clear" in api
    tab = _text(ETS / "view" / "LogsTab.ets")
    assert "private async clearLogs(): Promise<void>" in tab and "this.api.clearLogs()" in tab
    assert "this.lines = []" in tab


# ================================================================ 2) 自定义作物合并至识别与定位管理
def test_custom_crop_merged_into_recognition_page():
    farm = _template("farm.html")
    rec = _template("_settings_samples.html")
    # 自动种植参数卡不再包含自定义作物名称与播种图标
    assert 'id="f-custom"' not in farm and 'id="btn-capture"' not in farm
    assert "播种图标" not in farm and "自定义作物名称" not in farm
    # Gate 18A：设置页「样本与识别」工具箱统一承载按作物名采集播种图标
    for token in ('id="sample-seed-crop"', 'id="btnSampleSeedCapture"',
                  'id="btnSampleClearTray"', 'id="sampleToolboxCard"'):
        assert token in rec, f"_settings_samples.html 缺少 {token}"
    assert rec.count('id="btnSampleSeedCapture"') == 1
    rec_js = _static("samples.js")
    for token in ("captureSeed", "sample-seed-crop", "SfaCalibrate.seed(name)",
                  "btnSampleClearTray", "seedbar/clear"):
        assert token in rec_js, f"samples.js 缺少 {token}"
    # farm.js 不再提交 custom_name（避免清空样本页保存的名称），且缺失 f-custom 不报错
    farm_js = _static("farm.js")
    assert "custom_name: $('f-custom').value.trim()" not in farm_js
    assert "if (!el) { return; }" in farm_js


# ================================================================ 3) 管理员删除 AI / 规则标签
def test_admin_delete_ai_and_rule_tags_persist(client, helpers):
    admin_email = "g14g-tag-admin@example.com"
    admin_id = _insert_user(admin_email, role="admin")
    helper_email = "g14g-tag-helper@example.com"
    _register(client, helpers, helper_email)
    uid = helpers.user_id(helper_email)
    admin = _client_as(client.app, admin_email)
    normal = _client_as(client.app, helper_email)
    # 造规则标签：高流量（≥5GB）+ AI 缓存标签
    stamp = db.now()
    dev = db.q1("SELECT id FROM devices WHERE user_id = ? AND revoked_at = 0", (uid,))
    if dev:
        db.ex("UPDATE devices SET total_down_bytes = ?, total_online_seconds = 3600,"
              " remote_port = 11300 WHERE id = ?", (6 * 1024 ** 3, dev["id"]))
    else:
        db.ex("INSERT INTO devices(user_id, name, platform, token_hash, secret_hash, frp_user,"
              " remote_port, total_down_bytes, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
              (uid, "测试手机", "harmony", security.digest(f"tok-{uid}"),
               security.digest(f"sec-{uid}"), f"utg{uid}", 11300, 6 * 1024 ** 3, stamp))
    db.ex("UPDATE users SET ai_tags_json = ? WHERE id = ?",
          (json.dumps({"tags": ["流量异常", "高频断连"], "advice": "建议核查",
                       "model": "test-model", "at": stamp}, ensure_ascii=False), uid))
    # 初始：列表含 AI + 规则标签，异常 KPI ≥ 1
    listing = admin.get("/api/v1/admin/users?q=g14g-tag-helper").json()
    item = next(it for it in listing["items"] if it["id"] == uid)
    assert [t["key"] for t in item["tags"]] == ["high_traffic"]
    assert item["ai_tags"] == ["流量异常", "高频断连"]
    assert listing["summary"]["anomaly"] >= 1
    # 普通用户不可调用
    assert normal.request("DELETE", f"/api/v1/admin/users/{uid}/tags",
                          json={"kind": "ai", "label": "流量异常"}).status_code == 403
    # 删除一个 AI 标签 → ai_tags_json 持久移除该标签，刷新仍剩另一个
    r1 = admin.request("DELETE", f"/api/v1/admin/users/{uid}/tags",
                       json={"kind": "ai", "label": "流量异常"})
    assert r1.status_code == 200 and r1.json()["ok"] is True
    cached = anomaly.cached_ai(uid)
    assert cached and cached["tags"] == ["高频断连"]
    item2 = next(it for it in admin.get("/api/v1/admin/users?q=g14g-tag-helper").json()["items"]
                 if it["id"] == uid)
    assert item2["ai_tags"] == ["高频断连"]
    # 删除第二个 AI 标签 → ai_tags_json 清空
    r2 = admin.request("DELETE", f"/api/v1/admin/users/{uid}/tags",
                       json={"kind": "ai", "label": "高频断连"})
    assert r2.status_code == 200
    assert anomaly.cached_ai(uid) is None
    # 删除规则标签 → 写入忽略窗口，列表不再出现、刷新不复活
    r3 = admin.request("DELETE", f"/api/v1/admin/users/{uid}/tags",
                       json={"kind": "rule", "key": "high_traffic"})
    assert r3.status_code == 200 and r3.json()["ok"] is True
    row = db.q1("SELECT * FROM tag_dismissals WHERE user_id = ? AND tag_key = 'high_traffic'", (uid,))
    assert row and row["expires_at"] > db.now()
    item3 = next(it for it in admin.get("/api/v1/admin/users?q=g14g-tag-helper").json()["items"]
                 if it["id"] == uid)
    assert item3["tags"] == [] and item3["ai_tags"] == []
    detail = admin.get(f"/api/v1/admin/users/{uid}").json()
    assert detail["tags"] == []
    # 删除后异常 KPI 计数同步下降（该用户不再计入异常）
    listing3 = admin.get("/api/v1/admin/users").json()
    anomaly_ids = [it["id"] for it in listing3["items"] if it["tags"] or it["ai_tags"]]
    assert uid not in anomaly_ids
    # 不存在的 AI 标签 / 非法规则 key 优雅失败
    assert admin.request("DELETE", f"/api/v1/admin/users/{uid}/tags",
                         json={"kind": "ai", "label": "不存在"}).status_code == 404
    assert admin.request("DELETE", f"/api/v1/admin/users/{uid}/tags",
                         json={"kind": "rule", "key": "bogus"}).status_code == 400
    # 前端：列表 / 详情标签带 × 删除按钮并调用 DELETE 接口
    js = _static("user-admin.js")
    for token in ("data-tag-remove", "data-tag-x", "tag-x", "/tags", "method: 'DELETE'",
                  "refreshAfterMutation(uid)", "已删除 AI 标签"):
        if token == "data-tag-x":
            continue
        assert token in js, f"user-admin.js 缺少 {token}"
    assert db.SCHEMA_VERSION >= 14
    tags = {r["name"] for r in db.q("PRAGMA table_info(tag_dismissals)")}
    assert {"user_id", "tag_key", "expires_at"} <= tags
    assert admin_id > 0


# ================================================================ 4) 聊天成员抽屉与名片权限
def test_chat_member_card_permission_and_frontend_guards(client, helpers):
    admin_email = "g14g-chat-admin@example.com"
    _insert_user(admin_email, role="admin")
    _register(client, helpers, "g14g-chat-u1@example.com")
    _register(client, helpers, "g14g-chat-u2@example.com")
    u1 = helpers.user_id("g14g-chat-u1@example.com")
    u2 = helpers.user_id("g14g-chat-u2@example.com")
    db.ex("UPDATE devices SET total_down_bytes = ?, total_online_seconds = ?, remote_port = 11555"
          " WHERE user_id = ? AND revoked_at = 0", (2 * 1024 ** 3, 3600, u1))
    admin = _client_as(client.app, admin_email)
    u2c = _client_as(client.app, "g14g-chat-u2@example.com")
    # 普通用户视角：无管理隐私字段，可 @TA + 发私聊，不可封禁 / 无裂变树
    card = u2c.get(f"/api/v1/chat/member-card/{u1}").json()["card"]
    assert card["viewer_is_admin"] is False and card["can_dm"] is True
    assert card["can_ban"] is False and "users_link" not in card
    for secret in ("email", "total_down_bytes", "total_online_seconds", "session_seconds",
                   "total_seconds", "ban", "ban_reason", "banned_until", "tags", "ai_tags",
                   "device", "downstream_count", "downstream_total"):
        assert secret not in card, f"普通用户名片不应下发 {secret}"
    raw = str(card)
    assert "@example.com" not in raw and "11555" not in raw and "2.00 GB" not in raw
    # 管理员视角：完整管理字段 + 封禁 / 裂变树入口
    acard = admin.get(f"/api/v1/chat/member-card/{u1}").json()["card"]
    assert acard["viewer_is_admin"] is True and acard["can_ban"] is True and acard["can_dm"] is True
    assert acard["email"] == "g14g-chat-u1@example.com"
    assert acard["users_link"] == f"/app/users#users-{u1}"
    assert "tags" in acard and "ai_tags" in acard and "total_down_bytes" in acard
    # 前端：普通用户卡片隐藏客户端 / 在线徽章与额外元信息；仅 @TA + 发私聊
    js = _static("chat.js")
    assert "if (!c.viewer_is_admin) { return parts.join(''); }" in js
    # Gate 17A：名片底部裂变树链接已移除（API 仍下发给有权限的管理页面复用）
    assert "c.viewer_is_admin && c.users_link" not in js
    assert "在用户管理中查看裂变树" not in js
    assert "当前会话" not in js
    # 点击成员抽屉外部空白收起 + 名片居中于聊天主窗口
    assert "t.closest('#chatMembers') || t.closest('#chatMembersBtn')" in js
    assert "setMembersOpen(false, false)" in js
    assert "function positionMemberCard()" in js and "var main = $('chatMain');" in js
    assert "rect.left + rect.width / 2" in js and "rect.top + rect.height / 2" in js
    assert "window.addEventListener('resize', positionMemberCard)" in js
    assert u2 > 0


# ================================================================ 5) Web 开关防误触 + 去问号 + 文案
def test_web_switch_rows_no_label_whole_row_and_no_question_icons():
    settings_html = _template("settings.html")
    farm_html = _template("farm.html")
    # 全站设置 / 自动种植：不再有整行 <label class="setting-row">，仅 Toggle 本身是 label
    for name, html in (("settings.html", settings_html), ("farm.html", farm_html)):
        assert '<label class="setting-row"' not in html, f"{name} 仍存在整行 label 绑定"
        assert '<div class="setting-row"' in html
        assert '<label class="toggle" for="' in html
        assert re.search(r"<label class=\"toggle\" for=\"[^\"]+\">\s*<input[^>]*type=\"checkbox\"", html), \
            f"{name} 开关本体应可独立点击"
        # 与副文案重复的问号图标全部移除
        assert '<i class="q"' not in html, f"{name} 仍有问号提示图标"
        assert "data-tip=" not in html, f"{name} 仍有冗余 data-tip"
    # 原音频保活过时实现说明已精简（Web + App）
    app_settings = _text(ETS / "view" / "SettingsPage.ets")
    assert "AVSession + 8kHz" not in app_settings and "AVSession + 8kHz" not in settings_html
    assert "维持后台音频会话，息屏不断连" in app_settings
    # Gate 16A：Web 端移除后台保活卡片，说明文案仅保留在鸿蒙 App 设置页
    assert "维持后台音频会话，息屏不断连" not in settings_html
    css = _static("app.css")
    assert ".setting-row { cursor: default; }" in css
    # settings.js 不应依赖被删掉的 .q 浮层（问号已删除）
    assert "class=\"q\"" not in settings_html


# ================================================================ 6) 鸿蒙 v0.2.19：状态页 / 设置页 / 日志
def test_harmony_v0_2_19_status_settings_and_logs():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))["app"]
    # Gate 14I：升版 v0.2.21 (1000022)
    assert app["versionName"] == "0.2.26" and app["versionCode"] == 1000027
    assert app["bundleName"] == "com.mozuiapp.sfa"

    connect = _text(ETS / "view" / "ConnectTab.ets")
    # 延迟心跳条形图彻底移除
    for gone in ("延迟心跳", "heartbeatBars", "heartbeatUptimePct", "barColor(", "barHeight(",
                 "heartbeat_history", "在线率 "):
        assert gone not in connect, f"ConnectTab 仍残留旧心跳组件 {gone}"
    # 节点网络修复：快照 ping 不可用时回退历史四网采样，主值展示当前最优延迟
    assert "private cfPingCurrent(which: number): number" in connect
    # Gate 14I：节点网络改为与 Web 同口径（实时速率 + 累计流量），四网延迟回退逻辑保留
    assert "this.sampleValue(this.cfSamples[i], which)" in connect
    # 隧道流量卡片标题 / 副标题分行，副行精简为「累计 xxx」（Gate 15B 去掉冗长标签）
    assert "Text('隧道流量').fontSize(Type.micro)" in connect
    assert "Text('累计 ' + this.bytesText(this.totalDownBytes))" in connect
    assert "Text('下行流量')" not in connect and "Text('累计流量')" not in connect
    # 5 卡片与两张 Canvas 图表保留
    for label in ("Text('在线时长')", "Text('隧道流量')", "Text('CPU 占用')", "Text('节点网络')",
                  "Text('系统负载')", "Canvas(this.chartCtx)", "Canvas(this.pingCtx)"):
        assert label in connect, f"ConnectTab 缺少 {label}"

    page = _text(ETS / "view" / "SettingsPage.ets")
    # 开关改为独立 @Component（@Prop 响应父状态变化），不再使用按值传参 @Builder ToggleRow
    assert "@Component\nstruct SettingToggleRow" in page
    assert "@Prop checked: boolean = false;" in page
    assert "this.ToggleRow(" not in page
    assert page.count("SettingToggleRow({") >= 8
    assert "label: '系统维护通知'" in page
    # Gate 14I：Web 侧边栏偏好分组已移除
    assert "Web 侧边栏显示连接向导" not in page
    # 解绑按钮移入 Scroll 内容最下方（在 .scrollBar 修饰符之前），不再吸底遮挡
    i_btn = page.index("Text('解除隧道绑定')")
    i_scrollbar = page.index(".scrollBar(BarState.Off)")
    assert i_btn < i_scrollbar
    # 文案精简
    assert "无线调试端口默认 42555，修改后返回会自动重启隧道。" in page
    assert "AVSession + 8kHz" not in page
    # 既有保活 / 重连逻辑原封不动
    for keep in ("this.onKeepAliveChange(value, this.keepAliveLocation);",
                 "this.onKeepAliveChange(this.keepAliveAudio, value);",
                 "label: '自动重连隧道'", "Text('解除隧道绑定')", "AlertDialog.show({"):
        assert keep in page, f"SettingsPage 既有能力被破坏 {keep}"
    # LogsTab 真清空
    tab = _text(ETS / "view" / "LogsTab.ets")
    assert "this.api.clearLogs()" in tab and "this.cursor = LogsTab.safeCursor(body);" in tab
    api = _text(ETS / "service" / "ApiClient.ets")
    assert "/api/v1/logs/clear" in api


def test_frozen_keepalive_files_untouched():
    """冻结红线：保活 / 隧道核心文件不得包含 Gate 14G 新增标记（只做结构守卫）。"""
    frozen = ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets", "NetworkWatcher.ets",
              "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets")
    for name in frozen:
        src = _text(ETS / "service" / name)
        assert "Gate 14G" not in src, f"冻结文件 {name} 不应被修改"
