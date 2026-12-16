# 本地同构 HA 演练（HA-08）

云端内网 CLB 需要账户余额才能创建（即使它本身免费），所以摘除窗口这一项改在本地做同构验证：
haproxy 当 LB，4 个 nginx 当后端，分处两个 Docker 网络（模拟两个可用区）。

| 设计项 | 本演练 |
|---|---|
| 健康检查间隔 | `inter 5s` |
| 检查超时 | `timeout check 5s` |
| 不健康阈值 | `fall 3` |
| 健康阈值 | `rise 2` |
| 两个可用区 | `az-a` / `az-b` 两个 /24 网段 |
| 对账 | `sim/failover.py` 的 S1 场景（模型取 15s） |

用法：

```bash
python3 sim/local_ha/measure.py                 # 两种故障形态都跑，对着看
python3 sim/local_ha/measure.py --mode drop     # 只跑黑洞
python3 sim/local_ha/measure.py --keep          # 跑完不清理
docker compose -f sim/local_ha/docker-compose.yml down -v
```

## 为什么要跑两种故障形态

摘除窗口不是一个数，它跟**后端怎么坏**绑定。同样是 `inter 5s fall 3`：

| 形态 | 制造方式 | 每次检查 | 摘除窗口 |
|---|---|---|---|
| `rst` | `stop` 容器，端口关掉 | 立刻 RST，毫秒级判失败 | ≈ (fall−1) × inter ≈ 10~15s |
| `drop` | `pause` 容器，进程冻住 | TCP 握手由内核完成、GET 永不回应，等满 `timeout check` | ≈ fall × (inter + timeout) ≈ 30s |

`fall 3` 一个字没改，窗口翻倍。而**真实 AZ 故障绝大多数是 drop 形态**：断电、网络黑洞、内核 hang，都不会给你一个 RST。

`docker pause` 恰好就是这个形态的忠实复刻：进程被冻住后，内核仍然替它完成三次握手（监听 socket 还在），于是健康检查连得上、发得出请求、然后一直等不到回应，最后撞 `timeout check`。这比 `iptables -j DROP` 更省事，且不依赖容器里有 iptables。

## 客户端侧会看到什么

RST 形态下，请求连不上、立刻失败，`retries 3 + redispatch` 会把它转到别的后端——用户可能只是慢了一点。

drop 形态下，请求已经发给了那个冻住的后端，**haproxy 不会再重试**（`redispatch` 只对连接失败生效），只能等 `timeout server 30s`。所以错误率模型从"一半请求失败"变成"一半请求挂 30 秒"，这对 99.95% 的预算算法是致命的——S2「客户端重试 1 次把错误率降到 25%」，在黑洞场景下根本不成立，重试一个已经发出去的请求没有意义。

脚本会数出"撞满客户端 2s 超时墙"的请求数，就是这个现象的直接证据。

## 两个坑

**1. status 字段带 fall / rise 进度，是倒计数。**

```
UP -> UP 2/3 -> UP 1/3 -> DOWN        （fall 3，标签翻面前一直显示 UP）
DOWN -> DOWN 1/2 -> UP                （rise 2）
```

所以"开始异常"（第一个不等于 `UP` 的样本）和"完全摘除"（状态变成 `DOWN`）是两个时刻，判据必须取后者。只看 `status != "UP"` 会把第一次失败当成摘除（实测差异：4.4s vs 14.6s）。这一点在云端 CLB 上也成立，只是 CLB 不把进度暴露给你，所以更该在本地把这层算清楚。

**2. 恢复也要等满 rise。**

`unpause` 之后标签还是 `DOWN`，要连续 2 次成功才翻成 `UP`。所以"首次转好"和"完全恢复"也差着一个 `inter`。

## 这是同构替代，不是腾讯云 CLB 实测

证据里必须这样标注。CLB 能给的额外信息只有**厂商语义**：`unhealthy_threshold=3` 到底从哪一次开始计数、摘除后已建连接还转发多久（对应 `topology.yaml` 里的 `draining_s: 30`）。这些在文档里都是模糊的。

反过来，CLB 在时间精度上是**退步**的：只能靠 `DescribeHealthStatus` 轮询，大约 1 秒级；haproxy 的 stats CSV 100ms 就能读一次。所以上云换的是"真"，不是"准"。
