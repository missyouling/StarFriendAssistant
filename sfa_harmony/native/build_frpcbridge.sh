#!/usr/bin/env bash
# Gate 22C / v0.2.28：准备鸿蒙原生隧道库 entry/libs/arm64-v8a/libfrpcbridge.so。
#
# 默认（推荐）：使用仓库内已固化的 v0.2.26 验证版预编译库
#   sfa_harmony/native/prebuilt/arm64-v8a/libfrpcbridge.so
#   （pinned sha256 = c34986dfb684f0361b9dc696de204d69d303ea7b2832d5b454825520d86ec2d2）
# 复制到 entry/libs/arm64-v8a/ 并执行 ELF 硬门禁。
#
# 可选：
#   --from-hap <path>   从已知可用的旧版 HAP 中恢复该原生库
#   --rebuild           按已验证配方重新编译（需要 OHOS NDK 与 NAPI 头文件；
#                       必须提供 stub 目录或真实 libace_napi.z.so 供链接）
#
# 任何产物都必须通过 scripts/verify_frpcbridge_elf.sh 四项硬约束，否则非 0 退出：
#   NEEDED 含 libace_napi.z.so + libc.so；FLAGS_1 含 NODELETE；
#   零 PT_TLS 段；零 TLS 类重定位；AArch64 共享库。
#
# 历史教训（v0.2.27）：不得用桌面 linux 目标重新编译本库——Go runtime 在
# linux/arm64 上会对 cgo TLS 使用 initial-exec 模型，产物带 PT_TLS 与 TLS_TPR
# 重定位，鸿蒙 musl dlopen 直接失败，frpc 隧道无法启动。重新编译只能使用
# GOOS=android GOARCH=arm64、OHOS sysroot、-D__MUSL__ 并链接 -lace_napi.z/-z,nodelete，
# 且必须通过 ELF 硬门禁。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HARMONY_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PREBUILT="$HARMONY_ROOT/native/prebuilt/arm64-v8a/libfrpcbridge.so"
PINNED_SHA="c34986dfb684f0361b9dc696de204d69d303ea7b2832d5b454825520d86ec2d2"
OUT_DIR="$HARMONY_ROOT/entry/libs/arm64-v8a"
OUT="$OUT_DIR/libfrpcbridge.so"
VERIFY="$HARMONY_ROOT/scripts/verify_frpcbridge_elf.sh"

mode="prebuilt"
from_hap=""

while [ $# -gt 0 ]; do
  case "$1" in
    --from-hap)
      shift
      [ $# -gt 0 ] || { echo "用法: $0 --from-hap <hap路径>" >&2; exit 2; }
      mode="hap"
      from_hap="$1"
      ;;
    --rebuild)
      mode="rebuild"
      ;;
    *)
      echo "未知参数：$1" >&2
      exit 2
      ;;
  esac
  shift
done

mkdir -p "$OUT_DIR"

case "$mode" in
  prebuilt)
    [ -f "$PREBUILT" ] || { echo "[原生库] 失败：缺少预编译库 $PREBUILT" >&2; exit 1; }
    actual="$(sha256sum "$PREBUILT" | awk '{print $1}')"
    if [ "$actual" != "$PINNED_SHA" ]; then
      echo "[原生库] 失败：预编译库 SHA256 与 pinned 不一致：$actual != $PINNED_SHA" >&2
      exit 1
    fi
    cp -f "$PREBUILT" "$OUT"
    ;;
  hap)
    [ -f "$from_hap" ] || { echo "[原生库] 失败：HAP 不存在：$from_hap" >&2; exit 1; }
    unzip -p "$from_hap" libs/arm64-v8a/libfrpcbridge.so >"$OUT.tmp"
    mv -f "$OUT.tmp" "$OUT"
    ;;
  rebuild)
    NDK="${OHOS_NDK:-/root/ohos-cli/command-line-tools/sdk/default/openharmony/native}"
    NODE_INC="${NODE_INC:-/usr/local/node22/include/node}"
    STUB_DIR="${ANDROID_STUB_DIR:-}"
    if [ ! -d "$NDK" ]; then
      echo "[原生库] 失败：未找到 OHOS NDK：$NDK（可设置 OHOS_NDK）" >&2
      exit 1
    fi
    if [ ! -f "$NODE_INC/node_api.h" ]; then
      echo "[原生库] 失败：未找到 node_api.h（可设置 NODE_INC）" >&2
      exit 1
    fi
    if [ -z "$STUB_DIR" ] || [ ! -d "$STUB_DIR" ]; then
      echo "[原生库] 失败：重新编译需设置 ANDROID_STUB_DIR（提供 libace_napi.z.so 供链接）" >&2
      exit 1
    fi
    WORK="$(mktemp -d /tmp/frpcbridge-build-XXXXXX)"
    trap 'rm -rf "$WORK"' EXIT
    (
      cd "$HARMONY_ROOT/native/frpcabi"
      export GOOS=android
      export GOARCH=arm64
      export CGO_ENABLED=1
      export CC="$NDK/llvm/bin/aarch64-linux-ohos-clang"
      export CGO_CFLAGS="-I$NDK/sysroot/usr/include -I$NODE_INC -I$STUB_DIR -D__MUSL__"
      export CGO_LDFLAGS="-Wl,--no-as-needed -Wl,-soname,libfrpcbridge.so -L$STUB_DIR -lace_napi.z -Wl,-z,nodelete"
      export GOFLAGS="-mod=mod"
      go build -buildmode=c-archive -o "$WORK/libfrpcbridge.a" .
    )
    "$NDK/llvm/bin/aarch64-linux-ohos-clang" -shared -fPIC \
      --sysroot="$NDK/sysroot" \
      -I"$NDK/sysroot/usr/include" \
      -I"$NODE_INC" -I"$STUB_DIR" \
      -Wl,--no-as-needed -Wl,-soname,libfrpcbridge.so \
      -Wl,-z,nodelete -L"$STUB_DIR" \
      "$HARMONY_ROOT/native/napibridge/bridge.c" "$WORK/libfrpcbridge.a" \
      -lace_napi.z -o "$OUT"
    ;;
esac

bash "$VERIFY" "$OUT"
