#!/usr/bin/env bash
# 一键热部署（开发提速）
#
# 原理：VPS 上 /opt/sfa-web 是一个 git 仓库，容器把 sfa_web/ 以只读 bind mount
# 挂进 /app/sfa_web。所以「改代码 → 生效」只需：本地 push → VPS 上 git pull
# → docker restart。**不需要 docker build，也不需要从本地传 tar**。
#
# 为什么不用本地 tar 传：实测 5G 隧道传 1.7MB 要 70 秒；而 VPS 上
# git clone/fetch 只要 2~3 秒。
#
# 用法：
#   bash scripts_deploy.sh              # 热部署（约 5 秒）
#   bash scripts_deploy.sh --rebuild    # 改 Dockerfile/requirements 时才用
set -euo pipefail

VPS="root@129.225.138.42"
PORT="5522"
KEY="$HOME/.ssh/id_ed25519_work"
BRANCH="${BRANCH:-sfa-harmony}"

if [[ "${1:-}" == "--rebuild" ]]; then
  echo "== 完整重建（仅改 Dockerfile/requirements 时需要）=="
  ssh -i "$KEY" -p "$PORT" -o ConnectTimeout=25 "$VPS" \
    "cd /opt/sfa-web && git fetch -q --depth 1 origin $BRANCH && git checkout -q -f FETCH_HEAD \
     && docker build -q -f sfa_web/Dockerfile --build-arg ENABLE_AMD64_EMU=1 -t sfa-web:latest . \
     && docker compose -f sfa_web/docker-compose.yml -f sfa_web/docker-compose.override.yml up -d --force-recreate"
  exit 0
fi

echo "== 热部署：VPS git pull + docker restart =="
START=$(date +%s%N)
ssh -i "$KEY" -p "$PORT" -o ConnectTimeout=25 "$VPS" "bash /opt/sfa-web/deploy.sh $BRANCH"
END=$(date +%s%N)
echo "== 总耗时 $(( (END-START)/1000000 )) 毫秒 =="
