"""Gate 4A：Web 端双主题、导航收敛、连接页扫码、识别管理页与日志页渲染断言。"""
from __future__ import annotations

import re

import pytest

from sfa_web import ui


def _login(client, helpers, email="ui4a@example.com"):
    response, _ = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text


# ---------------------------------------------------------------- 导航与弃用项
def test_navigation_has_retained_entries_only(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    for label in ("连接与隧道", "自动种植", "识别与定位管理", "运行日志"):
        assert label in body, f"导航缺少 {label}"
    for href in ("/app/connect", "/app/farm", "/app/recognition", "/app/logs"):
        assert f'href="{href}"' in body, f"导航缺少入口 {href}"
    # 红框弃用项不得再出现在导航
    for gone in ("设备与设置", "通知与推送", "花园订单与提醒", "返回旧版", "支持作者"):
        assert gone not in body, f"导航仍含弃用入口 {gone}"
    assert "/app/config" not in body


def test_p2_placeholders_are_disabled(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    assert "好友采集" in body and "好友添加" in body
    assert 'class="muted"' in body


# ---------------------------------------------------------------- 双主题与防闪烁
def test_base_has_dual_theme_and_anti_flash(client, helpers):
    _login(client, helpers)
    body = client.get("/app/connect").text
    assert 'data-theme="orbital"' in body
    assert 'data-theme-set="orbital"' in body
    assert 'data-theme-set="daylight"' in body
    # 首屏防闪烁脚本（外部文件，CSP 不允许内联）必须在样式表之前
    script_pos = body.index("theme-boot.js")
    css_pos = body.index("/static/theme.css")
    assert script_pos < css_pos, "主题恢复脚本必须位于样式表之前"


def test_asset_version_query_on_all_static_assets(client, helpers):
    _login(client, helpers)
    for path in ("/app/connect", "/app/farm", "/app/recognition", "/app/logs", "/app/download"):
        body = client.get(path).text
        refs = re.findall(r'(?:href|src)="(/static/[^"]+)"', body)
        assert refs, f"{path} 未引用任何静态资源"
        for ref in refs:
            assert "?v=" in ref, f"{path} 静态资源缺少版本号：{ref}"


def test_asset_version_is_content_hash(monkeypatch):
    monkeypatch.setattr(ui, "_ASSET_CACHE", {})
    version = ui._asset_version()
    assert version and version != "0"


# ---------------------------------------------------------------- 连接页
def test_connect_page_qr_plate_white_background(client, helpers):
    _login(client, helpers)
    body = client.get("/app/connect").text
    assert 'class="qr-plate"' in body
    assert "<svg" in body
    # 二维码必须被白色底板包住（svg 前可能带 xml 声明/换行）
    match = re.search(r'<div class="qr-plate">[\s\S]{0,200}?<svg', body)
    assert match, "二维码 svg 未放在 .qr-plate 白底容器内"
    css = client.get("/static/app.css").text
    plate = css[css.index(".qr-plate {"):]
    plate = plate[:plate.index("}")]
    assert "#FFFFFF" in plate.upper(), ".qr-plate 必须是白色底"
    assert "padding" in plate, ".qr-plate 必须留 quiet zone"


def test_connect_page_uses_harmony_client_copy(client, helpers):
    _login(client, helpers)
    body = client.get("/app/connect").text
    assert "鸿蒙星友助手" in body
    assert "安卓" not in body
    assert "启动页" not in body
    # 不得泄露票据或密钥
    for secret in ("sfa://bind/", "auth.token", "serverAddr", "remote_port"):
        assert secret not in body


def test_download_page_has_no_android_copy(client, helpers):
    _login(client, helpers)
    body = client.get("/app/download").text
    assert "鸿蒙星友助手" in body
    assert "安卓" not in body
    assert body.count('class="qr-plate"') == 2


# ---------------------------------------------------------------- 种植页
def test_farm_page_carries_all_retained_controls(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    for control in ('id="f-crop"', 'id="f-minutes"', 'id="f-interval"', 'id="f-scroll"',
                    'id="f-custom"', 'id="btn-capture"', 'id="f-order-scroll"',
                    'id="f-order-interval"', 'id="o-order-auto"', 'id="btn-count-orders"',
                    'id="o-device-batch"', 'id="o-auto-open"', 'id="o-auto-recover"',
                    'id="o-close-star"', 'id="o-slow-mode"', 'id="btn-redetect"',
                    'id="btn-resume"', 'id="btn-toggle"', 'id="live"'):
        assert control in body, f"种植页缺少控件 {control}"


def test_farm_page_has_no_deprecated_switches(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    for gone in ('id="o-grid-beta"', 'id="o-model-diag"', "本地模型", "视觉补识别",
                 "model-state", "model-note"):
        assert gone not in body, f"种植页仍含弃用项 {gone}"
    assert "设备与设置" not in body


# ---------------------------------------------------------------- 识别与定位管理页
def test_recognition_page_renders_sections(client, helpers):
    _login(client, helpers)
    response = client.get("/app/recognition")
    assert response.status_code == 200
    body = response.text
    for marker in ('id="icons-table"', 'id="btn-refresh-icons"', 'id="btn-preflight"',
                   'id="pages-list"', 'id="btn-redetect-pages"', 'id="btn-corners"',
                   'id="btn-seed-capture"', 'id="btn-samples"',
                   "/static/recognition.js?v="):
        assert marker in body, f"识别管理页缺少 {marker}"


def test_logs_page_renders_stream_and_diagnostics(client, helpers):
    _login(client, helpers)
    response = client.get("/app/logs")
    assert response.status_code == 200
    body = response.text
    for marker in ('id="logs"', 'id="log-status"', 'id="log-phase"',
                   'id="diag-thumbs"', "/static/logs.js?v="):
        assert marker in body, f"日志页缺少 {marker}"


# ---------------------------------------------------------------- 诊断图接口
def test_diagnostics_list_and_file_access(env, client, helpers):
    from sfa_web import db

    helpers.register(client, "diag@example.com")
    row = db.q1("SELECT id FROM users WHERE email = ?", ("diag@example.com",))
    folder = env / "users" / str(row["id"]) / "farm_diagnostics"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "20261217_120000_000000_fail_abc123.jpg").write_bytes(b"\xff\xd8\xff\xe0jpg")

    listing = client.get("/api/v1/diagnostics").json()
    assert listing["ok"] is True
    names = [item["name"] for item in listing["items"]]
    assert "20261217_120000_000000_fail_abc123.jpg" in names

    file_resp = client.get("/api/v1/diagnostics/20261217_120000_000000_fail_abc123.jpg")
    assert file_resp.status_code == 200
    assert file_resp.headers["content-type"].startswith("image/jpeg")


@pytest.mark.parametrize("bad", ["../sfa.db", "..%2Fsfa.db", "notes.txt", "a/b.jpg"])
def test_diagnostics_rejects_traversal(client, helpers, bad):
    _login(client, helpers)
    resp = client.get(f"/api/v1/diagnostics/{bad}")
    assert resp.status_code in (400, 404), resp.status_code


def test_diagnostics_requires_auth(client):
    assert client.get("/api/v1/diagnostics").status_code == 401


# ---------------------------------------------------------------- 页面可达性与鉴权
@pytest.mark.parametrize("path", ["/app/recognition", "/app/logs", "/app/connect", "/app/farm"])
def test_new_pages_require_session(client, path):
    assert client.get(path, follow_redirects=False).status_code == 303
