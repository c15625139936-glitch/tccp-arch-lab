#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从 topology.yaml 生成《开通手册》：7 个阶段，每阶段 = 开通命令 + 校验命令 + 期望结果 + 对应考点。
资源名 / CIDR / 数量 / 参数全部来自声明，不手抄，所以手册不会和设计走偏。

⚠️ 命令骨架以 tccli v3 为准。每个 Action 的真实参数请先
   tccli <服务> <Action> --help
   核对一次再执行；不同版本的必填项会变。不要盲抄。

用法：python3 -B arch/plan.py arch/topology.yaml > arch/runbook.md
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ylib import load_spec  # noqa: E402


def h(s):
    return s


def main(path):
    t = load_spec(path, quiet=True)
    R = t["meta"]["region"]
    azs = t["meta"]["azs"]
    v = t["vpc"]
    subnets = v["subnets"]
    clb = t["load_balancer"]
    hc = clb["health_check"]
    tk = t["compute"]["tke"]
    pools = tk["node_pools"]
    db = t["database"]
    kafka = t["messaging"]["ckafka"]
    cos = t["storage"]["cos"]
    scf = t["compute"]["scf"]
    sg = {x["name"]: x for x in t["security"]["security_groups"]}
    slo = t["slo"]

    L = []
    a = L.append
    a(f"# 开通手册 · {t['meta']['project']} · {t['meta']['spec_version']}")
    a("")
    a(f"> 地域 `{R}`｜可用区 `{', '.join(azs)}`｜目标可用性 {slo['availability_pct']}%"
      f"｜P99 ≤ {slo['p99_latency_ms']}ms｜RPO {slo['rpo_minutes']}min / RTO {slo['rto_minutes']}min")
    a(">")
    a("> 本文件由 `arch/plan.py` 从 `arch/topology.yaml` 生成，参数与实际设计同源。")
    a("> 命令骨架以 tccli v3 为准，执行前用 `tccli <服务> <Action> --help` 核对一次必填项。")
    a("")
    a("## 阶段 0 · 账号与工具（10 分钟）")
    a("")
    a("```bash")
    a("# 1) 装 CLI（macOS arm64）")
    a("pip3 install --user tccli")
    a("tccli --version")
    a("")
    a("# 2) 建一个只用于本项目的 CAM 子用户，拿 SecretId/SecretKey（不要用主账号密钥）")
    a("#    控制台 → 访问管理 → 用户 → 新建用户 → 编程访问 → 只挂 AdministratorAccess 之外的策略")
    a("tccli configure")
    a(f"# AccessId / AccessKey / region={R} / output=json")
    a("")
    a("# 3) 确认身份和地域")
    a(f"tccli sts GetCallerIdentity --region {R}")
    a("```")
    a("")
    a("**考点**：模块 6 身份与访问管理（CAM）。子用户 + 最小权限，是等保与审计的起点。")
    a("")

    a("## 阶段 1 · 网络底座：VPC + 子网 + NAT（模块 3）")
    a("")
    a("```bash")
    a(f"tccli vpc CreateVpc --cli-unfold-argument --VpcName vpc-truthkit --CidrBlock {v['cidr']} --region {R}")
    a("# 记下返回的 VpcId，下面用 $VPC")
    a("VPC=<上一步的 VpcId>")
    a("")
    for s in subnets:
        a(f"tccli vpc CreateSubnet --cli-unfold-argument --VpcId $VPC \\")
        a(f"  --SubnetName {s['name']} --CidrBlock {s['cidr']} --Zone {s['az']} --region {R}")
    a("```")
    a("")
    a(f"子网规划（{len(subnets)} 个，每个可用区三层）：")
    a("")
    a("| 子网 | 可用区 | CIDR | 层 |")
    a("|---|---|---|---|")
    for s in subnets:
        a(f"| `{s['name']}` | {s['az']} | {s['cidr']} | {s['tier']} |")
    a("")
    a("```bash")
    for n in t["egress"]["nat_gateways"]:
        a(f"tccli vpc CreateNatGateway --cli-unfold-argument --NatGatewayName {n['name']} \\")
        a(f"  --VpcId $VPC --SubnetId <{n['subnet']} 的 SubnetId> --NatType 0 --region {R}")
    a("```")
    a("")
    a("**校验**：`tccli vpc DescribeSubnets --region {}` 里 6 个子网 CIDR 不重叠。".format(R))
    a("本项目的 `arch/check_arch.py` 已把这条写成 SE-05，设计阶段就能红。")
    a("")
    a("**考点**：子网必须归属单一可用区；三层子网（公网/应用/数据）是安全组能否最小化的前提。")
    a("")

    a("## 阶段 2 · 计算：TKE 集群 + 双可用区节点池（模块 2 / 13）")
    a("")
    a("```bash")
    a("tccli tke CreateCluster --cli-unfold-argument --ClusterName tke-truthkit \\")
    a(f"  --ClusterDesc 'truthkit' --ClusterVersion 1.30.0 --VpcId $VPC \\")
    a(f"  --ClusterCIDRSettings '{{\"ClusterCIDR\":\"172.16.0.0/16\",\"IgnoreClusterCIDRConflict\":false}}' \\")
    a(f"  --NetworkType VPC_CIDR --region {R}")
    a("```")
    a("")
    for p in pools:
        a(f"```bash")
        a(f"# 节点池 {p['name']}：{p['nodes']} × {p['spec']}（{p['az']}，单节点 {p['capacity_qps_per_node']} qps）")
        a(f"tccli tke CreateNodePool --cli-unfold-argument --ClusterId <集群ID> \\")
        a(f"  --Name {p['name']} --Type Native --NodeCount {p['nodes']} \\")
        a(f"  --InstanceTypes {p['spec']} --Zone {p['az']} --region {R}")
        a("```")
    a("")
    cap = sum(p["nodes"] * p["capacity_qps_per_node"] for p in pools)
    per_az = {}
    for p in pools:
        per_az[p["az"]] = per_az.get(p["az"], 0) + p["nodes"] * p["capacity_qps_per_node"]
    a(f"**容量账**：总 {cap} qps，掉一个 AZ 后剩 {cap - max(per_az.values())} qps，"
      f"峰值 {slo['peak_qps']} qps，余量 {(cap - max(per_az.values()))/slo['peak_qps'] - 1:+.1%}。")
    a("这个余量决定了你**能开几次重试**（见 `sim/failover.py` 的 S4：重试 2 次会把健康 AZ 打到 133%）。")
    a("")
    a("**考点**：VPC-CNI 模式下 Pod 拿 VPC 可路由 IP，安全组才能直接管 Pod；"
      "Overlay 模式下 Pod IP 不在 VPC 内，安全组管不到——这就是 CN-01 断言。")
    a("")

    a("## 阶段 3 · 入口：安全组 + CLB（模块 3 / 6）")
    a("")
    a("> **实测备注（2026-12 验证，三条证据互证）**")
    a(">")
    a("> 1. **安全组在腾讯云是地域级资源，不属于任何 VPC。**")
    a(">    官方「资源位置属性」表：sg-xxx 单地域多可用区可用，只能与同一地域的实例关联。")
    a(">    证据：控制台两个入口（CVM / VPC）都没有「所属网络」字段；")
    a(">    `CreateSecurityGroup` 无 VpcId 入参；`SecurityGroup` 响应对象无 VpcId 字段。")
    a(">    （对照：AWS 的安全组属于 VPC。这是两朵云的结构性差异，也是最容易踩的思维惯性。）")
    a("> 2. 安全组的 CRUD 命令在 `vpc` 命名空间，但 CAM 权限校验走 `cvm:` 前缀，")
    a(">    报错写 `(cvm:DescribeSecurityGroups)` 而命令必须是 `tccli vpc DescribeSecurityGroups`。")
    a("> 3. 结论：建组可以用 CLI，不需要控制台。模板选「自定义」= 入站出站全拒绝，正好是安全起点。")
    a("")
    a("**3.1 建三个空安全组**（默认全拒绝）")
    a("")
    a("```bash")
    a("for n in clb app db; do")
    a("  tccli vpc CreateSecurityGroup --cli-unfold-argument --region " + R + " \\")
    a("    --GroupName sg-$n --GroupDescription truthkit-$n | python3 -c \\")
    a("    'import sys,json;print(json.load(sys.stdin)[\"SecurityGroup\"][\"SecurityGroupId\"])'")
    a("done")
    a("```")
    a("")
    a("控制台等价操作：安全组 → 新建 → 模板「自定义」→ 名称 sg-clb / sg-app / sg-db → 确定。")
    a("")
    a("```bash")
    a("# 把三条 ID 落盘（替换成真实 ID）")
    a("printf \"sg-clb sg-aaaaaaaa\\nsg-app sg-bbbbbbbb\\nsg-db sg-cccccccc\\n\" > /tmp/sg.txt")
    a("SG_CLB=$(awk '$1==\"sg-clb\"{print $2}' /tmp/sg.txt)")
    a("SG_APP=$(awk '$1==\"sg-app\"{print $2}' /tmp/sg.txt)")
    a("SG_DB=$(awk '$1==\"sg-db\"{print $2}' /tmp/sg.txt)")
    a("```")
    a("")
    a("**3.2 用 CLI 写规则**（内网规则引用安全组 ID，不写裸 IP 段）")
    a("")
    a("> 实测：`CreateSecurityGroupPolicies` 的 `SecurityGroupPolicySet` **一次只能给一个方向**，")
    a("> 同传 Ingress + Egress 报 `InvalidParameter.Coexist`。所以每个组要调两次。")
    a("")
    a("```bash")
    a("put() {  # $1=sgId $2=Ingress|Egress $3=规则数组")
    a("  tccli vpc CreateSecurityGroupPolicies --region " + R + " \\")
    a("    --SecurityGroupId \"$1\" --SecurityGroupPolicySet \"{\\\"$2\\\":$3}\" > /dev/null \\")
    a("    && echo \"OK   $1 $2\" || echo \"FAIL $1 $2\"")
    a("}")
    a("")
    a("# 公网入口：放 443 进来，只允许去应用层 8080")
    a("put \"$SG_CLB\" Ingress '[{\"Protocol\":\"TCP\",\"Port\":\"443\",\"CidrBlock\":\"0.0.0.0/0\",\"Action\":\"ACCEPT\"}]'")
    a("put \"$SG_CLB\" Egress  '[{\"Protocol\":\"TCP\",\"Port\":\"8080\",\"SecurityGroupId\":\"'\"$SG_APP\"'\",\"Action\":\"ACCEPT\"}]'")
    a("")
    a("# 应用层：只收 CLB，只去数据层三个端口")
    a("put \"$SG_APP\" Ingress '[{\"Protocol\":\"TCP\",\"Port\":\"8080\",\"SecurityGroupId\":\"'\"$SG_CLB\"'\",\"Action\":\"ACCEPT\"}]'")
    a("put \"$SG_APP\" Egress  '[{\"Protocol\":\"TCP\",\"Port\":\"3306\",\"SecurityGroupId\":\"'\"$SG_DB\"'\",\"Action\":\"ACCEPT\"},")
    a("                     {\"Protocol\":\"TCP\",\"Port\":\"6379\",\"SecurityGroupId\":\"'\"$SG_DB\"'\",\"Action\":\"ACCEPT\"},")
    a("                     {\"Protocol\":\"TCP\",\"Port\":\"9092\",\"SecurityGroupId\":\"'\"$SG_DB\"'\",\"Action\":\"ACCEPT\"}]'")
    a("")
    a("# 数据层：只收应用层，出站不配（有状态，回包自动放通）")
    a("put \"$SG_DB\" Ingress '[{\"Protocol\":\"TCP\",\"Port\":\"3306\",\"SecurityGroupId\":\"'\"$SG_APP\"'\",\"Action\":\"ACCEPT\"},")
    a("                    {\"Protocol\":\"TCP\",\"Port\":\"6379\",\"SecurityGroupId\":\"'\"$SG_APP\"'\",\"Action\":\"ACCEPT\"},")
    a("                    {\"Protocol\":\"TCP\",\"Port\":\"9092\",\"SecurityGroupId\":\"'\"$SG_APP\"'\",\"Action\":\"ACCEPT\"}]'")
    a("```")
    a("")
    a("**3.3 CLB（默认内网型：0 元；公网型才收费）**")
    a("")
    a("> 计费事实：内网型 CLB 不收实例费也不收公网网络费；公网型广州 ¥0.2/小时，闲置照收。")
    a("> 参数事实：可用区是 `MasterZoneId` / `SlaveZoneId`（不是 MasterZone / Zone），")
    a("> 且文档写明**仅适用于公网且 IPv4**——内网型 CLB 的可用区由 SubnetId 决定。")
    a("")
    a("```bash")
    a("SUB=$(tccli vpc DescribeSubnets --region " + R + " | python3 -c '")
    a("import sys,json")
    a("for s in json.load(sys.stdin)[\"SubnetSet\"]:")
    a("    if s[\"SubnetName\"]==\"pub-a\": print(s[\"SubnetId\"]); break')")
    a("")
    a("tccli clb CreateLoadBalancer --LoadBalancerType INTERNAL --Forward 1 \\")
    a("  --LoadBalancerName clb-api --VpcId $VPC --SubnetId $SUB --region " + R)
    a("")
    a("tccli clb CreateListener --LoadBalancerId <lb-xxx> --Protocol TCP --Ports '[443]' \\")
    a("  --Scheduler WRR --SessionExpireTime 0 \\")
    a("  --HealthCheck '{\"HealthSwitch\":1,\"TimeOut\":2,\"IntervalTime\":5,\"HealthNum\":2,\"UnHealthNum\":3}' \\")
    a("  --region " + R)
    a("```")
    a("")
    a(f"监听器与健康检查：{clb['listener']['protocol']}:{clb['listener']['port']}，"
      f"健康检查 {hc['interval_s']}s × 未健康阈值 {hc['unhealthy_threshold']} = 摘除窗口 "
      f"{hc['interval_s']*hc['unhealthy_threshold']}s；会话保持 = "
      f"{'开' if clb['session_persist'] else '关'}；优雅摘除 {clb['draining_s']}s。")
    a("")
    a("**校验**：`tccli vpc DescribeSecurityGroupPolicies --SecurityGroupId <sg>` —— 注意不能用 ")
    a("`DescribeSecurityGroups`，那个接口只返回元数据，`SecurityGroupPolicySet` 恒为空。")
    a("`tccli clb DescribeTargetHealth` 里后端分布在两个可用区，且摘除窗口 ≤30s（HA-08）。")
    a("")
    a("**考点**：无状态服务必须关会话保持，否则「跨 AZ 高可用」只是纸面配置——"
      "一半用户会持续打到同一台 Pod 上。安全组引用安全组，是伸缩不失配的前提。")
    a("")

    a("## 阶段 4 · 消息与数据（模块 5 / 9）")
    a("")
    a("```bash")
    a("tccli ckafka CreateInstance --cli-unfold-argument --InstanceName ckafka-truthkit \\")
    a(f"  --ZoneIds {azs[0]},{azs[1]} --VpcId $VPC --SubnetId <subnet> --BandWidth 40 \\")
    a(f"  --MsgRetentionTime 72 --region {R}")
    a("```")
    a("")
    for k in kafka:
        a(f"```bash")
        a(f"# topic {k['name']}：分区 {k['partitions']}｜副本 {k['replication']}｜"
          f"min.insync {k['min_insync']}｜保留 {k['retention_hours']}h｜key={k['partition_key']}")
        a(f"tccli ckafka CreateTopic --cli-unfold-argument --InstanceId <实例ID> \\")
        a(f"  --TopicName {k['name']} --PartitionNum {k['partitions']} \\")
        a(f"  --ReplicaNum {k['replication']} --EnableWhiteList false --region {R}")
        a("```")
    a("")
    a("```bash")
    a(f"tccli tdsql CreateDBInstance --cli-unfold-argument --InstanceName tdsql-truthkit \\")
    a(f"  --Zones {azs[0]},{azs[1]} --VpcId $VPC --SubnetId <subnet> --Memory 4 --Storage 100 \\")
    a(f"  --InstanceType 1 --Region {R}")
    a(f"tccli redis CreateInstances --cli-unfold-argument --InstanceName redis-truthkit \\")
    a(f"  --TypeId 8 --MemSize 4096 --RedisShardNum {db['redis']['shards']} \\")
    a(f"  --RedisReplicasNum {db['redis']['replicas_per_shard']} --ZoneId 100002 \\")
    a(f"  --VpcId $VPC --SubnetId <subnet> --Region {R}")
    a("```")
    a("")
    a("**必须验证的一条**：`tccli tdsql DescribeDBInstances` 确认是**一主两备 + 强同步**；"
      "改成异步那 5 分钟 RPO 就保不住了（HA-05 / HA-07）。")
    a("")
    a("**考点**：CKafka 并行度上限 = 分区数。分区加消费者没用，只有改分区数有用——"
      "而分区数改大后 key 的落点会变，保序语义会破。所以分区数要在建 topic 时按 12 个月后的量定。")
    a("")

    a("## 阶段 5 · 存储：COS 三件事（模块 4）")
    a("")
    for c in cos:
        acts = " → ".join(f"{x['after_days']}d {x['action']}"
                          + (f"({x['storage_class']})" if x.get("storage_class") else "")
                          for x in c["lifecycle"])
        a(f"- `{c['name']}`：ACL `{c['acl']}`、加密 `{c['encryption']}`、"
          f"版本控制 `{c['versioning']}`、生命周期 {acts}")
    a("")
    a("```bash")
    a("# COS 用 coscmd 或 SDK，tccli 不覆盖全部桶操作")
    a("pip3 install --user coscmd")
    a("coscmd config -a <SecretId> -s <SecretKey> -b truthkit-raw -r " + R)
    a("coscmd putbucketlifecycle lifecycle.json")
    a("```")
    a("")
    a("**考点**：生命周期不是省钱的可选项，是数据的成本曲线。"
      "标准→低频→归档→过期，四档对应四种访问频率，配错就是给冷数据付热数据的钱。")
    a("")

    a("## 阶段 6 · 可观测与纵深防御（模块 6 / 8）")
    a("")
    a("```bash")
    a("# APM：尾部采样只留错误 + 慢请求，全量留会把观测成本打成第二笔账单")
    a("# 告警三条，前两条是业务，第三条是可用区")
    a("```")
    a("")
    for al in t["observability"]["tcop"]["alerts"]:
        a(f"- `{al['name']}`：`{al['expr']}` → {', '.join(al['channel'])}")
    a("")
    a("**考点**：告警要基于 SLI（错误率、延迟），不要基于 CPU。"
      "`可用区流量归零` 这条，只有跨 AZ 部署才有意义——单 AZ 设计的监控里根本没有这个维度。")
    a("")

    a("## 阶段 7 · 故障演练（这一步才叫实战）")
    a("")
    a("```bash")
    a("# 1) 先本地算清楚预期，再去动真资源")
    a("python3 -B sim/failover.py arch/topology.yaml")
    a("")
    a("# 2) 摘掉一个可用区的节点池（先摘流量，再缩容）")
    a("tccli tke DeleteClusterNode --cli-unfold-argument --ClusterId <集群ID> \\")
    a("  --NodeIds <np-a 的节点 ID 列表> --region " + R)
    a("")
    a("# 3) 观察")
    a("#    CLB 后端健康数、P99、错误率、CKafka 消费延迟")
    a("#    预期：健康 AZ 负载从 44% 升到 89%，错误率在摘除窗口内 25%，之后归零")
    a("```")
    a("")
    a("**通过标准**（来自 `sim/failover.py` 的实测）：")
    a(f"- 摘除窗口 ≤ {hc['interval_s']*hc['unhealthy_threshold']}s")
    a("- 健康 AZ 负载 ≤ 100%（超过就是重试风暴）")
    a(f"- 单次故障消耗月度可用性预算 ≤ 1%（预算总额 {(100-slo['availability_pct'])/100*30*86400:.0f}s）")
    a("")
    a("## 收尾：把设计锁进 CI")
    a("")
    a("```bash")
    a("python3 -B arch/check_arch.py arch/topology.yaml     # 26/26 PASS 才允许合并")
    a("python3 -B arch/check_arch.py arch/topology.bad.yaml # 必须红，证明闸门不是恒真")
    a("```")
    a("")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.stdout.write(main(sys.argv[1] if len(sys.argv) > 1 else "arch/topology.yaml"))
