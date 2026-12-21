"""Gate 13A：任务在线时长唯一真相源（持久化，容器重启不丢失）。

口径
----
- **本次时长** `task_session_seconds`：当前种植任务本次连续在线运行的时长；
  任务未运行时为 0（前端展示 `--`）。
- **累计时长** `task_total_seconds`：用户注册后每次任务在线的总时长（含当前会话已运行部分）。

实现
----
- 每用户一行 `task_duration(user_id, session_started_at, last_settle_at, total_seconds)`；
- 任务启动时记 `session_started_at = now`、`last_settle_at = now`；
- 运行期间每满 60 秒把增量结算进 `total_seconds` 并推进 `last_settle_at`；
- 任务停止/断连时做最终结算（单次最多补记 `FINAL_SETTLE_CAP` 秒，避免容器重启停机时间被误计入）；
- Web 与 App 的状态接口（`/api/v1/metrics`）统一返回
  `task_session_seconds` / `task_total_seconds` / `task_session_started_at`。

线程安全：所有读写都是单条 SQLite 语句（WAL），并发 observe 最多重复结算 0 秒增量，不会重复累加。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from . import db

# 运行期间结算心跳间隔（秒）
SETTLE_INTERVAL_SECONDS = 60
# 停止/断连时最终结算单次最多补记秒数（防止容器重启停机时间被误计入）
FINAL_SETTLE_CAP_SECONDS = 120
# 后台结算线程周期（秒）
TICK_SECONDS = 30.0

_ticker_thread: threading.Thread | None = None
_ticker_started = False


def _row(user_id: int) -> dict[str, Any] | None:
    return db.q1("SELECT * FROM task_duration WHERE user_id = ?", (int(user_id),))


def snapshot(user_id: int, running: bool, *, now: int | None = None) -> dict[str, int]:
    """只读快照：不写库，返回三字段（当前运行中则把未结算增量实时计入展示值）。"""
    stamp = int(time.time()) if now is None else int(now)
    row = _row(user_id) or {}
    started = int(row.get("session_started_at") or 0)
    last = int(row.get("last_settle_at") or 0)
    total = int(row.get("total_seconds") or 0)
    if running and started > 0:
        session = max(0, stamp - started)
        live_total = total + max(0, stamp - last)
    else:
        session = 0
        live_total = total
    return {
        "task_session_seconds": int(session),
        "task_total_seconds": int(live_total),
        "task_session_started_at": int(started) if running else 0,
    }


def observe(user_id: int, running: bool, *, now: int | None = None) -> dict[str, int]:
    """任务状态观测：启动记起止、运行每 60 秒结算、停止最终结算。返回最新快照。"""
    stamp = int(time.time()) if now is None else int(now)
    uid = int(user_id)
    row = _row(uid)
    if row is None:
        if running:
            try:
                db.ex(
                    "INSERT OR IGNORE INTO task_duration"
                    " (user_id, session_started_at, last_settle_at, total_seconds, updated_at)"
                    " VALUES (?,?,?,?,?)",
                    (uid, stamp, stamp, 0, stamp),
                )
            except Exception:  # noqa: BLE001 - 并发插入冲突时下次观测再补
                pass
        return snapshot(uid, running, now=stamp)
    started = int(row.get("session_started_at") or 0)
    last = int(row.get("last_settle_at") or 0)
    total = int(row.get("total_seconds") or 0)
    if running:
        if started <= 0:
            db.ex(
                "UPDATE task_duration SET session_started_at = ?, last_settle_at = ?,"
                " updated_at = ? WHERE user_id = ?",
                (stamp, stamp, stamp, uid),
            )
        elif stamp - last >= SETTLE_INTERVAL_SECONDS:
            total += max(0, stamp - last)
            db.ex(
                "UPDATE task_duration SET total_seconds = ?, last_settle_at = ?,"
                " updated_at = ? WHERE user_id = ?",
                (total, stamp, stamp, uid),
            )
    elif started > 0:
        delta = min(max(0, stamp - last), FINAL_SETTLE_CAP_SECONDS)
        total += delta
        db.ex(
            "UPDATE task_duration SET session_started_at = 0, last_settle_at = 0,"
            " total_seconds = ?, updated_at = ? WHERE user_id = ?",
            (total, stamp, uid),
        )
    return snapshot(uid, running, now=stamp)


def active_user_ids() -> list[int]:
    """当前会话未结算（session_started_at > 0）的用户列表（后台 tick 用）。"""
    try:
        rows = db.q("SELECT user_id FROM task_duration WHERE session_started_at > 0")
        return [int(row["user_id"]) for row in rows]
    except Exception:  # noqa: BLE001
        return []


def tick_running(running_lookup: Any) -> None:
    """后台结算：对每个未结算用户查询当前是否仍在运行并 observe。"""
    for uid in active_user_ids():
        try:
            running = bool(running_lookup(uid))
        except Exception:  # noqa: BLE001 - 查询失败按未运行处理（会做封顶最终结算）
            running = False
        try:
            observe(uid, running)
        except Exception:  # noqa: BLE001 - 结算失败下轮再试
            pass


def _loop() -> None:
    from . import app as app_module

    while True:
        time.sleep(TICK_SECONDS)
        try:
            tasks = app_module.current_tasks()
            if tasks is None:
                continue

            def _lookup(uid: int, _tasks: Any = tasks) -> bool:
                status = _tasks.status(uid)
                return bool(status and status.get("running"))

            tick_running(_lookup)
        except Exception:  # noqa: BLE001 - 后台线程绝不崩
            pass


def maybe_start_from_env() -> bool:
    """生产环境启动后台结算线程；pytest 环境默认不启，避免跨用例串扰。"""
    global _ticker_thread, _ticker_started
    if os.environ.get("SFA_TASK_DURATION_TICK", "1") == "0":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    if _ticker_started:
        return True
    _ticker_started = True
    _ticker_thread = threading.Thread(target=_loop, name="sfa-task-duration", daemon=True)
    _ticker_thread.start()
    return True


def reset() -> None:
    """测试用：清空任务时长表与后台标记（不停止已启动线程）。"""
    try:
        db.ex("DELETE FROM task_duration")
    except Exception:  # noqa: BLE001
        pass
