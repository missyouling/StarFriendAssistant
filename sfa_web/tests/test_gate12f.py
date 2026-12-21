"""Gate 12F：AGC 调试 Profile 自动查询 + VPS 自动重签工具链 resign.sh + 状态页底部小字对齐。

覆盖：
  1. POST /api/v1/admin/settings/agc/discover-profiles：权限保护（匿名 401 / 非管理员 403）、
     mock 华为 Connect API 正常返回精简 Profile 列表、失败提示可读且不泄露 secret/token；
  2. deploy/resign_hap.sh：bash -n 语法检查 + 参数/环境契约自检（无硬编码密码/证书）；
  3. /app/status 在 CF 启用时切换底部数据源文案（stale 附带「缓存兜底」），未启用保持原提示；
  4. 守卫测试：仓库内无 .p12/.cer/.p7b 证书文件、无硬编码密码；.gitignore 已忽略签名材料；
  5. Dockerfile 含 headless JRE；compose 挂载 /srv/sfa/signing（只读）。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from sfa_web import agc_signing, db, system_settings

ROOT = Path(__file__).resolve().parents[2]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _static(name: str) -> str:
    return _text(ROOT / "sfa_web" / "static" / name)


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


PROVISION_LIST = {
    "ret": {"code": 0, "msg": "success"},
    "totalCount": 2,
    "provisionList": [
        {
            "id": "140000000000000001",
            "provisionName": "sfa-profile",
            "provisionType": 1,
            "certName": "sfa-debug",
            "deviceList": [
                {"id": "1", "deviceName": "mate80", "udid": "a" * 64, "deviceType": 1},
                {"id": "2", "deviceName": "test", "udid": "b" * 64, "deviceType": 1},
            ],
            "expireTime": 1844598288000,
            "updateTime": 1718363106749,
            "appId": "app-1",
        },
        {
            "id": "140000000000000002",
            "provisionName": "release-profile",
            "provisionType": 2,
            "certName": "sfa-release",
            "deviceList": [],
            "expireTime": 0,
        },
    ],
}


def _patch_transport(monkeypatch, *, token="tok-xyz-999", payload=None, error=None):
    calls: list[dict] = []

    def fake_token(creds):
        calls.append({"token": dict(creds)})
        if error == "token":
            raise agc_signing.AgcError("取 token HTTP 401")
        return token

    def fake_get_json(url, headers=None, timeout=30.0):
        calls.append({"url": url, "headers": dict(headers or {})})
        if error == "http":
            raise agc_signing.AgcError("HTTP 500: upstream boom")
        return payload if payload is not None else PROVISION_LIST

    monkeypatch.setattr(agc_signing, "fetch_token", fake_token)
    monkeypatch.setattr(agc_signing, "_transport_get_json", fake_get_json)
    return calls


# ================================================================ 1) 查询调试 Profile
def test_discover_profiles_requires_admin(client, helpers, monkeypatch):
    # 匿名 401
    client.cookies.clear()
    assert client.post("/api/v1/admin/settings/agc/discover-profiles", json={}).status_code == 401
    # 普通登录用户 403
    _register(client, helpers, "g12f-user@example.com")
    assert client.post("/api/v1/admin/settings/agc/discover-profiles", json={}).status_code == 403
    # 管理员可调用
    _make_admin("g12f-user@example.com")
    _patch_transport(monkeypatch)
    system_settings.update({"agc_client_id": "cid", "agc_client_secret": "csecret",
                            "agc_app_id": "app-1"})
    resp = client.post("/api/v1/admin/settings/agc/discover-profiles", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True


def test_discover_profiles_returns_simplified_list_and_uses_saved_creds(client, helpers, monkeypatch):
    _register(client, helpers, "g12f-admin@example.com")
    _make_admin("g12f-admin@example.com")
    system_settings.update({"agc_client_id": "cid", "agc_client_secret": "csecret",
                            "agc_app_id": "app-1"})
    calls = _patch_transport(monkeypatch, token="tok-xyz-999")
    body = client.post("/api/v1/admin/settings/agc/discover-profiles", json={}).json()
    assert body["ok"] is True and body["total"] == 2
    items = body["profiles"]
    first = items[0]
    assert set(first.keys()) == {"id", "name", "cert_name", "type", "device_count", "expire_time"}
    assert first["id"] == "140000000000000001"
    assert first["name"] == "sfa-profile"
    assert first["cert_name"] == "sfa-debug"
    assert first["type"] == "debug"
    assert first["device_count"] == 2
    assert first["expire_time"] == 1844598288000
    assert items[1]["type"] == "release" and items[1]["device_count"] == 0
    # 请求华为 API：GET /publish/v3/provision/list，带 Bearer + client_id + appId
    get_call = next(c for c in calls if "url" in c)
    assert get_call["url"].endswith("/api/publish/v3/provision/list?fromRecCount=1&maxReqCount=100")
    assert get_call["headers"]["Authorization"] == "Bearer tok-xyz-999"
    assert get_call["headers"]["client_id"] == "cid"
    assert get_call["headers"]["appId"] == "app-1"
    # 响应里绝不出现 secret 或 token
    dumped = str(body)
    assert "csecret" not in dumped and "tok-xyz-999" not in dumped


def test_discover_profiles_accepts_body_overrides(client, helpers, monkeypatch):
    _register(client, helpers, "g12f-override@example.com")
    _make_admin("g12f-override@example.com")
    system_settings.update({"agc_client_id": "", "agc_client_secret": "", "agc_app_id": ""})
    calls = _patch_transport(monkeypatch)
    body = client.post("/api/v1/admin/settings/agc/discover-profiles", json={
        "client_id": "cid2", "client_secret": "csecret2", "app_id": "app-2",
        "api_base": "https://api.example.test/api",
    }).json()
    assert body["ok"] is True and len(body["profiles"]) == 2
    assert calls[0]["token"]["client_id"] == "cid2"
    assert calls[0]["token"]["client_secret"] == "csecret2"
    assert calls[0]["token"]["app_id"] == "app-2"
    assert calls[0]["token"]["api_base"] == "https://api.example.test/api"
    get_call = next(c for c in calls if "url" in c)
    assert get_call["url"].startswith("https://api.example.test/api/publish/v3/provision/list")


def test_discover_profiles_missing_credentials_is_readable_400(client, helpers, monkeypatch):
    _register(client, helpers, "g12f-missing@example.com")
    _make_admin("g12f-missing@example.com")
    system_settings.update({"agc_client_id": "", "agc_client_secret": "", "agc_app_id": ""})
    resp = client.post("/api/v1/admin/settings/agc/discover-profiles", json={})
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False and "缺少 AGC 凭据" in body["msg"]


def test_discover_profiles_error_is_friendly_and_never_leaks_secret_or_token(
        client, helpers, monkeypatch):
    _register(client, helpers, "g12f-err@example.com")
    _make_admin("g12f-err@example.com")
    secret = "s3cr3t-pass-42"
    system_settings.update({"agc_client_id": "cid", "agc_client_secret": secret,
                            "agc_app_id": "app-1"})

    # 上游错误信息里故意回显 secret / token，验证脱敏
    def fake_token(creds):
        return "tok-leak-me"

    def fake_get_json(url, headers=None, timeout=30.0):
        raise agc_signing.AgcError(f"HTTP 500: bad {secret} token tok-leak-me")

    monkeypatch.setattr(agc_signing, "fetch_token", fake_token)
    monkeypatch.setattr(agc_signing, "_transport_get_json", fake_get_json)
    resp = client.post("/api/v1/admin/settings/agc/discover-profiles", json={})
    assert resp.status_code == 400
    msg = resp.json()["msg"]
    assert secret not in msg and "tok-leak-me" not in msg, msg
    assert "HTTP 500" in msg and "***" in msg

    # AGC 返回 ret.code != 0 → 可读错误
    monkeypatch.setattr(agc_signing, "_transport_get_json", lambda *a, **k: {
        "ret": {"code": 401, "msg": "token invalid"}, "provisionList": []})
    resp2 = client.post("/api/v1/admin/settings/agc/discover-profiles", json={})
    assert resp2.status_code == 400
    assert "AGC 接口错误" in resp2.json()["msg"] and "token invalid" in resp2.json()["msg"]

    # 取 token 失败同样友好
    def fail_token(creds):
        raise agc_signing.AgcError("取 token HTTP 401")

    monkeypatch.setattr(agc_signing, "fetch_token", fail_token)
    resp3 = client.post("/api/v1/admin/settings/agc/discover-profiles", json={})
    assert resp3.status_code == 400 and "取 token HTTP 401" in resp3.json()["msg"]


def test_settings_page_has_discover_profiles_button(client, helpers):
    _register(client, helpers, "g12f-page@example.com")
    _make_admin("g12f-page@example.com")
    html = client.get("/app/settings").text
    assert 'id="btn-discover-profiles">查询调试 Profile<' in html
    assert 'id="agcProfileList"' in html and 'id="agcDiscoverResult"' in html
    # 手动输入 Profile ID 的能力保留
    assert 'id="a-agc-profile-id"' in html
    js = _static("settings.js")
    for token in ("discoverProfiles", "/api/v1/admin/settings/agc/discover-profiles",
                  "paintProfileList", "agcProfileList", "data-profile-id", "agc_profile_id",
                  "btn-discover-profiles"):
        assert token in js, f"settings.js 缺少查询调试 Profile 逻辑 {token}"


# ================================================================ 2) resign_hap.sh 契约
def test_resign_script_syntax_and_contract():
    script = ROOT / "deploy" / "resign_hap.sh"
    assert script.is_file(), "缺少 deploy/resign_hap.sh"
    done = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    text = script.read_text(encoding="utf-8")
    # 契约：读取外部 signing.env；不硬编码密码/证书路径；sign-app + verify-app；原子替换
    for token in ("SIGNING_ENV", "signing.env", "sign-app", "verify-app",
                  "verify-app success", "KEY_PWD_FILE", "KEYSTORE_FILE", "APP_CERT_FILE",
                  "PROFILE_FILE", "SIGN_TOOL_JAR", "sha256sum", "mv -f", "set -euo pipefail"):
        assert token in text, f"resign_hap.sh 缺少 {token}"
    # 密码只从文件读取，且输出经 SCRUB 过滤
    assert 'KEY_PWD="$(cat "$KEY_PWD_FILE")"' in text
    assert "sed -e \"s|${KEY_PWD}|***|g\"" in text
    # 不包含任何硬编码的证书/密钥路径或密码
    for bad in ("/srv/sfa/signing/sfa.p12", "/srv/sfa/signing/sfa-debug.cer",
                "/srv/sfa/signing/sfa-profileDebug.p7b", "keystorePwd=", "keyPwd="):
        assert bad not in text, f"resign_hap.sh 不应硬编码 {bad}"
    # 校验失败不得替换目标文件（DRY_RUN 分支先校验再输出）
    assert 'grep -q "verify-app success"' in text


# ================================================================ 3) 状态页底部数据源文案
def test_status_footer_switches_to_cf_source_when_enabled(client, helpers):
    _register(client, helpers, "g12f-status@example.com", bind=True)
    html = client.get("/app/status").text
    # 原版底部提示节点仍在（未启用 CF 时保持原提示）
    assert 'id="hbWindow"' in html
    js = _static("cf-monitor.js")
    for token in ("数据来源：CF-Server-Monitor · 更新于 ", "（30 秒缓存）", "· 缓存兜底",
                  "paintFooter", "hbWindow"):
        assert token in js, f"cf-monitor.js 缺少底部数据源文案 {token}"
    # monitor.js 在 CF 启用时不再覆盖底部小字
    mon = _static("monitor.js")
    assert "if (winEl && !cfEnabled)" in mon
    assert "数据来源：CF-Server-Monitor" not in mon


# ================================================================ 4) 守卫：证书与密码不入仓
def test_repo_has_no_signing_certificates_or_hardcoded_passwords():
    forbidden_suffixes = {".p12", ".p7b", ".cer", ".jks", ".keystore", ".pem"}
    hits: list[str] = []
    for path in ROOT.rglob("*"):
        parts = set(path.parts)
        # 跳过依赖目录与版本库元数据（.venv 里的 certifi 根证书不属于本项目）
        if parts & {".git", ".venv", "venv", "node_modules"} or not path.is_file():
            continue
        if path.suffix.lower() in forbidden_suffixes:
            # tests 目录里若有证书夹具也一律禁止（签名材料只允许在 VPS /srv/sfa/signing）
            hits.append(str(path.relative_to(ROOT)))
    assert hits == [], f"仓库出现证书/密钥文件：{hits}"
    gitignore = _text(ROOT / ".gitignore")
    for pattern in ("*.p12", "*.p7b", "*.cer", "signing.env", "pass.txt"):
        assert pattern in gitignore, f".gitignore 缺少 {pattern}"
    # 源码/脚本里无硬编码的签名密码或 p12 密码
    for rel in ("deploy/resign_hap.sh", "sfa_web/agc_signing.py"):
        text = _text(ROOT / rel)
        for bad in ("sfa123456", "PASSWORD=", "password = \"", "pwd = \""):
            assert bad not in text, f"{rel} 疑似硬编码密码：{bad}"


# ================================================================ 5) 容器 JRE 与签名挂载
def test_dockerfile_has_headless_jre_and_compose_mounts_signing():
    dockerfile = _text(ROOT / "sfa_web" / "Dockerfile")
    assert "default-jre-headless" in dockerfile or "openjdk-17-jre-headless" in dockerfile
    for compose_rel in ("docker-compose.yml", "sfa_web/docker-compose.yml"):
        compose = _text(ROOT / compose_rel)
        assert "/srv/sfa/signing:/srv/sfa/signing:ro" in compose, f"{compose_rel} 缺少签名目录挂载"
        assert "/srv/sfa/signing/hap-sign-tool.jar:" in compose, f"{compose_rel} 缺少签名工具挂载"
