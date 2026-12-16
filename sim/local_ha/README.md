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

| 形态 | 制造方式 | 一次检查多久才算失败 | 实测周期 | 实测窗口 |
|---|---|---|---|---|
| `stop` | `docker compose stop`，容器退出 | 等满 `timeout connect 2s`（SYN 没人应答） | 7.0s | **14.0s** |
| `drop` | `docker compose pause`，进程冻住 | 等满 `timeout check 5s`（TCP 通，HTTP 不回应） | 10.1s | **20.2s** |

**公式：摘除窗口 = (fall − 1) × (inter + 单次检查耗时)。**

14.0 = 2 × 7.0，20.2 = 2 × 10.1，两场都精确命中。两个推论：

- 不是 `fall × inter`。设计阶段那句"5s × 3 = 15s"多算了一次 fall、少算了一次检查耗时，两个错误方向相反，偶尔刚好抵消。
- 窗口里真正的大头是**一次检查要花多久才算失败**，而它是故障形态的属性，不是配置项。

### 上一版的一个错误：`stop` 不等于 RST

上一版文档写的是"`stop` 容器，端口关掉，检查立刻 Connection refused"。实测周期 7.0s 而不是 5s，才把这件事暴露出来：**容器一停，它的 veth 从桥上摘除，IP 直接不可达**，SYN 发出去没人应答，每次检查要等满 `timeout connect 2s`。所以这不是 RST，是 L3 层的黑洞。

真正的 RST 需要"容器活着、端口关闭"——得让 nginx 退出而容器不退（PID 1 有守护）。本轮没做，因为它要改 compose 的启动方式，风险大于收益。留作待办：第三个数据点应该在 5.0s 周期附近，能把这条曲线补齐成 5 / 7 / 10 三点。

`docker pause` 是 L7 黑洞的忠实复刻：进程冻住后内核仍替它完成三次握手（监听 socket 还在），于是检查连得上、发得出 `GET /`、然后永远等不到回应。这比 `iptables -j DROP` 省事，也不依赖容器里有 iptables。

### 换成预算

只换窗口、其余不变，S1（错误率 50%、月度预算 1296s）的可承受故障次数：

| 窗口 | 可承受次数/月 |
|---|---|
| 15s（设计值） | 172 |
| 14.0s（L3 实测） | 185 |
| 20.2s（L7 实测） | 128 |
| 30.3s（L7 最坏 = fall × 周期） | 86 |

## 客户端侧会看到什么

`stop` 形态下，连接等 2s 超时后失败，`retries 3 + redispatch` 会把它转到别的后端——用户只是慢了 2 秒，最终还是拿到 200。

`drop` 形态下，请求**已经发给**那个冻住的后端，haproxy 不会再重试（`redispatch` 只对连接失败生效），只能等 `timeout server 30s` 才回 504。这就把 S2「客户端重试 1 次把错误率降到 25%」打掉了：重试一个已经发出去的请求没有意义，用户是挂 30 秒，不是失败得快。

**但默认参数看不出这个差别。** 客户端超时 2s 正好和 `timeout connect 2s` 撞在一起，两场的失败率几乎一样（0.51% vs 0.55%），因为客户端先放弃了。要看到真实后果，把客户端超时放到 35s：

```bash
python3 sim/local_ha/measure.py --mode drop --client-timeout 35
```

这时落在坏后端上的请求会真的挂满 30 秒才拿到 504，失败率和 p50 延迟都会跳一个量级。这就是"错误率模型在黑洞下不成立"的直接证据。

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
