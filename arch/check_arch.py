#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
架构闸门：把 TCCP 五大考查领域写成 25 条会红的断言。
用法：
  python3 -B arch/check_arch.py arch/topology.yaml            # 期望 25/25 PASS, exit 0
  python3 -B arch/check_arch.py arch/topology.bad.yaml        # 期望多条 FAIL, exit 1

设计原则（与 truthkit 的 spec_gate 同源）：
  · 每条断言必须能对"坏设计"给出 FAIL，否则就是恒真断言，等于没写。
  · 断言只依赖 topology.yaml，不依赖控制台，所以能在开通资源之前就红。
"""
import ipaddress
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ylib import load_spec  # noqa: E402


def net(cidr):
    return ipaddress.ip_network(cidr, strict=False)


def subnets_by_tier(t):
    d = {}
    for s in t["vpc"]["subnets"]:
        d.setdefault(s.get("tier", "private"), []).append(s)
    return d


def az_capacity(t):
    cap = {}
    for p in t["compute"]["tke"]["node_pools"]:
        cap[p["az"]] = cap.get(p["az"], 0) + p["nodes"] * p["capacity_qps_per_node"]
    return cap


def main(path):
    t = load_spec(path)
    peak = t["slo"]["peak_qps"]
    cap = az_capacity(t)
    total_cap = sum(cap.values())
    n1_cap = total_cap - max(cap.values()) if cap else 0
    results = []

    def ck(domain, cid, desc, ok, detail=""):
        results.append({"domain": domain, "id": cid, "desc": desc,
                        "ok": bool(ok), "detail": detail})

    # ---------------- 1. 高可用架构设计 ----------------
    HA = "高可用"
    tiers = subnets_by_tier(t)
    for tier, ss in sorted(tiers.items()):
        azs = {s["az"] for s in ss}
        ck(HA, "HA-01", f"{tier} 层子网覆盖 ≥2 个可用区", len(azs) >= 2,
           f"{tier}: {len(azs)} AZ {sorted(azs)}")

    clb_azs = set(t["load_balancer"]["azs"])
    ck(HA, "HA-02", "CLB 至少跨 2 个可用区", len(clb_azs) >= 2, f"{sorted(clb_azs)}")

    pool_azs = {p["az"] for p in t["compute"]["tke"]["node_pools"]}
    ck(HA, "HA-03", "应用节点池跨 ≥2 AZ 且都在地域可用区内",
       len(pool_azs) >= 2 and pool_azs <= set(t["meta"]["azs"]), f"{sorted(pool_azs)}")

    ck(HA, "HA-04", "单可用区整体故障后剩余容量仍 ≥ 峰值 QPS", n1_cap >= peak,
       f"N-1 容量 {n1_cap} qps vs 峰值 {peak} qps（余量 {n1_cap - peak:+d}）")

    db = t["database"]["tdsql"]
    ck(HA, "HA-05", "TDSQL 副本 ≥2 且为强同步", db["replicas"] >= 2 and db["sync_mode"] == "strong",
       f"replicas={db['replicas']} sync={db['sync_mode']}")

    rds = t["database"]["redis"]
    ck(HA, "HA-06", "Redis 主从跨可用区部署", len(set(rds["azs"])) >= 2, f"{rds['azs']}")

    b = db["backup"]
    ck(HA, "HA-07", "备份能支撑 RPO≤5min（需 binlog + 保留 ≥7 天）",
       b.get("log_bin") and b.get("retention_days", 0) >= 7,
       f"log_bin={b.get('log_bin')} retention={b.get('retention_days')}d")

    # 窗口不是 interval × fall，本地实测（sim/local_ha）三档都对得上这个式子：
    #   首次失败已经把标签从 UP 翻走了 → 只剩 fall-1 次；
    #   每次检查不是瞬时完成 → 要加上"一次检查多久才算失败"。
    #   而后者由故障形态决定：端口关闭 0s / 连不上 connect 超时 2s / 冻住 check 超时 5s。
    # 所以判据按**最坏形态**取，否则「参数合格、真机超预算」。
    hc = t["load_balancer"]["health_check"]
    per_check = max(hc.get("timeout_s", 0), hc.get("timeout_check_s", 0))
    window = (hc["unhealthy_threshold"] - 1) * (hc["interval_s"] + per_check)
    worst = hc["unhealthy_threshold"] * (hc["interval_s"] + per_check)
    ck(HA, "HA-08", "健康检查摘除窗口（最坏形态）≤30s", window <= 30,
       f"({hc['unhealthy_threshold']}-1)×({hc['interval_s']}+{per_check}) = {window}s"
       f"｜相位抖动上限 {worst}s｜本地实测 10.1/14.0/20.1s")

    # ---------------- 2. 分层解耦设计 ----------------
    DE = "分层解耦"
    topics = {x["name"]: x for x in t["messaging"]["ckafka"]}
    main_topics = [x for k, x in topics.items() if not k.endswith("dlq")]
    ck(DE, "DE-01", "存在异步边界（撮合与计算之间隔了消息队列）", len(main_topics) >= 1,
       f"{len(main_topics)} 个业务 topic")

    ok_idem = all(x.get("consumer", {}).get("dedupe_key") for x in main_topics)
    ck(DE, "DE-02", "每个消费者都声明了去重键（at-least-once 必须配幂等）", ok_idem,
       str([x["consumer"].get("dedupe_key") for x in main_topics]))

    ok_key = all(x.get("partition_key") == x["consumer"].get("ordering_key") for x in main_topics)
    ck(DE, "DE-03", "分区键 == 保序键（保序键必须是业务主键，不是热点维度）", ok_key,
       str([(x.get("partition_key"), x["consumer"].get("ordering_key")) for x in main_topics]))

    ok_dlq = all(x.get("consumer", {}).get("dlq") in topics for x in main_topics)
    ck(DE, "DE-04", "每个消费者都挂了存在的死信队列", ok_dlq, "dlq 必须已在同一集群创建")

    ok_dlq_ret = all(topics[x["consumer"]["dlq"]]["retention_hours"] > x["retention_hours"]
                     for x in main_topics if x.get("consumer", {}).get("dlq") in topics)
    ck(DE, "DE-05", "死信保留时间 > 主队列（否则毒消息还没查就过期）", ok_dlq_ret, "retention 对比")

    ok_isr = all(x["min_insync"] >= 2 and x["replication"] >= 3 for x in topics.values())
    ck(DE, "DE-06", "副本 ≥3 且 min.insync.replicas ≥2", ok_isr,
       str([(x["name"], x["replication"], x["min_insync"]) for x in topics.values()]))

    # ---------------- 3. 高性能优化 ----------------
    PF = "高性能"
    ck(PF, "PF-01", "Redis 分片 ≥3（可水平扩，不靠单实例硬扛）", rds["shards"] >= 3, f"shards={rds['shards']}")

    ok_lc = all(any(s.get("action") == "transition" for s in c.get("lifecycle", []))
                and any(s.get("action") == "expiration" for s in c.get("lifecycle", []))
                for c in t["storage"]["cos"])
    ck(PF, "PF-02", "每个 COS 桶都有转档 + 过期策略", ok_lc, "生命周期不是可选项")

    hot = [f for f in t["compute"]["scf"] if f["trigger"] == "apigw"]
    ok_pc = all(f.get("provisioned_concurrency", 0) > 0 for f in hot)
    ck(PF, "PF-03", f"P99 ≤{t['slo']['p99_latency_ms']}ms 的同步函数必须开预置并发", ok_pc,
       str([(f["name"], f.get("provisioned_concurrency")) for f in hot]))

    # ---------------- 4. 云原生与 Serverless ----------------
    CN = "云原生"
    ck(CN, "CN-01", "TKE 使用 VPC-CNI（Pod IP 在 VPC 内，安全组才能管到 Pod）",
       t["compute"]["tke"]["network_mode"] == "VPC-CNI", t["compute"]["tke"]["network_mode"])

    # ---------------- 5. 安全与合规 ----------------
    SE = "安全合规"
    bad_open = []
    for sg in t["security"]["security_groups"]:
        for r in sg.get("ingress", []):
            if r.get("source_cidr") == "0.0.0.0/0" and r.get("port") != 443:
                bad_open.append(f"{sg['name']}:{r['port']}")
    ck(SE, "SE-01", "公网入站只开放 443", not bad_open, str(bad_open or "ok"))

    naked = []
    for sg in t["security"]["security_groups"]:
        for r in sg.get("ingress", []) + sg.get("egress", []):
            cidr = r.get("source_cidr") or r.get("dest_cidr")
            if not cidr:
                continue
            # 公网入口 443 由 SE-01 单独管；这里只管内网路径
            if cidr == "0.0.0.0/0" and r.get("port") == 443:
                continue
            naked.append(f"{sg['name']}→{cidr}")
    ck(SE, "SE-02", "内网互访引用安全组而非裸 IP/CIDR（伸缩时不失配）", not naked, str(naked or "ok"))

    ok_cos = all(c.get("acl") == "private" and c.get("encryption") not in (None, "none")
                 for c in t["storage"]["cos"])
    ck(SE, "SE-03", "COS 桶全部私有读 + 服务端加密", ok_cos,
       str([(c["name"], c.get("acl"), c.get("encryption")) for c in t["storage"]["cos"]]))

    star = [r["name"] for r in t["security"]["cam"]["roles"] if "*:*" in r["policy"]]
    ck(SE, "SE-04", "CAM 角色无通配 *:*", not star, str(star or "ok"))

    nets = [(s["name"], net(s["cidr"])) for s in t["vpc"]["subnets"]]
    overlaps = [f"{a[0]}~{b[0]}" for i, a in enumerate(nets) for b in nets[i + 1:]
                if a[1].overlaps(b[1])]
    ck(SE, "SE-05", "VPC 子网 CIDR 互不重叠", not overlaps, str(overlaps or "ok"))

    dp = t["security"]["data_protection"]
    ck(SE, "SE-06", "数据分级 + DLP + 审计日志 ≥180 天",
       bool(dp.get("classify")) and dp.get("dlp", {}).get("enabled")
       and dp.get("audit_log_retention_days", 0) >= 180,
       f"classify={len(dp.get('classify') or {})} dlp={dp.get('dlp', {}).get('enabled')} "
       f"audit={dp.get('audit_log_retention_days')}d")

    edge = t["security"]["edge"]["edgeone"]
    ck(SE, "SE-07", "EdgeOne 开启 WAF 与 DDoS 防护",
       edge.get("enabled") and edge.get("waf") and edge.get("ddos") not in (None, "none"),
       f"waf={edge.get('waf')} ddos={edge.get('ddos')}")

    # ---------------- 汇总 ----------------
    print(f"=== 架构闸门 · {t['meta']['project']} · {t['meta']['spec_version']} ===")
    for r in results:
        print(f"{'PASS' if r['ok'] else 'FAIL'} [{r['domain']}] {r['id']} {r['desc']}"
              f"  → {r['detail']}")
    by = {}
    for r in results:
        a, b2 = by.get(r["domain"], (0, 0))
        by[r["domain"]] = ((a + 1 if r["ok"] else a), b2 + 1)
    print("--- 五大领域 ---")
    for d in ["高可用", "分层解耦", "高性能", "云原生", "安全合规"]:
        p, n = by.get(d, (0, 0))
        print(f"  {d}: {p}/{n} {'✅' if p == n else '❌'}")
    fail = [r["id"] for r in results if not r["ok"]]
    tail = "" if not fail else "｜红了：" + ",".join(fail)
    print(f"--- 合计 {len(results) - len(fail)}/{len(results)} PASS{tail}")

    ev = Path(__file__).resolve().parent.parent / "evidence" / f"arch_gate_{t['meta']['spec_version']}.json"
    ev.parent.mkdir(exist_ok=True)
    ev.write_text(json.dumps({"spec": t["meta"]["spec_version"], "results": results,
                              "failed": fail, "total": len(results)}, ensure_ascii=False, indent=1),
                  encoding="utf-8")
    print(f"[out] {ev.relative_to(ev.parents[1])}")
    return 0 if not fail else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "arch/topology.yaml"))
