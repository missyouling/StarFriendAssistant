"""识别与定位管理 API（v0.2.53 对齐）测试。

覆盖：
  · 11 项图标模板清单（含阈值与参考区域）
  · 模板版本按「设备指纹 + 截图尺寸」隔离（无设备时返回 0 版本，不报错）
  · 新设备体检在未绑定设备时给出明确错误
  · 页面重新识别列出 6 张基准图
"""
from __future__ import annotations

from sfa_web import db


def _login(client, helpers, email="recog@example.com"):
    response, _ = helpers.register(client, email)
    assert response.status_code in (302, 303), response.text
    # Gate 18A：识别/样本/校准 API 仅管理员可用
    db.ex("UPDATE users SET role = 'admin' WHERE email = ?", (email,))


def test_icons_list_has_11_templates(client, helpers):
    """上游 v0.2.53 定义了 11 项共享模板，清单必须完整。"""
    _login(client, helpers)
    body = client.get("/api/v1/recognition/icons").json()
    assert body["ok"] is True
    items = body["items"]
    assert len(items) == 11, f"应为 11 项，实际 {len(items)}"
    names = {item["name"] for item in items}
    for expected in ("go_space", "return_garden", "backpack", "basket",
                     "harvest_label", "countdown_clock", "panel", "close",
                     "return_home", "friends_button", "list_title"):
        assert expected in names, f"缺少模板 {expected}"


def test_icons_list_exposes_thresholds(client, helpers):
    """每项模板必须带阈值与参考区域（Web 端 UI 要展示）。"""
    _login(client, helpers)
    items = client.get("/api/v1/recognition/icons").json()["items"]
    for item in items:
        assert 0 < item["threshold"] <= 1, f"{item['name']} 阈值异常"
        assert isinstance(item["region"], list)
        assert item["versions"] == 0, "未连接设备时不应有版本"


def test_icons_list_without_device_reports_not_connected(client, helpers):
    """没有绑定设备时仍返回清单，只是标记 device_connected=False。"""
    _login(client, helpers)
    body = client.get("/api/v1/recognition/icons").json()
    assert body["ok"] is True
    assert body["device_connected"] is False


def test_preflight_reports_device_unavailable(client, helpers):
    """测试环境没有 hdc：体检必须给出结构化失败（502），不能用 500 掩盖。"""
    _login(client, helpers)
    response = client.post("/api/v1/recognition/preflight")
    assert response.status_code in (404, 502), response.text[:200]
    body = response.json()
    assert body["ok"] is False
    assert body.get("msg")


def test_pages_list_includes_redetect_baselines(client, helpers):
    """Gate 9A：仅列出当前有效页面基准（已剔除废弃的 douyin-comments）。"""
    _login(client, helpers)
    body = client.get("/api/v1/recognition/pages").json()
    assert body["ok"] is True
    keys = {item["key"] for item in body["items"]}
    assert "own-garden" in keys
    assert "star-search" in keys
    assert "douyin-comments" not in keys
    assert len(keys) == 5
