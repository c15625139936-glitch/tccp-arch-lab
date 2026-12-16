# 本地数据层一致性实验（PostgreSQL 流复制 + Redis 主从）

## 这个实验要回答什么

`sim/eda.py` 把 `CKafka → 消费 → 账本` 这条链路的两个坏情况量化了：重复投递（997 次重投）和跨分区乱序（最热分区 48.2%）。结论是重复靠 `event_id` 幂等吸收、乱序靠分区键消除，两条防线合起来能把终态错误压到 0。

但那个模型有个隐藏前提：**账本本身不会丢数据**。

这个前提在故障瞬间是假的。异步复制的数据层在断电那一刻，主库磁盘上已经提交、但还没 ship 给从库的那一段 WAL，随着进程消失就彻底没了。从库提升之后账本看起来完全正常——它不知道少了几行——于是：

> 幂等能救「同一单来了两次」，救不了「这一单根本没进来」。
> 前者你能在日志里看见重复，后者你在任何地方都看不见。

所以这条链路真正的交付语义不是 at-least-once，而是：

```
端到端语义 = CKafka(at-least-once) ∩ 数据层(异步复制的丢失窗口)
```

这个实验就是去量那个窗口有多大，以及把它压到 0 要付什么。

## 为什么必须 `docker kill` 而不是 `docker stop`

这是整个实验最容易做错的地方，做错了结论会反向。

`docker stop` 发 SIGTERM，PostgreSQL 走 fast shutdown：把所有已提交的 WAL 落盘、刷 checkpoint，然后**给从库发一个 shutdown checkpoint 记录**。从库收到它就知道主库是正常关的，安静停下等后续 WAL。此时提升，一行不丢。

你要是在这一步测出「异步复制零丢失」，那不是 Postgres 厉害，是你把断电测成了关机。

AZ 断电的物理形态是 SIGKILL：进程瞬间蒸发，没有任何机会通知从库。所以本实验全程用 `docker kill`（默认 SIGKILL）。

同理，`docker pause` 测的是「主库卡住」（脑裂/网络分区），`docker kill` 测的是「主库没了」（断电/实例回收）。两者对一致性的影响完全不同，别混。

## 三场实验

### A. 异步流复制：量丢失

`wal_level=replica`、`synchronous_commit=on`（默认）、**不设** `synchronous_standby_names` → 提交只等本地 WAL 落盘，复制是纯异步的。16 个 pgbench 连接以自动提交方式持续写入 `ledger`（一条事务一条对账流水），12 秒后 `docker kill` 主库。

测四个数：

| 指标 | 含义 |
|---|---|
| 丢失行数 = 旧主库取证 `max(id)` − 从库已接收 `max(id)` | 有多少笔流水彻底消失 |
| 丢失写的时间跨度 | 被丢掉的那几行自己的时间戳跨度，即真正的「丢失窗口」 |
| 等价丢失时间 = 丢失行数 ÷ 写入速率 | 换算成「若干毫秒的写入全没了」 |
| 故障发现 / 提升 / 首次可写 | 手工切换的 RTO 下限（不含 DNS/VIP 切换） |

### B. 同步提交：零丢失的代价

同样的施压和同样的 kill，但先设置：

```sql
ALTER SYSTEM SET synchronous_standby_names = '*';
SELECT pg_reload_conf();
```

（`synchronous_commit` 本身就是 `on`，不用动。）此时每次 COMMIT 都要等从库 flush 确认，丢失必然为 0。

**注意 `measure.py` 里的顺序**：先 `pg_basebackup` 建从库，**之后**才在主库上开同步。反过来的话，`synchronous_standby_names` 会被 basebackup 一起复制到从库的 `postgresql.auto.conf`，从库提升成主库后会去等一个已经不存在的同步备库，**写入直接挂死**。生产上这是切换脚本必须显式清理的一项，`patroni` / TDSQL 都专门处理它。

### 单连接基线：把同步的代价从聚合吞吐里拽出来

16 连接的聚合吞吐会把同步的钱藏起来：16 条流水线并行，等从库确认的那点时间被别人的计算填满了。所以每场实验先跑一次 `-c 1` 的严格串行提交，测出**每笔提交的协议成本** = 本地 fsync + 跨网往返 + 对端 fsync。

这个数才是能外推的：本机 docker 网络的 AZ 间 RTT 是微秒级，所以同步只贵一点；真实跨 AZ 是 1~2ms，同步的延迟下限就由 RTT 决定，**与磁盘无关，也不能靠加机器摊薄**。

### C. Redis 主从：另一个方向的代价

Redis 关掉 RDB 和 AOF（纯内存，最坏情况），从库异步复制。杀主库 → 提升 → 数丢了几个 `INCR`。

**这一项只能给上界，必须说清楚**：从库真实落后量是个位数 ops，而一次采样就要 0.2s（约 200 次 INCR），落后量落在分辨率以下。所以输出的是「丢失 ≤ N 次，从库实时落后约 M 次，分辨率约 200 次」，不是「丢失 0」。

然后做反向演示：`min-replicas-to-write=1` + `min-replicas-max-lag=2`。在没有可用从库的情况下，主库会**拒绝写入**（返回 `NOREPLICAS`）。这是「宁可不可用，也不给不一致」——同一枚硬币的另一面，而且这一次它是**确定可测**的。

## 五个测量陷阱

这里记的是方法，不是结论。其中两个坑是我自己先掉进去、被脚本自己的判据抓出来的。

1. **别用 `docker stop`**：见上节。会把断电测成关机。
2. **必须等回放追平再读从库的账**。从库有两道进度：收到并落盘（receive/flush）和回放成可见数据（replay），后者必然落后于前者。在 promote 之前直接读 `max(id)`，读到的是「回放到哪儿」而不是「手上有多少」，差值会被误记成丢失——**在同步复制下会得出「丢了 1 行」这种物理上不可能的结论**。正确做法是 `wait_replay_caught_up()` 等到 `pg_last_wal_replay_lsn() >= pg_last_wal_receive_lsn()` 再读。
3. **别拿轮询值当基准**。任何「间隔采样 − 精确值」的减法，在采样间隔远大于真实差值时都会稳定地算出 0 或负数。丢失行数一律用「旧主库 crash recovery 后的 `max(id)`」做基准，那是精确值。
4. **吞吐从账本算，不从 pgbench 的总结里读**。pgbench 在连接被打断后不保证还打印 `tps` 汇总（取决于它退出的路径）。账本的行数增量是事实，用首尾样本的 `Δ行 / Δt`。平均延迟优先取 pgbench，取不到时用 Little 定律兜底：闭环 16 连接下 `W = 并发数 / 吞吐`。
5. **`count(*)` 与 `max(id)` 不等**：`bigserial` 的序列不参与事务回滚，失败事务会消耗 id 但不产生行。丢失行数用 `max(id)` 差算，`count(*)` 只做交叉验证。

## 这个装置是怎么被自己的判据抓出来的

值得留一笔，因为它比结论更像真实工程：

| 轮次 | 现象 | 根因 | 处理 |
|---|---|---|---|
| 1 | `docker compose up -d` 卡满 300s 超时、零输出 | `depends_on: service_completed_successfully` 让整个 `up` 阻塞在基线容器上 | 顺序改由脚本显式控制，每步打进度 |
| 2 | 主库容器直接退出，只剩一句 `container is not running` | `finally` 里立刻 `down -v`，把容器和日志一起删了 | 失败时保留容器并 dump 日志；建表从 `/docker-entrypoint-initdb.d` 挪到主进程用 psql 直连 |
| 3 | 同步复制「丢失 1 行」，判据 FAIL | 在 promote **之前**读从库，读到的是回放进度而不是已接收量 | 加 `wait_replay_caught_up()`，读到真正活下来的行数 |

第 3 轮是判据抓的：`lost_rows != 0` 就 FAIL——同步复制按定义不可能丢，非零只可能是口径错。**判据严格到能反驳自己，才有价值。**

## 复现

```bash
cd ~/tccp-arch-lab
git pull

python3 sim/local_data/measure.py             # 三场全跑（约 3 分钟）
python3 sim/local_data/measure.py --only pg   # 只跑 A/B + 单连接基线
python3 sim/local_data/measure.py --keep      # 跑完保留容器
bash sim/local_data/down.sh                   # 清理（必须 -v，从库用了具名卷）
```

`measure.py` 会打 `[1/5] … [5/5]` 的引导进度，然后是单连接基线 → 16 连接压测 → 断电 → 取证。

失败时脚本**不自动清理**，容器和日志都留着，`docker compose -f sim/local_data/docker-compose.yml logs <服务名>` 可以继续挖。

## 卡住了怎么查

| 卡在 | 原因 | 怎么办 |
|---|---|---|
| `[1/5] 拉镜像` | Docker Hub 被限速 | 另开终端 `docker pull postgres:16-alpine` 看速率；国内配镜像加速器 |
| `[2/5] 主库` | 容器根本没起来 | 脚本会立刻判定容器已退出并打印日志，不再傻等 150 秒 |
| `[3/5] 建表` | SQL 报错 | 直接是 psql 的原文 |
| `[4/5] 基线` | `pg_basebackup` 失败 | 打印 `pg-standby-init` 最后 25 行，常见为 `no pg_hba.conf entry for replication` |
| `[5/5] 从库` | 从库起不来 | 打印 `pg-standby` 日志 |

## 对应考点

| 实验现象 | 对应架构问题 |
|---|---|
| 异步复制丢失窗口 | 数据层 RPO 不是「配置项」，是「写入速率 × 复制落后时间」的函数；落后时间是**分布的尾巴**在决定风险，不是中位数 |
| 同步提交的单连接延迟 | 一致性等级的代价 = 一次跨 AZ 往返，不可优化、不可摊薄，只能靠组提交/批量摊 |
| 提升耗时不等于 RTO | RTO 还包含流量切换，见 `sim/local_ha` 的 13.6s 摘除窗口 |
| `min-replicas-to-write` 拒写 | 同一个 trade-off 的相反取法：用可用性换确定性 |
| basebackup 复制走同步配置 | 切换脚本必须显式清理，否则新主库挂死 |
| 双主取证窗口 | 故障切换最危险的几秒，两个主都能接写入就会分叉 |

## 预期量级（跑出来才知道，这里只给个数感）

- A 异步：丢失 0 ~ 几十行，丢失写的时间跨度在毫秒级以内；`未落盘字节` 会在 0 ~ 10KB 之间波动（实测见过 40 倍波动）
- B 同步：丢失必须为 0
- 单连接提交延迟：异步约 0.1~0.3ms，同步约 0.2~0.6ms（都是本机 docker 网络的数）
- C Redis：丢失 ≤ 几十次 INCR，且 `min-replicas` 一定拦得住写入

实测数字由 `measure.py` 写到 `evidence/local_data.json`，跑完后回填进根目录 README 的实测表。
