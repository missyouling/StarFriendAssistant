"""Gate 14K-A：远程推送升级「安装包校验不一致」断连误判修复。

线上现象：`file send` 已成功传完 18MB HAP，紧接着 `sha256sum` / `md5sum` / `stat`
遇到无线 hdc 瞬态断连（`[Fail]Device not founded or connected` 或
`[Fail]ExecuteCommand need connect-key?`）或命令超时，旧逻辑直接判成
「手机端安装包校验不一致」并把已传好的包删掉。

修复契约：
  1. file send 之后的全部远端校验（sha256sum / md5sum / cksum / stat / wc）
     与 bm install 脱钩安装命令：遇到断连特征或超时，不判校验失败、不删包；
  2. 先自动 tconn 重连（最多 3 次，每次间隔 1–2 秒并 echo ok 确认），
     连接恢复后重新对手机端已传文件做校验；
  3. 只有明确读到手机端有效哈希 / 字节数且确实不一致时，才判校验不一致并清理；
     重试 3 次仍断连 → 明确报「手机连接中断，请稍后重试」。

覆盖：
  1. file send 后首次 sha256sum 返回 Device not founded → 自动重连 → 二次校验通过 → 继续安装；
  2. 真正哈希不匹配 → 中止并清理临时文件（不下发安装）；
  3. 重试 3 次仍断连（tconn 失败 / 重连成功但命令仍断连）→ 报连接中断、不删包、不安装；
  4. 校验命令超时 → 同样自动重连重试；
  5. bm install 脱钩安装命令遇到断连 → 自动重连后重新下发；
  6. 重连必须确认 `echo ok`，间隔在 1–2 秒之间。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from sfa_web import app_release, db, upgrade

CONNECT_LOST = "[Fail]Device not founded or connected"
NEED_KEY = "[Fail]ExecuteCommand need connect-key? please confirm a device by help info"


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
        "release_notes": "gate14ka",
        "updated_at": int(time.time()),
    }
    (folder / app_release.META_NAME).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def _online(monkeypatch, up: bool = True):
    from sfa_web import tunnel

    monkeypatch.setattr(tunnel, "online", lambda _p: up)


def _fast_sleep(monkeypatch) -> list[float]:
    """拦截重连退避 sleep：记录间隔并立即返回（避免单测空等）。"""
    delays: list[float] = []

    def fake_sleep(seconds: float) -> None:
        delays.append(float(seconds))

    monkeypatch.setattr(upgrade.time, "sleep", fake_sleep)
    return delays


def _is_install(args) -> bool:
    return "nohup" in " ".join(str(a) for a in args)


def _is_cleanup(args) -> bool:
    joined = " ".join(str(a) for a in args)
    return "rm" in [str(a) for a in args] and "sfa_update.hap" in joined


def _is_verify_sha(args) -> bool:
    return "shell" in args and any("sha256sum" in str(a) for a in args)


def _is_echo_ok(args) -> bool:
    joined = " ".join(str(a) for a in args)
    return "shell" in args and "echo ok" in joined


def _is_tconn(args) -> bool:
    return bool(args) and str(args[0]) == "tconn"


# ================================================================ 1) 断连 → 自动重连 → 二次校验通过
def test_first_sha256_connect_loss_auto_reconnects_and_installs(env, monkeypatch):
    uid = _bind_device("g14ka1@example.com")
    meta = _release(env)
    _online(monkeypatch)
    delays = _fast_sleep(monkeypatch)
    calls: list[list[str]] = []
    state = {"sent": False, "sha_calls": 0, "tconn_after_send": 0}

    def runner(args, timeout=120.0):
        calls.append([str(a) for a in args])
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            if state["sent"]:
                state["tconn_after_send"] += 1
            return _Done(0, "[Info]Target is connected, repeat operation")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            state["sent"] = True
            return _Done(0, "FileTransfer finish, Size:7")
        if _is_echo_ok(args):
            return _Done(0, "ok")
        if _is_verify_sha(args):
            state["sha_calls"] += 1
            if state["sha_calls"] == 1:
                # file send 刚成功，无线 hdc 瞬态断连：不是哈希不一致
                return _Done(0, f"{CONNECT_LOST}\n{NEED_KEY}")
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        if _is_install(args):
            return _Done(0, "ok")
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "installing"
    assert state["sha_calls"] >= 2, "首次 sha256sum 断连后必须重连并重新校验"
    assert state["tconn_after_send"] >= 1, "断连后必须自动调用 tconn 重连"
    assert any(_is_echo_ok(c) for c in calls), "重连后必须用 echo ok 确认连接恢复"
    # 不是校验失败：不能清理已传好的包
    assert not any(_is_cleanup(c) for c in calls)
    assert any(_is_install(c) for c in calls)
    # 重试间隔必须在 1–2 秒之间
    assert delays and all(1.0 <= d <= 2.0 for d in delays), f"重连间隔越界：{delays}"


# ================================================================ 2) 真正哈希不匹配 → 中止并清理
def test_real_sha_mismatch_still_aborts_and_cleans(env, monkeypatch):
    uid = _bind_device("g14ka2@example.com")
    _release(env, data=b"REAL-BYTES")
    _online(monkeypatch)
    _fast_sleep(monkeypatch)
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append([str(a) for a in args])
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            return _Done(0, "[Info]Target is connected, repeat operation")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            return _Done(0, "FileTransfer finish")
        if _is_verify_sha(args):
            # 明确读到手机端有效哈希，但内容确实与服务端不一致
            return _Done(0, f"{'f' * 64}  /data/local/tmp/sfa_update.hap")
        if _is_install(args):
            return _Done(0, "ok")
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "failed"
    assert "校验不一致" in result["message"]
    assert "SHA256 不一致" in result["message"]
    # 明确不一致才删包清理，且绝不下发安装命令
    assert any(_is_cleanup(c) for c in calls)
    assert not any(_is_install(c) for c in calls)
    # 真正的哈希不一致不应触发重连
    assert not any(_is_echo_ok(c) for c in calls)


# ================================================================ 3) 重试 3 次仍断连 → 明确报连接中断
def test_persistent_connect_loss_reports_interrupted_not_mismatch(env, monkeypatch):
    uid = _bind_device("g14ka3@example.com")
    _release(env)
    _online(monkeypatch)
    delays = _fast_sleep(monkeypatch)
    calls: list[list[str]] = []
    state = {"sent": False}

    def runner(args, timeout=120.0):
        calls.append([str(a) for a in args])
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            # 步骤 0 的初始连接正常；file send 成功之后无线 hdc 彻底掉线（tconn 也失败）
            if not state["sent"]:
                return _Done(0, "[Info]Target is connected, repeat operation")
            return _Done(0, "[Fail]Connect failed")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            state["sent"] = True
            return _Done(0, "FileTransfer finish, Size:7")
        if _is_verify_sha(args):
            return _Done(0, f"{CONNECT_LOST}\n{NEED_KEY}")
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "failed"
    assert "手机连接中断，请稍后重试" in result["message"]
    # 不得误报成校验不一致，也不得删除已传包 / 下发安装
    assert "校验不一致" not in result["message"]
    assert not any(_is_cleanup(c) for c in calls)
    assert not any(_is_install(c) for c in calls)
    # file send 之后最多重试 tconn 3 次，且每次间隔 1–2 秒
    after_send_tconn = [c for c in calls if _is_tconn(c)]
    assert len(after_send_tconn) == 4  # 1 次步骤 0 + 3 次重连重试
    assert len(delays) == 3 and all(1.0 <= d <= 2.0 for d in delays)


def test_reconnect_succeeds_but_command_still_lost_reports_interrupted(env, monkeypatch):
    """tconn/echo ok 恢复成功，但校验命令仍返回断连 → 3 次后按连接中断处理。"""
    uid = _bind_device("g14ka4@example.com")
    _release(env)
    _online(monkeypatch)
    delays = _fast_sleep(monkeypatch)
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append([str(a) for a in args])
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            return _Done(0, "[Info]Target is connected, repeat operation")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            return _Done(0, "FileTransfer finish")
        if _is_echo_ok(args):
            return _Done(0, "ok")
        if _is_verify_sha(args):
            return _Done(0, CONNECT_LOST)
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "failed"
    assert "手机连接中断，请稍后重试" in result["message"]
    assert not any(_is_cleanup(c) for c in calls)
    assert not any(_is_install(c) for c in calls)
    # 每次重连成功后都要重新校验（首次 + 3 次重试）
    assert sum(1 for c in calls if _is_verify_sha(c)) == 4
    assert len(delays) == 3


# ================================================================ 4) 校验命令超时 → 自动重连重试
def test_verify_timeout_auto_reconnects_and_succeeds(env, monkeypatch):
    uid = _bind_device("g14ka5@example.com")
    meta = _release(env)
    _online(monkeypatch)
    delays = _fast_sleep(monkeypatch)
    state = {"sha_calls": 0, "echo_calls": 0}
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append([str(a) for a in args])
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            return _Done(0, "[Info]Target is connected, repeat operation")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            return _Done(0, "FileTransfer finish")
        if _is_echo_ok(args):
            state["echo_calls"] += 1
            return _Done(0, "ok")
        if _is_verify_sha(args):
            state["sha_calls"] += 1
            if state["sha_calls"] == 1:
                raise TimeoutError("hdc 命令超时 60s")
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "installing"
    assert state["sha_calls"] == 2
    assert state["echo_calls"] >= 1
    assert len(delays) == 1 and 1.0 <= delays[0] <= 2.0
    assert not any(_is_cleanup(c) for c in calls)


# ================================================================ 5) bm install 步骤断连 → 重连重发
def test_install_step_connect_loss_reconnects_and_resends(env, monkeypatch):
    uid = _bind_device("g14ka6@example.com")
    meta = _release(env)
    _online(monkeypatch)
    delays = _fast_sleep(monkeypatch)
    state = {"install_calls": 0}
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append([str(a) for a in args])
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            return _Done(0, "[Info]Target is connected, repeat operation")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            return _Done(0, "FileTransfer finish")
        if _is_echo_ok(args):
            return _Done(0, "ok")
        if _is_verify_sha(args):
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        if _is_install(args):
            state["install_calls"] += 1
            if state["install_calls"] == 1:
                return _Done(0, NEED_KEY)
            return _Done(0, "ok")
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "installing"
    assert state["install_calls"] == 2
    assert len(delays) == 1 and 1.0 <= delays[0] <= 2.0
    # 安装重试前必须 echo ok 确认连接恢复，且不清理已校验通过的文件
    assert any(_is_echo_ok(c) for c in calls)
    assert not any(_is_cleanup(c) for c in calls)


def test_install_step_persistent_loss_reports_interrupted(env, monkeypatch):
    uid = _bind_device("g14ka7@example.com")
    meta = _release(env)
    _online(monkeypatch)
    delays = _fast_sleep(monkeypatch)
    calls: list[list[str]] = []

    def runner(args, timeout=120.0):
        calls.append([str(a) for a in args])
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            return _Done(0, "[Info]Target is connected, repeat operation")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            return _Done(0, "FileTransfer finish")
        if _is_echo_ok(args):
            return _Done(0, "ok")
        if _is_verify_sha(args):
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        if _is_install(args):
            return _Done(0, CONNECT_LOST)
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "failed"
    assert "手机连接中断，请稍后重试" in result["message"]
    assert len(delays) == 3


# ================================================================ 6) 重连必须 echo ok 确认
def test_reconnect_requires_echo_ok_confirmation(env, monkeypatch):
    uid = _bind_device("g14ka8@example.com")
    meta = _release(env)
    _online(monkeypatch)
    delays = _fast_sleep(monkeypatch)
    state = {"echo_calls": 0, "sha_calls": 0}

    def runner(args, timeout=120.0):
        joined = " ".join(str(a) for a in args)
        if _is_tconn(args):
            return _Done(0, "[Info]Target is connected, repeat operation")
        if args and str(args[0]) == "list":
            return _Done(0, "127.0.0.1:10995")
        if "file" in joined and "send" in joined:
            return _Done(0, "FileTransfer finish")
        if _is_echo_ok(args):
            state["echo_calls"] += 1
            if state["echo_calls"] == 1:
                # 第一次 echo ok 仍断连（tconn 返回成功但通道未恢复）→ 不算恢复
                return _Done(0, CONNECT_LOST)
            return _Done(0, "ok")
        if _is_verify_sha(args):
            state["sha_calls"] += 1
            if state["sha_calls"] == 1:
                return _Done(0, CONNECT_LOST)
            return _Done(0, f"{meta['sha256']}  /data/local/tmp/sfa_update.hap")
        return _Done(0, "ok")

    result = upgrade.push_upgrade(user_id=uid, task={"running": False}, runner=runner)
    assert result["status"] == "installing"
    # echo ok 未确认 ≠ 连接恢复：需要再次重试，两次间隔都在 1–2 秒
    assert state["echo_calls"] == 2
    assert state["sha_calls"] == 2
    assert len(delays) == 2 and all(1.0 <= d <= 2.0 for d in delays)
