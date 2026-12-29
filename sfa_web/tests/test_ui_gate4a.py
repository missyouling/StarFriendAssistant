"""Gate 4A：Web 端双主题、导航收敛、连接页扫码、识别管理页与日志页渲染断言。"""
from __future__ import annotations

import re

import pytest
from sfa_web import ui


def _login(client, helpers, email="ui4a@example.com"):
    response, _ = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text


def _login_bound(client, helpers, email="ui4a-bound@example.com"):
    """注册并完成设备认领：已绑定用户访问 /app/connect 才会落到服务状态页。"""
    _login(client, helpers, email)
    claim = client.post("/api/v1/bind/claim", json={"ticket": helpers.ticket(email)})
    assert claim.status_code == 200, claim.text


# ---------------------------------------------------------------- 导航与弃用项（Gate 8B：严格 6 项）
def test_navigation_has_six_entries_only(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    rail = body[body.index('<aside class="rail"'):body.index("</aside>")]
    hrefs = re.findall(r'href="(/app[^"]*)"', rail)
    # Gate 14D：侧边栏重排（聊天交流移至用户管理下方 / 运行日志正上方）
    # Gate 22A-v2：好友采集融合进自动种植页 #collect，侧边栏不再保留独立入口
    assert hrefs == [
        "/app",
        "/app/onboarding",
        "/app/status",
        "/app/farm",
        "/app/friends",
        "/app/chat",
        "/app/logs",
    ], f"侧边栏菜单顺序不正确：{hrefs}"
    for label in ("连接向导", "服务状态", "自动种植", "聊天交流", "添加好友", "运行日志"):
        assert label in rail, f"导航缺少 {label}"
    # 识别与定位管理不再占一级菜单；弃用项也不得回归
    for gone in ("识别与定位管理", "设备与设置", "通知与推送", "花园订单与提醒", "返回旧版", "支持作者"):
        assert gone not in rail, f"侧边栏仍含 {gone}"
    assert "/app/config" not in rail


def test_p2_placeholder_pages_and_menu_tags(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    assert 'href="/app/friends"' in body and 'href="/app/collect"' not in body
    # Gate 22A：好友采集已上线，侧边栏仅剩「添加好友」保留 P2 占位
    assert body.count('<span class="tag">P2</span>') == 1
    # Gate 22A-v2：好友采集融合进自动种植页，旧 /app/collect 302 重定向
    raw = client.get("/app/collect", follow_redirects=False)
    assert raw.status_code == 302 and raw.headers.get("location") == "/app/farm#collect"
    collect = client.get("/app/collect").text
    friends = client.get("/app/friends").text
    assert "好友采集" in collect and 'id="collectSection"' in collect
    assert "好友采集<span class=\"tag\">P2</span>" not in collect
    assert "添加好友" in friends and "仅 Web 端适用" in friends


# ---------------------------------------------------------------- 双主题与防闪烁
def test_base_has_dual_theme_and_anti_flash(client, helpers):
    _login(client, helpers)
    body = client.get("/app/connect").text
    assert 'data-theme="orbital"' in body
    # 单按钮一键切换（星穹温室 ↔ 鸿蒙晴昼），不再是一排切换胶囊
    assert 'data-theme-toggle' in body
    assert "星穹温室" in body and "鸿蒙晴昼" in body
    assert 'data-theme-set=' not in body
    # 首屏防闪烁脚本（外部文件，CSP 不允许内联）必须在样式表之前
    script_pos = body.index("theme-boot.js")
    css_pos = body.index("/static/theme.css")
    assert script_pos < css_pos, "主题恢复脚本必须位于样式表之前"


def test_asset_version_query_on_all_static_assets(client, helpers):
    _login(client, helpers)
    for path in ("/app/connect", "/app/onboarding", "/app/farm", "/app/recognition",
                 "/app/logs", "/app/download"):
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
    _login(client, helpers, "ui4a-qr@example.com")
    body = client.get("/app/onboarding").text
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
    _login_bound(client, helpers)
    body = client.get("/app/connect").text
    assert "星空助手" in body
    assert "安卓" not in body
    assert "启动页" not in body
    # 不得泄露票据或密钥
    for secret in ("sfa://bind/", "auth.token", "serverAddr", "remote_port"):
        assert secret not in body


def test_download_page_has_no_android_copy(client, helpers):
    _login(client, helpers)
    body = client.get("/app/download").text
    assert "星空助手" in body
    assert "安卓" not in body
    assert body.count('class="qr-plate"') == 2


# ---------------------------------------------------------------- 种植页
def test_farm_page_carries_all_retained_controls(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    for control in ('id="f-crop"', 'id="f-minutes"', 'id="f-interval"', 'id="f-scroll"',
                    'id="f-order-scroll"',
                    'id="f-order-interval"', 'id="o-order-auto"',
                    'id="o-device-batch"', 'id="o-auto-open"', 'id="o-auto-recover"',
                    'id="o-close-star"', 'id="o-slow-mode"', 'id="btn-toggle"', 'id="live"'):
        assert control in body, f"种植页缺少控件 {control}"
    # Gate 8B/18A：底部「最近日志」与「识别与定位管理」入口均已移除
    assert "最近日志" not in body and 'id="logs"' not in body
    assert 'href="/app/recognition"' not in body and 'id="btn-recognition"' not in body
    assert "识别与定位管理" not in body


def test_farm_page_has_no_deprecated_switches(client, helpers):
    _login(client, helpers)
    body = client.get("/app/farm").text
    # Gate 9C：地块视觉补识别（beta）与云端视觉模型辅助定位为重新加入的运行选项
    assert 'id="o-grid-beta"' in body and "地块视觉补识别（beta）" in body
    assert 'id="o-cloud-vlm"' in body and "云端视觉模型辅助定位" in body
    for gone in ('id="o-model-diag"', "本地模型", "model-state", "model-note"):
        assert gone not in body, f"种植页仍含弃用项 {gone}"
    assert "设备与设置" not in body


# ---------------------------------------------------------------- 识别与定位管理页
def test_recognition_page_renders_sections(client, helpers):
    _login(client, helpers)
    # Gate 18A：普通用户访问旧识别页被拦截跳转自动种植；管理能力迁入设置页「样本与识别」Tab
    resp = client.get("/app/recognition", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/app/farm"
    from sfa_web import db as _db

    _db.ex("UPDATE users SET role = 'admin' WHERE email = ?", ("ui4a@example.com",))
    body = client.get("/app/settings").text
    for marker in ('id="panelSamples"', 'id="sampleCards"', 'id="sampleToolboxCard"',
                   'id="btnSampleRedetect"', 'id="btnSampleCorners"',
                   'id="sample-seed-crop"', "/static/samples.js?v="):
        assert marker in body, f"设置页样本 Tab 缺少 {marker}"
    assert 'id="btnSamplePreviews"' not in body
    assert 'id="btn-preflight"' not in body and 'id="preflight-logs"' not in body




def test_logs_page_renders_stream_and_diagnostics(client, helpers):
    _login(client, helpers)
    response = client.get("/app/logs")
    assert response.status_code == 200
    body = response.text
    for marker in ('id="logs"', 'id="log-status"', 'id="log-phase"',
                   'id="btn-log-copy"', "/static/logs.js?v="):
        assert marker in body, f"日志页缺少 {marker}"
    # Gate 9C：诊断截图展示卡片已从日志页移除（后端存储/清理接口保留）
    assert 'id="diag-thumbs"' not in body and "诊断截图" not in body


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
@pytest.mark.parametrize("path", ["/app/recognition", "/app/logs", "/app/connect", "/app/farm",
                                  "/app/status", "/app/onboarding", "/app/collect", "/app/friends"])
def test_new_pages_require_session(client, path):
    assert client.get(path, follow_redirects=False).status_code == 303
