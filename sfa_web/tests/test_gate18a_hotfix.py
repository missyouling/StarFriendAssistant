"""Gate 18A-Hotfix：AGC 自动签发 HTTP 404 根治 + UDID 工具包脚本重构 + 弃用「卓易通」引导。

覆盖：
  1. AgcError 文案保留 HTTP 状态码 / 方法 / 接口路径 / 截断响应体（空响应体给可读归因）；
  2. AGC Provisioning 四步改为真实接口：/publish/v2/device、/publish/v2/device/list、
     PUT /publish/v3/provision、预签名 provisionDownloadUrl 下载（不带 Authorization）；
  3. 设备登记幂等、Profile 设备列表保留旧设备并去重、404 失败仍降级 queued_manual；
  4. AGC 配置自检（启动日志 + 管理后台错误提示）；
  5. 获取手机UDID.bat 无 BOM / 纯 ASCII / 文案键一致 / 菜单与压缩包拦截 / 生成 <UDID>.txt；
  6. 「卓易通」引导彻底清除（模板、机器人知识库、使用说明、手册）。
"""
from __future__ import annotations

import io
import re
import urllib.error
import zipfile
from pathlib import Path

import pytest
from sfa_web import agc_signing, db, udid_helper

ROOT = Path(__file__).resolve().parents[2]
AGENT = "a" * 64


# ================================================================ 1) AgcError 文案
def test_describe_http_error_keeps_status_path_and_readable_reason():
    msg = agc_signing._describe_http_error(
        "POST", "https://connect-api.cloud.huawei.com/api/publish/v2/device?fromRecCount=1",
        404, "", {"X-Cache": "Error from cloudfront"})
    assert "HTTP 404" in msg
    assert "POST /api/publish/v2/device" in msg
    assert "响应体为空" in msg and "CloudFront" in msg
    assert "fromRecCount" not in msg, "接口摘要不得带 query（预签名参数不能进日志）"
    # 冒号后不再空白
    assert msg.split("HTTP 404")[1].strip().endswith("）")


def test_describe_http_error_truncates_body_and_has_generic_empty_hint():
    long_body = '{"ret":{"code":403,"msg":"' + "x" * 500 + '"}}'
    msg = agc_signing._describe_http_error(
        "PUT", "https://connect-api.cloud.huawei.com/api/publish/v3/provision", 403, long_body)
    assert "HTTP 403" in msg and msg.startswith("AGC 接口 PUT /api/publish/v3/provision")
    assert '{"ret":{"code":403,"msg":"' in msg and len(msg) < 320
    assert "x" * 400 not in msg, "响应体必须截断后再拼进错误文案"
    empty = agc_signing._describe_http_error(
        "GET", "https://connect-api.cloud.huawei.com/api/publish/v2/device/list", 404, "")
    assert "响应体为空" in empty and "接口不存在" in empty


def test_http_json_raises_agc_error_with_real_404(monkeypatch):
    class _Headers:
        def __init__(self, data: dict[str, str]):
            self._data = data

        def get(self, key, default=None):
            for name, value in self._data.items():
                if name.lower() == key.lower():
                    return value
            return default

    url = "https://connect-api.cloud.huawei.com/api/publish/v2/device"
    err = urllib.error.HTTPError(url, 404, "Not Found",
                                 _Headers({"X-Cache": "Error from cloudfront"}),
                                 io.BytesIO(b""))

    def fake_urlopen(req, timeout=None):
        raise err

    monkeypatch.setattr(agc_signing.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(agc_signing.AgcError) as exc:
        agc_signing._http_json("POST", url, {"deviceList": []})
    msg = str(exc.value)
    assert "HTTP 404" in msg and "POST /api/publish/v2/device" in msg
    assert "响应体为空" in msg


# ================================================================ 2) 真实 AGC 四步
def _set_agc_env(monkeypatch):
    monkeypatch.setenv("AGC_CLIENT_ID", "cid")
    monkeypatch.setenv("AGC_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("AGC_APP_ID", "6917624595330782945")
    monkeypatch.setenv("AGC_PROFILE_ID", "2106595267838013248")
    monkeypatch.setenv("AGC_RESIGN_CMD", "true")
    from sfa_web import config

    config.configure()


class _FakeAgc:
    """模拟 AGC 侧状态与传输层，校验每一步的 URL / 方法 / 请求体 / 请求头。"""

    def __init__(self, *, devices=None, profile_devices=None, download_url="https://obs.example/p.p7b?X-Amz-Signature=sig"):
        self.devices = list(devices or [])
        self.profile_devices = list(profile_devices or [])
        self.download_url = download_url
        self.calls: list[dict] = []
        self._next_id = 900001

    def install(self, monkeypatch):
        monkeypatch.setattr(agc_signing, "fetch_token", lambda creds: "tok-1")
        monkeypatch.setattr(agc_signing, "_transport_post", self.post)
        monkeypatch.setattr(agc_signing, "_transport_put", self.put)
        monkeypatch.setattr(agc_signing, "_transport_get_json", self.get_json)
        monkeypatch.setattr(agc_signing, "_transport_get_bytes", self.get_bytes)
        monkeypatch.setattr(agc_signing, "resign_release", lambda creds: {
            "ok": True, "returncode": 0, "elapsed": 0.1, "detail": "", "verify": "ok"})
        return self

    # --- 传输层 ---
    def post(self, url, payload, headers=None, timeout=30.0):
        self.calls.append({"method": "POST", "url": url, "payload": payload, "headers": headers or {}})
        assert url.endswith("/api/publish/v2/device"), url
        for item in payload.get("deviceList") or []:
            self._next_id += 1
            self.devices.append({
                "id": str(self._next_id), "deviceName": item.get("deviceName"),
                "udid": item.get("udid"), "deviceType": item.get("deviceType"),
            })
        return {"ret": {"code": 0, "msg": "success"}, "successedCount": 1, "failedCount": 0}

    def put(self, url, payload, headers=None, timeout=30.0):
        self.calls.append({"method": "PUT", "url": url, "payload": payload, "headers": headers or {}})
        assert url.endswith("/api/publish/v3/provision"), url
        self.profile_devices = [{"id": i} for i in payload.get("deviceIdList") or []]
        return {
            "ret": {"code": 0, "msg": "success"},
            "provisionInfo": {
                "id": payload.get("provisionId"), "provisionType": 1,
                "deviceList": self.profile_devices,
                "provisionDownloadUrl": self.download_url,
            },
        }

    def get_json(self, url, headers=None, timeout=30.0):
        self.calls.append({"method": "GET", "url": url, "payload": None, "headers": headers or {}})
        if "/api/publish/v2/device/list" in url:
            return {"ret": {"code": 0, "msg": "success"}, "deviceList": list(self.devices),
                    "totalCount": len(self.devices)}
        if "/api/publish/v3/provision/list" in url:
            return {"ret": {"code": 0, "msg": "success"}, "totalCount": 1, "provisionList": [{
                "id": "2106595267838013248", "provisionName": "sfa-profile", "provisionType": 1,
                "deviceList": list(self.profile_devices),
                "provisionDownloadUrl": self.download_url,
            }]}
        raise AssertionError(f"未预期的 GET {url}")

    def get_bytes(self, url, headers=None, timeout=30.0):
        self.calls.append({"method": "GET", "url": url, "payload": None, "headers": headers or {}})
        return b"P7B-BYTES"


def test_full_sign_flow_calls_real_provisioning_endpoints(env, monkeypatch):
    _set_agc_env(monkeypatch)
    fake = _FakeAgc(profile_devices=[{"id": "2106593779959000896"}]).install(monkeypatch)
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('h1@example.com', 0)"))
    result = agc_signing.submit(user_id, 0, AGENT)
    assert result["status"] == "signed", result
    methods = [(c["method"], c["url"]) for c in fake.calls]
    # 1) 先查设备列表，2) 再 POST /publish/v2/device 登记（deviceType=4 HarmonyOS 手机）
    assert methods[0][0] == "GET" and "/api/publish/v2/device/list" in methods[0][1]
    post = next(c for c in fake.calls if c["method"] == "POST")
    device_item = post["payload"]["deviceList"][0]
    assert device_item["udid"] == AGENT and device_item["deviceType"] == 4
    assert post["headers"]["client_id"] == "cid"
    assert post["headers"]["Authorization"] == "Bearer tok-1"
    # 3) PUT /publish/v3/provision：provisionId + 旧设备保留 + 新设备追加
    put = next(c for c in fake.calls if c["method"] == "PUT")
    assert put["payload"]["provisionId"] == "2106595267838013248"
    ids = put["payload"]["deviceIdList"]
    assert ids[0] == "2106593779959000896" and len(ids) == 2
    assert ids[1] == fake.devices[0]["id"]
    # 4) 用预签名地址下载，且不带 Authorization（否则对象存储签名校验失败）
    download = fake.calls[-1]
    assert download["url"] == fake.download_url
    assert "Authorization" not in download["headers"]
    row = db.q1("SELECT status FROM sign_requests WHERE udid = ?", (AGENT,))
    assert row["status"] == "signed"


def test_register_device_reuses_existing_udid_without_adding_again(env, monkeypatch):
    _set_agc_env(monkeypatch)
    fake = _FakeAgc(devices=[{"id": "d-1", "udid": AGENT, "deviceName": "Mate80", "deviceType": 4}],
                    profile_devices=[{"id": "d-1"}]).install(monkeypatch)
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('h2@example.com', 0)"))
    result = agc_signing.submit(user_id, 0, AGENT)
    assert result["status"] == "signed"
    assert not [c for c in fake.calls if c["method"] == "POST"], "已存在的设备不得重复登记"
    put = next(c for c in fake.calls if c["method"] == "PUT")
    assert put["payload"]["deviceIdList"] == ["d-1"], "已在 Profile 中的设备不得重复追加"


def test_agc_404_degrades_to_manual_queue_with_non_empty_reason(env, monkeypatch):
    _set_agc_env(monkeypatch)

    def boom(url, payload, headers=None, timeout=30.0):
        raise agc_signing.AgcError(
            "AGC 接口 POST /api/publish/v2/device 返回 HTTP 404：响应体为空（CloudFront 边缘节点直出）")

    monkeypatch.setattr(agc_signing, "fetch_token", lambda creds: "tok-1")
    monkeypatch.setattr(agc_signing, "_transport_get_json", lambda *a, **k: {
        "ret": {"code": 0}, "deviceList": []})
    monkeypatch.setattr(agc_signing, "_transport_post", boom)
    user_id = int(db.ex("INSERT INTO users(email, created_at) VALUES ('h3@example.com', 0)"))
    result = agc_signing.submit(user_id, 0, "b" * 64)
    assert result["status"] == "queued_manual"
    assert "自动签发失败" in result["message"]
    tail = result["message"].split("HTTP 404")[1]
    assert tail.strip() not in ("", ":"), "404 后不得再出现空白原因"
    assert "/api/publish/v2/device" in result["message"]


def test_download_profile_requires_download_url(env, monkeypatch):
    _set_agc_env(monkeypatch)
    fake = _FakeAgc(download_url="", profile_devices=[]).install(monkeypatch)
    creds = {"client_id": "cid", "client_secret": "csecret", "app_id": "app",
             "profile_id": "2106595267838013248"}
    with pytest.raises(agc_signing.AgcError) as exc:
        agc_signing.download_profile(creds, "tok-1")
    assert "provisionDownloadUrl" in str(exc.value)
    assert fake.calls, "必须先查询 Profile 详情再判定"


# ================================================================ 3) 配置自检
def test_config_warnings_flag_malformed_values_and_stay_quiet_when_unset(env):
    empty = agc_signing.config_warnings(require_any=True)
    assert empty == [], "完全未配置 AGC 时启动不应刷告警"
    creds = {"client_id": "cid", "client_secret": "csecret", "app_id": "app-1",
             "profile_id": "prof-1", "resign_cmd": "/no/such/resign.sh",
             "api_base": "https://connect-api.cloud.huawei.com/api/publish",
             "token_url": "https://example.com/token"}
    warnings = agc_signing.config_warnings(creds)
    joined = "；".join(warnings)
    assert "AGC_API_BASE 只需填 API 根地址" in joined
    assert "AGC_PROFILE_ID 应为 AGC 分配的数字 ID" in joined
    assert "AGC_TOKEN_URL" in joined
    assert "AGC_RESIGN_CMD 指向的文件不存在" in joined
    assert "csecret" not in joined, "自检提示不得回显密钥"


def test_discover_profiles_error_carries_config_hints(env, monkeypatch):
    from sfa_web import system_settings

    system_settings.update({"agc_client_id": "cid", "agc_client_secret": "csecret",
                            "agc_app_id": "app-1", "agc_profile_id": "prof-1",
                            "agc_resign_cmd": "true",
                            "agc_api_base": "https://connect-api.cloud.huawei.com/api/publish"})
    monkeypatch.setattr(agc_signing, "fetch_token", lambda creds: "tok-1")

    def boom(url, headers=None, timeout=30.0):
        raise agc_signing.AgcError("AGC 接口 GET /api/publish/v3/provision/list 返回 HTTP 404：响应体为空")

    monkeypatch.setattr(agc_signing, "_transport_get_json", boom)
    with pytest.raises(agc_signing.AgcError) as exc:
        agc_signing.discover_profiles({})
    msg = str(exc.value)
    assert "HTTP 404" in msg and "配置自检" in msg


# ================================================================ 4) UDID 工具包脚本
def _dump_bat() -> bytes:
    archive = zipfile.ZipFile(io.BytesIO(udid_helper.build_zip()))
    return archive.read(udid_helper.BAT_NAME)


def test_udid_bat_has_no_bom_and_required_header():
    raw = _dump_bat()
    assert raw[:3] != b"\xef\xbb\xbf", "批处理不得带 UTF-8 BOM"
    assert all(byte < 128 for byte in raw), "批处理必须纯 ASCII（cmd 在 65001 下解析中文行会错位）"
    lines = raw.decode("utf-8").split("\r\n")
    assert lines[0] == "@echo off"
    assert lines[1] == "chcp 65001 >nul"
    assert lines[2] == "setlocal enabledelayedexpansion"
    assert "echo on" not in raw.decode("utf-8")


def test_udid_bat_menu_guard_and_file_output_markers():
    bat = udid_helper.BAT_CONTENT
    # 双选项菜单 + 开启步骤
    for key in ("OPT1", "OPT2", "USB_HEAD", "USB_1", "USB_2", "USB_3",
                "WIFI_HEAD", "WIFI_1", "WIFI_2", "WIFI_3"):
        assert f"!S_{key}!" in bat, f"菜单缺少 {key}"
    # 压缩包内直接运行拦截（%TEMP% + 缺内置 hdc）
    assert 'if /i not "!HERE!"=="!HERE:%TEMP%=!" set "IS_TEMP=1"' in bat
    assert 'if "!IS_TEMP!"=="1" if not exist "!HDC!" goto INSIDE_ZIP' in bat
    assert ":INSIDE_ZIP" in bat and "sfa-udid-helper.zip" in udid_helper.UI_TEXT_CONTENT
    # 两路连接 + 重试返回菜单
    assert 'if "!PICK!"=="1" goto USB_MODE' in bat
    assert 'if "!PICK!"=="2" goto WIFI_MODE' in bat
    assert bat.count("goto MENU") >= 5, "每类失败都要能按任意键返回菜单重试"
    # 剪贴板（无尾随换行）+ 根目录生成 <UDID>.txt（无尾随换行）
    assert '<nul set /p="!UDID!"| clip' in bat
    assert '> "!HERE!!UDID!.txt" <nul set /p="!UDID!"' in bat
    assert "!S_SAVED!!UDID!.txt" in bat
    # 64 位校验与 hdc 调用
    for token in ("bm get --udid", "list targets", "tconn", "hdc\\hdc.exe",
                  '!UDID:~63!', '!CAND:~63!', '!CAND:~64!'):
        assert token in bat, f"批处理缺少 {token}"


def test_bat_ui_text_keys_cover_every_placeholder():
    keys = {}
    for line in udid_helper.UI_TEXT_CONTENT.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition("=")
        assert sep == "=", f"文案行缺少等号：{line}"
        assert key.isupper() and value, f"文案行不合法：{line}"
        keys[key] = value
    # Gate 18D：ui-text.txt 同时服务「获取手机UDID.bat」与「一键安装星空助手.bat」，取并集校验
    used = set(re.findall(r"!S_([A-Z0-9_]+)!",
                          udid_helper.BAT_CONTENT + udid_helper.INSTALL_BAT_CONTENT))
    assert used, "批处理未引用任何界面文案变量"
    assert used - set(keys) == set(), f"批处理引用了不存在的文案键：{used - set(keys)}"
    assert set(keys) - used == set(), f"文案键未被批处理使用：{set(keys) - used}"
    assert "卓易通" not in udid_helper.UI_TEXT_CONTENT


def test_zip_bundles_ui_text_and_readme_without_third_party_guidance():
    archive = zipfile.ZipFile(io.BytesIO(udid_helper.build_zip()))
    names = set(archive.namelist())
    assert {udid_helper.BAT_NAME, udid_helper.UI_TEXT_NAME,
            udid_helper.INSTALL_BAT_NAME, udid_helper.README_NAME} <= names
    readme = archive.read(udid_helper.README_NAME).decode("utf-8-sig")
    assert "卓易通" not in readme
    assert "全部解压缩" in readme and "<UDID>.txt" in readme and "ui-text.txt" in readme
    assert "IP:端口" in readme and "hdc shell bm get --udid" in readme
    for name in names:
        content = archive.read(name).decode("utf-8-sig", "replace")
        assert "卓易通" not in content, f"{name} 仍含卓易通文案"


def test_udid_helper_download_returns_latest_script(client, monkeypatch, tmp_path):
    monkeypatch.setenv("SFA_HDC_TOOLS_DIR", str(tmp_path / "no-hdc"))
    resp = client.get("/api/v1/tools/udid-helper.zip")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    assert archive.read(udid_helper.BAT_NAME) == udid_helper.udid_bat_bytes()
    assert archive.read(udid_helper.UI_TEXT_NAME) == udid_helper.ui_text_bytes()


# ================================================================ 5) 弃用卓易通引导
def test_onboarding_page_drops_third_party_guidance(client, helpers):
    helpers.register(client, "h5@example.com")
    body = client.get("/app/onboarding").text
    assert "卓易通" not in body
    assert "获取手机UDID.bat" in body
    assert "按提示选择 USB 或无线调试" in body
    assert 'href="/api/v1/tools/udid-helper.zip"' in body


def test_templates_and_kb_no_longer_mention_third_party_tool():
    hits = []
    for path in (ROOT / "sfa_web").rglob("*"):
        if not path.is_file() or path.suffix not in {".html", ".py", ".js", ".css"}:
            continue
        if "tests" in path.parts or path.name == "test_gate18a_hotfix.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "卓易通" in text:
            hits.append(path.name)
    assert hits == [], f"仍残留卓易通文案：{hits}"
    manuals = [path.name for path in (ROOT / "docs" / "manual").glob("*.md")
               if "卓易通" in path.read_text(encoding="utf-8")]
    assert manuals == [], f"手册仍残留卓易通文案：{manuals}"
