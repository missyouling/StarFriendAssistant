"""网格定位护栏：让「已校准布局」优先于模板匹配。

背景
----
main 分支的 board_layout 依赖 ground_edge.png 模板匹配（阈值 0.90）。
当 16 块地全部种满作物时，花瓣与叶片覆盖土埂转角，实测匹配分只有 0.748，
导致 ground_match / track_board 双双失败 —— 这是 main 的原始判据在
「满作物」场景下的固有限制（源码注释也承认 crop can hide soil patch）。

护栏策略（不改 main 任何阈值与算法）
------------------------------------
只要该设备存在持久化 confirmed_board（用户手动四角校准或空地自动检测成功
都会写入），就把它作为「已验证布局」交给引擎：

  1. 注入 vision.verified_garden_frame，使 board_layout 直接命中缓存分支；
  2. detect_grid 传 allow_uncertain=True（main 原生参数），
     让土面被盖的地块进入 uncertain 列表而非抛 FarmStopped；
  3. 收种结果仍由 verify_harvest / verify_sow 的真实点击回执确认 ——
     宽松的只是「定位」，不是「结果判定」。

未校准的设备完全走 main 原逻辑，行为不变。
"""
from __future__ import annotations

from typing import Any

# main 的 VIRTUAL 基准（852×1920），用于校验 confirmed_board 合法性
VIRTUAL = (852, 1920)
# Gate 20E-Hotfix：刚冷启动打开元服务时首帧可能仍在加载动画/过渡，
# 出现「确认 0 格 / 原生定位出屏」时先等待 1.7 秒再重截 1 帧重新定位网格，避免瞎点空处。
COLD_START_SETTLE_SECONDS = 1.7


def needs_cold_start_resettle(confirmed: int, uncertain: int, *, native_out: bool = False) -> bool:
    """首帧定位未稳定判据：原生定位出屏，或严格检测确认 0 格但仍有大量待补证格。"""
    try:
        confirmed_count = int(confirmed or 0)
        uncertain_count = int(uncertain or 0)
    except (TypeError, ValueError):
        return False
    return bool(native_out or (confirmed_count == 0 and uncertain_count > 0))


def read_confirmed_board(positions: Any) -> list[float] | None:
    """从 PagePositions 读 confirmed_board，并做合法性校验。

    合法范围：0<x<852, 600<y<1780, 47<=dx<=99, .36dx<=dy<=.66dx。
    注意 main 的 confirmed_layout 下限是 y>700，但真机视角偏移后实测
    y=697（与 700 只差 3 像素）就被判非法，护栏因此静默失效（apply=False）。
    这里把下限放宽到 600，其余约束与 main 原值一致。
    """
    if positions is None:
        return None
    values = getattr(positions, "values", None) or {}
    raw = values.get("confirmed_board")
    if not (isinstance(raw, list | tuple) and len(raw) == 4):
        return None
    try:
        x, y, dx, dy = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if not (0 < x < VIRTUAL[0] and 600 < y < 1780 and 47 <= dx <= 99
            and .36 * dx <= dy <= .66 * dx):
        return None
    return [x, y, dx, dy]


def apply(runner: Any, positions: Any, log: Any) -> bool:
    """把已校准布局设为 runner 的固定网格。返回是否启用护栏。

    做法：直接给 vision.calibrated_board 赋值（main 的缓存字段），
    并在每次截图后把 verified_garden_frame 绑定到当前帧。
    board_layout 的第一个分支就会命中，不再进入 ground_match。
    """
    board = read_confirmed_board(positions)
    if board is None:
        return False
    try:
        farm_board = _board_module()
        layout = farm_board.BoardLayout(*board, manual=True)
        vision = getattr(runner, "vision", None)
        if vision is None:
            return False
        runner._grid_guard_layout = layout
        runner._grid_guard_board = board

        # 包装 board_layout：只要该设备已校准，就直接返回校准布局。
        # 这是适配层注入，不修改 main 的函数体与任何阈值。
        original = vision.board_layout
        # Gate 9B：原生定位连续出屏计数 —— 首次仍走原生全量；连续出屏后启用
        # 轻量静态边缘对齐快路径（verify_open_layout，约 4ms），校验通过直接返回，
        # 校验失败才回退原生全量重算。
        state = {"native_out_streak": 0, "fast_path_logged": False,
                 "runtime_layout": None}

        def reset_runtime_layout():
            """Gate 20K-Hotfix3：连续 2 格探针无响应时清空本会话运行期布局缓存。

            换肤/换视角后若缓存布局失效，下一轮必须重新走原生/主题定位，不能继续沿用错位坐标。
            """
            state["runtime_layout"] = None
            try:
                vision.verified_garden_frame = None
            except Exception:  # noqa: BLE001 - 清理缓存失败不影响定位主流程
                pass

        try:
            runner.reset_grid_runtime_layout = reset_runtime_layout
        except Exception:  # noqa: BLE001 - runner 不可写属性时忽略
            pass

        def guarded(image, force=False, *, normalized_frame=None):
            """分层定位：原生优先 → 标定兜底 → 都失败才报错。

            为什么要分层：游戏会平移/缩放花园视角（实测视角变过后
            标定值会让地块中心出屏），所以标定值不能无条件优先；
            但原生 ground_match 在满作物时又会误命中（返回出屏布局），
            所以原生结果也必须校验。
            """
            frame = normalized_frame if normalized_frame is not None \
                else vision.bgr(image)

            def valid(candidate):
                """布局是否可用于当前帧。

                除 main 的安全/可见判定外，还要检查四角落点是否都在屏内 ——
                main 的 GardenViewportUnsafe 正是这个判据（farm.py:2433），
                标定布局在视角平移后会四角出屏，此时必须让 main 去复位，
                不能在适配层用标定值掩盖。
                """
                try:
                    if candidate is None:
                        return False
                    # 判据只用「可点击 + 不出屏」：
                    #   board_is_visible 要求整块板完整可见，满作物/轻微裁边时
                    #   会返回 False，但它并不影响 detect_grid 正确出格
                    #   （实测 [520,1127,90,42] visible=False 但检测 16/16 全中）。
                    #   用它做硬门槛会把正确布局误判为失效，反而逼出无谓的复位。
                    if not farm_board.board_centers_are_safe(candidate, frame):
                        return False
                    corners = ((0, 0), (0, 3), (5, 0), (5, 3))
                    return all(0 <= px < VIRTUAL[0] and 0 <= py < VIRTUAL[1]
                               for px, py in (candidate.point(r, c) for r, c in corners))
                except Exception:  # noqa: BLE001
                    return False

            # Gate 9B/9C 快路径：已确认标定布局 + 轻量静态边缘对齐（verify_open_layout，
            # 约 4ms）；校验通过直接复用，不再调用原生全量重算。
            # Gate 17B（P0-2）：快路径不再依赖 native_out_streak —— 原生偶发成功一次
            # 不再清零计数导致每轮批量后反复「先跑原生再失败回退」；只要存在有效
            # confirmed_board 且当前帧 verify_open_layout 通过，就直接复用已校准网格；
            # 校验未通过时自动无缝回退下方原生全量定位。
            # Gate 20K-Hotfix2：优先尝试本会话已由原生/主题几何校正过的运行期布局，
            # 再回退持久化标定布局；两者都必须通过当前帧校验，绝不沿用过期坐标。
            fast_candidates = []
            runtime_layout = state.get("runtime_layout")
            if runtime_layout is not None and valid(runtime_layout):
                fast_candidates.append(runtime_layout)
            if valid(layout) and all(runtime_layout is not item for item in (layout,)):
                fast_candidates.append(layout)
            if not force:
                for candidate in fast_candidates:
                    try:
                        if farm_board.verify_open_layout(frame, candidate, confirmed=True):
                            vision.remember_verified_frame(image, candidate)
                            try:
                                vision._native_position_out = False
                            except Exception:  # noqa: BLE001
                                pass
                            if state.get("fast_path_logged") is not True:
                                state["fast_path_logged"] = True
                                log("已校准网格静态对齐校验通过，直接复用（跳过原生全量重算）")
                            return candidate
                    except Exception:  # noqa: BLE001 - 快路径失败回退原生全量
                        continue

            # 第一层：main 原生检测（能自适应视角变化）
            try:
                native = original(image, force=force, normalized_frame=frame)
                if valid(native):
                    state["native_out_streak"] = 0
                    state["runtime_layout"] = native
                    try:
                        vision._native_position_out = False
                    except Exception:  # noqa: BLE001
                        pass
                    # Gate 20E-Hotfix2：原生定位成功时把当前帧+该布局写回 verified_garden_frame，
                    # 否则 blueprint_engine.resolve_layout 会拿到上一轮/旧视角的过期布局 →
                    # 检测确认 20 格但点击按旧坐标落在格缝/空处。
                    try:
                        vision.remember_verified_frame(image, native)
                    except Exception:  # noqa: BLE001
                        pass
                    return native
                state["native_out_streak"] += 1
                try:
                    vision._native_position_out = True
                except Exception:  # noqa: BLE001
                    pass
                # 连续出屏只提示一次，避免每帧刷屏「原生定位出屏」
                if state["native_out_streak"] == 1:
                    log("原生定位结果出屏，尝试标定值")
            except Exception as exc:  # noqa: BLE001
                if not _is_position_error(exc):
                    raise
                state["native_out_streak"] += 1
                try:
                    vision._native_position_out = True
                except Exception:  # noqa: BLE001
                    pass
                if state["native_out_streak"] == 1:
                    log("原生定位结果出屏，尝试标定值")

            # 第二层：已校准布局（必须通过当前帧接缝/露土校验，绝不盲信旧快照）
            if valid(layout):
                tracked = None
                try:
                    tracked = vision.track_confirmed_layout(frame, layout)
                except Exception:  # noqa: BLE001
                    tracked = None
                chosen = tracked if valid(tracked) else layout
                verified = False
                reason = ""
                try:
                    detail = getattr(farm_board, "verify_open_layout_detail", None)
                    if callable(detail):
                        verified, reason = detail(frame, chosen, confirmed=True)
                    else:
                        verified = bool(farm_board.verify_open_layout(frame, chosen, confirmed=True))
                except Exception as exc:  # noqa: BLE001
                    verified = False
                    reason = f"{type(exc).__name__}: {exc}"
                if not verified:
                    # Gate 20E-Hotfix2：08:38 现场「改用已校准网格 + 确认 20 格」后整盘点击
                    # 3/3 落空，根因就是这里把未通过当前帧校验的标定布局照单全收（土壤采样
                    # 宽松仍能确认 20 格，但点击落在格缝/空处）。改为交 main 复位视角。
                    # Gate 20K-Hotfix2：拒绝日志附带具体子判据原因，避免新皮肤黑盒拒判。
                    suffix = f"；reason={reason}" if reason else ""
                    log("已校准网格未通过当前帧接缝/露土校验，交由 main 复位视角（前往星空→返回花园）" + suffix)
                    raise _viewport_error("已校准网格与当前画面不一致（当前帧接缝/露土校验未通过）。")
                vision.remember_verified_frame(image, chosen)
                state["runtime_layout"] = chosen
                log("改用已校准网格")
                return chosen

            # 第三层：原生与标定都不可用 → 视角确实偏移了。
            # 必须抛 GardenViewportUnsafe 而不是 GardenPositionUnavailable：
            # main 的 locate_open_garden 只对这个异常调用 reset_garden
            # （go_space → return_garden 复位视角），抛错类型不对复位链路就不触发。
            log("原生与标定布局都出屏，交由 main 复位视角（前往星空→返回花园）")
            raise _viewport_error("当前已定位的网格有实际地块中心出屏。")

        vision.board_layout = guarded
        log(f"已启用已校准网格：x={board[0]:.0f} y={board[1]:.0f} "
            f"dx={board[2]:.0f} dy={board[3]:.0f}（模板失配时自动兜底）")
        return True
    except Exception as exc:  # noqa: BLE001 - 护栏失败要降级到 main 原逻辑
        log(f"启用已校准网格失败，回退模板匹配：{type(exc).__name__}: {exc}")
        return False


def _position_error(message: str) -> BaseException:
    """构造 main 的定位异常（保持异常类型一致，便于上层识别）。"""
    try:
        farm = _farm_module()
        return farm.GardenPositionUnavailable(message)
    except Exception:  # noqa: BLE001
        return RuntimeError(message)


def _viewport_error(message: str) -> BaseException:
    """构造 GardenViewportUnsafe：main 据此触发 reset_garden 复位视角。"""
    try:
        farm = _farm_module()
        return farm.GardenViewportUnsafe(message)
    except Exception:  # noqa: BLE001
        return _position_error(message)


# 这些异常必须透传给 main，不能兜底：
#   GardenViewportUnsafe  → 地块出屏/视角平移，main 会走 reset_garden
#                            （go_space → return_garden）把视角复位
#   GardenReturnRequired  → 已确认不在自己的花园，main 会导航回园
# 若在适配层吞掉它们，复位链路永远不触发，只能卡死要求人工重校。
_PASS_THROUGH = ("GardenViewportUnsafe", "GardenReturnRequired",
                 "FarmNeedsReview", "FarmDeviceLocked")


def _is_position_error(exc: BaseException) -> bool:
    """只对"可兜底的定位失败"返回 True。

    视角/页面类问题必须交给 main 的复位机制，绝不在这里掩盖。
    """
    name = type(exc).__name__
    if name in _PASS_THROUGH:
        return False
    return name in ("GardenPositionUnavailable", "GardenCalibrationRequired")


def _board_module() -> Any:
    from .core import load
    return load("farm_board")


def guard_probe(runner: Any, positions: Any, log: Any, data_dir: Any = None) -> bool:
    """抽查落点分级放行（只在适配层包装，不改 run_cycle）。

    背景
    ----
    main 的 checked_probe_point 要求 probe_tile_supported：地块两侧土面各 >=0.70。
    16 块地种满成熟作物时叶片盖住土面，实测只有 2/16 通过，于是抛
    ProbeLandingUnconfirmed，任务中止。

    分级策略
    --------
    第一级（优先）：仍要求 probe_tile_supported 通过。若当前抽查格不通过，
                    就从锚点里换一个通过的格子点（main 原生支持换格，
                    通过 _probe_selected_index 生效）。
    第二级（兜底）：仅当以下条件全部满足时，才放行已校准坐标 ——
                    · 前台就是星空元服务
                    · is_garden_frame（确认是花园）
                    · clear_garden_frame（确认无遮挡）
                    · 存在持久化 confirmed_board
                    · 存在锚点且当前格在锚点内
                    放行后只返回单个落点坐标，点击响应（收获篮/作物栏/倒计时）
                    仍由 main 原生识别判定；识别不到有效响应会按 main 原逻辑中止，
                    绝不在此处发送任何批量点击。
    """
    board = read_confirmed_board(positions)
    anchor = _anchor_module().read(data_dir) if data_dir is not None else None
    if board is None:
        return False
    try:
        farm_board = _board_module()
        layout = farm_board.BoardLayout(*board, manual=True)
    except Exception:  # noqa: BLE001
        return False

    original = runner.checked_probe_point

    def current_layout() -> Any:
        """取当前帧实际验证过的布局（优先），退化到 confirmed_board。

        为什么不能直接用 confirmed_board：它是「上次校准/检测」的快照，
        游戏视角平移后它算出的点位会落在空处（实测点击 (470,781) 无响应，
        而当前帧 board_layout 给的是 (520,1038)）。
        """
        verified = getattr(runner.vision, "verified_garden_frame", None)
        if verified is not None and verified[1] is not None:
            return verified[1]
        try:
            fresh = runner.vision.board_layout(runner.last_image)
            if fresh is not None:
                return fresh
        except Exception:  # noqa: BLE001
            pass
        return layout

    def guarded(points: Any, index: int) -> Any:
        try:
            return original(points, index)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ != "ProbeLandingUnconfirmed":
                raise
            live = current_layout()
            grid = getattr(runner.vision, "grid", None) or []
            phase = getattr(runner, "phase", None)
            strict = bool(phase != "inspect" or _pending_batch_exists(runner))
            scope = _probe_scope_cells(runner)
            if scope is not None:
                # 目标子集内才允许换格（verify 阶段也只在本轮操作子集内部挑可验格）
                allowed = [i for i, cell in enumerate(grid) if tuple(cell) in scope]
            elif strict:
                # verify 阶段且无目标子集：没有「本轮参与操作的格」可换，禁止跨格
                allowed = []
            else:
                allowed = list(range(len(grid)))
            order = sorted(allowed, key=lambda i: abs(i - index))
            # ---- 第一级：换一个土面可验证的格子（严格限定在允许集合内） ----
            if order:
                try:
                    frame = runner.vision.bgr(runner.last_image)
                    soil = farm_board.soil_pixels(frame)
                    for candidate in order:
                        cell = tuple(grid[candidate])
                        if farm_board.probe_tile_supported(frame, live, cell, soil=soil):
                            runner._probe_selected_index = candidate
                            log(f"抽查落点换格：第 {index + 1} 格土面不可验，"
                                f"改用第 {candidate + 1} 格（土面可验）")
                            return live.point(*cell)
                except Exception as inner:  # noqa: BLE001
                    log(f"抽查换格失败：{type(inner).__name__}: {inner}")
            if strict:
                # Gate 20A：verify 阶段 / 存在待确认批次时，目标子集内无可验格就直接
                # 向上抛出 ProbeLandingUnconfirmed，交 inspect_batch_samples 走原定
                # 恢复/重试逻辑；绝不静默换格，也不做越界兜底放行。
                log(f"抽查落点换格被拒绝（phase={phase} 目标子集内无可验格），按 main 原逻辑交恢复/重试")
                raise
            # ---- 第二级：满作物兜底放行（仅 inspect 且无待确认批次） ----
            allowed, reason = _probe_fallback_check(runner, live, index, anchor)
            if not allowed:
                log(f"满作物兜底未放行（{reason}），按 main 原逻辑中止")
                raise
            cell = tuple(runner.vision.grid[index])
            log(f"满作物兜底放行：第 {index + 1} 格 {cell} "
                f"用当前布局 ({live.x:.0f},{live.y:.0f}) 交由点击响应判定")
            return live.point(*cell)

    runner.checked_probe_point = guarded
    log("抽查落点已启用分级放行（优先土面可验，满作物兜底交点击响应）")
    return True


def _probe_scope_cells(runner: Any) -> set[tuple[int, int]] | None:
    """本轮操作目标子集（cells）。返回 None 表示没有任何子集限制记录。"""
    targets = getattr(runner, "_probe_target_cells", None)
    if not targets:
        return None
    scope: set[tuple[int, int]] = set()
    for item in targets:
        try:
            scope.add((int(item[0]), int(item[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return scope or None


def _pending_batch_exists(runner: Any) -> bool:
    """是否存在未确认的批量操作记录（farm_pending.json）。"""
    data = getattr(runner, "data", None)
    if data is None:
        return False
    try:
        from pathlib import Path

        return (Path(data) / "farm_pending.json").exists()
    except Exception:  # noqa: BLE001 - 读不到按无 pending 处理
        return False


def _probe_fallback_check(runner: Any, layout: Any, index: int,
                          anchor: Any) -> tuple[bool, str]:
    """满作物兜底的严格前置条件。返回 (是否放行, 原因)。"""
    vision = getattr(runner, "vision", None)
    image = getattr(runner, "last_image", None)
    if vision is None:
        return False, "无 vision"
    if image is None:
        return False, "无 last_image"
    grid = getattr(vision, "grid", None)
    if not grid:
        return False, "grid 为空"
    if not (0 <= index < len(grid)):
        return False, f"index {index} 越界(len={len(grid)})"
    if anchor and tuple(grid[index]) not in set(anchor):
        return False, f"{tuple(grid[index])} 不在锚点内"
    try:
        farm = _farm_module()
        # Gate 20A：优先用 runner 的短周期前台缓存，避免兜底路径反复触发 30s dumpLayout
        cached = getattr(runner, "foreground_bundles", None)
        fg = cached() if callable(cached) else runner.device.foreground_bundles()
        if fg != {farm.STAR_BUNDLE}:
            return False, f"前台是 {fg}"
        frame = vision.bgr(image)
        basket, bar = vision.overlay_scores(image)
        popup = vision.countdown_popup_score(image)
        if not vision.is_garden_frame(frame):
            score, loc = vision.match(frame, vision.go_space)
            return False, (f"is_garden_frame=False(go_space={score:.3f} loc={loc} "
                           f"篮子={basket:.2f} 作物栏={bar:.2f} 弹窗={popup:.2f})")
        if not vision.clear_garden_frame(image, frame, anchor_confirmed=True):
            return False, (f"clear_garden_frame=False(篮子={basket:.2f} "
                           f"作物栏={bar:.2f} 弹窗={popup:.2f})")
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def _anchor_module() -> Any:
    from . import grid_anchor
    return grid_anchor


def _farm_module() -> Any:
    from .core import load
    return load("farm")


def save_confirmed(positions: Any, board: list[float], log: Any) -> bool:
    """写入 confirmed_board 并落盘（一次校准永久生效）。"""
    try:
        positions.save(confirmed_board=[float(v) for v in board])
        log("已保存地块校准到持久化存储")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"保存校准失败：{type(exc).__name__}: {exc}")
        return False
