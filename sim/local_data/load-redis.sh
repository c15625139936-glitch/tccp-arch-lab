#!/bin/sh
# Redis 侧压测：单连接串行 INCR，限速到 ~1000 ops/s。
# 之所以限速：不限速一条连接能打到几万 ops/s，日志看不出"丢了几个"这种量级差异。
set -e

echo "[load-redis] INCR ctr @ ~1000 ops/s"
exec redis-cli -h redis-primary -p 6379 -r 100000000 -i 0.001 INCR ctr
