#!/usr/bin/env bash
# 清掉本实验的全部容器、网络和从库数据卷。
# 主库是匿名的容器内数据，随容器一起消失；从库用了具名卷，必须 -v 才能删干净。
set -euo pipefail
cd "$(dirname "$0")"
docker compose -f docker-compose.yml down -v
