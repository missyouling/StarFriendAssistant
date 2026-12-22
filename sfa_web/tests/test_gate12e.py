"""Gate 12E：CF-Server-Monitor 监控接入（负载+Ping 双交互图 + CPU/网络/负载 3 卡）。

覆盖：
  1. 管理员配置读写：enabled / base_url / server_id / app_password（enc:v1: 加密存储 + 掩码回显）
     / default_hours 白名单；未配置时 GET /api/monitor/cf 返回 {"enabled": false}；
  2. /api/monitor/cf 字段归一化（cpu / arch / cpu_cores / load_avg / net_* / ping 三态）、
     30 秒缓存命中（重复请求只调用上游 1 次）、上游超时 stale 降级、hours 白名单校验；
  3. 普通登录用户可访问 /api/monitor/cf；管理员配置接口仍受管理员权限保护（403）；
  4. /app/status 模板包含负载/Ping 双图 + 时间窗胶囊 + CPU/网络/负载 3 卡 + cf-monitor.js，
     未启用时无感回退原版结构；仓库无硬编码私有监控域名或节点 UUID。
"""
from __future__ import annotations

import json
from pathlib import Path

from sfa_web import cf_monitor, crypto, db, system_settings

ROOT = Path(__file__).resolve().parents[2]
TEST_BASE = "https://monitor.example.test"
TEST_NODE = "11111111-2222-3333-4444-555555555555"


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
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row, f"用户 {email} 不存在"
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


def _configure(**values):
    system_settings.update({"cf_monitor_enabled": True, "cf_monitor_base_url": TEST_BASE,
                            "cf_monitor_server_id": TEST_NODE, **values})


# 真实 API 字段结构（来自 CF-Server-Monitor 官方 API 文档）
SERVER_SAMPLE = {
    "id": TEST_NODE,
    "name": "NZ-Edge",
    "cpu": 23.0,
    "cpu_cores": 2,
    "arch": "arm64",
    "load_avg": "0.66 0.49 0.50",
    "net_in_speed": 5632,
    "net_out_speed": 6451,
    "net_rx": 42412892160,
    "net_tx": 18897952768,
    "ping_ct": 118,
    "ping_cu": 0,
    "ping_cm": None,
    "ping_bd": False,
    "loss_ct": 0,
    "loss_cu": 0,
    "last_updated": 1737638400000,
    "timestamp": 1737600000000,
}

HISTORY_SAMPLE = [
    {"timestamp": 1737638400000, "cpu": 23.0, "load_avg": "0.66 0.49 0.50",
     "ping_ct": 118, "ping_cu": 0, "ping_cm": None, "ping_bd": False},
    {"timestamp": 1737638460000, "cpu": 21.5, "load_avg": "0.62 0.47 0.49",
     "ping_ct": 120, "ping_cu": None, "ping_cm": None, "ping_bd": False},
    {"timestamp": 1737638520000, "cpu": 25.0, "load_avg": "0.76 0.62 0.54",
     "ping_ct": 0, "ping_cu": 12, "ping_cm": 45, "ping_bd": False},
]


# ================================================================ 1) 管理员配置读写
def test_admin_cf_settings_save_encrypt_and_mask(client, helpers):
    _register(client, helpers, "g12e-admin@example.com")
    _make_admin("g12e-admin@example.com")
    cf_monitor.clear_cache()

    saved = client.patch("/api/v1/admin/settings", json={
        "cf_monitor_enabled": True,
        "cf_monitor_base_url": TEST_BASE + "/",
        "cf_monitor_server_id": TEST_NODE,
        "cf_monitor_app_password": "super-secret-pass",
        "cf_monitor_default_hours": "0.5",
    }).json()
    assert saved["ok"] is True, saved
    settings = saved["settings"]
    # 密码不回显明文：只给掩码与 has_* 标记
    assert "cf_monitor_app_password" not in settings
    assert settings["cf_monitor_has_app_password"] is True
    assert settings["cf_monitor_app_password_masked"] == "sup****pass"
    assert "super-secret-pass" not in json.dumps(saved, ensure_ascii=False)
    # Base URL 去尾斜杠；默认时间窗规范为白名单字符串
    assert settings["cf_monitor_base_url"] == TEST_BASE
    assert settings["cf_monitor_default_hours"] == "0.5"
    assert settings["cf_monitor_configured"] is True
    # 数据库里存的是 enc:v1: 密文
    row = db.q1("SELECT value FROM system_settings WHERE key = 'cf_monitor_app_password'")
    assert row["value"].startswith(crypto.PREFIX)
    assert crypto.decrypt(row["value"]) == "super-secret-pass"
    # 留空提交不覆盖原密码
    client.patch("/api/v1/admin/settings", json={"cf_monitor_app_password": ""})
    row2 = db.q1("SELECT value FROM system_settings WHERE key = 'cf_monitor_app_password'")
    assert crypto.decrypt(row2["value"]) == "super-secret-pass"
    # 非法时间窗 / 非法地址被拒
    bad_hours = client.patch("/api/v1/admin/settings", json={"cf_monitor_default_hours": "12"})
    assert bad_hours.status_code == 400
    bad_url = client.patch("/api/v1/admin/settings", json={"cf_monitor_base_url": "ftp://x"})
    assert bad_url.status_code == 400
    bad_id = client.patch("/api/v1/admin/settings", json={"cf_monitor_server_id": "a b/c"})
    assert bad_id.status_code == 400


def test_monitor_cf_disabled_when_not_configured(client, helpers):
    _register(client, helpers, "g12e-disabled@example.com", bind=True)
    cf_monitor.clear_cache()
    body = client.get("/api/monitor/cf").json()
    assert body == {"enabled": False}
    # 只开开关不填地址/节点，仍视为未配置
    system_settings.update({"cf_monitor_enabled": True})
    assert client.get("/api/monitor/cf").json() == {"enabled": False}


def test_admin_cf_test_endpoint_requires_admin_and_reports_name(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-normal@example.com")
    # 普通用户访问管理接口 403
    assert client.get("/api/v1/admin/settings").status_code == 403
    assert client.patch("/api/v1/admin/settings", json={"cf_monitor_enabled": True}).status_code == 403
    assert client.post("/api/v1/admin/settings/cf/test", json={}).status_code == 403

    _make_admin("g12e-normal@example.com")
    _configure()
    monkeypatch.setattr(cf_monitor, "_fetch_json", lambda url, **kw: (
        SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE))
    result = client.post("/api/v1/admin/settings/cf/test", json={}).json()
    assert result["ok"] is True
    assert result["server_name"] == "NZ-Edge"
    assert result["history_points"] == 3


# ================================================================ 2) 代理归一化 / 三态 / 缓存 / 降级
def test_monitor_cf_normalizes_snapshot_history_and_ping_tri_state(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-data@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure()
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE

    monkeypatch.setattr(cf_monitor, "_fetch_json", fake_fetch)
    body = client.get("/api/monitor/cf").json()
    assert body["enabled"] is True
    assert body["stale"] is False
    assert body["hours"] == "0.167" and body["hours_label"] == "10分钟"
    snap = body["snapshot"]
    assert snap["cpu_pct"] == 23.0 and snap["cpu_cores"] == 2 and snap["arch"] == "arm64"
    assert snap["load"] == [0.66, 0.49, 0.50]
    assert snap["net_in_speed"] == 5632 and snap["net_out_speed"] == 6451
    assert snap["net_rx"] == 42412892160 and snap["net_tx"] == 18897952768
    assert snap["name"] == "NZ-Edge"
    # Ping 三态：0 有效 / null 超时 / false 隐藏
    assert snap["ping"]["ct"] == {"label": "电信", "enabled": True, "value": 118.0}
    assert snap["ping"]["cu"] == {"label": "联通", "enabled": True, "value": 0.0}
    assert snap["ping"]["cm"] == {"label": "移动", "enabled": True, "value": None}
    assert snap["ping"]["bd"] == {"label": "BGP", "enabled": False, "value": None}
    # 历史序列：时间戳 / 负载 / Ping；false 探针在 legend 中 enabled=False
    hist = body["history"]
    assert len(hist["points"]) == 3
    assert hist["points"][2]["load"] == [0.76, 0.62, 0.54]
    assert hist["points"][1]["ping"]["cu"] is None
    assert hist["points"][2]["ping"]["ct"] == 0.0
    legend = {item["key"]: item for item in hist["ping_legend"]}
    assert legend["ct"]["enabled"] is True and legend["cu"]["enabled"] is True
    assert legend["cm"]["enabled"] is True and legend["bd"]["enabled"] is False
    assert legend["ct"]["label"] == "电信" and legend["bd"]["label"] == "BGP"
    # 只调用一次上游（各 1 次）
    assert sum("/api/server" in u for u in calls) == 1
    assert sum("/api/history/all" in u for u in calls) == 1


def test_monitor_cf_uses_app_password_header(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-pass@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure(cf_monitor_app_password="pw-123")
    seen_headers: list[dict] = []

    def fake_fetch(url, **kwargs):
        seen_headers.append({"url": url, "password": kwargs.get("password")})
        return SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE

    monkeypatch.setattr(cf_monitor, "_fetch_json", fake_fetch)
    body = client.get("/api/monitor/cf").json()
    assert body["enabled"] is True
    assert seen_headers and all(item["password"] == "pw-123" for item in seen_headers)


def test_monitor_cf_thirty_second_cache_hits_single_upstream_call(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-cache@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure()
    calls = {"n": 0}

    def fake_fetch(url, **kwargs):
        calls["n"] += 1
        return SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE

    monkeypatch.setattr(cf_monitor, "_fetch_json", fake_fetch)
    first = client.get("/api/monitor/cf").json()
    second = client.get("/api/monitor/cf").json()
    assert first["enabled"] is True and second["enabled"] is True
    assert calls["n"] == 2, "两次请求应共享 30 秒缓存，只调用上游 2 次（server+history 各 1）"
    assert second["cached"] is True and second["stale"] is False
    # 不同 hours 走不同缓存键，会重新请求上游
    third = client.get("/api/monitor/cf?hours=1").json()
    assert third["hours"] == "1" and third["hours_label"] == "1小时"
    assert calls["n"] == 4


def test_monitor_cf_stale_fallback_when_upstream_times_out(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-stale@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure()
    state = {"fail": False}

    def fake_fetch(url, **kwargs):
        if state["fail"]:
            raise TimeoutError("upstream timeout")
        return SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE

    monkeypatch.setattr(cf_monitor, "_fetch_json", fake_fetch)
    fresh = client.get("/api/monitor/cf").json()
    assert fresh["stale"] is False
    # 让缓存过期后上游超时 → 返回旧数据并标记 stale: true
    cf_monitor._cache[(TEST_BASE, TEST_NODE, "0.167")]["at"] -= 60
    state["fail"] = True
    stale = client.get("/api/monitor/cf").json()
    assert stale["enabled"] is True
    assert stale["stale"] is True
    assert stale["snapshot"]["cpu_pct"] == 23.0
    assert len(stale["history"]["points"]) == 3
    # 无缓存且上游超时 → 不抛 500，返回 enabled + error
    cf_monitor.clear_cache()
    broken = client.get("/api/monitor/cf").json()
    assert broken["enabled"] is True and broken["snapshot"] is None and "error" in broken


def test_monitor_cf_hours_whitelist_and_anonymous_denied(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-hours@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure()
    monkeypatch.setattr(cf_monitor, "_fetch_json", lambda url, **kw: (
        SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE))
    # 非法 hours 回落默认时间窗
    bad = client.get("/api/monitor/cf?hours=999").json()
    assert bad["hours"] == "0.167"
    for value, label in (("0.167", "10分钟"), ("0.5", "30分钟"), ("1", "1小时"),
                         ("6", "6小时"), ("24", "24小时")):
        body = client.get(f"/api/monitor/cf?hours={value}").json()
        assert body["hours"] == value and body["hours_label"] == label
    # 未登录 401
    client.cookies.clear()
    assert client.get("/api/monitor/cf").status_code == 401


def test_normal_user_can_read_cf_monitor(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-user@example.com")
    cf_monitor.clear_cache()
    _configure()
    monkeypatch.setattr(cf_monitor, "_fetch_json", lambda url, **kw: (
        SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE))
    body = client.get("/api/monitor/cf").json()
    assert body["enabled"] is True and body["snapshot"]["cpu_pct"] == 23.0


# ================================================================ 3) 前端结构
def test_status_page_has_cf_charts_cards_and_fallback(client, helpers):
    _register(client, helpers, "g12e-status@example.com", bind=True)
    html = client.get("/app/status").text
    # 新双图 + 时间窗胶囊 + 3 卡
    for marker in ('id="cfMonitorPlots"', 'id="cfLoadPanel"', 'id="cfPingPanel"',
                   'id="cfLoadCanvas"', 'id="cfPingCanvas"', 'id="cfLoadTip"', 'id="cfPingTip"',
                   'id="cfLoadLegend"', 'id="cfPingLegend"', 'id="cfRangePills"',
                   'id="cfCpuCard"', 'id="cfCpuValue"', 'id="cfCpuSub"', 'id="cfCpuBar"',
                   'id="cfNetCard"', 'id="cfNetValue"', 'id="cfNetSub"',
                   'id="cfLoadCard"', 'id="cfLoadValue"', 'id="cfLoadSub"',
                   'id="legacyMonitorPlots"', '/static/cf-monitor.js?v='):
        assert marker in html, f"状态页缺少 CF 监控结构 {marker}"
    for label in ("1分", "5分", "15分", "电信", "联通", "移动", "BGP",
                  "10分钟", "30分钟", "1小时", "6小时", "24小时", "1 / 5 / 15 分钟"):
        assert label in html, f"状态页缺少 CF 监控文案 {label}"
    # 未启用回退：原版 CPU/心跳双图仍在（Gate 13A：5 卡固定为 在线时长/隧道流量/CPU/节点网络/负载）
    for legacy in ('id="monCanvas"', 'id="hbCanvas"', 'id="monSessionDown"',
                   'id="monDown"', 'id="monSessionValue"', 'id="monTotal"'):
        assert legacy in html, f"状态页缺少回退结构 {legacy}"
    # CF 新图默认隐藏；Gate 13A 起 5 卡始终展示（CPU 卡未启用 CF 时回退本机采样）
    assert 'id="cfMonitorPlots" hidden' in html
    assert 'id="cfCpuCard"' in html and 'id="cfNetCard"' in html and 'id="cfLoadCard"' in html
    # 零内联脚本（严格 CSP）
    import re

    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    js = _static("cf-monitor.js")
    for token in ("/api/monitor/cf", "cfLoadCanvas", "cfPingCanvas", "tip-time",
                  "data-cf-hours", "sfa-theme-change", "mousemove", "touchstart",
                  "click", "showTip", "paintCards", "setCfActive", "stale"):
        assert token in js, f"cf-monitor.js 缺少 {token}"
    css = _static("app.css")
    for token in (".cf-range-pills", ".cf-range-pill.on", ".plot-legend", ".legend-dot",
                  ".chart-wrap", ".chart-tip", ".kpi-sub", ".kpi-bar",
                  "--cf-load1", "--cf-load5", "--cf-load15", "--cf-ct", "--cf-cu",
                  "--cf-cm", "--cf-bd", '[data-theme="daylight"]'):
        assert token in css, f"app.css 缺少 CF 样式 {token}"


def test_settings_page_has_cf_drawer(client, helpers):
    _register(client, helpers, "g12e-set@example.com")
    _make_admin("g12e-set@example.com")
    html = client.get("/app/settings").text
    assert 'class="settings-card drawer" id="cfMonitorBlock" data-drawer="cfmonitor"' in html
    assert 'id="cfmonitorBody" hidden' in html
    for marker in ('id="a-cf-enabled"', 'id="a-cf-base-url"', 'id="a-cf-server-id"',
                   'id="a-cf-app-password"', 'id="a-cf-default-hours"',
                   'id="btn-test-cf"', 'id="cfTestResult"', 'id="cfMonitorBadge"',
                   'id="a-cf-user-agent"', 'id="a-cf-app-password"'):
        assert marker in html, f"设置页缺少 CF 配置控件 {marker}"
    js = _static("settings.js")
    for token in ("paintCf", "cf_monitor_enabled", "cf_monitor_base_url", "cf_monitor_server_id",
                  "cf_monitor_app_password", "cf_monitor_default_hours", "testCf",
                  "/api/v1/admin/settings/cf/test", "cf_monitor_app_password_masked"):
        assert token in js, f"settings.js 缺少 CF 配置逻辑 {token}"


def test_repo_has_no_hardcoded_private_monitor_domain_or_node_uuid():
    """仓库默认未配置：绝不硬编码用户私有监控域名或节点 UUID。"""
    forbidden = ("nz.mozuiapp.com", "deeaf63d-e113-4a7d-94f0-c6e4e459b7de")
    hits: list[str] = []
    for base in ("sfa_web", "docs", "README.md", "tools"):
        root = ROOT / base
        paths = [root] if root.is_file() else list(root.rglob("*"))
        for path in paths:
            # 本测试文件自身必须写出这两个字符串才能做守卫断言，跳过 tests 目录
            if "tests" in path.parts:
                continue
            if not path.is_file() or path.suffix not in {".py", ".html", ".js", ".css", ".md", ".json", ".yml", ".yaml", ".toml", ".example"}:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for needle in forbidden:
                if needle in text:
                    hits.append(f"{path.relative_to(ROOT)}: {needle}")
    assert hits == [], f"仓库出现硬编码的私有监控配置：{hits}"


# ================================================================ Gate 12E.1：自定义 UA / 403 文案 / BGP 字段兼容
def test_cf_user_agent_encrypted_masked_and_blank_keeps_old(client, helpers):
    _register(client, helpers, "g12e-ua@example.com")
    _make_admin("g12e-ua@example.com")
    cf_monitor.clear_cache()
    ua = "Mozilla/5.0 (X11; Linux x86_64) MonitorProbe/1.0"
    saved = client.patch("/api/v1/admin/settings", json={
        "cf_monitor_enabled": True,
        "cf_monitor_base_url": TEST_BASE,
        "cf_monitor_server_id": TEST_NODE,
        "cf_monitor_user_agent": ua,
    }).json()
    assert saved["ok"] is True, saved
    settings = saved["settings"]
    # 不回显明文：掩码 + has_* 标记
    assert "cf_monitor_user_agent" not in settings
    assert settings["cf_monitor_has_user_agent"] is True
    assert settings["cf_monitor_user_agent_masked"] == "Moz****/1.0"
    assert ua not in json.dumps(saved, ensure_ascii=False)
    assert settings["cf_monitor_configured"] is True
    # 数据库里是 enc:v1: 密文
    row = db.q1("SELECT value FROM system_settings WHERE key = 'cf_monitor_user_agent'")
    assert row["value"].startswith(crypto.PREFIX)
    assert crypto.decrypt(row["value"]) == ua
    # 留空提交不覆盖已有值
    client.patch("/api/v1/admin/settings", json={"cf_monitor_user_agent": ""})
    row2 = db.q1("SELECT value FROM system_settings WHERE key = 'cf_monitor_user_agent'")
    assert crypto.decrypt(row2["value"]) == ua
    # 超过 128 位被拒
    too_long = client.patch("/api/v1/admin/settings", json={"cf_monitor_user_agent": "A" * 129})
    assert too_long.status_code == 400
    # 含换行被拒
    newline = client.patch("/api/v1/admin/settings", json={"cf_monitor_user_agent": "UA\nX-Evil: 1"})
    assert newline.status_code == 400


def test_cf_user_agent_sent_to_upstream_and_default_fallback(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-ua-send@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure()
    custom_ua = "CustomProbe/9.9 (+https://example.test)"
    seen: list[dict] = []
    captured: dict[str, dict] = {}

    def fake_urlopen(request, timeout=None):
        captured[request.full_url] = dict(request.header_items())
        seen.append(dict(request.header_items()))

        class _Resp:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

            def read(self_inner):
                return json.dumps(SERVER_SAMPLE if "/api/server" in request.full_url
                                  else HISTORY_SAMPLE).encode()

        return _Resp()

    monkeypatch.setattr(cf_monitor.urllib.request, "urlopen", fake_urlopen)
    # 未配置自定义 UA → 默认 UA
    body = cf_monitor.fetch_payload("")
    assert body["enabled"] is True
    assert all(h.get("User-agent") == cf_monitor.USER_AGENT for h in seen), seen
    # 配置自定义 UA → 两个接口都携带该 UA
    seen.clear()
    captured.clear()
    cf_monitor.clear_cache()
    system_settings.update({"cf_monitor_user_agent": custom_ua})
    body2 = cf_monitor.fetch_payload("")
    assert body2["enabled"] is True
    assert len(seen) == 2 and all(h.get("User-agent") == custom_ua for h in seen), seen
    assert sum("/api/server" in u for u in captured) == 1
    assert sum("/api/history/all" in u for u in captured) == 1


def test_cf_ping_bgp_alias_parsed_both_field_names(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-bgp@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure()
    # 1) 新版字段 ping_bgp / loss_bgp
    server_bgp = dict(SERVER_SAMPLE)
    server_bgp.pop("ping_bd", None)
    server_bgp["ping_bgp"] = 57
    server_bgp["loss_bgp"] = 0
    history_bgp = [
        {"timestamp": 1737638400000, "cpu": 20.0, "load_avg": "0.5 0.4 0.3",
         "ping_ct": 100, "ping_cu": 90, "ping_cm": 80, "ping_bgp": 57, "loss_bgp": 0},
        {"timestamp": 1737638460000, "cpu": 21.0, "load_avg": "0.6 0.5 0.4",
         "ping_ct": 101, "ping_cu": 91, "ping_cm": 81, "ping_bgp": None, "loss_bgp": 100},
    ]
    monkeypatch.setattr(cf_monitor, "_fetch_json", lambda url, **kw: (
        server_bgp if "/api/server" in url else history_bgp))
    body = client.get("/api/monitor/cf").json()
    snap = body["snapshot"]
    assert snap["ping"]["bd"]["enabled"] is True and snap["ping"]["bd"]["value"] == 57.0
    assert snap["ping"]["bd"]["label"] == "BGP"
    assert snap["loss"]["bd"] == 0.0
    legend = {item["key"]: item for item in body["history"]["ping_legend"]}
    assert legend["bd"]["enabled"] is True
    pts = body["history"]["points"]
    assert pts[0]["ping"]["bd"] == 57.0 and pts[1]["ping"]["bd"] is None
    assert pts[1]["loss"]["bd"] == 100.0

    # 2) 旧字段 ping_bd 仍然可用
    cf_monitor.clear_cache()
    monkeypatch.setattr(cf_monitor, "_fetch_json", lambda url, **kw: (
        SERVER_SAMPLE if "/api/server" in url else HISTORY_SAMPLE))
    body_old = client.get("/api/monitor/cf").json()
    assert body_old["snapshot"]["ping"]["bd"]["enabled"] is False
    # 3) 两种字段同时存在：优先非缺失项（ping_bgp 有值优先于 ping_bd=false）
    both = dict(SERVER_SAMPLE)
    both["ping_bgp"] = 66
    cf_monitor.clear_cache()
    monkeypatch.setattr(cf_monitor, "_fetch_json", lambda url, **kw: (
        both if "/api/server" in url else HISTORY_SAMPLE))
    body_both = client.get("/api/monitor/cf").json()
    assert body_both["snapshot"]["ping"]["bd"]["value"] == 66.0


def test_cf_403_error_message_single_prefix_and_friendly_hint(client, helpers, monkeypatch):
    _register(client, helpers, "g12e-403@example.com")
    _make_admin("g12e-403@example.com")
    cf_monitor.clear_cache()
    _configure()

    def raise_403(*args, **kwargs):
        raise cf_monitor.urllib.error.HTTPError(
            TEST_BASE + "/api/server?id=x", 403, "Forbidden", {}, None)

    monkeypatch.setattr(cf_monitor, "_fetch_json", raise_403)
    # 测试连接：单一「连接失败：」前缀 + 403 友好提示
    result = client.post("/api/v1/admin/settings/cf/test", json={}).json()
    assert result["ok"] is False
    msg = result["msg"]
    assert msg.count("连接失败") == 1, msg
    assert "HTTP 403" in msg and "自定义 UA" in msg, msg
    assert "连接失败：连接失败" not in msg
    # 代理无缓存时 error 字段同样只有单一前缀
    body = client.get("/api/monitor/cf").json()
    assert body["enabled"] is True and body["snapshot"] is None
    assert body["error"].count("连接失败") == 1 and "自定义 UA" in body["error"]
    # 其他 HTTP 错误保留状态码且不重复前缀
    def raise_500(*args, **kwargs):
        raise cf_monitor.urllib.error.HTTPError(
            TEST_BASE + "/api/server?id=x", 500, "Internal Server Error", {}, None)

    cf_monitor.clear_cache()
    monkeypatch.setattr(cf_monitor, "_fetch_json", raise_500)
    res500 = client.post("/api/v1/admin/settings/cf/test", json={}).json()
    assert res500["msg"].count("连接失败") == 1 and "HTTP 500" in res500["msg"], res500["msg"]


def test_settings_page_has_cf_user_agent_field(client, helpers):
    _register(client, helpers, "g12e-ua-set@example.com")
    _make_admin("g12e-ua-set@example.com")
    html = client.get("/app/settings").text
    assert 'id="a-cf-user-agent"' in html
    assert "自定义 UA" in html and "Cloudflare 安全规则" in html
    # Gate 14J：是否已配置改为通过输入框 placeholder 表达（不再有字段下方灰色提示行）
    assert 'id="cfUserAgentHint"' not in html
    assert 'data-tip="可选：用于通过 Cloudflare 安全规则；留空沿用默认浏览器 UA。"' in html
    js = _static("settings.js")
    for token in ("a-cf-user-agent", "cf_monitor_user_agent", "cf_monitor_has_user_agent",
                  "cf_monitor_user_agent_masked", "placeholder"):
        assert token in js, f"settings.js 缺少自定义 UA 逻辑 {token}"
