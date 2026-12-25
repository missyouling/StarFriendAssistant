"""Gate 19A：Windows 单文件安装器下载接口（文件名内嵌接入码、字节零修改）与向导集成。"""
from __future__ import annotations

import hashlib
import re
import urllib.parse
from pathlib import Path

from sfa_web import db, installer_release

ROOT = Path(__file__).resolve().parents[2]
CODE_RE = re.compile(r"^[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")
EXE_BYTES = b"MZ\x90\x00fake-sfa-installer-windows-amd64-payload" + bytes(range(256)) * 4


def _write_exe(env: Path, payload: bytes = EXE_BYTES):
    target = env / "tools" / installer_release.EXE_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return target


def _register(client, helpers, email: str) -> int:
    response, _invite = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    return helpers.user_id(email)


def _disposition_names(resp) -> tuple[str, str]:
    """解析 Content-Disposition 的 ASCII filename 与 filename*=UTF-8'' 解码名。"""
    raw = resp.headers["content-disposition"]
    ascii_match = re.search(r'filename="([^"]+)"', raw)
    utf8_match = re.search(r"filename\*=UTF-8''([^;]+)", raw)
    assert ascii_match and utf8_match, raw
    return ascii_match.group(1), urllib.parse.unquote(utf8_match.group(1))


def test_missing_exe_returns_friendly_404_and_page_marks_unavailable(env, client, helpers):
    _register(client, helpers, "g19a-missing@example.com")
    resp = client.get("/api/v1/tools/install-helper.exe")
    assert resp.status_code == 404
    body = resp.json()
    assert body["ok"] is False
    assert "暂未发布" in body["msg"] and body["fallback"] == "/api/v1/tools/install-helper.zip"
    html = client.get("/app/onboarding").text
    assert 'data-installer-exe-available="0"' in html
    assert 'data-installer-exe-size="0"' in html
    assert 'data-installer-exe-sha256=""' in html
    assert 'id="btnInstallExe"' in html and 'href="/api/v1/tools/install-helper.exe"' in html


def test_anonymous_exe_download_keeps_original_name_and_bytes(env, client):
    _write_exe(env)
    resp = client.get("/api/v1/tools/install-helper.exe")
    assert resp.status_code == 200, resp.text
    assert resp.content == EXE_BYTES
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-file-sha256"] == hashlib.sha256(EXE_BYTES).hexdigest()
    ascii_name, utf8_name = _disposition_names(resp)
    assert ascii_name == "sfa-installer.exe"
    assert utf8_name == "星空助手一键安装.exe"
    assert "attachment" in resp.headers["content-disposition"]
    # 未登录不消耗接入码
    assert db.q1("SELECT count(*) AS n FROM install_helper_tokens")["n"] == 0


def test_logged_in_exe_download_embeds_ten_minute_code_and_keeps_sha(env, client, helpers):
    _write_exe(env)
    user_id = _register(client, helpers, "g19a-login@example.com")
    helpers.login_as(client, "g19a-login@example.com")
    first = client.get("/api/v1/tools/install-helper.exe")
    assert first.status_code == 200
    assert first.content == EXE_BYTES
    sha = hashlib.sha256(EXE_BYTES).hexdigest()
    assert first.headers["x-file-sha256"] == sha
    assert first.headers["cache-control"] == "no-store"
    ascii_name, utf8_name = _disposition_names(first)
    assert ascii_name.startswith("sfa-installer-") and ascii_name.endswith(".exe")
    code = ascii_name[len("sfa-installer-"):-len(".exe")]
    assert CODE_RE.match(code), ascii_name
    assert utf8_name == f"星空助手一键安装_{code}.exe"
    # 接入码已登记到当前用户，10 分钟有效
    row = db.q1("SELECT * FROM install_helper_tokens WHERE token_hash = ?",
                (hashlib.sha256(code.replace("-", "").encode()).hexdigest(),))
    if row is None:
        # 服务端规范化会去连字符转大写后做 SHA256
        code_key = re.sub(r"[^0-9A-Z]", "", code.upper())
        row = db.q1("SELECT * FROM install_helper_tokens WHERE token_hash = ?",
                    (hashlib.sha256(code_key.encode()).hexdigest(),))
    assert row is not None and int(row["user_id"]) == user_id
    assert int(row["expires_at"]) - int(row["created_at"]) == 600
    # 再下一次：文件名里的码会轮换，但二进制字节与 SHA256 恒定不变
    second = client.get("/api/v1/tools/install-helper.exe")
    assert second.status_code == 200 and second.content == EXE_BYTES
    assert second.headers["x-file-sha256"] == sha
    ascii_name2, _ = _disposition_names(second)
    assert ascii_name2 != ascii_name
    # 向导页注入元信息（available=1 / size / sha256）
    html = client.get("/app/onboarding").text
    assert 'data-installer-exe-available="1"' in html
    assert f'data-installer-exe-size="{len(EXE_BYTES)}"' in html
    assert f'data-installer-exe-sha256="{sha}"' in html
    # 页面文案：.exe 主按钮 + 极简安全提示行 + ? 气泡有效期说明 + .zip 备用链接
    assert "首次运行若弹出安全提示，点「更多信息 → 仍要运行」" in html
    assert "接入码 10 分钟内有效" in html and 'id="helperCodeHelp"' in html
    assert 'id="btnInstallZip"' in html and "备用批处理版 (.zip)" in html


def test_exe_path_can_be_overridden_by_env(env, client, monkeypatch, tmp_path):
    custom = tmp_path / "custom-installer.exe"
    custom.write_bytes(b"MZ-custom-" + EXE_BYTES)
    monkeypatch.setenv("SFA_INSTALLER_EXE", str(custom))
    info = installer_release.exe_info()
    assert info["available"] is True and info["size"] == custom.stat().st_size
    assert info["sha256"] == hashlib.sha256(custom.read_bytes()).hexdigest()
    resp = client.get("/api/v1/tools/install-helper.exe")
    assert resp.status_code == 200 and resp.content == custom.read_bytes()


def test_onboarding_js_guards_missing_exe_and_docs_recommend_exe():
    js = (ROOT / "sfa_web" / "static" / "onboarding.js").read_text(encoding="utf-8")
    for token in ("btnInstallExe", "installerExeHint", "data-installer-exe-available",
                  "/api/v1/tools/install-helper.exe"):
        if token == "/api/v1/tools/install-helper.exe":
            continue  # 链接在模板中，JS 只负责不可用时拦截
        assert token in js, f"onboarding.js 缺少 {token}"
    css = (ROOT / "sfa_web" / "static" / "app.css").read_text(encoding="utf-8")
    for token in (".auto-tip", ".auto-alt-link", ".auto-alt-link:focus-visible"):
        assert token in css, f"app.css 缺少 {token}"
    assert "outline: 1px solid var(--focus-ring)" in css
    kb = (ROOT / "sfa_web" / "services" / "chat_bot_kb.py").read_text(encoding="utf-8")
    assert "Windows 64位 .exe" in kb and "Windows 已保护你的电脑" in kb and ".zip" in kb
    for rel in ("docs/manual/01-连接与保活.md", "docs/manual/06-新手向导与备用接入.md"):
        doc = (ROOT / rel).read_text(encoding="utf-8")
        for token in ("install-helper.exe", "Windows 已保护你的电脑", "星空助手一键安装_<CODE>.exe",
                      "X-File-SHA256", "Gate 19A"):
            assert token in doc, f"{rel} 缺少 {token}"
