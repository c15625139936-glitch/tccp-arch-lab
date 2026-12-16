#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
成本模型：不编价格，只算"盈亏平衡点"。

腾讯云单价随地域、机型、活动、合同变化，写死一个数字一定是假的。
但预留 vs 按量的临界条件与绝对价格无关——它只由"利用率"决定。
所以本脚本输出的是阈值，不是账单；你把控制台实价代进去，结论立刻成立。

用法：python3 -B cost/bep.py arch/topology.yaml
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ylib import load_spec  # noqa: E402


def machines(t):
    return sum(p["nodes"] for p in t["compute"]["tke"]["node_pools"])


def main(path):
    t = load_spec(path)
    base = machines(t)
    burst = 4                      # 大促临时追加的弹性机台数
    burst_h_day = 3                # 每天跑几小时
    hours_month = 730

    print("=== 成本模型 · 预留 vs 按量 vs 混合 ===")
    print(f"[场景] 常驻 {base} 台（跑满 {hours_month}h/月）"
          f"｜大促弹性 +{burst} 台 × {burst_h_day}h/天")
    print()

    # ---- 1. 单个实例：预留多久才回本 ----
    print("[1] 单实例盈亏平衡：预留折扣 d = 预留单价 / 按量单价")
    print("    平衡点 h* = 730 × d（每小时成本相等的运行小时数）")
    print(f"    {'折扣 d':<8}{'预留价/按量价':<14}{'平衡小时 h*':<12}{'平衡日均运行':<12}判定")
    for d in [0.7, 0.6, 0.5, 0.4, 0.3]:
        h = hours_month * d
        print(f"    {d:<8.1f}{d*100:>6.0f}%        {h:>8.0f}h     "
              f"{h/30:>6.1f}h/天    {'跑满 24h 选预留' if h < 730 else '选按量'}")

    # ---- 2. 机队：混合 vs 全预留 ----
    reserved_cost_month = (base + burst) * hours_month      # 全预留机时
    ondemand_cost_month = base * hours_month + burst * burst_h_day * 30
    hybrid_cost_month = base * hours_month                  # 预留部分
    duty = burst * burst_h_day * 30 / (burst * hours_month)  # 突发机队利用率

    print()
    print("[2] 机队对比（单位：机时/月，按量单价=1）")
    print(f"    全按量 : {ondemand_cost_month:>7.0f}")
    print(f"    全预留 : {reserved_cost_month:>7.0f} × d")
    print(f"    混合   : {hybrid_cost_month:>7.0f} × d + {burst * burst_h_day * 30:.0f}（突发走按量）")
    print()
    print(f"    混合 ≤ 全预留  ⟺  d ≥ {duty:.3f}")
    print(f"    即：突发机队的日利用率 {duty:.1%}。折扣只要贵过这个数（预留价 > 按量价 "
          f"{duty:.1%}），全预留就必输。")
    print()
    print(f"    {'折扣 d':<8}{'全按量':<10}{'全预留':<10}{'混合':<10}最优")
    for d in [0.8, 0.6, 0.5, 0.4, 0.3, 0.1]:
        r_all = reserved_cost_month * d
        hy = hybrid_cost_month * d + burst * burst_h_day * 30
        best = min([("全按量", ondemand_cost_month), ("全预留", r_all), ("混合", hy)], key=lambda x: x[1])
        print(f"    {d:<8.1f}{ondemand_cost_month:>8.0f}  {r_all:>8.0f}  {hy:>8.0f}  "
              f"{best[0]}（{best[1]:.0f}）")

    # ---- 3. SCF 什么时候比常驻便宜 ----
    print()
    print("[3] SCF vs 常驻：按 GB-秒计费，只在调用稀疏时赢")
    print("    平衡调用次数 N* = 常驻月成本 / (单价_GBs × 内存GB × 单次耗时s)")
    print("    以 fn-adapt 为例（512MB、平均 300ms、常驻一台约等于 1 台中配 CVM）：")
    mem_gb, dur_s = 0.5, 0.3
    print(f"    {'常驻月成本/单价_GBs':<22}{'平衡月调用次数':<16}含义")
    for ratio in [20_000, 50_000, 100_000]:
        n = ratio / (mem_gb * dur_s)
        print(f"    {ratio:<22}{n:>12,.0f} 次   超过这个量就该搬回常驻")
    print("    → 对账是「每天几次、每次几万事件」的批任务，SCF 合适；")
    print("      报告查询是「全天持续」的同步接口，常驻 + 预置并发更省也更稳。")

    out = Path(__file__).resolve().parent.parent / "evidence" / "cost_bep.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({
        "base_machines": base, "burst_machines": burst, "burst_hours_per_day": burst_h_day,
        "machine_hours_per_month": {"all_ondemand": ondemand_cost_month,
                                    "all_reserved": reserved_cost_month,
                                    "hybrid_baseline": hybrid_cost_month},
        "hybrid_breakeven_discount": round(duty, 4),
        "note": "单价未写死：结论只依赖折扣比与利用率，代控制台实价即成立",
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print()
    print(f"[out] {out.relative_to(out.parents[1])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "arch/topology.yaml"))
