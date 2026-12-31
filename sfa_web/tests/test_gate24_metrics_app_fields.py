"""Gate 24：/api/v1/metrics 为 App 种植 Tab 轻量概览追加只读兼容字段。"""
from __future__ import annotations

from sfa_web import db, notifier
from sfa_web.services import digital_twin, planting_policy


def _bind_token(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


def test_gate24_metrics_app_overview_fields_present_and_read_only(client, helpers, monkeypatch):
    token = _bind_token(client, helpers, "g24-metrics@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    uid = int(db.q1("SELECT id FROM users WHERE email = 'g24-metrics@example.com'")["id"])
    # 今日收获/植种（notifier 轮次统计）
    notifier.record_round_stats(uid, harvested=7, planted=3)
    notifier.record_round_stats(uid, harvested=5, planted=2)
    # 策略：默认单作物模式的显示名
    default_strategy = planting_policy.get_policy(uid)["mode_label"]
    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["ok"] is True
    # 只读兼容字段全部存在
    for key in ("farm_strategy", "farm_crop", "today_harvested", "today_planted",
                "order_ready", "order_slots"):
        assert key in body, f"metrics 缺少 Gate 24 字段 {key}"
    assert body["today_harvested"] == 12 and body["today_planted"] == 5
    assert body["farm_strategy"] == default_strategy
    assert isinstance(body["order_slots"], int) and body["order_slots"] >= 0
    assert isinstance(body["order_ready"], int) and 0 <= body["order_ready"] <= body["order_slots"]
    # 订单槽位真实反馈：至少解锁 1 个槽位时把槽位 1 置 ready → order_ready 增加
    expected = digital_twin.unlocked_order_slot_count(digital_twin.unlocked_crop_count())
    assert expected >= 1, "默认已解锁作物应至少支持 1 个订单槽位"
    digital_twin.ensure_order_slots(uid, expected)
    digital_twin.upsert_order_slot(uid, 1, {"status": "ready", "ready_at": 0})
    body2 = client.get("/api/v1/metrics", headers=headers).json()
    assert body2["order_slots"] == expected
    assert body2["order_ready"] >= 1
