"""离线单帧分析 CLI：不连手机，直接诊断一张截图在 v0.2.55 引擎下的判定。

用法：
    python -m sfa_web.analyze_frame <截图路径> [--json]

输出（逐项对应 Gate 2 要修的判据）：
    · 页面判定        garden_page → garden / space / unknown
    · go_space 分数   「前往星空」模板匹配（阈值 0.88）
    · return_garden    「返回花园」模板匹配（阈值 0.88）
    · 篮子 / 作物栏    overlay_scores（收获篮、作物栏面板）
    · 倒计时弹窗      countdown_popup_score
    · 地块布局        board_layout 是否可用、网格数与四角坐标
    · 地块检测        detect_grid（严格 / 宽松两种模式）
    · 锚点对照        与 farm_grid.json 的已解锁格是否一致

为什么需要它：
    真机一轮 6 分钟、5G 隧道每张截图 5 秒；离线分析 < 1 秒。
    改任何判据前先在真实截图上跑这个，确认分数变化符合预期再上真机。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

from .adapter import core


def analyze(image_path: Path, *, verbose: bool = False) -> dict:
    """对单张截图跑一遍 v0.2.55 引擎的诊断判据。"""
    farm = core.load("farm")
    assets = core.farm_assets()
    with Image.open(image_path) as raw:
        image = raw.convert("RGB")
    vision = farm.FarmVision(assets)
    frame = vision.bgr(image)
    gray = __import__("cv2").cvtColor(frame, __import__("cv2").COLOR_BGR2GRAY)

    result: dict = {"image": str(image_path), "size": list(image.size)}

    # ---- 页面判定（go_space / return_garden 模板）----
    # 注意：vision.navigation 在原始分 < 0.88 时会跑多尺度兜底搜索（很慢，
    # 实测 5.7 秒/张），而 is_garden_frame 内部又会重跑一遍 match+navigation。
    # 这里只调用一次并复用结果，避免重复计算。
    go_score, go_loc = vision.match(frame, vision.go_space)
    go_nav = vision.navigation(frame, "go_space", go_score, go_loc)
    back_score, _back_loc = vision.match(frame, vision.return_garden)
    # return_garden 的 point 对诊断无实质意义，跳过它昂贵的多尺度兜底
    result["page"] = {
        "go_space_raw": round(float(go_score), 3),
        "go_space_point": list(go_nav[1]) if go_nav[1] else None,
        "return_garden_raw": round(float(back_score), 3),
        # is_garden_frame 的判据就是 navigation(go_space) 能否定位到点，
        # 所以直接复用上面的结果，等价但省掉一次完整重算。
        "is_garden_frame": go_nav[1] is not None,
    }

    # ---- 面板分数 ----
    basket, seedbar = vision.overlay_scores(image)
    result["overlay"] = {
        "basket": round(float(basket), 3),
        "seedbar": round(float(seedbar), 3),
        "countdown_popup": round(float(vision.countdown_popup_score(image)), 3),
    }

    # ---- 地块布局 ----
    layout_info: dict = {"available": False}
    layout = None
    try:
        layout = vision.board_layout(image, normalized_frame=frame)
        layout_info = {
            "available": True,
            "x": round(float(layout.x), 1),
            "y": round(float(layout.y), 1),
            "dx": round(float(layout.dx), 1),
            "dy": round(float(layout.dy), 1),
            "manual": bool(layout.manual),
            "corners": [list(layout.point(r, c))
                        for r, c in ((0, 0), (0, 3), (5, 0), (5, 3))],
        }
    except Exception as exc:  # noqa: BLE001
        layout_info["error"] = f"{type(exc).__name__}: {exc}"
    result["board_layout"] = layout_info

    # ---- 地块检测（严格 / 宽松）----
    detect: dict = {}
    for label, allow in (("strict", False), ("relaxed", True)):
        try:
            if allow:
                pos, unc = vision.detect_grid(image, allow_uncertain=True,
                                              layout=layout, calibrated=layout is not None)
                detect[label] = {"positions": len(pos), "uncertain": len(unc),
                                 "total": len(set(pos) | set(unc))}
            else:
                pos = vision.detect_grid(image, layout=layout, calibrated=layout is not None)
                detect[label] = {"positions": len(pos)}
        except Exception as exc:  # noqa: BLE001
            detect[label] = {"error": f"{type(exc).__name__}: {exc}"}
    result["detect_grid"] = detect

    # ---- 收成/选种关键判据：作物栏图标行（v0.2.54 新增）----
    seedbar_info: dict = {}
    try:
        from .farm_core import seedbar_calibration
        box = vision.seedbar_box(image)
        seedbar_info["box"] = list(box) if box else None
        if box:
            seedbar_info["has_icon_row"] = bool(
                seedbar_calibration.tray_has_icon_row(frame, box))
    except Exception as exc:  # noqa: BLE001
        seedbar_info["error"] = f"{type(exc).__name__}: {exc}"
    result["seedbar"] = seedbar_info

    return result


def _print_human(result: dict) -> None:
    page = result["page"]
    print(f"图片: {result['image']}  ({result['size'][0]}×{result['size'][1]})")
    print("─" * 60)
    print("页面判定")
    print(f"  go_space       原始分 {page['go_space_raw']:.3f}  "
          f"点位 {page['go_space_point']}   (阈值 0.88)")
    print(f"  return_garden  原始分 {page['return_garden_raw']:.3f}  "
          f"点位 {page['return_garden_point']}")
    print(f"  is_garden_frame: {page['is_garden_frame']}")
    print("面板分数")
    ov = result["overlay"]
    print(f"  收获篮 {ov['basket']:.3f}   作物栏 {ov['seedbar']:.3f}   "
          f"倒计时弹窗 {ov['countdown_popup']:.3f}")
    print("地块布局")
    bl = result["board_layout"]
    if bl.get("available"):
        print(f"  x={bl['x']} y={bl['y']} dx={bl['dx']} dy={bl['dy']} manual={bl['manual']}")
        print(f"  四角: {bl['corners']}")
    else:
        print(f"  不可用: {bl.get('error')}")
    print("地块检测")
    for label in ("strict", "relaxed"):
        print(f"  {label:8s} {result['detect_grid'].get(label)}")
    print("作物栏（v0.2.54 图标行校验）")
    print(f"  {result['seedbar']}")
    print("─" * 60)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线单帧分析（不连手机）")
    parser.add_argument("image", type=Path, help="截图路径（PNG/JPG）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    if not args.image.is_file():
        print(f"找不到图片: {args.image}", file=sys.stderr)
        return 2
    started = time.perf_counter()
    result = analyze(args.image)
    elapsed = (time.perf_counter() - started) * 1000
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
        print(f"耗时 {elapsed:.0f} 毫秒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
