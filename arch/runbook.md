# 开通手册 · merchant-truthkit · 1.0

> 地域 `ap-guangzhou`｜可用区 `ap-guangzhou-3, ap-guangzhou-4`｜目标可用性 99.95%｜P99 ≤ 800ms｜RPO 5min / RTO 30min
>
> 本文件由 `arch/plan.py` 从 `arch/topology.yaml` 生成，参数与实际设计同源。
> 命令骨架以 tccli v3 为准，执行前用 `tccli <服务> <Action> --help` 核对一次必填项。

## 阶段 0 · 账号与工具（10 分钟）

```bash
# 1) 装 CLI（macOS arm64）
pip3 install --user tccli
tccli --version

# 2) 建一个只用于本项目的 CAM 子用户，拿 SecretId/SecretKey（不要用主账号密钥）
#    控制台 → 访问管理 → 用户 → 新建用户 → 编程访问 → 只挂 AdministratorAccess 之外的策略
tccli configure
# AccessId / AccessKey / region=ap-guangzhou / output=json

# 3) 确认身份和地域
tccli sts GetCallerIdentity --region ap-guangzhou
```

**考点**：模块 6 身份与访问管理（CAM）。子用户 + 最小权限，是等保与审计的起点。

## 阶段 1 · 网络底座：VPC + 子网 + NAT（模块 3）

```bash
tccli vpc CreateVpc --cli-unfold-argument --VpcName vpc-truthkit --CidrBlock 10.20.0.0/16 --region ap-guangzhou
# 记下返回的 VpcId，下面用 $VPC
VPC=<上一步的 VpcId>

tccli vpc CreateSubnet --cli-unfold-argument --VpcId $VPC \
  --SubnetName pub-a --CidrBlock 10.20.1.0/24 --Zone ap-guangzhou-3 --region ap-guangzhou
tccli vpc CreateSubnet --cli-unfold-argument --VpcId $VPC \
  --SubnetName pub-b --CidrBlock 10.20.2.0/24 --Zone ap-guangzhou-4 --region ap-guangzhou
tccli vpc CreateSubnet --cli-unfold-argument --VpcId $VPC \
  --SubnetName app-a --CidrBlock 10.20.11.0/24 --Zone ap-guangzhou-3 --region ap-guangzhou
tccli vpc CreateSubnet --cli-unfold-argument --VpcId $VPC \
  --SubnetName app-b --CidrBlock 10.20.12.0/24 --Zone ap-guangzhou-4 --region ap-guangzhou
tccli vpc CreateSubnet --cli-unfold-argument --VpcId $VPC \
  --SubnetName data-a --CidrBlock 10.20.21.0/24 --Zone ap-guangzhou-3 --region ap-guangzhou
tccli vpc CreateSubnet --cli-unfold-argument --VpcId $VPC \
  --SubnetName data-b --CidrBlock 10.20.22.0/24 --Zone ap-guangzhou-4 --region ap-guangzhou
```

子网规划（6 个，每个可用区三层）：

| 子网 | 可用区 | CIDR | 层 |
|---|---|---|---|
| `pub-a` | ap-guangzhou-3 | 10.20.1.0/24 | public |
| `pub-b` | ap-guangzhou-4 | 10.20.2.0/24 | public |
| `app-a` | ap-guangzhou-3 | 10.20.11.0/24 | private |
| `app-b` | ap-guangzhou-4 | 10.20.12.0/24 | private |
| `data-a` | ap-guangzhou-3 | 10.20.21.0/24 | private |
| `data-b` | ap-guangzhou-4 | 10.20.22.0/24 | private |

```bash
tccli vpc CreateNatGateway --cli-unfold-argument --NatGatewayName nat-a \
  --VpcId $VPC --SubnetId <pub-a 的 SubnetId> --NatType 0 --region ap-guangzhou
tccli vpc CreateNatGateway --cli-unfold-argument --NatGatewayName nat-b \
  --VpcId $VPC --SubnetId <pub-b 的 SubnetId> --NatType 0 --region ap-guangzhou
```

**校验**：`tccli vpc DescribeSubnets --region ap-guangzhou` 里 6 个子网 CIDR 不重叠。
本项目的 `arch/check_arch.py` 已把这条写成 SE-05，设计阶段就能红。

**考点**：子网必须归属单一可用区；三层子网（公网/应用/数据）是安全组能否最小化的前提。

## 阶段 2 · 计算：TKE 集群 + 双可用区节点池（模块 2 / 13）

```bash
tccli tke CreateCluster --cli-unfold-argument --ClusterName tke-truthkit \
  --ClusterDesc 'truthkit' --ClusterVersion 1.30.0 --VpcId $VPC \
  --ClusterCIDRSettings '{"ClusterCIDR":"172.16.0.0/16","IgnoreClusterCIDRConflict":false}' \
  --NetworkType VPC_CIDR --region ap-guangzhou
```

```bash
# 节点池 np-a：3 × SA3.MEDIUM4（ap-guangzhou-3，单节点 90 qps）
tccli tke CreateNodePool --cli-unfold-argument --ClusterId <集群ID> \
  --Name np-a --Type Native --NodeCount 3 \
  --InstanceTypes SA3.MEDIUM4 --Zone ap-guangzhou-3 --region ap-guangzhou
```
```bash
# 节点池 np-b：3 × SA3.MEDIUM4（ap-guangzhou-4，单节点 90 qps）
tccli tke CreateNodePool --cli-unfold-argument --ClusterId <集群ID> \
  --Name np-b --Type Native --NodeCount 3 \
  --InstanceTypes SA3.MEDIUM4 --Zone ap-guangzhou-4 --region ap-guangzhou
```

**容量账**：总 540 qps，掉一个 AZ 后剩 270 qps，峰值 240 qps，余量 +12.5%。
这个余量决定了你**能开几次重试**（见 `sim/failover.py` 的 S4：重试 2 次会把健康 AZ 打到 133%）。

**考点**：VPC-CNI 模式下 Pod 拿 VPC 可路由 IP，安全组才能直接管 Pod；Overlay 模式下 Pod IP 不在 VPC 内，安全组管不到——这就是 CN-01 断言。

## 阶段 3 · 入口：安全组 + CLB（模块 3 / 6）

> **实测备注（2026-12 验证，三条证据互证）**
>
> 1. **安全组在腾讯云是地域级资源，不属于任何 VPC。**
>    官方「资源位置属性」表：sg-xxx 单地域多可用区可用，只能与同一地域的实例关联。
>    证据：控制台两个入口（CVM / VPC）都没有「所属网络」字段；
>    `CreateSecurityGroup` 无 VpcId 入参；`SecurityGroup` 响应对象无 VpcId 字段。
>    （对照：AWS 的安全组属于 VPC。这是两朵云的结构性差异，也是最容易踩的思维惯性。）
> 2. 安全组的 CRUD 命令在 `vpc` 命名空间，但 CAM 权限校验走 `cvm:` 前缀，
>    报错写 `(cvm:DescribeSecurityGroups)` 而命令必须是 `tccli vpc DescribeSecurityGroups`。
> 3. 结论：建组可以用 CLI，不需要控制台。模板选「自定义」= 入站出站全拒绝，正好是安全起点。

**3.1 建三个空安全组**（默认全拒绝）

```bash
for n in clb app db; do
  tccli vpc CreateSecurityGroup --cli-unfold-argument --region ap-guangzhou \
    --GroupName sg-$n --GroupDescription truthkit-$n | python3 -c \
    'import sys,json;print(json.load(sys.stdin)["SecurityGroup"]["SecurityGroupId"])'
done
```

控制台等价操作：安全组 → 新建 → 模板「自定义」→ 名称 sg-clb / sg-app / sg-db → 确定。

```bash
# 把三条 ID 落盘（替换成真实 ID）
printf "sg-clb sg-aaaaaaaa\nsg-app sg-bbbbbbbb\nsg-db sg-cccccccc\n" > /tmp/sg.txt
SG_CLB=$(awk '$1=="sg-clb"{print $2}' /tmp/sg.txt)
SG_APP=$(awk '$1=="sg-app"{print $2}' /tmp/sg.txt)
SG_DB=$(awk '$1=="sg-db"{print $2}' /tmp/sg.txt)
```

**3.2 用 CLI 写规则**（内网规则引用安全组 ID，不写裸 IP 段）

> 实测：`CreateSecurityGroupPolicies` 的 `SecurityGroupPolicySet` **一次只能给一个方向**，
> 同传 Ingress + Egress 报 `InvalidParameter.Coexist`。所以每个组要调两次。

```bash
put() {  # $1=sgId $2=Ingress|Egress $3=规则数组
  tccli vpc CreateSecurityGroupPolicies --region ap-guangzhou \
    --SecurityGroupId "$1" --SecurityGroupPolicySet "{\"$2\":$3}" > /dev/null \
    && echo "OK   $1 $2" || echo "FAIL $1 $2"
}

# 公网入口：放 443 进来，只允许去应用层 8080
put "$SG_CLB" Ingress '[{"Protocol":"TCP","Port":"443","CidrBlock":"0.0.0.0/0","Action":"ACCEPT"}]'
put "$SG_CLB" Egress  '[{"Protocol":"TCP","Port":"8080","SecurityGroupId":"'"$SG_APP"'","Action":"ACCEPT"}]'

# 应用层：只收 CLB，只去数据层三个端口
put "$SG_APP" Ingress '[{"Protocol":"TCP","Port":"8080","SecurityGroupId":"'"$SG_CLB"'","Action":"ACCEPT"}]'
put "$SG_APP" Egress  '[{"Protocol":"TCP","Port":"3306","SecurityGroupId":"'"$SG_DB"'","Action":"ACCEPT"},
                     {"Protocol":"TCP","Port":"6379","SecurityGroupId":"'"$SG_DB"'","Action":"ACCEPT"},
                     {"Protocol":"TCP","Port":"9092","SecurityGroupId":"'"$SG_DB"'","Action":"ACCEPT"}]'

# 数据层：只收应用层，出站不配（有状态，回包自动放通）
put "$SG_DB" Ingress '[{"Protocol":"TCP","Port":"3306","SecurityGroupId":"'"$SG_APP"'","Action":"ACCEPT"},
                    {"Protocol":"TCP","Port":"6379","SecurityGroupId":"'"$SG_APP"'","Action":"ACCEPT"},
                    {"Protocol":"TCP","Port":"9092","SecurityGroupId":"'"$SG_APP"'","Action":"ACCEPT"}]'
```

**3.3 CLB（默认内网型：0 元；公网型才收费）**

> 计费事实：内网型 CLB 不收实例费也不收公网网络费；公网型广州 ¥0.2/小时，闲置照收。
> 参数事实：可用区是 `MasterZoneId` / `SlaveZoneId`（不是 MasterZone / Zone），
> 且文档写明**仅适用于公网且 IPv4**——内网型 CLB 的可用区由 SubnetId 决定。

```bash
SUB=$(tccli vpc DescribeSubnets --region ap-guangzhou | python3 -c '
import sys,json
for s in json.load(sys.stdin)["SubnetSet"]:
    if s["SubnetName"]=="pub-a": print(s["SubnetId"]); break')

tccli clb CreateLoadBalancer --LoadBalancerType INTERNAL --Forward 1 \
  --LoadBalancerName clb-api --VpcId $VPC --SubnetId $SUB --region ap-guangzhou

tccli clb CreateListener --LoadBalancerId <lb-xxx> --Protocol TCP --Ports '[443]' \
  --Scheduler WRR --SessionExpireTime 0 \
  --HealthCheck '{"HealthSwitch":1,"TimeOut":2,"IntervalTime":5,"HealthNum":2,"UnHealthNum":3}' \
  --region ap-guangzhou
```

监听器与健康检查：HTTPS:443，健康检查 5s × 未健康阈值 3 = 摘除窗口 15s；会话保持 = 关；优雅摘除 30s。

**校验**：`tccli vpc DescribeSecurityGroupPolicies --SecurityGroupId <sg>` —— 注意不能用 
`DescribeSecurityGroups`，那个接口只返回元数据，`SecurityGroupPolicySet` 恒为空。
`tccli clb DescribeTargetHealth` 里后端分布在两个可用区，且摘除窗口 ≤30s（HA-08）。

**考点**：无状态服务必须关会话保持，否则「跨 AZ 高可用」只是纸面配置——一半用户会持续打到同一台 Pod 上。安全组引用安全组，是伸缩不失配的前提。

## 阶段 4 · 消息与数据（模块 5 / 9）

```bash
tccli ckafka CreateInstance --cli-unfold-argument --InstanceName ckafka-truthkit \
  --ZoneIds ap-guangzhou-3,ap-guangzhou-4 --VpcId $VPC --SubnetId <subnet> --BandWidth 40 \
  --MsgRetentionTime 72 --region ap-guangzhou
```

```bash
# topic truthkit-order-events：分区 6｜副本 3｜min.insync 2｜保留 72h｜key=order_id
tccli ckafka CreateTopic --cli-unfold-argument --InstanceId <实例ID> \
  --TopicName truthkit-order-events --PartitionNum 6 \
  --ReplicaNum 3 --EnableWhiteList false --region ap-guangzhou
```
```bash
# topic truthkit-dlq：分区 3｜副本 3｜min.insync 2｜保留 168h｜key=order_id
tccli ckafka CreateTopic --cli-unfold-argument --InstanceId <实例ID> \
  --TopicName truthkit-dlq --PartitionNum 3 \
  --ReplicaNum 3 --EnableWhiteList false --region ap-guangzhou
```

```bash
tccli tdsql CreateDBInstance --cli-unfold-argument --InstanceName tdsql-truthkit \
  --Zones ap-guangzhou-3,ap-guangzhou-4 --VpcId $VPC --SubnetId <subnet> --Memory 4 --Storage 100 \
  --InstanceType 1 --Region ap-guangzhou
tccli redis CreateInstances --cli-unfold-argument --InstanceName redis-truthkit \
  --TypeId 8 --MemSize 4096 --RedisShardNum 3 \
  --RedisReplicasNum 1 --ZoneId 100002 \
  --VpcId $VPC --SubnetId <subnet> --Region ap-guangzhou
```

**必须验证的一条**：`tccli tdsql DescribeDBInstances` 确认是**一主两备 + 强同步**；改成异步那 5 分钟 RPO 就保不住了（HA-05 / HA-07）。

**考点**：CKafka 并行度上限 = 分区数。分区加消费者没用，只有改分区数有用——而分区数改大后 key 的落点会变，保序语义会破。所以分区数要在建 topic 时按 12 个月后的量定。

## 阶段 5 · 存储：COS 三件事（模块 4）

- `truthkit-raw`：ACL `private`、加密 `SSE-COS`、版本控制 `True`、生命周期 30d transition(STANDARD_IA) → 90d transition(ARCHIVE) → 365d expiration
- `truthkit-report`：ACL `private`、加密 `SSE-COS`、版本控制 `False`、生命周期 180d transition(STANDARD_IA) → 730d expiration

```bash
# COS 用 coscmd 或 SDK，tccli 不覆盖全部桶操作
pip3 install --user coscmd
coscmd config -a <SecretId> -s <SecretKey> -b truthkit-raw -r ap-guangzhou
coscmd putbucketlifecycle lifecycle.json
```

**考点**：生命周期不是省钱的可选项，是数据的成本曲线。标准→低频→归档→过期，四档对应四种访问频率，配错就是给冷数据付热数据的钱。

## 阶段 6 · 可观测与纵深防御（模块 6 / 8）

```bash
# APM：尾部采样只留错误 + 慢请求，全量留会把观测成本打成第二笔账单
# 告警三条，前两条是业务，第三条是可用区
```

- `口径指纹漂移`：`policy_fp_change` → sms, wecom
- `消费者积压`：`consumer_lag > 60000 for 5m` → sms
- `可用区流量归零`：`az_traffic == 0 for 1m` → sms, phone

**考点**：告警要基于 SLI（错误率、延迟），不要基于 CPU。`可用区流量归零` 这条，只有跨 AZ 部署才有意义——单 AZ 设计的监控里根本没有这个维度。

## 阶段 7 · 故障演练（这一步才叫实战）

```bash
# 1) 先本地算清楚预期，再去动真资源
python3 -B sim/failover.py arch/topology.yaml

# 2) 摘掉一个可用区的节点池（先摘流量，再缩容）
tccli tke DeleteClusterNode --cli-unfold-argument --ClusterId <集群ID> \
  --NodeIds <np-a 的节点 ID 列表> --region ap-guangzhou

# 3) 观察
#    CLB 后端健康数、P99、错误率、CKafka 消费延迟
#    预期：健康 AZ 负载从 44% 升到 89%，错误率在摘除窗口内 25%，之后归零
```

**通过标准**（来自 `sim/failover.py` 的实测）：
- 摘除窗口 ≤ 15s
- 健康 AZ 负载 ≤ 100%（超过就是重试风暴）
- 单次故障消耗月度可用性预算 ≤ 1%（预算总额 1296s）

## 收尾：把设计锁进 CI

```bash
python3 -B arch/check_arch.py arch/topology.yaml     # 26/26 PASS 才允许合并
python3 -B arch/check_arch.py arch/topology.bad.yaml # 必须红，证明闸门不是恒真
```

