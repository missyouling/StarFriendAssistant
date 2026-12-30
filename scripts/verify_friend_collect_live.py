#!/usr/bin/env python3
"""Gate 22A-v3 方式 A 真机 hdc 实测脚本（默认 dry-run 零配额消耗）。

用法：
  python scripts/verify_friend_collect_live.py --dry-run --address 127.0.0.1:10002
  python scripts/verify_friend_collect_live.py --max-friends 1 --address 127.0.0.1:10002
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from PIL import Image


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="/verify")
    ap.add_argument("--address", default="127.0.0.1:10002")
    ap.add_argument("--hdc", default="/usr/local/bin/hdc")
    ap.add_argument("--ocr", default="/usr/bin/tesseract")
    ap.add_argument("--shots", default="")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--dry-run", action="store_true", default=False)
    ap.add_argument("--max-friends", type=int, default=0)
    ap.add_argument("--skip-launch", action="store_true", default=False)
    args = ap.parse_args()
    sys.path.insert(0, str(Path(args.repo).resolve()))
    tmp = Path(tempfile.mkdtemp(prefix="sfa_live_verify_"))
    os.environ.update({"SFA_DATA_DIR": str(tmp), "SFA_DB": str(tmp / "sfa.db"),
                       "SFA_SECRET_KEY": "live-verify-secret", "SFA_COOKIE_SECURE": "0",
                       "SFA_ENFORCE_ORIGIN": "0", "SFA_PLUGIN_ALLOW_ANY": "1"})
    shots = Path(args.shots) if args.shots else (tmp / "shots")
    shots.mkdir(parents=True, exist_ok=True)
    report = {"dry_run": bool(args.dry_run or args.max_friends <= 0),
              "max_friends": int(args.max_friends), "steps": {}, "errors": [], "logs": []}

    def log(text: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {text}"
        report["logs"].append(line)
        print(line, flush=True)

    def fail(name: str, msg: str) -> None:
        report["errors"].append({"step": name, "message": msg})
        report["steps"].setdefault(name, {})["ok"] = False
        report["steps"][name]["error"] = msg
        log(f"FAIL {name}: {msg}")

    from sfa_web import config, db

    config.configure()
    db.init()
    from sfa_web.adapter.device import STAR_BUNDLE, Device
    from sfa_web.adapter.power import PowerManager
    from sfa_web.farm_core import friend_harvest as fh
    from sfa_web.farm_core.page_positions import map_point
    from sfa_web.services import friend_collect as fc
    from sfa_web.services import game_profile
    from sfa_web.services.friend_collect_runner import _DirectEngine, physical_screen_size

    stamp = db.now()
    ver = config.get().disclaimer_version
    uid = int(db.ex(
        "INSERT INTO users(email, role, is_initial_admin, status, nickname,"
        " disclaimer_version, disclaimer_at, disclaimer_accepted_at, active_channel,"
        " allowed_channel, password_hash, created_at)"
        " VALUES ('live-verify@example.com','user',0,'active','真机核验',?,?,?,'','any','',?)",
        (ver, stamp, stamp, stamp)))
    fc.update_config(uid, {"enabled": True, "schedule_mode": "always",
                           "record_friend_profile": True, "daily_cap": 200,
                           "max_visits_per_run": max(1, args.max_friends or 1),
                           "max_harvest_per_friend": 0,
                           "click_interval_ms": 250})
    device = Device(args.hdc, args.ocr, address=args.address,
                    data_dir=tmp / "device", log=log, user_id=uid)
    power = PowerManager(device, log)
    # FriendHarvester 约定 runner.device 为 Device 对象（真实 Runner 同构包装）
    h_runner = SimpleNamespace(device=device, wait=time.sleep, log=log)
    harvester = fh.FriendHarvester(_DirectEngine(device), h_runner, uid,
                                   config=fc.get_config(uid), log=log,
                                   should_stop=lambda: False)
    steps = report["steps"]

    class _GpAdapter:
        def _screenshot(self):
            return device.screenshot("gp")

        def _click(self, point):
            physical = map_point((int(point[0]), int(point[1])), (852, 1920),
                                 physical_screen_size(device))
            device.click(physical[0], physical[1])

    gp_adapter = _GpAdapter()

    def shot(name: str = "") -> np.ndarray | None:
        try:
            img = device.screenshot("live")
        except Exception as exc:  # noqa: BLE001
            log(f"截图失败：{type(exc).__name__}: {exc}")
            return None
        rgb = np.asarray(img.convert("RGB"))
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        # 与 FriendHarvester._screenshot 一致：保留原始分辨率帧供 OCR，返回 630 参考帧
        harvester._last_source_frame = bgr.copy()
        if bgr.shape[1] != fh.FRIEND_SIZE[0] or bgr.shape[0] != fh.FRIEND_SIZE[1]:
            bgr = cv2.resize(bgr, fh.FRIEND_SIZE, interpolation=cv2.INTER_AREA)
        if name:
            cv2.imwrite(str(shots / f"{name}.jpg"), bgr)
        return bgr

    def soil_score(img: np.ndarray | None) -> int:
        if img is None:
            return 0
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        board = hsv[int(img.shape[0] * 0.25):int(img.shape[0] * 0.80), :]
        mask = ((board[:, :, 0] >= 5) & (board[:, :, 0] <= 32)
                & (board[:, :, 1] >= 50) & (board[:, :, 2] >= 30))
        return int(mask.sum())

    try:
        device.connect()
        log(f"设备已连接 {args.address} 尺寸={getattr(device, 'screen_size', None)}")
        steps["connect"] = {"ok": True, "screen_size": getattr(device, "screen_size", None)}
        # 0) 冷启动：唤醒解锁 → 拉起星空 → 土壤像素等稳（无 VLM）
        power.wake_and_unlock(star_bundle="" if args.skip_launch else STAR_BUNDLE)
        rounds = 0
        if not args.skip_launch:
            time.sleep(1.0)
            frame = shot("00_after_launch")
            score = soil_score(frame)
            while rounds < 3 and score == 0:
                rounds += 1
                log(f"冷启动土壤像素 0，等 3 秒重截（{rounds}/3）")
                time.sleep(3.0)
                frame = shot(f"00_launch_wait_{rounds}")
                score = soil_score(frame)
            steps["cold_start"] = {"ok": score > 0, "soil_pixels": score,
                                   "wait_rounds": rounds, "vlm_called": False}
            if score <= 0:
                fail("cold_start", "9 秒内未检出土壤画面")
        else:
            steps["cold_start"] = {"ok": True, "skipped": True}
        # 1) 定位好友入口 → 打开列表（若当前停在好友列表先点 × 关闭）
        frame = shot("01_own_garden")
        if frame is not None and harvester._is_list(frame):
            harvester._click(fh._px_point((fh.LIST_CLOSE_ANCHOR[0], fh.LIST_CLOSE_ANCHOR[1])))
            harvester._wait(0.9)
            frame = shot("01_own_garden_after_close")
        for rec in range(3):
            if frame is None or harvester.locate_friend_entry(frame)["found"]:
                break
            if harvester._is_list(frame):
                log("检测到残留好友列表，点击右上角 × 关闭")
                harvester._click(fh._px_point(fh.LIST_CLOSE_ANCHOR))
                harvester._wait(0.9)
            elif harvester._read_prune_quota(frame) is not None:
                log("检测到残留好友花园，返回并按回家按钮")
                device._input("keyEvent", "Back")
                harvester._wait(0.8)
                harvester._click(fh._px_point(fh.HOME_BUTTON_ANCHOR))
                harvester._wait(1.0)
            else:
                log(f"当前不在自家花园，发送返回键恢复（{rec + 1}/3）")
                device._input("keyEvent", "Back")
                harvester._wait(1.0)
            frame = shot(f"01_own_garden_recover_{rec + 1}")
        locate = harvester.locate_friend_entry(frame) if frame is not None else {"found": False,
                                                                                  "center": (0, 0),
                                                                                  "method": "none"}
        if not locate["found"]:
            power.wake_and_unlock(star_bundle=STAR_BUNDLE)
            time.sleep(3.0)
            frame = shot("01_own_garden_retry")
            if frame is not None:
                locate = harvester.locate_friend_entry(frame)
        steps["entry"] = {"ok": bool(locate["found"]), "method": locate.get("method"),
                          "center": list(locate.get("center") or ())}
        if not locate["found"]:
            fail("open_friend_list", "未确认「好友」入口")
            raise RuntimeError("entry_not_found")
        harvester._click(locate["center"])
        harvester._wait(fh.FRIEND_ENTRY_SETTLE_SECONDS)
        list_frame = shot("02_friend_list")
        if list_frame is None or not harvester._is_list(list_frame):
            fail("open_friend_list", "点击入口后未确认好友列表")
            raise RuntimeError("list_not_found")
        total = harvester._read_friend_total(list_frame)
        rows = harvester._scan_list_rows(list_frame)
        steps["read_list"] = {"ok": total is not None,
                              "friend_total": total,
                              "buttons": len(harvester._find_list_visit_buttons(list_frame)),
                              "rows": rows[:8]}
        if total is None:
            fail("read_list", "未能读取好友数量")
        if not rows:
            fail("read_list", "未解析出好友行")
        # 2) 列表下滑 2 页
        seen = {str(r.get("nickname") or "") for r in rows if r.get("nickname")}
        pages = [{"page": 1, "rows": len(rows), "sample": sorted(seen)[:5]}]
        prev = list_frame
        current_rows = rows
        for page in (2, 3):
            harvester._swipe_list()
            harvester._wait(0.8)
            nxt = shot(f"03_list_page_{page}")
            if nxt is None:
                break
            delta = harvester._frame_delta(nxt, prev)
            prow = harvester._scan_list_rows(nxt)
            fresh = [r.get("nickname") for r in prow
                     if r.get("nickname") and r.get("nickname") not in seen]
            seen.update(str(x) for x in fresh if x)
            pages.append({"page": page, "delta": round(float(delta), 1),
                          "rows": len(prow), "new_names": fresh[:5]})
            current_rows = prow
            if delta < 2.0:
                break
            prev = nxt
        steps["list_scroll"] = {"ok": any(p.get("new_names") for p in pages[1:]),
                                "pages": pages}
        # 3) 进入 1 位当前页完整可见的好友 → 修剪次数/主题/花种 → 头像资料弹窗 → 关闭
        fresh_rows = harvester._scan_list_rows(prev) if prev is not None else current_rows
        visible = [r for r in fresh_rows if r.get("visit_center")
                   and 0.44 <= r["visit_center"][1] / float(fh.FRIEND_SIZE[1]) <= 0.88]
        target = visible[0] if visible else None
        if target:
            harvester._click(target["visit_center"])
            harvester._wait(0.9)
            gf = shot("04_friend_garden")
            if gf is not None:
                quota = harvester._read_prune_quota(gf)
                hits = fh.find_instances(gf, harvester._template("large_scissors"),
                                         region=fh.SCISSORS_REGION, threshold=0.84, max_count=8) + \
                    fh.find_instances(gf, harvester._template("small_scissors"),
                                      region=fh.SCISSORS_REGION, threshold=0.84, max_count=12)
                steps["garden_scan"] = {"ok": True,
                                        "friend_name": target.get("nickname"),
                                        "prune_quota": list(quota) if quota else None,
                                        "theme": fh.classify_garden_theme(gf),
                                        "scissors_hits": len(hits),
                                        "purity": fh.evaluate_frame_purity(gf, hits)}
                try:
                    fields = game_profile.capture_profile_card(
                        gp_adapter, h_runner,
                        Image.fromarray(cv2.cvtColor(gf, cv2.COLOR_BGR2RGB)))
                    steps["profile_card"] = {
                        "ok": bool(fields),
                        "fields": {k: fields.get(k) for k in (
                            "star_id", "game_nickname", "explored_days", "planets_count",
                            "total_flowers", "badges_count", "total_energy", "points",
                            "active_badge")} if fields else {}}
                except Exception as exc:  # noqa: BLE001
                    steps["profile_card"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                after_popup = shot("05_after_profile_popup")
                if after_popup is not None and gf is not None:
                    steps["profile_card"]["closed_ok"] = bool(
                        harvester._frame_delta(after_popup, gf) <= 14.0)
                if not steps["profile_card"]["ok"]:
                    fail("profile_card", str(steps["profile_card"].get("error") or "no fields"))
            else:
                fail("garden_scan", "未能截取好友花园画面")
        else:
            fail("garden_scan", "无可用拜访按钮")
        # 4) 底部好友条切人 ≥2 + 左滑 1 次（以花园帧差≥8 判定真实切换；昵称 OCR 仅作展示）
        switches: list[dict] = []
        cards: list[str] = []
        cur_garden = shot("05b_before_bottom")
        for idx, nx in enumerate(fh.BOTTOM_BAR_CARD_XS):
            harvester._click(fh._px_point((nx, fh.BOTTOM_BAR_CARD_Y)))
            harvester._wait(0.9)
            f = shot(f"06_bottom_card_{idx}")
            if f is None or harvester._is_own_garden(f):
                continue
            delta = harvester._frame_delta(f, cur_garden) if cur_garden is not None else 0.0
            nm = fh.parse_friend_name(harvester._ocr(f, (20, 95, 300, 230), "friend_bar_name")) \
                or fh.parse_friend_name(harvester._ocr_white_mask(
                    f, (20, 95, 300, 230), "friend_bar_name_mask")) or f"card{idx}"
            cards.append(nm)
            if float(delta) >= 8.0:
                quota = harvester._read_prune_quota(f)
                switches.append({"slot": nx, "name": nm, "delta": round(float(delta), 1),
                                 "prune_quota": list(quota) if quota else None})
                cur_garden = f
            if len(switches) >= 2:
                break
        before = shot("07_bottom_before_swipe")
        harvester._swipe_bottom_bar()
        harvester._wait(0.8)
        after = shot("07_bottom_after_swipe")
        bdelta = harvester._frame_delta(after, before) if (
            before is not None and after is not None) else -1.0
        steps["bottom_bar"] = {"ok": len(switches) >= 2, "switches": switches,
                               "cards_seen": cards, "swipe_delta": round(float(bdelta), 1)}
        if len(switches) < 2:
            fail("bottom_bar", f"底条仅切换 {len(switches)} 位好友")
        # 5) 回家
        harvester._click(fh._px_point(fh.HOME_BUTTON_ANCHOR))
        harvester._wait(1.0)
        home = shot("08_home")
        home_ok = bool(home is not None and harvester._is_own_garden(home))
        if not home_ok:
            home_ok = bool(harvester._return_own_garden())
        steps["return_home"] = {"ok": home_ok}
        if not home_ok:
            fail("return_home", "点回家后未确认回到自家花园")
        # 6) 受控单好友实采（可选）
        if args.max_friends >= 1:
            harvest = {"ok": False}
            frame = shot("09_harvest_entry")
            loc = harvester.locate_friend_entry(frame) if frame is not None else {"found": False}
            if not loc["found"]:
                fail("controlled_harvest", "未找到好友入口")
            else:
                harvester._click(loc["center"])
                harvester._wait(fh.FRIEND_ENTRY_SETTLE_SECONDS)
                lf = shot("09_harvest_list")
                rows2 = harvester._scan_list_rows(lf) if lf is not None else []
                rows2 = [r for r in rows2 if r.get("visit_center")]
                rows2.sort(key=lambda r: (fh.domain_rank(r.get("domain") or ""),
                                          0 if r.get("has_scissors") else 1))
                for cand in rows2[:5]:
                    harvester._click(cand["visit_center"])
                    harvester._wait(0.9)
                    gf = shot("10_harvest_garden")
                    if gf is None:
                        continue
                    hits = fh.find_instances(gf, harvester._template("large_scissors"),
                                             region=fh.SCISSORS_REGION, threshold=0.84, max_count=8) + \
                        fh.find_instances(gf, harvester._template("small_scissors"),
                                          region=fh.SCISSORS_REGION, threshold=0.84, max_count=12)
                    purity = fh.evaluate_frame_purity(gf, hits)
                    if not purity.get("is_pure_garden") or not hits:
                        continue
                    before_q = harvester._read_prune_quota(gf)
                    harvester._analyze_garden(
                        gf, str(cand.get("nickname") or "好友"),
                        None, time.monotonic(), return_to_list=False)
                    after_frame = shot("11_harvest_after")
                    if after_frame is None:
                        after_frame = gf
                    after_q = harvester._read_prune_quota(after_frame)
                    big_gone = harvester._find_big_scissors_button(after_frame) is None
                    delta = (after_q[0] - before_q[0]) if (before_q and after_q) else None
                    harvested = harvester._visit_harvested
                    harvest = {"ok": bool(harvested > 0 and big_gone and delta == harvested),
                               "friend": cand.get("nickname"),
                               "quota_before": list(before_q) if before_q else None,
                               "quota_after": list(after_q) if after_q else None,
                               "quota_delta": delta, "harvested": harvested,
                               "big_scissors_gone": big_gone}
                    harvester._click(fh._px_point(fh.HOME_BUTTON_ANCHOR))
                    harvester._wait(1.0)
                    home2 = shot("12_home_after_harvest")
                    harvest["return_home"] = bool(
                        home2 is not None and harvester._is_own_garden(home2))
                    if not harvest["return_home"]:
                        harvest["return_home"] = bool(harvester._return_own_garden())
                    break
                if not harvest.get("ok"):
                    fail("controlled_harvest", f"受控实采未达标：{harvest}")
            steps["controlled_harvest"] = harvest
    except RuntimeError as exc:
        log(f"中止：{exc}")
        if str(exc) != "entry_not_found" and str(exc) != "list_not_found":
            report["errors"].append({"step": "abort", "message": str(exc)})
    except Exception as exc:  # noqa: BLE001
        report["errors"].append({"step": "exception", "message": f"{type(exc).__name__}: {exc}"})
        log(f"异常：{type(exc).__name__}: {exc}")
    finally:
        try:
            device.close()
        except Exception:  # noqa: BLE001
            pass
    report["ok"] = not report["errors"]
    out = json.dumps(report, ensure_ascii=False, indent=1)
    if args.json_out:
        Path(args.json_out).write_text(out, encoding="utf-8")
    if args.shots:
        Path(args.shots, "report.json").write_text(out, encoding="utf-8")
    print("__REPORT__" + json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
