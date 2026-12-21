#!/usr/bin/env bash
# Gate 12F · 自动重签脚本模板（无任何敏感信息；证书/密码只从宿主机 signing.env 读取）
#
# 契约（与 sfa_web/agc_signing.py 的 resign_release 对齐）：
#   - 无参数执行（AGC_RESIGN_CMD=/srv/sfa/signing/resign.sh）：
#       读取 /data/releases/sfa-harmony-latest.hap（由 AGC 流程更新过 .p7b），
#       用 hap-sign-tool.jar sign-app 重签 → verify-app 校验 → 原子替换 latest.hap
#       并同步刷新 release.json 的 sha256 / size_bytes / updated_at（旧包滚动为 prev）。
#   - 可选参数 `[输入.hap] [输出.hap]`：仅签名并校验到指定输出（干跑验证用），不触碰版本库。
#
# 安全约定：
#   - 密码只从 signing.env（chmod 600）读取，绝不写日志、绝不出现在命令行回显中；
#   - 任何一步失败立即返回非 0，并保留清晰日志（不含密码）；
#   - 校验失败绝不替换目标文件（先写临时文件，校验通过后再原子替换）。
set -euo pipefail

SIGNING_ENV="${SIGNING_ENV:-/srv/sfa/signing/signing.env}"
if [ ! -r "$SIGNING_ENV" ]; then
  echo "[resign] 缺少签名环境文件：$SIGNING_ENV" >&2
  exit 2
fi
# shellcheck disable=SC1090
. "$SIGNING_ENV"

: "${SIGN_TOOL_JAR:?signing.env 缺少 SIGN_TOOL_JAR}"
: "${KEY_ALIAS:?signing.env 缺少 KEY_ALIAS}"
: "${KEYSTORE_FILE:?signing.env 缺少 KEYSTORE_FILE}"
: "${APP_CERT_FILE:?signing.env 缺少 APP_CERT_FILE}"
: "${PROFILE_FILE:?signing.env 缺少 PROFILE_FILE}"
: "${KEY_PWD_FILE:?signing.env 缺少 KEY_PWD_FILE}"

if [ ! -r "$KEY_PWD_FILE" ]; then
  echo "[resign] 无法读取密钥密码文件：$KEY_PWD_FILE" >&2
  exit 2
fi
KEY_PWD="$(cat "$KEY_PWD_FILE")"
if [ -z "$KEY_PWD" ]; then
  echo "[resign] 密钥密码为空" >&2
  exit 2
fi

JAVA_BIN="${JAVA_BIN:-java}"
if ! command -v "$JAVA_BIN" >/dev/null 2>&1; then
  echo "[resign] 未找到 java（请确认镜像已安装 headless JRE）" >&2
  exit 2
fi
if [ ! -r "$SIGN_TOOL_JAR" ]; then
  echo "[resign] 未找到签名工具：$SIGN_TOOL_JAR" >&2
  exit 2
fi

RELEASE_DIR="${RELEASE_DIR:-/data/releases}"
HAP_NAME="${HAP_NAME:-sfa-harmony-latest.hap}"
PREV_HAP_NAME="${PREV_HAP_NAME:-sfa-harmony-prev.hap}"
META_NAME="${META_NAME:-release.json}"
# AGC 流程刚拉取的新 Profile（存在且非空时优先于静态 p7b）
NEW_PROFILE="${NEW_PROFILE:-/data/signing/latest-profile.p7b}"

IN_HAP="${1:-}"
OUT_HAP="${2:-}"
DRY_RUN=0
if [ -n "$OUT_HAP" ]; then
  DRY_RUN=1
fi
if [ -z "$IN_HAP" ]; then
  IN_HAP="$RELEASE_DIR/$HAP_NAME"
fi
if [ ! -r "$IN_HAP" ]; then
  echo "[resign] 待重签安装包不存在：$IN_HAP" >&2
  exit 3
fi

ACTIVE_PROFILE="$PROFILE_FILE"
if [ -s "$NEW_PROFILE" ]; then
  ACTIVE_PROFILE="$NEW_PROFILE"
fi
if [ ! -r "$ACTIVE_PROFILE" ]; then
  echo "[resign] 无法读取 Profile：$ACTIVE_PROFILE" >&2
  exit 3
fi

SCRUB() {
  # 任何输出都过滤掉密码，避免日志泄露
  sed -e "s|${KEY_PWD}|***|g"
}

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sfa-resign.XXXXXX")"
trap 'rm -rf "$WORK_DIR"' EXIT
SIGN_LOG="$WORK_DIR/sign.log"
VERIFY_LOG="$WORK_DIR/verify.log"

TEMP_OUT="$WORK_DIR/resigned.hap"
echo "[resign] 输入：$IN_HAP"
echo "[resign] Profile：$ACTIVE_PROFILE"
echo "[resign] 工具：$SIGN_TOOL_JAR"

set +e
"$JAVA_BIN" -jar "$SIGN_TOOL_JAR" sign-app \
  -mode localSign \
  -keyAlias "$KEY_ALIAS" \
  -signAlg SHA256withECDSA \
  -appCertFile "$APP_CERT_FILE" \
  -profileFile "$ACTIVE_PROFILE" \
  -inFile "$IN_HAP" \
  -keystoreFile "$KEYSTORE_FILE" \
  -outFile "$TEMP_OUT" \
  -keyPwd "$KEY_PWD" \
  -keystorePwd "$KEY_PWD" >"$SIGN_LOG" 2>&1
SIGN_RC=$?
set -e
tail -n 6 "$SIGN_LOG" | SCRUB
if [ "$SIGN_RC" -ne 0 ] || [ ! -s "$TEMP_OUT" ]; then
  echo "[resign] 签名失败（rc=$SIGN_RC）" >&2
  exit 4
fi

set +e
"$JAVA_BIN" -jar "$SIGN_TOOL_JAR" verify-app \
  -inFile "$TEMP_OUT" \
  -outCertChain "$WORK_DIR/chain.cer" \
  -outProfile "$WORK_DIR/profile.p7b" >"$VERIFY_LOG" 2>&1
VERIFY_RC=$?
set -e
tail -n 6 "$VERIFY_LOG" | SCRUB
if [ "$VERIFY_RC" -ne 0 ] || ! grep -q "verify-app success" "$VERIFY_LOG"; then
  echo "[resign] 校验失败（rc=$VERIFY_RC），保留原文件不替换" >&2
  exit 5
fi
echo "[resign] verify-app success"

if [ "$DRY_RUN" = "1" ]; then
  mkdir -p "$(dirname "$OUT_HAP")"
  cp -f "$TEMP_OUT" "$OUT_HAP"
  echo "[resign] 干跑完成：$OUT_HAP（未触碰版本库）"
  exit 0
fi

# 原子替换版本库：旧 latest 滚动为 prev → 新包落 latest → 同步 release.json
NEW_SHA="$(sha256sum "$TEMP_OUT" | awk '{print $1}')"
NEW_SIZE="$(stat -c %s "$TEMP_OUT")"
mkdir -p "$RELEASE_DIR"
TARGET="$RELEASE_DIR/$HAP_NAME"
if [ -f "$TARGET" ]; then
  cp -f "$TARGET" "$RELEASE_DIR/$PREV_HAP_NAME" || true
fi
TARGET_TMP="$RELEASE_DIR/.resign-$$.hap"
cp -f "$TEMP_OUT" "$TARGET_TMP"
mv -f "$TARGET_TMP" "$TARGET"

META="$RELEASE_DIR/$META_NAME"
if [ -f "$META" ]; then
  META_TMP="$RELEASE_DIR/.release-$$.json"
  if command -v python3 >/dev/null 2>&1; then
    NEW_SHA="$NEW_SHA" NEW_SIZE="$NEW_SIZE" python3 - "$META" "$META_TMP" <<'PY'
import json, os, sys, time
src, dst = sys.argv[1], sys.argv[2]
try:
    with open(src, encoding="utf-8") as fh:
        meta = json.load(fh)
except Exception:
    meta = {}
if not isinstance(meta, dict):
    meta = {}
meta["sha256"] = os.environ["NEW_SHA"]
meta["size_bytes"] = int(os.environ["NEW_SIZE"])
meta["updated_at"] = int(time.time())
with open(dst, "w", encoding="utf-8") as fh:
    json.dump(meta, fh, ensure_ascii=False, indent=2)
PY
    mv -f "$META_TMP" "$META"
  else
    echo "[resign] 警告：缺少 python3，release.json 未同步 sha256" >&2
  fi
fi
echo "[resign] 已更新版本库：$TARGET sha256=$NEW_SHA size=$NEW_SIZE"
