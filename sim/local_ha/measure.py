#!/usr/bin/env python3
"""本地同构 HA 演练：haproxy 健康检查摘除窗口实测，对应 HA-08。

要点一：haproxy 的 status 字段在 fall / rise 过程中会显示**剩余**健康次数（倒计数），
    UP -> UP 2/3 -> UP 1/3 -> DOWN          （fall 3，标签仍是 UP 直到翻面）
    DOWN -> DOWN 1/2 -> UP                  （rise 2，标签仍是 DOWN 直到翻面）
所以"开始异常"（第一个不等于 UP 的样本）和"完全摘除"（状态变成 DOWN）
是两个不同时刻，两者之差才是真正的摘除窗口。

要点二（本脚本的第二条腿）：摘除窗口不是一个数，它跟**故障形态**绑定。
同样是 `inter 5s fall 3`，后端怎么坏决定了每次检查花多久：

    rst   后端进程退出 / 端口关闭  → 检查立刻收到 RST，毫秒级判失败
          窗口 ≈ (fall - 1) × inter            ≈ 10~15s
    drop  断电 / 网络黑洞 / 内核 hang → 检查连得上但没回应，要等满 timeout check 5s
          窗口 ≈ fall × (inter + timeout_check) ≈ 25~30s

`fall 3` 一个字没改，代价翻倍。真实 AZ 故障绝大多数是 drop 形态，不是 rst。

用法:
    python3 sim/local_ha/measure.py                 # 两种形态都跑，对着看
    python3 sim/local_ha/measure.py --mode drop     # 只跑黑洞
    python3 sim/local_ha/measure.py --keep          # 跑完不清理

退出码 0 = 每种形态的完全摘除时间都落在各自预期区间内
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
COMPOSE = ["docker", "compose", "-f", os.path.join(HERE, "docker-compose.yml")]
STATS = "http://127.0.0.1:8404/stats;csv"
VIP = "http://127.0.0.1:8443/"
TARGET = "app-a1"
INTER, FALL, RISE, TIMEOUT_CHECK = 5, 3, 2, 5

MODES = {
    "rst": {
        "title": "RST（后端进程退出，端口关闭）",
        "how": "docker compose stop app-a1 —— 端口关掉，检查立刻 Connection refused",
        "expect": (8, 22),
        "expect_text": "≈ (fall-1) × inter = 10~15s",
    },
    "drop": {
        "title": "黑洞（进程冻住，TCP 连得上但永不回应）",
        "how": "docker compose pause app-a1 —— 握手由内核完成，GET 没有回应，等满 timeout check",
        "expect": (20, 42),
        "expect_text": "≈ fall × (inter + timeout check) = 3 × 10 = 30s",
    },
}


def sh(*args, check=True):
    p = subprocess.run(COMPOSE + list(args), capture_output=True, text=True)
    if check and p.returncode != 0:
        raise SystemExit("命令失败: docker compose %s\n%s\n%s"
                         % (" ".join(args), p.stdout.strip(), p.stderr.strip()))
    return p


def statuses():
    with urllib.request.urlopen(STATS, timeout=3) as r:
        text = r.read().decode()
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return {}
    head = [h.strip().lstrip("#").strip() for h in lines[0].split(",")]
    out = {}
    for row in csv.DictReader(lines[1:], fieldnames=head):
        if row.get("pxname") != "apps":
            continue
        name = row.get("svname", "")
        if name in ("FRONTEND", "BACKEND"):
            continue
        out[name] = row.get("status", "")
    return out


def wait_all_up(timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st = statuses()
        except Exception:
            st = {}
        if st and all(v == "UP" for v in st.values()):
            return st
        time.sleep(1)
    raise SystemExit("后端没有全部 UP，当前状态: %s" % statuses())


def wait_all_healthy(timeout=90):
    """恢复后必须等满 rise 次成功、全链路回到 UP，才能开下一场。"""
    return wait_all_up(timeout=timeout)


def watch(target_state, timeout):
    """轮询到目标状态，返回 (是否达成, 状态时间线, 目标耗时)。"""
    t0 = time.time()
    timeline = []
    hit = None
    while time.time() - t0 < timeout:
        try:
            st = statuses().get(TARGET, "")
        except Exception:
            st = ""
        el = round(time.time() - t0, 1)
        if not timeline or timeline[-1][1] != st:
            timeline.append((el, st))
        if st == target_state:
            hit = el
            break
        time.sleep(0.2)
    return (hit is not None), timeline, hit


def first_matching(timeline, pred):
    for el, st in timeline:
        if pred(st):
            return el
    return None


def break_target(mode):
    if mode == "rst":
        sh("stop", TARGET)
    else:
        sh("pause", TARGET)


def heal_target(mode):
    if mode == "rst":
        sh("start", TARGET)
    else:
        sh("unpause", TARGET)


class Load(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.stop_flag = False
        self.total = 0
        self.fail = 0
        self.max_ms = 0.0
        self.lat = []

    def run(self):
        while not self.stop_flag:
            t0 = time.time()
            try:
                with urllib.request.urlopen(VIP, timeout=2) as r:
                    r.read()
                    ok = 200 <= r.status < 300
            except Exception:
                ok = False
            ms = (time.time() - t0) * 1000
            self.total += 1
            self.lat.append(ms)
            if not ok:
                self.fail += 1
            if ms > self.max_ms:
                self.max_ms = ms

    def summary(self):
        lat = sorted(self.lat) or [0.0]
        p50 = lat[len(lat) // 2]
        # 客户端超时设成 2s，所以这里数的是"撞到超时墙"的请求，不是真实挂多久
        slow = sum(1 for x in self.lat if x >= 1900)
        return {
            "requests": self.total,
            "failures": self.fail,
            "fail_pct": round(100.0 * self.fail / max(self.total, 1), 2),
            "max_ms": round(self.max_ms, 0),
            "p50_ms": round(p50, 0),
            "client_timeout_hits": slow,
        }


def dump(timeline):
    for el, st in timeline:
        print("    %6.1fs  %s" % (el, st))


def run_case(mode):
    spec = MODES[mode]
    print("\n" + "=" * 58)
    print("故障形态 %s：%s" % (mode.upper(), spec["title"]))
    print("制造方式：%s" % spec["how"])
    wait_all_healthy()
    print("全部后端 UP，开始施压…")

    load = Load()
    load.start()
    time.sleep(2)

    print("触发故障 →")
    try:
        break_target(mode)
        hit, tl_down, t_down = watch("DOWN", timeout=90)
        time.sleep(2)
        load.stop_flag = True
        load.join(timeout=5)
        client = load.summary()
    finally:
        # 不管中途出什么事，都必须把它救回来，否则下一场从"已经坏了"的状态开始
        load.stop_flag = True
        try:
            heal_target(mode)
        except SystemExit:
            pass

    print("恢复 →")
    _, tl_up, t_up = watch("UP", timeout=90)

    first_fail = first_matching(tl_down, lambda s: s != "UP")
    first_ok = first_matching(tl_up, lambda s: s != "DOWN")
    window = (t_down - first_fail) if (t_down is not None and first_fail is not None) else None

    print("\n降级时间线")
    dump(tl_down)
    print("恢复时间线")
    dump(tl_up)
    print("")
    print("-" * 58)
    print("开始异常    : %s（第一次检查失败，状态变成 UP %d/%d）" % (first_fail, FALL - 1, FALL))
    print("完全摘除    : %s（%d 次连续失败，本形态期望 %s）" % (t_down, FALL, spec["expect_text"]))
    print("摘除窗口    : %s（两者之差 = 用户暴露在故障下的时长）" % window)
    print("首次转好    : %s（状态变成 DOWN 1/%d）" % (first_ok, RISE))
    print("完全恢复    : %s（%d 次连续成功，期望 %ds）" % (t_up, RISE, INTER * RISE))
    print("客户端      : %d 次请求，失败 %d 次（%.2f%%），p50 %.0f ms，最大 %.0f ms"
          % (client["requests"], client["failures"], client["fail_pct"],
             client["p50_ms"], client["max_ms"]))
    if mode == "drop":
        print("             其中 %d 次撞满客户端 2s 超时墙 —— 请求发出去了，没有回应，"
              "retries/redispatch 救不了" % client["client_timeout_hits"])

    lo, hi = spec["expect"]
    ok = t_down is not None and lo <= t_down <= hi
    print("判定        : %s（期望 %d~%ds）" % ("PASS" if ok else "FAIL", lo, hi))

    return {
        "mode": mode,
        "title": spec["title"],
        "how": spec["how"],
        "start_abnormal_s": first_fail,
        "removed_s": t_down,
        "window_s": round(window, 1) if window is not None else None,
        "first_ok_s": first_ok,
        "restored_s": t_up,
        "expect_s": [lo, hi],
        "pass": bool(ok),
        "client": client,
        "timeline_down": tl_down,
        "timeline_up": tl_up,
    }


def save(results, keep):
    path = os.path.join(ROOT, "evidence", "local_ha.json")
    old = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}
    merged = dict(old)
    merged["scenario"] = "local_ha_haproxy"
    merged["kind"] = "同构替代，非腾讯云 CLB 实测（内网 CLB 需账户余额）"
    merged["run_at"] = datetime.now(timezone.utc).astimezone().date().isoformat()
    modes = dict(old.get("modes") or {})
    for r in results:
        modes[r["mode"]] = r
    merged["modes"] = modes
    if "rst" in modes:
        # 兼容旧字段：早期只跑过 rst，外部脚本可能还在读顶层
        r = modes["rst"]
        merged["window_s"] = r["window_s"]
        merged["start_abnormal_s"] = r["start_abnormal_s"]
        merged["removed_s"] = r["removed_s"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    print("\n证据已写入 %s" % os.path.relpath(path, ROOT))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["rst", "drop", "both"], default="both")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    modes = ["rst", "drop"] if args.mode == "both" else [args.mode]

    print("启动 haproxy + 4 个后端（az-a 两台 / az-b 两台）…")
    sh("up", "-d", "--wait", "--wait-timeout", "120")
    st = wait_all_up()
    print("全部后端 UP:", st)

    results = []
    try:
        for m in modes:
            results.append(run_case(m))
    finally:
        if not args.keep:
            print("\n清理容器…")
            sh("down", "-v", check=False)

    if len(results) > 1:
        print("\n" + "=" * 58)
        print("%-12s %10s %10s %10s %10s" % ("故障形态", "摘除窗口", "完全摘除", "失败率", "最大延迟"))
        for r in results:
            print("%-12s %9ss %9ss %9s%% %8sms"
                  % (r["mode"], r["window_s"], r["removed_s"],
                     r["client"]["fail_pct"], r["client"]["max_ms"]))
        r, d = results[0], results[1]
        if r["window_s"] and d["window_s"]:
            print("\n同一个 fall 3，换个坏法，窗口 %.1fs → %.1fs（×%.1f）"
                  % (r["window_s"], d["window_s"], d["window_s"] / r["window_s"]))
            print("真实 AZ 故障绝大多数是 drop 形态。所以 RTO 不能写成一个数，")
            print("要写成「在某故障形态下」——这是本地实验给出的、设计阶段拿不到的东西。")

    save(results, args.keep)
    return 0 if all(r["pass"] for r in results) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n被中断。清理：docker compose -f sim/local_ha/docker-compose.yml down -v")
        sys.exit(130)
