"""极速热修 v0.2.5：
1. 未绑定状态下「服务状态」跳转死循环（GET /app/status 必须 200 + 二维码，绝不 303）；
2. 鸿蒙 App 重绑自踢：Credential/ApiClient 鉴权世代 authEpoch + 过期在途 401 静默丢弃。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ETS = ROOT / "sfa_harmony" / "entry" / "src" / "main" / "ets"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ================================================================ 1) /app/status 未绑定不再重定向
def test_unbound_status_returns_200_with_qr_plate(client, helpers):
    helpers.register(client, "hotfix025-unbound@example.com")
    resp = client.get("/app/status", follow_redirects=False)
    assert resp.status_code == 200, f"未绑定访问 /app/status 必须 200，实际 {resp.status_code}"
    assert "location" not in {k.lower() for k in resp.headers}
    body = resp.text
    # Gate 10C：扫码绑定二维码迁至连接向导；状态页仍展示未绑定状态与设备信息
    assert "未绑定" in body and "等待扫码绑定" in body
    assert 'id="deviceInfoPanel"' in body
    # 仅根入口 /app 保留首次分流
    root = client.get("/app", follow_redirects=False)
    assert root.status_code == 303
    assert root.headers["location"] == "/app/onboarding"


def test_nav_and_onboarding_a3_point_directly_to_status_and_no_redirect_loop():
    base = _text(ROOT / "sfa_web" / "templates" / "base.html")
    rail = base[base.index('<aside class="rail"'):base.index("</aside>")]
    assert 'href="/app/status"' in rail, "左侧菜单「服务状态」必须直达 /app/status"
    onboarding = _text(ROOT / "sfa_web" / "templates" / "onboarding.html")
    # Gate 10C：二维码原地展示在向导步骤 3，不再跳转服务状态页
    assert 'id="bindQrBox"' in onboarding and "qr-plate" in onboarding
    assert 'href="/app"' not in onboarding, "向导页不得绕经 /app 根分流入口"
    console = _text(ROOT / "sfa_web" / "routes" / "console.py")
    start = console.index("async def status_page")
    status_fn = console[start:console.index("async def onboarding_page")]
    assert 'RedirectResponse("/app/onboarding"' not in status_fn, (
        "/app/status 不得 303 回 /app/onboarding"
    )


def test_link_status_bound_flag_and_connect_js_reads_it(client, helpers):
    helpers.register(client, "hotfix025-bound@example.com")
    # 打开未绑定服务状态页会签发占位设备票据，但账号仍应显示未绑定
    assert client.get("/app/status", follow_redirects=False).status_code == 200
    body = client.get("/api/v1/link/status").json()
    assert body["bound"] is False
    assert body["online"] is False
    ticket = helpers.ticket("hotfix025-bound@example.com")
    claim = client.post("/api/v1/bind/claim", json={"ticket": ticket})
    assert claim.status_code == 200, claim.text
    bound = client.get("/api/v1/link/status").json()
    assert bound["bound"] is True
    js = _text(ROOT / "sfa_web" / "static" / "connect.js")
    assert "data.bound" in js and "等待扫码绑定" in js


# ================================================================ 2) App authEpoch 防自踢
def test_credential_auth_epoch_bumped_on_save_and_clear():
    cred = _text(ETS / "service" / "Credential.ets")
    assert "private static authEpoch: number = 0;" in cred
    assert "static currentAuthEpoch(): number" in cred
    assert "static bumpAuthEpoch(): number" in cred
    assert "static latestToken(): string" in cred
    save_block = cred[cred.index("static async save"):cred.index("private static async put")]
    assert "Credential.bumpAuthEpoch();" in save_block
    bump_at = save_block.index("Credential.bumpAuthEpoch();")
    put_at = save_block.index("Credential.put(ALIAS_TOKEN")
    assert bump_at < put_at
    assert "Credential.rememberToken(token);" in save_block
    clear_block = cred[cred.index("static async clear"):]
    assert "Credential.bumpAuthEpoch();" in clear_block
    assert "Credential.rememberToken('');" in clear_block
    clear_at = clear_block.index("Credential.bumpAuthEpoch();")
    remove_at = clear_block.index("Credential.remove(ALIAS_TOKEN")
    assert clear_at < remove_at


def test_api_client_checks_epoch_and_token_before_kicked_out():
    api = _text(ETS / "service" / "ApiClient.ets")
    assert "import { Credential } from './Credential';" in api
    assert "const reqEpoch: number = Credential.currentAuthEpoch();" in api
    # Gate 16C：请求优先取 Credential 最新 token 镜像（跨页面实例自动跟随重绑后的新凭证）
    assert "Credential.latestToken().length > 0" in api
    assert "headers.Authorization = 'Bearer ' + reqToken;" in api
    assert "reqEpoch !== Credential.currentAuthEpoch()" in api
    assert "reqToken !== Credential.latestToken()" in api
    assert "beginRebind(): number" in api
    assert "Credential.bumpAuthEpoch();" in api
    # 过期在途请求抛 STALE_AUTH，真实顶号才抛 KICKED_OUT（任意 401 均先做双校验）
    stale_at = api.index("throw new Error('STALE_AUTH')")
    kicked_at = api.index("throw new Error('KICKED_OUT')")
    assert stale_at < kicked_at
    assert "if (epochStale || tokenStale) {" in api
    assert "if (response.responseCode === 401) {" in api
    assert "if (text.indexOf('TOKEN_REVOKED') >= 0) {" in api


def test_connect_tab_stops_polling_and_bumps_epoch_before_claim():
    connect = _text(ETS / "view" / "ConnectTab.ets")
    start = connect.index("private async bindFromTicket")
    claim_at = connect.index("await this.api.claim(ticket)", start)
    before = connect[start:claim_at]
    assert "this.stopPolling();" in before, "发起 claim 前必须先停止旧轮询"
    assert "this.api.beginRebind();" in before, "发起 claim 前必须先推进鉴权世代"
    assert before.index("this.stopPolling();") < before.index("this.api.beginRebind();")
    assert "this.kickedNotified = false;" in before
    # claim 失败时恢复旧 token 并重启轮询
    after = connect[claim_at:connect.index("private async scan()", claim_at)]
    assert "Credential.token()" in after and "this.api.setToken(token)" in after
    # 过期在途请求被静默忽略，不触发清凭据/弹窗自踢
    assert "text.indexOf('STALE_AUTH') >= 0" in connect


def test_farm_tab_ignores_stale_auth_and_version_is_at_least_0_2_5():
    farm = _text(ETS / "view" / "FarmTab.ets")
    assert "text.indexOf('STALE_AUTH') >= 0" in farm
    app = _text(ROOT / "sfa_harmony" / "AppScope" / "app.json5")
    code = int(re.search(r'"versionCode":\s*(\d+)', app).group(1))
    assert code >= 1000006
    assert '"versionName"' in app
