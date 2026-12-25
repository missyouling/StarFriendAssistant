"""Gate 18C：异构地块台账（plot_ledger）+ 单帧视觉分群 + 齐步收敛调度。

覆盖：
  1. PlotLedger 原子持久化（无残留 tmp）、损坏自动重建、网格 16→20 无损扩增；
  2. 最小堆 next_maturity_deadline / active_batches / mature_cells / empty_cells；
  3. 离线仿真 4 大异构场景：
     · 10+10 分批种植（两批独立时间线、最小堆唤醒、先收 10 再收 10）；
     · 20 中催熟 5 株（视觉分群 + 仅收 5 株，不误触未熟）；
     · 手动采摘 4 株（保留未熟倒计时 + 精准补种 4 株）；
     · 齐步收敛（≤15 分钟暂不零散补种并给出规定日志；>15 分钟立即补种；0 关闭合并）；
  4. 同构单批 0 额外抽查 vs 异构每群 1 代表格；
  5. shadow 影子模式只记录台账与 `[台账影子]` 日志、不改变既有执行动作；active 接管并提前唤醒。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sfa_web.farm_core import farm as farm_mod
from sfa_web.farm_core import plot_ledger as pl
from sfa_web.services import sample_registry


def _cells(rows=4, cols=5):
    return [f"{r},{c}" for r in range(rows) for c in range(cols)]


# ================================================================ 1) 持久化与网格扩增
def test_ledger_atomic_persist_and_corrupt_rebuild(env, tmp_path):
    path = pl.ledger_path(tmp_path, 7, "fp123")
    cells = _cells(4, 4)  # 16 格
    ledger = pl.PlotLedger(path, "fp123", now=1000)
    ledger.ensure_grid(cells, fingerprint="fp123", now=1000)
    ledger.set_slot("0,0", "growing", crop="测试花", planted_at=1000, maturity_at=1600,
                    batch_id="b1", source="probe", now=1000)
    ledger.upsert_batch("b1", crop="测试花", cells=cells, planted_at=1000,
                        maturity_at=1600, state="growing", now=1000)
    assert ledger.save() is True
    assert path.is_file()
    leftovers = [p.name for p in path.parent.iterdir() if ".tmp" in p.name]
    assert leftovers == [], f"原子写盘不应残留临时文件：{leftovers}"

    reopened = pl.PlotLedger(path, "fp123")
    assert set(reopened.slots) == set(cells)
    assert reopened.slots["0,0"]["maturity_at"] == 1600
    assert reopened.next_maturity_deadline(now=1000) == 1600
    assert reopened.grid_fingerprint == "fp123"

    # 损坏 JSON 自动重建（不抛异常）
    path.write_text("{broken json", encoding="utf-8")
    rebuilt = pl.PlotLedger(path, "fp123")
    assert rebuilt.slots == {} and rebuilt.batches == []


def test_grid_expand_16_to_20_keeps_existing_timeline(env, tmp_path):
    path = pl.ledger_path(tmp_path, 3, "ident")
    old_cells = _cells(4, 4)
    ledger = pl.PlotLedger(path, "ident", now=100)
    ledger.ensure_grid(old_cells, fingerprint="ident", now=100)
    for key in old_cells[:4]:
        ledger.set_slot(key, "growing", crop="花", planted_at=100, maturity_at=900,
                        batch_id="batch-old", source="probe", now=100)
    ledger.upsert_batch("batch-old", crop="花", cells=old_cells[:4], planted_at=100,
                        maturity_at=900, state="growing", now=100)
    ledger.save()

    expanded = pl.PlotLedger(path, "ident")
    new_cells = _cells(4, 5)  # 20 格：新增 4 格
    added = expanded.ensure_grid(new_cells, fingerprint="ident-new", now=200)
    assert sorted(added) == sorted(["0,4", "1,4", "2,4", "3,4"])
    for key in added:
        assert expanded.slots[key]["state"] == "unknown"
    # 已有格子的成熟时间线与批次完全不变
    for key in old_cells[:4]:
        assert expanded.slots[key]["maturity_at"] == 900
        assert expanded.slots[key]["batch_id"] == "batch-old"
    assert expanded.next_maturity_deadline(now=200) == 900
    assert [b["batch_id"] for b in expanded.active_batches()] == ["batch-old"]
    assert expanded.grid_fingerprint == "ident-new"
    # 新增格若带视觉状态则直接登记为对应状态
    more = pl.PlotLedger(pl.ledger_path(tmp_path, 4, "other"), "other", now=10)
    added2 = more.ensure_grid(["0,0", "0,1"], states={"0,1": "empty"}, now=10)
    assert added2 == ["0,0", "0,1"]
    assert more.slots["0,0"]["state"] == "unknown" and more.slots["0,1"]["state"] == "empty"


# ================================================================ 2) 最小堆语义
def test_min_heap_next_maturity_deadline_and_views(env, tmp_path):
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 1, "heap"), "heap", now=1000)
    ledger.ensure_grid(["0,0", "0,1", "0,2", "0,3"], now=1000)
    ledger.set_slot("0,0", "growing", crop="A", planted_at=0, maturity_at=1300, batch_id="a", now=1000)
    ledger.set_slot("0,1", "seedling", crop="B", planted_at=0, maturity_at=1100, batch_id="b", now=1000)
    ledger.set_slot("0,2", "mature", crop="A", planted_at=0, maturity_at=900, batch_id="done", now=1000)
    ledger.set_slot("0,3", "empty", now=1000)
    ledger.upsert_batch("a", crop="A", cells=["0,0"], planted_at=0, maturity_at=1300, state="growing")
    ledger.upsert_batch("b", crop="B", cells=["0,1"], planted_at=0, maturity_at=1100, state="seedling")
    ledger.upsert_batch("done", crop="A", cells=["0,2"], planted_at=0, maturity_at=900, state="mature")
    ledger.upsert_batch("gone", crop="A", cells=["0,3"], planted_at=0, maturity_at=800, state="empty")

    # 最小堆永远返回 growing/seedling 批次中的最早 maturity_at（忽略 mature/empty 批次）
    assert ledger.next_maturity_deadline(now=1000) == 1100
    # Gate 20B-Hotfix：只采纳 maturity_at > now 的未来时间戳（过去的僵尸值一律忽略）
    assert ledger.next_maturity_deadline(now=2000) is None
    assert [b["batch_id"] for b in ledger.active_batches()] == ["b", "a"]
    assert ledger.mature_cells() == ["0,2"]
    assert ledger.empty_cells() == ["0,3"]
    assert sorted(ledger.growing_cells()) == ["0,0", "0,1"]
    # 收掉最早批次后，堆顶自动变为下一批
    ledger.mark_harvested(["0,1"], now=1100)
    assert ledger.next_maturity_deadline(now=1100) == 1300
    assert ledger.batch_for_cell("0,1") is None
    assert [b["state"] for b in ledger.batches if b["batch_id"] == "b"] == ["empty"]


# ================================================================ 3) 单帧视觉分群
def test_visual_classification_and_group_features():
    assert pl.classify_visual_feature({"soil_fraction": 0.97, "plant_fraction": 0.01}) == "empty"
    assert pl.classify_visual_feature({"soil_fraction": 0.5, "plant_fraction": 0.02}) == "empty"
    assert pl.classify_visual_feature({"plant_fraction": 0.2, "flower_fraction": 0.0}) == "seedling"
    assert pl.classify_visual_feature({"plant_fraction": 0.6, "flower_fraction": 0.1}) == "growing"
    assert pl.classify_visual_feature({"plant_fraction": 0.6, "flower_fraction": 0.7}) == "mature"
    assert pl.classify_visual_feature({"state": "mature"}) == "mature"
    assert pl.classify_visual_feature({}) == "empty"

    cells = ["0,0", "0,1", "0,2", "0,3"]
    features = {
        "0,0": {"plant_fraction": 0.7, "flower_fraction": 0.8},
        "0,1": {"plant_fraction": 0.6, "flower_fraction": 0.1},
        "0,2": {"plant_fraction": 0.2, "flower_fraction": 0.0},
        "0,3": {"soil_fraction": 0.96, "plant_fraction": 0.0},
    }
    groups = pl.group_features(cells, features)
    assert [g["state"] for g in groups] == ["mature", "growing", "seedling", "empty"]
    assert {g["state"]: g["cells"] for g in groups}["mature"] == ["0,0"]


# ================================================================ 4) 齐步收敛边界
def test_convergence_window_boundaries_and_message(env, tmp_path):
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 5, "conv"), "conv", now=1000)
    cells = _cells(4, 5)
    ledger.ensure_grid(cells, now=1000)
    # 前 10 已收为空地，剩余 10 仍在批次里（成熟时间 1000+900=1900）
    for key in cells[:10]:
        ledger.set_slot(key, "empty", now=1000)
    ledger.upsert_batch("rest", crop="花", cells=cells[10:], planted_at=100,
                        maturity_at=1900, state="growing", now=1000)
    groups = [{"state": "empty", "cells": cells[:10]}, {"state": "growing", "cells": cells[10:]}]

    # 剩余 900 秒 == 15 分钟 → 触发齐步收敛，暂不零散补种
    plan = pl.plan_cycle(ledger, groups, crop_name="花", total_minutes=10, now=1000,
                         convergence_minutes=15, mode="active")
    assert plan["defer_replant"] is True
    assert plan["replant_cells"] == []
    assert plan["convergence_wait_seconds"] == 900
    msg = pl.convergence_message(plan["convergence_wait_seconds"], plan["convergence_minutes"], plan["total_cells"])
    assert msg == ("触发齐步收敛：剩余批次将在 900 秒后成熟（≤15 分钟），本次暂不零散补种，"
                   "待整盘成熟后统一满种 20 块"), msg
    assert plan["summary"].find("触发齐步收敛") >= 0

    # 剩余 901 秒 > 15 分钟 → 立即补种 10 块
    plan2 = pl.plan_cycle(ledger, groups, crop_name="花", total_minutes=10, now=999,
                          convergence_minutes=15, mode="active")
    assert plan2["defer_replant"] is False
    assert sorted(plan2["replant_cells"]) == sorted(cells[:10])

    # 合并窗口 0 = 关闭合并：即使 1 分钟后成熟也立刻补种
    plan3 = pl.plan_cycle(ledger, groups, crop_name="花", total_minutes=10, now=1840,
                          convergence_minutes=0, mode="active")
    assert plan3["defer_replant"] is False
    assert len(plan3["replant_cells"]) == 10

    # 没有剩余批次（全空）→ 直接补种全部 20 块
    ledger2 = pl.PlotLedger(pl.ledger_path(tmp_path, 6, "conv2"), "conv2", now=1000)
    ledger2.ensure_grid(cells, now=1000)
    plan4 = pl.plan_cycle(ledger2, [{"state": "empty", "cells": cells}], crop_name="花",
                          total_minutes=10, now=1000, convergence_minutes=15, mode="active")
    assert plan4["defer_replant"] is False and len(plan4["replant_cells"]) == 20


# ================================================================ 5) 4 大异构场景离线仿真
def test_scenario_split_batches_10_plus_10_and_convergence(env, tmp_path):
    """场景 1：10 块 + 5 分钟后 10 块分批种植 → 两批独立时间线，最小堆唤醒先收第一批。"""
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 9, "split"), "split", now=1000)
    cells = _cells(4, 5)
    ledger.ensure_grid(cells, now=1000)
    batch_a = ledger.mark_replanted(cells[:10], crop="黄色时光珀", total_minutes=10, now=1000)
    batch_b = ledger.mark_replanted(cells[10:], crop="黄色时光珀", total_minutes=10, now=1300)
    assert batch_a["maturity_at"] == 1600 and batch_b["maturity_at"] == 1900
    assert ledger.next_maturity_deadline(now=1000) == 1600
    assert len(ledger.active_batches()) == 2

    # t=1600：第一批成熟（10 块），第二批还在长（剩余 300 秒）
    groups = [{"state": "mature", "cells": cells[:10]}, {"state": "growing", "cells": cells[10:]}]
    plan = pl.plan_cycle(ledger, groups, crop_name="黄色时光珀", total_minutes=10,
                         now=1600, convergence_minutes=15, mode="active")
    assert plan["mode"] == "heterogeneous"
    assert sorted(plan["harvest_cells"]) == sorted(cells[:10])
    assert len(plan["probe_cells"]) == 2  # 每群仅 1 个代表格，不盲扫 20 格
    ledger.mark_harvested(plan["harvest_cells"], now=1600)
    assert sorted(ledger.empty_cells()) == sorted(cells[:10])
    assert ledger.next_maturity_deadline(now=1600) == 1900

    # 剩余批次 300 秒后成熟（≤15 分钟）→ 齐步收敛：暂不零散补种
    plan_after = pl.plan_cycle(ledger, [{"state": "empty", "cells": cells[:10]},
                                        {"state": "growing", "cells": cells[10:]}],
                               crop_name="黄色时光珀", total_minutes=10, now=1600,
                               convergence_minutes=15, mode="active")
    assert plan_after["defer_replant"] is True
    assert plan_after["replant_cells"] == []
    assert plan_after["convergence_wait_seconds"] == 300

    # t=1900：第二批成熟 → 收获 10 块后整盘 20 块空地 → 一次性满种 20 块收敛回单批
    groups2 = [{"state": "mature", "cells": cells[10:]}, {"state": "empty", "cells": cells[:10]}]
    plan2 = pl.plan_cycle(ledger, groups2, crop_name="黄色时光珀", total_minutes=10,
                          now=1900, convergence_minutes=15, mode="active")
    assert sorted(plan2["harvest_cells"]) == sorted(cells[10:])
    assert plan2["defer_replant"] is False
    ledger.mark_harvested(plan2["harvest_cells"], now=1900)
    assert len(ledger.empty_cells()) == 20
    unified = ledger.mark_replanted(cells, crop="黄色时光珀", total_minutes=10, now=1900)
    assert unified["maturity_at"] == 2500 and len(unified["cells"]) == 20
    assert len(ledger.active_batches()) == 1 and ledger.next_maturity_deadline(now=1900) == 2500


def test_scenario_forced_ripen_5_of_20_harvests_only_5(env, tmp_path):
    """场景 2：20 中 5 株被临时肥料催熟 → 视觉分群 + 仅收 5 株，不误触未熟。"""
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 10, "ripen"), "ripen", now=1000)
    cells = _cells(4, 5)
    ledger.ensure_grid(cells, now=1000)
    ledger.mark_replanted(cells, crop="黄色时光珀", total_minutes=30, now=1000)
    forced = cells[:5]
    # t=1300：视觉分群 5 成熟 + 15 生长中
    groups = [{"state": "mature", "cells": forced},
              {"state": "growing", "cells": cells[5:]}]
    plan = pl.plan_cycle(ledger, groups, crop_name="黄色时光珀", total_minutes=30,
                         now=1300, convergence_minutes=15, mode="active")
    assert sorted(plan["harvest_cells"]) == sorted(forced)
    assert len(plan["harvest_cells"]) == 5
    ledger.mark_harvested(plan["harvest_cells"], now=1300)
    assert sorted(ledger.empty_cells()) == sorted(forced)
    remaining_batch = ledger.batch_for_cell(cells[5])
    assert remaining_batch is not None and len(remaining_batch["cells"]) == 15
    assert ledger.batch_for_cell(forced[0]) is None
    # 未熟 15 格成熟时间不被误改
    assert ledger.slots[cells[5]]["maturity_at"] == 1000 + 30 * 60
    # 剩余 15 格距成熟 1500 秒 > 15 分钟 → 立刻精准补种 5 块（不补满 20）
    plan2 = pl.plan_cycle(ledger, [{"state": "empty", "cells": forced},
                                   {"state": "growing", "cells": cells[5:]}],
                          crop_name="黄色时光珀", total_minutes=30, now=1300,
                          convergence_minutes=15, mode="active")
    assert plan2["defer_replant"] is False
    assert sorted(plan2["replant_cells"]) == sorted(forced)
    ledger.mark_replanted(plan2["replant_cells"], crop="黄色时光珀", total_minutes=30, now=1300)
    assert ledger.slots[forced[0]]["maturity_at"] == 1300 + 30 * 60
    # 原有 15 格成熟时间保持不变
    assert ledger.slots[cells[5]]["maturity_at"] == 1000 + 30 * 60


def test_scenario_manual_pick_4_keeps_countdown_and_replants_4(env, tmp_path):
    """场景 3：用户手动采摘 4 株 → 识别真实空地子集，保留其余 16 格倒计时并精准补种 4 株。"""
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 11, "manual"), "manual", now=1000)
    cells = _cells(4, 5)
    ledger.ensure_grid(cells, now=1000)
    ledger.mark_replanted(cells, crop="黄色时光珀", total_minutes=30, now=1000)
    picked = cells[:4]
    groups = [{"state": "empty", "cells": picked},
              {"state": "growing", "cells": cells[4:]}]
    # 手动采摘不会自动改写台账批次；视觉分群发现 4 块空地
    plan = pl.plan_cycle(ledger, groups, crop_name="黄色时光珀", total_minutes=30,
                         now=1200, convergence_minutes=15, mode="active")
    assert sorted(plan["replant_cells"]) == sorted(picked)
    assert plan["harvest_cells"] == []
    # 保留其余 16 格未熟倒计时
    for key in cells[4:]:
        assert ledger.slots[key]["maturity_at"] == 1000 + 30 * 60
    ledger.mark_harvested(picked, now=1200)
    assert ledger.slots[cells[4]]["maturity_at"] == 1000 + 30 * 60
    ledger.mark_replanted(plan["replant_cells"], crop="黄色时光珀", total_minutes=30, now=1200)
    assert ledger.slots[picked[0]]["maturity_at"] == 1200 + 30 * 60
    assert ledger.slots[cells[4]]["maturity_at"] == 1000 + 30 * 60
    assert len(ledger.active_batches()) == 2


# ================================================================ 6) 同构快路径 vs 异构代表格
def test_homogeneous_single_batch_one_probe_and_no_extra_clicks(env, tmp_path):
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 12, "homo"), "homo", now=1000)
    cells = _cells(4, 5)
    ledger.ensure_grid(cells, now=1000)
    ledger.mark_replanted(cells, crop="黄色时光珀", total_minutes=10, now=1000)
    groups = pl.group_features(cells, {key: {"state": "growing"} for key in cells})
    plan = pl.plan_cycle(ledger, groups, crop_name="黄色时光珀", total_minutes=10,
                         now=1100, convergence_minutes=15, mode="active")
    assert plan["mode"] == "homogeneous"
    assert len(plan["probe_cells"]) == 1
    assert "同构单批" in plan["summary"] and "0 额外点击" in plan["summary"]
    assert plan["harvest_cells"] == [] and plan["replant_cells"] == []
    # 异构（两群）→ 每群仅 1 个代表格（2 群 = 2 格），不盲扫 20 格
    hetero = pl.plan_cycle(ledger, [{"state": "seedling", "cells": cells[:10]},
                                    {"state": "growing", "cells": cells[10:]}],
                           crop_name="黄色时光珀", total_minutes=10, now=1100,
                           convergence_minutes=15, mode="active")
    assert hetero["mode"] == "heterogeneous"
    assert len(hetero["probe_cells"]) == 2
    assert "抽样复核 2 个代表格（2 群）" in hetero["summary"]


def test_probe_receipt_propagates_maturity_to_group(env, tmp_path):
    ledger = pl.PlotLedger(pl.ledger_path(tmp_path, 13, "probe"), "probe", now=1000)
    cells = _cells(1, 4)
    ledger.ensure_grid(cells, now=1000)
    group = cells[:2]
    batch = ledger.observe_probe(group[0], state="growing", remaining_seconds=600,
                                 crop="黄色时光珀", total_minutes=10, group_cells=group, now=1000)
    assert batch["maturity_at"] == 1600 and batch["cells"] == group
    for key in group:
        assert ledger.slots[key]["state"] == "growing"
        assert ledger.slots[key]["maturity_at"] == 1600
        assert ledger.slots[key]["source"] == "probe"
    # 另一群抽查确认成熟
    mature = ledger.observe_probe(cells[2], state="mature", crop="黄色时光珀",
                                  group_cells=cells[2:], now=1500)
    assert mature["state"] == "mature" and mature["maturity_at"] == 1500
    assert sorted(ledger.mature_cells()) == sorted(cells[2:])


# ================================================================ 7) shadow / active 接线
def _fake_runner(tmp_path):
    runner = farm_mod.FarmRunner.__new__(farm_mod.FarmRunner)
    runner.logs = []
    runner.log = runner.logs.append
    runner.data = tmp_path
    runner.owner_user_id = 21
    runner.crop_name = "黄色时光珀"
    runner.minutes = 10
    runner.device = SimpleNamespace(verified_fingerprint="f" * 16)
    cells = [(r, c) for r in range(4) for c in range(5)]
    runner.vision = SimpleNamespace(grid=cells)
    runner.daily_grid_identity = lambda: {"fingerprint": "fp-ledger"}
    runner._ledger = None
    runner._ledger_plan = None
    runner._ledger_mode = "off"
    runner._ledger_probe_cell = None
    runner._ledger_convergence_logged = False
    # 视觉分群注入：10 块成熟 + 10 块生长中（20 格异构）
    keys = [f"{r},{c}" for r, c in cells]
    runner._ledger_states = {key: {"state": "mature" if index < 10 else "growing"}
                            for index, key in enumerate(keys)}
    return runner, keys


def test_shadow_mode_logs_only_and_active_mode_takes_over(env, tmp_path):
    runner, keys = _fake_runner(tmp_path)
    sample_registry.update_policy({"hetero_ledger_mode": "shadow", "hetero_convergence_minutes": 15})
    plan = farm_mod.FarmRunner.observe_plot_ledger(runner, object(), now=2000)
    assert plan is not None and plan["mode"] == "heterogeneous"
    assert runner._ledger_mode == "shadow" and runner._ledger_active() is False
    assert any(line.startswith("[台账影子] 识别 ") for line in runner.logs), runner.logs
    assert "建议动作：" in runner.logs[-1]
    # 影子模式绝不阻断既有动作（即使存在收敛条件）
    assert farm_mod.FarmRunner._ledger_defer_replant(runner) is False
    # 台账持久化到 users/<uid>/plot_ledger_<identity>.json
    ledger_file = Path(tmp_path) / "users" / "21" / "plot_ledger_fp-ledger.json"
    assert ledger_file.is_file()
    import json
    payload = json.loads(ledger_file.read_text(encoding="utf-8"))
    assert len(payload["slots"]) == 20 and payload["grid_fingerprint"] == "fp-ledger"

    # active 模式：接管调度并记录最小堆唤醒
    sample_registry.update_policy({"hetero_ledger_mode": "active", "hetero_convergence_minutes": 15})
    runner.logs.clear()
    plan2 = farm_mod.FarmRunner.observe_plot_ledger(runner, object(), now=2000)
    assert runner._ledger_active() is True
    assert any(line.startswith("[台账接管]") for line in runner.logs)
    assert plan2["harvest_cells"] and len(plan2["harvest_cells"]) == 10
    # 台账记录批次后，下次检查按最小堆截止时间提前唤醒
    runner._ledger.mark_replanted(keys[:10], crop="黄色时光珀", total_minutes=10, now=2000)
    runner._ledger.save()
    runner._ledger_plan = {"next_deadline": 2000 + 60}
    default_seconds = 3600
    seconds = farm_mod.FarmRunner.ledger_next_check_seconds(runner, default_seconds)
    assert 2 <= seconds <= 62
    # shadow 模式不提前唤醒（保持默认节奏）
    runner._ledger_mode = "shadow"
    assert farm_mod.FarmRunner.ledger_next_check_seconds(runner, default_seconds) == default_seconds


def test_policy_off_disables_ledger_writes(env, tmp_path):
    runner, _keys = _fake_runner(tmp_path)
    sample_registry.update_policy({"hetero_ledger_mode": "off"})
    assert farm_mod.FarmRunner.observe_plot_ledger(runner, object(), now=2000) is None
    ledger_file = Path(tmp_path) / "users" / "21" / "plot_ledger_fp-ledger.json"
    assert not ledger_file.exists()
