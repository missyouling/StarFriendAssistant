"""Gate 18D：一次性接入码 + 一键安装工具包 5 步全自动侧载闭环。

覆盖：
  1. 接入码生成（需登录、10 分钟有效、只存 SHA256、新码作废旧未用码）；
  2. 过期码 / 错误码 / 越权 request_id 拒绝（401 / 403 / 404）；
  3. submit-udid 严格 64 位十六进制校验、触发签发并绑定 request_id（无需 Cookie）；
  4. 轮询 pending → signed、queued_manual 友好提示、下载门禁与 X-File-SHA256；
  5. 下载后记录 consumed_at 且过期前允许重下；
  6. zip 打包（纯 ASCII 无 BOM 的 .bat + ui-text.txt 键 100% 匹配 + 登录态内置 helper-config.txt）；
  7. 连接向导通道 A 主推荐卡片 / 接入码倒计时 / 默认折叠手动区。
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from pathlib import Path

from sfa_web import agc_signing, app_release, db, udid_helper
from sfa_web.services import install_helper

ROOT = Path(__file__).resolve().parents[2]
UDID = "61BCBFF0" + "A1B2C3D4" * 7
CODE_RE = re.compile(r"^[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")


# ---------------------------------------------------------------- 测试夹具
def _register(client, helpers, email: str) -> int:
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    return helpers.user_id(email)


def _token(client, helpers, email: str) -> str:
    helpers.login_as(client, email)
    resp = client.post("/api/v1/install-helper/token", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    return str(body["code"])


def _fake_submit(result):
    def _submit(user_id, device_id, udid, **kwargs):
        return {"request_id": 0, "udid": udid, "status": "signed",
                "message": "ok", "idempotent": False, **result}
    return _submit


def _save_request(user_id: int, udid: str, status: str, message: str = "") -> int:
    stamp = db.now()
    return int(db.ex(
        "INSERT INTO sign_requests(user_id, device_id, udid, status, message, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?,?)",
        (user_id, 0, udid, status, message, stamp, stamp)))


def _release(payload: bytes = b"PK\x03\x04gate18d-hap-payload") -> None:
    app_release.save_release(filename="sfa-harmony-signed.hap", data=payload,
                             version_code=1000026, version_name="0.2.26")


# ================================================================ 1) 接入码
def test_token_requires_login_and_stores_hash_only(client, helpers):
    assert client.post("/api/v1/install-helper/token", json={}).status_code == 401
    user_id = _register(client, helpers, "g18d-token@example.com")
    helpers.login_as(client, "g18d-token@example.com")
    resp = client.post("/api/v1/install-helper/token", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["expires_in"] == 600
    assert CODE_RE.match(body["code"]), body["code"]
    assert body["api_base"]
    # 明文不入库：库里只有 SHA256，且有效期 = now + 600
    rows = db.q("SELECT * FROM install_helper_tokens WHERE user_id = ?", (user_id,))
    assert len(rows) == 1
    row = rows[0]
    assert body["code"] not in str(row["token_hash"])
    assert row["token_hash"] == hashlib.sha256(
        install_helper.normalize_code(body["code"]).encode()).hexdigest()
    assert int(row["expires_at"]) - int(row["created_at"]) == 600
    assert int(row["request_id"]) == 0 and int(row["consumed_at"]) == 0
    # 服务端设置页/审计不回落明文
    audit = db.q("SELECT detail FROM audit_log WHERE action = 'install_helper.token'")
    assert audit and body["code"] not in audit[-1]["detail"]


def test_new_token_invalidates_previous_unused_code(client, helpers):
    _register(client, helpers, "g18d-rotate@example.com")
    first = _token(client, helpers, "g18d-rotate@example.com")
    second = _token(client, helpers, "g18d-rotate@example.com")
    assert first != second
    assert install_helper.verify(first)[0] is None, "旧未用码必须被作废"
    assert install_helper.verify(second)[0] is not None


def test_expired_code_is_rejected_with_readable_message(client, helpers):
    user_id = _register(client, helpers, "g18d-expire@example.com")
    code = _token(client, helpers, "g18d-expire@example.com")
    record, error = install_helper.verify(code, now=db.now() + 601)
    assert record is None and "过期" in error
    # 写库过期后 API 同样拒绝（401）
    db.ex("UPDATE install_helper_tokens SET expires_at = ? WHERE user_id = ?",
          (db.now() - 1, user_id))
    resp = client.post("/api/v1/install-helper/submit-udid",
                       json={"code": code, "udid": UDID})
    assert resp.status_code == 401
    assert "过期" in resp.json()["msg"]


def test_submit_rejects_bad_code_and_non_hex_udid(client, helpers):
    _register(client, helpers, "g18d-bad@example.com")
    code = _token(client, helpers, "g18d-bad@example.com")
    bad_code = client.post("/api/v1/install-helper/submit-udid",
                           json={"code": "AAAA-BBBB-CCCC", "udid": UDID})
    assert bad_code.status_code == 401
    assert "接入码" in bad_code.json()["msg"]
    # 非十六进制（含 g/h）→ 400
    not_hex = client.post("/api/v1/install-helper/submit-udid",
                          json={"code": code, "udid": "g" * 64})
    assert not_hex.status_code == 400 and "64 位十六进制" in not_hex.json()["msg"]
    # 位数不足 → 400
    short = client.post("/api/v1/install-helper/submit-udid",
                        json={"code": code, "udid": "a" * 63})
    assert short.status_code == 400
    # 缺接入码 → 401
    missing = client.post("/api/v1/install-helper/submit-udid", json={"udid": UDID})
    assert missing.status_code == 401


def test_submit_binds_request_and_poll_reaches_signed(client, helpers, monkeypatch):
    user_id = _register(client, helpers, "g18d-submit@example.com")
    code = _token(client, helpers, "g18d-submit@example.com")
    # 无 Cookie 也能提交（接入码鉴权）
    client.cookies.clear()
    calls: list[tuple[int, str]] = []

    def fake_submit(uid, device_id, udid, **kwargs):
        calls.append((uid, udid))
        request_id = _save_request(uid, udid, "signed", "设备已加入调试 Profile，安装包已重签")
        return {"request_id": request_id, "udid": udid, "status": "signed",
                "message": "设备已加入调试 Profile，安装包已重签", "idempotent": False}

    monkeypatch.setattr(agc_signing, "submit", fake_submit)
    resp = client.post("/api/v1/install-helper/submit-udid",
                       json={"code": code, "udid": UDID, "device_name": "Mate80"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["status"] == "signed"
    assert body["request_id"] > 0
    assert calls == [(user_id, UDID)]
    # token 绑定 request_id
    token = db.q1("SELECT request_id FROM install_helper_tokens WHERE user_id = ?", (user_id,))
    assert int(token["request_id"]) == int(body["request_id"])
    # 状态轮询（X-Helper-Code 头）
    status = client.get(f"/api/v1/install-helper/status/{body['request_id']}",
                        headers={"X-Helper-Code": code})
    assert status.status_code == 200, status.text
    data = status.json()
    assert data["status"] == "signed"
    assert data["progress_text"] == "签发完成，专属安装包已就绪"
    # 查询参数方式同样可用
    by_query = client.get(f"/api/v1/install-helper/status/{body['request_id']}?code={code}")
    assert by_query.status_code == 200 and by_query.json()["status"] == "signed"


def test_pending_status_maps_queued_and_progress_text(client, helpers, monkeypatch):
    from sfa_web.routes import install_helper as routes_mod

    user_id = _register(client, helpers, "g18d-pending@example.com")
    code = _token(client, helpers, "g18d-pending@example.com")
    monkeypatch.setattr(agc_signing, "submit", _fake_submit({"status": "queued",
                                                            "message": "已有签发任务在进行中"}))
    monkeypatch.setattr(routes_mod, "_kick_queued", lambda *a, **k: None)
    queued_id = _save_request(user_id, UDID, "queued", "已有签发任务在进行中")
    monkeypatch.setattr(agc_signing, "submit",
                        _fake_submit({"status": "queued", "request_id": queued_id,
                                      "message": "已有签发任务在进行中"}))
    client.cookies.clear()
    submit = client.post("/api/v1/install-helper/submit-udid",
                         json={"code": code, "udid": UDID})
    assert submit.status_code == 200, submit.text
    assert submit.json()["status"] == "pending"
    first = client.get(f"/api/v1/install-helper/status/{queued_id}",
                       headers={"X-Helper-Code": code}).json()
    assert first["status"] == "pending" and "等待" in first["progress_text"]
    assert "filename" not in first and "sha256" not in first
    # 进入 signing 后阶段文案随 message 变化
    db.ex("UPDATE sign_requests SET status = 'signing', message = '正在重签' WHERE id = ?",
          (queued_id,))
    second = client.get(f"/api/v1/install-helper/status/{queued_id}",
                        headers={"X-Helper-Code": code}).json()
    assert second["status"] == "signing" and "重签" in second["progress_text"]
    # 未签发完成时下载被拒（409）
    blocked = client.get(f"/api/v1/install-helper/download/{queued_id}",
                         headers={"X-Helper-Code": code})
    assert blocked.status_code == 409 and blocked.json()["status"] == "signing"


def test_queued_manual_reports_friendly_message(client, helpers, monkeypatch):
    _register(client, helpers, "g18d-manual@example.com")
    code = _token(client, helpers, "g18d-manual@example.com")
    monkeypatch.setattr(agc_signing, "submit", _fake_submit({
        "status": "queued_manual",
        "message": "自动签发失败，已转入人工队列：AgcError: mock"}))
    manual_id = _save_request(db.q1("SELECT id FROM users WHERE email = ?",
                                    ("g18d-manual@example.com",))["id"],
                              UDID, "queued_manual", "自动签发失败，已转入人工队列：AgcError: mock")
    monkeypatch.setattr(agc_signing, "submit", _fake_submit({
        "status": "queued_manual", "request_id": manual_id,
        "message": "自动签发失败，已转入人工队列：AgcError: mock"}))
    client.cookies.clear()
    resp = client.post("/api/v1/install-helper/submit-udid",
                       json={"code": code, "udid": UDID})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "queued_manual"
    status = client.get(f"/api/v1/install-helper/status/{manual_id}",
                        headers={"X-Helper-Code": code}).json()
    assert status["status"] == "queued_manual"
    assert "人工队列" in status["progress_text"]
    assert "AgcError" in status["message"]
    # 人工队列不允许下载
    assert client.get(f"/api/v1/install-helper/download/{manual_id}",
                      headers={"X-Helper-Code": code}).status_code == 409


def test_status_and_download_reject_other_users_request(client, helpers):
    owner_id = _register(client, helpers, "g18d-owner@example.com")
    owner_code = _token(client, helpers, "g18d-owner@example.com")
    request_id = _save_request(owner_id, UDID, "signed", "ok")
    # 绑定到 owner 的码
    token = db.q1("SELECT id FROM install_helper_tokens WHERE user_id = ?", (owner_id,))
    install_helper.bind_request(int(token["id"]), request_id)
    # 另一个用户生成自己的码 → 访问 owner 的 request 必须 403
    other_id = _register(client, helpers, "g18d-other@example.com")
    other_code = _token(client, helpers, "g18d-other@example.com")
    assert other_id != owner_id
    for path in (f"/api/v1/install-helper/status/{request_id}",
                 f"/api/v1/install-helper/download/{request_id}"):
        denied = client.get(path, headers={"X-Helper-Code": other_code})
        assert denied.status_code == 403, denied.text
        assert "无权" in denied.json()["msg"]
    # 错误码 401 / 不存在 request 404
    assert client.get(f"/api/v1/install-helper/status/{request_id}",
                      headers={"X-Helper-Code": "ZZZZ-ZZZZ-ZZZZ"}).status_code == 401
    # 即使码有效，绑定到别的 request 时旧 request 也拒绝（403）
    other_request = _save_request(other_id, "b" * 64, "signed", "ok")
    install_helper.bind_request(
        int(db.q1("SELECT id FROM install_helper_tokens WHERE user_id = ?", (other_id,))["id"]),
        other_request)
    stale = client.get(f"/api/v1/install-helper/status/{request_id}",
                       headers={"X-Helper-Code": owner_code})
    assert stale.status_code == 200  # owner 自己的码仍可查自己的 request
    assert client.get("/api/v1/install-helper/status/999999",
                      headers={"X-Helper-Code": owner_code}).status_code == 404


# ================================================================ 2) 下载闭环
def test_download_streams_hap_with_sha256_header_and_is_repeatable(env, client, helpers):
    _register(client, helpers, "g18d-dl@example.com")
    code = _token(client, helpers, "g18d-dl@example.com")
    payload = b"PK\x03\x04gate18d-signed-hap-body" * 8
    _release(payload)
    request_id = _save_request(helpers.user_id("g18d-dl@example.com"), UDID, "signed", "ok")
    token = db.q1("SELECT id FROM install_helper_tokens WHERE user_id = ?",
                  (helpers.user_id("g18d-dl@example.com"),))
    install_helper.bind_request(int(token["id"]), request_id)
    status = client.get(f"/api/v1/install-helper/status/{request_id}",
                        headers={"X-Helper-Code": code}).json()
    assert status["status"] == "signed"
    assert status["filename"] == f"sfa-{UDID[:8]}.hap"
    assert status["sha256"] == hashlib.sha256(payload).hexdigest()
    assert status["size"] == len(payload)
    resp = client.get(f"/api/v1/install-helper/download/{request_id}",
                      headers={"X-Helper-Code": code})
    assert resp.status_code == 200
    assert resp.content == payload
    assert resp.headers["x-file-sha256"] == hashlib.sha256(payload).hexdigest()
    assert f"sfa-{UDID[:8]}.hap" in resp.headers["content-disposition"]
    assert "attachment" in resp.headers["content-disposition"]
    assert resp.headers["cache-control"] == "no-store"
    row = db.q1("SELECT consumed_at FROM install_helper_tokens WHERE id = ?", (int(token["id"]),))
    assert int(row["consumed_at"]) > 0
    # 过期前允许重复下载（下载中断重试）
    again = client.get(f"/api/v1/install-helper/download/{request_id}",
                       headers={"X-Helper-Code": code})
    assert again.status_code == 200 and again.content == payload


def test_download_returns_404_when_release_missing(env, client, helpers):
    _register(client, helpers, "g18d-nohap@example.com")
    code = _token(client, helpers, "g18d-nohap@example.com")
    request_id = _save_request(helpers.user_id("g18d-nohap@example.com"), UDID, "signed", "ok")
    token = db.q1("SELECT id FROM install_helper_tokens WHERE user_id = ?",
                  (helpers.user_id("g18d-nohap@example.com"),))
    install_helper.bind_request(int(token["id"]), request_id)
    # 无版本包时 status 不带 filename/sha256
    status = client.get(f"/api/v1/install-helper/status/{request_id}",
                        headers={"X-Helper-Code": code}).json()
    assert status["status"] == "signed" and "sha256" not in status
    assert client.get(f"/api/v1/install-helper/download/{request_id}",
                      headers={"X-Helper-Code": code}).status_code == 404


# ================================================================ 3) 工具包与批处理
def test_bat_files_are_pure_ascii_without_bom_and_keys_match_exactly():
    raw_install = udid_helper.install_bat_bytes()
    raw_udid = udid_helper.udid_bat_bytes()
    assert raw_install[:3] != b"\xef\xbb\xbf" and raw_udid[:3] != b"\xef\xbb\xbf"
    assert all(byte < 128 for byte in raw_install), "一键安装脚本必须纯 ASCII"
    assert all(byte < 128 for byte in raw_udid), "获取 UDID 脚本必须纯 ASCII"
    lines = raw_install.decode("ascii").split("\r\n")
    assert lines[0] == "@echo off"
    assert lines[1] == "chcp 65001 >nul"
    assert lines[2] == "setlocal enabledelayedexpansion"
    assert "echo on" not in raw_install.decode("ascii")
    keys = {}
    for line in udid_helper.UI_TEXT_CONTENT.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition("=")
        assert sep == "=" and key.isupper() and value, f"文案行不合法：{line}"
        keys[key] = value
    used = set(re.findall(r"!S_([A-Z0-9_]+)!",
                          udid_helper.BAT_CONTENT + udid_helper.INSTALL_BAT_CONTENT))
    assert used - set(keys) == set(), f"批处理引用了不存在的文案键：{used - set(keys)}"
    assert set(keys) - used == set(), f"文案键未被任何批处理使用：{set(keys) - used}"


def test_install_bat_implements_five_step_pipeline():
    bat = udid_helper.INSTALL_BAT_CONTENT
    for token in ("hdc\\hdc.exe", "list targets", "tconn", "bm get --udid",
                  "/api/v1/install-helper/submit-udid",
                  "/api/v1/install-helper/status/",
                  "/api/v1/install-helper/download/",
                  "X-Helper-Code", "helper-config.txt", "*.hap", "\\sfa-!UDID8!.hap",
                  "Get-FileHash -Algorithm SHA256", "certutil", "curl.exe",
                  "install -r", "com.mozuiapp.sfa", "IS_TEMP", "goto MENU",
                  "goto STEP_CODE", "goto POLL_INIT", "goto DOWNLOAD"):
        assert token in bat, f"一键安装脚本缺少 {token}"
    # 轮询：每 3 秒 + 180 秒上限 + queued_manual 不死等
    assert "ping -n 4 127.0.0.1 >nul" in bat
    assert "if !ELAPSED! GEQ 180 goto POLL_TIMEOUT" in bat
    assert 'if "!R_ST!"=="queued_manual" goto MANUAL_QUEUE' in bat
    # 保存 <UDID>.txt（64 字节无换行）+ 剪贴板
    assert '> "!HERE!!UDID!.txt" <nul set /p="!UDID!"' in bat
    assert '<nul set /p="!UDID!"| clip' in bat
    # 压缩包内直接双击拦截
    assert 'if "!IS_TEMP!"=="1" if not exist "!HDC!" goto INSIDE_ZIP' in bat
    # SHA256 不一致时重试 1 次后中止
    assert "if !DL_TRIES! GEQ 2 goto DL_HASH_BAD" in bat


def test_zip_bundle_contains_both_scripts_and_ui_text(monkeypatch, tmp_path):
    monkeypatch.setenv("SFA_HDC_TOOLS_DIR", str(tmp_path / "no-hdc"))
    archive = zipfile.ZipFile(io.BytesIO(udid_helper.build_zip()))
    names = set(archive.namelist())
    assert names == {udid_helper.BAT_NAME, udid_helper.INSTALL_BAT_NAME,
                     udid_helper.UI_TEXT_NAME, udid_helper.README_NAME}
    assert archive.read(udid_helper.INSTALL_BAT_NAME) == udid_helper.install_bat_bytes()
    assert archive.read(udid_helper.UI_TEXT_NAME) == udid_helper.ui_text_bytes()
    readme = archive.read(udid_helper.README_NAME).decode("utf-8-sig")
    assert "一键安装星空助手.bat" in readme and "接入码" in readme and "<UDID>.txt" in readme
    assert "卓易通" not in readme


def test_logged_in_zip_download_embeds_ten_minute_helper_config(env, client, helpers, monkeypatch,
                                                               tmp_path):
    monkeypatch.setenv("SFA_HDC_TOOLS_DIR", str(tmp_path / "no-hdc"))
    monkeypatch.setenv("SFA_PUBLIC_URL", "https://sky.mozuiapp.com")
    from sfa_web import config

    config.configure()
    # 未登录：公开只读，不含接入码
    anon = client.get("/api/v1/tools/install-helper.zip")
    assert anon.status_code == 200 and anon.headers["cache-control"] == "no-store"
    anon_files = set(zipfile.ZipFile(io.BytesIO(anon.content)).namelist())
    assert "helper-config.txt" not in anon_files
    # 登录态下载：内置 10 分钟接入码
    _register(client, helpers, "g18d-zip@example.com")
    helpers.login_as(client, "g18d-zip@example.com")
    resp = client.get("/api/v1/tools/install-helper.zip")
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    assert "helper-config.txt" in archive.namelist()
    conf = archive.read("helper-config.txt").decode("utf-8")
    fields = dict(line.split("=", 1) for line in conf.splitlines() if "=" in line)
    assert fields["API_BASE"] == "https://sky.mozuiapp.com"
    assert fields["HELPER_EXPIRES_IN"] == "600"
    code = fields["HELPER_CODE"]
    assert CODE_RE.match(code), code
    assert "10 分钟" in conf
    # 打包进去的接入码立即可用（绑定到该登录用户）
    client.cookies.clear()
    monkeypatch.setattr(agc_signing, "submit", _fake_submit({"status": "queued_manual",
                                                             "message": "人工处理"}))
    submit = client.post("/api/v1/install-helper/submit-udid", json={"code": code, "udid": UDID})
    assert submit.status_code == 200, submit.text
    row = db.q1("SELECT user_id FROM install_helper_tokens WHERE token_hash = ?",
                (install_helper.code_hash(code),))
    assert int(row["user_id"]) == helpers.user_id("g18d-zip@example.com")
    # 老入口保持兼容，同样带 no-store
    helpers.login_as(client, "g18d-zip@example.com")
    legacy = client.get("/api/v1/tools/udid-helper.zip")
    assert legacy.status_code == 200 and legacy.headers["cache-control"] == "no-store"
    assert set(zipfile.ZipFile(io.BytesIO(legacy.content)).namelist()) == {
        udid_helper.BAT_NAME, udid_helper.INSTALL_BAT_NAME,
        udid_helper.UI_TEXT_NAME, udid_helper.README_NAME, "helper-config.txt"}


# ================================================================ 4) 连接向导前端
def test_onboarding_page_exposes_oneclick_card_and_collapsed_manual(client, helpers):
    _register(client, helpers, "g18d-ui@example.com")
    body = client.get("/app/onboarding").text
    for token in ('id="autoInstallCard"', 'id="btnInstallExe"',
                  'href="/api/v1/tools/install-helper.exe"',
                  "下载一键安装程序（Windows 64位 .exe）",
                  'id="btnInstallZip"', 'href="/api/v1/tools/install-helper.zip"',
                  "杀软拦截或需要备用版？下载批处理工具包（.zip）",
                  'id="btnGenCode"', "单独生成 / 复制接入码",
                  'id="helperCodeRow"', 'id="helperCodeValue"',
                  'id="helperCodeCountdown"', 'id="btnCopyCode"',
                  "一键自动签发并安装",
                  'id="manualUdidFold"', "手动提交 UDID（高级 / 备用）"):
        assert token in body, f"向导页缺少 {token}"
    # 手动区默认收起（details 不带 open），保留原手动功能
    assert '<details class="manual-fold" id="manualUdidFold">' in body
    fold = body[body.index('id="manualUdidFold"'):]
    fold = fold[:fold.index("</details>")]
    for legacy in ('id="udidInput"', 'id="btnUdidSubmit"', 'id="btnUdidZip"',
                   'id="btnHapDownload"', 'id="btnBatDownload"'):
        assert legacy in fold, f"折叠区缺少原手动能力 {legacy}"
    js = (ROOT / "sfa_web" / "static" / "onboarding.js").read_text(encoding="utf-8")
    for token in ("/api/v1/install-helper/token", "helperCodeCountdown",
                  "helperCodeRow", "btnGenCode", "navigator.clipboard"):
        assert token in js, f"onboarding.js 缺少 {token}"
    assert "Math.random" not in js
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")
    for token in (".auto-card", ".helper-code-row", ".manual-fold",
                  ".manual-fold > summary:focus-visible"):
        assert token in css, f"app.css 缺少 {token}"
    assert "outline: 1px solid var(--focus-ring)" in css
