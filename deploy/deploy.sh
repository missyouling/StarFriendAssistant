#!/usr/bin/env bash
# 一键热部署：VPS 上 git pull + docker restart（约 5 秒，不重建镜像）
# Gate 7C：末尾追加 docker image prune 清理 72 小时前的旧镜像，防止磁盘被构建产物撑爆。
set -euo pipefail
cd /opt/sfa-web
BRANCH="${1:-sfa-harmony}"

echo "== 1/4 拉取 $BRANCH =="
git fetch -q --depth 1 origin "$BRANCH"
git checkout -q -f FETCH_HEAD
git log --oneline -1

echo "== 2/4 重启容器 =="
docker restart sfa-web >/dev/null
sleep 3

echo "== 3/4 健康检查 =="
docker exec sfa-web python3 /tmp/healthcheck.py 2>/dev/null || python3 /opt/sfa-web/healthcheck.py

echo "== 4/4 清理 72 小时前的旧镜像 =="
docker image prune -f --filter "until=72h" >/dev/null || true
echo "done"
