#!/bin/sh
# 压测端。用 -T 300 意思就是"一直跑到被打断为止"，由 measure.py 决定何时杀主库。
set -e

PGB=$(command -v pgbench 2>/dev/null || echo /usr/local/pgsql/bin/pgbench)
echo "[load-pg] $PGB  16 连接 / 自动提交 / 每事务一条流水"

exec "$PGB" \
    -n -M simple \
    -c 16 -j 4 \
    -T 300 \
    -f /sql/ledger.sql \
    -h pg-primary -p 5432 -U postgres -d recon \
    -P 5
