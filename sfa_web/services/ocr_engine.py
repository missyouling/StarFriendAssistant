"""Gate 23A：本地 OCR 统一引擎（RapidOCR ONNX 主引擎 + Tesseract 降级兜底）。

设计要点
--------
1. **全局单例懒加载**：首次调用才 import ``rapidocr_onnxruntime`` 并加载 PP-OCRv4
   检测 / 方向分类 / 识别三个 ONNX 模型（约 21MB，纯 CPU 推理），进程内复用；
2. **统一 `(text, confidence)` 返回**：``recognize_detailed()`` 返回
   ``{"text", "confidence", "engine", "lines", "elapsed_ms"}``；数字类业务
   （背包库存 / 订单倒计时 / 好友数量 / 修剪次数）要求置信度 >= 0.85 才采信，
   ``read_numeric()`` 封装该判定；低于阈值由调用方扩宽 ROI 复读或跳过；
3. **Tesseract 仅作降级兜底**：未安装 RapidOCR 或 RapidOCR 推理异常时才走
   tesseract 子进程，输出与旧版 ``Device.recognize(tsv=...)`` 完全兼容（含合成 TSV 行）；
4. **线程安全**：进程内共用一个引擎实例，推理时加锁串行执行；初始化失败会缓存
   错误并自动回落 tesseract，不会让业务线程崩溃。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_MIN_CONFIDENCE = 0.85
OCR_ENGINE_RAPID = "rapidocr"
OCR_ENGINE_TESSERACT = "tesseract"
OCR_ENGINE_NONE = "none"
_TRUE = {"1", "true", "yes", "on"}

_lock = threading.RLock()
_infer_lock = threading.Lock()
_engine: Any = None
_state: dict[str, Any] = {
    "loaded": False,
    "ok": False,
    "error": "",
    "init_ms": 0.0,
    "calls": 0,
    "total_ms": 0.0,
    "last_error": "",
    "last_elapsed_ms": 0.0,
}


# ---------------------------------------------------------------- 引擎探测与生命周期
def engine_preference() -> str:
    """读取 ``SFA_OCR_ENGINE``：auto（默认，RapidOCR 优先）/ rapidocr / tesseract。"""
    raw = str(os.environ.get("SFA_OCR_ENGINE") or "auto").strip().lower()
    if raw in (OCR_ENGINE_RAPID, OCR_ENGINE_TESSERACT):
        return raw
    return "auto"


def rapidocr_version() -> str:
    try:
        from importlib import metadata

        return str(metadata.version("rapidocr-onnxruntime") or "")
    except Exception:  # noqa: BLE001 - 未安装或元数据缺失
        return ""


def rapidocr_installed() -> bool:
    """只探测包是否可导入（不加载 ONNX 模型，不占内存）。"""
    try:
        import importlib.util

        return importlib.util.find_spec("rapidocr_onnxruntime") is not None
    except Exception:  # noqa: BLE001
        return False


def rapidocr_available() -> bool:
    """RapidOCR 是否可用（已安装且未被显式关闭 / 初始化未失败）。"""
    if engine_preference() == OCR_ENGINE_TESSERACT:
        return False
    if not rapidocr_installed():
        return False
    return not (_state["loaded"] and not _state["ok"])


def _get_engine() -> Any:
    """懒加载全局 RapidOCR 单例；初始化失败抛出异常并记录状态。"""
    global _engine
    if _engine is not None:
        return _engine
    with _lock:
        if _engine is not None:
            return _engine
        from rapidocr_onnxruntime import RapidOCR

        started = time.perf_counter()
        try:
            engine = RapidOCR()
            # 保留低置信行（默认 0.5 以下会被直接过滤），交给上层按 0.85 阈值判定
            try:
                engine.text_score = 0.0
            except Exception:  # noqa: BLE001
                pass
            _engine = engine
            _state.update(loaded=True, ok=True, error="",
                          init_ms=round((time.perf_counter() - started) * 1000.0, 1))
        except Exception as exc:  # noqa: BLE001 - 初始化失败缓存并回落 tesseract
            _state.update(loaded=True, ok=False, error=f"{type(exc).__name__}: {exc}"[:240],
                          init_ms=round((time.perf_counter() - started) * 1000.0, 1))
            raise
    return _engine


def engine_status() -> dict[str, Any]:
    """引擎状态摘要（健康检查 / 运行日志 / 诊断用）。"""
    installed = rapidocr_installed()
    pref = engine_preference()
    if pref == OCR_ENGINE_TESSERACT:
        active = OCR_ENGINE_TESSERACT
    elif installed and (not _state["loaded"] or _state["ok"]):
        active = OCR_ENGINE_RAPID
    else:
        active = OCR_ENGINE_TESSERACT
    calls = int(_state["calls"] or 0)
    return {
        "preference": pref,
        "active": active,
        "rapidocr_available": bool(installed and pref != OCR_ENGINE_TESSERACT),
        "rapidocr_version": rapidocr_version(),
        "rapidocr_loaded": bool(_state["loaded"]),
        "rapidocr_ok": bool(_state["ok"]),
        "rapidocr_init_ms": float(_state["init_ms"] or 0.0),
        "rapidocr_error": str(_state["error"] or ""),
        "calls": calls,
        "avg_ms": round(float(_state["total_ms"]) / calls, 1) if calls else 0.0,
        "last_elapsed_ms": float(_state["last_elapsed_ms"] or 0.0),
        "last_error": str(_state["last_error"] or ""),
    }


def reset_engine_cache() -> None:
    """仅测试使用：清空单例缓存状态（不卸载已加载的 ONNX 会话）。"""
    global _engine
    with _lock:
        _engine = None
        _state.update(loaded=False, ok=False, error="", init_ms=0.0, calls=0,
                      total_ms=0.0, last_error="", last_elapsed_ms=0.0)


# ---------------------------------------------------------------- 图像与结果处理
def _as_pil(image: Any) -> Any:
    """把 PIL / ndarray 统一成 PIL.Image（RapidOCR 对 PIL 自动做 RGB→BGR）。"""
    from PIL import Image

    if isinstance(image, Image.Image):
        return image if image.mode in ("RGB", "L") else image.convert("RGB")
    try:
        import numpy as np

        arr = np.asarray(image)
    except Exception as exc:  # noqa: BLE001
        raise TypeError(f"不支持的 OCR 输入类型：{type(image).__name__}") from exc
    if arr.ndim == 2:
        return Image.fromarray(arr.astype("uint8"), "L")
    if arr.ndim == 3 and arr.shape[2] == 3:
        try:
            import cv2

            arr = cv2.cvtColor(arr.astype("uint8"), cv2.COLOR_BGR2RGB)
        except Exception:  # noqa: BLE001
            arr = arr.astype("uint8")
        return Image.fromarray(arr, "RGB")
    return Image.fromarray(arr.astype("uint8"))


def _parse_boxes(result: Any) -> list[dict[str, Any]]:
    """解析 RapidOCR 输出 ``[[box, text, score], ...]`` 或 ``[[text, score], ...]``。"""
    lines: list[dict[str, Any]] = []
    if not result:
        return lines
    for item in result:
        if not isinstance(item, list | tuple) or len(item) < 2:
            continue
        if len(item) >= 3 and isinstance(item[0], list | tuple):
            raw_box, raw_text, raw_score = item[0], item[1], item[2]
            try:
                xs = [float(pt[0]) for pt in raw_box]
                ys = [float(pt[1]) for pt in raw_box]
                box: list[int] | None = [int(round(min(xs))), int(round(min(ys))),
                                         int(round(max(xs))), int(round(max(ys)))]
            except Exception:  # noqa: BLE001
                box = None
        else:
            box = None
            raw_text, raw_score = item[0], item[1]
        text = str(raw_text or "").strip()
        if not text:
            continue
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            score = 0.0
        lines.append({"text": text, "confidence": round(max(0.0, min(1.0, score)), 4),
                      "box": box})
    return lines


def _sort_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not lines or any(line.get("box") is None for line in lines):
        return lines

    def key(line: dict[str, Any]) -> tuple[int, int]:
        box = line["box"]
        return (int(round(box[1] / 10.0)), int(box[0]))

    return sorted(lines, key=key)


def _text_confidence(lines: list[dict[str, Any]]) -> float:
    if not lines:
        return 0.0
    return round(min(float(line.get("confidence") or 0.0) for line in lines), 4)


def _vs_tsv(lines: list[dict[str, Any]], width: int = 0, height: int = 0) -> str:
    """合成与 tesseract ``tsv`` 兼容的行级输出（现有解析器只读 level=5 行）。"""
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    rows = [header,
            f"1\t1\t0\t0\t0\t0\t0\t0\t{int(width)}\t{int(height)}\t-1\t",
            "2\t1\t1\t0\t0\t0\t0\t0\t0\t0\t-1\t",
            "3\t1\t1\t1\t0\t0\t0\t0\t0\t0\t-1\t",
            "4\t1\t1\t1\t1\t0\t0\t0\t0\t0\t-1\t"]
    for index, line in enumerate(lines, start=1):
        box = line.get("box") or [0, 0, 0, 0]
        left, top, right, bottom = box
        w = max(0, int(right) - int(left))
        h = max(0, int(bottom) - int(top))
        conf = max(0, min(100, int(round(float(line.get("confidence") or 0.0) * 100))))
        rows.append(f"5\t1\t{index}\t1\t1\t1\t{int(left)}\t{int(top)}\t{w}\t{h}\t{conf}\t{line['text']}")
    return "\n".join(rows)


def _lines_to_text(lines: list[dict[str, Any]]) -> str:
    return "\n".join(str(line.get("text") or "") for line in lines if line.get("text"))


def _tesseract_confidence(raw: str) -> float:
    confs: list[float] = []
    for row in str(raw or "").splitlines():
        parts = row.split("\t")
        if len(parts) >= 12 and parts[0] == "5":
            try:
                value = float(parts[10])
            except (TypeError, ValueError):
                continue
            if value >= 0:
                confs.append(value / 100.0)
    return round(min(confs), 4) if confs else 0.0


# ---------------------------------------------------------------- 推理入口
def _run_rapidocr(image: Any, *, single_line: bool = False) -> list[dict[str, Any]]:
    engine = _get_engine()
    pil = _as_pil(image)
    with _infer_lock:
        if single_line:
            result, _elapse = engine(pil, use_det=False, use_cls=False, use_rec=True)
        else:
            result, _elapse = engine(pil)
    lines = _sort_lines(_parse_boxes(result))
    return lines


def _run_tesseract(image: Any, *, name: str, lang: str, psm: str, whitelist: str | None,
                   tsv: bool, ocr_bin: str, data_dir: Any = None, env: dict | None = None,
                   timeout: float = 30.0) -> str:
    """旧版 tesseract 子进程路径（未安装 RapidOCR 时的降级兜底）。"""
    binary = str(ocr_bin or "").strip() or (shutil.which("tesseract") or "")
    if not binary or not Path(binary).is_file():
        raise RuntimeError("OCR 引擎不可用：未安装 RapidOCR 且未找到 tesseract")
    pil = _as_pil(image).convert("RGB")
    base = Path(str(data_dir)) if data_dir else Path("/tmp")
    try:
        base.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        base = Path("/tmp")
    path = base / f"{name}.png"
    pil.save(path)
    args = [binary, str(path), "stdout", "-l", lang, "--psm", psm]
    if whitelist:
        args += ["-c", "tessedit_char_whitelist=" + whitelist]
    if tsv:
        args.append("tsv")
    run_env = dict(os.environ)
    if env:
        run_env.update({str(k): str(v) for k, v in env.items()})
    tessdata = Path(binary).resolve().parent / "tessdata"
    if tessdata.is_dir():
        run_env["TESSDATA_PREFIX"] = str(tessdata)
    proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=run_env)
    if proc.returncode:
        raise RuntimeError("OCR 失败：" + (proc.stderr or proc.stdout or "没有错误详情"))
    return proc.stdout or ""


def recognize_detailed(image: Any, *, name: str = "ocr", lang: str = "chi_sim", psm: str = "6",
                       whitelist: str | None = None, tsv: bool = False,
                       single_line: bool = False, ocr_bin: str = "", data_dir: Any = None,
                       env: dict | None = None, timeout: float = 30.0) -> dict[str, Any]:
    """主入口：RapidOCR 优先，失败自动降级 tesseract。

    返回 ``{"text", "plain_text", "confidence", "engine", "lines", "elapsed_ms", "fallback_reason"}``：
    ``text`` 在 ``tsv=True`` 时为合成 TSV，否则为按行拼接的纯文本。
    """
    started = time.perf_counter()
    pref = engine_preference()
    fallback_reason = ""
    if (pref != OCR_ENGINE_TESSERACT and rapidocr_installed()
            and not (_state["loaded"] and not _state["ok"])):
        try:
            lines = _run_rapidocr(image, single_line=single_line)
            elapsed = (time.perf_counter() - started) * 1000.0
            plain = _lines_to_text(lines)
            pil = _as_pil(image)
            text = _vs_tsv(lines, pil.width, pil.height) if tsv else plain
            confidence = _text_confidence(lines)
            with _lock:
                _state["calls"] = int(_state["calls"]) + 1
                _state["total_ms"] = float(_state["total_ms"]) + elapsed
                _state["last_elapsed_ms"] = round(elapsed, 1)
            return {"text": text, "plain_text": plain, "confidence": confidence,
                    "engine": OCR_ENGINE_RAPID, "lines": lines,
                    "elapsed_ms": round(elapsed, 1), "fallback_reason": ""}
        except Exception as exc:  # noqa: BLE001 - RapidOCR 异常降级 tesseract，不让业务崩溃
            fallback_reason = f"{type(exc).__name__}: {exc}"[:200]
            with _lock:
                _state["last_error"] = fallback_reason
            if isinstance(exc, KeyboardInterrupt | SystemExit):
                raise
    raw = _run_tesseract(image, name=name, lang=lang, psm=psm, whitelist=whitelist, tsv=tsv,
                         ocr_bin=ocr_bin, data_dir=data_dir, env=env, timeout=timeout)
    elapsed = (time.perf_counter() - started) * 1000.0
    confidence = _tesseract_confidence(raw) if tsv else (1.0 if str(raw).strip() else 0.0)
    with _lock:
        _state["calls"] = int(_state["calls"]) + 1
        _state["total_ms"] = float(_state["total_ms"]) + elapsed
        _state["last_elapsed_ms"] = round(elapsed, 1)
    return {"text": raw, "plain_text": raw, "confidence": confidence,
            "engine": OCR_ENGINE_TESSERACT, "lines": [],
            "elapsed_ms": round(elapsed, 1), "fallback_reason": fallback_reason}


# ---------------------------------------------------------------- 业务侧统一读取（兼容假设备）
def resolve_device(runner: Any) -> Any:
    """解析 runner 上真正提供 OCR 能力的设备对象（Gate 23B）。

    真实生产链路 ``run_once(uid, engine, device)`` 传入的 runner 就是 ``Device`` 本身，
    而 ``Device.device`` 是一个返回 TCP 目标字符串（``host:port``）的 property。
    旧写法 ``getattr(runner, "device", None) or runner`` 会拿到字符串，导致
    ``recognize_for_device`` 判定不可调用而静默返回 ``engine=none`` 空文本
    （好友数量 0 / 列表 0 行的根因）。这里优先返回自身具备 OCR 能力的对象，
    其次才是非字符串的 ``.device`` 属性；两者都没有时原样返回 runner 供调用方降级。
    """
    if runner is None:
        return None
    if (callable(getattr(runner, "recognize_detailed", None))
            or callable(getattr(runner, "recognize", None))):
        return runner
    candidate = getattr(runner, "device", None)
    if (candidate is not None and candidate is not runner
            and not isinstance(candidate, str)
            and (callable(getattr(candidate, "recognize_detailed", None))
                 or callable(getattr(candidate, "recognize", None)))):
        return candidate
    return runner


def _call_recognize(device: Any, image: Any, name: str, lang: str, psm: str,
                    whitelist: str | None) -> str:
    fn = getattr(device, "recognize", None)
    if not callable(fn):
        return ""
    attempts = (
        lambda: fn(image, name, lang, psm, whitelist=whitelist),
        lambda: fn(image, name, lang, psm),
        lambda: fn(image, name, psm=psm, whitelist=whitelist),
        lambda: fn(image, name, psm=psm),
    )
    for attempt in attempts:
        try:
            return str(attempt() or "")
        except TypeError:
            continue
    return ""


def recognize_for_device(device: Any, image: Any, name: str, *, lang: str = "chi_sim",
                         psm: str = "6", whitelist: str | None = None,
                         single_line: bool = False) -> dict[str, Any]:
    """通过设备对象读取 OCR 明细；真实 Device 走 RapidOCR，测试假设备回落 ``recognize``。"""
    detail_fn = getattr(device, "recognize_detailed", None)
    if callable(detail_fn):
        try:
            detail = detail_fn(image, name, lang, psm, whitelist=whitelist,
                               single_line=single_line)
            if isinstance(detail, dict):
                return detail
        except TypeError:
            try:
                detail = detail_fn(image, name, lang, psm)
                if isinstance(detail, dict):
                    return detail
            except Exception:  # noqa: BLE001 - 下面回落普通 recognize
                pass
        except Exception:  # noqa: BLE001 - 明细读取失败回落普通 recognize
            pass
    text = _call_recognize(device, image, name, lang, psm, whitelist)
    return {"text": text, "plain_text": text,
            "confidence": 1.0 if text.strip() else 0.0,
            "engine": "legacy", "lines": [], "elapsed_ms": 0.0, "fallback_reason": ""}


def read_text(device: Any, image: Any, name: str, *, lang: str = "chi_sim", psm: str = "6",
              whitelist: str | None = None, single_line: bool = False) -> str:
    """读取 OCR 文本（保持旧调用方式返回 str）。"""
    return str(recognize_for_device(device, image, name, lang=lang, psm=psm,
                                    whitelist=whitelist, single_line=single_line).get("text") or "")


def read_numeric(device: Any, image: Any, name: str, *, lang: str = "eng", psm: str = "7",
                 whitelist: str | None = None, min_confidence: float = DEFAULT_MIN_CONFIDENCE,
                 single_line: bool = True) -> dict[str, Any]:
    """数字类识别统一入口：置信度 >= ``min_confidence`` 才采信。"""
    detail = recognize_for_device(device, image, name, lang=lang, psm=psm,
                                  whitelist=whitelist, single_line=single_line)
    text = str(detail.get("text") or "").strip()
    try:
        confidence = float(detail.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    accepted = bool(text) and confidence >= float(min_confidence)
    reason = ""
    if not text:
        reason = "empty"
    elif not accepted:
        reason = "low_confidence"
    return {"text": text, "confidence": round(confidence, 4), "accepted": accepted,
            "reason": reason, "engine": str(detail.get("engine") or ""),
            "lines": detail.get("lines") or [], "elapsed_ms": float(detail.get("elapsed_ms") or 0.0)}


def health_info() -> dict[str, Any]:
    """供 /healthz?deep=1 输出的 RapidOCR 工具状态。"""
    status = engine_status()
    return {
        "ok": bool(status["rapidocr_available"]),
        "version": status["rapidocr_version"],
        "preference": status["preference"],
        "active": status["active"],
    }


__all__ = [
    "DEFAULT_MIN_CONFIDENCE",
    "OCR_ENGINE_NONE",
    "OCR_ENGINE_RAPID",
    "OCR_ENGINE_TESSERACT",
    "engine_preference",
    "engine_status",
    "health_info",
    "rapidocr_available",
    "rapidocr_installed",
    "rapidocr_version",
    "read_numeric",
    "read_text",
    "recognize_detailed",
    "recognize_for_device",
    "reset_engine_cache",
    "resolve_device",
]
