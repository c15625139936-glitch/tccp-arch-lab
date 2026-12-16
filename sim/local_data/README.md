# 本地数据层一致性实验（PostgreSQL 流复制 + Redis 主从）

## 这个实验要回答什么

`sim/eda.py` 把 `CKafka → 消费 → 账本` 这条链路的两个坏情况量化了：重复投递（997 次重投）和跨分区乱序（最热分区 48.2%）。结论是重复靠 `event_id` 幂等吸收、乱序靠分区键消除，两条防线合起来能把终态错误压到 0。

但那个模型有个隐藏前提：**账本本身不会丢数据**。

这个前提在故障瞬间是假的。异步复制的数据层在断电那一刻，主库磁盘上已经提交、但还没 ship 给从库的那一段 WAL，随着进程消失就彻底没了。从库提升之后账本看起来完全正常——它不知道少了几行——于是：

> 幂等能救"同一单来了两次"，救不了"这一单根本没进来"。
> 前者你能在日志里看见重复，后者你在任何地方都看不见。

所以这条链路真正的交付语义不是 at-least-once，而是：

```
端到端语义 = CKafka(at-least-once) ∩ 数据层(异步复制的 at-most-once 窗口)
```

这个实验就是去量那个窗口有多大。

## 为什么必须 `docker kill` 而不是 `docker stop`

这是整个实验最容易做错的地方，做错了结论会反向。

`docker stop` 发 SIGTERM，PostgreSQL 走 fast shutdown：把所有已提交的 WAL 落盘、刷 checkpoint，然后**给从库发一个 shutdown checkpoint 记录**。从库收到它就知道主库是正常关的，安静停下等后续 WAL。此时提升，一行不丢。

你要是在这一步测出"异步复制零丢失"，那不是 Postgres 厉害，是你把断电测成了关机。

AZ 断电的物理形态是 SIGKILL：进程瞬间蒸发，没有任何机会通知从库。所以本实验全程用 `docker kill`（默认 SIGKILL）。`measure.py` 里对这一点做了显式注释，也写进了 `evidence/local_data.json` 的 `note` 字段。

同理，`docker pause` 测的是"主库卡住"（脑裂/网络分区），`docker kill` 测的是"主库没了"（断电/实例回收）。两者对一致性的影响完全不同，别混。

## 三场实验

### A. 异步流复制：量丢失

`wal_level=replica`、`synchronous_commit=on`（默认）、**不设** `synchronous_standby_names` → 提交只等本地 WAL 落盘，复制是纯异步的。16 个 pgbench 连接以自动提交方式持续写入 `ledger`（一条事务一条对账流水），12 秒后 `docker kill` 主库。

测三个数：

| 指标 | 含义 |
|---|---|
| 丢失行数 = 旧主库取证 `max(id)` − 新主库 `max(id)` | 有多少笔流水彻底消失 |
| 丢失时间窗 = 断电时刻 − 新主库 `max(ts)` | 这段时间内的写入全部消失 |
| 故障发现 / 提升 / 首次可写 | 手工切换的 RTO 下限（不含 DNS/VIP 切换） |

**"旧主库取证"是这版的关键**。第一版拿"轮询到的最后一个 `max(id)`"当基准，结果是错的：从库通常只落后几百微秒，落到行数上只有个位数，而 0.2s 的采样间隔本身就横跨几百行，两者一减必然出负数，然后被 `max(0, …)` 吃掉——**每次都会报"零丢失"**。

正确做法是把被 SIGKILL 的旧主库重新 `docker start` 起来：它只是进程死了，已提交的 WAL 在 COMMIT 时就 fsync 过，crash recovery 能把它们全部恢复。于是它自己的 `max(id)` 就是"断电那一刻到底提交到第几行"的精确值。

这顺带把一句更重要的话变成了可演示的事实：

> 断电时**主库自己一行都没丢**，丢的是复制链路上还没 ship 出去的那一段。
> 数据不是"坏了"，是"只存在于一个已经不在的地方"。

副作用要说清楚：取证期间旧主库复活、新主库已提升，集群短暂处于**双主**状态。这正是真实故障切换最危险的窗口（两个主都能接受写入就会分叉），本实验只在取证那几秒里让它存在，并且不对旧主库写任何东西，读完立刻 `stop`。

`pg_current_wal_lsn() - flush_lsn` 每 0.2s 采一次，就是复制落后的实时曲线。

### B. 同步提交：零丢失的代价

同样的施压和同样的 kill，但先设置：

```sql
ALTER SYSTEM SET synchronous_standby_names = '*';
SELECT pg_reload_conf();
```

（`synchronous_commit` 本身就是 `on`，不用动。）此时每次 COMMIT 都要等从库 `flush` 确认，丢失必然为 0。代价体现在 pgbench 的 tps 和平均延迟上——因为本实验是"一事务一写"，同步的每一笔都要付一次跨 AZ 往返。

**注意 `measure.py` 里的顺序**：先 `pg_basebackup` 建从库，**之后**才在主库上开同步。反过来的话，`synchronous_standby_names` 会被 basebackup 一起复制到从库的 `postgresql.auto.conf`，从库提升成主库后会去等一个已经不存在的同步备库，**写入直接挂死**。生产上这是切换脚本必须显式清理的一项，`patroni` / TDSQL 都专门处理它。

### C. Redis 主从：另一个方向的代价

Redis 关掉 RDB 和 AOF（纯内存，最坏情况），从库异步复制。杀主库 → 提升 → 数丢了几个 `INCR`。

然后做反向演示：`min-replicas-to-write=1` + `min-replicas-max-lag=2`。在没有可用从库的情况下，主库会**拒绝写入**（返回 `NOREPLICAS`）。这就是"宁可不可用，也不给不一致"的选择——同一枚硬币的另一面。

## 判据

| 场景 | 期望 | 不满足说明什么 |
|---|---|---|
| A 异步 | 丢失行数 > 0 | 为 0 大概率是采样瞬间复制刚好追上；重跑或加大并发 |
| B 同步 | 丢失行数 **必须** = 0 | 不为 0 说明实验装置有问题，此时 A 的数字也不能信 |
| C Redis | 丢失 ops ≥ 0，且 min-replicas 能拦住写入 | 拦不住说明 `CONFIG SET` 没生效 |

脚本退出码 0 = B 零丢失 且 C 拦住了写入。

## 复现

```bash
cd ~/tccp-arch-lab
git pull

# 三场全跑（约 2~3 分钟，首次要拉 postgres:16-alpine 和 redis:7-alpine）
python3 sim/local_data/measure.py

# 只跑 A/B，或跑完保留容器自己进去看
python3 sim/local_data/measure.py --only pg
python3 sim/local_data/measure.py --keep

# 清理（用了具名卷，必须 -v）
bash sim/local_data/down.sh
```

约束：**不要**在 `measure.py` 跑的时候另开一个终端执行 `docker compose down`，会把采样打断。中途 Ctrl-C 后手动 `down.sh`。

`measure.py` 会打 `[1/5] … [5/5]` 的进度，卡在哪一步就说明问题在哪一层——这是刻意设计的：第一版用 `depends_on: service_completed_successfully` 让 compose 自己等基线容器，结果 `up -d` 整体阻塞、零输出，卡了三分钟后只能看到一个 `TimeoutExpired`，既不知道卡在谁身上也不知道为什么。现在顺序由脚本显式控制，每一步都有进度。

## 卡住了怎么查

| 卡在 | 原因 | 怎么办 |
|---|---|---|
| `[1/5] 拉镜像` | Docker Hub 被限速 | 另开终端 `docker pull postgres:16-alpine` 看速率；国内配镜像加速器 |
| `[2/5] 主库` | 容器根本没起来 | 脚本会**立刻**判定容器已退出并打印它的日志，不再傻等 150 秒 |
| `[3/5] 建表` | SQL 报错 | 直接是 psql 的原文，一看就知道哪句不对 |
| `[4/5] 基线` | `pg_basebackup` 失败 | 会打印 `pg-standby-init` 最后 25 行日志，常见为 `no pg_hba.conf entry for replication` |
| `[5/5] 从库` | 从库起不来 | 会打印 `pg-standby` 日志 |

失败时脚本**不再自动清理**：容器和日志都留着，你在另一个终端 `docker compose -f sim/local_data/docker-compose.yml logs <服务名>` 可以继续挖。排查完 `bash sim/local_data/down.sh`（必须带 `-v`，从库用了具名卷）。

这一版把建账号/建表/放通 `replication` 从 `/docker-entrypoint-initdb.d` 挪到了主进程里用 `psql` 直连完成，原因是那条 initdb 路径会让容器直接退出、**SQL 报错一个字都看不到**，只剩一句 `container is not running`。

## 五个测量陷阱

1. **时钟**：容器与宿主共享内核时钟（macOS 上是 Docker Desktop VM 与宿主同步），所以 `kill_epoch`（宿主 Python）与 `max(ts)`（容器内 `clock_timestamp()`）可以直接相减，误差在毫秒级。这就是为什么 `ledger.ts` 用 `clock_timestamp()` 而不是 `now()`——后者返回的是**事务开始时间**，长事务下会把窗口算小。
2. **`count(*)` 与 `max(id)` 不等**：`bigserial` 的序列不参与事务回滚，失败事务会消耗 id 但不产生行。所以丢失行数一律用 `max(id)` 差来算，`count(*)` 只做交叉验证。本实验是纯追加表，两者应当基本一致；一旦出现明显差值，说明有事务被回滚了。
3. **吞吐从账本算，不从 pgbench 的总结里读**：pgbench 在连接被打断后不保证还会打印 `tps` 汇总（取决于它退出的路径）。账本上的行数增量是事实，用首尾样本的 `Δ行 / Δt` 即可。平均延迟优先取 pgbench 的输出，取不到时用 Little 定律兜底：闭环 16 连接下 `W = 并发数 / 吞吐`。
4. **必须在 promote 之前读从库的账**：提升完成后 `probe` 表立刻开始写入，如果先提升再查 `max(id)` / `max(ts)`，数字会被提升后的新写入污染，丢失量被算小。
5. **别拿轮询值当基准**：见上一节。任何"间隔采样 − 精确值"的减法，在采样间隔远大于真实差值时都会稳定地算出 0 或负数。这类口径错误不会报错，只会安静地给出一个漂亮但错误的结论——和 `sim/local_ha` 里把 haproxy 的倒计数状态读错是同一类病。

## 对应考点

| 实验现象 | 对应架构问题 |
|---|---|
| 异步复制丢失窗口 | 数据层 RPO 不是"配置项"，是延迟的函数 |
| 同步提交的 tps/延迟代价 | 一致性等级的代价必须折算成钱和容量，不能只写"开启强同步" |
| `wal_sender_timeout` 内写入阻塞 | 强同步把可用性风险从"少几行"换成"整站卡 N 秒" |
| 提升耗时不等于 RTO | RTO 还包含流量切换，见 `sim/local_ha` 的 13.6s 摘除窗口 |
| `min-replicas-to-write` 拒写 | 同一个 trade-off 的相反取法，Redis 侧的实现 |
| basebackup 复制走同步配置 | 切换脚本必须做的清理项，否则新主库挂死 |

## 预期量级（未实测，用于对照，不要写进任何结论里）

- A 异步：丢失 0~几十行，时间窗通常 < 10ms（从库只落后几百微秒，故障落在哪一刻决定丢多少；这是个分布，不是一个常数）
- B 同步：丢失 0，延迟通常是异步的 2~10 倍（跨网络才能确认一次落盘）
- C Redis：丢失 0~几十次 INCR，`slave_repl_offset` 落后主库几十到几百字节

实测数字由 `measure.py` 写到 `evidence/local_data.json`，跑完后回填进根目录 README 的实测表。
