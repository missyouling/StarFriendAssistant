"""命令行安装/检查本地作物栏模型（网页端「下载并安装」按钮走的是同一段代码）。

用法：
    /opt/sfa-venv/bin/python tools/install_local_model.py status
    /opt/sfa-venv/bin/python tools/install_local_model.py install
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import threading  # noqa: E402

import local_model_install as model  # noqa: E402


def main(argv):
    action = argv[1] if len(argv) > 1 else "status"
    data = Path("/tmp/unused")
    root = model.installation(data)
    if action == "status":
        ready = model.installed(data)
        size = sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.is_dir() else 0
        print(f"path={root}")
        print(f"installed={ready} size={size} platform={model.runtime_platform()} binary={model.BINARY}")
        return 0 if ready else 1
    if action == "install":
        def report(message):
            print(message, flush=True)

        model.install(data, threading.Event(), report)
        print("INSTALL DONE")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
