#!/usr/bin/env python3
"""Gate 23D 方式 A 真机 hdc 实测脚本（临时独立 DB，零生产数据写入）。

验证「好友资料库深度补全 · 底部卡片条连续扫库」：
  · 生产入口 friend_collect_runner.run_once 跑 1 轮；
  · 列表建库分页后仅点击 1 次「拜访」进入好友花园 → 园内底部卡片条连续切换 +
    资料卡 RapidOCR 落库（>= 3 位好友，目标 profile_build_limit）；
  · 扫库窗口（日志「连续扫库开始」→「连续扫库结束」）内：
      回家点击 = 1、好友入口重开列表点击 = 0、列表翻页滑动 = 0、底条卡片点击 >= 3；
  · 资料库写入真实 star_id 行 >= 3；最终安全回到自家花园（is_garden_frame）；
  · 记录扫库耗时并与旧逐人回家基线（--old-baseline-sec，默认 27.0 秒/人）对比。

用法（VPS sfa-web 容器内，/data/verify23c 为临时代码副本）：
  python /data/verify23c/scripts/verify_gate23d_enrich_live.py --repo /data/verify23c \
      --address 127.0.0.1:10002 --hdc /opt/hdc/hdc --ocr /usr/bin/tesseract \
      --profile-build-limit 6 --budget-seconds 300
临时截图仅存内存，不落盘；临时目录在结束时删除，不纳入版本库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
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
    ap.add_argument("--json-out", default="")
    ap.add_argument("--profile-build-limit", type=int, default=6)
    ap.add_argument("--max-visits", type=int, default=1)
    ap.add_argument("--budget-seconds", type=float, default=300.0)
    ap.add_argument("--old-baseline-sec", type=float, default=27.0)
    args = ap.parse_args()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(args.repo).resolve()))
    tmp = Path(tempfile.mkdtemp(prefix="sfa_verify23d_"))
    os.environ.update({
        "SFA_DATA_DIR": str(tmp), "SFA_DB": str(tmp / "sfa.db"),
        "SFA_SECRET_KEY": "local-verify-only",
        "SFA_COOKIE_SECURE": "0", "SFA_ENFORCE_ORIGIN": "0",
        "SFA_PLUGIN_ALLOW_ANY": "1", "SFA_HDC": args.hdc,
        "SFA_OCR_ENGINE": "rapidocr", "PYTHONDONTWRITEBYTECODE": "1",
    })
    report: dict = {"steps": {}, "errors": [], "logs": [], "events": []}
    events: list[list] = report["events"]

    def log(text: str) -> None:
        line = str(text).replace("\n", " ")[:400]
        events.append([round(time.time(), 2), "log", line])
        report["logs"].append(line)
        if len(report["logs"]) > 1200:
            report["logs"] = report["logs"][-1200:]
        if any(key in line for key in (
                "[好友采集]", "连续扫库", "FAIL", "订单", "冷启动")):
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
    from sfa_web.services import friend_collect as fc
    from sfa_web.services import friend_collect_runner as fcr
    from sfa_web.services import friend_roster

    stamp = db.now()
    ver = config.get().disclaimer_version
    uid = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES ('gate23d-verify@example.com','user',0,'active','G23D核验',?,?,?,'','any','',?)",
        (ver, stamp, stamp, stamp)))
    report["uid"] = uid
    fc.update_config(uid, {
        "enabled": True, "schedule_mode": "always", "record_friend_profile": True,
        "share_friend_to_plaza": False, "daily_cap": 200,
        "max_visits_per_run": max(1, int(args.max_visits)),
        "max_harvest_per_friend": 0, "click_interval_ms": 250,
        "profile_build_limit": max(5, min(100, int(args.profile_build_limit))),
        "profile_refresh_days": 7, "bottom_bar_max_pages": 8,
    })
    report["config"] = {k: fc.get_config(uid).get(k) for k in (
        "record_friend_profile", "profile_build_limit", "profile_refresh_days",
        "max_visits_per_run", "bottom_bar_max_pages")}

    main_logs: list[str] = []

    def device_log(text: str) -> None:
        main_logs.append(str(text)[:240])

    def capture(device: Device) -> np.ndarray | None:
        try:
            img = device.screenshot("verify23d")
        except Exception as exc:  # noqa: BLE001
            log(f"截图失败：{type(exc).__name__}: {exc}")
            return None
        rgb = np.asarray(img.convert("RGB"))
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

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
                raise SystemExit(3) from exc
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
        # Gate 23D P0：启动好友采集前最后确认前台仍是鸿蒙星空
        require_star("启动好友采集前")

        class _TraceEngine(fcr._DirectEngine):
            """记录每个点击/滑动/返回事件（630×1422 参考系），用于扫库窗口内行为断言。"""

            def _click(self, point):
                events.append([round(time.time(), 2), "click", int(point[0]), int(point[1])])
                super()._click(point)

            def _swipe(self, start, end):
                events.append([round(time.time(), 2), "swipe", int(start[0]), int(start[1]),
                               int(end[0]), int(end[1])])
                super()._swipe(start, end)

            def _back(self):
                events.append([round(time.time(), 2), "back"])
                super()._back()

        t0 = time.time()
        run_summary: dict = {}
        try:
            run_summary = fcr.run_once(
                uid, _TraceEngine(device), device, mode="direct",
                time_budget_seconds=float(args.budget_seconds), log=log) or {}
        except Exception as exc:  # noqa: BLE001
            fail("friend_run_once", f"{type(exc).__name__}: {exc}")

        own_after = False
        home630 = _f630()
        if home630 is not None:
            try:
                own_after = bool(probe_h._is_own_garden(home630))
            except Exception:  # noqa: BLE001
                own_after = False
        report["home_frame_raw"] = home630 is not None

        # ---------- 扫库窗口事件分析（日志「连续扫库开始」→「连续扫库结束：补全」）
        home_anchor = fh._px_point(fh.HOME_BUTTON_ANCHOR)
        entry_anchor = fh._px_point(fh.FRIEND_ENTRY_ANCHOR)
        bar_y = fh._px_point((0.5, fh.BOTTOM_BAR_CARD_Y))[1]
        card_xs = [fh._px_point((nx, fh.BOTTOM_BAR_CARD_Y))[0] for nx in fh.BOTTOM_BAR_CARD_XS]
        start_idx = end_idx = None
        for i, ev in enumerate(events):
            if ev[1] != "log":
                continue
            if "深度补全连续扫库开始" in ev[2] and start_idx is None:
                start_idx = i
            if "连续扫库结束：补全" in ev[2] and start_idx is not None:
                end_idx = i
                break
        window = events[start_idx:end_idx + 1] if (start_idx is not None and end_idx is not None) else []
        win_home = win_entry = win_card = win_bar_swipe = win_list_swipe = win_back = 0
        for ev in window:
            if ev[1] == "click":
                x, y = ev[2], ev[3]
                if abs(x - home_anchor[0]) <= 8 and abs(y - home_anchor[1]) <= 8:
                    win_home += 1
                if abs(x - entry_anchor[0]) <= 10 and abs(y - entry_anchor[1]) <= 10:
                    win_entry += 1
                if abs(y - bar_y) <= 18 and any(abs(x - sx) <= 16 for sx in card_xs):
                    win_card += 1
            elif ev[1] == "swipe":
                x1, y1, x2, y2 = ev[2], ev[3], ev[4], ev[5]
                if abs(y1 - bar_y) <= 18 and abs(y2 - bar_y) <= 18 and x1 > x2:
                    win_bar_swipe += 1
                elif abs(x1 - 315) <= 40 and abs(x2 - 315) <= 40:
                    win_list_swipe += 1
            elif ev[1] == "back":
                win_back += 1
        sweep_logs = [ln for ln in (ev[2] for ev in window if ev[1] == "log")
                      if "连续扫库" in ln or "已记录好友" in ln]
        summary_line = next((ln for ln in sweep_logs if "连续扫库结束：补全" in ln), "")

        m_prof = re.search(r"补全 (\d+) 人", summary_line)
        m_skip = re.search(r"去重跳过 (\d+) 人", summary_line)
        m_fail = re.search(r"未识别 (\d+) 人", summary_line)
        m_card = re.search(r"点击底条卡片 (\d+) 次", summary_line)
        m_swp = re.search(r"左滑翻页 (\d+) 次", summary_line)
        m_el = re.search(r"耗时 ([0-9.]+) 秒", summary_line)
        m_home = re.search(r"回家点击 (\d+) 次", summary_line)
        sweep = {
            "window_found": bool(window),
            "profiled": int(m_prof.group(1)) if m_prof else 0,
            "skipped": int(m_skip.group(1)) if m_skip else 0,
            "failed": int(m_fail.group(1)) if m_fail else 0,
            "card_clicks_log": int(m_card.group(1)) if m_card else 0,
            "bar_swipes_log": int(m_swp.group(1)) if m_swp else 0,
            "elapsed_sec": float(m_el.group(1)) if m_el else 0.0,
            "home_clicks_log": int(m_home.group(1)) if m_home else 0,
            "window_home_clicks": win_home,
            "window_entry_clicks": win_entry,
            "window_card_clicks": win_card,
            "window_bar_swipes": win_bar_swipe,
            "window_list_swipes": win_list_swipe,
            "window_backs": win_back,
            "summary_line": summary_line,
        }
        # 耗时口径：按本次扫库实际处理的好友数（补全 + 去重跳过 + 未识别）分摊，
        # 与旧「逐人回家重开列表」每处理 1 位好友的耗时（--old-baseline-sec，默认 27 秒）对比。
        processed = sweep["profiled"] + sweep["skipped"] + sweep["failed"]
        if processed > 0:
            sweep["sec_per_friend"] = round(sweep["elapsed_sec"] / processed, 1)
            sweep["processed"] = processed
            sweep["vs_old_baseline"] = round(
                args.old_baseline_sec / max(0.1, sweep["sec_per_friend"]), 2)

        # ---------- 资料库落库核对
        roster_total = friend_roster.roster_count(uid)
        rows = db.q(
            "SELECT star_id, nickname, star_level, planet_count, flower_count, energy_count,"
            " last_profiled_at, star_domain FROM user_friend_roster WHERE user_id = ?"
            " ORDER BY last_profiled_at DESC, id ASC", (uid,))
        profiled_rows = [dict(r) for r in rows
                         if str(r.get("star_id") or "") and not str(r.get("star_id")).startswith("list:")
                         and int(r.get("last_profiled_at") or 0) > 0]
        total_observed = int(fc.get_config(uid).get("total_friends_observed") or 0)
        list_written = any("列表建库写入" in ln for ln in report["logs"])

        sweep_ok = bool(
            sweep["window_found"] and sweep["profiled"] >= 3
            and sweep["window_home_clicks"] == 1 and sweep["home_clicks_log"] == 1
            and sweep["window_entry_clicks"] == 0 and sweep["window_list_swipes"] == 0
            and sweep["window_card_clicks"] >= 4
            and sweep["window_card_clicks"] == sweep["card_clicks_log"]
            and sweep["window_bar_swipes"] == sweep["bar_swipes_log"])
        friend_ok = bool(
            run_summary.get("ok") is True and list_written
            and len(profiled_rows) >= 3 and roster_total >= len(profiled_rows)
            and own_after)
        speed_ok = bool(sweep.get("sec_per_friend", 999) < args.old_baseline_sec * 0.85)
        steps["enrich"] = {
            "ok": bool(sweep_ok and friend_ok and speed_ok),
            "sweep_ok": sweep_ok, "friend_ok": friend_ok, "speed_ok": speed_ok,
            "summary": run_summary,
            "roster_total": roster_total,
            "profiled_rows": len(profiled_rows),
            "profiled_sample": [{"star_id": r["star_id"], "nickname": r["nickname"],
                                 "star_domain": r.get("star_domain")}
                                for r in profiled_rows[:8]],
            "total_friends_observed": total_observed,
            "list_written_log": list_written,
            "own_garden_after": own_after,
            "elapsed_run_sec": round(time.time() - t0, 1),
            "sweep": sweep,
            "sweep_logs": [ln[:200] for ln in sweep_logs][-20:],
        }
        log(f"扫库窗口断言：profiled={sweep['profiled']} home={win_home} entry={win_entry} "
            f"list_swipe={win_list_swipe} card={win_card} bar_swipe={win_bar_swipe} "
            f"elapsed={sweep['elapsed_sec']}s")
        if not steps["enrich"]["ok"]:
            fail("enrich", json.dumps(
                {k: v for k, v in steps["enrich"].items()
                 if k not in ("sweep_logs", "profiled_sample")}, ensure_ascii=False)[:700])
        else:
            log(f"Gate 23D 真机通过：连续补全 {sweep['profiled']} 位好友（处理 {processed} 人），"
                f"仅 1 次回家、0 次重开列表，平均 {sweep.get('sec_per_friend')} 秒/人"
                f"（旧基线 {args.old_baseline_sec} 秒/人）。")

        if not own_after:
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
    brief = {k: report.get(k) for k in ("ok", "errors", "uid", "config")}
    enrich = (report.get("steps") or {}).get("enrich") or {}
    brief["enrich"] = {k: v for k, v in enrich.items()
                       if k not in ("sweep_logs", "profiled_sample")}
    print("__REPORT__" + json.dumps(brief, ensure_ascii=False, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
