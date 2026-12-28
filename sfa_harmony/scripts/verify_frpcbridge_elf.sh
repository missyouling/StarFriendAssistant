#!/usr/bin/env bash
# Gate 22C / v0.2.28：libfrpcbridge.so 鸿蒙 musl 兼容 ELF 硬门禁。
#
# 背景：v0.2.27 发版时误按 GOOS=linux 重建原生库，产物缺失 libace_napi.z.so 依赖、
# 带 PT_TLS 与 initial-exec TLS 重定位，导致鸿蒙 musl dlopen 报
# "initial-exec TLS resolves to dynamic definition"，frpc 隧道无法启动。
#
# 用法：
#   bash sfa_harmony/scripts/verify_frpcbridge_elf.sh <sfa-harmony-signed.hap>
#   bash sfa_harmony/scripts/verify_frpcbridge_elf.sh <libfrpcbridge.so>
#
# 校验项（任一不满足立即非 0 退出并中止构建/发版）：
#   1. ELF64、AArch64、DYN 共享库；
#   2. NEEDED 同时包含 libace_napi.z.so 与 libc.so；
#   3. FLAGS_1 包含 NODELETE；
#   4. 零 PT_TLS 段，且重定位表零 TLS 类重定位（initial-exec / TLS_TPR / TPREL 等）。
set -euo pipefail
# 强制英文输出，避免中文/其他 locale 下 readelf 字段名被本地化导致解析失败
export LC_ALL=C
export LANG=C

usage() {
  echo "用法: $0 <sfa-harmony-signed.hap | libfrpcbridge.so>" >&2
  exit 2
}

TARGET="${1:-}"
if [ -z "$TARGET" ]; then
  usage
fi
if [ ! -f "$TARGET" ]; then
  echo "[ELF门禁] 失败：文件不存在：$TARGET" >&2
  exit 1
fi

TMP_LIB=""
cleanup() {
  if [ -n "$TMP_LIB" ] && [ -f "$TMP_LIB" ]; then
    rm -f "$TMP_LIB"
  fi
}
trap cleanup EXIT

case "$TARGET" in
  *.hap)
    if ! command -v unzip >/dev/null 2>&1; then
      echo "[ELF门禁] 失败：缺少 unzip，无法从 HAP 取出原生库" >&2
      exit 1
    fi
    TMP_LIB="$(mktemp /tmp/frpcbridge-elf-XXXXXX.so)"
    if ! unzip -p "$TARGET" libs/arm64-v8a/libfrpcbridge.so >"$TMP_LIB" 2>/dev/null; then
      echo "[ELF门禁] 失败：HAP 内缺少 libs/arm64-v8a/libfrpcbridge.so" >&2
      exit 1
    fi
    if [ ! -s "$TMP_LIB" ]; then
      echo "[ELF门禁] 失败：HAP 内 libs/arm64-v8a/libfrpcbridge.so 为空" >&2
      exit 1
    fi
    LIB="$TMP_LIB"
    ;;
  *)
    LIB="$TARGET"
    ;;
esac

for tool in readelf od sha256sum stat; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "[ELF门禁] 失败：缺少命令 $tool" >&2
    exit 1
  fi
done

die() {
  echo "[ELF门禁] 失败：$*" >&2
  exit 1
}

MAGIC="$(head -c 4 "$LIB" | od -An -tx1 | tr -d ' \n')"
if [ "$MAGIC" != "7f454c46" ]; then
  die "不是合法 ELF 文件（magic=$MAGIC）"
fi

HEADER="$(readelf -hW "$LIB")"
echo "$HEADER" | grep -q "Class:[[:space:]]*ELF64" || die "必须为 ELF64"
echo "$HEADER" | grep -Eq "Machine:[[:space:]]*AArch64" || die "架构必须为 AArch64"
echo "$HEADER" | grep -Eq "Type:[[:space:]]*DYN" || die "必须为共享库（DYN）"

DYNAMIC="$(readelf -dW "$LIB")"
echo "$DYNAMIC" | grep -Eq "\(NEEDED\).*\[libace_napi\.z\.so\]" \
  || die "NEEDED 缺少 libace_napi.z.so（NAPI 符号将无法解析，ArkTS import 得到 undefined）"
echo "$DYNAMIC" | grep -Eq "\(NEEDED\).*\[libc\.so\]" \
  || die "NEEDED 缺少 libc.so"
echo "$DYNAMIC" | grep -Eq "\(FLAGS_1\).*NODELETE" \
  || die "FLAGS_1 缺少 NODELETE（缺少 -Wl,-z,nodelete 链接参数）"

PROGRAM="$(readelf -lW "$LIB")"
if echo "$PROGRAM" | awk '$1 == "TLS" { found = 1 } END { exit found ? 0 : 1 }'; then
  die "存在 PT_TLS 段（鸿蒙 musl 不支持带静态 TLS 的 Go 原生库，会 dlopen 失败）"
fi

RELOCS="$(readelf -rW "$LIB")"
if echo "$RELOCS" | grep -Eq "R_AARCH64_[A-Z0-9_]*(TLS|TPOFF|TPREL|DTPMOD|DTPREL|TLSDESC)"; then
  die "存在 TLS 类重定位（initial-exec / TPREL / TPOFF 等），鸿蒙 musl 无法加载"
fi
if echo "$RELOCS" | grep -Eq "TLS_TPR|TLS_TPOFF|TLS_TPREL|TLS_DTPMOD|TLS_DTPREL|TLSDESC"; then
  die "存在 TLS 类重定位（TLS_TPR / TPREL / DTPMOD 等），鸿蒙 musl 无法加载"
fi

echo "[ELF门禁] PASS：${TARGET} 满足鸿蒙 musl 兼容硬约束"
echo "  arch=$(echo "$HEADER" | awk -F: '/Machine:/ { gsub(/^[ \t]+/, "", $2); print $2 }')"
echo "  sha256=$(sha256sum "$LIB" | awk '{print $1}')"
echo "  size=$(stat -c%s "$LIB")"
echo "$DYNAMIC" | grep -E "\(NEEDED\)|\(FLAGS_1\)" | sed 's/^/  /'
echo "  PT_TLS=0 TLS_RELOC=0"
