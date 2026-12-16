#!/bin/bash
# 主库首次初始化（只在数据目录为空时由官方 entrypoint 执行一次）。
# 干三件事：建复制账号、建账本表、放通 replication 连接的 pg_hba 条目。
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE ROLE repl WITH REPLICATION LOGIN PASSWORD 'replpass';

-- 对账账本：读侧按 shop 聚合，写侧只追加。
-- ts 用 clock_timestamp() 而不是 now()，因为它取的是**语句执行瞬间**的真实时刻，
-- 而 now() 返回的是事务开始时间。测"最后一次提交离断电多久"必须用前者。
CREATE TABLE ledger (
    id       bigserial PRIMARY KEY,
    shop_id  integer       NOT NULL,
    order_id text          NOT NULL,
    amount   numeric(12,2) NOT NULL,
    ts       timestamptz   NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ledger_shop_idx ON ledger (shop_id);

-- 可用性探针表：提升后拿它验证"能写进去了"
CREATE TABLE probe (
    id bigserial PRIMARY KEY,
    ts timestamptz NOT NULL DEFAULT clock_timestamp()
);
SQL

# 官方镜像只会追加 `host all all all <method>`，它不覆盖 replication 这个伪库名，
# 不加这行 pg_basebackup 会直接被拒。
echo "host replication repl all scram-sha-256" >> "$PGDATA/pg_hba.conf"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -c "SELECT pg_reload_conf();" >/dev/null
