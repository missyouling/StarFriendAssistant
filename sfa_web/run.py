"""启动入口：`python -m sfa_web.run`。

生产环境用 `uvicorn sfa_web.run:app`，容器里由 compose 传端口与工作目录。
"""
from __future__ import annotations

import os

from .app import create_app

app = create_app()


def main() -> None:
    import uvicorn

    # Gate 20I：生产入口启动中转流量守护后台轮询线程（测试 create_app 不启动，保持用例确定性）
    try:
        from . import relay_guard

        relay_guard.ensure_started()
    except Exception:  # noqa: BLE001 - 守护线程启动失败不阻断主服务
        pass
    host = os.environ.get("SFA_BIND_HOST", "127.0.0.1")
    port = int(os.environ.get("SFA_BIND_PORT", "8100"))
    uvicorn.run("sfa_web.run:app", host=host, port=port, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1")


if __name__ == "__main__":
    main()