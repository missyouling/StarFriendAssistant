# M3-A 安卓客户端设计（sfa_android）

> 状态：设计待审。批准后才进入实现（superpowers 的 HARD GATE）。
> 版本：v1，2026-12-15。
> 事实/判断标注：**[事实]** 可在仓库或实测记录中核验；**[判断]** 是我的技术主张；**[待验证]** 需实现阶段或真机确认。

---

## 1. 目标与非目标

**目标**：交付一个可安装的 APK，让用户只用手机完成三件事——扫码配对、维持隧道、在手机上控制云端任务。App 不承载任何业务逻辑。

**非目标（明确不做）**：
1. 不做 adb 迁移，不做设备端图像识别，不做本地任务编排。
2. 不做账号注册/登录界面（账号体系在 Web，App 只在配对时一次性换取设备令牌）。
3. 不做 WOL、Push Kit、悬浮窗、屏幕常亮（与 Web 端裁剪保持一致）。
4. 不做多设备管理（一个账号一台活动设备，服务端已是这个约束）。

---

## 2. 硬约束

| 约束 | 落地方式 |
| --- | --- |
| 本机禁止装 Android SDK / 跑 Gradle / gomobile | 所有构建在 GitHub Actions（本节第 9 段） |
| APK 只打 `arm64-v8a` | `ndk.abiFilters "arm64-v8a"`，体积可控 |
| UI 不得出现 token / 服务器地址 / 远端端口 | 状态机只暴露枚举与时间戳；日志层做白名单脱敏 |
| 配置不落盘 | frpc 参数以 JSON 传入 Go 层，内存构建配置；只有 `device_token` 加密存储 |
| 上游零侵入 | 全部代码在 `sfa_android/`，不触碰仓库根任何文件 |

---

## 3. 三项已确认决策

| 决策 | 结论 | 依据 | 代价 |
| --- | --- | --- | --- |
| hdc 获取 | 先查 VPS/VM 是否已有现成 Linux 版 hdc，有则复用挂载；两边都没有再远程下载解包 | 2.5 GB SDK 只为取一个二进制，不划算 | 若旧项目用的是 x86_64 hdc 而 VPS 是 ARM，需要 qemu 转译（上游脚本即此做法） |
| 安卓技术栈 | Kotlin + Jetpack Compose | 前台服务、相机、Keystore 都是一等公民；无跨平台层，保活链路最短 | 只支持 Android，无 iOS 复用 |
| frpc 集成 | Go 库经 gomobile 编成 AAR，进程内启动 | 规避高版本 Android 对执行外部二进制的限制（`exec` 受限、SELinux 拒绝 app 数据目录执行）；配置可纯内存传入 | AAR 体积增加约 8–12 MB；gomobile 对新 Go 版本有兼容坑 |

---

## 4. 架构

```
┌──────────────────────── Android App（Kotlin + Compose）────────────────────────┐
│  ui/        ConnectTab · ConfigTab · TaskTab · LogTab（四个 Tab，无导航层级）    │
│  domain/    BindFlow（扫码→兑换→启动）· TunnelState · TaskState · LogStream     │
│  data/      ApiClient(OkHttp+SSE) · SecureStore(Keystore) · Prefs(端口/网络模式) │
│  frp/       FrpcBridge（AAR 的 Kotlin 封装，JSON 进 JSON 出）                    │
│  service/   TunnelService（前台服务 + 无声音频 + 心跳）                          │
└───────────────────────────────────┬────────────────────────────────────────────┘
                                    │ AAR（Go）
                        ┌───────────▼───────────┐
                        │ frpc 进程内实例         │
                        │ 内存构建配置 → Start    │
                        └───────────┬───────────┘
                                    │ TCP → frps:7000
                              ┌─────▼─────┐
                              │  frps     │──→ 127.0.0.1:<remote_port> → hdc
                              └───────────┘
```

**进程内 frpc 的设计要点**

- Go 侧只暴露三个函数：`Start(jsonConfig) (handle string, err error)`、`Stop(handle string) error`、`Status(handle string) (json string)`。gomobile 对复杂类型的绑定很挑剔，用 JSON 字符串进出最稳。
- Go 侧 `frpc` 依赖固定 pin 到 `github.com/fatedier/frp v0.72.1`，与服务端实测版本一致。
- **[待验证]** frp 的 `client.NewService` 能否完全从内存配置结构体启动而不读配置文件。若必须落文件，退路是写入 `cacheDir` 下 0700 目录、启动后立即 unlink，并在设计上把它算作"短暂落盘"风险。

---

## 5. 四个 Tab 的交互

### 5.1 连接（Connect）

| 元素 | 行为 |
| --- | --- |
| 扫码按钮 | CameraX + ZXing 解码；**不用 ML Kit**（鸿蒙兼容层通常无 GMS） |
| 状态徽标 | `未配对 / 兑换中 / 隧道已连 / 已断线重试中`，只显示枚举与时间 |
| 本机调试端口（唯一用户可填项） | 数字输入，默认空；空则用自动探测结果 |
| 本地地址模式 | `loopback（默认） / 局域网 IP` 二选一，展示探测到的 IP 供确认，**不展示远端端口** |
| 一键断开 | 停 frpc + 停前台服务 |

流程：扫码 → `POST /api/v1/bind/claim`（HTTPS）→ 得到 `device_token` 与 `tunnel` 参数 → 参数进内存 → `FrpcBridge.Start` → 前台服务启动 → 状态轮询 `/api/v1/link/status`。

### 5.2 配置（Config）

- `GET /api/v1/config` 渲染 `schema.groups`，字段类型完全由服务端 `features.py` 决定，**App 不内置任何开关名单**（服务端加字段不用发版）。
- 保存走 `PATCH /api/v1/config`，成功提示「已保存，下一轮生效」。
- 通知分组只会有 Email 一类；App 不提供任何渠道选择。

### 5.3 启动（Task）

- 展示 `GET /api/v1/task` 的 `status/message/capacity`；按钮态由服务端状态驱动。
- 启动/停止走 POST，失败按服务端 `msg` 原文展示（服务端文案已是中文且面向用户）。

### 5.4 日志（Log）

- 首选 `GET /api/v1/logs/stream`（SSE，OkHttp `EventSource` 可带 `Authorization` 头），断线后退避重连，`cursor` 续传。
- 兜底：SSE 连续失败 3 次转轮询 `/api/v1/logs?cursor=`。
- 本地只保留最近 300 行；不做搜索、不做导出。

---

## 6. 安全设计

| 项 | 做法 |
| --- | --- |
| 设备令牌 | Android Keystore 生成 AES-256 密钥，加密后存 `EncryptedSharedPreferences`；根权限外不可读 |
| 票据 | 只在内存存活，兑换后立即丢弃；不写日志 |
| 隧道参数 | 只在内存与 AAR 之间传递；UI 层数据结构里不含 token 字段，从类型上杜绝误渲染 |
| 日志脱敏 | 统一 `Redactor`：任何形如 32 位以上 hex、`sfa://bind/`、`secret` 键的值替换为 `***` |
| 传输 | 仅 HTTPS；`api_base` 来自 claim 响应的 `api_base`，不接受用户输入 |
| 截图防护 | `WindowManager.LayoutParams.FLAG_SECURE`（防止二维码/状态被截屏外传），欢迎屏除外 |
| 权限 | INTERNET、CAMERA、FOREGROUND_SERVICE、FOREGROUND_SERVICE_MEDIA_PLAYBACK、POST_NOTIFICATIONS、ACCESS_NETWORK_STATE、WAKE_LOCK、REQUEST_IGNORE_BATTERY_OPTIMIZATIONS（跳转引导，不静默申请） |

---

## 7. 卓易通 + Mate 80（鸿蒙 7.0）适配

**[事实]** 用户实测机型为华为 Mate 80 / 鸿蒙 7.0，App 经卓易通（安卓兼容层）运行。

设计要应对三个已知不确定性：

1. **兼容层内的 `127.0.0.1` 未必等于宿主机的 loopback**：因此「本机地址模式」提供 loopback 与 WLAN IP 两档，默认 loopback，失败一次后提示切换到 WLAN IP（不自动改，避免静默换目标）。
2. **鸿蒙无线调试端口随机**：自动探测策略为——扫描本机 `30000–65535` 中可疑端口不现实，改为「读取用户填写的端口 + 记忆上次成功端口」；探测通过发送一次 TCP 连接并在 300 ms 内判断是否被立即关闭（adb/hdc 服务端会保持连接）来验证。**[待验证]** 该启发式在兼容层里的准确性。
3. **后台策略更激进**：保活三件套之外，增加「前台服务被杀后由 `AlarmManager` 每分钟复查一次并重建」的兜底（仅当用户开启「强保活」开关时启用，避免耗电投诉）。

保活三件套（缺一不可）：

- `startForeground` + 常驻通知（`mediaPlayback` 类型）；
- `AudioTrack` 播放 44.1 kHz 单声道静音 PCM 循环，音量 0（系统的媒体会话判定依赖真实播放）；
- 引导加入电池优化白名单（跳系统设置页，不静默申请）。

---

## 8. 目录结构

```
sfa_android/
├── settings.gradle.kts · build.gradle.kts · gradle.properties
├── gradle/libs.versions.toml
├── app/
│   ├── build.gradle.kts           # abiFilters=arm64-v8a, minSdk 26, targetSdk 34
│   └── src/main/
│       ├── AndroidManifest.xml
│       ├── java/com/mozuiapp/sfa/
│       │   ├── ui/{connect,config,task,log}/…
│       │   ├── domain/{BindFlow,TunnelState,TaskState,LogStream,Redactor}.kt
│       │   ├── data/{ApiClient,SecureStore,LocalPrefs}.kt
│       │   ├── frp/FrpcBridge.kt
│       │   └── service/TunnelService.kt
│       └── res/…
├── frpcbridge/                     # Go 侧（gomobile 入口）
│   ├── go.mod                      # fatedier/frp v0.72.1
│   └── bridge.go                   # Start / Stop / Status
└── tools/build-aar.sh              # 本地不使用，仅 CI 与 VM 使用
```

---

## 9. 构建与发布（CI）

`.github/workflows/sfa-android-ci.yml`，`workflow_dispatch` + push 到 `sfa-android` 分支触发：

1. `ubuntu-latest`，装 JDK 17、Android SDK（`cmdline-tools` + `platforms;android-34` + `build-tools;34.0.0` + `ndk;26.1.10909125`）。
2. 装 Go（pin 1.22.x），`go install golang.org/x/mobile/cmd/gomobile@latest`，`gomobile init`。
3. `gomobile bind -target=android/arm64 -androidapi 26 -o app/libs/frpcbridge.aar ./frpcbridge`。
4. `./gradlew :app:assembleRelease`，签名从仓库 Secrets 注入（`ANDROID_KEYSTORE_BASE64` / `…_PASSWORD` / `…_KEY_ALIAS`）。
5. 产物：`sfa-client-<version>-arm64.apk` 上传 artifact；打 tag 时同时发 GitHub Release。
6. 需要时同步更新 `/app/download` 的短链目标（服务端 `store.set_short_links`，不需要重新发版 APK）。

**[事实]** 现有 CI `sfa-web-ci.yml` 只监听 `sfa-web` 分支；安卓 CI 单独一个文件，互不影响。

---

## 10. 测试与验收

| 层 | 手段 |
| --- | --- |
| Go bridge | `go test ./frpcbridge`：JSON 参数校验、重复 Start 幂等、Stop 后 Status 为 stopped |
| Kotlin 单测 | 票据解析、URL 构造、`Redactor` 脱敏、状态机迁移；CI 跑 `./gradlew test` |
| 构建门禁 | CI 必须产出 APK 且 `aapt dump badging` 含 `native-code: 'arm64-v8a'` |
| 真机验收（M3-B） | 扫码配对成功 → 连接页显示「隧道已连」→ Web 端 `/app/connect` 变「在线」→ 起任务 → 日志有输出 → 锁屏 30 分钟仍在线 → 杀进程后 60 秒自恢复 |

---

## 11. 里程碑

| 阶段 | 内容 | 完成标志 |
| --- | --- | --- |
| A1 | 骨架 + CI 空跑（无 AAR） | CI 能产出未签名的 debug APK |
| A2 | Go bridge + AAR 集成 | CI 产出含 AAR 的 APK，App 内可 Start/Stop（对本地 frps） |
| A3 | 扫码 + 兑换 + 安全存储 | 真机扫码拿到令牌并持久化，重启后仍可用 |
| A4 | 四 Tab 完成 | 配置读写、任务启停、SSE 日志在真机可用 |
| A5 | 保活 + 发布 | Release APK 挂到 `/app/download`，进入 M3-B |

---

## 12. 风险与降级

| 风险 | 影响 | 降级方案 |
| --- | --- | --- |
| gomobile 与 frp v0.72.1 的 Go 版本冲突 | AAR 编不出来 | pin Go 1.22 + frp 0.72.1 组合先验证；仍失败则改用「frpc 内核裁剪版」独立仓库 |
| frpc 必须落配置文件才能启动 | 违背"不落盘" | 写 `cacheDir` 0700 + 启动后 unlink；文档标注为已接受风险 |
| 兼容层 loopback 不通 | 隧道连上但 hdc 不可达 | 切 WLAN IP 模式；服务端 `devices.local_ip` 已支持 |
| 兼容层禁前台服务 | 保活失效 | 退到 `AlarmManager` 恢复 + 用户手动保活；如实告知可用性下降 |
| ZXing 在兼容层相机回调异常 | 无法扫码 | 增加「手动粘贴配对串」隐藏入口（长按扫码按钮） |

---

## 13. 需要你确认的 5 个参数

1. 包名：建议 `com.mozuiapp.sfa`。
2. App 显示名：建议「星空助手」。
3. `minSdk`：建议 26（Android 8.0），兼容层一般满足；若你要更低请说。
4. 签名 keystore：你提供（我把它转成 GitHub Secrets 的操作步骤写进文档），还是先做 debug 签名包用于 M3-B 联调？
5. APK 分发：直接挂 GitHub Release（公开可下载），还是放你的对象存储/COS 后用短链指向？