"""并发相关的硬上限，统一在这里，改环境变量就能调，不用动代码。

SFA_MAX_TASKS       同时运行的任务上限（超过直接拒绝并提示服务器繁忙）
SFA_HDC_PORT_BASE   每个用户独立 hdc server 的起始端口（默认 20000 + user_id）
SFA_HDC_IDLE        独立 hdc server 空闲多少秒后回收
SFA_OCR_WORKERS     同时跑 tesseract 的进程数
"""
import os


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


MAX_TASKS = _int("SFA_MAX_TASKS", 8)
HDC_PORT_BASE = _int("SFA_HDC_PORT_BASE", 20000)
HDC_IDLE = _int("SFA_HDC_IDLE", 600)
OCR_WORKERS = _int("SFA_OCR_WORKERS", 4)
