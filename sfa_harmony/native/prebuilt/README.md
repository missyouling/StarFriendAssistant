# libfrpcbridge.so 预编译产物说明（Gate 22C / v0.2.28）

`arm64-v8a/libfrpcbridge.so` 固化的是 **v0.2.26（1000027）已上线验证版本**，从 v0.2.26 签名 HAP 中提取：

- 文件大小：`16,043,856` 字节
- SHA256：`c34986dfb684f0361b9dc696de204d69d303ea7b2832d5b454825520d86ec2d2`
- 对应源码：`sfa_harmony/native/frpcabi` + `sfa_harmony/native/frpcbridge` + `sfa_harmony/native/napibridge`（自 v0.2.26 起未变更）
- ELF 约束（`scripts/verify_frpcbridge_elf.sh` 强制校验）：
  - `NEEDED`：`libace_napi.z.so`、`libc.so`
  - `FLAGS_1`：`NOW NODELETE`
  - `PT_TLS` 段：0；TLS 类重定位：0
  - `AArch64` 共享库（DYN）

## 背景

v0.2.27 发版时在 VM 上误用 `GOOS=linux` 重新编译了 `libfrpcbridge.so`，产物唯独依赖 `libc.so`、带 `PT_TLS` 与 `R_AARCH64_TLS_TPR` 重定位，鸿蒙 musl `dlopen` 失败导致 frpc 隧道无法启动（手机 App 心跳在线但 `127.0.0.1:10002` 永不监听）。

## 正确流程

1. 构建前执行 `bash sfa_harmony/native/build_frpcbridge.sh`（默认复制本预编译库到 `entry/libs/arm64-v8a/` 并过 ELF 门禁）；
2. 打包并签名；
3. 发版前对最终签名 HAP 执行 `bash sfa_harmony/scripts/verify_frpcbridge_elf.sh <sfa-harmony-signed.hap>`，必须 PASS；
4. 禁止使用桌面 linux 目标重编本库；如需重编（`--rebuild`），必须 `GOOS=android GOARCH=arm64`、OHOS sysroot、`-D__MUSL__`、`-lace_napi.z`、`-Wl,-z,nodelete`，且产物同样必须通过 ELF 硬门禁后才能覆盖本预编译库。
