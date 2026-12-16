#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多可用区故障演练：在不开真资源的前提下，把"掉一个可用区"这件事算清楚。

它回答 TCCP 高可用设计里最容易被含糊过去的三件事：
  1) 掉一个 AZ，剩余容量还接不接得住峰值？
  2) 从"开始掉"到"流量摘干净"这段窗口，会烧掉多少可用性预算？
  3) 靠客户端重试兜底，会不会把剩下的 AZ 一起压垮（重试风暴）？

模型的三个关键取值全部来自 sim/local_ha/ 的实测，不是拍脑袋：
  · 摘除窗口 = (fall-1) × (inter + 单次检查耗时)，单次检查耗时由故障形态决定
  · L3 连不上（停容器）: 14.0s｜L7 冻住（pause）: 20.1s｜相位抖动上限 30s
  · 重试只在"连接阶段失败"时有用；请求已发出后撞黑洞，重试救不了，只放大流量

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


def dwidth(s):
    return sum(2 if ord(c) > 0x2E80 else 1 for c in s)


def pad(s, n, align="<"):
    gap = max(0, n - dwidth(str(s)))
    return (str(s) + " " * gap) if align == "<" else (" " * gap + str(s))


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
    inter = hc["interval_s"]
    fall = hc["unhealthy_threshold"]
    t_conn = hc["timeout_s"]
    t_check = hc.get("timeout_check_s", hc["timeout_s"])

    # 摘除窗口：设计里写的是 "5s × 3 = 15s"，两处都不对——
    # 首次失败已经把标签从 UP 翻走了，所以只剩 fall-1 次；而每次检查不是瞬时完成。
    w_l3 = (fall - 1) * (inter + t_conn)     # 连不上：等满 connect timeout
    w_l7 = (fall - 1) * (inter + t_check)    # 连得上不回应：等满 check timeout
    w_tail = fall * (inter + t_check)        # 相位抖动上限（最坏情况）

    scenarios = [
        {"key": "s1", "name": "S1 被动健康检查（现状配置）", "azs": n_az,
         "window": w_l7, "retry": 0, "mode": "l7", "adopted": True,
         "note": f"HC {inter}s×{fall}，L7 形态 {w_l7}s"},
        {"key": "s2_l7", "name": "S2 S1 + 客户端重试 1 次", "azs": n_az,
         "window": w_l7, "retry": 1, "mode": "l7",
         "note": "黑洞下重试救不了已发出的请求"},
        {"key": "s2_l3", "name": "S2' 同上，但故障是连不上（L3）", "azs": n_az,
         "window": w_l3, "retry": 1, "mode": "l3",
         "note": f"L3 形态 {w_l3}s，重试这时才有效"},
        {"key": "s3", "name": "S3 S2 + 主动摘除（先摘流量再关机）", "azs": n_az,
         "window": 2, "retry": 1, "mode": "l3", "adopted": True,
         "note": "演练/变更时先 deregister，检测窗口压到 2s"},
        {"key": "s4", "name": "S4 重试 2 次（想更快兜住）", "azs": n_az,
         "window": 2, "retry": 2, "mode": "l3",
         "note": "看会不会压垮剩余 AZ"},
        {"key": "s5", "name": "S5 单可用区（变异设计）", "azs": 1,
         "window": slo["rto_minutes"] * 60, "retry": 0, "mode": "l3",
         "note": "AZ 掉了只能等人工恢复"},
    ]

    rows = []
    for s in scenarios:
        n = s["azs"]
        if n == 1:
            err, load = 1.0, 0.0
        elif s["mode"] == "l7":
            # 请求已经发出去了：重试只会"超时后再发一次"，用户端早就是 30s+，等同失败。
            # 所以错误率恒为 1/n，重试次数不改变它，只改变流量。
            err = 1.0 / n
            load = peak * (n - 1) / n + peak * (1.0 / n) * s["retry"]
        else:
            # 连接阶段失败：重试能换到另一个后端，这才是"重试换成功率"
            err = (1.0 / n) ** (s["retry"] + 1)
            load = peak * (n - 1) / n + peak * (1.0 / n) * s["retry"]
        equiv_outage_s = s["window"] * err
        burn_pct = equiv_outage_s / budget_s * 100
        util = load / remain if remain else float("inf")
        if burn_pct > 100:
            verdict = "超预算"
        elif util > 1.0:
            verdict = "重试风暴"
        elif s["mode"] == "l7" and s["retry"] > 0:
            verdict = "重试无效"
        else:
            verdict = "PASS"
        rows.append({
            "key": s["key"], "scenario": s["name"], "note": s["note"],
            "failure_mode": s["mode"], "retry": s["retry"],
            "window_s": s["window"],
            "error_rate_pct": round(err * 100, 1),
            "equiv_outage_s": round(equiv_outage_s, 1),
            "budget_burn_pct": round(burn_pct, 2),
            "failovers_per_month": int(budget_s // equiv_outage_s) if equiv_outage_s > 0 else 9999,
            "healthy_az_load_qps": round(load, 0),
            "healthy_az_util_pct": round(util * 100, 0),
            "verdict": verdict,
        })

    r = {x["key"]: x for x in rows}

    print(f"=== 故障演练 · 目标可用性 {av}% · 月度预算 {budget_s:.0f}s "
          f"({budget_s/60:.1f}min) ===")
    print(f"[容量] 总 {total} qps｜掉 {lost_az}（占总容量 {share_lost:.0%}）后剩 {remain} qps"
          f"｜峰值 {peak} qps｜余量 {headroom:+.1%}")
    if headroom < 0:
        print("[!] 单 AZ 故障后容量不足峰值——故障即过载，这是设计缺陷不是运气问题")
    print(f"[窗口] 公式 (fall-1)×(inter+单次检查耗时)：L3 连不上 {w_l3}s｜L7 冻住 {w_l7}s"
          f"｜最坏 {w_tail}s（设计文档写的 {inter * fall}s 两边都不准）")
    print()
    cols = [("场景", 34, "<"), ("形态", 5, ">"), ("窗口", 7, ">"), ("错误率", 8, ">"),
            ("等效宕机", 10, ">"), ("预算占用", 10, ">"), ("可承受/月", 10, ">"),
            ("健康AZ负载", 12, ">"), ("结论", 10, ">")]
    hdr = "".join(pad(c, w, a) for c, w, a in cols)
    print(hdr)
    print("-" * dwidth(hdr))
    for x in rows:
        cells = [x["scenario"], x["failure_mode"], f"{x['window_s']}s",
                 f"{x['error_rate_pct']:.1f}%", f"{x['equiv_outage_s']:.1f}s",
                 f"{x['budget_burn_pct']:.2f}%", str(x["failovers_per_month"]),
                 f"{x['healthy_az_load_qps']:.0f}qps/{x['healthy_az_util_pct']:.0f}%",
                 x["verdict"]]
        print("".join(pad(v, w, a) for v, (_, w, a) in zip(cells, cols)))

    print()
    print(f"[结论 1] N-1 余量只有 {headroom:.1%}。重试 {r['s4']['retry']} 次会把健康 AZ 打到 "
          f"{r['s4']['healthy_az_util_pct']:.0f}% 负载 → 重试风暴，雪上加霜。")
    print(f"[结论 2] 摘除窗口从 {w_l7}s（被动，L7 形态）压到 2s（主动摘除），单次故障预算占用 "
          f"{r['s1']['budget_burn_pct']:.2f}% → {r['s3']['budget_burn_pct']:.2f}%。"
          f"窗口是唯一能靠工程压缩的那一段。")
    print(f"[结论 3] 同一个重试，好坏取决于故障形态：L3 连不上时错误率 1/{n_az} → "
          f"{r['s2_l3']['error_rate_pct']:.0f}%（重试有效）；L7 冻住时 "
          f"{r['s1']['error_rate_pct']:.0f}% → {r['s2_l7']['error_rate_pct']:.0f}%（无效），"
          f"流量却照样放大到 {r['s2_l7']['healthy_az_util_pct']:.0f}%。")
    print(f"[结论 4] 单可用区设计一次 AZ 故障消耗 {r['s5']['budget_burn_pct']:.0f}% 月度预算，"
          f"可用性不达标是必然。")
    print(f"[结论 5] 客户端真实等待时间可能超过摘除窗口：L7 形态下请求已发出、只能等满 "
          f"timeout server，用户端的观感比 {w_l7}s 的窗口更差。")

    ev = Path(__file__).resolve().parent.parent / "evidence" / "failover_sim.json"
    ev.parent.mkdir(exist_ok=True)
    ev.write_text(json.dumps({
        "target_availability_pct": av, "budget_s": round(budget_s, 1),
        "capacity": {"total_qps": total, "lost_az": lost_az, "remain_qps": remain,
                     "peak_qps": peak, "headroom_pct": round(headroom * 100, 1)},
        "windows": {"l3_s": w_l3, "l7_s": w_l7, "worst_s": w_tail,
                    "design_believed_s": inter * fall},
        "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[out] {ev.relative_to(ev.parents[1])}")
    # 闸门只看真正落进设计的场景（S1 被动检查 + S3 主动摘除）。
    # S2/S4/S5 是对比与反例：它们"不行"恰恰是设计要表达的东西，不该让 CI 红。
    adopted = [x for x, s in zip(rows, scenarios) if s.get("adopted")]
    return 0 if all(x["verdict"] == "PASS" for x in adopted) else 1


if __name__ == "__main__":
    sys.exit(run(load(sys.argv[1] if len(sys.argv) > 1 else "arch/topology.yaml")))
