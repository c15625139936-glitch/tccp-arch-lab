#!/bin/sh
# 单连接、严格串行：每一笔都要等完整个提交握手才发下一笔。
# 16 连接的聚合吞吐会把"等从库确认"的时间用别人的计算填满，看不出同步复制的差价；
# 压到 1 个连接，每笔提交的协议成本（本地 fsync + 跨网往返 + 对端 fsync）才暴露出来。
set -e

PGB=$(command -v pgbench 2>/dev/null || echo /usr/local/pgsql/bin/pgbench)
echo "[load-serial] $PGB  1 连接 / 串行 / 6 秒"

exec "$PGB" \
    -n -M simple \
    -c 1 -j 1 \
    -T 6 \
    -f /sql/ledger.sql \
    -h pg-primary -p 5432 -U postgres -d recon
