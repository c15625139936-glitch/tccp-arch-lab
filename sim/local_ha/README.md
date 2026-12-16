# 本地同构 HA 演练（HA-08）

云端内网 CLB 需要账户余额才能创建（即使它本身免费），所以摘除窗口这一项改在本地做同构验证：
haproxy 当 LB，4 个 nginx 当后端，分处两个 Docker 网络（模拟两个可用区）。

| 设计项 | 本演练 |
|---|---|
| 健康检查间隔 | `inter 5s` |
| 不健康阈值 | `fall 3` |
| 健康阈值 | `rise 2` |
| 摘除窗口 | 5 × 3 = 15s |
| 两个可用区 | `az-a` / `az-b` 两个 /24 网段 |
| 对账 | `sim/failover.py` 的 S1 场景（模型取 15s） |

用法：

```bash
python3 sim/local_ha/measure.py
docker compose -f sim/local_ha/docker-compose.yml down -v
```

`measure.py` 会自己 `up -d`，然后停掉 `app-a1`、轮询 stats CSV 直到状态变 DOWN，
记录摘除耗时与窗口内的请求失败数，最后把 `app-a1` 启回来测恢复时间。

**这是同构替代，不是腾讯云 CLB 实测**，证据里必须这样标注。
