"""Gate 7C：旧版升级后隧道空指针修复 + 心跳延迟条/去内存曲线 + 双通道新手向导。

覆盖：
  1. 鸿蒙端空值兜底：Safe.ets 工具、Models 归一化、Credential/TunnelBridge/ConnectTab/Index
     不再直接访问可能 undefined 的 .length；版本号 0.2.2 / 1000003；
  2. 心跳 RTT：link/ping 记录 rtt_ms，metrics 返回 heartbeat_history/last_rtt_ms/uptime，
     每设备只保留最近 40 条；Web/App 均渲染 Uptime Kuma 风格竖条；内存曲线已移除；
  3. 双通道向导：/app/onboarding 页面、UDID 校验与幂等、AGC 降级 queued_manual、
     AGC 全链路（mock 传输）与串行锁；UDID 工具包 ZIP 内容；
  4. 通道 B：/api/v1/link/frp-toml 参数校验、TOML 字段齐全且不含全局主密码、
     重置凭证后旧 TOML 失效（token 轮换）；
  5. 运维：deploy.sh 含旧镜像清理，compose 日志限额 20m×3。
"""
from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path

import pytest
from sfa_web import agc_signing, db, frp_toml, heartbeat, udid_helper

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"


def _bind(client, helpers, email: str) -> dict:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    payload = client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()
    assert payload["ok"] is True, payload
    return payload


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _uid(email: str) -> int:
    from sfa_web import db

    return int(db.q1("SELECT id FROM users WHERE email = ?", (email,))["id"])


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ================================================================ 1) 空指针修复
def test_safe_ets_helpers_exist_and_are_null_safe():
    src = _text(ETS / "common" / "Safe.ets")
    for fn in ("export function asString", "export function asNumber",
               "export function asBool", "export function asArray", "export function lenOf",
               "export function hasText"):
        assert fn in src, f"Safe.ets 缺少 {fn}"
    assert "value === undefined || value === null" in src


def test_models_normalize_covers_all_external_payloads():
    src = _text(ETS / "model" / "Models.ets")
    for cls in ("Metas", "TunnelParams", "ClaimResult", "Metrics", "TaskSnapshot",
                "LatestRelease", "UpgradeState"):
        assert f"static normalize(raw: {cls}" in src, f"{cls} 缺少 normalize 方法"
    # 关键：Gate 7B 新增字段在旧 JSON 缺失时必须补默认值
    assert "out.tunnel_token = asString(raw.tunnel_token)" in src
    assert "out.metadatas = Metas.normalize(raw.metadatas)" in src
    assert "out.proxy_metadatas = Metas.normalize(raw.proxy_metadatas)" in src
    assert "class HeartbeatPoint" in src


def test_credential_normalizes_persisted_tunnel_json():
    src = _text(ETS / "service" / "Credential.ets")
    assert "TunnelParams.normalize(JSON.parse(raw) as TunnelParams)" in src


def test_tunnel_bridge_never_touches_raw_params_fields():
    src = _text(ETS / "service" / "TunnelBridge.ets")
    assert "const safe: TunnelParams = TunnelParams.normalize(params);" in src
    # 旧根因：params.metadatas.token.length / params.tunnel_token.length 直接访问
    assert "params.metadatas.token.length" not in src
    assert "params.tunnel_token.length" not in src
    assert "safe.metadatas.token.length" in src
    assert "typeof parsed.error === 'string'" in src


def test_connect_tab_and_index_normalize_before_start():
    tab = _text(ETS / "view" / "ConnectTab.ets")
    assert "TunnelParams.normalize(tunnel)" in tab
    assert "tunnel.server.length" not in tab
    assert "Credential.isValidTunnel(safeTunnel)" in tab
    index = _text(ETS / "pages" / "Index.ets")
    assert "TunnelParams.normalize(tunnel)" in index
    assert "params.tunnel_token = safe.tunnel_token" in index
    assert "params.metadatas = safe.metadatas" in index


def test_app_version_bumped_to_0_2_2():
    app = json.loads(_text(ROOT / "sfa_harmony" / "AppScope" / "app.json5"))["app"]
    # Gate 8A 起版本号随发版继续递增，这里只要求不低于 Gate 7C 的基线
    assert app["versionCode"] >= 1000003
    assert app["versionName"]


# ================================================================ 2) 心跳延迟条
def test_link_ping_records_rtt_and_metrics_exposes_heartbeat(client, helpers):
    data = _bind(client, helpers, "hb1@example.com")
    headers = _bearer(data["device_token"])
    for rtt in (120, 400, 900):
        assert client.post("/api/v1/link/ping", headers=headers,
                           json={"online_seconds": 5, "rtt_ms": rtt}).status_code == 200
    body = client.get("/api/v1/metrics", headers=headers).json()
    history = body["heartbeat_history"]
    assert isinstance(history, list) and len(history) == 3
    assert [item["rtt_ms"] for item in history] == [120, 400, 900]
    assert all(item["ok"] is True for item in history)
    assert [item["level"] for item in history] == ["ok", "warn", "warn"]
    assert body["last_rtt_ms"] == 900
    assert body["heartbeat_uptime_pct"] == 100.0


def test_heartbeat_keeps_only_latest_40(client, helpers):
    data = _bind(client, helpers, "hb2@example.com")
    headers = _bearer(data["device_token"])
    for index in range(45):
        client.post("/api/v1/link/ping", headers=headers, json={"rtt_ms": index + 1})
    body = client.get("/api/v1/metrics", headers=headers).json()
    history = body["heartbeat_history"]
    assert len(history) == heartbeat.KEEP_PER_DEVICE == 40
    assert history[0]["rtt_ms"] == 6
    assert history[-1]["rtt_ms"] == 45
    assert body["last_rtt_ms"] == 45


def test_heartbeat_old_client_without_rtt_is_backward_compatible(client, helpers):
    data = _bind(client, helpers, "hb3@example.com")
    headers = _bearer(data["device_token"])
    assert client.post("/api/v1/link/ping", headers=headers).status_code == 200
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert len(body["heartbeat_history"]) == 1
    assert body["heartbeat_history"][0]["rtt_ms"] == 0
    assert body["heartbeat_history"][0]["level"] == "ok"
    assert body["last_rtt_ms"] == 0
    assert body["heartbeat_uptime_pct"] == 100.0


def test_heartbeat_level_thresholds():
    assert heartbeat.level(True, 0) == "ok"
    assert heartbeat.level(True, 350) == "ok"
    assert heartbeat.level(True, 351) == "warn"
    assert heartbeat.level(True, 1200) == "warn"
    assert heartbeat.level(True, 1201) == "down"
    assert heartbeat.level(False, 10) == "down"


def test_web_monitor_has_uptime_bars_and_no_mem_curve():
    html = _text(ROOT / "sfa_web" / "templates" / "status.html")
    # Gate 10G：竖条栅栏废弃，延迟心跳改为与 CPU 并排的平滑面积折线（hbCanvas）
    for marker in ('id="hbCanvas"', 'id="hbRtt"', 'id="hbUptime"', 'id="hbPanel"'):
        assert marker in html, f"连接页缺少心跳图节点 {marker}"
    assert 'id="monMemLegend"' not in html, "内存图例应已移除"
    assert "服务端 CPU 实时曲线" in html
    assert "延迟心跳 RTT 实时曲线" in html
    assert "CPU 与内存实时曲线" not in html

    js = _text(ROOT / "sfa_web" / "static" / "monitor.js")
    for token in ("paintHeartbeats", "heartbeat_history", "last_rtt_ms",
                  "heartbeat_uptime_pct", "drawAreaChart", "drawHeartbeat", "RTT "):
        assert token in js, f"monitor.js 缺少 {token}"
    # 曲线只画 CPU 与 RTT：不再读取 mem_pct 参与面积图
    assert "mem_pct" not in js
    assert "memMax" not in js
    # Gate 13A：内存占用卡已移除；CF 未启用时 CPU 卡副文展示本机内存占用（自适应单位）
    assert "latest.server_mem_used_mb * 1024 * 1024" in js
    assert "memUsed.toFixed(1) + ' MB'" not in js
    assert "' MB / '" not in js


def test_harmony_connect_tab_renders_heartbeat_bars_and_cpu_only_chart():
    src = _text(ETS / "view" / "ConnectTab.ets")
    # Gate 14G：底部旧版「延迟心跳」条形图组件已彻底移除
    for gone in ("heartbeatBars", "lastRttMs", "heartbeatUptimePct", "barColor(",
                 "barHeight(", "延迟心跳", "在线率 ", "RTT "):
        assert gone not in src, f"ConnectTab 仍残留旧版心跳组件 {gone}"
    # 交互式双图（系统负载 / 四网测速）保留
    assert "Canvas(this.chartCtx)" in src and "Canvas(this.pingCtx)" in src
    assert "private drawLoadChart(): void" in src and "private drawPingChart(): void" in src
    # 内存曲线已移除：只画 CPU
    assert "this.memHist" not in src
    assert "drawSeries(ctx, this.memHist" not in src
    # 内存副文自适应单位（Gate 15B：≥1024MB 显示 GB，否则 MB；删除百分比）
    assert "private memUsedText(): string" in src
    assert "mb.toFixed(0) + ' MB'" in src and "(mb / 1024).toFixed(2) + ' GB'" in src
    assert "' MB / '" not in src
    # 心跳上报带 RTT
    assert "pingRtt(" in src
    assert "this.lastPingRtt" in src
    api = _text(ETS / "service" / "ApiClient.ets")
    assert "payload.rtt_ms" in api and "async pingRtt()" in api
    models = _text(ETS / "model" / "Models.ets")
    assert "rtt_ms: number = 0" in models
    assert "heartbeat_history: HeartbeatPoint[]" in models


# ================================================================ 3) 双通道向导
def test_onboarding_page_requires_login_and_renders_channels(client, helpers):
    assert client.get("/app/onboarding", follow_redirects=False).status_code == 303
    helpers.register(client, "ob1@example.com")
    resp = client.get("/app/onboarding")
    assert resp.status_code == 200
    body = resp.text
    for marker in ('id="channelA"', 'id="channelB"', 'id="channelAPanel"', 'id="channelBPanel"',
                   'id="udidInput"', 'id="btnUdidSubmit"',
                   'id="frpLocalPort"', 'id="btnFrpToml"', 'id="frpToml"',
                   'id="btnFrpCopy"', 'id="btnFrpReset"', "/static/onboarding.js?v=",
                   "/api/v1/tools/udid-helper.zip"):
        assert marker in body, f"向导页缺少 {marker}"
    for label in ("USB 数据线", "开启无线调试", "关闭锁屏密码", "获取设备 UDID",
                  "获取手机UDID.bat", "frp助手", "一键复制 TOML", "一键重置隧道凭证"):
        assert label in body, f"向导页缺少文案 {label}"
    # CSP：无内联脚本
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", body)
    assert inline == [], f"向导页存在内联脚本: {inline}"
    js = _text(ROOT / "sfa_web" / "static" / "onboarding.js")
    for token in ("/api/v1/onboarding/udid", "/api/v1/link/frp-toml",
                  "/api/v1/link/reset-token", "0-9A-Za-z]{64}", "navigator.clipboard",
                  "data-channel-tab", "data-channel-panel", "need_confirm", "confirm_switch"):
        assert token in js, f"onboarding.js 缺少 {token}"
    assert "Math.random" not in js


def test_connect_page_links_to_onboarding_and_nav_has_entry(client, helpers):
    helpers.register(client, "ob2@example.com")
    client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket("ob2@example.com")})
    connect = client.get("/app/connect").text
    assert 'href="/app/onboarding"' in connect
    assert "连接向导" in connect
    base_nav = _text(ROOT / "sfa_web" / "templates" / "base.html")
    assert 'href="/app/onboarding"' in base_nav


def test_udid_helper_zip_contains_bat_and_readme(client, monkeypatch, tmp_path):
    monkeypatch.setenv("SFA_HDC_TOOLS_DIR", str(tmp_path / "no-hdc"))
    resp = client.get("/api/v1/tools/udid-helper.zip")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    names = archive.namelist()
    assert "获取手机UDID.bat" in names
    assert "使用说明.txt" in names
    bat = archive.read("获取手机UDID.bat").decode("utf-8-sig")
    assert "bm get --udid" in bat
    assert "clip" in bat
    readme = archive.read("使用说明.txt").decode("utf-8-sig")
    assert "hdc shell bm get --udid" in readme
    # 工具包内不得含任何凭据
    for name in names:
        content = archive.read(name).decode("utf-8-sig")
        assert "sfat_" not in content and "SFA_FRP_TOKEN" not in content


def test_udid_helper_zip_bundles_hdc_dir_when_available(client, monkeypatch, tmp_path):
    """配置了 SFA_HDC_TOOLS_DIR 时，hdc.exe 与依赖 DLL 一并打入 hdc/ 子目录。"""
    tools = tmp_path / "hdc"
    tools.mkdir()
    (tools / "hdc.exe").write_bytes(b"MZ-hdc-binary")
    (tools / "libusb_shared.dll").write_bytes(b"MZ-libusb-shared")
    (tools / "NOTICE.txt").write_text("third-party notice", encoding="utf-8")
    (tools / "ignore.txt").write_text("should not bundle", encoding="utf-8")
    monkeypatch.setenv("SFA_HDC_TOOLS_DIR", str(tools))

    resp = client.get("/api/v1/tools/udid-helper.zip")
    assert resp.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    names = set(archive.namelist())
    assert {"获取手机UDID.bat", "使用说明.txt"} <= names
    assert "hdc/hdc.exe" in names
    assert "hdc/libusb_shared.dll" in names
    assert "hdc/NOTICE.txt" in names
    assert "hdc/ignore.txt" not in names
    assert archive.read("hdc/hdc.exe") == b"MZ-hdc-binary"
    assert archive.read("hdc/libusb_shared.dll") == b"MZ-libusb-shared"

    bat = archive.read("获取手机UDID.bat").decode("utf-8-sig")
    assert "hdc\\hdc.exe" in bat, "批处理必须优先调用同目录 hdc\\hdc.exe"
    assert "tconn" in bat and "list targets" in bat
    assert "clip" in bat and "bm get --udid" in bat
    readme = archive.read("使用说明.txt").decode("utf-8-sig")
    assert "无需安装 DevEco Studio" in readme
    assert "IP:端口" in readme


def test_udid_helper_skips_hdc_dir_without_exe(monkeypatch, tmp_path):
    tools = tmp_path / "partial-hdc"
    tools.mkdir()
    (tools / "libusb_shared.dll").write_bytes(b"MZ-libusb-only")
    monkeypatch.setenv("SFA_HDC_TOOLS_DIR", str(tools))
    assert udid_helper.bundled_hdc_files() == []
    archive = zipfile.ZipFile(io.BytesIO(udid_helper.build_zip()))
    assert set(archive.namelist()) == {udid_helper.BAT_NAME, udid_helper.UI_TEXT_NAME,
                                      udid_helper.INSTALL_BAT_NAME, udid_helper.README_NAME}


def test_udid_validation_rejects_bad_input(client, helpers):
    data = _bind(client, helpers, "ob3@example.com")
    headers = _bearer(data["device_token"])
    for bad in ("short", "z" * 63, "z" * 65, "g" * 64 + "!", "0123456789abcdef" * 4 + "-"):
        resp = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": bad})
        assert resp.status_code == 400, f"{bad} 应被拒绝"
        assert "64" in resp.json()["msg"]


def test_udid_degrades_to_queued_manual_without_agc_credentials(client, helpers):
    data = _bind(client, helpers, "ob4@example.com")
    headers = _bearer(data["device_token"])
    udid = "a" * 64
    resp = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": udid})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["status"] == "queued_manual"
    assert body["idempotent"] is False
    assert "未配置 AGC 凭证" in body["message"]
    row = db.q1("SELECT * FROM sign_requests WHERE udid = ?", (udid,))
    assert row and row["status"] == "queued_manual"
    # 状态查询接口可读回
    status = client.get("/api/v1/onboarding/status", headers=headers).json()
    assert status["request"]["udid"] == udid
    assert status["agc_configured"] is False


def test_udid_submit_is_idempotent_for_same_udid(client, helpers):
    data = _bind(client, helpers, "ob5@example.com")
    headers = _bearer(data["device_token"])
    udid = "b" * 64
    first = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": udid}).json()
    second = client.post("/api/v1/onboarding/udid", headers=headers, json={"udid": udid}).json()
    assert first["status"] == "queued_manual"
    assert second["status"] == "queued_manual"
    assert second["idempotent"] is True
    rows = db.q("SELECT id FROM sign_requests WHERE udid = ?", (udid,))
    assert len(rows) == 1, "同一 UDID 不得重复建记录"
    assert first["request_id"] == second["request_id"]


def test_udid_requires_auth(client):
    assert client.post("/api/v1/onboarding/udid", json={"udid": "c" * 64}).status_code == 401
    assert client.get("/api/v1/onboarding/status").status_code == 401


# ---------------------------------------------------------------- AGC 模块
def _patch_agc(monkeypatch, *, resign_ok: bool = True, fail_at: str = ""):
    monkeypatch.setenv("AGC_CLIENT_ID", "cid")
    monkeypatch.setenv("AGC_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("AGC_APP_ID", "app-1")
    monkeypatch.setenv("AGC_PROFILE_ID", "prof-1")
    monkeypatch.setenv("AGC_RESIGN_CMD", "true")
    from sfa_web import config

    config.configure()
    calls: list[str] = []
    devices: list[dict] = []

    def fake_token(creds):
        calls.append("token")
        if fail_at == "token":
            raise agc_signing.AgcError("token failed")
        return "tok-1"

    def fake_get_json(url, headers=None, timeout=30.0):
        calls.append(url)
        if "/publish/v2/device/list" in url:
            if fail_at == "register":
                raise agc_signing.AgcError("register failed")
            return {"ret": {"code": 0, "msg": "success"}, "deviceList": list(devices)}
        if "/publish/v3/provision/list" in url:
            return {
                "ret": {"code": 0, "msg": "success"},
                "provisionList": [{
                    "id": "prof-1", "provisionName": "sfa-profile", "provisionType": 1,
                    "certName": "sfa-debug", "deviceList": [{"id": "d-0", "udid": "0" * 64}],
                    "provisionDownloadUrl": "https://download.example/p.p7b?sig=1",
                }],
            }
        return {}

    def fake_post(url, payload, headers=None, timeout=30.0):
        calls.append(url)
        if "/publish/v2/device" in url:
            for item in payload.get("deviceList") or []:
                devices.append({"id": "d-1", "udid": item.get("udid"),
                                "deviceName": item.get("deviceName"), "deviceType": 4})
            return {"ret": {"code": 0, "msg": "success"}, "successedCount": 1, "failedCount": 0}
        return {}

    def fake_put(url, payload, headers=None, timeout=30.0):
        calls.append(url)
        if "/publish/v3/provision" in url:
            if fail_at == "profile":
                raise agc_signing.AgcError("profile failed")
            return {
                "ret": {"code": 0, "msg": "success"},
                "provisionInfo": {
                    "id": "prof-1", "provisionName": "sfa-profile", "provisionType": 1,
                    "deviceList": [{"id": i} for i in payload.get("deviceIdList") or []],
                    "provisionDownloadUrl": "https://download.example/p.p7b?sig=1",
                },
            }
        return {}

    def fake_get_bytes(url, headers=None, timeout=30.0):
        calls.append(url)
        if fail_at == "download":
            raise agc_signing.AgcError("download failed")
        return b"P7B-BYTES"

    def fake_resign(creds):
        calls.append("resign")
        if not resign_ok or fail_at == "resign":
            raise agc_signing.AgcError("重签失败：mock")
        return {"ok": True, "returncode": 0, "elapsed": 0.1, "detail": "", "verify": "ok"}

    monkeypatch.setattr(agc_signing, "fetch_token", fake_token)
    monkeypatch.setattr(agc_signing, "_transport_post", fake_post)
    monkeypatch.setattr(agc_signing, "_transport_put", fake_put)
    monkeypatch.setattr(agc_signing, "_transport_get_json", fake_get_json)
    monkeypatch.setattr(agc_signing, "_transport_get_bytes", fake_get_bytes)
    monkeypatch.setattr(agc_signing, "resign_release", fake_resign)
    return calls


def test_agc_credentials_only_from_env(env, monkeypatch):
    monkeypatch.delenv("AGC_CLIENT_ID", raising=False)
    monkeypatch.delenv("AGC_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("AGC_APP_ID", raising=False)
    monkeypatch.delenv("AGC_PROFILE_ID", raising=False)
    monkeypatch.delenv("AGC_RESIGN_CMD", raising=False)
    from sfa_web import config

    config.configure()
    creds = agc_signing.credentials()
    assert creds == {"client_id": "", "client_secret": "", "app_id": "",
                     "profile_id": "", "resign_cmd": ""}
    assert agc_signing.configured() is False
    # 缺任一项即不可用
    monkeypatch.setenv("AGC_CLIENT_ID", "x")
    config.configure()
    assert agc_signing.configured() is False


def test_agc_full_flow_marks_signed_and_calls_steps_in_order(env, monkeypatch):
    calls = _patch_agc(monkeypatch)
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('agc1@example.com', 0)"))
    udid = "d" * 64
    result = agc_signing.submit(user_id, 0, udid)
    assert result["status"] == "signed"
    assert result["idempotent"] is False
    assert calls[0] == "token"
    assert any("/publish/v2/device" in c for c in calls)
    assert any("/publish/v3/provision" in c for c in calls)
    assert calls[-1] == "resign"
    row = db.q1("SELECT status FROM sign_requests WHERE udid = ?", (udid,))
    assert row["status"] == "signed"


def test_agc_signed_is_idempotent_and_does_not_reconsume_quota(env, monkeypatch):
    calls = _patch_agc(monkeypatch)
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('agc2@example.com', 0)"))
    udid = "e" * 64
    first = agc_signing.submit(user_id, 0, udid)
    assert first["status"] == "signed"
    before = len(calls)
    second = agc_signing.submit(user_id, 0, udid)
    assert second["status"] == "signed"
    assert second["idempotent"] is True
    assert len(calls) == before, "已签发 UDID 重复提交不得再次调用 AGC"


def test_agc_failure_degrades_to_queued_manual_without_raising(env, monkeypatch):
    _patch_agc(monkeypatch, fail_at="register")
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('agc3@example.com', 0)"))
    udid = "f" * 64
    result = agc_signing.submit(user_id, 0, udid)
    assert result["status"] == "queued_manual"
    assert "自动签发失败" in result["message"]
    assert "register failed" in result["message"]
    row = db.q1("SELECT status FROM sign_requests WHERE udid = ?", (udid,))
    assert row["status"] == "queued_manual"


def test_agc_resign_failure_degrades_and_keeps_record(env, monkeypatch):
    _patch_agc(monkeypatch, fail_at="resign")
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('agc4@example.com', 0)"))
    udid = "1a" * 32
    result = agc_signing.submit(user_id, 0, udid)
    assert result["status"] == "queued_manual"
    assert "重签失败" in result["message"]
    row = db.q1("SELECT status FROM sign_requests WHERE udid = ?", (udid,))
    assert row["status"] == "queued_manual"


def test_agc_daily_limit_blocks_11th_new_udid(env, monkeypatch):
    _patch_agc(monkeypatch)
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('agc5@example.com', 0)"))
    for index in range(agc_signing.DAILY_LIMIT):
        udid = f"{index:064x}"
        result = agc_signing.submit(user_id, 0, udid)
        assert result["status"] == "signed"
    with pytest.raises(ValueError) as exc:
        agc_signing.submit(user_id, 0, f"{agc_signing.DAILY_LIMIT:064x}")
    assert "上限" in str(exc.value)


def test_agc_serial_lock_queues_second_submission(env, monkeypatch):
    _patch_agc(monkeypatch)
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('agc6@example.com', 0)"))
    assert agc_signing._sign_lock.acquire(blocking=False)
    try:
        result = agc_signing.submit(user_id, 0, "2" * 64)
        assert result["status"] == "queued"
        assert "排队" in result["message"]
    finally:
        agc_signing._sign_lock.release()


# ================================================================ 4) 通道 B TOML
def test_frp_toml_requires_valid_port_and_auth(client, helpers):
    assert client.get("/api/v1/link/frp-toml?local_port=42555").status_code == 401
    data = _bind(client, helpers, "toml1@example.com")
    headers = _bearer(data["device_token"])
    for bad in ("", "80", "1023", "65536", "abc", "-1"):
        resp = client.get(f"/api/v1/link/frp-toml?local_port={bad}", headers=headers)
        assert resp.status_code == 400, f"{bad} 应被拒绝"
        assert "1024" in resp.json()["msg"]


def test_frp_toml_contains_required_fields_and_no_global_secret(client, helpers, monkeypatch):
    monkeypatch.setenv("SFA_FRP_TOKEN", "GLOBAL-MASTER-SECRET")
    from sfa_web import config

    config.configure()
    data = _bind(client, helpers, "toml2@example.com")
    headers = _bearer(data["device_token"])
    # Gate 10H：claim 后通道为 app；这里先登记 frp 通道，验证纯 TOML 内容不触发轮换
    from sfa_web import channels as _channels
    _channels.set_channel(_uid("toml2@example.com"), "frp")
    resp = client.get("/api/v1/link/frp-toml?local_port=42555", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    text = body["toml"]
    tunnel_token = data["tunnel"]["tunnel_token"]
    remote_port = data["tunnel"]["remote_port"]
    user = data["tunnel"]["user"]
    for token in ("serverAddr =", "serverPort =", f'user = "{user}"',
                  "loginFailExit = false", "transport.tls.enable = true",
                  "transport.heartbeatInterval = 35", "transport.heartbeatTimeout = 90",
                  f'metadatas.token = "{tunnel_token}"', "[[proxies]]",
                  'type = "tcp"', "localPort = 42555", f"remotePort = {remote_port}"):
        assert token in text, f"TOML 缺少 {token}"
    # 安全红线：绝不出现全局主密码
    assert "GLOBAL-MASTER-SECRET" not in text
    assert "SFA_FRP_TOKEN" not in text
    assert body["remote_port"] == remote_port
    # 脱敏视图里 token 被遮蔽
    assert tunnel_token not in body["masked"]
    assert 'metadatas.token = "***"' in body["masked"]


def test_frp_toml_rotates_after_reset_token(client, helpers):
    data = _bind(client, helpers, "toml3@example.com")
    headers = _bearer(data["device_token"])
    from sfa_web import channels as _channels
    _channels.set_channel(_uid("toml3@example.com"), "frp")
    first = client.get("/api/v1/link/frp-toml?local_port=42555", headers=headers).json()
    old_token = data["tunnel"]["tunnel_token"]
    assert old_token in first["toml"]
    reset = client.post("/api/v1/link/reset-token", headers=headers)
    assert reset.status_code == 200
    new_token = reset.json()["tunnel_token"]
    assert new_token != old_token
    second = client.get("/api/v1/link/frp-toml?local_port=42555", headers=headers).json()
    assert new_token in second["toml"]
    assert old_token not in second["toml"]
    # 旧 token 已无法通过 frps Login
    old_login = client.post("/internal/frp-auth", json={
        "op": "Login", "content": {"user": data["tunnel"]["user"],
                                   "metas": {"token": old_token},
                                   "client_address": "10.7.7.7"}})
    assert old_login.json()["reject"] is True


def test_frp_toml_ensure_token_backfills_legacy_device(env, monkeypatch):
    from sfa_web import security, tunnel

    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('toml4@example.com', 0)"))
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, tunnel_token_hash, tunnel_token_plain, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (user_id, "legacy", "harmony", security.digest("tok"), security.digest("sec"),
             f"u{user_id}", 10990, "", "", 1),
        )
    device, token = frp_toml.ensure_token(user_id)
    assert token.startswith(tunnel.TUNNEL_PREFIX)
    # Gate 10C：库里存密文，读取透明解密后与明文一致
    assert device["tunnel_token_plain"].startswith("enc:v1:")
    assert tunnel.tunnel_token_of(device) == token
    assert device["tunnel_token_hash"] == security.digest(token)


def test_toml_mask_helper_hides_secrets():
    text = 'metadatas.token = "sfat_abcdef"\nmetadatas.secret = "sfat_abcdef"\nlocalPort = 42555'
    masked = frp_toml.mask_toml(text)
    assert "sfat_abcdef" not in masked
    assert masked.count('"***"') == 2
    assert "localPort = 42555" in masked


# ================================================================ 5) 运维配置
def test_deploy_script_prunes_old_images():
    script = ROOT / "deploy" / "deploy.sh"
    text = script.read_text(encoding="utf-8")
    assert 'docker image prune -f --filter "until=72h"' in text


def test_compose_has_log_rotation_limits():
    compose = _text(ROOT / "sfa_web" / "docker-compose.yml")
    assert 'max-size: "20m"' in compose
    assert 'max-file: "3"' in compose
    assert "logging:" in compose
    assert "json-file" in compose


def test_udid_helper_module_builds_zip_without_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("SFA_HDC_TOOLS_DIR", str(tmp_path / "missing"))
    payload = udid_helper.build_zip()
    archive = zipfile.ZipFile(io.BytesIO(payload))
    assert set(archive.namelist()) == {udid_helper.BAT_NAME, udid_helper.UI_TEXT_NAME,
                                      udid_helper.INSTALL_BAT_NAME, udid_helper.README_NAME}


# ================================================================ 6) 手册同步
def test_manual_06_exists_and_linked():
    manual = ROOT / "docs" / "manual"
    doc = manual / "06-新手向导与备用接入.md"
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    for token in ("通道 A", "通道 B", "UDID", "frp助手", "link/frp-toml",
                  "onboarding/udid", "AGC_CLIENT_ID", "绝不包含服务端全局主密码",
                  "一键重置隧道凭证"):
        assert token in text, f"手册 06 缺少 {token}"
    readme = (manual / "README.md").read_text(encoding="utf-8")
    assert "06-新手向导与备用接入.md" in readme
    assert "/app/onboarding" in readme
    doc01 = (manual / "01-连接与保活.md").read_text(encoding="utf-8")
    assert "延迟心跳条" in doc01 and "heartbeat_history" in doc01
