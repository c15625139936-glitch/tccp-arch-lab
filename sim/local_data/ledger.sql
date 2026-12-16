-- pgbench 自定义脚本：每个事务 = 一条对账流水，自动提交。
-- 刻意保持"一事务一写"，因为这才对得上"同步复制要不要开"的真实代价：
-- 开同步后每一次 COMMIT 都要等从库落盘，事务越碎代价越明显。
\set sid random(1, 200)
\set oid random(1, 999999)
INSERT INTO ledger (shop_id, order_id, amount)
VALUES (:sid, 'SO' || lpad(:oid::text, 6, '0'), (:oid % 10000)::numeric / 100);
