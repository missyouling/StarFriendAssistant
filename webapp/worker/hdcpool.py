"""每个用户一个独立的 hdc server 进程。

hdc 客户端默认连本机 8710 上的同一个 hdc server：所有用户的设备表、会话、
文件传输都挤在一个进程里，几十个人同时跑时会互相排队，甚至出现 A 的命令
排到 B 的会话后面。

这里按用户分配固定的 server 端口（OHOS_HDC_SERVER_PORT），每个用户独占一个
hdc server 进程：
- 设备表隔离：A 看不到 B 的手机；
- 调用隔离：每个用户的 hdc 命令有自己的调度队列；
- 空闲回收：10 分钟没动静的 server 会被兜底线程 kill 掉，不占内存。
"""
from __future__ import annotations

import atexit
import os
import socket
import subprocess
import threading
import time

PORT_BASE = int(os.environ.get("SFA_HDC_PORT_BASE", "20000"))
IDLE_SECONDS = int(os.environ.get("SFA_HDC_IDLE", "600"))
TMP_ROOT = os.environ.get("SFA_HDC_TMP", "/tmp/sfa-hdc")


class Endpoint:
    """一个用户独占的 hdc server：端口、私有 TMPDIR、环境变量、串行锁。

    hdc 用 $TMPDIR/.HDCServer.pid 这个互斥文件保证「一台机器只跑一个 server」，
    所以只改端口是不够的（第二个 server 会报 Other instance already running）。
    把 TMPDIR 也切开，每个用户的 server 才算真正独立。
    """

    def __init__(self, user_id: int, hdc_bin: str):
        self.user_id = int(user_id)
        self.hdc = hdc_bin
        self.port = PORT_BASE + self.user_id
        self.tmpdir = os.path.join(TMP_ROOT, str(self.user_id))
        try:
            os.makedirs(self.tmpdir, exist_ok=True)
        except Exception:
            pass
        self.env = dict(os.environ)
        self.env["OHOS_HDC_SERVER_PORT"] = str(self.port)
        self.env["TMPDIR"] = self.tmpdir
        self.env.setdefault("OHOS_HDC_LOG_LEVEL", "4")
        self.lock = threading.RLock()
        self.last_used = time.time()
        self._server = False

    # ---------- 进程 ----------
    def _alive(self) -> bool:
        sock = socket.socket()
        sock.settimeout(1.0)
        try:
            return sock.connect_ex(("127.0.0.1", self.port)) == 0
        finally:
            sock.close()

    def release(self) -> bool:
        """长等待期把本用户的 hdc server 停掉，真正释放内存；用时再 ensure_server 拉起。"""
        with self.lock:
            if not self._alive():
                self._server = False
                return True
            try:
                subprocess.run([self.hdc, "kill"], env=self.env, capture_output=True,
                               text=True, timeout=20, check=False)
            except Exception:
                return False
            for _ in range(30):
                if not self._alive():
                    self._server = False
                    return True
                time.sleep(0.1)
            self._server = False
            return not self._alive()

    def alive(self) -> bool:
        """轻量探活：设备层每条命令前都可以问一次，不启动新进程。"""
        return self._alive()

    def restart(self) -> bool:
        """重置本账号的 hdc server，清掉已经失效的目标 session。

        手机侧 frp/hdc 抖动后，旧 server 里可能留着半死的 target；只反复
        tconn 会一直回 [Empty]。这里先 kill 再拉起，给重连一个干净起点。
        """
        with self.lock:
            try:
                subprocess.run([self.hdc, "kill"], env=self.env, capture_output=True,
                               text=True, timeout=20, check=False)
            except Exception:
                pass
            for _ in range(30):
                if not self._alive():
                    break
                time.sleep(0.1)
            self._server = False
            self.last_used = time.time()
            try:
                self.ensure_server()
            except Exception:
                return False
            return self._alive()

    def ensure_server(self) -> None:
        with self.lock:
            self.last_used = time.time()
            if self._alive():
                self._server = True
                return
            # 私有 TMPDIR + 私有端口：这个 start 只会拉起/重启本用户自己的 server
            try:
                subprocess.run([self.hdc, "start"], env=self.env, capture_output=True,
                               text=True, timeout=40, check=False)
            except Exception:
                pass
            for _ in range(30):
                if self._alive():
                    break
                time.sleep(0.1)
            if not self._alive():
                # start 偶尔不顶用，退回到直接拉起 daemon
                try:
                    subprocess.Popen([self.hdc, "-m", "-s", f"::ffff:127.0.0.1:{self.port}"],
                                     env=self.env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                     start_new_session=True)
                except Exception:
                    pass
                for _ in range(30):
                    if self._alive():
                        break
                    time.sleep(0.1)
            self._server = True
            self.last_used = time.time()

    def shutdown(self) -> None:
        with self.lock:
            if not self._server:
                return
            self._server = False
            try:
                subprocess.run([self.hdc, "kill"], env=self.env, capture_output=True,
                               text=True, timeout=20, check=False)
            except Exception:
                pass

    # ---------- 调用 ----------
    def run(self, args, timeout: int = 60) -> tuple[int, str]:
        with self.lock:
            self.last_used = time.time()
            self.ensure_server()
            try:
                p = subprocess.run([self.hdc] + list(args), env=self.env, capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", timeout=timeout)
            finally:
                self.last_used = time.time()
            return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()

    def touch(self) -> None:
        self.last_used = time.time()


_POOL: dict[tuple[int, str], Endpoint] = {}
_POOL_LOCK = threading.Lock()
_REAPER: threading.Thread | None = None


def _reap_once() -> None:
    now = time.time()
    with _POOL_LOCK:
        items = list(_POOL.items())
    for key, ep in items:
        if now - ep.last_used < IDLE_SECONDS:
            continue
        with _POOL_LOCK:
            _POOL.pop(key, None)
        try:
            ep.shutdown()
        except Exception:
            pass


def _reaper_loop() -> None:
    while True:
        time.sleep(60)
        try:
            _reap_once()
        except Exception:
            pass


def endpoint_for(user_id: int, hdc_bin: str | None = None) -> Endpoint:
    hdc_bin = hdc_bin or os.environ.get("SFA_HDC", "/opt/sfa/bin/hdc")
    key = (int(user_id), hdc_bin)
    with _POOL_LOCK:
        ep = _POOL.get(key)
        if ep is None:
            ep = Endpoint(user_id, hdc_bin)
            _POOL[key] = ep
        global _REAPER
        if _REAPER is None or not _REAPER.is_alive():
            _REAPER = threading.Thread(target=_reaper_loop, name="hdc-reaper", daemon=True)
            _REAPER.start()
    return ep


def release(user_id: int, hdc_bin: str | None = None) -> None:
    hdc_bin = hdc_bin or os.environ.get("SFA_HDC", "/opt/sfa/bin/hdc")
    with _POOL_LOCK:
        ep = _POOL.pop((int(user_id), hdc_bin), None)
    if ep is not None:
        try:
            ep.shutdown()
        except Exception:
            pass


def stats() -> list[dict]:
    with _POOL_LOCK:
        items = list(_POOL.items())
    return [{"user_id": ep.user_id, "port": ep.port,
             "alive": ep._alive(), "idle": round(time.time() - ep.last_used)}
            for _, ep in items]


@atexit.register
def _shutdown_all() -> None:
    with _POOL_LOCK:
        items = list(_POOL.values())
        _POOL.clear()
    for ep in items:
        try:
            ep.shutdown()
        except Exception:
            pass
