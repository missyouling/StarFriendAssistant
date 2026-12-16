# sfa_harmony — 星友助手鸿蒙原生客户端

## 为什么有这一层

安卓版（`sfa_android/`，已冻结）的 `frpc` 跑在卓易通容器里，容器与鸿蒙宿主不是同一个
网络命名空间：真机实测 `127.0.0.1:42555` 与 `192.168.2.70:42555` 均返回
`ECONNREFUSED`，宿主机 `hdc` 也是 `Offline`。鸿蒙原生应用直接跑在宿主进程内，
`127.0.0.1` 就是宿主 loopback，这是绕开该限制的唯一可靠路径。

## 目录

```
native/frpcbridge    Go 隧道封装（从安卓版原样迁移，逻辑未改）
native/frpcabi       C ABI 导出层（package main + //export）
native/napibridge    N-API 桥接层（C++，把 C ABI 包成 ArkTS 可 import 的模块）
entry/               ArkTS 应用（三 Tab：连接 / 控制 / 日志）
```

## 编译链路（CI 自动执行，本机无需 DevEco）

1. `go build -buildmode=c-archive` 交叉编译 `libfrpcbridge.a`（aarch64）
2. OHOS NDK clang `--target=aarch64-linux-ohos` 把 `bridge.cpp` + 静态库链成
   `libfrpcbridge.so`
3. hvigor 打包 HAP，`entry/libs/arm64-v8a/libfrpcbridge.so` 随包

为什么用 `c-archive` 而不是 `c-shared`：鸿蒙 musl 加载器对 c-shared 的 TLS 与
构造段兼容性不稳定，静态库 + 自编 `.so` 能把符号与依赖完全掌握在自己手里。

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
hvigorw --mode module -p product=default assembleHap --no-daemon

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
```
