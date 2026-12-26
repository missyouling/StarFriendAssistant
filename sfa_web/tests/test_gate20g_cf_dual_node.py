"""Gate 20G 第二部分：CF-Server-Monitor「源站算力 + 中转网络」双节点聚合。

覆盖：
  1. 新配置键 cf_monitor_relay_server_id：默认值 / 校验 / 设置页双节点输入与测试连接状态；
  2. _fetch_json 403 / 超时轻量退避重试（0.4s / 0.8s，最多 2 次），非重试错误立即抛；
  3. _normalize_capacity 解析 net_rx_monthly / net_tx_monthly / traffic_limit /
     traffic_calc_type（dl / ul / total）/ reset_day 并计算已用 GB 与占比；
  4. fetch_payload 双节点聚合：算力/负载取自源站，ping/loss 与历史测速曲线取自中转，
     ping_source / relay 摘要完整；中转失败回退源站；未配置中转保持旧行为；
  5. 设置页/状态页/前端脚本静态契约（源站/中转角标、注脚、月流量状态条、80% 警示）。
"""
from __future__ import annotations

import urllib.error
from pathlib import Path

from sfa_web import cf_monitor, db, system_settings

ROOT = Path(__file__).resolve().parents[2]
TEST_BASE = "https://monitor.example.test"
ORIGIN_ID = "11111111-1111-1111-1111-111111111111"
RELAY_ID = "22222222-2222-2222-2222-222222222222"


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
                            "cf_monitor_server_id": ORIGIN_ID, **values})


ORIGIN_SERVER = {
    "id": ORIGIN_ID, "name": "Oracle-ARM-OSAKA",
    "cpu": 23.77, "cpu_cores": 2, "arch": "arm64", "load_avg": "0.13 0.56 0.63",
    "net_in_speed": 3663, "net_out_speed": 3294, "net_rx": 48327363, "net_tx": 43504004,
    "ping_ct": 182, "ping_cu": 639, "ping_cm": 323, "ping_bd": 8,
    "loss_ct": 0, "loss_cu": 66, "loss_cm": 0, "loss_bd": 0,
    "last_updated": 1798280742623,
}
ORIGIN_HISTORY = [
    {"timestamp": 1798280000000, "cpu": 20.0, "load_avg": "0.10 0.50 0.60",
     "ping_ct": 180, "ping_cu": 600, "ping_cm": 300, "ping_bd": 8},
    {"timestamp": 1798280060000, "cpu": 22.0, "load_avg": "0.12 0.52 0.61",
     "ping_ct": 182, "ping_cu": 620, "ping_cm": 310, "ping_bd": 8},
    {"timestamp": 1798280120000, "cpu": 24.0, "load_avg": "0.14 0.54 0.62",
     "ping_ct": 184, "ping_cu": 640, "ping_cm": 320, "ping_bd": 9},
]
RELAY_SERVER = {
    "id": RELAY_ID, "name": "阿里云-CDT-ECS",
    "cpu": 1.52, "cpu_cores": 2, "arch": "amd64", "load_avg": "0.24 0.17 0.11",
    "net_in_speed": 1102, "net_out_speed": 1484, "net_rx": 76941271, "net_tx": 79327311,
    "net_rx_monthly": 45417459272, "net_tx_monthly": 48305812115,
    "traffic_limit": "200.0", "traffic_calc_type": "dl", "reset_day": 1,
    "ping_ct": 209, "ping_cu": 143, "ping_cm": 72, "ping_bd": 2,
    "loss_ct": 0, "loss_cu": 16, "loss_cm": 0, "loss_bd": 0,
    "last_updated": 1798280775612,
}
RELAY_HISTORY = [
    {"timestamp": 1798280000000, "cpu": 1.5, "load_avg": "0.20 0.15 0.10",
     "ping_ct": 205, "ping_cu": 150, "ping_cm": 70, "ping_bd": 2},
    {"timestamp": 1798280060000, "cpu": 1.6, "load_avg": "0.22 0.16 0.11",
     "ping_ct": 209, "ping_cu": 143, "ping_cm": 72, "ping_bd": 2},
    {"timestamp": 1798280120000, "cpu": 1.4, "load_avg": "0.24 0.17 0.11",
     "ping_ct": 211, "ping_cu": 137, "ping_cm": 71, "ping_bd": 2},
]


def _fake_fetch(url: str, **kwargs):
    if "/api/server" in url:
        if ORIGIN_ID in url:
            return ORIGIN_SERVER
        if RELAY_ID in url:
            return RELAY_SERVER
    else:
        if ORIGIN_ID in url:
            return ORIGIN_HISTORY
        if RELAY_ID in url:
            return RELAY_HISTORY
    raise AssertionError(f"未预期上游 URL: {url}")


# ================================================================ 1) 配置键与设置页
def test_relay_server_id_setting_default_validation_and_ui(client, helpers):
    _register(client, helpers, "g20g-admin@example.com")
    _make_admin("g20g-admin@example.com")
    cf_monitor.clear_cache()

    # 默认值为空字符串（不破坏旧单节点配置）
    settings = client.get("/api/v1/admin/settings").json()["settings"]
    assert settings.get("cf_monitor_relay_server_id", "") == ""

    saved = client.patch("/api/v1/admin/settings", json={
        "cf_monitor_enabled": True,
        "cf_monitor_base_url": TEST_BASE,
        "cf_monitor_server_id": ORIGIN_ID,
        "cf_monitor_relay_server_id": RELAY_ID,
    }).json()
    assert saved["ok"] is True, saved
    assert saved["settings"]["cf_monitor_relay_server_id"] == RELAY_ID
    row = db.q1("SELECT value FROM system_settings WHERE key = 'cf_monitor_relay_server_id'")
    assert row is not None and row["value"] == RELAY_ID

    # 非法值拒绝（与源站 UUID 同一校验规则）
    bad = client.patch("/api/v1/admin/settings", json={"cf_monitor_relay_server_id": "a b/c"})
    assert bad.status_code == 400

    html = client.get("/app/settings").text
    for marker in ('id="a-cf-server-id"', 'id="a-cf-relay-server-id"',
                   "业务源站节点 UUID（CPU / 负载）",
                   "网络中转节点 UUID（可选，替代四网 Ping 图表与月流量）"):
        assert marker in html, f"设置页缺少双节点配置 {marker}"
    js = _static("settings.js")
    for token in ("a-cf-server-id", "a-cf-relay-server-id", "cf_monitor_relay_server_id"):
        assert token in js, f"settings.js 缺少双节点逻辑 {token}"


def test_admin_test_endpoint_reports_both_nodes(client, helpers, monkeypatch):
    _register(client, helpers, "g20g-test@example.com")
    _make_admin("g20g-test@example.com")
    _configure(cf_monitor_relay_server_id=RELAY_ID)
    monkeypatch.setattr(cf_monitor, "_fetch_json", _fake_fetch)

    result = client.post("/api/v1/admin/settings/cf/test", json={}).json()
    assert result["ok"] is True, result
    assert result["server_name"] == "Oracle-ARM-OSAKA"
    assert result["relay_configured"] is True
    assert result["relay_online"] is True
    assert result["relay_name"] == "阿里云-CDT-ECS"

    # 中转节点拉取失败：分别报告两节点状态，并整体判失败
    def relay_broken(url, **kwargs):
        if RELAY_ID in url:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
        return _fake_fetch(url, **kwargs)

    cf_monitor.clear_cache()
    monkeypatch.setattr(cf_monitor, "_fetch_json", relay_broken)
    bad = client.post("/api/v1/admin/settings/cf/test", json={}).json()
    assert bad["ok"] is False
    assert bad["server_name"] == "Oracle-ARM-OSAKA"
    assert bad["relay_configured"] is True and bad["relay_online"] is False
    assert "中转" in bad["msg"]


# ================================================================ 2) 403 / 超时 重试
def test_fetch_json_retries_403_and_timeout_with_backoff(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(cf_monitor.time, "sleep", lambda seconds: sleeps.append(seconds))
    attempts = {"n": 0}

    def flaky(_request, timeout=None):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise urllib.error.HTTPError(TEST_BASE + "/api/server", 403, "Forbidden", {}, None)
        return {"ok": True}

    monkeypatch.setattr(cf_monitor, "_urlopen_json", flaky)
    assert cf_monitor._fetch_json(TEST_BASE + "/api/server") == {"ok": True}
    assert attempts["n"] == 3
    assert sleeps == [0.4, 0.8]

    # 临时超时同样重试
    attempts["n"] = 0
    sleeps.clear()

    def timeout_then_ok(_request, timeout=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TimeoutError("timed out")
        return [1, 2]

    monkeypatch.setattr(cf_monitor, "_urlopen_json", timeout_then_ok)
    assert cf_monitor._fetch_json(TEST_BASE + "/api/history/all") == [1, 2]
    assert attempts["n"] == 2 and sleeps == [0.4]

    # 403 连续三次仍失败 → 抛出，且不重试非 403 的 4xx/5xx
    attempts["n"] = 0
    sleeps.clear()

    def always_403(_request, timeout=None):
        attempts["n"] += 1
        raise urllib.error.HTTPError(TEST_BASE, 403, "Forbidden", {}, None)

    monkeypatch.setattr(cf_monitor, "_urlopen_json", always_403)
    try:
        cf_monitor._fetch_json(TEST_BASE + "/api/server")
        raise AssertionError("应抛出 403")
    except urllib.error.HTTPError:
        pass
    assert attempts["n"] == 3 and sleeps == [0.4, 0.8]

    attempts["n"] = 0
    sleeps.clear()

    def not_found(_request, timeout=None):
        attempts["n"] += 1
        raise urllib.error.HTTPError(TEST_BASE, 404, "Not Found", {}, None)

    monkeypatch.setattr(cf_monitor, "_urlopen_json", not_found)
    try:
        cf_monitor._fetch_json(TEST_BASE + "/api/server")
        raise AssertionError("应抛出 404")
    except urllib.error.HTTPError:
        pass
    assert attempts["n"] == 1 and sleeps == []


# ================================================================ 3) 月流量归一化
def test_capacity_normalizes_monthly_traffic_and_calc_types():
    dl = cf_monitor._normalize_capacity(dict(RELAY_SERVER))
    assert dl["net_rx_monthly"] == 45417459272
    assert dl["net_tx_monthly"] == 48305812115
    assert dl["traffic_limit"] == 200.0
    assert dl["traffic_calc_type"] == "dl"
    assert dl["reset_day"] == 1
    assert abs(dl["traffic_used"] - 45.42) < 0.02
    assert abs(dl["traffic_pct"] - 22.7) < 0.2

    ul = cf_monitor._normalize_capacity({**RELAY_SERVER, "traffic_calc_type": "ul",
                                         "traffic_limit": 100.0})
    assert abs(ul["traffic_used"] - 48.31) < 0.02
    assert abs(ul["traffic_pct"] - 48.3) < 0.2

    total = cf_monitor._normalize_capacity({**RELAY_SERVER, "traffic_calc_type": "total",
                                            "traffic_limit": 200.0})
    assert abs(total["traffic_used"] - 93.72) < 0.05
    assert abs(total["traffic_pct"] - 46.9) < 0.3

    # 无配额时 pct 为 None，不除零
    no_limit = cf_monitor._normalize_capacity({**RELAY_SERVER, "traffic_limit": 0})
    assert no_limit["traffic_pct"] is None


# ================================================================ 4) 双节点聚合
def test_fetch_payload_aggregates_origin_compute_and_relay_network(client, helpers, monkeypatch):
    _register(client, helpers, "g20g-dual@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure(cf_monitor_relay_server_id=RELAY_ID)
    calls: list[str] = []

    def counting_fetch(url, **kwargs):
        calls.append(url)
        return _fake_fetch(url, **kwargs)

    monkeypatch.setattr(cf_monitor, "_fetch_json", counting_fetch)
    body = client.get("/api/monitor/cf").json()
    assert body["enabled"] is True
    assert body["ping_source"] == "relay"
    snap = body["snapshot"]
    # 算力 / 负载 / 内存 / 系统信息取自源站
    assert snap["name"] == "Oracle-ARM-OSAKA"
    assert snap["cpu_pct"] == 23.77
    assert snap["load"] == [0.13, 0.56, 0.63]
    assert snap["arch"] == "arm64"
    # 四网 ping / 丢包替换为中转节点（东京）
    assert snap["ping"]["ct"]["value"] == 209.0
    assert snap["ping"]["cu"]["value"] == 143.0
    assert snap["ping"]["cm"]["value"] == 72.0
    assert snap["ping"]["bd"]["value"] == 2.0
    assert snap["loss"]["cu"] == 16.0
    # 历史序列：负载/CPU 取源站，四网测速曲线取中转
    pts = body["history"]["points"]
    assert len(pts) == 3
    assert pts[0]["load"] == [0.10, 0.50, 0.60]
    assert pts[0]["ping"]["ct"] == 205.0
    assert pts[2]["ping"]["ct"] == 211.0
    assert pts[2]["cpu"] == 24.0
    # relay 摘要
    relay = body["relay"]
    assert relay["online"] is True
    assert relay["name"] == "阿里云-CDT-ECS"
    assert relay["traffic_calc_type"] == "dl"
    assert relay["reset_day"] == 1
    assert abs(relay["traffic_used_gb"] - 45.42) < 0.02
    assert relay["traffic_limit_gb"] == 200.0
    assert abs(relay["traffic_pct"] - 22.7) < 0.2
    assert relay["ping_latest"] == {"ct": 209.0, "cu": 143.0, "cm": 72.0, "bd": 2.0}

    # 每个节点 server + history 各 1 次 → 共 4 次；30 秒缓存命中后不再请求
    assert sum("/api/server" in u for u in calls) == 2
    assert sum("/api/history/all" in u for u in calls) == 2
    second = client.get("/api/monitor/cf").json()
    assert second["cached"] is True and len(calls) == 4


def test_fetch_payload_relay_failure_falls_back_to_origin(client, helpers, monkeypatch):
    _register(client, helpers, "g20g-fallback@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure(cf_monitor_relay_server_id=RELAY_ID)

    def relay_broken(url, **kwargs):
        if RELAY_ID in url:
            raise TimeoutError("relay timeout")
        return _fake_fetch(url, **kwargs)

    monkeypatch.setattr(cf_monitor, "_fetch_json", relay_broken)
    body = client.get("/api/monitor/cf").json()
    assert body["enabled"] is True
    assert body["ping_source"] == "origin"
    # ping 回退源站
    assert body["snapshot"]["ping"]["ct"]["value"] == 182.0
    assert body["snapshot"]["cpu_pct"] == 23.77
    assert body["history"]["points"][0]["ping"]["ct"] == 180.0
    relay = body["relay"]
    assert relay["online"] is False
    assert relay["traffic_limit_gb"] in (None, 0, 0.0)
    assert relay["ping_latest"] is None


def test_fetch_payload_without_relay_keeps_single_node_behavior(client, helpers, monkeypatch):
    _register(client, helpers, "g20g-single@example.com", bind=True)
    cf_monitor.clear_cache()
    _configure()
    monkeypatch.setattr(cf_monitor, "_fetch_json", _fake_fetch)
    body = client.get("/api/monitor/cf").json()
    assert body["ping_source"] == "origin"
    assert body["relay"] is None
    assert body["snapshot"]["ping"]["ct"]["value"] == 182.0
    assert body["snapshot"]["loss"]["cu"] == 66.0
    assert body["history"]["points"][0]["ping"]["cu"] == 600.0


# ================================================================ 5) 前端静态契约
def test_status_page_dual_node_contracts_and_design_tokens():
    html = _template("status.html")
    for marker in ('id="cfLoadSource"', 'id="cfPingSource"', 'id="cfPingNote"',
                   'id="cfRelayExtra"', 'id="cfOriginState"', 'id="cfRelayState"',
                   'id="cfTrafficBar"', 'id="cfTrafficValue"',
                   'id="cfTrafficFill"', 'id="cfTrafficSub"', "中转入口",
                   "当前延迟取自中转入口节点（含回源内网约 11 ms）", "中转月流量"):
        assert marker in html, f"status.html 缺少双节点/月流量结构 {marker}"
    js = _static("cf-monitor.js")
    for token in ("ping_source", "relay", "traffic_pct", "traffic_limit_gb",
                  "traffic_calc_type", "reset_day", "is-warn",
                  "cfTrafficBar", "cfPingNote"):
        assert token in js, f"cf-monitor.js 缺少双节点逻辑 {token}"
    css = _static("app.css")
    block_start = css.index("Gate 20G")
    block = css[block_start:]
    for token in (".cf-source-tag", ".cf-relay-note", ".cf-relay-extra",
                  ".cf-node-pill", ".cf-traffic", ".cf-traffic-track"):
        assert token in block, f"app.css 缺少双节点样式 {token}"
    assert "var(--" in block and "#" not in block, "Gate 20G 新样式不得硬编码色值"
