#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CKafka 事件驱动对账仿真：分区键不是性能参数，是正确性参数。

业务背景（就是 merchant-truthkit 的真问题）：
  订单事件 at-least-once 投递 → 会重复；跨分区并行消费 → 会乱序。
  而这条链路的输出是给商家看的 GMV，错一位就是口径事故。

两级防线分别仿真：
  第 1 级  去重键（event_id）—— 把重投吃掉
  第 2 级  保序键（partition key）—— 决定同一订单的事件会不会被并行打散
三种分区键 × 两种排序策略，跑同一批事件，算终态正确率、状态回退、倾斜代价。
固定 seed，数字可复算。

用法：python3 -B sim/eda.py
"""
import hashlib
import json
import random
from pathlib import Path

SEED = 20261216
N_ORDERS = 12000
N_SHOPS = 300
TOP_SHOP_SHARE = 0.35
REFUND_RATE = 0.15
DUP_RATE = 0.02
PARTITIONS = 6
CONSUMERS = 12           # 故意多配，用来验证"并行度上限 = 分区数"
PER_CONSUMER_EPS = 2000  # 单消费者每秒事件数


def build_stream(rnd):
    """按到达顺序生成事件流；重投事件插在原始事件之后的随机位置（事件时间不变）。"""
    stream, truth = [], {}
    for i in range(N_ORDERS):
        oid = f"SO2026119{i:05d}"
        shop = "S-HOT" if rnd.random() < TOP_SHOP_SHARE else f"S{rnd.randrange(N_SHOPS):03d}"
        t0 = rnd.randrange(0, 3600)
        chain = ["created", "paid", "shipped", "settled"]
        if rnd.random() < REFUND_RATE:
            chain.append("refunded")
        for k, st in enumerate(chain):
            stream.append({"eid": f"{oid}-{k}", "oid": oid, "shop": shop,
                           "status": st, "ts": t0 + k * 20 + rnd.randrange(0, 5)})
        truth[oid] = chain[-1]
    stream.sort(key=lambda e: e["ts"])

    # at-least-once 重投：同一 eid、同一事件时间，只是晚到（只落在尾部区间）
    n_dup = int(len(stream) * DUP_RATE)
    tail_start = int(len(stream) * 0.8)
    tail = list(stream[tail_start:])
    for _ in range(n_dup):
        # 只重投"已经到过"的事件，落点必定在其原始位置之后
        d = dict(stream[rnd.randrange(tail_start)])
        tail.insert(rnd.randrange(1, len(tail) + 1), d)
    return stream[:tail_start] + tail, truth, n_dup


def part_of(key, n):
    return int(hashlib.md5(str(key).encode()).hexdigest()[:8], 16) % n


def simulate(stream, truth, key_mode, order_strategy):
    parts = [[] for _ in range(PARTITIONS)]
    for e in stream:
        key = e["eid"] if key_mode == "none" else (e["shop"] if key_mode == "shop" else e["oid"])
        parts[part_of(key, PARTITIONS)].append(e)

    sink, seen, regress, absorbed, writes = {}, set(), 0, 0, 0
    for p in parts:                       # 分区内串行；跨分区并行无顺序
        for e in p:
            if e["eid"] in seen:          # 第 1 级：去重键
                absorbed += 1
                continue
            seen.add(e["eid"])
            cur = sink.get(e["oid"])
            if cur and e["ts"] < cur[0]:
                regress += 1              # 旧事件后到
            if order_strategy == "max_ts":
                if cur is None or e["ts"] > cur[0]:
                    sink[e["oid"]] = (e["ts"], e["status"])
                    writes += 1
            else:                         # last_arrival：后到即覆盖
                sink[e["oid"]] = (e["ts"], e["status"])
                writes += 1

    wrong = sum(1 for oid, t in truth.items() if sink.get(oid, (0, None))[1] != t)
    sizes = [len(p) for p in parts]
    total = sum(sizes)
    ideal = total / PARTITIONS
    drain_s = max(sizes) / PER_CONSUMER_EPS
    ideal_s = total / (min(PARTITIONS, CONSUMERS) * PER_CONSUMER_EPS)
    return {
        "key": key_mode, "ordering": order_strategy,
        "wrong_orders": wrong, "wrong_pct": round(wrong / N_ORDERS * 100, 1),
        "regressions": regress, "dup_absorbed": absorbed, "sink_writes": writes,
        "max_partition_share_pct": round(max(sizes) / total * 100, 1),
        "skew_x": round(max(sizes) / ideal, 1),
        "parallel_limit": min(PARTITIONS, CONSUMERS),
        "drain_s": round(drain_s, 1), "ideal_s": round(ideal_s, 1),
        "drain_penalty_x": round(drain_s / ideal_s, 1),
    }


def main():
    rnd = random.Random(SEED)
    stream, truth, dup = build_stream(rnd)
    print(f"=== CKafka 对账仿真 · seed={SEED} ===")
    print(f"[数据] 订单 {N_ORDERS}｜事件 {len(stream)}（重投 {dup} 条 = {DUP_RATE:.0%}）"
          f"｜分区 {PARTITIONS}｜消费者 {CONSUMERS}｜单消费者 {PER_CONSUMER_EPS} events/s")
    print("[投递语义] at-least-once + 仅分区内有序 —— Kafka 能给的就这么多")
    print()

    rows = [simulate(stream, truth, km, os_)
            for km in ["none", "shop", "order"] for os_ in ["last_arrival", "max_ts"]]

    hdr = (f"{'分区键':<11}{'排序策略':<14}{'终态错单':>13}{'状态回退':>9}"
           f"{'重投吸收':>9}{'最热分区':>9}{'倾斜':>7}{'耗时':>7}{'vs理想':>7}")
    print(hdr)
    print("-" * 96)
    for r in rows:
        name = {"none": "无(轮询)", "shop": "shop_id", "order": "order_id"}[r["key"]]
        print(f"{name:<11}{r['ordering']:<14}{r['wrong_orders']:>7}({r['wrong_pct']:>4.1f}%)"
              f"{r['regressions']:>9}{r['dup_absorbed']:>9}"
              f"{r['max_partition_share_pct']:>8.1f}%{r['skew_x']:>6.1f}x"
              f"{r['drain_s']:>6.0f}s{r['drain_penalty_x']:>6.1f}x")

    g = {(r["key"], r["ordering"]): r for r in rows}
    ok, none_la, none_mt, shop = g[("order", "max_ts")], g[("none", "last_arrival")], g[("none", "max_ts")], g[("shop", "max_ts")]

    print()
    print(f"[结论 1] 不指定分区键：同一订单的事件散到 {PARTITIONS} 个分区并行处理，"
          f"终态错 {none_la['wrong_pct']}%（{none_la['wrong_orders']}/{N_ORDERS} 单）。"
          f"这不是性能问题，是口径事故。")
    print(f"[结论 2] 靠「取最大时间戳」能把终态错单压到 {none_mt['wrong_pct']}%，"
          f"但过程中仍发生 {none_mt['regressions']} 次状态回退——终态对了，"
          f"退款短信和库存回补早就按错状态发出去了。排序策略只能补终态，补不了副作用。")
    print(f"[结论 3] shop_id 和 order_id 下 last_arrival / max_ts 结果完全一致"
          f"（回退都是 {shop['regressions']}）——说明保序来自分区键，不来自排序策略。"
          f"排序策略是补丁，分区键才是设计。")
    print(f"[结论 4] shop_id 虽零错单，但最热分区占 {shop['max_partition_share_pct']}%"
          f"（{shop['skew_x']}x 平均），批处理耗时是理想的 {shop['drain_penalty_x']}x；"
          f"加消费者到 {CONSUMERS} 个也救不了——并行度上限 = 分区数 = {shop['parallel_limit']}。")
    print(f"[结论 5] order_id + max_ts：错单 {ok['wrong_orders']}、回退 {ok['regressions']}、"
          f"倾斜 {ok['skew_x']}x、耗时 {ok['drain_s']:.0f}s（理想 {ok['ideal_s']:.0f}s）——"
          f"正确性与均衡性同时达标的唯一组合。")

    out = Path(__file__).resolve().parent.parent / "evidence" / "eda_sim.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({
        "seed": SEED, "orders": N_ORDERS, "events": len(stream), "dups": dup,
        "partitions": PARTITIONS, "consumers": CONSUMERS,
        "per_consumer_eps": PER_CONSUMER_EPS, "rows": rows}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"[out] {out.relative_to(out.parents[1])}")
    return 0 if ok["wrong_orders"] == 0 and ok["regressions"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
