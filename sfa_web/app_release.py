"""客户端版本库与远程升级状态（Gate 7A）。

版本库落在 `data_dir/releases/`：
  - `sfa-harmony-latest.hap`：最新已签名安装包
  - `release.json`：元数据（version_code / version_name / bundle_name / sha256 /
    size_bytes / release_notes / updated_at）

升级进度状态持久化在 `app_settings` 的 `app_upgrade` 键（JSON），
进程重启不丢；两段式 HDC 推送逻辑见 `upgrade.py`。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from . import config, db

HAP_NAME = "sfa-harmony-latest.hap"
META_NAME = "release.json"
MAX_HAP_BYTES = 200 * 1024 * 1024
UPGRADE_KEY = "app_upgrade"
_APP_JSON5 = Path(__file__).resolve().parents[1] / "sfa_harmony" / "AppScope" / "app.json5"


def releases_dir() -> Path:
    folder = config.get().data_dir / "releases"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def hap_path() -> Path:
    return releases_dir() / HAP_NAME


def meta_path() -> Path:
    return releases_dir() / META_NAME


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_app_json5() -> dict[str, Any]:
    """从鸿蒙工程 AppScope/app.json5 读取真实 bundleName 与版本（JSON5 去注释后解析）。"""
    try:
        raw = _APP_JSON5.read_text(encoding="utf-8")
    except OSError:
        return {}
    raw = re.sub(r"//[^\n]*", "", raw)
    raw = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    app = data.get("app") if isinstance(data, dict) else None
    return app if isinstance(app, dict) else {}


def bundle_name() -> str:
    """真实 bundleName：优先读项目 AppScope/app.json5，读不到才回落。"""
    name = str(_read_app_json5().get("bundleName") or "").strip()
    return name or "com.mozuiapp.sfa"


def latest_release() -> dict[str, Any]:
    """最新安装包元数据；没有包或元数据损坏时返回 available=False。"""
    meta_file = meta_path()
    hap = hap_path()
    if not meta_file.is_file() or not hap.is_file():
        return {"available": False, "bundle_name": bundle_name()}
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"available": False, "bundle_name": bundle_name()}
    if not isinstance(meta, dict):
        return {"available": False, "bundle_name": bundle_name()}
    out = {
        "available": True,
        "version_code": int(meta.get("version_code") or 0),
        "version_name": str(meta.get("version_name") or ""),
        "bundle_name": str(meta.get("bundle_name") or bundle_name()),
        "sha256": str(meta.get("sha256") or ""),
        "size_bytes": int(meta.get("size_bytes") or hap.stat().st_size),
        "release_notes": str(meta.get("release_notes") or ""),
        "updated_at": int(meta.get("updated_at") or 0),
    }
    return out


def save_release(*, filename: str, data: bytes, version_code: int | None = None,
                 version_name: str = "", release_notes: str = "",
                 bundle: str = "") -> dict[str, Any]:
    """登记新包：校验 .hap 后缀与体积上限，写盘并生成 release.json。"""
    if not filename.lower().endswith(".hap"):
        raise ValueError("只接受 .hap 安装包")
    if not data:
        raise ValueError("安装包为空")
    if len(data) > MAX_HAP_BYTES:
        raise ValueError("安装包超过体积上限")
    app_info = _read_app_json5()
    code = int(version_code) if version_code else int(app_info.get("versionCode") or 0)
    name = (version_name or str(app_info.get("versionName") or "")).strip()
    target = hap_path()
    temp = target.with_suffix(".tmp")
    temp.write_bytes(data)
    temp.replace(target)
    digest = hashlib.sha256(data).hexdigest()
    meta = {
        "version_code": code,
        "version_name": name,
        "bundle_name": (bundle or bundle_name()).strip(),
        "sha256": digest,
        "size_bytes": len(data),
        "release_notes": (release_notes or "")[:500],
        "updated_at": int(time.time()),
    }
    meta_path().write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"available": True, **meta}


def save_release_stream(*, filename: str, chunks: Any, version_code: int | None = None,
                        version_name: str = "", release_notes: str = "",
                        bundle: str = "") -> dict[str, Any]:
    """流式登记新包：边写临时文件边算 sha256，超限立刻中止，完成后原子替换。"""
    if not filename.lower().endswith(".hap"):
        raise ValueError("只接受 .hap 安装包")
    target = hap_path()
    temp = target.with_suffix(".tmp")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(temp, "wb") as handle:
            for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_HAP_BYTES:
                    raise ValueError("安装包超过体积上限")
                digest.update(chunk)
                handle.write(chunk)
        if size == 0:
            raise ValueError("安装包为空")
        temp.replace(target)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    app_info = _read_app_json5()
    code = int(version_code) if version_code else int(app_info.get("versionCode") or 0)
    name = (version_name or str(app_info.get("versionName") or "")).strip()
    meta = {
        "version_code": code,
        "version_name": name,
        "bundle_name": (bundle or bundle_name()).strip(),
        "sha256": digest.hexdigest(),
        "size_bytes": size,
        "release_notes": (release_notes or "")[:500],
        "updated_at": int(time.time()),
    }
    meta_path().write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"available": True, **meta}


def verify_release_file() -> tuple[bool, str]:
    """校验本地包存在且实际 sha256 与 release.json 一致。"""
    info = latest_release()
    if not info.get("available"):
        return False, "版本库中还没有已签名安装包"
    hap = hap_path()
    if not hap.is_file():
        return False, "安装包文件不存在"
    actual = sha256_file(hap)
    if actual != info["sha256"]:
        return False, "本地安装包 SHA256 与 release.json 不一致"
    return True, "ok"


# ---------------------------------------------------------------- 升级状态
def get_upgrade_state() -> dict[str, Any]:
    raw = db.setting(UPGRADE_KEY, "")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return {
                    "status": str(data.get("status") or "idle"),
                    "message": str(data.get("message") or ""),
                    "updated_at": int(data.get("updated_at") or 0),
                    "version_code": int(data.get("version_code") or 0),
                }
        except ValueError:
            pass
    return {"status": "idle", "message": "", "updated_at": 0, "version_code": 0}


def set_upgrade_state(status: str, message: str = "", version_code: int = 0) -> dict[str, Any]:
    state = {
        "status": status,
        "message": message,
        "updated_at": int(time.time()),
        "version_code": int(version_code),
    }
    db.set_setting(UPGRADE_KEY, json.dumps(state, ensure_ascii=False))
    return state


def version_tuple(code: Any) -> int:
    try:
        return int(code or 0)
    except (TypeError, ValueError):
        return 0
