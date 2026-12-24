"""Gate 19A：Windows 单文件安装器（sfa-installer-windows-amd64.exe）的只读元信息。

固定位置：`<data_dir>/tools/sfa-installer-windows-amd64.exe`
（生产容器内即 `/data/tools/...`，宿主 `/srv/sfa/data/tools/...`）。
可用环境变量 `SFA_INSTALLER_EXE` 覆盖路径（本地调试 / 自部署）。

绝不对文件做任何字节级修改：文件名内嵌接入码由响应头 Content-Disposition 动态生成，
二进制 SHA256 恒定可校验。
"""
from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import Any

from . import config

EXE_FILENAME = "sfa-installer-windows-amd64.exe"
ENV_EXE_PATH = "SFA_INSTALLER_EXE"
META_KEY = "installer_exe"

_lock = threading.Lock()
_cache: dict[str, Any] = {"key": "", "sha256": "", "size": 0}


def exe_path() -> Path:
    override = os.environ.get(ENV_EXE_PATH, "").strip()
    if override:
        return Path(override)
    try:
        data_dir = Path(config.get().data_dir)
    except Exception:  # noqa: BLE001 - 未配置时回落默认容器路径
        data_dir = Path("/data")
    return data_dir / "tools" / EXE_FILENAME


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def exe_info() -> dict[str, Any]:
    """返回 {available, path, size, sha256}；文件缺失或不可读时 available=False。"""
    path = exe_path()
    if not path.is_file():
        return {"available": False, "path": str(path), "size": 0, "sha256": ""}
    try:
        stat = path.stat()
        key = f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
        with _lock:
            if _cache["key"] != key:
                _cache.update(key=key, sha256=_sha256(path), size=int(stat.st_size))
            return {"available": True, "path": str(path),
                    "size": int(_cache["size"]), "sha256": str(_cache["sha256"])}
    except OSError:
        return {"available": False, "path": str(path), "size": 0, "sha256": ""}
