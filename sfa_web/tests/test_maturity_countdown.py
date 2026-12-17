"""「2 秒假倒计时」回归测试。

现象
----
播种后 runner_next_check_seconds 恒返回 2 秒，导致
「熄屏等待」分支（delay >= 30）永远进不去。

根因（Gate 2 systematic-debugging 定位）
----------------------------------------
`observed_maturity_at` 承担了两种语义：
  1. 真实成熟时间戳（从倒计时 OCR 读出，或播种成功时按作物周期推算）
  2. 「2 秒后复查」的占位值（播种后未读到倒计时时的兜底）

inspect_batch_samples 在收集多个抽查格时：
    if state == 'growing':
        maturities.append(self.observed_maturity_at)
    if maturities:
        self.observed_maturity_at = max(maturities)
    elif batch == '播种':
        self.observed_maturity_at = time.time() + 2

当抽查读到 growing 但 observed_maturity_at 是占位值（或 None）时，
max(maturities) 把占位值当成成熟时间；若 maturities 里含 None，
max() 还会抛 TypeError。
"""
from __future__ import annotations

import time

from sfa_web.farm_core import farm


class FakeRunner:
    """只承载 runner_next_check_seconds 需要的字段。"""

    def __init__(self, observed=None, retry=None, data="/tmp", placeholder=False):
        self.observed_maturity_at = observed
        self.batch_retry_seconds = retry
        self.maturity_placeholder = placeholder
        self.data = data
        self.crop_name = "黄色向日葵"
        self.minutes = 1


def test_next_check_uses_real_observed_maturity():
    """正常情况：observed_maturity_at 是未来 37 秒，返回 ~37 秒。"""
    runner = FakeRunner(observed=time.time() + 37)
    seconds = farm.runner_next_check_seconds(runner, planted=16)
    assert 35 <= seconds <= 38, seconds


def test_next_check_uses_crop_period_when_no_observed():
    """没有 observed 时按作物周期推算（1 分钟作物 → 62 秒）。"""
    runner = FakeRunner(observed=None)
    seconds = farm.runner_next_check_seconds(runner, planted=16)
    assert 60 <= seconds <= 65, seconds


def test_next_check_respects_batch_retry():
    """batch_retry_seconds 优先（用于明确的短复查）。"""
    runner = FakeRunner(observed=time.time() + 37, retry=2)
    assert farm.runner_next_check_seconds(runner, planted=16) == 2


def test_next_check_never_returns_placeholder_for_planted_batch():
    """播种成功后不得把 2 秒占位值当成成熟时间。

    这是「熄屏等待永远进不去」的直接原因：
    占位值 time.time()+2 会让 runner_next_check_seconds 返回 2，
    而熄屏分支要求 delay >= 30。
    """
    runner = FakeRunner(observed=time.time() + 2, placeholder=True)
    seconds = farm.runner_next_check_seconds(runner, planted=16)
    assert seconds >= 30, f"播种后返回 {seconds} 秒，熄屏等待永远进不去"


def test_placeholder_without_planting_still_returns_short_retry():
    """非播种场景（例如复查）保留 2 秒短复查语义。"""
    runner = FakeRunner(observed=time.time() + 2, placeholder=True)
    seconds = farm.runner_next_check_seconds(runner, planted=0)
    assert seconds <= 3, seconds
