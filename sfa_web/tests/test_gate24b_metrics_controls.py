"""Gate 24B：App 种植 Tab 简化控制区的服务端只读/兼容字段回归。

覆盖：
  1. /api/v1/metrics 新增只读字段：farm_policy_mode / order_auto_submit / collect_* 摘要；
  2. 策略切换（PUT /api/v1/twin/policy）后 metrics 立即反映新策略；
  3. farm 模块局部 PATCH（order_auto_submit）不覆盖 crop/minutes 等其他字段；
  4. /api/v1/farm/schema 作物项携带 unlocked 布尔标记（供 App 单作物选择器过滤已解锁）。
"""
from __future__ import annotations

from sfa_web import db
from sfa_web.services import friend_collect, planting_policy


def _bind_token(client, helpers, email: str) -> str:
    helpers.register(client, email)
    ticket = helpers.ticket(email)
    return client.post("/api/v1/bind/claim", json={"ticket": ticket}).json()["device_token"]


def test_gate24b_metrics_control_fields_defaults_and_updates(client, helpers):
    token = _bind_token(client, helpers, "g24b-ctrl@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    uid = int(db.q1("SELECT id FROM users WHERE email = 'g24b-ctrl@example.com'")["id"])

    body = client.get("/api/v1/metrics", headers=headers).json()
    assert body["ok"] is True
    default_policy = planting_policy.get_policy(uid)
    assert body["farm_policy_mode"] == default_policy["mode"] == "single_crop"
    assert body["farm_strategy"] == default_policy["mode_label"]
    assert body["order_auto_submit"] is True
    assert body["collect_enabled"] is True
    assert body["collect_window"] == "00:30–06:00"
    assert body["collect_schedule_label"]
    assert body["collect_quota_used"] == 0 and body["collect_quota_cap"] == 200

    # 先保存循环作物（用于验证后续局部 PATCH 不覆盖其他字段）
    resp = client.put("/api/v1/config/farm", headers=headers, json={
        "value": {"crop": "紫色听海铃", "minutes": 60}, "source": "app"})
    assert resp.status_code == 200
    saved_crop = resp.json()["config"]["value"]["crop"]
    assert saved_crop == "紫色听海铃"

    # 策略切换 → 极速冲级；订单自动提交关闭；采集关闭并改时段；配额校准 57/200
    resp = client.put("/api/v1/twin/policy", headers=headers, json={"mode": "fast_leveling"})
    assert resp.status_code == 200 and resp.json()["policy"]["mode"] == "fast_leveling"
    resp = client.put("/api/v1/config/farm", headers=headers, json={
        "value": {"order_auto_submit": False}, "source": "app"})
    assert resp.status_code == 200
    resp = client.patch("/api/v1/collect/config", headers=headers,
                        json={"enabled": False, "window_start": "01:00", "window_end": "05:00"})
    assert resp.status_code == 200
    friend_collect.set_game_quota(uid, 57, 200, mode="used")

    body2 = client.get("/api/v1/metrics", headers=headers).json()
    assert body2["farm_policy_mode"] == "fast_leveling"
    assert body2["farm_strategy"] == "极速冲级"
    assert body2["farm_crop"] == "紫色听海铃"
    assert body2["order_auto_submit"] is False
    assert body2["collect_enabled"] is False
    assert body2["collect_window"] == "01:00–05:00"
    assert body2["collect_quota_used"] == 57 and body2["collect_quota_cap"] == 200

    # 局部 PATCH 字段级合并：crop / minutes 不被覆盖
    cfg = client.get("/api/v1/config/farm", headers=headers).json()["config"]["value"]
    assert cfg["crop"] == "紫色听海铃" and int(cfg["minutes"]) == 60
    assert cfg["order_auto_submit"] is False
    # 切回单作物循环 → metrics 模式同步
    resp = client.put("/api/v1/twin/policy", headers=headers, json={"mode": "single_crop"})
    assert resp.status_code == 200
    body3 = client.get("/api/v1/metrics", headers=headers).json()
    assert body3["farm_policy_mode"] == "single_crop"
    assert body3["farm_strategy"] == planting_policy.MODE_LABELS["single_crop"]


def test_gate24b_farm_schema_crops_carry_unlocked_flag(client, helpers):
    token = _bind_token(client, helpers, "g24b-schema@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    schema = client.get("/api/v1/farm/schema", headers=headers).json()
    assert schema["ok"] is True and schema["crops"]
    for item in schema["crops"]:
        assert isinstance(item.get("unlocked"), bool), "作物选项必须携带 unlocked 布尔标记"
        assert "crop_code" in item
    candidate = None
    for item in schema["crops"]:
        if db.q1("SELECT 1 AS x FROM crop_catalog WHERE name = ?", (item["name"],)):
            candidate = item["name"]
            break
    assert candidate, "样本作物应至少有一项与 crop_catalog 同名"
    db.ex("UPDATE crop_catalog SET is_unlocked = 0 WHERE name = ?", (candidate,))
    locked = client.get("/api/v1/farm/schema", headers=headers).json()["crops"]
    assert next(c for c in locked if c["name"] == candidate)["unlocked"] is False
    db.ex("UPDATE crop_catalog SET is_unlocked = 1 WHERE name = ?", (candidate,))
    unlocked = client.get("/api/v1/farm/schema", headers=headers).json()["crops"]
    assert next(c for c in unlocked if c["name"] == candidate)["unlocked"] is True
