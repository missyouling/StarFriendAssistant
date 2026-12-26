"""Gate 20I：阿里云官方 CDT 流量守护 + Cloudflare DNS 自动切回源站（方案 A）。

全部上游 HTTP mock，不触碰真实云资源。
覆盖：
  1. 阿里云 RPC HMAC-SHA1 签名 + ListCdtInternetTraffic 字节转 GB 汇总 + ECS DescribeInstances；
  2. 未配置阿里云凭证时 /api/monitor/cf 回退 CF-Server-Monitor 月流量；配置后升级 aliyun_cdt；
  3. dry_run 达阈值只记告警，零停机零改 DNS；
  4. 方案 A 熔断严格顺序：先切 Cloudflare CNAME → 等 TTL → 再停 ECS；
  5. 迟滞恢复：单次 <20GB 不动作，连续 2 次 → 开机 → TCP 443/10001 探活 → 切回 A；探活失败绝不切 DNS；
  6. 管理员 RBAC、敏感凭据 enc:v1: 落库与掩码、自定义确认弹窗/双主题前端契约。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from pathlib import Path
from urllib.parse import quote

from sfa_web import cf_monitor, crypto, db, relay_guard, system_settings

ROOT = Path(__file__).resolve().parents[2]
TEST_BASE = "https://monitor.example.test"
ORIGIN_ID = "11111111-1111-1111-1111-111111111111"
RELAY_ID = "22222222-2222-2222-2222-222222222222"


# ================================================================ 测试夹具
def _set_guard(**values):
    base = {
        "relay_guard_enabled": True,
        "relay_guard_dry_run": False,
        "relay_guard_aliyun_ak": "test-ak",
        "relay_guard_aliyun_sk": "test-sk-secret",
        "relay_guard_aliyun_region": "ap-northeast-1",
        "relay_guard_ecs_instance_id": "i-test12345",
        "relay_guard_threshold_gb": 190.0,
        "relay_guard_recovery_gb": 20.0,
        "relay_guard_poll_minutes": 10,
        "relay_guard_cf_token": "cf-token-secret",
        "relay_guard_cf_zone_id": "zone1234567890",
        "relay_guard_web_domain": "sky.mozuiapp.com",
        "relay_guard_origin_cname": "67edc7ad.d52523.alidns.io",
        "relay_guard_relay_ip": "8.211.128.11",
    }
    base.update(values)
    system_settings.update(base)


def _register(client, helpers, email: str, *, bind: bool = False):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    if bind:
        claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert claim.status_code == 200, claim.text
        return claim.json()["device_token"]
    return ""


def _make_admin(email: str):
    row = db.q1("SELECT id FROM users WHERE email = ?", (email,))
    assert row
    db.ex("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))


def _enc_aliyun(value):
    # 独立实现的阿里云 RPC 百分号编码（与实现解耦，用于校验签名规范）
    return quote(str(value), safe="~").replace("+", "%20").replace("*", "%2A").replace("%7E", "~")


def _expected_signature(params: dict, secret: str) -> str:
    canonical = "&".join(
        f"{_enc_aliyun(key)}={_enc_aliyun(params[key])}"
        for key in sorted(params) if key != "Signature"
    )
    string_to_sign = "POST&%2F&" + _enc_aliyun(canonical)
    digest = hmac.new(f"{secret}&".encode(), string_to_sign.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


# ================================================================ 1) 阿里云 RPC 客户端
def test_aliyun_rpc_signature_and_cdt_traffic_gb_aggregation(env, monkeypatch):
    _set_guard()
    captured: list[tuple[str, dict]] = []

    def fake_post(url: str, params: dict, timeout: float = 0):
        captured.append((url, dict(params)))
        if params["Action"] == "ListCdtInternetTraffic":
            return {"TrafficDetails": [
                {"Traffic": int(30.5 * 1024 ** 3), "Region": "ap-northeast-1"},
                {"Traffic": int(10.0 * 1024 ** 3), "Region": "cn-hongkong"},
            ]}
        if params["Action"] == "DescribeInstances":
            return {"Instances": {"Instance": [
                {"InstanceId": "i-other", "Status": "Stopped"},
                {"InstanceId": "i-test12345", "Status": "Running"},
            ]}}
        raise AssertionError(params)

    monkeypatch.setattr(relay_guard, "_http_post_form", fake_post)
    traffic = relay_guard.get_cdt_traffic_gb()
    assert abs(traffic - 40.5) < 1e-6
    url, params = captured[0]
    assert url == "https://cdt.aliyuncs.com/"
    assert params["Action"] == "ListCdtInternetTraffic"
    assert params["Version"] == "2021-08-13"
    assert params["AccessKeyId"] == "test-ak"
    assert params["SignatureMethod"] == "HMAC-SHA1"
    assert params["SignatureVersion"] == "1.0"
    assert params["Format"] == "JSON"
    assert params["SignatureNonce"]
    assert params["Signature"] == _expected_signature(params, "test-sk-secret")

    status = relay_guard.get_ecs_status()
    assert status == "Running"
    _, ecs_params = captured[1]
    assert ecs_params["Action"] == "DescribeInstances"
    assert ecs_params["Version"] == "2014-05-26"
    assert ecs_params["RegionId"] == "ap-northeast-1"
    assert "i-test12345" in str(ecs_params)
    assert ecs_params["Signature"] == _expected_signature(ecs_params, "test-sk-secret")


def test_ecs_start_stop_idempotent(env, monkeypatch):
    _set_guard()
    calls: list[tuple[str, dict]] = []

    def fake_post(url, params, timeout=0):
        calls.append((url, dict(params)))
        return {"RequestId": "req-1"}

    monkeypatch.setattr(relay_guard, "_http_post_form", fake_post)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    res = relay_guard.start_ecs()
    assert res["action"] == "noop"
    assert calls == []

    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Stopped")
    res = relay_guard.start_ecs()
    assert res["action"] == "started"
    assert calls[-1][1]["Action"] == "StartInstances"

    calls.clear()
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Stopped")
    assert relay_guard.stop_ecs()["action"] == "noop"
    assert calls == []

    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    res = relay_guard.stop_ecs(force=True)
    assert res["action"] == "stopped"
    assert calls[-1][1]["Action"] == "StopInstances"
    assert str(calls[-1][1].get("ForceStop")).lower() == "true"


# ================================================================ 2) 双源流量读取
def _cf_server(relay=True):
    base = {
        "id": ORIGIN_ID, "name": "Oracle-ARM-OSAKA", "cpu": 20.0, "cpu_cores": 2,
        "arch": "arm64", "load_avg": "0.1 0.2 0.3", "ping_ct": 180, "ping_cu": 120,
        "ping_cm": 300, "ping_bd": 8, "loss_ct": 0, "loss_cu": 0, "loss_cm": 0,
        "loss_bd": 0, "last_updated": 1798280742623,
    }
    if not relay:
        return base
    return base


def _monitor_fetch(url, **kwargs):
    if "/api/server" in url:
        if ORIGIN_ID in url:
            return _cf_server()
        return {
            "id": RELAY_ID, "name": "阿里云-CDT-ECS", "cpu": 1.5, "cpu_cores": 2,
            "arch": "amd64", "load_avg": "0.2 0.1 0.1", "ping_ct": 210, "ping_cu": 140,
            "ping_cm": 70, "ping_bd": 2, "loss_ct": 0, "loss_cu": 0, "loss_cm": 0,
            "loss_bd": 0, "net_rx_monthly": 45000000000, "net_tx_monthly": 3000000000,
            "traffic_limit": "200.0", "traffic_calc_type": "dl", "reset_day": 1,
            "last_updated": 1798280775612,
        }
    if ORIGIN_ID in url:
        return [{"timestamp": 1798280000000, "cpu": 20.0, "load_avg": "0.1 0.2 0.3",
                 "ping_ct": 180, "ping_cu": 120, "ping_cm": 300, "ping_bd": 8}]
    return [{"timestamp": 1798280000000, "cpu": 1.5, "load_avg": "0.2 0.1 0.1",
             "ping_ct": 210, "ping_cu": 140, "ping_cm": 70, "ping_bd": 2}]


def test_monitor_cf_falls_back_to_monitor_then_switches_to_aliyun_cdt(env, client, helpers, monkeypatch):
    _register(client, helpers, "g20i-cf@example.com", bind=True)
    system_settings.update({
        "cf_monitor_enabled": True, "cf_monitor_base_url": TEST_BASE,
        "cf_monitor_server_id": ORIGIN_ID, "cf_monitor_relay_server_id": RELAY_ID,
    })
    monkeypatch.setattr(cf_monitor, "_fetch_json", _monitor_fetch)
    cf_monitor.clear_cache()
    relay_guard.clear_runtime_cache()
    _set_guard(relay_guard_enabled=False)

    body = client.get("/api/monitor/cf").json()
    assert body["relay"]["traffic_source"] == "monitor"
    assert abs(body["relay"]["traffic_used_gb"] - 45.0) < 0.02
    assert body["relay"]["guard_state"] == "disabled"
    assert body["relay"]["threshold_gb"] == 190.0

    # 配置阿里云凭证并拉取一次官方流量 → 自动升级为 aliyun_cdt
    _set_guard(relay_guard_enabled=True, relay_guard_dry_run=True)
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 46.25)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    relay_guard.poll_once(now=1_800_000_000)
    cf_monitor.clear_cache()
    body2 = client.get("/api/monitor/cf").json()
    relay = body2["relay"]
    assert relay["traffic_source"] == "aliyun_cdt"
    assert abs(relay["traffic_used_gb"] - 46.25) < 0.02
    assert relay["guard_state"] == "dry_run"
    assert relay["ecs_status"] == "Running"
    assert relay["threshold_gb"] == 190.0
    # 配额仍来自 Monitor（200 GB）且占比按官方已用重新计算
    assert relay["traffic_limit_gb"] == 200.0
    assert abs(relay["traffic_pct"] - 23.1) < 0.2
    assert "test-sk-secret" not in str(body2) and "cf-token-secret" not in str(body2)


# ================================================================ 3) 状态机
def _reset_state():
    path = relay_guard._state_path()
    try:
        path.unlink()
    except OSError:
        pass
    relay_guard.clear_runtime_cache()


def test_dry_run_threshold_only_logs_no_actions(env, monkeypatch):
    _reset_state()
    _set_guard(relay_guard_dry_run=True)
    called: list[str] = []
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 195.0)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    monkeypatch.setattr(relay_guard, "switch_web_to_origin",
                        lambda cfg=None: called.append("dns"))
    monkeypatch.setattr(relay_guard, "switch_web_to_relay",
                        lambda cfg=None: called.append("dns_relay"))
    monkeypatch.setattr(relay_guard, "stop_ecs", lambda **kw: called.append("stop"))
    monkeypatch.setattr(relay_guard, "start_ecs", lambda **kw: called.append("start"))
    monkeypatch.setattr(relay_guard, "_wait", lambda seconds: called.append(f"wait:{seconds}"))

    state = relay_guard.poll_once(now=1_800_000_000)
    assert called == [], "演练模式不得执行任何停机或 DNS 动作"
    assert state["state"] == "relay_active"
    assert abs(state["last_traffic_gb"] - 195.0) < 1e-6
    assert any(log["event"] == "threshold_alert" for log in state["logs"])
    status = relay_guard.status_snapshot()
    assert status["guard_state"] == "dry_run"
    assert status["traffic_source"] == "aliyun_cdt"
    assert abs(status["aliyun_traffic_gb"] - 195.0) < 1e-6


def test_fallback_order_cname_then_wait_then_stop_ecs(env, monkeypatch):
    _reset_state()
    _set_guard()
    events: list = []
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 195.0)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    monkeypatch.setattr(relay_guard, "switch_web_to_origin",
                        lambda cfg=None: events.append(("dns_origin", cfg["origin_cname"])) or
                        {"changed": True})
    monkeypatch.setattr(relay_guard, "stop_ecs",
                        lambda **kw: events.append(("ecs_stop", kw)) or {"action": "stopped"})
    monkeypatch.setattr(relay_guard, "_wait",
                        lambda seconds: events.append(("wait", seconds)))

    state = relay_guard.poll_once(now=1_800_000_100)
    assert [item[0] for item in events] == ["dns_origin", "wait", "ecs_stop"], events
    assert events[1][1] == 65.0
    assert state["state"] == "fallback_origin"
    assert abs(state["trigger_gb"] - 195.0) < 1e-6
    assert state["triggered_at"] == 1_800_000_100
    persisted = relay_guard._load_state()
    assert persisted["state"] == "fallback_origin"

    # 熔断后流量仍高：不重复执行动作
    events.clear()
    state2 = relay_guard.poll_once(now=1_800_000_160)
    assert events == []
    assert state2["state"] == "fallback_origin"


def test_recovery_requires_two_low_hits_then_probe_then_dns(env, monkeypatch):
    _reset_state()
    _set_guard()
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 195.0)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    monkeypatch.setattr(relay_guard, "switch_web_to_origin", lambda cfg=None: {"changed": True})
    monkeypatch.setattr(relay_guard, "stop_ecs", lambda **kw: {"action": "stopped"})
    monkeypatch.setattr(relay_guard, "_wait", lambda seconds: None)
    assert relay_guard.poll_once(now=1_800_000_000)["state"] == "fallback_origin"

    events: list = []
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 15.0)
    monkeypatch.setattr(relay_guard, "start_ecs",
                        lambda **kw: events.append("ecs_start") or {"action": "started"})
    monkeypatch.setattr(relay_guard, "probe_relay",
                        lambda relay_ip, **kw: events.append(("probe", relay_ip)) or True)
    monkeypatch.setattr(relay_guard, "switch_web_to_relay",
                        lambda cfg=None: events.append(("dns_relay", cfg["relay_ip"])) or {"changed": True})

    state1 = relay_guard.poll_once(now=1_800_000_060)
    assert events == [], "单次 < 恢复阈值不得触发恢复"
    assert state1["state"] == "fallback_origin"
    assert state1["low_streak"] == 1

    state2 = relay_guard.poll_once(now=1_800_000_120)
    assert [item if isinstance(item, str) else item[0] for item in events] == [
        "ecs_start", "probe", "dns_relay"]
    assert events[1][1] == "8.211.128.11"
    assert state2["state"] == "relay_active"
    assert state2["low_streak"] == 0
    assert any(log["event"] == "relay_active" for log in state2["logs"])


def test_probe_failure_never_switches_dns(env, monkeypatch):
    _reset_state()
    _set_guard()
    # 先用高流量进入 fallback_origin
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 195.0)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    monkeypatch.setattr(relay_guard, "switch_web_to_origin", lambda cfg=None: {"changed": True})
    monkeypatch.setattr(relay_guard, "stop_ecs", lambda **kw: {"action": "stopped"})
    monkeypatch.setattr(relay_guard, "_wait", lambda seconds: None)
    relay_guard.poll_once(now=1_800_000_000)

    events: list = []
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 10.0)
    monkeypatch.setattr(relay_guard, "start_ecs",
                        lambda **kw: events.append("ecs_start") or {"action": "started"})
    monkeypatch.setattr(relay_guard, "probe_relay",
                        lambda relay_ip, **kw: events.append("probe") or False)
    monkeypatch.setattr(relay_guard, "switch_web_to_relay",
                        lambda cfg=None: events.append("dns_relay") or {"changed": True})

    relay_guard.poll_once(now=1_800_000_060)
    state = relay_guard.poll_once(now=1_800_000_120)
    assert events == ["ecs_start", "probe"], "探活失败绝不切回中转 DNS"
    assert state["state"] == "fallback_origin"
    assert "探活" in state["last_error"]
    assert any(log["event"] == "restore_failed" for log in state["logs"])


def test_probe_relay_requires_two_consecutive_successes_and_times_out():
    attempts = {"n": 0}
    seq = [False, True, False, True, True]

    def checker(host, port, timeout):
        attempts["n"] += 1
        return seq[min(attempts["n"] - 1, len(seq) - 1)]

    clock = {"now": 0.0}
    waits: list[float] = []

    def fake_clock():
        return clock["now"]

    def fake_wait(seconds):
        waits.append(seconds)
        clock["now"] += seconds

    ok = relay_guard.probe_relay("8.211.128.11", checker=checker, wait=fake_wait,
                                 clock=fake_clock, timeout=180.0, interval=5.0, required=2)
    assert ok is True
    assert attempts["n"] >= 4

    # 连续失败 → 超时返回 False
    clock["now"] = 0.0
    waits.clear()
    ok2 = relay_guard.probe_relay("8.211.128.11", checker=lambda h, p, t: False,
                                  wait=fake_wait, clock=fake_clock, timeout=12.0,
                                  interval=5.0, required=2)
    assert ok2 is False
    assert sum(waits) <= 12.0 + 1e-6


def test_cloudflare_dns_switch_origin_and_back_idempotent(env, monkeypatch):
    _set_guard()
    state = {"records": [
        {"id": "rec-a", "type": "A", "name": "sky.mozuiapp.com",
         "content": "8.211.128.11", "ttl": 1, "proxied": True},
    ]}
    calls: list[tuple] = []

    def fake_request(method, path, cfg, *, body=None, timeout=0):
        calls.append((method, path, body))
        if method == "GET":
            return list(state["records"])
        if method == "DELETE":
            rid = path.rsplit("/", 1)[-1]
            state["records"] = [r for r in state["records"] if r["id"] != rid]
            return {"id": rid}
        if method == "POST":
            rec = {"id": "rec-new", **(body or {})}
            state["records"].append(rec)
            return rec
        if method == "PATCH":
            rid = path.rsplit("/", 1)[-1]
            for rec in state["records"]:
                if rec["id"] == rid:
                    rec.update(body or {})
                    return rec
            raise AssertionError("record not found")
        raise AssertionError(method)

    monkeypatch.setattr(relay_guard, "_cf_request", fake_request)
    res = relay_guard.switch_web_to_origin()
    assert res["changed"] is True and res["type"] == "CNAME"
    # 先删旧 A，再建 CNAME（proxied=false, ttl=60）
    assert [c[0] for c in calls[:2]] == ["GET", "DELETE"]
    assert calls[2][0] == "POST"
    assert calls[2][2] == {"type": "CNAME", "name": "sky.mozuiapp.com",
                           "content": "67edc7ad.d52523.alidns.io",
                           "ttl": 60, "proxied": False}
    assert state["records"][0]["type"] == "CNAME"
    calls.clear()
    # 二次调用幂等，不再写请求
    again = relay_guard.switch_web_to_origin()
    assert again["changed"] is False
    assert [c[0] for c in calls] == ["GET"]

    # 切回中转 A：先删 CNAME 再建 A
    calls.clear()
    back = relay_guard.switch_web_to_relay()
    assert back["changed"] is True and back["type"] == "A"
    assert [c[0] for c in calls[:3]] == ["GET", "DELETE", "POST"]
    assert calls[2][2] == {"type": "A", "name": "sky.mozuiapp.com",
                           "content": "8.211.128.11", "ttl": 60, "proxied": False}
    assert state["records"][0]["type"] == "A"


# ================================================================ 4) 管理员 API / 凭据 / 前端
def test_relay_guard_admin_rbac_secrets_and_test_endpoint(env, client, helpers, monkeypatch):
    _register(client, helpers, "g20i-normal@example.com")
    # 普通用户全部 403
    assert client.get("/api/admin/relay-guard/status").status_code == 403
    assert client.post("/api/admin/relay-guard/test", json={}).status_code == 403
    assert client.post("/api/admin/relay-guard/action",
                       json={"action": "fallback_origin"}).status_code == 403

    _make_admin("g20i-normal@example.com")
    saved = client.patch("/api/v1/admin/settings", json={
        "relay_guard_enabled": True,
        "relay_guard_dry_run": True,
        "relay_guard_aliyun_ak": "LTAI-test-ak",
        "relay_guard_aliyun_sk": "super-secret-aliyun-sk",
        "relay_guard_ecs_instance_id": "i-test12345",
        "relay_guard_threshold_gb": 190.5,
        "relay_guard_cf_token": "super-secret-cf-token",
        "relay_guard_cf_zone_id": "zone1234567890",
    }).json()
    assert saved["ok"] is True, saved
    settings = saved["settings"]
    # 密钥只给掩码与 has_* 标记，绝不回显明文
    assert "relay_guard_aliyun_sk" not in settings
    assert "relay_guard_cf_token" not in settings
    assert settings["relay_guard_has_aliyun_sk"] is True
    assert settings["relay_guard_has_cf_token"] is True
    assert settings["relay_guard_aliyun_sk_masked"].startswith("sup")
    assert "super-secret-aliyun-sk" not in str(saved)
    assert "super-secret-cf-token" not in str(saved)
    assert settings["relay_guard_threshold_gb"] == 190.5
    row = db.q1("SELECT value FROM system_settings WHERE key = 'relay_guard_aliyun_sk'")
    assert row["value"].startswith(crypto.PREFIX)
    assert crypto.decrypt(row["value"]) == "super-secret-aliyun-sk"
    row2 = db.q1("SELECT value FROM system_settings WHERE key = 'relay_guard_cf_token'")
    assert row2["value"].startswith(crypto.PREFIX)
    # 留空不覆盖旧密钥
    client.patch("/api/v1/admin/settings", json={"relay_guard_aliyun_sk": "",
                                                 "relay_guard_cf_token": ""})
    assert crypto.decrypt(db.q1(
        "SELECT value FROM system_settings WHERE key = 'relay_guard_aliyun_sk'")["value"]) \
        == "super-secret-aliyun-sk"
    # 范围校验
    assert client.patch("/api/v1/admin/settings",
                        json={"relay_guard_threshold_gb": 5}).status_code == 400
    assert client.patch("/api/v1/admin/settings",
                        json={"relay_guard_poll_minutes": 0}).status_code == 400

    # 测试连接：分别检查阿里云与 Cloudflare，绝不执行停机/改 DNS
    def forbidden(*args, **kwargs):
        raise AssertionError("测试连接不得执行停机或改 DNS")

    monkeypatch.setattr(relay_guard, "stop_ecs", forbidden)
    monkeypatch.setattr(relay_guard, "start_ecs", forbidden)
    monkeypatch.setattr(relay_guard, "switch_web_to_origin", forbidden)
    monkeypatch.setattr(relay_guard, "switch_web_to_relay", forbidden)
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 45.42)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    monkeypatch.setattr(relay_guard, "cf_get_zone", lambda cfg=None: {"id": "zone1234567890",
                                                                     "name": "mozuiapp.com"})
    monkeypatch.setattr(relay_guard, "cf_list_records", lambda cfg=None: [
        {"id": "rec1", "type": "CNAME", "name": "sky.mozuiapp.com",
         "content": "67edc7ad.d52523.alidns.io", "ttl": 60, "proxied": False}])
    result = client.post("/api/admin/relay-guard/test", json={}).json()
    assert result["ok"] is True, result
    assert abs(result["aliyun"]["traffic_gb"] - 45.42) < 0.01
    assert result["aliyun"]["ecs_status"] == "Running"
    assert result["cloudflare"]["ok"] is True
    assert result["cloudflare"]["records"][0]["type"] == "CNAME"
    text = str(result)
    assert "super-secret-aliyun-sk" not in text and "super-secret-cf-token" not in text

    # 状态接口：脱敏、含判定字段与最近日志
    status = client.get("/api/admin/relay-guard/status").json()
    assert status["ok"] is True
    assert status["enabled"] is True and status["dry_run"] is True
    assert status["guard_state"] == "dry_run"
    assert status["threshold_gb"] == 190.5
    assert status["recovery_gb"] == 20.0
    assert isinstance(status["logs"], list)
    assert "super-secret-aliyun-sk" not in str(status)


def test_manual_actions_respect_dry_run_and_execute_safe_order(env, client, helpers, monkeypatch):
    _register(client, helpers, "g20i-admin2@example.com")
    _make_admin("g20i-admin2@example.com")
    _reset_state()
    _set_guard(relay_guard_dry_run=True)
    monkeypatch.setattr(relay_guard, "get_cdt_traffic_gb", lambda cfg=None: 45.0)
    monkeypatch.setattr(relay_guard, "get_ecs_status", lambda cfg=None: "Running")
    relay_guard.poll_once(now=1_800_000_000)
    # 演练模式：手动动作被拒绝
    busy = client.post("/api/admin/relay-guard/action",
                       json={"action": "fallback_origin"}).json()
    assert busy["ok"] is False and "演练" in busy["msg"]

    system_settings.update({"relay_guard_dry_run": False})
    events: list = []
    monkeypatch.setattr(relay_guard, "switch_web_to_origin",
                        lambda cfg=None: events.append("dns_origin") or {"changed": True})
    monkeypatch.setattr(relay_guard, "stop_ecs",
                        lambda **kw: events.append("ecs_stop") or {"action": "stopped"})
    monkeypatch.setattr(relay_guard, "_wait", lambda seconds: events.append(("wait", seconds)))
    res = client.post("/api/admin/relay-guard/action",
                      json={"action": "fallback_origin"}).json()
    assert res["ok"] is True, res
    assert [e[0] if isinstance(e, tuple) else e for e in events] == [
        "dns_origin", "wait", "ecs_stop"]
    assert relay_guard._load_state()["state"] == "fallback_origin"

    events.clear()
    monkeypatch.setattr(relay_guard, "start_ecs",
                        lambda **kw: events.append("ecs_start") or {"action": "started"})
    monkeypatch.setattr(relay_guard, "probe_relay", lambda relay_ip, **kw: events.append("probe") or True)
    monkeypatch.setattr(relay_guard, "switch_web_to_relay",
                        lambda cfg=None: events.append("dns_relay") or {"changed": True})
    res2 = client.post("/api/admin/relay-guard/action",
                       json={"action": "restore_relay"}).json()
    assert res2["ok"] is True, res2
    assert events == ["ecs_start", "probe", "dns_relay"]
    assert relay_guard._load_state()["state"] == "relay_active"
    # 非法 action
    assert client.post("/api/admin/relay-guard/action",
                       json={"action": "bogus"}).status_code == 400


def test_relay_guard_frontend_contracts_and_design_tokens():
    settings_html = (ROOT / "sfa_web" / "templates" / "settings.html").read_text(encoding="utf-8")
    settings_js = (ROOT / "sfa_web" / "static" / "settings.js").read_text(encoding="utf-8")
    status_html = (ROOT / "sfa_web" / "templates" / "status.html").read_text(encoding="utf-8")
    cf_js = (ROOT / "sfa_web" / "static" / "cf-monitor.js").read_text(encoding="utf-8")
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")

    for marker in ('id="relayGuardBlock"', 'id="a-rg-enabled"', 'id="a-rg-dry-run"',
                   'id="a-rg-aliyun-ak"', 'id="a-rg-aliyun-sk"', 'id="a-rg-ecs-instance-id"',
                   'id="a-rg-threshold-gb"', 'id="a-rg-recovery-gb"', 'id="a-rg-poll-minutes"',
                   'id="a-rg-cf-token"', 'id="a-rg-cf-zone-id"', 'id="a-rg-web-domain"',
                   'id="a-rg-origin-cname"', 'id="a-rg-relay-ip"', 'id="btn-test-rg"',
                   'id="btn-rg-fallback"', 'id="btn-rg-restore"', "中转流量守护与自动切回"):
        assert marker in settings_html, f"settings.html 缺少 {marker}"
    for token in ("relay_guard_aliyun_sk", "relay_guard_cf_token", "paintRelayGuard",
                  "/api/admin/relay-guard/test", "/api/admin/relay-guard/action",
                  "SfaConfirm", "a-rg-relay-ip"):
        assert token in settings_js, f"settings.js 缺少 {token}"
    assert "window.confirm" not in settings_js and "window.alert" not in settings_js

    for marker in ('id="cfTrafficSource"', 'id="cfGuardState"', 'id="cfTrafficThreshold"',
                   "阿里云 CDT 官方", "Monitor 估算"):
        assert marker in status_html, f"status.html 缺少 {marker}"
    for token in ("traffic_source", "guard_state", "threshold_gb", "ecs_status",
                  "aliyun_cdt", "阿里云 CDT 官方", "Monitor 估算", "cfGuardState"):
        assert token in cf_js, f"cf-monitor.js 缺少 {token}"
    block = css[css.index("Gate 20I"):]
    for token in (".cf-traffic-threshold", ".cf-guard-pill", ".relay-guard-row"):
        assert token in block, f"app.css 缺少 {token}"
    assert "var(--" in block and "#" not in block, "Gate 20I 新样式不得硬编码色值"
