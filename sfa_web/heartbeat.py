"""心跳延迟记录（Gate 7C）：Uptime Kuma 风格延迟竖条的数据源。

每次设备 `POST /api/v1/link/ping` 记一条 `{at, ok, rtt_ms}`，每设备只保留最近
`KEEP_PER_DEVICE`（40）条。Web 与 App 连接页都从 `/api/v1/metrics` 的
`heartbeat_history` / `last_rtt_ms` / `heartbeat_uptime_pct` 渲染。

口径：
  - ok：本次心跳是否成功到达服务端（服务端收到即 ok=1；断连期间由前端按本地采样补 0）；
  - rtt_ms：客户端测得的真实往返耗时（毫秒）；旧客户端不传时为 0，不参与延迟分档；
  - 在线率：最近 40 条中 ok 的占比，空历史返回 100（无样本不误报）。
"""
from __future__ import annotations

from typing import Any

from . import db

KEEP_PER_DEVICE = 40
# 延迟分档阈值（ms）：<=350 绿（正常低延迟），<=1200 黄（高延迟/抖动），其余红（超时/断连）
FAST_MS = 350
SLOW_MS = 1200


def record(device_id: int, *, ok: bool = True, rtt_ms: int = 0) -> dict[str, Any]:
    """记一条心跳采样并裁掉超出窗口的旧记录。"""
    if not device_id:
        return {"at": db.now(), "ok": bool(ok), "rtt_ms": 0}
    stamp = db.now()
    latency = max(0, min(int(rtt_ms or 0), 60000))
    db.ex(
        "INSERT INTO heartbeats(device_id, ok, rtt_ms, created_at) VALUES (?,?,?,?)",
        (int(device_id), 1 if ok else 0, latency, stamp),
    )
    db.ex(
        "DELETE FROM heartbeats WHERE device_id = ? AND id NOT IN ("
        " SELECT id FROM heartbeats WHERE device_id = ? ORDER BY id DESC LIMIT ?)",
        (int(device_id), int(device_id), KEEP_PER_DEVICE),
    )
    return {"at": stamp, "ok": bool(ok), "rtt_ms": latency}


def history(device_id: int, limit: int = KEEP_PER_DEVICE) -> list[dict[str, Any]]:
    """最近 limit 条（时间正序，最旧在前）。"""
    if not device_id:
        return []
    rows = db.q(
        "SELECT ok, rtt_ms, created_at FROM heartbeats WHERE device_id = ?"
        " ORDER BY id DESC LIMIT ?",
        (int(device_id), max(1, min(int(limit or KEEP_PER_DEVICE), KEEP_PER_DEVICE))),
    )
    items = [
        {"at": int(row["created_at"]), "ok": bool(row["ok"]), "rtt_ms": int(row["rtt_ms"])}
        for row in reversed(rows)
    ]
    return items


def level(ok: bool, rtt_ms: int) -> str:
    """延迟分档：ok / warn / down，供 Web 与 App 渲染颜色。"""
    if not ok:
        return "down"
    if rtt_ms <= 0:
        return "ok"
    if rtt_ms <= FAST_MS:
        return "ok"
    if rtt_ms <= SLOW_MS:
        return "warn"
    return "down"


def snapshot(device_id: int) -> dict[str, Any]:
    """给 /api/v1/metrics 合并的三个字段。"""
    items = history(device_id)
    for item in items:
        item["level"] = level(item["ok"], item["rtt_ms"])
    last_rtt = 0
    for item in reversed(items):
        if item["ok"] and item["rtt_ms"] > 0:
            last_rtt = item["rtt_ms"]
            break
    total = len(items)
    ok_count = sum(1 for item in items if item["ok"])
    uptime = round(ok_count / total * 100.0, 1) if total else 100.0
    return {
        "heartbeat_history": items,
        "last_rtt_ms": last_rtt,
        "heartbeat_uptime_pct": uptime,
    }


def reset() -> None:
    """测试用：清空全部采样。"""
    db.ex("DELETE FROM heartbeats")
