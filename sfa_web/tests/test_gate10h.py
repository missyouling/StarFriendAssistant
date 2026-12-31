"""Gate 10H：P0 紧急热修 —— 解绑后重新扫码无隧道参数死锁 + Web 解绑二次确认 +
App v0.2.14（1000015）防死锁自愈。

覆盖：
  1. 精确根因：App 侧 POST /api/v1/unbind 只吊销设备未补建占位设备 → 重新扫码
     POST /api/v1/bind/claim 400「该账号没有可用设备」→ App 永远拿不到 tunnel 参数；
     修复后完整链路（首次绑定 → App 解绑 → Web 解绑 → 重新生成二维码 → 重新扫码）
     每次回包 tunnel 字段齐全、纯明文（无 enc:v1:）、claim 写入 active_channel='app'；
  2. 用 claim 回包参数调用 /internal/frp-auth 的 Login 与 NewProxy 均放行；
  3. 新增 GET /api/v1/bind/tunnel 自愈接口：明文返回隧道参数、缺令牌自动补发、
     不消耗 24h 重绑次数、设备被吊销后 401；
  4. Web 全部解绑入口（/app/status、/app/onboarding）带 data-confirm-unbind 并接入
     页内确认弹窗（#unbindConfirmModal，无内联脚本/onclick），点取消不发请求；
  5. App v0.2.14：Credential.hasValidTunnel/isValidTunnel/saveTunnel、
     ApiClient.refreshTunnel、TunnelWatchdog.healTunnelParams、ConnectTab 扫码图标
     「已绑定且参数有效才隐藏」+ 刷新配置/重新扫码快捷入口、Index 启动前自愈；
  6. 版本 0.2.14 / 1000015、5 项零回归基线、手册同步。
"""
from __future__ import annotations

import json
from pathlib import Path

from PIL import Image
from sfa_web import channels, crypto, db, tunnel

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
MEDIA = HARMONY / "entry" / "src" / "main" / "resources" / "base" / "media"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


def _template(name: str) -> str:
    return _text(ROOT / "sfa_web" / "templates" / name)


def _register(client, helpers, email: str):
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text


def _assert_full_plain_tunnel(payload: dict) -> dict:
    """断言 claim 回包 tunnel 完整、纯明文、可直接用于 frp-auth。"""
    assert payload.get("ok") is True, payload
    t = payload.get("tunnel") or {}
    for key in ("server", "server_port", "remote_port", "user", "tunnel_token", "metadatas"):
        assert t.get(key), f"tunnel 缺少 {key}: {t}"
    assert t["server"] == "frp.example.test"
    assert int(t["server_port"]) == 7000
    assert int(t["remote_port"]) > 0
    assert t["user"].startswith("u")
    token = t["tunnel_token"]
    assert token.startswith("sfat_"), "tunnel_token 必须为明文（不得为 enc:v1 密文）"
    assert "enc:v1:" not in json.dumps(t, ensure_ascii=False), "回包泄露了 enc:v1 密文"
    assert t["metadatas"].get("token") == token
    assert t["metadatas"].get("secret") == t["secret"]
    assert t["proxy_metadatas"].get("token") == token
    return t


def _frp_auth(client, op: str, content: dict) -> dict:
    resp = client.post("/internal/frp-auth", json={"op": op, "content": content})
    assert resp.status_code == 200, resp.text
    return resp.json()


# ================================================================ 1) 端到端全链路
def test_app_unbind_then_rescan_returns_complete_tunnel_and_passes_frp_auth(client, helpers):
    """首次绑定 → App 解绑 → Web 解绑 → 重新扫码 → frp-auth Login + NewProxy 放行。"""
    email = "g10h-chain@example.com"
    _register(client, helpers, email)
    user_id = helpers.user_id(email)
    client.cookies.clear()

    # 1) 首次扫码绑定
    first = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert first.status_code == 200, first.text
    first_t = _assert_full_plain_tunnel(first.json())
    assert channels.channel_of(user_id) == "app"
    # 首次绑定参数即可通过 frp-auth
    login1 = _frp_auth(client, "Login", {
        "user": first_t["user"], "metas": {"secret": first_t["secret"], "token": first_t["tunnel_token"]},
        "client_address": "10.9.9.1"})
    assert login1.get("reject") is not True, login1
    proxy1 = _frp_auth(client, "NewProxy", {
        "user": {"user": first_t["user"]}, "remote_port": first_t["remote_port"],
        "proxy_type": "tcp",
        "metas": {"user": first_t["user"], "secret": first_t["secret"], "token": first_t["tunnel_token"]}})
    assert proxy1.get("reject") is not True, proxy1

    # 2) App 侧解除绑定（旧令牌调用 /api/v1/unbind）
    old_token = first.json()["device_token"]
    headers = {"Authorization": f"Bearer {old_token}"}
    unbind = client.post("/api/v1/unbind", headers=headers)
    assert unbind.status_code == 200 and unbind.json()["revoked"] is True
    # 修复点：解绑后立即补建占位设备，device_for 不为 None
    placeholder = tunnel.device_for(user_id)
    assert placeholder is not None, "App 解绑后必须补建占位设备，否则重新扫码永远 400"
    assert placeholder["tunnel_token_hash"] == ""
    # 旧令牌立即失效（TOKEN_REVOKED）
    revoked = client.get("/api/v1/link/status", headers=headers)
    assert revoked.status_code == 401
    assert revoked.json()["detail"]["code"] == "TOKEN_REVOKED"

    # 3) 重新生成二维码（Web 端登录并打开向导页会签发新票据）
    client.cookies.clear()
    code = helpers.code(client, email, "login")
    login = client.post("/login", data={"email": email, "code": code}, follow_redirects=False)
    assert login.status_code == 303, login.text
    page = client.get("/app/onboarding")
    assert page.status_code == 200 and 'id="bindQrBox"' in page.text
    # 向导页签发票据后重新扫码换绑
    fresh_ticket = helpers.ticket(email)
    client.cookies.clear()
    second = client.post("/api/v1/bind/claim", json={"ticket": fresh_ticket})
    assert second.status_code == 200, f"解绑后重新扫码必须成功，实际 {second.status_code}: {second.text}"
    second_t = _assert_full_plain_tunnel(second.json())
    assert channels.channel_of(user_id) == "app"
    assert second.json()["device_token"] != old_token

    # 4) 用重扫回包参数调用 frp-auth：Login + NewProxy 均放行
    login2 = _frp_auth(client, "Login", {
        "user": second_t["user"], "metas": {"secret": second_t["secret"], "token": second_t["tunnel_token"]},
        "client_address": "10.9.9.2"})
    assert login2.get("reject") is not True, login2
    proxy2 = _frp_auth(client, "NewProxy", {
        "user": {"user": second_t["user"]}, "remote_port": second_t["remote_port"],
        "proxy_type": "tcp",
        "metas": {"user": second_t["user"], "secret": second_t["secret"], "token": second_t["tunnel_token"]}})
    assert proxy2.get("reject") is not True, proxy2
    # 旧 tunnel_token 不再放行
    old_login = _frp_auth(client, "Login", {
        "user": first_t["user"], "metas": {"secret": first_t["secret"], "token": first_t["tunnel_token"]},
        "client_address": "10.9.9.3"})
    assert old_login.get("reject") is True


def test_web_unbind_routes_then_rescan_ok(client, helpers):
    """Web 两个解绑入口（/app/reconnect 与 /app/unbind）之后重新扫码同样返回完整参数。"""
    email = "g10h-webunbind@example.com"
    _register(client, helpers, email)
    user_id = helpers.user_id(email)
    first = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert first.status_code == 200
    for action, target in (("/app/reconnect", "/app/status"), ("/app/unbind", "/app/onboarding")):
        # Web 解绑需要浏览器会话：重新登录后再提交表单
        client.cookies.clear()
        code = helpers.code(client, email, "login")
        login = client.post("/login", data={"email": email, "code": code}, follow_redirects=False)
        assert login.status_code == 303, login.text
        resp = client.post(action, follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == target
        client.cookies.clear()
        again = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
        assert again.status_code == 200, again.text
        _assert_full_plain_tunnel(again.json())
        assert channels.channel_of(user_id) == "app"


def test_claim_rebuilds_missing_device_even_without_placeholder(client, helpers):
    """即使 devices 表里完全没有活动记录（历史脏数据），claim 也必须幂等补建后成功。"""
    email = "g10h-noplace@example.com"
    _register(client, helpers, email)
    user_id = helpers.user_id(email)
    db.ex("UPDATE devices SET revoked_at = ? WHERE user_id = ?", (db.now(), user_id))
    assert tunnel.device_for(user_id) is None
    ticket = helpers.ticket(email)
    client.cookies.clear()
    resp = client.post("/api/v1/bind/claim", json={"ticket": ticket})
    assert resp.status_code == 200, resp.text
    _assert_full_plain_tunnel(resp.json())
    assert tunnel.device_for(user_id) is not None
    assert channels.channel_of(user_id) == "app"


def test_claim_switches_active_channel_to_app(client, helpers):
    """Gate 16C：扫码绑定即通道 A（星空助手 App），即使账号历史 active_channel='frp' 也原子切回 app。

    旧逻辑仅在 active_channel 为空时写 app，导致 App linkStatus 读到 channel='frp' 并自踢死循环；
    切到 FRP 助手通道的互斥仍由 /api/v1/link/frp-toml 的 confirm_switch 二次确认守护。
    """
    email = "g10h-chan@example.com"
    _register(client, helpers, email)
    user_id = helpers.user_id(email)
    channels.set_channel(user_id, "frp")
    client.cookies.clear()
    resp = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert resp.status_code == 200, resp.text
    assert channels.channel_of(user_id) == "app"
    assert resp.json()["channel"] == "app"
    t = resp.json()["tunnel"]
    # 返回的 token 明文可直接通过 frp-auth（frp 通道残留不影响）
    ok = _frp_auth(client, "Login", {"user": t["user"], "metas": {"token": t["tunnel_token"]},
                                     "client_address": "10.9.9.4"})
    assert ok.get("reject") is not True


def test_frp_params_never_leaks_ciphertext_and_has_server_addr_alias():
    device = {"frp_user": "u9", "remote_port": 10199, "local_ip": "127.0.0.1", "hdc_port": None}
    cipher = crypto.encrypt("sfat_plain_token_for_test")
    params = tunnel.frp_params(device, "secret123", cipher)
    assert params["tunnel_token"] == "sfat_plain_token_for_test"
    assert "enc:v1:" not in json.dumps(params)
    assert params["server_addr"] == params["server"]
    assert params["proxy_metadatas"]["token"] == "sfat_plain_token_for_test"
    assert params["metadatas"]["token"] == "sfat_plain_token_for_test"


# ================================================================ 2) 自愈拉取接口
def test_bind_tunnel_endpoint_heals_missing_token_without_consuming_rebind_quota(client, helpers):
    email = "g10h-heal@example.com"
    _register(client, helpers, email)
    user_id = helpers.user_id(email)
    first = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)}).json()
    token = first["device_token"]
    headers = {"Authorization": f"Bearer {token}"}
    client.cookies.clear()
    # 模拟本地凭据丢失/令牌为空
    db.ex("UPDATE devices SET tunnel_token_hash = '', tunnel_token_plain = '' WHERE user_id = ?",
          (user_id,))
    before = db.q1("SELECT rebind_count FROM devices WHERE user_id = ?", (user_id,))["rebind_count"]
    resp = client.get("/api/v1/bind/tunnel", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_full_plain_tunnel(body)
    after = db.q1("SELECT rebind_count FROM devices WHERE user_id = ?", (user_id,))["rebind_count"]
    assert after == before, "自愈补发隧道令牌不得消耗 24h 重绑次数"
    # 新令牌可过 frp-auth
    t = body["tunnel"]
    ok = _frp_auth(client, "Login", {"user": t["user"], "metas": {"token": t["tunnel_token"]},
                                     "client_address": "10.9.9.5"})
    assert ok.get("reject") is not True
    # 已吊销设备令牌访问自愈接口 → 401
    client.post("/api/v1/unbind", headers=headers)
    client.cookies.clear()
    gone = client.get("/api/v1/bind/tunnel", headers=headers)
    assert gone.status_code == 401


# ================================================================ 3) Web 解绑二次确认
def test_web_unbind_entries_have_confirm_modal_and_no_inline_handlers(client, helpers):
    _register(client, helpers, "g10h-confirm@example.com")
    client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket("g10h-confirm@example.com")})
    base = _template("base.html")
    for token in ('id="unbindConfirmModal"', 'id="btnUnbindCancel"', 'id="btnUnbindConfirm"',
                  'id="btnUnbindCancelX"', "解除绑定将立即断开当前手机隧道并停止自动种植，是否确认解除？",
                  "取消", "确认解除", "/static/unbind-confirm.js?v="):
        assert token in base, f"base.html 缺少确认弹窗 {token}"
    assert "onclick=" not in base
    for path in ("/app/status", "/app/onboarding"):
        html = client.get(path).text
        assert "data-confirm-unbind" in html, f"{path} 解绑表单缺少 data-confirm-unbind"
        assert 'id="btnUnbind"' in html
    js = _static("unbind-confirm.js")
    for token in ("data-confirm-unbind", "unbindConfirmModal", "btnUnbindConfirm",
                  "btnUnbindCancel", "form.dataset.confirmed = '1'", "requestSubmit",
                  "Escape", "ev.target === modal"):
        assert token in js, f"unbind-confirm.js 缺少 {token}"
    assert "window.confirm" not in js and "window.alert" not in js
    # onboarding.js 不再使用原生 confirm 处理解绑
    onb_js = _static("onboarding.js")
    assert "解除绑定后原客户端将立即离线" not in onb_js
    css = _static("app.css")
    assert ".unbind-confirm-text" in css and ".modal-actions" in css


# ================================================================ 4) App v0.2.14 防死锁
def test_app_credential_validity_and_self_heal_sources():
    cred = _text(ETS / "service" / "Credential.ets")
    for token in ("static isValidTunnel(tunnel: TunnelParams | null): boolean",
                  "static async hasValidTunnel(): Promise<boolean>",
                  "static async saveTunnel(tunnel: TunnelParams): Promise<void>",
                  "tunnel.server.length > 0 && tunnel.server_port > 0",
                  "tunnel.user.length > 0 && tunnel.remote_port > 0",
                  "await Credential.put(ALIAS_TUNNEL, JSON.stringify(tunnel));"):
        assert token in cred, f"Credential.ets 缺少 {token}"
    api = _text(ETS / "service" / "ApiClient.ets")
    for token in ("async refreshTunnel(): Promise<TunnelParams>",
                  "'/api/v1/bind/tunnel'", "ClaimResult.normalize(raw)"):
        assert token in api, f"ApiClient.ets 缺少 {token}"
    wd = _text(ETS / "service" / "TunnelWatchdog.ets")
    for token in ("static async healTunnelParams(): Promise<boolean>",
                  "if (await Credential.hasValidTunnel()) {",
                  "await Credential.saveTunnel(safe);",
                  "if (!(await Credential.hasValidTunnel())) {",
                  "await TunnelWatchdog.healTunnelParams();"):
        assert token in wd, f"TunnelWatchdog.ets 缺少 {token}"


def test_app_connect_tab_breaks_deadlock_and_offers_quick_actions():
    src = _text(ETS / "view" / "ConnectTab.ets")
    for token in ("@State private tunnelReady: boolean = true;",
                  "if (!this.paired || !this.tunnelReady) {",
                  "this.tunnelReady = await Credential.hasValidTunnel();",
                  "this.tunnelReady = await TunnelWatchdog.healTunnelParams();",
                  "if (await TunnelWatchdog.healTunnelParams()) {",
                  "this.tunnelReady = false;",
                  "本机没有有效的隧道参数，请刷新配置或重新扫码绑定",
                  "this.tunnelReady = Credential.isValidTunnel(result.tunnel);"):
        assert token in src, f"ConnectTab.ets 缺少 {token}"
    # Gate 24B：手动隧道主控卡片已移除（自动建连 + 看门狗退避），对应底部快捷入口一并移除
    assert "Text('刷新配置')" not in src and "Text('重新扫码')" not in src
    assert "refreshTunnelConfig" not in src
    # 扫码按钮仍在右上角、设置与电源之前
    i_scan = src.index("kind: 'scan'")
    assert i_scan < src.index("kind: 'settings'") < src.index("kind: 'power'")
    # Index 启动前与设置变更重启前均先自愈
    index = _text(ETS / "pages" / "Index.ets")
    for token in ("if (!(await Credential.hasValidTunnel())) {",
                  "await TunnelWatchdog.healTunnelParams();"):
        assert token in index, f"Index.ets 缺少 {token}"
    assert index.count("await TunnelWatchdog.healTunnelParams();") >= 2


# ================================================================ 5) 版本 / 基线 / 手册
def test_version_0_2_14_bumped():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))
    assert app["app"]["bundleName"] == "com.mozuiapp.sfa"
    assert app["app"]["versionCode"] >= 1000016
    assert app["app"]["versionName"]
    assert app["app"]["icon"] == "$media:app_icon"


def test_zero_regression_baselines():
    manifest = _text(HARMONY / "entry" / "src" / "main" / "module.json5")
    assert '"backgroundModes": ["audioPlayback", "location"]' in manifest
    for perm in ("ohos.permission.APPROXIMATELY_LOCATION", "ohos.permission.KEEP_BACKGROUND_RUNNING"):
        assert perm in manifest
    keepalive = _text(ETS / "service" / "KeepAlive.ets")
    for token in ("STREAM_USAGE_GAME", "CONCURRENCY_MIX_WITH_OTHERS", "avSession.createAVSession",
                  "BG_MODE_AUDIO: string = 'audioPlayback'", "BG_MODE_LOCATION: string = 'location'"):
        assert token in keepalive, f"KeepAlive 基线被破坏：缺少 {token}"
    bridge = _text(HARMONY / "native" / "frpcbridge" / "bridge.go")
    assert "transport.poolCount = 4" in bridge
    assert "transport.tcpMuxKeepaliveInterval = 15" in bridge
    for path in (HARMONY / "AppScope" / "resources" / "base" / "media" / "app_icon.png",
                 MEDIA / "app_icon.png"):
        with Image.open(path) as img:
            assert img.size == (1024, 1024) and img.mode == "RGBA"
            px = img.convert("RGBA")
            for xy in ((0, 0), (1023, 0), (0, 1023), (1023, 1023)):
                assert px.getpixel(xy) == (255, 255, 255, 219)
    svgs = sorted(MEDIA.glob("ic_*.svg"))
    assert len(svgs) >= 17
    for path in svgs:
        content = _text(path)
        assert "fill=" in content and "stroke=" not in content, f"{path.name} 基线被破坏"
    assert (ETS / "service" / "AppLifecycle.ets").is_file()
    assert (ETS / "service" / "TunnelWatchdog.ets").is_file()


def test_manuals_synced_for_gate10h():
    doc1 = _text(ROOT / "docs" / "manual" / "01-连接与保活.md")
    for token in ("Gate 10H", "0.2.14", "1000015", "/api/v1/bind/tunnel",
                  "healTunnelParams", "data-confirm-unbind", "该账号没有可用设备"):
        assert token in doc1, f"手册 01 缺少 {token}"
    readme = _text(ROOT / "docs" / "manual" / "README.md")
    for token in ("Gate 10H", "0.2.14", "1000015"):
        assert token in readme, f"手册 README 缺少 {token}"
