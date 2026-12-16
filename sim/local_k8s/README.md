# 本地 K8s 演练（模块 2：TKE 双节点池 + HPA + 跨 AZ）

云端 TKE 托管集群 ¥0.13/小时起且不删持续计费，本演练用 kind 本地复刻同样的结构：

| 设计项（topology.yaml） | 本演练 |
|---|---|
| 双节点池 3 + 3，跨两个可用区 | 1 control-plane + 2 worker，打 `zone=az-a` / `zone=az-b` 标签 |
| HPA 按 CPU 50% 扩缩 | `autoscaling/v2`，min 2 / max 6 / 目标 50% |
| 跨 AZ 均匀分布 | `topologySpreadConstraints` + `maxSkew: 1` |
| 滚动发布不中断 | `PodDisruptionBudget minAvailable: 1` |
| 掉一个 AZ 后容量 | `az-failover.sh` 把 az-b cordon + drain，看全部 pod 挤到 az-a |

## 用法

```bash
brew install kind kubectl
cd sim/local_k8s
bash up.sh            # 建集群 + metrics-server + 应用 + HPA
bash load.sh          # 加压，看 2 -> 6 的扩容曲线和分布
bash az-failover.sh   # 模拟 az-b 故障，看 pod 迁移
bash az-failover.sh --restore
bash down.sh          # 删集群
```

## 已知坑

- 首次 `kind create cluster` 要拉约 1GB 节点镜像，慢是正常的，`--wait 180s` 超时就重跑 `up.sh`（已建好的集群会跳过）。
- kind 的 kubelet 用自签证书，metrics-server 必须加 `--kubelet-insecure-tls`，`up.sh` 已经打了这个补丁；漏掉的话 HPA 会一直显示 `<unknown>`。
- 镜像 `registry.k8s.io/hpa-example` 是经典的 CPU 压测镜像，1 个请求就能把单核打满，所以扩容很快、很适合演示。
