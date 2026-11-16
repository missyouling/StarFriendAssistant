# 2026-11-12 WOL 部分移动与冻结排查

本轮修改 Windows 助手，没有修改 WOL 手机项目。手机端性能报告见其 `docs/burn-in-placement-latency-fix.md`；该报告的 157ms 是 WOL 前台、排除其他监听竞争后的移动写请求统计，且明确保留后台冻结结论。

## 这次已确定的故障

电脑 10:20:53 收到 `PLACEMENT_INCOMPLETE`。从手机文件日志提取的对应回执已保存为 `tests/fixtures/wol_incomplete_handle.json`：requestedPlacement=offscreen、effectivePlacement=partial，三个遮罩及三个把手均存活。五个窗口已经移出；builtin-window-3 的 handle ID 167 仍位于 (461,152,88,88)，与 normalRect 相同，showing=true、touchable=false、focusable=false。目标屏外坐标为 (1261,2845)。因此输入准备已完成，但该把手的实际位置尚未达到目标；错误来自手机真实核验，并非电脑误读 enabledCount。

这份回执不能单独证明是系统移动延迟、原生任务竞争还是其他系统时序。后来 10:21:08 全部处于屏外，只能说明后续收敛，不能把第一次回执改为成功。两端日志使用各自时钟，不用两个时间戳直接计算请求耗时。

10:21:16 后恢复请求卡在 prepare，随后确认 Frozen，属于第二个故障：应用线程被冻结，无法处理 TCP。移动速度优化与保留实例均不等于后台保活。电脑处理部分完成的改动不能解除系统冻结。

## 电脑端修复

- 保留完整业务失败回执及原生属性，存到 data/logs/wol_control_diagnostics.jsonl；有效业务拒绝保持 TCP 在线。
- 部分完成后等待 150ms 只读复核；只有实时核验通过且最新焦点相符才确认完成。
- 持续部分状态时，仅在焦点、配置和外部目标均未变化时，用新 lease 补偿一次；持续失败退避，不递归、不重用 lease、不降低核验要求。
- 用户手动关闭、焦点未知或切换、外部目标变更、停止、过期时取消旧补偿。复核时超时且 cgroup 确认 Frozen，则沿用冻结诊断。

## 本轮实际验证

通过 Windows computer-use 暂停旧 GUI 的监听，观察停止回执为“已恢复原位”，没有关闭助手进程或其他任务。用相同目录的跨进程 WOL 锁隔离生产控制器联调：当时真实焦点为系统桌面，AMS 确认抖音后台，执行 offscreen 成功；再执行停止恢复，最终 restored 且 placementVerified=true，六个原生 ID 和 enabledCount=3 保持。记录在 data/logs/placement_integration_20261112.json。完整控制耗时包含 HDC 焦点检查，不能与手机报告的纯移动 157ms 直接比较。

该轮未重现部分失败；原始失败回执已进入回归测试。未测试连续 5/10 分钟后台运行，不宣称 Frozen 已解决。手机窗口最终恢复；旧 GUI 监听保持暂停，以免旧内存代码干扰新代码验证。源码需重启加载；未重打包 EXE。

验证汇总：73 项监听测试、全项目 216 项测试通过；包含原始手机回执回归与真实 TCP 双 lease 补偿测试，git diff --check 通过。上述测试与短程真机联调均不代表后台冻结已修复。
