"""热修回归（2026-12-18）：远程升级 SHA256 假失败 + 点击无反馈。

线上真因：hdc server 重启后会话表丢失 tconn，直接 `-t` 下发 file send / sha256sum
全部返回 `Device not founded or connected`，旧代码却笼统报成「SHA256 校验不一致」。

覆盖：
  1. tconn/list targets 前置就绪，失败时给出真实原因且不下发传包；
  2. 连接类错误（need connect-key）不再被误报为「SHA256 不一致」；
  3. sha256sum 不可用时降级 md5sum / cksum + 字节数（POSIX cksum 算法对照）；
  4. 校验失败时把手机端真实输出写进 upgrade.message；
  5. 传包超时 180s，并记录耗时与返回码日志；
  6. Web 端：无 window.confirm/alert、按钮点击即置「推送中…」、文案改为「星空助手」；
  7. 无任务会话时升级日志仍写入 /api/v1/logs。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest
from sfa_web import app_release, db, upgrade

ROOT = Path(__file__).resolve().parents[2]


class _Done:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _bind_device(email: str, port: int = 10995) -> int:
    user_id = db.ex("INSERT INTO users(email, role, created_at) VALUES (?, 'user', 0)", (email,))
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO devices (user_id, name, platform, token_hash, secret_hash,"
            " frp_user, remote_port, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, "up", "harmony", f"th-{email}", f"sh-{email}", f"u{user_id}", port, 1),
        )
    return user_id


def _release(env: Path, data: bytes = b"NEW-HAP", version_code: int = 1000002,
             version_name: str = "0.2.1") -> dict:
    folder = env / "releases"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / app_release.HAP_NAME).write_bytes(data)
    meta = {
        "version_code": version_code,
        "version_name": version_name,
        "bundle_name": "com.mozuiapp.sfa",
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "release_notes": "hotfix",
        "updated_at": int(time.time()),
    }
    (folder / app_release.META_NAME).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def _online(monkeypatch, up: bool = True):
    from sfa_web import tunnel

    monkeypatch.setattr(tunnel, "online", lambda _p: up)


# ---------------------------------------------------------------- 1) tconn 前置
def test_push_runs_tconn_before_file_send(env, monkeypatch):
    uid = _bind_device("hf1@example.com")
    meta = _release(env)
    _online(monkeypatch)
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append(list(args))
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _Done(0, "FileTransfer finish, Size:8")
        if "sha256sum" in " ".join(args):
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        return _Done(0, "ok")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "installing"
    assert calls[0] == ["tconn", "127.0.0.1:10995"]
    assert calls[1] == ["list", "targets"]
    assert "file" in calls[2]


def test_push_reports_real_reason_when_tconn_fails(env, monkeypatch):
    uid = _bind_device("hf2@example.com")
    _release(env)
    _online(monkeypatch)
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append(list(args))
        if "tconn" in args[0]:
            return _Done(0, "[Fail]Connect failed")
        return _Done(0, "")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    assert "hdc 连接未就绪" in state["message"]
    assert "Connect failed" in state["message"]
    # 连接都没就绪，绝不能下发传包或误报 SHA256
    assert not any("file" in c for c in calls)
    assert "SHA256" not in state["message"]


def test_push_reports_real_reason_when_target_missing(env, monkeypatch):
    uid = _bind_device("hf3@example.com")
    _release(env)
    _online(monkeypatch)

    def runner(args, timeout=120.0):
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "[Empty]")
        return _Done(0, "")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    assert "未出现" in state["message"]
    assert "127.0.0.1:10995" in state["message"]


# ---------------------------------------------------------------- 2) 不再吞错
def test_connect_error_during_verify_is_not_reported_as_sha_mismatch(env, monkeypatch):
    uid = _bind_device("hf4@example.com")
    _release(env, data=b"ABC")
    _online(monkeypatch)

    def runner(args, timeout=120.0):
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _Done(0, "FileTransfer finish")
        if "sha256sum" in " ".join(args):
            return _Done(0, "[Fail]Device not founded or connected\n"
                            "[Fail]ExecuteCommand need connect-key? please confirm a device by help info")
        if "md5sum" in " ".join(args):
            return _Done(0, "[Fail]Device not founded or connected")
        if "cksum" in " ".join(args):
            return _Done(0, "[Fail]Device not founded or connected")
        if "stat -c" in " ".join(args):
            return _Done(0, "[Fail]Device not founded or connected")
        if "wc -c" in " ".join(args):
            return _Done(0, "[Fail]Device not founded or connected")
        return _Done(0, "ok")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    # 失败原因必须带手机端真实输出，而不是笼统「SHA256 不一致」
    assert "need connect-key" in state["message"] or "Device not founded" in state["message"]


# ---------------------------------------------------------------- 3) 降级校验
def test_verify_falls_back_to_md5_when_sha256sum_missing(env, monkeypatch):
    uid = _bind_device("hf5@example.com")
    data = b"MD5-FALLBACK-BYTES"
    _release(env, data=data)
    _online(monkeypatch)
    expected_md5 = hashlib.md5(data).hexdigest()  # noqa: S324

    def runner(args, timeout=120.0):
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _Done(0, "FileTransfer finish")
        if "sha256sum" in " ".join(args):
            return _Done(0, "sha256sum: not found")
        if "md5sum" in " ".join(args):
            return _Done(0, f"{expected_md5}  /data/local/tmp/sfa_update.hap")
        return _Done(0, "ok")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "installing"


def test_verify_falls_back_to_cksum_and_size(env, monkeypatch):
    uid = _bind_device("hf6@example.com")
    data = b"CKSUM-FALLBACK-BYTES"
    _release(env, data=data)
    _online(monkeypatch)
    crc, size = upgrade.posix_cksum(data)

    def runner(args, timeout=120.0):
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _Done(0, "FileTransfer finish")
        if "sha256sum" in " ".join(args):
            return _Done(0, "sha256sum: not found")
        if "md5sum" in " ".join(args):
            return _Done(0, "md5sum: not found")
        if "cksum" in " ".join(args):
            return _Done(0, f"{crc} {size} /data/local/tmp/sfa_update.hap")
        if "stat -c" in " ".join(args):
            return _Done(0, str(size))
        return _Done(0, "ok")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "installing"


def test_cksum_mismatch_reports_real_numbers(env, monkeypatch):
    uid = _bind_device("hf7@example.com")
    data = b"CKSUM-BAD"
    _release(env, data=data)
    _online(monkeypatch)
    _, size = upgrade.posix_cksum(data)
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append(list(args))
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _Done(0, "FileTransfer finish")
        if "sha256sum" in " ".join(args):
            return _Done(0, "sha256sum: not found")
        if "md5sum" in " ".join(args):
            return _Done(0, "md5sum: not found")
        if "cksum" in " ".join(args):
            return _Done(0, f"1 {size} /data/local/tmp/sfa_update.hap")
        if "stat -c" in " ".join(args):
            return _Done(0, str(size))
        if "rm" in " ".join(args):
            return _Done(0, "removed")
        return _Done(0, "ok")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    assert "cksum 不一致" in state["message"]
    assert not any("nohup" in " ".join(c) for c in calls)


def test_size_mismatch_reports_bytes(env, monkeypatch):
    uid = _bind_device("hf8@example.com")
    data = b"SIZE-BAD"
    _release(env, data=data)
    _online(monkeypatch)

    def runner(args, timeout=120.0):
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _Done(0, "FileTransfer finish")
        if "sha256sum" in " ".join(args):
            return _Done(0, "sha256sum: not found")
        if "md5sum" in " ".join(args):
            return _Done(0, "md5sum: not found")
        if "cksum" in " ".join(args):
            return _Done(0, "123 3 /data/local/tmp/sfa_update.hap")
        if "stat -c" in " ".join(args):
            return _Done(0, "3")
        return _Done(0, "ok")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    assert "字节数不符" in state["message"]


# ---------------------------------------------------------------- 4) 超时与日志
def test_file_send_uses_long_timeout_and_logs_elapsed(env, monkeypatch):
    uid = _bind_device("hf9@example.com")
    meta = _release(env)
    _online(monkeypatch)
    seen: dict[str, float] = {}
    logs: list[str] = []

    def runner(args, timeout=120.0):
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            seen["timeout"] = timeout
            return _Done(0, "FileTransfer finish, Size:7")
        if "sha256sum" in " ".join(args):
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        return _Done(0, "ok")

    upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner, logger=logs.append)
    assert seen["timeout"] >= 180.0
    joined = "\n".join(logs)
    assert "file send 返回码 0" in joined
    assert "耗时" in joined


def test_failure_message_carries_device_output(env, monkeypatch):
    uid = _bind_device("hf10@example.com")
    _release(env, data=b"X")
    _online(monkeypatch)

    def runner(args, timeout=120.0):
        if "tconn" in args[0]:
            return _Done(0, "[Info]Target is connected, repeat operation")
        if "list" in args[0]:
            return _Done(0, "127.0.0.1:10995")
        if "file" in " ".join(args):
            return _Done(1, "", "Transfer Stop at:1024/7(Bytes), Reason: transfer error")
        return _Done(0, "ok")

    state = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert state["status"] == "failed"
    assert "Transfer Stop" in state["message"]


# ---------------------------------------------------------------- 5) Web 交互
def test_release_js_no_blocking_dialogs_and_has_progress():
    js = (ROOT / "sfa_web" / "static" / "release.js").read_text(encoding="utf-8")
    assert "window.confirm" not in js
    assert "window.alert" not in js
    for token in ("推送中…", "传包中", "校验中", "安装重启中", "已完成", "星空助手",
                  "relConfirmMask", "btnPushUpgrade"):
        assert token in js, f"release.js 缺少 {token}"
    assert "鸿蒙星空" not in js


def test_connect_template_copy_fixed():
    # Gate 12A：蓝色提示框已删除，重启说明仅保留在页内确认弹窗（release.js）
    html = (ROOT / "sfa_web" / "templates" / "status.html").read_text(encoding="utf-8")
    assert "鸿蒙星空会被重启" not in html
    assert 'id="relNotice"' not in html
    js = (ROOT / "sfa_web" / "static" / "release.js").read_text(encoding="utf-8")
    assert "星空助手会被重启" in js
    assert "鸿蒙星空会被重启" not in js


def test_aux_log_channel_visible_without_task_session(env):
    from sfa_web.adapter.runner import TaskManager

    manager = TaskManager(data_root=env)
    assert manager.logs(1)["lines"] == []
    aux = manager.aux_logger(1)
    aux.log("开始推送客户端 v0.2.1（1000002）")
    payload = manager.logs(1, cursor=0)
    assert any("开始推送客户端" in line["text"] for line in payload["lines"])
    # 日志时间统一东八区
    assert payload["lines"][0]["time"]


@pytest.mark.parametrize("sample,expected", [
    (b"", (4294967295, 0)),
    (b"123456789", (930766865, 9)),
])
def test_posix_cksum_matches_system(sample, expected):
    assert upgrade.posix_cksum(sample) == expected
