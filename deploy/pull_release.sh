#!/usr/bin/env bash
# Gate 7D · VPS 机房直链秒拉 HAP（替代 19~35 分钟家宽慢传）
#
# 用法：
#   deploy/pull_release.sh <https-hap-url> [sha256] [version_code] [version_name]
#
# 例（GitHub Release 资产）：
#   deploy/pull_release.sh \
#     https://github.com/missyouling/StarFriendAssistant/releases/download/v0.2.4/sfa-harmony-signed.hap \
#     <64位sha256> 1000005 0.2.4
#
# 原理：在 VPS 本机 docker exec 进 sfa-web 容器，用标准库 urllib 流式下载到 releases 临时文件，
# 校验 .hap 后缀 / 体积上限 / sha256 后原子替换 latest，并把上一版滚动为 prev，最后 verify。
set -euo pipefail

URL="${1:?用法: pull_release.sh <https-hap-url> [sha256] [version_code] [version_name]}"
SHA="${2:-}"
CODE="${3:-0}"
NAME="${4:-}"

docker exec \
  -e PULL_URL="$URL" \
  -e PULL_SHA="$SHA" \
  -e PULL_CODE="$CODE" \
  -e PULL_NAME="$NAME" \
  sfa-web python3 -c '
import json
import os
from sfa_web import app_release

meta = app_release.pull_release(
    url=os.environ["PULL_URL"],
    sha256=os.environ.get("PULL_SHA", ""),
    version_code=int(os.environ.get("PULL_CODE") or 0) or None,
    version_name=os.environ.get("PULL_NAME", ""),
)
verified, message = app_release.verify_release_file()
print(json.dumps({"release": meta, "verify": verified, "msg": message}, ensure_ascii=False))
if not verified:
    raise SystemExit(1)
'
