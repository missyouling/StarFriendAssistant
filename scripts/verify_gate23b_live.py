#!/usr/bin/env python3
"""Gate 23B 方式 A 真机 hdc 实测脚本（临时独立 DB，零生产数据写入）。

覆盖：
  1) 生产入口 friend_collect_runner.run_once(...)（runner 即 Device 本身）真实列表建库 + 至少 1 名好友定向采集；
  2) 真实花园地块气泡弹窗 → 本地 RapidOCR 花名 → 数字孪生原子同步 + C12 自动解锁 + 极速升阶排行；
  3) 真实背包 4×4 动态扫描（含第 12 格及以后）→ 逐格诊断 + 新作物自动解锁 + 策略重算。

用法（VPS sfa-web 容器内，/data/verify23b 为临时代码副本）：
  python /data/verify23b/scripts/verify_gate23b_live.py --repo /data/verify23b \
      --address 127.0.0.1:10002 --hdc /opt/hdc/hdc --ocr /usr/bin/tesseract \
      --prod-db /data/sfa.db --blueprint-glob '/data/users/1/farm_blueprint_*.json'
真实截图仅存内存，不落盘；临时目录在结束时删除，不纳入版本库。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np


def _map_point_lite(point: tuple[int, int], src: tuple[int, int],
                    dst: tuple[int, int]) -> tuple[int, int]:
    return (int(round(point[0] * dst[0] / float(src[0]))),
            int(round(point[1] * dst[1] / float(src[1]))))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="/data/verify23b")
    ap.add_argument("--address", default="127.0.0.1:10002")
    ap.add_argument("--hdc", default="/opt/hdc/hdc")
    ap.add_argument("--ocr", default="/usr/bin/tesseract")
    ap.add_argument("--prod-db", default="/data/sfa.db")
    ap.add_argument("--blueprint-glob", default="/data/users/1/farm_blueprint_*.json")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--max-friends", type=int, default=1)
    ap.add_argument("--max-visits", type=int, default=5)
    ap.add_argument("--budget-seconds", type=float, default=420.0)
    ap.add_argument("--profile-build-limit", type=int, default=0)
    args = ap.parse_args()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(args.repo).resolve()))
    tmp = Path(tempfile.mkdtemp(prefix="sfa_verify23b_"))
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
        if len(report["logs"]) > 800:
            report["logs"] = report["logs"][-800:]
        if any(key in line for key in (
                "[好友采集]", "[数字孪生]", "[背包]", "FAIL", "耗时", "完成", "诊断")):
            print(f"[{time.strftime('%H:%M:%S')}] {line}", flush=True)

    def fail(step: str, msg: str) -> None:
        report["errors"].append({"step": step, "message": msg})
        report["steps"].setdefault(step, {})["ok"] = False
        log(f"FAIL {step}: {msg}")

    from sfa_web import config, db
    import sfa_web

    config.configure()
    db.init()
    report["imported_module"] = str(Path(sfa_web.__file__).resolve())
    from sfa_web.adapter.device import STAR_BUNDLE, Device
    from sfa_web.adapter.power import PowerManager
    from sfa_web.farm_core import friend_harvest as fh
    from sfa_web.farm_core import plot_popup
    from sfa_web.services import backpack_inventory as bp
    from sfa_web.services import digital_twin, planting_policy
    from sfa_web.services import friend_collect as fc
    from sfa_web.services import friend_collect_runner as fcr

    stamp = db.now()
    ver = config.get().disclaimer_version
    uid = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES ('gate23b-verify@example.com','user',0,'active','G23B核验',?,?,?,'','any','',?)",
        (ver, stamp, stamp, stamp)))
    report["uid"] = uid

    # 0) 复制线上 crop_catalog（只读快照）：保留 11 种已解锁进度 + C12 未解锁，贴近生产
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
    digital_twin.ensure_plots(uid)
    now_ts = db.now()

    # 初始化种植策略所需行（user_game_profile 等，由 policy_state 自动补建）
    planting_policy.policy_state(uid, now=now_ts)
    fc_fields = {
        "enabled": True, "schedule_mode": "always", "record_friend_profile": True,
        "share_friend_to_plaza": False, "daily_cap": 200,
        "max_visits_per_run": max(int(args.max_visits), max(1, args.max_friends or 1)),
        "max_harvest_per_friend": 0, "click_interval_ms": 250,
    }
    if args.profile_build_limit > 0:
        fc_fields["profile_build_limit"] = int(args.profile_build_limit)
    fc.update_config(uid, fc_fields)
    # 预置旧台账：20 格 growing C05（与线上部署前状态一致），用于验证弹窗花名覆盖
    old_mature = now_ts + 3600
    seed_items = [{"plot_no": i, "crop_code": "C01"} for i in range(1, 21)]
    digital_twin.reconcile_batch_replant(
        uid, seed_items, mature_at=old_mature, now=now_ts,
        dirty_reason="verify_seed_legacy")

    main_logs: list[str] = []

    def device_log(text: str) -> None:
        main_logs.append(str(text)[:240])

    def capture(device: Device) -> np.ndarray | None:
        try:
            img = device.screenshot("verify23b")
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
        # 与生产 TaskRunner 的 ScreenAwake 保活一致：执行期每 9 秒补一次 wakeup，防自动熄屏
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
        # 0) 唤醒解锁 → 拉起星空 → 土壤像素等稳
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

        # 0.5) 先恢复到干净自家花园（残留好友列表/好友花园/弹窗/锁屏都先清理）
        probe_h = fh.FriendHarvester(fcr._DirectEngine(device), device, uid,
                                     config=fc.get_config(uid), log=lambda *_: None)
        def _f630():
            raw = capture(device)
            if raw is None:
                return None
            if raw.shape[1] != fh.FRIEND_SIZE[0] or raw.shape[0] != fh.FRIEND_SIZE[1]:
                raw = cv2.resize(raw, fh.FRIEND_SIZE, interpolation=cv2.INTER_AREA)
            return raw
        recovered = False
        # Gate 23B：先等星空启动加载完成（最多 ~8 秒），期间绝不发送 Back 干扰启动
        for _load_round in range(4):
            fr = _f630()
            if fr is not None and probe_h._is_own_garden(fr):
                recovered = True
                break
            time.sleep(2.0)
        for rec in range(4 if not recovered else 0):
            fr = _f630()
            if fr is None:
                break
            if probe_h._is_own_garden(fr):
                recovered = True
                break
            if probe_h._is_list(fr):
                device._input("keyEvent", "Back")
            elif probe_h._read_prune_quota(fr) is not None:
                device._input("keyEvent", "Back")
                time.sleep(0.8)
                device.click(*_map_point_lite((554, 1088), (630, 1422),
                                              (int(size[0]), int(size[1]))))
            else:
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
        report["pre_garden_recovered"] = recovered
        log(f"入口前自家花园恢复：{recovered}")

        # ================================================================ 1) 生产入口好友采集
        t0 = time.time()
        report["logs"] = []
        run_summary: dict = {}
        roster_before = int(db.q1("SELECT COUNT(*) AS n FROM user_friend_roster")["n"] or 0)
        try:
            run_summary = fcr.run_once(
                uid, fcr._DirectEngine(device), device, mode="direct",
                time_budget_seconds=float(args.budget_seconds), log=log) or {}
        except Exception as exc:  # noqa: BLE001
            fail("friend_run_once", f"{type(exc).__name__}: {exc}")
        roster_after = int(db.q1("SELECT COUNT(*) AS n FROM user_friend_roster")["n"] or 0)
        cfg_after = fc.get_config(uid)
        total_observed = int(cfg_after.get("total_friends_observed") or 0)
        harvest_logs = db.q(
            "SELECT id, friend_name, harvested_count, status, note, created_at"
            " FROM friend_collect_logs WHERE user_id = ? ORDER BY id DESC LIMIT 5",
            (uid,))
        daily_rows = db.q(
            "SELECT * FROM friend_collect_daily WHERE user_id = ? ORDER BY biz_date DESC LIMIT 3",
            (uid,))
        visits = int(run_summary.get("visits") or 0)
        harvested = int(run_summary.get("harvested") or 0)
        stop_reason = str(run_summary.get("stop_reason") or "")
        # 校验是否安全回家（画面回到自家花园：好友列表标题不在 + 回家按钮不在）
        home_frame = capture(device)
        home_delta_ok = False
        try:
            home630 = None
            if home_frame is not None:
                home630 = cv2.resize(home_frame, fh.FRIEND_SIZE,
                                     interpolation=cv2.INTER_AREA)
            home_delta_ok = bool(home630 is not None and probe_h._is_own_garden(home630))
        except Exception as exc:  # noqa: BLE001
            report["home_check_error"] = f"{type(exc).__name__}: {exc}"
        friend_ok = bool(
            run_summary.get("ok") is True and roster_after > roster_before
            and visits >= 1 and harvested >= 1 and abs(total_observed - 296) <= 12
            and stop_reason not in ("roster_empty", "error", "entry_not_found",
                                    "list_not_found", "no_frame"))
        steps["friend"] = {
            "ok": friend_ok, "summary": run_summary, "roster_before": roster_before,
            "roster_after": roster_after, "total_friends_observed": total_observed,
            "visits": visits, "harvested": harvested, "stop_reason": stop_reason,
            "own_garden_after": home_delta_ok, "elapsed_sec": round(time.time() - t0, 1),
            "logs_recent": harvest_logs[:3], "daily": daily_rows[:2],
            "diag_lines": [ln[:200] for ln in report["logs"]
                           if "[好友采集]" in ln or "列表" in ln or "建库" in ln][-12:],
        }
        if not friend_ok:
            fail("friend", json.dumps(steps["friend"], ensure_ascii=False)[:500])

        # ================================================================ 2) 地块弹窗花名 + 孪生
        centers: list[tuple[int, int]] = []
        blueprint_files = sorted(glob.glob(args.blueprint_glob))
        if blueprint_files:
            try:
                raw_bp = json.loads(Path(blueprint_files[0]).read_text(encoding="utf-8"))
                for cell in raw_bp.get("cells") or []:
                    center = cell.get("center") or []
                    if len(center) == 2 and cell.get("state") != "locked":
                        centers.append((int(center[0]), int(center[1])))
            except Exception as exc:  # noqa: BLE001
                report["blueprint_error"] = f"{type(exc).__name__}: {exc}"
        if len(centers) < 20:
            fill = [(520, 1038), (610, 1080), (700, 1122), (790, 1164),
                    (430, 1080), (520, 1122), (610, 1164), (700, 1206),
                    (340, 1122), (430, 1164), (520, 1206), (610, 1248),
                    (250, 1164), (340, 1206), (430, 1248), (520, 1290),
                    (160, 1206), (250, 1248), (340, 1290), (430, 1332)]
            centers = fill
        popup_results: list[dict] = []
        popup_accepted: dict = {}
        base_frame = capture(device)
        for plot_idx in (0, 9, 19):
            # 蓝图地块中心为 852×1920 虚拟坐标 → 设备物理像素
            px = _map_point_lite(centers[plot_idx], (852, 1920), (int(size[0]), int(size[1])))
            device.click(px[0], px[1])
            time.sleep(1.2)
            popup_frame = capture(device)
            read = plot_popup.read_popup_crop_name(device, popup_frame) if popup_frame is not None else {}
            popup_results.append({"plot_no": plot_idx + 1, "click": list(px),
                                  "read": {k: read.get(k) for k in (
                                      "accepted", "reason", "text", "confidence", "name",
                                      "crop_code", "score", "exact")}})
            if read.get("accepted") and not popup_accepted:
                popup_accepted = read
            # 关闭气泡：点击天空空白区域（不退出元服务），确认画面回到花园帧
            device.click(int(size[0] * 0.5), int(size[1] * 0.15))
            time.sleep(0.8)
            after = capture(device)
            if after is not None and frame_delta(after, popup_frame) < 3.0:
                device.click(int(size[0] * 0.5), int(size[1] * 0.15))
                time.sleep(0.8)
                after = capture(device)
            base_frame = after if after is not None else base_frame
        popup_ok = bool(popup_accepted.get("crop_code"))
        popup_code = str(popup_accepted.get("crop_code") or "")
        reconcile_res: dict = {}
        scan_res: dict = {}
        if popup_code:
            digital_twin.ensure_crop_unlocked(popup_code, source="地块弹窗", now=db.now())
            reconcile_res = digital_twin.reconcile_batch_replant(
                uid, seed_items, mature_at=int(time.time()) + 3600, now=db.now(),
                dirty_reason="manual_batch_replant", popup_crop=popup_accepted) or {}
            scan_res = digital_twin.reconcile_plot_scan(
                uid, [{"plot_no": 1, "state": "growing", "crop_code": "C01",
                       "mature_at": int(time.time()) + 3600, "popup_crop": popup_accepted}],
                now=db.now(), dirty_reason="plot_drift_popup") or {}
        twin_rows = db.q(
            "SELECT plot_no, state, crop_code, mature_at FROM plot_twin_state"
            " WHERE user_id = ? AND plot_no <= 20 ORDER BY plot_no", (uid,))
        twin_codes = sorted({str(r["crop_code"]) for r in twin_rows})
        c12 = db.q1("SELECT is_unlocked, current_tier, harvested_qty, stock_qty, grow_minutes"
                    " FROM crop_catalog WHERE crop_code = 'C12'") or {}
        snap = planting_policy.recompute_strategy_after_crop_change(
            uid, trigger="plot_popup", now=db.now()) or {}
        fast_rank = [{"crop_code": r.get("crop_code"), "name": r.get("name"),
                      "total_minutes": r.get("total_minutes")}
                     for r in (snap.get("fast_rank") or [])]
        fast_plan = next((p for p in (snap.get("plans") or [])
                          if p.get("key") == "fast_leveling"), {})
        popup_sync_ok = bool(twin_codes == [popup_code] and len(twin_rows) == 20
                             and popup_code in ("C01", "C02", "C03", "C04", "C05", "C06",
                                                "C07", "C08", "C09", "C10", "C11", "C12"))
        steps["popup_twin"] = {
            "ok": bool(popup_ok and reconcile_res.get("popup_applied") and popup_sync_ok),
            "popups": popup_results,
            "popup_code": popup_code,
            "popup_name": popup_accepted.get("name"),
            "reconcile": {k: reconcile_res.get(k) for k in (
                "total", "crop_code", "crop_updates", "popup_crop_code", "popup_applied",
                "popup_diagnostics")},
            "plot_scan": {k: scan_res.get(k) for k in (
                "total", "crop_codes", "crop_updates", "popup_diagnostics")},
            "twin_codes": twin_codes, "twin_rows": len(twin_rows),
            "c12": {"is_unlocked": c12.get("is_unlocked"),
                    "current_tier": c12.get("current_tier"),
                    "harvested_qty": c12.get("harvested_qty"),
                    "grow_minutes": c12.get("grow_minutes")},
            "fast_rank": fast_rank,
            "fast_leveling_primary": fast_plan.get("primary_crop_code"),
            "popup_sync_ok": popup_sync_ok,
        }
        if not steps["popup_twin"]["ok"]:
            fail("popup_twin", json.dumps(steps["popup_twin"], ensure_ascii=False)[:600])

        # ================================================================ 3) 背包动态扫描
        bp_logs: list[str] = []
        try:
            garden_pil = device.screenshot("verify23b_bp_garden")
        except Exception as exc:  # noqa: BLE001
            garden_pil = None
            log(f"背包前截图失败：{type(exc).__name__}: {exc}")

        class _DevEngine:
            # game_profile._engine_click 传入 852×1920 虚拟坐标，需换算到设备物理像素
            def _physical(self, point):
                size = fcr.physical_screen_size(device)
                return _map_point_lite((int(point[0]), int(point[1])),
                                       (852, 1920), size)

            def _screenshot(self):
                return device.screenshot("verify23b_bp")

            def _click(self, point):
                x, y = self._physical(point)
                device.click(int(x), int(y))

            def _swipe(self, start, end):
                p1 = self._physical(start)
                p2 = self._physical(end)
                device._input("swipe", str(p1[0]), str(p1[1]),
                              str(p2[0]), str(p2[1]), "600")

        bp_runner = SimpleNamespace(owner_user_id=uid, device=device,
                                    log=bp_logs.append, wait=lambda s: time.sleep(min(float(s), 2.0)))
        bp_engine = _DevEngine()
        bp_engine.runner = bp_runner
        bp_result = (bp.collect_if_due(bp_engine, garden_pil, now=db.now(), force=True) or {}) \
            if garden_pil is not None else {}
        slot_diag = bp_result.get("slot_diag") or []
        accepted_slots = [d for d in slot_diag if d.get("accepted")]
        rejected_slots = [d for d in slot_diag if not d.get("accepted")]
        misread = [d for d in accepted_slots
                   if float(d.get("confidence") or 0.0) < 0.85
                   or not str(d.get("crop_code") or "")
                   or d.get("qty") is None]
        c12_stock = db.q1("SELECT is_unlocked, stock_qty FROM crop_catalog"
                          " WHERE crop_code = 'C12'") or {}
        bp_strategy = planting_policy.recompute_strategy_after_crop_change(
            uid, trigger="backpack_unlock", now=db.now()) or {}
        bp_state = planting_policy.policy_state(uid, now=db.now()) or {}
        unlocked_codes = [c["crop_code"] for c in bp_state.get("available_crops") or []]
        locked_codes = [c["crop_code"] for c in bp_state.get("locked_crops") or []]
        unlock_logged = any("新解锁作物自动入库" in ln and "C12" in ln for ln in bp_logs)
        recompute_logged = any("策略已立即重算" in ln for ln in bp_logs)
        bp_ok = bool(
            bp_result.get("collected") is True and bp_result.get("returned_home") is True
            and len(slot_diag) >= 16 and not misread
            and any(d.get("slot") == 12 and d.get("accepted") and int(d.get("qty") or 0) > 0
                    for d in slot_diag)
            and "C12" in (bp_result.get("newly_unlocked") or [])
            and int(c12_stock.get("is_unlocked") or 0) == 1
            and int(c12_stock.get("stock_qty") or 0) > 0
            and unlock_logged and recompute_logged
            and "C12" in unlocked_codes and "C12" not in locked_codes)
        steps["backpack"] = {
            "ok": bp_ok, "collected": bp_result.get("collected"),
            "returned_home": bp_result.get("returned_home"),
            "stocks": bp_result.get("stocks"),
            "newly_unlocked": bp_result.get("newly_unlocked"),
            "summary": bp_result.get("summary"),
            "slot_diag": slot_diag,
            "accepted_count": len(accepted_slots),
            "rejected_count": len(rejected_slots),
            "misread": misread,
            "c12_stock": {"is_unlocked": c12_stock.get("is_unlocked"),
                          "stock_qty": c12_stock.get("stock_qty")},
            "bp_logs": [ln[:220] for ln in bp_logs if "[背包]" in ln][-8:],
            "unlock_logged": unlock_logged, "recompute_logged": recompute_logged,
            "strategy_fast_rank": bp_strategy.get("fast_rank"),
            "unlocked_codes": unlocked_codes, "locked_codes": locked_codes,
        }
        if not bp_ok:
            fail("backpack", json.dumps(steps["backpack"], ensure_ascii=False)[:600])

        # 收尾：回到自家花园 → 关闭鸿蒙星空并熄屏，模拟等待态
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
    brief = {k: report.get(k) for k in ("ok", "errors", "uid")}
    brief["steps"] = {
        name: {k: v for k, v in step.items()
               if k in ("ok", "summary", "roster_after", "total_friends_observed",
                        "visits", "harvested", "stop_reason", "own_garden_after",
                        "popup_code", "popup_name", "twin_codes", "fast_rank",
                        "fast_leveling_primary", "newly_unlocked", "summary",
                        "accepted_count", "rejected_count", "misread", "c12_stock")}
        for name, step in (report.get("steps") or {}).items()
    }
    print("__REPORT__" + json.dumps(brief, ensure_ascii=False, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
