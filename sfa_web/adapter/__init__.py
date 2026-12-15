"""适配层：Web 侧与 `main` 分支自动化核心之间**唯一**的接触面。

约束
----
- 只 import，不修改。`main` 的任何文件在本分支都不被编辑，因此 `git merge main` 永远不冲突。
- 会话级懒加载：`farm.py` 会连带拉起 numpy / opencv，冷启动约 1 秒，不能在 import 时做。
- 失败要说清楚缺什么，而不是抛一个裸 ImportError。
"""
from __future__ import annotations

from .core import CORE_MODULES, CoreUnavailable, load, probe, repo_root

__all__ = ["CORE_MODULES", "CoreUnavailable", "load", "probe", "repo_root"]