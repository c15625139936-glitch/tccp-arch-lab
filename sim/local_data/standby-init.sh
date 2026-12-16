#!/bin/bash
# 从库初始化：用 pg_basebackup 拉一份基线，然后手工写成 standby 形态。
#
# 故意不用 pg_basebackup -R：-R 写出的 primary_conninfo 里不带密码，
# 而我们要让这条链路在**没有任何额外配置**的情况下能自己起来，
# 所以 standby.signal 和 primary_conninfo 都由这里显式生成，内容可预期。
set -euo pipefail

PRIMARY_HOST="${PRIMARY_HOST:-pg-primary}"
REPL_USER="${REPL_USER:-repl}"
REPL_PASS="${REPL_PASS:-replpass}"
PGDATA="${PGDATA:-/var/lib/postgresql/data}"

# 官方镜像 debian/alpine 变体分别用 gosu / su-exec，这里都兜住
as_pg() {
    if command -v gosu >/dev/null 2>&1; then
        gosu postgres "$@"
    elif command -v su-exec >/dev/null 2>&1; then
        su-exec postgres "$@"
    else
        su -s /bin/sh postgres -c "$*"
    fi
}

if [ -s "$PGDATA/PG_VERSION" ]; then
    echo "[standby-init] 数据目录已存在，跳过基线拷贝"
    exit 0
fi

echo "[standby-init] 等主库 $PRIMARY_HOST 起来…"
ok=0
for _ in $(seq 1 120); do
    if pg_isready -h "$PRIMARY_HOST" -p 5432 -t 2 -q; then ok=1; break; fi
    sleep 1
done
if [ "$ok" != 1 ]; then
    echo "[standby-init] 主库 120s 内没起来，放弃" >&2
    exit 1
fi

echo "[standby-init] 清空数据目录并拉基线…"
rm -rf "${PGDATA:?}"/* 2>/dev/null || true
mkdir -p "$PGDATA"
chown postgres:postgres "$PGDATA"
chmod 700 "$PGDATA"

# 连接参数只走 --dbname 的连接串，避免和 -h/-U 混用时的优先级歧义
as_pg pg_basebackup \
    --pgdata="$PGDATA" \
    --format=plain --wal-method=stream --checkpoint=fast --progress \
    --dbname="host=$PRIMARY_HOST port=5432 user=$REPL_USER password=$REPL_PASS application_name=pg-standby"

touch "$PGDATA/standby.signal"
cat >> "$PGDATA/postgresql.auto.conf" <<EOF
primary_conninfo = 'host=$PRIMARY_HOST port=5432 user=$REPL_USER password=$REPL_PASS application_name=pg-standby'
recovery_target_timeline = 'latest'
EOF
chown -R postgres:postgres "$PGDATA"
chmod 700 "$PGDATA"
echo "[standby-init] 基线完成"
