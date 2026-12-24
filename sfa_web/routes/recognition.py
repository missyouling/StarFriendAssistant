"""识别与定位管理 API（对齐上游 v0.2.53 的「识别与定位管理」）。

提供三组能力，全部复用上游 farm_core 原生实现，不改任何阈值：
  1. 11 项图标模板按「设备指纹 + 截图尺寸」读写（friend_icons.IconLibrary）
  2. 新设备体检（device_preflight.check_device_preflight，只读，不点按手机）
  3. 重新识别页面位置（复用 v0.2.52 的 page_redetect 基准图 + 当前帧比对）
  4. 一键清除作物栏自动定位缓存（Gate 8F，page_positions.clear_runtime_tray）

Gate 2 只落后端能力；Web 端完整页面留到 Gate 4 统一精修。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import config, db, device_guard
from ..adapter import core
from . import deps
from .v1 import fail, ok

router = APIRouter(prefix="/api/v1/recognition")


# ---------------------------------------------------------------- 辅助

def _device_row(user_id: int) -> dict[str, Any] | None:
    with db.tx() as conn:
        row = conn.execute(
            "SELECT * FROM devices WHERE user_id = ? AND revoked_at = 0"
            " ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    return dict(row) if row else None


def _user_data(user_id: int):
    path = config.get().data_dir / "users" / str(user_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _open_device(user_id: int, device_row: dict[str, Any]):
    from ..adapter.device import Device
    dev = Device(config.get().hdc_bin, config.get().ocr_bin,
                 address=f"127.0.0.1:{device_row['remote_port']}",
                 data_dir=_user_data(user_id), log=None)
    dev.connect()
    return dev


def _icons_module():
    return core.load("friend_icons")


# 已废弃的页面基准（抖音评论区不再属于云控流程）：接口与重新识别一律跳过。
DEPRECATED_PAGE_KEYS = frozenset({"douyin-comments"})

# Gate 11B：隧道未连接时给用户的友好提示（绝不把 RuntimeError: tconn ... 技术栈直接甩给用户）
TUNNEL_OFFLINE_MESSAGE = "当前手机隧道未连接，请先在『连接向导』完成绑定并启动隧道后再读取设备模板"


def _is_tunnel_error(exc: BaseException) -> bool:
    """判断设备打开失败是否属于「隧道未连接」类可预期状态。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    hints = ("tconn", "连接隧道失败", "connect failed", "connect server failed",
             "device not founded", "not found", "need connect-key", "devicenotready",
             "tunnel", "连接失败", "未连接")
    return any(hint in text for hint in hints)


def _make_preflight_probe():
    """最小替身：暴露 device_preflight 所需的 FarmRunner 只读方法（含 navigation）。

    不能只绑 garden_page：garden_page 内部会调用 self.navigation / self.record_decision，
    旧实现漏绑 navigation 导致 `AttributeError: '_Probe' object has no attribute 'navigation'`。
    这里直接继承 FarmRunner（跳过会建 hdc/线程的 __init__），只挂只读视觉依赖。
    """
    farm = core.load("farm")

    class _Probe(farm.FarmRunner):
        def __init__(self):
            self.vision = farm.FarmVision(core.farm_assets())
            self.phase = "inspect"
            self._decision_trace = {}
            self.last_image = None

    return _Probe()


# ---------------------------------------------------------------- 11 项模板清单

@router.get("/icons")
async def icons_list(request: Request):
    """列出 11 项图标模板及其当前已保存的版本数（按设备+分辨率隔离）。"""
    user = deps.require_admin(request)
    device_row = _device_row(user["id"])
    icons = _icons_module()
    items = []
    for name, label in icons.LABELS.items():
        items.append({
            "name": name,
            "label": label,
            "threshold": float(icons.THRESHOLDS.get(name, 0.88)),
            "region": list(icons.REGIONS.get(name, ())),
            "versions": 0,
        })
    if device_row is not None:
        try:
            with device_guard.debug_lease(user["id"], "读取识别模板"):
                dev = _open_device(user["id"], device_row)
                try:
                    library = icons.IconLibrary(_user_data(user["id"]), dev)
                    for item in items:
                        item["versions"] = len(library.versions(item["name"]))
                finally:
                    dev.close()
        except Exception as exc:  # noqa: BLE001 - 未连接时仍返回清单
            if _is_tunnel_error(exc):
                # Gate 11B：拦截原始技术报错，改为简洁友好的未连接提示
                return ok(items=items, device_connected=False, tunnel_offline=True,
                          friendly_message=TUNNEL_OFFLINE_MESSAGE,
                          warning=TUNNEL_OFFLINE_MESSAGE)
            return ok(items=items, device_connected=False, tunnel_offline=False,
                      friendly_message="",
                      warning=f"{type(exc).__name__}: {exc}")
    return ok(items=items, device_connected=device_row is not None,
              tunnel_offline=False, friendly_message="")


# ---------------------------------------------------------------- 新设备体检

@router.post("/preflight")
async def device_preflight(request: Request):
    """新设备体检：只核对 HDC / 竖屏 / 自家花园 / 地块，绝不执行收种点击。

    直接调用上游 device_preflight.check_device_preflight。
    """
    user = deps.actor_user(request)
    device_row = _device_row(user["id"])
    if device_row is None:
        return fail("尚未绑定设备", 404)
    preflight = core.load("device_preflight")
    logs: list[str] = []
    dev = None
    try:
        with device_guard.debug_lease(user["id"], "设备体检"):
            dev = _open_device(user["id"], device_row)
            result = preflight.check_device_preflight(dev, _make_preflight_probe(), logs.append)
    except preflight.PreflightFailure as exc:
        return JSONResponse(
            {"ok": False, "msg": str(exc), "target": getattr(exc, "target", "unknown"),
             "logs": logs}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        # 设备未就绪（hdc 缺失 / 未连接 / 授权未通过）属于可预期状态，
        # 用 502 表达"上游设备不可用"，不用 500 掩盖。
        status = 502 if type(exc).__name__ in (
            "DeviceNotReady", "DeviceLocked", "FarmDeviceLocked") else 500
        return JSONResponse(
            {"ok": False, "msg": f"体检异常：{type(exc).__name__}: {exc}",
             "logs": logs}, status_code=status)
    finally:
        if dev is not None:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass
    return ok(**result, logs=logs)


# ---------------------------------------------------------------- 重新识别页面位置

@router.get("/pages")
async def pages_list(request: Request):
    """列出可重新识别的页面基准（上游 assets/page_redetect/*.jpg）。"""
    deps.require_admin(request)
    assets = core.assets_root()
    folder = assets / "page_redetect"
    items = []
    if folder.is_dir():
        for path in sorted(folder.glob("*.jpg")):
            if path.stem in DEPRECATED_PAGE_KEYS:
                continue
            items.append({"key": path.stem, "file": path.name})
    return ok(items=items)


@router.post("/pages/redetect")
async def pages_redetect(request: Request):
    """用当前截图比对页面基准，判断当前处于哪个页面。

    只做只读识别，不点击手机；返回每个页面的相似度与最佳匹配。
    """
    user = deps.require_admin(request)
    device_row = _device_row(user["id"])
    if device_row is None:
        return fail("尚未绑定设备", 404)
    assets = core.assets_root()
    folder = assets / "page_redetect"
    if not folder.is_dir():
        return fail("缺少页面基准图（assets/page_redetect）", 500)
    try:
        import cv2
        import numpy as np
        from PIL import Image

        with device_guard.debug_lease(user["id"], "页面基准识别"):
            dev = _open_device(user["id"], device_row)
            try:
                image = dev.screenshot("page_redetect")
            finally:
                dev.close()
        frame = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
        scores: list[dict[str, Any]] = []
        for path in sorted(folder.glob("*.jpg")):
            if path.stem in DEPRECATED_PAGE_KEYS:
                continue
            with Image.open(path) as raw:
                template = cv2.cvtColor(np.asarray(raw.convert("RGB")), cv2.COLOR_RGB2BGR)
            if template.shape[0] > frame.shape[0] or template.shape[1] > frame.shape[1]:
                template = cv2.resize(template, (frame.shape[1], frame.shape[0]))
            result = cv2.matchTemplate(frame, template, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, _ = cv2.minMaxLoc(result)
            scores.append({"key": path.stem, "score": round(float(max_val), 4)})
        scores.sort(key=lambda item: item["score"], reverse=True)
    except Exception as exc:  # noqa: BLE001
        return fail(f"页面识别失败：{type(exc).__name__}: {exc}", 502)
    return ok(pages=scores, best=scores[0]["key"] if scores else None)


# ---------------------------------------------------------------- 清除作物栏自动定位缓存

@router.post("/seedbar/clear")
async def seedbar_cache_clear(request: Request):
    """一键清除作物栏自动定位缓存（runtime_tray），不触碰手动校准与已确认布局。"""
    user = deps.require_admin(request)
    device_row = _device_row(user["id"])
    if device_row is None:
        return fail("尚未绑定设备", 404)
    dev = None
    try:
        with device_guard.debug_lease(user["id"], "清空作物栏缓存"):
            dev = _open_device(user["id"], device_row)
            positions = dev.page_positions("farm_seedbar")
            removed = bool(positions.clear_runtime_tray())
    except ValueError as exc:
        return fail(str(exc), 400)
    except Exception as exc:  # noqa: BLE001
        status = 502 if type(exc).__name__ in (
            "DeviceNotReady", "DeviceLocked", "FarmDeviceLocked") else 500
        return fail(f"清除作物栏缓存失败：{type(exc).__name__}: {exc}", status)
    finally:
        if dev is not None:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass
    if removed:
        return ok(removed=True, msg="已清除作物栏自动定位缓存，下次识别将重新定位作物栏")
    return ok(removed=False, msg="没有可清除的作物栏自动定位缓存")
