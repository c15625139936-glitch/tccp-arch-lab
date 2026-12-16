#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多可用区故障演练：在不开真资源的前提下，把"掉一个可用区"这件事算清楚。

它回答 TCCP 高可用设计里最容易被含糊过去的三件事：
  1) 掉一个 AZ，剩余容量还接不接得住峰值？
  2) 从"开始掉"到"流量摘干净"这段窗口，会烧掉多少可用性预算？
  3) 靠客户端重试兜底，会不会把剩下的 AZ 一起压垮（重试风暴）？

用法：python3 -B sim/failover.py arch/topology.yaml
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ylib import load_spec  # noqa: E402

SLO_DAYS = 30


def load(path):
    return load_spec(path)


def run(t):
    slo = t["slo"]
    av = slo["availability_pct"]
    budget_s = (100 - av) / 100 * SLO_DAYS * 86400
    n_az = len(t["load_balancer"]["azs"])
    cap = {}
    for p in t["compute"]["tke"]["node_pools"]:
        cap[p["az"]] = cap.get(p["az"], 0) + p["nodes"] * p["capacity_qps_per_node"]
    total = sum(cap.values())
    peak = slo["peak_qps"]
    # 掉最大的那个 AZ
    lost_az = max(cap, key=cap.get) if cap else None
    remain = total - (cap[lost_az] if lost_az else 0)
    share_lost = (cap[lost_az] / total) if total else 1.0
    headroom = (remain / peak - 1) if peak else 0

    hc = t["load_balancer"]["health_check"]
    hc_window = hc["interval_s"] * hc["unhealthy_threshold"]

    scenarios = [
        {"name": "S1 被动健康检查（现状配置）", "azs": n_az, "window": hc_window,
         "retry": 0, "adopted": True, "note": f"HC {hc['interval_s']}s×{hc['unhealthy_threshold']}"},
        {"name": "S2 S1 + 客户端重试 1 次", "azs": n_az, "window": hc_window,
         "retry": 1, "adopted": True, "note": "重试换成功率，代价是流量放大"},
        {"name": "S3 S2 + 主动摘除（先摘流量再关机）", "azs": n_az, "window": 2,
         "retry": 1, "adopted": True, "note": "演练/变更时先 deregister，检测窗口压到 2s"},
        {"name": "S4 重试 2 次（想更快兜住）", "azs": n_az, "window": 2,
         "retry": 2, "note": "看会不会压垮剩余 AZ"},
        {"name": "S5 单可用区（变异设计）", "azs": 1, "window": slo["rto_minutes"] * 60,
         "retry": 0, "note": "AZ 掉了只能等人工恢复"},
    ]

    rows = []
    for s in scenarios:
        n = s["azs"]
        err = (1.0 / n) ** (s["retry"] + 1) if n >= 1 else 1.0
        if n == 1:
            err = 1.0
        equiv_outage_s = s["window"] * err
        burn_pct = equiv_outage_s / budget_s * 100
        # 故障窗口内健康 AZ 承受的流量 = 正常分摊 + 重试放大
        load = peak * (n - 1) / n + peak * (1.0 / n) * s["retry"]
        if n == 1:
            load = 0
        util = load / remain if remain else float("inf")
        rows.append({
            "scenario": s["name"], "note": s["note"], "window_s": s["window"],
            "error_rate_pct": round(err * 100, 1),
            "equiv_outage_s": round(equiv_outage_s, 1),
            "budget_burn_pct": round(burn_pct, 2),
            "failovers_per_month": int(budget_s // equiv_outage_s) if equiv_outage_s > 0 else 9999,
            "healthy_az_load_qps": round(load, 0),
            "healthy_az_util_pct": round(util * 100, 0),
            "verdict": "PASS" if (burn_pct <= 100 and util <= 1.0) else
                       ("超预算" if burn_pct > 100 else "重试风暴"),
        })

    print(f"=== 故障演练 · 目标可用性 {av}% · 月度预算 {budget_s:.0f}s "
          f"({budget_s/60:.1f}min) ===")
    print(f"[容量] 总 {total} qps｜掉 {lost_az}（占总容量 {share_lost:.0%}）后剩 {remain} qps"
          f"｜峰值 {peak} qps｜余量 {headroom:+.1%}")
    if headroom < 0:
        print("[!] 单 AZ 故障后容量不足峰值——故障即过载，这是设计缺陷不是运气问题")
    print()
    hdr = f"{'场景':<34}{'窗口':>7}{'错误率':>8}{'等效宕机':>10}{'预算占用':>10}{'可承受/月':>10}{'健康AZ负载':>11}{'结论':>10}"
    print(hdr)
    print("-" * len(hdr) * 1)
    for r in rows:
        print(f"{r['scenario']:<34}{r['window_s']:>6}s{r['error_rate_pct']:>7.1f}%"
              f"{r['equiv_outage_s']:>9.1f}s{r['budget_burn_pct']:>9.2f}%"
              f"{r['failovers_per_month']:>10}{r['healthy_az_load_qps']:>9.0f}qps"
              f"{r['healthy_az_util_pct']:>10.0f}%{r['verdict']:>10}")

    print()
    print(f"[结论 1] N-1 余量 {headroom:.1%}，所以重试预算不能超过这个数；"
          f"重试 {2} 次会把健康 AZ 打到 "
          f"{rows[3]['healthy_az_util_pct']:.0f}% 负载 → 雪崩风险。")
    print(f"[结论 2] 摘除窗口从 {hc_window}s 压到 2s，单次故障的预算占用从 "
          f"{rows[0]['budget_burn_pct']:.2f}% 降到 {rows[2]['budget_burn_pct']:.2f}%"
          f"（{rows[0]['budget_burn_pct']/max(rows[2]['budget_burn_pct'],0.01):.1f}x）。")
    print(f"[结论 3] 单可用区设计一次 AZ 故障消耗 {rows[4]['budget_burn_pct']:.0f}% 月度预算，"
          f"可用性不达标是必然。")

    ev = Path(__file__).resolve().parent.parent / "evidence" / "failover_sim.json"
    ev.parent.mkdir(exist_ok=True)
    ev.write_text(json.dumps({
        "target_availability_pct": av, "budget_s": round(budget_s, 1),
        "capacity": {"total_qps": total, "lost_az": lost_az, "remain_qps": remain,
                     "peak_qps": peak, "headroom_pct": round(headroom * 100, 1)},
        "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[out] {ev.relative_to(ev.parents[1])}")
    adopted = [r for r, s in zip(rows, scenarios) if s.get("adopted")]
    return 0 if all(r["verdict"] == "PASS" for r in adopted) else 1


if __name__ == "__main__":
    sys.exit(run(load(sys.argv[1] if len(sys.argv) > 1 else "arch/topology.yaml")))
