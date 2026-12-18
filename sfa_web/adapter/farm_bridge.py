"""FarmRunner 适配层：只做「阶段变化可观测」这一件事，不改任何业务逻辑。

main 分支的 FarmRunner 在 self.phase 上写阶段码（select_seed / harvest / sow ...），
桌面端用 tkinter 变量绑定来显示。Web/App 需要同样的实时阶段，
这里用 __setattr__ 拦截 phase 赋值，回调给 session，业务代码零改动。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import core


def make_runner_class() -> type:
    """返回带阶段回调的 FarmRunner 子类（惰性构造，避免 import 期加载 cv2）。"""
    farm = core.load("farm")
    base = farm.FarmRunner
    labels: dict[str, str] = getattr(farm, "PHASE_LABELS", {})

    class ObservableRunner(base):  # type: ignore[misc, valid-type]
        """在 phase 变化时通知外部，其余行为与 main 分支完全一致。"""

        _phase_hook: Callable[[str], None] | None = None

        def set_phase_hook(self, hook: Callable[[str], None]) -> None:
            self._phase_hook = hook

        def __setattr__(self, name: str, value: Any) -> None:
            object.__setattr__(self, name, value)
            if name != "phase":
                return
            hook = getattr(self, "_phase_hook", None)
            if hook is None:
                return
            try:
                label = labels.get(value, str(value))
                hook(label)
            except Exception:  # noqa: BLE001 - 回调失败不能影响种植主流程
                pass

    ObservableRunner.__name__ = "ObservableFarmRunner"
    return ObservableRunner
