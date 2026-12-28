"""Gate 22C / App v0.2.28：libfrpcbridge.so 鸿蒙 musl ELF 硬门禁与发版版本回归。

覆盖：
  1. AppScope/app.json5 递增为 0.2.28 / 1000029，文档与 README 同步版本与门禁说明；
  2. 固化预编译库 pinned SHA256 与 ELF 四项硬约束全部通过；
  3. 门禁脚本拒绝非 ELF 文件、缺少原生库的 HAP、坏库 HAP；
  4. 构建脚本固化已验证配方（GOOS=android / __MUSL__ / -lace_napi.z / -Wl,-z,nodelete，
     且不得出现桌面 linux 目标），并接入 CI 与 README；
  5. 7 个冻结保活文件仍然存在且不耦合原生库/门禁逻辑。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARMONY = ROOT / "sfa_harmony"
PREBUILT = HARMONY / "native" / "prebuilt" / "arm64-v8a" / "libfrpcbridge.so"
VERIFY = HARMONY / "scripts" / "verify_frpcbridge_elf.sh"
BUILD = HARMONY / "native" / "build_frpcbridge.sh"
DOCS = ROOT / "docs" / "manual"
PINNED_SHA = "c34986dfb684f0361b9dc696de204d69d303ea7b2832d5b454825520d86ec2d2"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _run_verify(target: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(VERIFY), str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )


def test_gate22c_version_bumped_and_docs_synced():
    app = json.loads(_text(HARMONY / "AppScope" / "app.json5"))["app"]
    assert app["bundleName"] == "com.mozuiapp.sfa"
    assert app["versionName"] == "0.2.28"
    assert app["versionCode"] == 1000029

    readme = _text(HARMONY / "README.md")
    for token in ("native/prebuilt/arm64-v8a/libfrpcbridge.so", "build_frpcbridge.sh",
                  "verify_frpcbridge_elf.sh", "v0.2.28 (1000029)", "GOOS=android",
                  "PT_TLS", "NODELETE"):
        assert token in readme, f"sfa_harmony/README.md 缺少 {token}"

    manual = _text(DOCS / "README.md")
    assert "v0.2.28 (1000029)" in manual and "verify_frpcbridge_elf.sh" in manual

    conn = _text(DOCS / "01-连接与保活.md")
    assert "Gate 22C" in conn and "v0.2.28 (1000029)" in conn
    assert "c34986dfb684f0361b9dc696de204d69d303ea7b2832d5b454825520d86ec2d2" in conn

    collect = _text(DOCS / "07-好友采集.md")
    assert "v0.2.28（1000029）" in collect and "v0.2.27 已撤回" in collect


def test_gate22c_prebuilt_lib_matches_pinned_sha_and_passes_elf_gate():
    assert PREBUILT.is_file(), "缺少固化的预编译 libfrpcbridge.so"
    actual = hashlib.sha256(PREBUILT.read_bytes()).hexdigest()
    assert actual == PINNED_SHA
    assert PREBUILT.stat().st_size == 16043856

    prebuilt_readme = _text(HARMONY / "native" / "prebuilt" / "README.md")
    assert PINNED_SHA in prebuilt_readme

    proc = _run_verify(PREBUILT)
    assert proc.returncode == 0, f"ELF 门禁未通过：{proc.stdout}\n{proc.stderr}"
    out = proc.stdout
    assert "[ELF门禁] PASS" in out
    assert "libace_napi.z.so" in out and "libc.so" in out
    assert "NODELETE" in out
    assert "PT_TLS=0 TLS_RELOC=0" in out
    assert "AArch64" in out


def test_gate22c_verify_gate_rejects_bad_inputs():
    with tempfile.TemporaryDirectory() as tmp:
        bad_file = Path(tmp) / "not-elf.so"
        bad_file.write_text("this is not an elf", encoding="utf-8")
        proc = _run_verify(bad_file)
        assert proc.returncode != 0
        assert "[ELF门禁] 失败" in proc.stderr

        # HAP 缺少 libs/arm64-v8a/libfrpcbridge.so
        missing_hap = Path(tmp) / "missing.hap"
        with zipfile.ZipFile(missing_hap, "w") as zf:
            zf.writestr("module.json", "{}")
        proc = _run_verify(missing_hap)
        assert proc.returncode != 0
        assert "缺少 libs/arm64-v8a/libfrpcbridge.so" in proc.stderr

        # HAP 内原生库不是合法 ELF
        bad_hap = Path(tmp) / "bad.hap"
        with zipfile.ZipFile(bad_hap, "w") as zf:
            zf.writestr("libs/arm64-v8a/libfrpcbridge.so", b"not-an-elf")
        proc = _run_verify(bad_hap)
        assert proc.returncode != 0
        assert "不是合法 ELF" in proc.stderr


def test_gate22c_build_script_recipe_and_ci_gate():
    script = _text(BUILD)
    assert "GOOS=android" in script
    assert "GOARCH=arm64" in script
    assert "__MUSL__" in script
    assert "-lace_napi.z" in script
    assert "-Wl,-z,nodelete" in script
    assert "-Wl,--no-as-needed" in script
    assert "-Wl,-soname,libfrpcbridge.so" in script
    assert "verify_frpcbridge_elf.sh" in script
    assert "GOOS=linux" not in script, "构建脚本不得出现桌面 linux 目标"
    assert PINNED_SHA in script

    verify = _text(VERIFY)
    for token in ("libace_napi.z.so", "libc.so", "NODELETE", "TLS", "AArch64", "PT_TLS"):
        assert token in verify, f"ELF 门禁脚本缺少校验项 {token}"

    ci = _text(ROOT / ".github" / "workflows" / "sfa-harmony-ci.yml")
    assert "verify_frpcbridge_elf.sh" in ci
    assert "sfa_harmony/scripts/**" in ci

    # 构建脚本语法自检（bash -n）
    check = subprocess.run(["bash", "-n", str(BUILD)], capture_output=True, text=True,
                           timeout=30, check=False)
    assert check.returncode == 0, check.stderr
    check = subprocess.run(["bash", "-n", str(VERIFY)], capture_output=True, text=True,
                           timeout=30, check=False)
    assert check.returncode == 0, check.stderr


def test_gate22c_frozen_keepalive_files_untouched_by_gate():
    ets = HARMONY / "entry" / "src" / "main" / "ets" / "service"
    keepalive = ("KeepAlive.ets", "TunnelWatchdog.ets", "TunnelBridge.ets",
                 "NetworkWatcher.ets", "PortProbe.ets", "AppLifecycle.ets", "RuntimeState.ets")
    for name in keepalive:
        path = ets / name
        assert path.is_file(), f"缺少冻结保活文件 {name}"
        src = _text(path)
        for forbidden in ("verify_frpcbridge_elf", "build_frpcbridge", "native/prebuilt",
                          "collect_scripts"):
            assert forbidden not in src, f"{name} 不应耦合 {forbidden}"
