"""轻量存储瘦身（Gate 7D）：实时临时帧进内存盘 + 诊断图滚动上限 + TTL 清理。

目标：100 用户封顶占用 < 2 GB（容器磁盘只留持久化数据，临时帧全部进 /dev/shm）。

  - 实时临时帧：`/dev/shm/sfa_frames/<key>.jpg` 原地覆盖，每设备只留 1 帧；
    容器没有可写 /dev/shm 时自动回退系统临时目录（`SFA_FRAME_DIR` 可显式覆盖）。
  - 异常诊断图：JPEG（质量 75），每用户最多 15 张（按修改时间滚动删最旧），
    且超过 7 天自动清理。
  - 崩溃残留的 `tmp*` 临时目录：超过 7 天清理。
  - 全部为确定性同步函数，由任务启动/结束或诊断落盘时低频调用，无后台线程。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

DIAG_MAX_FILES = 15
DIAG_TTL_SECONDS = 7 * 86400
TEMP_TTL_SECONDS = 7 * 86400
FRAME_SUBDIR = "sfa_frames"
DIAG_JPEG_QUALITY = 75

# 测试可替换为临时目录模拟有无 /dev/shm
_SHM_ROOT = "/dev/shm"


def _safe_key(value: object) -> str:
    """文件名安全化：冒号等地址分隔符换成下划线，保留字母数字与 . - _。"""
    raw = str(value or "").replace(":", "_")
    text = "".join(ch for ch in raw if ch.isalnum() or ch in ".-_")
    return text[:48] or "default"


def frame_root() -> Path:
    """实时帧目录：优先 /dev/shm（内存盘），不可用回退系统临时目录。"""
    override = os.environ.get("SFA_FRAME_DIR", "").strip()
    if override:
        root = Path(override)
    else:
        base: Path | None = None
        try:
            shm = Path(_SHM_ROOT)
            if shm.is_dir() and os.access(shm, os.W_OK):
                base = shm
        except OSError:
            base = None
        if base is None:
            base = Path(tempfile.gettempdir())
        root = base / FRAME_SUBDIR
    try:
        root.mkdir(parents=True, exist_ok=True)
        return root
    except OSError:
        fallback = Path(tempfile.gettempdir()) / FRAME_SUBDIR
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def frame_path(device_key: object, suffix: str = ".jpg") -> Path:
    """单设备固定路径的实时帧文件（同一设备永远覆盖同一个文件）。"""
    return frame_root() / f"{_safe_key(device_key)}{suffix}"


def prune_diagnostics(
    folder: str | Path,
    *,
    now: float | None = None,
    max_files: int = DIAG_MAX_FILES,
    ttl_seconds: int = DIAG_TTL_SECONDS,
) -> int:
    """滚动清理诊断图：先删超 TTL 的，再按时间只留最新 max_files 张。返回删除数量。"""
    root = Path(folder)
    if not root.is_dir():
        return 0
    stamp = time.time() if now is None else float(now)
    removed = 0
    kept: list[tuple[float, str, Path]] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        if stamp - stat.st_mtime > ttl_seconds:
            try:
                entry.unlink()
                removed += 1
            except OSError:
                pass
            continue
        if entry.suffix.lower() == ".jpg":
            kept.append((stat.st_mtime, entry.name, entry))
    kept.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _mtime, _name, path in kept[max(0, int(max_files)):]:
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def prune_temp_dirs(
    user_dir: str | Path,
    *,
    now: float | None = None,
    ttl_seconds: int = TEMP_TTL_SECONDS,
) -> int:
    """清理崩溃残留的 tempfile 目录（前缀 tmp），超过 TTL 才删。"""
    root = Path(user_dir)
    if not root.is_dir():
        return 0
    stamp = time.time() if now is None else float(now)
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir() or not entry.name.startswith("tmp"):
                continue
            if stamp - entry.stat().st_mtime > ttl_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def prune_frames(*, now: float | None = None, ttl_seconds: int = TEMP_TTL_SECONDS) -> int:
    """清理长期未更新的实时帧（设备长期离线）。"""
    root = frame_root()
    stamp = time.time() if now is None else float(now)
    removed = 0
    try:
        entries = list(root.glob("*.jpg"))
    except OSError:
        return 0
    for path in entries:
        try:
            if stamp - path.stat().st_mtime > ttl_seconds:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def cleanup_user_data(user_dir: str | Path, *, now: float | None = None) -> dict[str, int]:
    """低频清理某个用户目录：诊断图 TTL/上限 + 过期临时目录。"""
    root = Path(user_dir)
    return {
        "diagnostics": prune_diagnostics(root / "farm_diagnostics", now=now),
        "tmp_dirs": prune_temp_dirs(root, now=now),
    }


def cleanup_all(data_root: str | Path, *, now: float | None = None) -> dict[str, int]:
    """清理全部用户目录 + 实时帧目录（任务启动时调用一次，成本极低）。"""
    total = {"diagnostics": 0, "tmp_dirs": 0, "frames": prune_frames(now=now)}
    users = Path(data_root) / "users"
    if not users.is_dir():
        return total
    try:
        entries = list(users.iterdir())
    except OSError:
        return total
    for entry in entries:
        if entry.is_dir():
            got = cleanup_user_data(entry, now=now)
            total["diagnostics"] += got["diagnostics"]
            total["tmp_dirs"] += got["tmp_dirs"]
    return total
