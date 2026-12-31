#!/usr/bin/env python3
"""Gate 23C 方式 A 真机 hdc 实测脚本（临时独立 DB，零生产数据写入）。

覆盖：
  1) 订单巡检生产链路 GardenOrders.step：已解锁 12 种花 → 槽位上限 5；预置幽灵槽位 6
     验证自动清理、只读 1..5 槽、不触发 _twin_scan_sixth（0 次下滑）；若当前存在可提交
     订单，验证连续上移补位重扫全部提交不漏单；
  2) 好友采集生产入口 friend_collect_runner.run_once：列表建库落库、游戏内「修剪次数：
     X/200」OCR 校准落库到 friend_collect_daily.game_quota_*、拜访采集 >= 1 朵、流水与
     配额增量写入、今日流水过滤（预置昨日脏记录验证不串日）、安全回到家。

用法（VPS sfa-web 容器内，/data/verify23c 为临时代码副本）：
  python /data/verify23c/scripts/verify_gate23c_live.py --repo /data/verify23c \
      --address 127.0.0.1:10002 --hdc /opt/hdc/hdc --ocr /usr/bin/tesseract \
      --prod-db /data/sfa.db
临时截图仅存内存，不落盘；临时目录在结束时删除，不纳入版本库。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np


def _map_point_lite(point: tuple[int, int], src: tuple[int, int],
                    dst: tuple[int, int]) -> tuple[int, int]:
    return (int(round(point[0] * dst[0] / float(src[0]))),
            int(round(point[1] * dst[1] / float(src[1]))))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="/data/verify23c")
    ap.add_argument("--address", default="127.0.0.1:10002")
    ap.add_argument("--hdc", default="/opt/hdc/hdc")
    ap.add_argument("--ocr", default="/usr/bin/tesseract")
    ap.add_argument("--prod-db", default="/data/sfa.db")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--max-friends", type=int, default=1)
    ap.add_argument("--max-visits", type=int, default=8)
    ap.add_argument("--budget-seconds", type=float, default=300.0)
    ap.add_argument("--profile-build-limit", type=int, default=20)
    ap.add_argument("--skip-friend", action="store_true")
    ap.add_argument("--skip-orders", action="store_true")
    args = ap.parse_args()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(args.repo).resolve()))
    tmp = Path(tempfile.mkdtemp(prefix="sfa_verify23c_"))
    os.environ.update({
        "SFA_DATA_DIR": str(tmp), "SFA_DB": str(tmp / "sfa.db"),
        "SFA_SECRET_KEY": "local-verify-only",
        "SFA_COOKIE_SECURE": "0", "SFA_ENFORCE_ORIGIN": "0",
        "SFA_PLUGIN_ALLOW_ANY": "1", "SFA_HDC": args.hdc,
        "SFA_OCR_ENGINE": "rapidocr", "PYTHONDONTWRITEBYTECODE": "1",
    })
    report: dict = {"steps": {}, "errors": [], "logs": []}

    def log(text: str) -> None:
        line = str(text).replace("\n", " ")[:300]
        report["logs"].append(line)
        if len(report["logs"]) > 900:
            report["logs"] = report["logs"][-900:]
        if any(key in line for key in (
                "[好友采集]", "[数字孪生]", "[背包]", "订单", "FAIL", "完成", "耗时")):
            print(f"[{time.strftime('%H:%M:%S')}] {line}", flush=True)

    def fail(step: str, msg: str) -> None:
        report["errors"].append({"step": step, "message": msg})
        report["steps"].setdefault(step, {})["ok"] = False
        log(f"FAIL {step}: {msg}")

    import sfa_web
    from sfa_web import config, db

    config.configure()
    db.init()
    report["imported_module"] = str(Path(sfa_web.__file__).resolve())
    from sfa_web.adapter.device import STAR_BUNDLE, Device
    from sfa_web.adapter.power import PowerManager
    from sfa_web.farm_core import friend_harvest as fh
    from sfa_web.farm_core import garden_orders as go
    from sfa_web.services import digital_twin, planting_policy
    from sfa_web.services import friend_collect as fc
    from sfa_web.services import friend_collect_runner as fcr

    stamp = db.now()
    ver = config.get().disclaimer_version
    uid = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES ('gate23c-verify@example.com','user',0,'active','G23C核验',?,?,?,'','any','',?)",
        (ver, stamp, stamp, stamp)))
    report["uid"] = uid

    # 0) 复制线上 crop_catalog（只读快照），按修复后状态把 C13/C14/C15 回锁（保留库存）
    #    → 已解锁 12 种（C01..C12）→ 槽位上限 5
    if args.prod_db and Path(args.prod_db).is_file():
        try:
            src = sqlite3.connect(f"file:{args.prod_db}?mode=ro", uri=True)
            src.row_factory = sqlite3.Row
            rows = src.execute("SELECT * FROM crop_catalog ORDER BY sort_order").fetchall()
            src.close()
            if rows:
                cols = list(rows[0].keys())
                sql = (f"INSERT OR REPLACE INTO crop_catalog ({','.join(cols)})"
                       f" VALUES ({','.join('?' for _ in cols)})")
                with db.tx() as conn:
                    conn.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
                report["prod_catalog_copied"] = len(rows)
        except Exception as exc:  # noqa: BLE001
            report["prod_catalog_error"] = f"{type(exc).__name__}: {exc}"
    db.ex("UPDATE crop_catalog SET is_unlocked = 0 WHERE crop_code IN ('C13','C14','C15')")
    unlocked_now = int(db.q1(
        "SELECT count(*) AS n FROM crop_catalog WHERE is_unlocked = 1")["n"])
    capacity = int(digital_twin.order_slot_capacity())
    report["catalog"] = {"unlocked": unlocked_now, "capacity": capacity,
                         "locked_high": [dict(r) for r in db.q(
                             "SELECT crop_code, is_unlocked, stock_qty FROM crop_catalog"
                             " WHERE crop_code IN ('C13','C14','C15') ORDER BY crop_code")]}
    digital_twin.ensure_plots(uid)
    planting_policy.policy_state(uid, now=db.now())

    # 1) 预置幽灵槽位 6（复现线上误解锁残留），槽位 1..5 保持 unknown 以便触发完整开窗读取
    now_i = int(time.time())
    digital_twin.ensure_order_slots(uid, 6)
    digital_twin.upsert_order_slot(uid, 6, {
        "status": "refreshing", "ready_at": now_i + 3600, "last_synced_at": now_i})
    report["slots_seeded"] = [int(r["slot_no"]) for r in digital_twin.list_order_slots(uid)]

    # 2) 好友采集配置 + 预置昨日脏流水（验证今日流水严格按 Asia/Shanghai 00:00 起过滤）
    fc_fields = {
        "enabled": True, "schedule_mode": "always", "record_friend_profile": True,
        "share_friend_to_plaza": False, "daily_cap": 200,
        "max_visits_per_run": max(1, int(args.max_visits)),
        "max_harvest_per_friend": 0, "click_interval_ms": 250,
        "profile_build_limit": max(5, min(100, int(args.profile_build_limit))),
    }
    fc.update_config(uid, fc_fields)
    today_str = fc.biz_date()
    yesterday_str = (datetime.strptime(today_str, "%Y-%m-%d")
                     - timedelta(days=1)).strftime("%Y-%m-%d")
    stale_id = int(db.ex(
        "INSERT INTO friend_collect_logs(user_id, biz_date, friend_name, friend_star,"
        " harvested_count, crops_json, duration_sec, status, note, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (uid, yesterday_str, "昨日脏数据", 1, 9, "[]", 1.0, "ok", "verify_stale",
         f"{yesterday_str}T23:59:00+08:00")))
    report["stale_log_id"] = stale_id

    main_logs: list[str] = []

    def device_log(text: str) -> None:
        main_logs.append(str(text)[:240])

    def capture(device: Device) -> np.ndarray | None:
        try:
            img = device.screenshot("verify23c")
        except Exception as exc:  # noqa: BLE001
            log(f"截图失败：{type(exc).__name__}: {exc}")
            return None
        rgb = np.asarray(img.convert("RGB"))
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

    def frame_delta(a: np.ndarray | None, b: np.ndarray | None) -> float:
        if a is None or b is None or a.shape != b.shape:
            return 999.0
        return float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16))))

    def soil_score(frame: np.ndarray | None) -> int:
        if frame is None:
            return 0
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        board = hsv[int(frame.shape[0] * 0.25):int(frame.shape[0] * 0.80), :]
        mask = ((board[:, :, 0] >= 5) & (board[:, :, 0] <= 32)
                & (board[:, :, 1] >= 50) & (board[:, :, 2] >= 30))
        return int(mask.sum())

    device = Device(args.hdc, args.ocr, address=args.address,
                    data_dir=tmp / "device", log=device_log, user_id=uid)
    power = PowerManager(device, device_log)
    steps = report["steps"]
    keep_alive_stop = threading.Event()

    def _keep_screen_awake() -> None:
        while not keep_alive_stop.is_set():
            try:
                device.command("shell", "power-shell", "wakeup", timeout=6)
            except Exception:  # noqa: BLE001
                pass
            keep_alive_stop.wait(9.0)

    keep_thread = threading.Thread(target=_keep_screen_awake, daemon=True)
    keep_thread.start()
    try:
        device.connect()
        size = getattr(device, "screen_size", None) or (1280, 2832)
        report["screen_size"] = list(size)
        log(f"设备已连接 {args.address} 尺寸={size}")
        power.wake_and_unlock(star_bundle=STAR_BUNDLE)
        time.sleep(3.0)
        frame = capture(device)
        rounds = 0
        while rounds < 3 and soil_score(frame) == 0:
            rounds += 1
            time.sleep(3.0)
            frame = capture(device)
        steps["cold_start"] = {"ok": soil_score(frame) > 0, "soil_pixels": soil_score(frame),
                               "wait_rounds": rounds}
        if soil_score(frame) <= 0:
            fail("cold_start", "9 秒内未检出花园土壤画面")

        probe_h = fh.FriendHarvester(fcr._DirectEngine(device), device, uid,
                                     config=fc.get_config(uid), log=lambda *_: None)

        def require_star(action: str) -> None:
            """Gate 23D P0：实测脚本自身的每次点击/返回/滑动前也必须硬校验前台是鸿蒙星空。"""
            try:
                bundles = device.foreground_bundles()
            except Exception as exc:  # noqa: BLE001
                log(f"[安全熔断] {action}前无法确认前台应用（{type(exc).__name__}: {exc}），"
                    "立即中止全部真机输入。")
                raise SystemExit(3)
            if STAR_BUNDLE not in set(bundles or ()):
                log(f"[安全熔断] {action}前前台不是鸿蒙星空（{sorted(bundles or ())}），"
                    "立即中止全部真机输入，严禁盲点！")
                raise SystemExit(3)

        def _f630():
            raw = capture(device)
            if raw is None:
                return None
            if raw.shape[1] != fh.FRIEND_SIZE[0] or raw.shape[0] != fh.FRIEND_SIZE[1]:
                raw = cv2.resize(raw, fh.FRIEND_SIZE, interpolation=cv2.INTER_AREA)
            return raw

        def recover_own_garden(rounds: int = 5) -> bool:
            recovered = False
            for _load_round in range(3):
                fr = _f630()
                if fr is not None and probe_h._is_own_garden(fr):
                    recovered = True
                    break
                time.sleep(2.0)
            for _rec in range(0 if recovered else rounds):
                fr = _f630()
                if fr is None:
                    break
                if probe_h._is_own_garden(fr):
                    recovered = True
                    break
                if probe_h._is_list(fr):
                    require_star("关闭残留好友列表（Back）")
                    device._input("keyEvent", "Back")
                elif probe_h._read_prune_quota(fr) is not None:
                    require_star("退出残留好友花园（Back）")
                    device._input("keyEvent", "Back")
                    time.sleep(0.8)
                    require_star("点击「回家」回自家花园")
                    device.click(*_map_point_lite((554, 1088), (630, 1422),
                                                  (int(size[0]), int(size[1]))))
                else:
                    require_star("未知界面退出（Back）")
                    device._input("keyEvent", "Back")
                time.sleep(0.9)
            if not recovered:
                try:
                    device.command("shell", "aa", "start", "-b", STAR_BUNDLE,
                                   "-a", "EntryAbility", timeout=20)
                except Exception:  # noqa: BLE001
                    pass
                for _wait_round in range(3):
                    time.sleep(3.0)
                    fr = _f630()
                    if fr is not None and probe_h._is_own_garden(fr):
                        recovered = True
                        break
            return recovered

        report["pre_garden_recovered"] = recover_own_garden()
        log(f"入口前自家花园恢复：{report['pre_garden_recovered']}")
        # Gate 23D P0：启动订单/好友采集前最后确认前台仍是鸿蒙星空
        require_star("启动真机验证前")

        # ================================================================ 1) 订单巡检（生产 GardenOrders）
        if not args.skip_orders:
            order_logs: list[str] = []
            order_clicks: list[tuple[int, int]] = []
            order_swipes: list[tuple] = []
            sixth_calls: list[int] = []
            order_error = ""
            step_ret = None
            t0 = time.time()
            last_frame_before = capture(device)
            own_before = False
            try:
                f630 = cv2.resize(last_frame_before, fh.FRIEND_SIZE,
                                  interpolation=cv2.INTER_AREA) if last_frame_before is not None else None
                own_before = bool(f630 is not None and probe_h._is_own_garden(f630))
            except Exception:  # noqa: BLE001
                own_before = False

            class _OrderRunner:
                def __init__(self):
                    self.device = device
                    self.owner_user_id = uid
                    self.data = tmp / "orderdata"
                    self.data.mkdir(parents=True, exist_ok=True)

                def log(self, text):
                    order_logs.append(str(text)[:300])
                    log(str(text))

                def _physical(self, pos, reference):
                    ref = tuple(reference or size)
                    return _map_point_lite(
                        (int(round(float(pos[0]))), int(round(float(pos[1])))),
                        (int(ref[0]), int(ref[1])), (int(size[0]), int(size[1])))

                def click(self, pos, reference=None):
                    x, y = self._physical(pos, reference)
                    order_clicks.append((x, y))
                    device.click(x, y)

                def swipe(self, start, end, speed=None, reference=None):
                    p1 = self._physical(start, reference)
                    p2 = self._physical(end, reference)
                    order_swipes.append((p1, p2, speed))
                    device._input("swipe", str(p1[0]), str(p1[1]),
                                  str(p2[0]), str(p2[1]), str(speed or 600))

                def screenshot(self):
                    return device.screenshot("verify23c_orders")

                def wait(self, seconds):
                    time.sleep(min(max(0.0, float(seconds)), 3.0))

            try:
                order_runner = _OrderRunner()
                assets_dir = Path(args.repo).resolve() / "sfa_web" / "assets" / "orders"
                orders = go.GardenOrders(
                    order_runner, assets_dir,
                    lambda status: order_logs.append(str(status)[:300]),
                    scroll_speed=go.ORDER_SCROLL_SPEED)

                def _boom(*_a, **_k):
                    sixth_calls.append(1)
                    raise AssertionError("expected=5 时不应触发第 6 槽补扫下滑")

                orders._twin_scan_sixth = _boom
                step_ret = orders.step(None, None, manual=False, can_submit=lambda: True)
            except Exception as exc:  # noqa: BLE001
                order_error = f"{type(exc).__name__}: {exc}"
                log(f"订单巡检异常：{order_error}")
            elapsed = round(time.time() - t0, 1)

            slots_after = digital_twin.list_order_slots(uid)
            slot_nos_after = [int(r["slot_no"]) for r in slots_after]
            now_after = int(time.time())
            refreshing_slots = [
                r for r in slots_after
                if r.get("status") == "refreshing" and int(r.get("ready_at") or 0) > now_after]
            unknown_slots = [r["slot_no"] for r in slots_after
                             if r.get("status") in ("unknown", "")]
            prune_logged = any("残留幽灵槽位 [6]" in ln for ln in order_logs)
            submit_click_logs = [ln for ln in order_logs if "检测到可提交按钮，点击提交坐标" in ln]
            submitted_count = int(getattr(orders, "last_submitted", 0) or 0) \
                if "orders" in locals() else 0
            orders_ok = bool(
                step_ret is True and not order_error
                and slot_nos_after == [1, 2, 3, 4, 5]
                and not order_swipes and not sixth_calls
                and prune_logged
                and len(refreshing_slots) >= 1)
            steps["orders"] = {
                "ok": orders_ok,
                "step_return": step_ret,
                "order_error": order_error,
                "own_garden_before": own_before,
                "elapsed_sec": elapsed,
                "slots_seeded": report["slots_seeded"],
                "slots_after": slot_nos_after,
                "slots_after_detail": [
                    {"slot_no": r["slot_no"], "status": r["status"],
                     "ready_at": r.get("ready_at")} for r in slots_after],
                "refreshing_read": len(refreshing_slots),
                "unknown_slots": unknown_slots,
                "prune_logged": prune_logged,
                "sixth_scan_calls": len(sixth_calls),
                "swipes": len(order_swipes),
                "swipe_detail": [list(map(list, (s[0], s[1]))) + [s[2]] for s in order_swipes],
                "submit_click_logs": len(submit_click_logs),
                "last_submitted": submitted_count,
                "clicks": len(order_clicks),
                "click_points": order_clicks[:12],
                "logs_key": [ln[:240] for ln in order_logs
                             if any(k in ln for k in ("台账清理", "可提交", "未读清", "台账已更新",
                                                      "跳过", "上限", "未出现新倒计时"))][-16:],
            }
            if not orders_ok:
                fail("orders", json.dumps({k: v for k, v in steps["orders"].items()
                                           if k not in ("logs_key", "click_points")},
                                          ensure_ascii=False)[:600])
            else:
                log(f"订单巡检通过：槽位 {slot_nos_after}，可读倒计时 {len(refreshing_slots)}，"
                    f"下滑 {len(order_swipes)} 次，提交 {submitted_count} 条。")

            # 订单步骤结束后面板已由生产链路关闭；若异常则恢复到自家花园再继续
            if not order_error:
                after_fr = _f630()
                if after_fr is None or not probe_h._is_own_garden(after_fr):
                    recover_own_garden()

        # ================================================================ 2) 好友采集完整链路（生产入口）
        if not args.skip_friend:
            t0 = time.time()
            report["logs"] = []
            roster_before = int(db.q1(
                "SELECT COUNT(*) AS n FROM user_friend_roster")["n"] or 0)
            daily_before = db.q1(
                "SELECT * FROM friend_collect_daily WHERE user_id = ? AND biz_date = ?",
                (uid, today_str)) or {}
            run_summary: dict = {}
            try:
                run_summary = fcr.run_once(
                    uid, fcr._DirectEngine(device), device, mode="direct",
                    time_budget_seconds=float(args.budget_seconds), log=log) or {}
            except Exception as exc:  # noqa: BLE001
                fail("friend_run_once", f"{type(exc).__name__}: {exc}")
            roster_after = int(db.q1(
                "SELECT COUNT(*) AS n FROM user_friend_roster")["n"] or 0)
            cfg_after = fc.get_config(uid)
            total_observed = int(cfg_after.get("total_friends_observed") or 0)
            daily_row = db.q1(
                "SELECT * FROM friend_collect_daily WHERE user_id = ? AND biz_date = ?",
                (uid, today_str)) or {}
            daily_view = fc.get_daily(uid)
            status_obj = fc.status(uid)
            today_logs = fc.list_logs(uid, page=1, page_size=50)
            yesterday_logs = fc.list_logs(uid, date=yesterday_str, page=1, page_size=20)
            visits = int(run_summary.get("visits") or 0)
            harvested = int(run_summary.get("harvested") or 0)
            stop_reason = str(run_summary.get("stop_reason") or "")

            home_frame = capture(device)
            home_own = False
            try:
                home630 = cv2.resize(home_frame, fh.FRIEND_SIZE,
                                     interpolation=cv2.INTER_AREA) if home_frame is not None else None
                home_own = bool(home630 is not None and probe_h._is_own_garden(home630))
            except Exception:  # noqa: BLE001
                home_own = False

            today_cut = f"{today_str}T00:00:00+08:00"
            today_ids = {int(r.get("id") or 0) for r in today_logs.get("logs") or []}
            today_rows_ok = all(
                str(r.get("created_at") or "") >= today_cut
                and str(r.get("biz_date") or "") == today_str
                for r in (today_logs.get("logs") or []))
            stale_excluded = int(stale_id) not in today_ids
            stale_in_yesterday = int(stale_id) in {
                int(r.get("id") or 0) for r in yesterday_logs.get("logs") or []}
            harvested_rows = [r for r in (today_logs.get("logs") or [])
                              if int(r.get("harvested_count") or 0) >= 1]

            raw_quota = daily_row.get("game_quota_raw")
            cap_quota = daily_row.get("game_quota_cap")
            mode_quota = str(daily_row.get("game_quota_mode") or "")
            used_quota = daily_row.get("game_quota_used")
            at_quota = str(daily_row.get("game_quota_at") or "")
            quota_ok = False
            try:
                quota_ok = bool(
                    raw_quota is not None and int(cap_quota or 0) == 200 and at_quota
                    and 0 <= int(raw_quota) <= int(cap_quota)
                    and (mode_quota not in ("used", "remaining") or used_quota is not None))
            except (TypeError, ValueError):
                quota_ok = False
            if mode_quota == "used" and quota_ok:
                expect_used = max(0, min(int(raw_quota), int(cap_quota)))
                quota_ok = int(used_quota) == expect_used
            elif mode_quota == "remaining" and quota_ok:
                expect_used = max(0, int(cap_quota) - int(raw_quota))
                quota_ok = int(used_quota) == expect_used
            if quota_ok:
                if mode_quota in ("used", "remaining"):
                    quota_ok = bool(
                        str(daily_view.get("quota_source") or "") == "game"
                        and int(daily_view.get("harvested_count") or 0) == int(used_quota)
                        and str(status_obj.get("quota_source") or "") == "game"
                        and int(status_obj.get("quota", {}).get("daily_cap") or 0) == int(cap_quota))
                else:
                    quota_ok = str(daily_view.get("quota_source") or "") == "local"

            base_ok = bool(
                run_summary.get("ok") is True and roster_after > roster_before
                and visits >= 1 and harvested >= 1
                and stop_reason not in ("roster_empty", "error", "entry_not_found",
                                        "list_not_found", "no_frame"))
            friend_ok = bool(
                base_ok and home_own and quota_ok and today_rows_ok and stale_excluded
                and stale_in_yesterday)
            steps["friend"] = {
                "ok": friend_ok,
                "summary": run_summary,
                "roster_before": roster_before,
                "roster_after": roster_after,
                "total_friends_observed": total_observed,
                "visits": visits,
                "harvested": harvested,
                "stop_reason": stop_reason,
                "own_garden_after": home_own,
                "elapsed_sec": round(time.time() - t0, 1),
                "quota_ok": quota_ok,
                "game_quota": {
                    "raw": raw_quota, "cap": cap_quota, "mode": mode_quota,
                    "used": used_quota, "at": at_quota,
                },
                "daily_view": {k: daily_view.get(k) for k in (
                    "biz_date", "harvested_count", "recorded_harvested_count",
                    "daily_cap", "remaining", "visits_count", "quota_source", "game_quota")},
                "status_quota": status_obj.get("quota"),
                "status_quota_source": status_obj.get("quota_source"),
                "status_game_quota": status_obj.get("game_quota"),
                "today_logs_total": int(today_logs.get("total") or 0),
                "today_logs_rows": len(today_logs.get("logs") or []),
                "today_logs_cut_ok": today_rows_ok,
                "stale_excluded": stale_excluded,
                "stale_in_yesterday": stale_in_yesterday,
                "harvested_rows": len(harvested_rows),
                "daily_row": {k: daily_row.get(k) for k in (
                    "biz_date", "harvested_count", "visits_count", "game_quota_raw",
                    "game_quota_cap", "game_quota_used", "game_quota_mode",
                    "game_quota_at")},
                "logs_recent": [{"id": r.get("id"), "friend_name": r.get("friend_name"),
                                 "harvested_count": r.get("harvested_count"),
                                 "created_at": r.get("created_at")}
                                for r in (today_logs.get("logs") or [])[:3]],
                "quota_logs": [ln[:200] for ln in report["logs"]
                               if "游戏内修剪次数" in ln][-4:],
                "diag_lines": [ln[:200] for ln in report["logs"]
                               if "[好友采集]" in ln or "建库" in ln][-12:],
            }
            if not friend_ok:
                fail("friend", json.dumps({k: v for k, v in steps["friend"].items()
                                           if k not in ("diag_lines", "quota_logs")},
                                          ensure_ascii=False)[:700])
            else:
                log(f"好友采集通过：roster {roster_before}→{roster_after}，拜访 {visits}，"
                    f"采花 {harvested}，配额 raw={raw_quota}/{cap_quota} mode={mode_quota or '-'}")

            # 安全回家兜底（采集链路本身应已回家）
            if not home_own:
                recover_own_garden()

        try:
            if capture(device) is not None:
                device._input("keyEvent", "Home")
                time.sleep(0.6)
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        report["errors"].append({"step": "exception", "message": f"{type(exc).__name__}: {exc}"})
        log(f"异常：{type(exc).__name__}: {exc}")
    finally:
        keep_alive_stop.set()
        try:
            keep_thread.join(timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            device._input("keyEvent", "Home")
            time.sleep(0.5)
        except Exception:  # noqa: BLE001
            pass
        try:
            power.emergency_sleep(close_star=True, star_bundle=STAR_BUNDLE, timeout=6.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            device.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
    report["ok"] = not report["errors"]
    report["device_log_tail"] = main_logs[-20:]
    out = json.dumps(report, ensure_ascii=False, default=str)
    if args.json_out:
        try:
            Path(args.json_out).write_text(out, encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    brief = {k: report.get(k) for k in ("ok", "errors", "uid", "catalog", "slots_seeded")}
    brief["steps"] = {
        name: {k: v for k, v in step.items()
               if k in ("ok", "step_return", "order_error", "slots_after", "refreshing_read",
                        "prune_logged", "sixth_scan_calls", "swipes", "submit_click_logs",
                        "last_submitted", "summary", "roster_after", "total_friends_observed",
                        "visits", "harvested", "stop_reason", "own_garden_after",
                        "quota_ok", "game_quota", "status_quota_source",
                        "today_logs_total", "today_logs_cut_ok", "stale_excluded",
                        "stale_in_yesterday", "harvested_rows", "quota_logs")}
        for name, step in (report.get("steps") or {}).items()
    }
    print("__REPORT__" + json.dumps(brief, ensure_ascii=False, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
