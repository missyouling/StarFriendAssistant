"""校准会话：把 main 分支的 tkinter 交互搬成 Web/App 可用的 HTTP 会话。

main 的流程是「回调式」的（choose_corners / confirm 都是阻塞等待用户点完），
Web 无法阻塞，所以拆成三段式状态机：

    begin  → 截图 + 建会话，返回会话 id 与图片
    fit    → 收到四角（或作物图标点），调 main 原生算法算出候选
    commit → 用户核对编号预览后确认，写入持久化

会话只存在内存（进程内 dict），带 TTL，避免长期占用。
"""
from __future__ import annotations

import base64
import io
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

SESSION_TTL = 600.0        # 10 分钟，超时作废
MAX_SESSIONS = 32


class CalibrationError(RuntimeError):
    """校准流程中的可读错误。"""


@dataclass
class Session:
    id: str
    user_id: int
    kind: str                     # 'corners' | 'seed'
    image: Any = None             # PIL.Image（真机原始截图）
    image_png: bytes = b''
    image_size: tuple[int, int] = (0, 0)
    created_at: float = field(default_factory=time.time)
    payload: dict[str, Any] = field(default_factory=dict)
    candidates: list[Any] = field(default_factory=list)
    previews: list[bytes] = field(default_factory=list)

    def expired(self) -> bool:
        return time.time() - self.created_at > SESSION_TTL


_LOCK = threading.Lock()
_SESSIONS: dict[str, Session] = {}


def _gc() -> None:
    """清理过期会话，并保证总量不超上限。"""
    dead = [k for k, v in _SESSIONS.items() if v.expired()]
    for key in dead:
        _SESSIONS.pop(key, None)
    if len(_SESSIONS) > MAX_SESSIONS:
        for key in sorted(_SESSIONS, key=lambda k: _SESSIONS[k].created_at)[:len(_SESSIONS) - MAX_SESSIONS]:
            _SESSIONS.pop(key, None)


def create(user_id: int, kind: str, image: Any, **payload: Any) -> Session:
    with _LOCK:
        _gc()
        session = Session(
            id=secrets.token_urlsafe(16),
            user_id=user_id,
            kind=kind,
            image=image,
            image_size=tuple(image.size),
            payload=dict(payload),
        )
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=88)
        session.image_png = buffer.getvalue()
        _SESSIONS[session.id] = session
        return session


def get(session_id: str, user_id: int) -> Session:
    with _LOCK:
        session = _SESSIONS.get(session_id)
    if session is None:
        raise CalibrationError("校准会话不存在或已过期，请重新发起")
    if session.user_id != user_id:
        raise CalibrationError("校准会话不属于当前用户")
    if session.expired():
        with _LOCK:
            _SESSIONS.pop(session_id, None)
        raise CalibrationError("校准会话已超时，请重新发起")
    return session


def drop(session_id: str) -> None:
    with _LOCK:
        _SESSIONS.pop(session_id, None)


def image_data_url(session: Session) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(session.image_png).decode()
