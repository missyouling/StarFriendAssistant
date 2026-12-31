# sfa_harmony — 星空助手鸿蒙原生客户端

## 为什么有这一层

早期安卓版（已移除）的 `frpc` 跑在卓易通容器里，容器与鸿蒙宿主不是同一个
网络命名空间：真机实测 `127.0.0.1:42555` 与 `192.168.2.70:42555` 均返回
`ECONNREFUSED`，宿主机 `hdc` 也是 `Offline`。鸿蒙原生应用直接跑在宿主进程内，
`127.0.0.1` 就是宿主 loopback，这是绕开该限制的唯一可靠路径。

## 目录

```
native/frpcbridge    Go 隧道封装（从安卓版原样迁移，逻辑未改）
native/frpcabi       C ABI 导出层（package main + //export）
native/napibridge    N-API 桥接层（C++，把 C ABI 包成 ArkTS 可 import 的模块）
entry/               ArkTS 应用（四 Tab：连接 / 种植 / 聊天 / 日志；采集等重型模块由 Web 端承载）
```

## 编译链路（CI 自动执行，本机无需 DevEco）

1. **优先使用已固化的原生库**：`native/prebuilt/arm64-v8a/libfrpcbridge.so`（来自 v0.2.26
   已验证 HAP，SHA256 `c34986dfb684f0361b9dc696de204d69d303ea7b2832d5b454825520d86ec2d2`）。
   构建前执行 `bash sfa_harmony/native/build_frpcbridge.sh`：默认复制该预编译库到
   `entry/libs/arm64-v8a/` 并自动过 ELF 硬门禁。
2. 如需重新编译：`go build -buildmode=c-archive`（必须 `GOOS=android GOARCH=arm64`、
   OHOS sysroot、`-D__MUSL__`），再由 OHOS NDK clang 链成 `libfrpcbridge.so`，链接参数必须含
   `-Wl,--no-as-needed -Wl,-soname,libfrpcbridge.so -lace_napi.z -Wl,-z,nodelete`；
   同样必须通过 ELF 硬门禁。**禁止使用桌面 linux 目标重编本库**。
3. hvigor 打包 HAP，`entry/libs/arm64-v8a/libfrpcbridge.so` 随包。

为什么用 `c-archive` 而不是 `c-shared`：鸿蒙 musl 加载器对 c-shared 的 TLS 与
构造段兼容性不稳定，静态库 + 自编 `.so` 能把符号与依赖完全掌握在自己手里。

## ELF 发版硬门禁（v0.2.28 起，永久生效）

发版前必须对最终签名 HAP（或预编译 `.so`）执行：

```bash
bash sfa_harmony/scripts/verify_frpcbridge_elf.sh sfa-harmony-signed.hap
```

四项硬约束任一不满足立即非 0 退出并中止发版：

1. `NEEDED` 同时包含 `libace_napi.z.so` 与 `libc.so`；
2. `FLAGS_1` 包含 `NODELETE`；
3. **零 `PT_TLS` 段**、重定位表**零 TLS 类重定位**（`TLS_TPR` / `TPREL` / `TPOFF` 等）；
4. 架构为 `AArch64` 共享库（DYN）。

> 背景：v0.2.27（1000028）发版时误用 `GOOS=linux` 重编该库，缺失 `libace_napi.z.so` 且带
> initial-exec TLS，安装后鸿蒙 musl `dlopen` 失败，frpc 隧道无法启动（App 心跳在线但
> `127.0.0.1:10002` 不监听）。v0.2.27 已撤回；v0.2.28（1000029）恢复验证版原生库并固化上述门禁。

## 签名

CI 从 GitHub Secrets 读 `SFA_P12_BASE64` / `SFA_CER_BASE64` / `SFA_P7B_BASE64`
与 `SFA_P12_PASSWORD` / `SFA_KEY_ALIAS`。缺任何一个就只产未签名 HAP，流水线仍应绿。

## 分工边界（硬性）

| 环境 | 职责 |
| --- | --- |
| **VPS** | 只跑生产服务：`sfa-web` + `frps`。不托管构建工具链，不开内部下载路由。 |
| **VM** | 全部开发/编译/打包/签名。`command-line-tools` 解压在 `/root/ohos-cli/`，证书在 `/root/sfa-signing/`。 |

HAP 产出后直接从 VM 内网 `scp` 到开发机，用 `hdc install -r` 覆盖安装；不经 VPS，也不经 GitHub 云端中转。

## VM 上一键出包

```bash
export DEVECO_SDK_HOME=/root/ohos-cli/command-line-tools/sdk
export PATH=/root/ohos-cli/command-line-tools/bin:$PATH

cd /root/sfa_harmony
# 1) 准备原生库并过 ELF 硬门禁（默认复制 native/prebuilt 已验证版本）
bash native/build_frpcbridge.sh

# 2) Release 打包
hvigorw --mode module -p product=default -p buildMode=release assembleHap --no-daemon

SIGNTOOL=/root/ohos-cli/command-line-tools/sdk/default/openharmony/toolchains/lib/hap-sign-tool.jar
PASS="$(cat /root/sfa-signing/pass.txt)"
java -jar "$SIGNTOOL" sign-app -mode localSign -keyAlias sfa \
  -signAlg SHA256withECDSA \
  -appCertFile /root/sfa-signing/sfa-debug.cer \
  -profileFile /root/sfa-signing/sfa-profileDebug.p7b \
  -inFile entry/build/default/outputs/default/entry-default-unsigned.hap \
  -keystoreFile /root/sfa-signing/sfa.p12 \
  -outFile /root/sfa_harmony/sfa-harmony-signed.hap \
  -keyPwd "$PASS" -keystorePwd "$PASS"

java -jar "$SIGNTOOL" verify-app -inFile /root/sfa_harmony/sfa-harmony-signed.hap \
  -outCertChain /tmp/chain.cer -outProfile /tmp/prof.p7b

# 3) 对最终签名 HAP 运行 ELF 硬门禁（必须 PASS 才能发布）
bash /root/sfa_harmony/scripts/verify_frpcbridge_elf.sh /root/sfa_harmony/sfa-harmony-signed.hap
```

> 当前版本：`v0.2.31 (1000032)`（Gate 24B：自动建连隧道 + 电源键控种植 + 种植 Tab 简化控制 + 嫩芽图标；上一版 `v0.2.30 (1000031)` 为 Gate 24 4 Tab 瘦身版，`v0.2.28 (1000029)` 恢复验证版原生库并固化 ELF 发版门禁）。
