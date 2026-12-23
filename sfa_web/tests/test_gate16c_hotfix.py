"""Gate 16C-Hotfix：扫码绑定后被误判「设备已解绑/已切换通道」死循环根治。

复现与回归：
  1. 解绑（Web/App）→ 新票 → 扫码绑定 → bind/tunnel / link/status / link/ping / metrics / ws/chat
     全部 200 且 channel='app'、platform='HarmonyOS'、users.active_channel='app'；
  2. 旧 device_token 并发请求返回 401（code=TOKEN_REVOKED + reason=device_unbound）且不影响新 token；
  3. 历史 active_channel='frp' 的账号扫码后强制切回 'app'（消除 App 读到 frp 自踢死循环）；
  4. 已绑定状态「重新扫码绑定」原子覆盖旧设备：旧 token 变 KICKED_OUT，无脏行（每账号最多 1 条活动设备）；
  5. 解绑单事务清理：旧 token REVOKED、设备令牌/隧道令牌/网络字段清空、active_channel 清空、占位设备就绪；
  6. 存量 android 鸿蒙设备 platform 安全修复为 HarmonyOS；
  7. Web 连接向导「重新扫码绑定」入口 + 确认弹窗 + App 端旧请求防反杀静态约束。
"""
from __future__ import annotations

import json
from pathlib import Path

from sfa_web import channels, db, security

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
ETS = HARMONY / "entry" / "src" / "main" / "ets"
WEB = ROOT / "sfa_web"
STATIC = WEB / "static"
TEMPLATES = WEB / "templates"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(client, helpers, email: str) -> int:
    response, _invite = helpers.register(client, email)
    assert response.status_code == 303, response.text
    return helpers.user_id(email)


def _claim(client, helpers, email: str) -> dict:
    resp = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _active_devices(user_id: int) -> list[dict]:
    return db.q("SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0 ORDER BY id", (user_id,))


# ================================================================ 1) 解绑 → 重扫全链路 200
def test_unbind_then_rescan_all_endpoints_ok_and_app_channel(client, helpers):
    email = "g16c-loop@example.com"
    user_id = _register(client, helpers, email)
    client.cookies.clear()
    first = _claim(client, helpers, email)
    old_token = first["device_token"]
    assert first["channel"] == "app" and first["platform"] == "HarmonyOS"
    # 模拟历史遗留：此前用过 FRP 通道（线上 user_id=1 正是 active_channel='frp' 触发死循环）
    channels.set_channel(user_id, "frp")
    db.ex("UPDATE devices SET platform = 'android' WHERE user_id = ? AND revoked_at = 0", (user_id,))

    # Web 解绑（POST /app/unbind）：单事务清理 + 补建占位设备
    helpers.login_as(client, email)
    res = client.post("/app/unbind", follow_redirects=False)
    assert res.status_code == 303
    # 旧 token 立刻 401（REVOKED）——清 Cookie，强制走设备 Bearer 鉴权
    client.cookies.clear()
    old_resp = client.get("/api/v1/link/status", headers=_bearer(old_token))
    assert old_resp.status_code == 401
    detail = old_resp.json()["detail"]
    assert detail["code"] == "TOKEN_REVOKED" and detail["reason"] == "device_unbound"
    # 解绑后：激活行仅占位设备（无旧 token/secret/隧道令牌/网络字段），active_channel 已清空
    actives = _active_devices(user_id)
    assert len(actives) == 1
    ph = actives[0]
    assert ph["tunnel_token_hash"] == "" and ph["tunnel_token_plain"] == ""
    assert int(ph["last_seen_at"] or 0) == 0 and ph["revoked_at"] == 0
    revoked_rows = db.q("SELECT * FROM devices WHERE user_id = ? AND revoked_at > 0", (user_id,))
    assert revoked_rows and all(r["revoked_reason"] == "REVOKED" for r in revoked_rows)
    assert all(r["local_ip"] == "" and r["tunnel_token_hash"] == "" for r in revoked_rows)
    assert channels.channel_of(user_id) == ""

    # 重新生成票据并扫码：即使 active_channel 历史上是 frp，也必须原子切回 app
    client.cookies.clear()
    new_ticket = helpers.ticket(email)
    resp = client.post("/api/v1/bind/claim", json={"ticket": new_ticket})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    new_token = payload["device_token"]
    assert new_token != old_token
    assert payload["channel"] == "app" and payload["platform"] == "HarmonyOS"
    tunnel_payload = payload["tunnel"]
    assert tunnel_payload["tunnel_token"] and not str(tunnel_payload["tunnel_token"]).startswith("enc:v1:")

    # 数据库口径：platform=HarmonyOS、active_channel=app、唯一活动设备、旧行彻底清理
    assert channels.channel_of(user_id) == "app"
    actives2 = _active_devices(user_id)
    assert len(actives2) == 1
    dev = actives2[0]
    assert dev["platform"] == "HarmonyOS"
    assert dev["revoked_reason"] == "" and dev["revoked_at"] == 0
    assert dev["token_hash"] == security.digest(new_token)
    assert dev["tunnel_token_hash"] and dev["local_ip"] == "127.0.0.1"

    # 紧接着的全部端上接口 100% 校验通过
    st = client.get("/api/v1/link/status", headers=_bearer(new_token))
    assert st.status_code == 200 and st.json()["channel"] == "app"
    bt = client.get("/api/v1/bind/tunnel", headers=_bearer(new_token))
    assert bt.status_code == 200 and bt.json()["tunnel"]["tunnel_token"]
    ping = client.post("/api/v1/link/ping", headers=_bearer(new_token),
                       json={"app_version_code": 1000026, "app_version_name": "0.2.25"})
    assert ping.status_code == 200
    metrics = client.get("/api/v1/metrics", headers=_bearer(new_token))
    assert metrics.status_code == 200
    assert metrics.json().get("tunnel_channel") == "app"
    # /ws/chat 使用新设备令牌握手成功
    with client.websocket_connect("/ws/chat?token=" + new_token) as ws:
        hello = json.loads(ws.receive_text())
        assert hello["type"] == "hello" and hello["user_id"] == user_id
    # 心跳版本写入时同步 platform=HarmonyOS
    row = db.q1("SELECT platform, app_version_code FROM devices WHERE id = ?", (dev["id"],))
    assert row["platform"] == "HarmonyOS" and int(row["app_version_code"]) == 1000026


# ================================================================ 2) 旧 token 并发请求不影响新 token
def test_old_token_requests_do_not_affect_new_binding(client, helpers):
    email = "g16c-concurrent@example.com"
    user_id = _register(client, helpers, email)
    client.cookies.clear()
    first = _claim(client, helpers, email)
    old_token = first["device_token"]
    # 已绑定状态下直接再次扫码（原子覆盖）→ 旧 token 置 KICKED_OUT
    second = _claim(client, helpers, email)
    new_token = second["device_token"]
    assert new_token != old_token

    # 旧 token 并发发起多路请求：全部 401 且带明确 code/reason
    for path in ("/api/v1/link/status", "/api/v1/bind/tunnel", "/api/v1/metrics"):
        resp = client.get(path, headers=_bearer(old_token))
        assert resp.status_code == 401, (path, resp.text)
        detail = resp.json()["detail"]
        assert detail["code"] == "KICKED_OUT" and detail["reason"] == "channel_switched"
    ping = client.post("/api/v1/link/ping", headers=_bearer(old_token), json={})
    assert ping.status_code == 401 and ping.json()["detail"]["code"] == "KICKED_OUT"

    # 新 token 仍然有效、活跃且是唯一活动设备
    assert client.get("/api/v1/link/status", headers=_bearer(new_token)).status_code == 200
    assert client.get("/api/v1/metrics", headers=_bearer(new_token)).status_code == 200
    actives = _active_devices(user_id)
    assert len(actives) == 1 and actives[0]["token_hash"] == security.digest(new_token)
    assert actives[0]["platform"] == "HarmonyOS"
    # 未知/伪造 token → 401 token_expired
    fake = client.get("/api/v1/link/status", headers=_bearer("sfad_this_token_never_existed"))
    assert fake.status_code == 401
    assert fake.json()["detail"]["reason"] == "token_expired"


# ================================================================ 3) 重新扫码绑定入口（Web）
def test_web_rebind_button_atomic_overwrites_device(client, helpers):
    email = "g16c-rebind@example.com"
    user_id = _register(client, helpers, email)
    client.cookies.clear()
    first = _claim(client, helpers, email)
    old_token = first["device_token"]
    helpers.login_as(client, email)
    page = client.get("/app/onboarding")
    assert page.status_code == 200
    html = page.text
    # 已绑定态同时提供「重新扫码绑定」与「解除绑定」，并带独立确认标记
    assert 'id="btnRebind"' in html and 'action="/app/rebind"' in html
    assert "data-confirm-rebind" in html and 'id="unbindForm"' in html
    assert "重新扫码绑定" in html

    res = client.post("/app/rebind", follow_redirects=False)
    assert res.status_code == 303
    assert res.headers["location"] == "/app/onboarding"
    # 旧 token 立即失效（REVOKED）；先清 Cookie 强制设备 Bearer 鉴权
    client.cookies.clear()
    old_resp = client.get("/api/v1/link/status", headers=_bearer(old_token))
    assert old_resp.status_code == 401
    assert old_resp.json()["detail"]["code"] == "TOKEN_REVOKED"
    helpers.login_as(client, email)
    page2 = client.get("/app/onboarding").text
    assert 'id="bindQrBox"' in page2
    assert 'data-bound="0"' in page2

    # 重新扫码后：无脏行残留（历史吊销行 + 唯一活动设备），新 token 全接口可用
    client.cookies.clear()
    second = _claim(client, helpers, email)
    new_token = second["device_token"]
    actives = _active_devices(user_id)
    assert len(actives) == 1
    active_id = int(actives[0]["id"])
    revoked = db.q("SELECT * FROM devices WHERE user_id = ? AND revoked_at > 0", (user_id,))
    assert revoked and all(int(r["id"]) != active_id for r in revoked)
    assert all(r["token_hash"] == security.digest("") or r["token_hash"] != security.digest(new_token)
               for r in revoked)
    assert client.get("/api/v1/link/status", headers=_bearer(new_token)).json()["channel"] == "app"
    assert client.get("/api/v1/bind/tunnel", headers=_bearer(new_token)).status_code == 200

    # 确认弹窗脚本同时接管两类表单并动态切换文案
    js = _text(STATIC / "unbind-confirm.js")
    for token in ("data-confirm-rebind", "重新扫码绑定", "确认重新绑定", "data-confirm-unbind"):
        assert token in js, f"unbind-confirm.js 缺少 {token}"


# ================================================================ 4) 存量 android 鸿蒙设备修复
def test_legacy_android_harmony_device_platform_repaired(client, helpers):
    user_id = _register(client, helpers, "g16c-migrate@example.com")
    # 模拟存量误标行：有版本/心跳的鸿蒙设备（应修复）与未认领占位（保持原样）
    db.ex(
        "UPDATE devices SET platform = 'android', app_version_code = 1000023,"
        " app_version_name = '0.2.22', last_seen_at = 1798000000 WHERE user_id = ?",
        (user_id,),
    )
    db.init()
    row = db.q1("SELECT platform FROM devices WHERE user_id = ? AND revoked_at = 0", (user_id,))
    assert row["platform"] == "HarmonyOS"
    # 全新占位空设备（无版本/无心跳/无令牌）不会被误改
    uid2 = _register(client, helpers, "g16c-migrate2@example.com")
    ph = db.q1("SELECT platform FROM devices WHERE user_id = ? AND revoked_at = 0", (uid2,))
    assert ph["platform"] == "android"


# ================================================================ 5) App 端防旧请求反杀静态约束
def test_harmony_anti_stale_auth_and_version():
    api = _text(ETS / "service" / "ApiClient.ets")
    # 任意 401 先做世代 + token 双校验并抛 STALE_AUTH（不再只对 KICKED_OUT 生效）
    assert "if (response.responseCode === 401) {" in api
    assert "const tokenStale: boolean = reqToken !== Credential.latestToken();" in api
    assert "throw new Error('STALE_AUTH');" in api
    assert "if (text.indexOf('TOKEN_REVOKED') >= 0) {" in api
    # 请求优先取 Credential 最新 token 镜像（跨页面实例自动跟随新绑定）
    assert "Credential.latestToken().length > 0" in api

    connect = _text(ETS / "view" / "ConnectTab.ets")
    # 扫码前先停 ChatService 与旧轮询，再 beginRebind；成功后用新凭证恢复
    assert "ChatService.stop();" in connect and "this.api.beginRebind();" in connect
    assert "ChatService.start()" in connect
    assert connect.index("ChatService.stop();") < connect.index("this.api.beginRebind();")
    # refreshServer 响应带世代校验（重绑后旧 linkStatus 结果丢弃，不误判 channel='frp'）
    assert "const epochBefore: number = Credential.currentAuthEpoch();" in connect
    assert "if (epochBefore !== Credential.currentAuthEpoch()) {" in connect

    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))["app"]
    assert app["versionName"] == "0.2.25" and app["versionCode"] == 1000026

    # 保活 7 核心文件仍不耦合聊天逻辑（隔离红线）
    for name in ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets", "NetworkWatcher.ets",
                 "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets"):
        src = _text(ETS / "service" / name)
        assert "ChatService" not in src and "ChatNotifier" not in src


def test_claim_short_ticket_and_used_ticket_errors(client, helpers):
    email = "g16c-used@example.com"
    _register(client, helpers, email)
    client.cookies.clear()
    ticket = helpers.ticket(email)
    first = client.post("/api/v1/bind/claim", json={"ticket": ticket})
    assert first.status_code == 200
    # 同一张二维码重复扫描：明确 400「票据已被使用」，不再出现无解释错误
    again = client.post("/api/v1/bind/claim", json={"ticket": ticket})
    assert again.status_code == 400 and "票据已被使用" in again.json()["msg"]
    short = client.post("/api/v1/bind/claim", json={"ticket": "bad-ticket"})
    assert short.status_code == 400
