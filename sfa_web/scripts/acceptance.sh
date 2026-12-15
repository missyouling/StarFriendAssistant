#!/usr/bin/env bash
# sfa-web M1 端到端验收：注册 → 绑定 → 隧道参数 → frps 回调。
#
# 前置：服务已启动，且 SFA_MAIL_MODE=console（验证码写在 <数据目录>/mail.log）。
# 用法：
#   BASE=http://127.0.0.1:8100 PY=../_venv/Scripts/python.exe bash sfa_web/scripts/acceptance.sh
set -euo pipefail

BASE=${BASE:-http://127.0.0.1:8100}
PY=${PY:-python}
EMAIL=${EMAIL:-accept-$(date +%s)@example.com}
DATA_DIR=${SFA_DATA_DIR:-sfa_web/var}
JAR=$(mktemp)
PASS=0
FAIL=0

step() { printf '\n\033[1m== %s\033[0m\n' "$1"; }
check() {
  if [ "$2" = "$3" ]; then
    PASS=$((PASS + 1)); printf '  ok   %s (%s)\n' "$1" "$3"
  else
    FAIL=$((FAIL + 1)); printf '  FAIL %s (期望 %s，实际 %s)\n' "$1" "$3" "$2"
  fi
}
jget() { "$PY" -c 'import sys,json;d=json.load(sys.stdin);print(d.get(sys.argv[1],""))' "$1"; }

step "1. 健康检查"
HEALTH=$(curl -sS -m 10 "$BASE/healthz")
check "healthz ok" "$(echo "$HEALTH" | jget ok)" "True"
check "tunnel 模式" "$(echo "$HEALTH" | jget tunnel_mode)" "plugin"

step "2. 管理员生成邀请码"
INVITE=$("$PY" -m sfa_web.admin invite --note acceptance | head -1)
printf '  invite = %s\n' "$INVITE"

step "3. 请求邮箱验证码"
curl -sS -m 10 -X POST "$BASE/api/v1/email-code" \
  -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"purpose\":\"register\"}" >/dev/null
sleep 1
CODE=$(grep -Eo '\b[0-9]{6}\b' "$DATA_DIR/mail.log" | tail -1)
check "验证码已投递" "$([ -n "$CODE" ] && echo yes || echo no)" "yes"

step "4. 注册（带邀请码 + 免责声明）"
STATUS=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' -c "$JAR" -b "$JAR" \
  -X POST "$BASE/register" \
  --data-urlencode "email=$EMAIL" \
  --data-urlencode "code=$CODE" \
  --data-urlencode "invite=$INVITE" \
  --data-urlencode "agree=on")
check "注册返回 303" "$STATUS" "303"

step "5. 连接页（二维码由服务端渲染，页面不含任何密码材料）"
PAGE=$(curl -sS -m 10 -b "$JAR" "$BASE/app/connect")
check "页面含二维码 SVG" "$(echo "$PAGE" | grep -c '<svg' || true)" "1"
check "页面不含 auth.token" "$(echo "$PAGE" | grep -c 'auth.token' || true)" "0"
check "页面不含远端端口" "$(echo "$PAGE" | grep -c 'remote_port' || true)" "0"

step "6. 链接状态（浏览器会话）"
check "status ok" "$(curl -sS -m 10 -b "$JAR" "$BASE/api/v1/link/status" | jget ok)" "True"

step "7. 签发绑定票据并兑换设备凭据"
PAYLOAD=$("$PY" -m sfa_web.admin ticket --email "$EMAIL")
printf '  payload = %s\n' "$PAYLOAD"
CLAIM=$(curl -sS -m 10 -X POST "$BASE/api/v1/bind/claim" \
  -H 'Content-Type: application/json' \
  -d "{\"ticket\":\"$PAYLOAD\"}")
check "兑换成功" "$(echo "$CLAIM" | jget ok)" "True"
DEVICE_TOKEN=$(echo "$CLAIM" | jget device_token)
FRP_USER=$("$PY" -c 'import sys,json;d=json.load(sys.stdin);print(d["tunnel"]["user"])' <<<"$CLAIM")
FRP_SECRET=$("$PY" -c 'import sys,json;d=json.load(sys.stdin);print(d["tunnel"]["secret"])' <<<"$CLAIM")
FRP_PORT=$("$PY" -c 'import sys,json;d=json.load(sys.stdin);print(d["tunnel"]["remote_port"])' <<<"$CLAIM")

step "8. 票据只能用一次"
AGAIN=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' -X POST "$BASE/api/v1/bind/claim" \
  -H 'Content-Type: application/json' -d "{\"ticket\":\"$PAYLOAD\"}")
check "重复兑换被拒" "$AGAIN" "400"

step "9. frps 回调：Login"
LOGIN_OK=$(curl -sS -m 10 -X POST "$BASE/plugin/frps/auth" -H 'Content-Type: application/json' \
  -d "{\"op\":\"Login\",\"content\":{\"user\":\"$FRP_USER\",\"metas\":{\"secret\":\"$FRP_SECRET\"}}}")
check "正确凭据放行" "$(echo "$LOGIN_OK" | jget reject)" "False"
LOGIN_BAD=$(curl -sS -m 10 -X POST "$BASE/plugin/frps/auth" -H 'Content-Type: application/json' \
  -d "{\"op\":\"Login\",\"content\":{\"user\":\"$FRP_USER\",\"metas\":{\"secret\":\"wrong\"}}}")
check "错误凭据拒绝" "$(echo "$LOGIN_BAD" | jget reject)" "True"

step "10. frps 回调：NewProxy 端口归属"
PROXY_OK=$(curl -sS -m 10 -X POST "$BASE/plugin/frps/auth" -H 'Content-Type: application/json' \
  -d "{\"op\":\"NewProxy\",\"content\":{\"user\":\"$FRP_USER\",\"remote_port\":$FRP_PORT}}")
check "自己的端口放行" "$(echo "$PROXY_OK" | jget reject)" "False"
PROXY_BAD=$(curl -sS -m 10 -X POST "$BASE/plugin/frps/auth" -H 'Content-Type: application/json' \
  -d "{\"op\":\"NewProxy\",\"content\":{\"user\":\"$FRP_USER\",\"remote_port\":$((FRP_PORT + 1))}}")
check "他人端口拒绝" "$(echo "$PROXY_BAD" | jget reject)" "True"

step "11. 设备令牌可用"
check "Bearer 轮询通过" "$(curl -sS -m 10 -H "Authorization: Bearer $DEVICE_TOKEN" \
  "$BASE/api/v1/link/status" | jget ok)" "True"
check "无令牌被拒" "$(curl -sS -m 10 -o /dev/null -w '%{http_code}' "$BASE/api/v1/link/status")" "401"

step "12. 桌面端能力已停用"
check "meta 仅邮件通知" "$(curl -sS -m 10 "$BASE/api/v1/meta" | jget notify_channels)" "['email']"

printf '\n通过 %d 项，失败 %d 项（会话文件保留在 %s）\n' "$PASS" "$FAIL" "$JAR"
[ "$FAIL" -eq 0 ]