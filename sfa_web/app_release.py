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
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import config, db

HAP_NAME = "sfa-harmony-latest.hap"
# Gate 7D：版本库只保留最新 1 个包 + 至多 1 个上一版备份，其余旧包自动清理
PREV_HAP_NAME = "sfa-harmony-prev.hap"
KEEP_HAP_NAMES = {HAP_NAME, PREV_HAP_NAME}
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


def prev_path() -> Path:
    return releases_dir() / PREV_HAP_NAME


def cleanup_release_extras() -> list[str]:
    """只保留 latest + prev 两个 .hap，删除版本库里多余的旧包与残留临时文件。"""
    folder = releases_dir()
    removed: list[str] = []
    try:
        entries = list(folder.iterdir())
    except OSError:
        return removed
    for entry in entries:
        if not entry.is_file():
            continue
        name = entry.name
        stale_hap = entry.suffix.lower() == ".hap" and name not in KEEP_HAP_NAMES
        if stale_hap or name.endswith(".tmp"):
            try:
                entry.unlink()
                removed.append(name)
            except OSError:
                pass
    return removed


def rotate_prev() -> None:
    """把当前 latest 滚动为 prev 备份（至多保留 1 个上一版）。"""
    target = hap_path()
    if not target.is_file():
        return
    try:
        os.replace(target, prev_path())
    except OSError:
        # 跨设备或只读场景降级为复制，失败不阻断本次登记
        try:
            import shutil

            shutil.copy2(target, prev_path())
        except OSError:
            pass


def _write_meta(
    *,
    digest: str,
    size: int,
    version_code: int | None = None,
    version_name: str = "",
    release_notes: str = "",
    bundle: str = "",
) -> dict[str, Any]:
    app_info = _read_app_json5()
    code = int(version_code) if version_code else int(app_info.get("versionCode") or 0)
    name = (version_name or str(app_info.get("versionName") or "")).strip()
    meta = {
        "version_code": code,
        "version_name": name,
        "bundle_name": (bundle or bundle_name()).strip(),
        "sha256": digest,
        "size_bytes": size,
        "release_notes": (release_notes or "")[:500],
        "updated_at": int(time.time()),
    }
    meta_path().write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"available": True, **meta}


def commit_release_file(
    temp: Path,
    *,
    digest: str,
    size: int,
    version_code: int | None = None,
    version_name: str = "",
    release_notes: str = "",
    bundle: str = "",
) -> dict[str, Any]:
    """把已写完并校验过的临时包原子登记：旧 latest → prev，新包 → latest，清理多余旧包。"""
    rotate_prev()
    temp.replace(hap_path())
    meta = _write_meta(
        digest=digest, size=size, version_code=version_code,
        version_name=version_name, release_notes=release_notes, bundle=bundle,
    )
    cleanup_release_extras()
    return meta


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
    target = hap_path()
    temp = target.with_suffix(".tmp")
    try:
        temp.write_bytes(data)
        return commit_release_file(
            temp, digest=hashlib.sha256(data).hexdigest(), size=len(data),
            version_code=version_code, version_name=version_name,
            release_notes=release_notes, bundle=bundle,
        )
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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
        return commit_release_file(
            temp, digest=digest.hexdigest(), size=size,
            version_code=version_code, version_name=version_name,
            release_notes=release_notes, bundle=bundle,
        )
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _default_open(url: str, timeout: float):
    """默认 HTTPS 流式打开器（标准库 urllib；不依赖 requests）。"""
    request = urllib.request.Request(
        url, headers={"User-Agent": "sfa-web-release-pull/1.0",
                      "Accept": "application/octet-stream"})
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - 已强制 https


def pull_release(*, url: str, sha256: str = "", version_code: int | None = None,
                 version_name: str = "", release_notes: str = "", timeout: float = 120.0,
                 opener: Any = None) -> dict[str, Any]:
    """直链秒拉安装包（Gate 7D）：HTTPS 流式下载 → 后缀/大小/sha256 校验 → 原子登记。

    替代家宽慢传：VPS 机房直连 GitHub Releases 等 HTTPS 直链通常 1~2 秒完成。
    校验失败不替换现有 latest，也不破坏 prev。
    """
    raw = (url or "").strip()
    if not raw.lower().startswith("https://"):
        raise ValueError("只接受 HTTPS 下载直链")
    parsed = urllib.parse.urlparse(raw)
    filename = Path(urllib.parse.unquote(parsed.path)).name
    if not filename.lower().endswith(".hap"):
        raise ValueError("只接受 .hap 安装包")
    expected = (sha256 or "").strip().lower()
    if expected and not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("预期 SHA256 格式不正确（需 64 位十六进制）")

    target = hap_path()
    temp = target.with_suffix(".tmp")
    digest = hashlib.sha256()
    size = 0
    open_fn = opener or _default_open
    try:
        with open_fn(raw, timeout) as response, open(temp, "wb") as handle:
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_HAP_BYTES:
                    raise ValueError("安装包超过体积上限")
                digest.update(chunk)
                handle.write(chunk)
        if size == 0:
            raise ValueError("安装包为空")
        actual = digest.hexdigest()
        if expected and actual != expected:
            raise ValueError("SHA256 校验不一致")
        return commit_release_file(
            temp, digest=actual, size=size, version_code=version_code,
            version_name=version_name, release_notes=release_notes,
        )
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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
