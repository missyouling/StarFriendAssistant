"""进程内事件总线（Gate 7B）：配置变更 / 任务启停 / 隧道状态按账号广播。

为什么自己写而不是引三方库：单实例部署，只需要「按用户订阅 + 毫秒级唤醒」，
不引入 Redis/消息队列依赖。三个消费方共用同一总线：
  - Web 端 SSE `/api/v1/events/stream`：每个连接一个 asyncio.Queue；
  - 鸿蒙 App 前台长轮询 `/api/v1/events/poll`：挂起等待 asyncio.Event；
  - 任务线程（后台线程）发布事件：通过 `loop.call_soon_threadsafe` 唤醒。

线程安全：订阅/发布可能来自不同线程（任务线程 / 请求线程），所有共享结构
由 `threading.Lock` 保护；等待侧只在事件循环线程操作 asyncio 原语。
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

_lock = threading.Lock()
_queues: dict[int, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
_waiters: dict[int, list[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
_seq = 0


def _next_seq() -> int:
    global _seq
    with _lock:
        _seq += 1
        return _seq


def publish(user_id: int, event: dict[str, Any]) -> dict[str, Any]:
    """广播事件：线程安全，可在任意线程调用。"""
    payload = {
        "seq": _next_seq(),
        "at": int(time.time()),
        **event,
    }
    with _lock:
        queues = list(_queues.get(int(user_id), ()))
        waiters = list(_waiters.get(int(user_id), ()))
    for loop, queue in queues:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, payload)
        except RuntimeError:  # 事件循环已关闭（连接已断）
            pass
    for loop, waiter in waiters:
        try:
            loop.call_soon_threadsafe(waiter.set)
        except RuntimeError:
            pass
    return payload


async def subscribe(user_id: int) -> asyncio.Queue:
    """订阅该账号的事件；返回的队列由调用方在断开时 `unsubscribe`。"""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    with _lock:
        _queues.setdefault(int(user_id), set()).add((loop, queue))
    return queue


def unsubscribe(user_id: int, queue: asyncio.Queue) -> None:
    with _lock:
        bucket = _queues.get(int(user_id))
        if not bucket:
            return
        for item in list(bucket):
            if item[1] is queue:
                bucket.discard(item)
        if not bucket:
            _queues.pop(int(user_id), None)


async def wait_for_event(user_id: int, timeout: float) -> bool:
    """挂起等待该账号有新事件；超时返回 False。用于长轮询毫秒级唤醒。"""
    loop = asyncio.get_running_loop()
    waiter = asyncio.Event()
    entry = (loop, waiter)
    with _lock:
        _waiters.setdefault(int(user_id), []).append(entry)
    try:
        await asyncio.wait_for(waiter.wait(), timeout=max(0.1, float(timeout)))
        return True
    except TimeoutError:
        return False
    finally:
        with _lock:
            bucket = _waiters.get(int(user_id))
            if bucket and entry in bucket:
                bucket.remove(entry)
            if bucket is not None and not bucket:
                _waiters.pop(int(user_id), None)


def reset() -> None:
    """测试用：清空所有订阅与等待者。"""
    global _seq
    with _lock:
        _queues.clear()
        _waiters.clear()
        _seq = 0
