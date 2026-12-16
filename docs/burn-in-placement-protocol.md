# WOL 防烧屏悬浮窗控制协议（电脑端）

电脑端经 HDC TCP 转发连接手机 WOL，传输与 `protocol: 2` 保持不变。使用临时隐藏前，`ping` 必须同时声明 `setPlacement-v2` 和 `transparent-hide-v1`；缺少任一能力或协议不兼容时提示升级，不发送移动指令，也不回退到旧开关或拉起手机应用。`windowRect-v1` 不是新版临时隐藏的必需能力。

每次 `setPlacement` 写入前通过 `prepare` 获取新的单次短期 lease，仍使用原有 JSON 字段：`placement` 为 `offscreen` 或 `restored`。本地凭证期限、焦点复核、连接超时、并发控制和失败处理保持有效。`setAll` 仍是窗口启用/关闭操作，不用于临时隐藏。

| 请求或条件 | 有效状态 | 说明 |
| --- | --- | --- |
| `offscreen`，竖屏 | `transparent` | 临时隐藏；窗口保留正常坐标，内容透明且不可触；`suppressionReasons` 包含 `external`。 |
| `offscreen`，横屏 | `offscreen` | 窗口实际移出屏幕；原因包含 `external` 和 `landscape`。 |
| `restored`，无其他原因 | `restored` | 只解除外部隐藏；核验通过后显示已恢复。 |
| `restored`，仍有 `shake` | `transparent` | 外部隐藏已解除，但摇动隐藏仍生效。 |
| `restored`，仍有 `landscape` | `offscreen` | 横屏抑制仍生效；竖屏后按剩余隐藏原因处理。 |

成功处理须核对 `requestedPlacement`、`effectivePlacement`、`placementVerified`、`suppressionReasons`、窗口数量及 observations。observations 的 `placement` 可为 `transparent`；透明和屏外状态均应不可触。透明隐藏不要求屏外坐标。`placementVerified` 为 false、目标与原因不一致、观察记录或输入状态不符，均不能报告成功。`restored` 请求若仍受摇动或横屏抑制，可以确认外部隐藏已解除，但只有有效状态为 `restored` 且核验通过时才显示“已恢复”。

手机返回 `PLACEMENT_INCOMPLETE` 时，电脑端保留诊断并短暂只读复核；如仍未完成，仅在焦点和外部目标未变时以新 lease 补偿一次。无已开启窗口、手机断线或冻结、超时及其他失败均按现有流程提示，不自动创建或关闭窗口。

## 星空种植联动

种植联动也使用上述 TCP 协议：关闭星空后请求 `restored`，重新打开星空前请求 `offscreen`，包括普通循环、Windows 定时任务和异常恢复。先确认原设备，复用 WOL 配对和通知的 Windows 本地 `28766` → 手机 `18766` 转发，核对回环监听，再查询 `ping/status` 并核验能力和实际状态；需要写入时申请新 lease，在写前再次核对原设备。成功日志显示核验后的有效状态，不把横屏或摇动抑制误报为已显示。

联动不发送 `burnInAll` 或 `setAll`，不拉起 WOL、不修改窗口用户开关。无用户开启窗口时仅提示手动开启。失败保留应用回执并记录“未确认”，不自动重放写入、不回退旧开关，种植继续。抖音监听持有控制权时，种植联动暂停，避免争用外部隐藏状态。旧设置字段 `overlay_when_star_closed` 保留，语义改为临时隐藏/恢复。

如果回环转发可用但 ping 接收阶段出现 10054、连接提前关闭或超时，助手只在同一设备下用有时限的只读诊断核对进程。显示「未检测到手机端 WOL 主进程」时，先手动打开手机「电脑唤醒」；显示「系统已冻结」时，切回应用确认恢复。进程可见但无回执并不等同于冻结。手机确认运行后可再观察下一次种植联动；不会自动唤起应用或重发旧命令。
