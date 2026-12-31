#!/usr/bin/env python3
"""Gate 23C 线上数据修复（幂等）：恢复背包误解锁的高阶作物 + 清理幽灵订单槽位 + 策略重算。

用法（VPS 容器内，默认先干跑；确认后加 --apply）：
  docker exec -i -u 10001 sfa-web python - --apply < scripts/repair_gate23c_unlock.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.environ.get("SFA_REPO", "/app"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user-id", type=int, default=1)
    ap.add_argument("--crops", default="C13,C14,C15")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    sys.dont_write_bytecode = True
    from sfa_web import config, db

    config.configure()
    db.init()
    from sfa_web.services import digital_twin, planting_policy

    uid = int(args.user_id)
    user = db.q1("SELECT id FROM users WHERE id = ?", (uid,))
    if user is None:
        raise SystemExit(f"用户不存在：{uid}")
    codes = [c.strip().upper() for c in str(args.crops).split(",") if c.strip()]
    before = [dict(r) for r in db.q(
        "SELECT crop_code, is_unlocked, current_tier, stock_qty FROM crop_catalog"
        " WHERE crop_code IN ({}) ORDER BY crop_code".format(
            ",".join("?" for _ in codes)), codes)]
    slots_before = [int(r["slot_no"]) for r in db.q(
        "SELECT slot_no FROM order_slot_twin WHERE user_id = ? ORDER BY slot_no", (uid,))]
    to_lock = [r["crop_code"] for r in before if int(r["is_unlocked"] or 0) == 1]
    if args.apply and to_lock:
        stamp = db.now()
        with db.tx() as conn:
            for code in to_lock:
                conn.execute(
                    "UPDATE crop_catalog SET is_unlocked = 0, updated_at = ?"
                    " WHERE crop_code = ?", (stamp, code))
    pruned = {"keep": None, "deleted": 0, "slot_nos": []}
    if args.apply:
        pruned = digital_twin.prune_excess_order_slots(uid)
    after = [dict(r) for r in db.q(
        "SELECT crop_code, is_unlocked, current_tier, stock_qty FROM crop_catalog"
        " WHERE crop_code IN ({}) ORDER BY crop_code".format(
            ",".join("?" for _ in codes)), codes)]
    slots_after = [int(r["slot_no"]) for r in db.q(
        "SELECT slot_no FROM order_slot_twin WHERE user_id = ? ORDER BY slot_no", (uid,))]
    snap = planting_policy.recompute_strategy_after_crop_change(
        uid, trigger="gate23c_repair")
    available = db.q1(
        "SELECT count(*) AS n FROM crop_catalog WHERE is_unlocked = 1")["n"]
    print(json.dumps({
        "applied": bool(args.apply), "user_id": uid,
        "locked_now": to_lock, "before": before, "after": after,
        "unlocked_count": int(available),
        "expected_order_slots": int(digital_twin.order_slot_capacity()),
        "order_slots_before": slots_before, "pruned": pruned,
        "order_slots_after": slots_after,
        "strategy": {
            "trigger": snap.get("trigger"), "unlocked_count": snap.get("unlocked_count"),
            "fast_rank": snap.get("fast_rank"),
        },
    }, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
