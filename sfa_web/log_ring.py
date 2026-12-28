"""Gate 14G：每用户 500 条全局循环运行日志（FIFO，跨轮次持久化，可真正清空）。

背景：旧实现把日志放在 `TaskSession` 的内存 deque 中，新一轮任务启动会创建新会话，
旧日志随之丢失；「清空日志」只清浏览器本地缓冲，切页/刷新后再次从服务端拉回。
现在改为按用户维护一份最多 500 条的全局循环日志：
  - 所有会话（种植任务 / 系统升级等 aux 通道）写入同一份日志；
  - 落盘到 `data_dir/users/<uid>/logs_ring.json`，容器重启不丢；
  - 超出 500 条自动淘汰最旧记录（FIFO）；
  - 清空（clear）会物理清空日志并设置清空水位线 `cleared_seq`，在清空前产生的日志
    不会因刷新 / 切页被重新拉回；之后产生的新日志使用持续递增的 seq 继续追加。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

MAX_LINES = 500               # 默认日志条数上限（Gate 21G：允许用户配置 100~5000）
MIN_LINE_LIMIT = 100
MAX_LINE_LIMIT = 5000
DEFAULT_LINE_LIMIT = 500
PRESET_LINE_LIMITS = (200, 500, 1000, 2000)
RING_FILE_NAME = "logs_ring.json"
MAX_TEXT_LEN = 2000


def normalize_line_limit(value: Any) -> int:
    """把日志条数上限规范到 100~5000（非法值回退默认 500）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LINE_LIMIT
    if isinstance(value, bool):
        return DEFAULT_LINE_LIMIT
    return max(MIN_LINE_LIMIT, min(MAX_LINE_LIMIT, number))


def log_lines_limit_for(user_id: int) -> int:
    """读取用户设置中的日志条数上限（默认 500，异常回退默认值）。"""
    try:
        from . import user_settings
        raw = user_settings.get(int(user_id))["settings"].get("log_lines_limit")
        return normalize_line_limit(raw if raw is not None else DEFAULT_LINE_LIMIT)
    except Exception:  # noqa: BLE001 - 设置读取失败按默认上限
        return DEFAULT_LINE_LIMIT


def shanghai_hms(stamp: int) -> str:
    """epoch 秒 → 东八区 HH:MM:SS（与 Web / App 展示口径一致）。"""
    sec = int(stamp) + 8 * 3600
    h = (sec // 3600) % 24
    m = (sec // 60) % 60
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


class UserLogRing:
    """单个用户的全局循环日志（线程安全，持久化为紧凑 JSON）。"""

    def __init__(self, path: Path, max_lines: int = MAX_LINES):
        self.path = Path(path)
        self.max_lines = max(1, int(max_lines))
        self._lock = threading.RLock()
        self._seq = 0
        self._cleared = 0
        # 每项为 (seq, at, text)，始终按 seq 递增，长度不超过 max_lines
        self._lines: list[tuple[int, int, str]] = []
        self._load()

    # ------------------------------------------------------------------ 持久化
    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        try:
            self._seq = max(0, int(data.get("seq") or 0))
            self._cleared = max(0, int(data.get("cleared") or 0))
        except (TypeError, ValueError):
            self._seq = 0
            self._cleared = 0
        items: list[tuple[int, int, str]] = []
        for entry in data.get("lines") or []:
            if not isinstance(entry, list) or len(entry) < 3:
                continue
            try:
                items.append((int(entry[0]), int(entry[1]), str(entry[2])))
            except (TypeError, ValueError):
                continue
        items.sort(key=lambda it: it[0])
        self._lines = items[-self.max_lines:]

    def _save(self) -> None:
        payload = {
            "seq": self._seq,
            "cleared": self._cleared,
            "lines": [list(it) for it in self._lines],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(self.path.suffix + ".tmp")
            temp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8")
            os.replace(temp, self.path)
        except OSError:
            # 日志落盘失败不影响业务，内存日志仍然可用
            pass

    def set_max_lines(self, max_lines: int) -> None:
        """Gate 21G：运行时调整环形缓冲条数上限（放大保留历史，缩小立即裁剪最旧）。"""
        limit = normalize_line_limit(max_lines)
        with self._lock:
            if limit == self.max_lines:
                return
            self.max_lines = limit
            if len(self._lines) > limit:
                self._lines = self._lines[-limit:]
            self._save()

    # ------------------------------------------------------------------ 读写
    def append(self, text: str, *, at: int | None = None) -> int:
        stamp = int(time.time()) if at is None else int(at)
        body = str(text)[:MAX_TEXT_LEN]
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._lines.append((seq, stamp, body))
            if len(self._lines) > self.max_lines:
                self._lines = self._lines[-self.max_lines:]
            self._save()
            return seq

    def tail(self, cursor: int = 0, limit: int | None = None) -> dict[str, Any]:
        """返回 seq > max(cursor, cleared_seq) 的日志，最多 limit 条（默认使用缓冲上限）。"""
        try:
            cur = max(0, int(cursor or 0))
        except (TypeError, ValueError):
            cur = 0
        if limit is None:
            lim = self.max_lines
        else:
            try:
                lim = max(1, min(int(limit), self.max_lines))
            except (TypeError, ValueError):
                lim = self.max_lines
        with self._lock:
            floor = max(cur, self._cleared)
            picked = [it for it in self._lines if it[0] > floor][-lim:]
            seq_now = self._seq
        lines = [
            {"seq": seq, "at": at, "ts": at, "time": shanghai_hms(at), "text": text}
            for seq, at, text in picked
        ]
        return {"lines": lines, "cursor": seq_now, "total": len(self._lines),
                "max": self.max_lines, "cleared_seq": self._cleared}

    def clear(self) -> dict[str, Any]:
        """真正清空该用户日志：清空内存与落盘记录，并写入清空水位线。"""
        with self._lock:
            self._cleared = self._seq
            self._lines = []
            self._save()
            return {"cursor": self._seq, "cleared_seq": self._cleared, "lines": 0}


def attach_task_manager(manager: Any, data_root: Path) -> None:
    """Gate 14G：在不修改冻结目录 sfa_web/adapter/ 的前提下，为 TaskManager 挂载全局循环日志。

    通过实例级包装把每个会话（种植任务 / aux 系统通道）的 log 写入同一份 500 条
    用户级循环日志，并把 `logs()` / `clear_logs()` 切到该权威日志源；幂等可重复调用。
    """
    if getattr(manager, "_log_ring_attached", False):
        return
    manager._log_ring_attached = True  # type: ignore[attr-defined]
    rings: dict[int, UserLogRing] = {}
    lock = threading.RLock()

    def ring_for(user_id: int) -> UserLogRing:
        uid = int(user_id)
        with lock:
            ring = rings.get(uid)
            if ring is None:
                folder = Path(data_root) / str(uid)
                ring = UserLogRing(folder / RING_FILE_NAME)
                rings[uid] = ring
            # Gate 21G：实时同步用户设置的日志条数上限（后端缓冲上限）
            try:
                ring.set_max_lines(log_lines_limit_for(uid))
            except Exception:  # noqa: BLE001
                pass
            return ring

    def bind_session(session: Any, user_id: int) -> Any:
        if session is None or getattr(session, "_log_ring_bound", False):
            return session
        session._log_ring_bound = True  # type: ignore[attr-defined]
        ring = ring_for(user_id)
        # 任务线程在 start() 返回前就已启动，可能已有早期日志写入会话本地缓冲；
        # 先在同一把锁内取快照并接管 log，再把这些早期日志补写进全局日志，避免丢失或重复。
        with session._lock:  # noqa: SLF001
            early = list(session._logs)  # noqa: SLF001
            original = session.log

            def log(text: str, _original: Any = original, _ring: UserLogRing = ring,
                    _uid: int = int(user_id)) -> None:
                _original(text)
                try:
                    # Gate 21G：设置变更后立即同步缓冲上限（set_max_lines 相等时零开销返回）
                    _ring.set_max_lines(log_lines_limit_for(_uid))
                    _ring.append(text)
                except Exception:  # noqa: BLE001 - 全局日志失败绝不影响任务
                    pass

            session.log = log
        for _seq, at, text in early:
            try:
                ring.append(text, at=at)
            except Exception:  # noqa: BLE001
                pass
        return session

    original_aux = manager.aux_logger
    original_start = manager.start

    def aux_logger(user_id: int) -> Any:
        return bind_session(original_aux(user_id), user_id)

    def start(user_id: int, options: dict[str, Any]) -> Any:
        return bind_session(original_start(user_id, options), user_id)

    def logs(user_id: int, cursor: int = 0, limit: int | None = None) -> dict[str, Any]:
        return ring_for(user_id).tail(cursor, limit)

    def clear_logs(user_id: int) -> dict[str, Any]:
        uid = int(user_id)
        result = ring_for(uid).clear()
        try:
            with manager._lock:  # noqa: SLF001 - 同应用层清理会话内存副本
                sessions = [manager._sessions.get(uid), manager._aux.get(uid)]  # noqa: SLF001
            for sess in sessions:
                if sess is None:
                    continue
                with sess._lock:  # noqa: SLF001
                    sess._logs.clear()  # noqa: SLF001
        except Exception:  # noqa: BLE001
            pass
        return result

    manager.aux_logger = aux_logger
    manager.start = start
    manager.logs = logs
    manager.clear_logs = clear_logs
