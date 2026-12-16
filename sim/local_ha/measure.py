#!/usr/bin/env python3
"""本地同构 HA 演练：haproxy 健康检查摘除窗口实测，对应 HA-08。

要点一：haproxy 的 status 字段在 fall / rise 过程中会显示**剩余**健康次数（倒计数），
    UP -> UP 2/3 -> UP 1/3 -> DOWN          （fall 3，标签仍是 UP 直到翻面）
    DOWN -> DOWN 1/2 -> UP                  （rise 2，标签仍是 DOWN 直到翻面）
所以"开始异常"（第一个不等于 UP 的样本）和"完全摘除"（状态变成 DOWN）
是两个不同时刻，两者之差才是真正的摘除窗口。

要点二（本脚本的第二条腿）：摘除窗口不是一个数，它跟**故障形态**绑定。
同样是 `inter 5s fall 3`，后端怎么坏决定了每次检查花多久，实测三档：

    rst   端口关闭（nginx 退出、容器活着）→ 检查立刻收到 RST，毫秒级判失败
          实测窗口 ≈ 10s = (fall-1) × inter
    stop  容器停掉（veth 摘除、IP 不可达）→ SYN 没人应答，等满 timeout connect 2s
          实测窗口 ≈ 14s = (fall-1) × (inter + 2)
    drop  进程冻住（TCP 通、HTTP 不回应）→ 等满 timeout check 5s
          实测窗口 ≈ 20s = (fall-1) × (inter + 5)

`fall 3` 一个字没改，窗口差一倍。真实 AZ 故障绝大多数是 drop 形态，不是 rst。

用法:
    python3 sim/local_ha/measure.py                 # 三种形态全跑（默认 all）
    python3 sim/local_ha/measure.py --mode drop     # 只跑某一种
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
CLIENT_TIMEOUT = 2.0   # 客户端单次请求超时，--client-timeout 可改
CLIENTS = 1            # 并发客户端数，--clients 可改

MODES = {
    "rst": {
        "title": "RST（进程退出、端口关闭，容器还活着）",
        "how": "docker compose exec app-a1 nginx -s stop —— 监听 socket 关闭，SYN 收到 RST",
        "per_check": 0,     # 立即 ECONNREFUSED，几乎不花时间
        # 窗口 = (3-1) × (5+0) = 10s，相位抖动只影响"从破坏到第一次发现"（0~5s），
        # 所以「完全摘除」落在 10~15s，比另两档更紧
        "expect": (9, 16),
    },
    "stop": {
        "title": "L3 黑洞（容器停掉，IP 不可达）",
        "how": "docker compose stop app-a1 —— 容器退出，veth 摘除，SYN 没有回应，撞 timeout connect",
        "per_check": 2,     # timeout connect 2s
        "expect": (12, 22),
    },
    "drop": {
        "title": "L7 黑洞（进程冻住，TCP 连得上但永不回应）",
        "how": "docker compose pause app-a1 —— 握手由内核完成，GET 没有回应，撞 timeout check",
        "per_check": 5,     # timeout check 5s
        "expect": (18, 32),
    },
}
ALIAS = {}   # rst 曾经是 stop 的旧名，现在它有自己的形态了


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


def watch(target_state, timeout, t0=None):
    """轮询到目标状态，返回 (是否达成, 状态时间线, 目标耗时)。

    t0 可以指定，让"注入故障"和"开始观测"共用同一个时钟。否则注入命令本身的耗时
    （`docker compose stop` 要发 SIGTERM、等容器退出，约 1s）会把窗口吃掉：
    观测一开始状态就已经是 `UP 2/3`，"开始异常"被截到 0.0，窗口量成 13.2 而不是 14.0。
    """
    t0 = t0 or time.time()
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


def break_async(mode):
    """在后台线程里注入故障，让观测能从注入的第一毫秒就开始。

    为什么必须并行：`docker compose stop` 自己要约 1 秒（发 SIGTERM、等容器退出）。
    串行执行的话，观测开始时状态已经是 `UP 2/3` —— 第一次失败的那 7 秒被整个吃掉，
    窗口会量成 13.2s 而不是 14.0s。这就是"量具比被量对象还慢"。
    """
    box = {}

    def run():
        try:
            break_target(mode)
        except BaseException as e:      # noqa: BLE001
            box["err"] = e

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, box


def break_target(mode):
    """三种坏法，正好覆盖"检查要花多久才算失败"的三档。"""
    if mode == "rst":
        # 容器不动，只把 nginx 停掉：端口关闭 -> SYN 得 RST -> 检查毫秒级失败
        sh("exec", "-T", TARGET, "nginx", "-s", "stop")
    elif mode == "stop":
        # 容器退出：veth 摘除、IP 不可达 -> SYN 没人应答 -> 撞 timeout connect
        sh("stop", TARGET)
    else:
        # 进程冻住：内核代为握手 -> 连得上但不回应 -> 撞 timeout check
        sh("pause", TARGET)


def heal_target(mode):
    if mode == "rst":
        # 不能 restart 容器：容器一换 IP，haproxy 里那条 server 行就指向旧 IP 了。
        # 所以只在容器内部把 nginx 拉起来（daemon 模式，默认就是）。
        sh("exec", "-T", "-d", TARGET, "nginx")
    elif mode == "stop":
        sh("start", TARGET)
    else:
        sh("unpause", TARGET)


class Load:
    """并发压测端：N 个线程各自串行打 VIP，模拟 N 个并发用户。

    为什么必须并发：单线程一次只有一个 in-flight 请求，那个请求挂住的时候，
    没有别的请求能同时挂。于是"25% 的请求挂 30 秒"会被压缩成"整段时间里只挂了 1 个"，
    失败率看上去只有 0.3%，而真实用户是各自挂住。并发度不够，量出来的就是压测端的形状，
    不是系统的形状。
    """

    def __init__(self, timeout_s=2.0, clients=1):
        self.timeout_s = timeout_s
        self.clients = clients
        self.stop_flag = False
        self.lock = threading.Lock()
        self.lat = []
        self.total = 0
        self.fail = 0
        self.threads = []
        self.hangs = []      # (相对起始时刻, 耗时ms)：挂住是从第几秒开始的
        self.times = []      # 每个请求的发出时刻（相对起始）
        self.sec = {}        # 逐秒完成数：i 秒这一秒做完了几个请求
        self.t_fault = None  # 故障触发时刻（相对起始）
        self.t_start = None
        self.t_stop = None

    def _worker(self):
        while not self.stop_flag:
            t0 = time.time()
            try:
                with urllib.request.urlopen(VIP, timeout=self.timeout_s) as r:
                    r.read()
                    ok = 200 <= r.status < 300
            except Exception:
                ok = False
            ms = (time.time() - t0) * 1000
            with self.lock:
                self.total += 1
                self.lat.append(ms)
                t_rel = t0 - (self.t_start or t0)
                self.times.append(t_rel)
                si = int(t_rel)
                self.sec[si] = self.sec.get(si, 0) + 1
                if not ok:
                    self.fail += 1
                if ms >= 25000:
                    self.hangs.append((round(t0 - (self.t_start or t0), 1), round(ms)))

    def start(self):
        self.t_start = time.time()
        for _ in range(self.clients):
            t = threading.Thread(target=self._worker, daemon=True)
            t.start()
            self.threads.append(t)

    def rps_window(self, seconds=3):
        """最近 N 个完整秒的**中位数** rps。

        为什么不用均值：压测端刚起来那几秒波动极大（线程池、DNS、连接建立），
        实测见过 1805 → 558 → 653 → 1158 → 542 这种序列。用 3 秒均值当基线，
        一旦窗口压在低点，"故障后稳态占基线"会算出 241% 这种不可能的数。
        中位数容得下个别坏秒。
        """
        with self.lock:
            if not self.sec:
                return 0.0
            done = int(time.time() - (self.t_start or time.time()))  # 当前未走完，剔掉
            idx = [i for i in sorted(self.sec) if i < done][-seconds:]
            vals = [self.sec[i] for i in idx] or [0]
        vals.sort()
        mid = len(vals) // 2
        med = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0
        return float(med)

    def mark_fault(self):
        with self.lock:
            self.t_fault = time.time() - (self.t_start or time.time())

    def stop(self):
        self.stop_flag = True
        self.t_stop = time.time()
        # 挂住的请求要等它自己超时，但最多等这么久，别把整场拖死
        deadline = time.time() + min(self.timeout_s + 5, 40)
        for t in self.threads:
            t.join(timeout=max(0.1, deadline - time.time()))

    def summary(self):
        with self.lock:
            lat = sorted(self.lat) or [0.0]
            total, fail = self.total, self.fail
        elapsed = (self.t_stop or time.time()) - (self.t_start or time.time())
        p50 = lat[len(lat) // 2]
        p95 = lat[int(len(lat) * 0.95)] if len(lat) > 1 else lat[0]
        slow = sum(1 for x in lat if x >= self.timeout_s * 1000 * 0.95)
        with self.lock:
            times, tf = list(self.times), self.t_fault
        per_sec = [0] * (int(elapsed) + 1)
        for t in times:
            i = int(t)
            if 0 <= i < len(per_sec):
                per_sec[i] += 1
        # 故障后稳态：只看 t >= 故障触发 + 3s（跳过刚踩雷那一下）到压测端排空
        # 形状：故障后是"悬崖"（连续归零）还是"锯齿"（零/活交替）
        shape, zero_runs, zero_max = None, 0, 0
        if tf is not None:
            seg = per_sec[int(tf):]
            cur = 0
            for v in seg:
                if v == 0:
                    cur += 1
                    zero_max = max(zero_max, cur)
                else:
                    if cur:
                        zero_runs += 1
                    cur = 0
            if cur:
                zero_runs += 1
            if zero_max >= 10:
                shape = "悬崖"
            elif zero_max >= 1:
                shape = "锯齿"
        post_fault_rps = None
        if tf is not None and elapsed - (tf + 3.0) > 1:
            n = sum(1 for t in times if t >= tf + 3.0)
            post_fault_rps = round(n / (elapsed - (tf + 3.0)), 1)
        hung = sum(1 for x in lat if x >= 25000)
        return {
            "clients": self.clients,
            "requests": total,
            "failures": fail,
            "fail_pct": round(100.0 * fail / max(total, 1), 2),
            "rps": round(total / elapsed, 1) if elapsed > 0 else None,
            "max_ms": round(lat[-1], 0),
            "p50_ms": round(p50, 0),
            "p95_ms": round(p95, 0),
            "client_timeout_hits": slow,
            "hung_over_25s": hung,
            "hangs": sorted(self.hangs)[:40],
            "per_sec_rps": per_sec,
            "shape": shape,
            "zero_max_s": zero_max,
            "zero_runs": zero_runs,
            "post_fault_rps": post_fault_rps,
            "t_fault_s": None if self.t_fault is None else round(self.t_fault, 1),
            "client_timeout_s": self.timeout_s,
            "elapsed_s": round(elapsed, 1),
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

    load = Load(timeout_s=CLIENT_TIMEOUT, clients=CLIENTS)
    load.start()
    # 预热 6 秒。基线必须在稳态里取：刚起来那几秒线程池、DNS、建连都没热，
    # 逐秒能抖到 550~2200，实测因此算出过"稳态是基线的 241%"这种假数。
    time.sleep(6)
    base_rps = load.rps_window(3)
    print("健康基线：%d 并发，%.0f rps（预热 6s 后，取 3 秒中位数）" % (CLIENTS, base_rps))

    print("触发故障 →")
    try:
        # 注入与观测并行：注入命令自己要约 1s，串行会把第一个检查周期吃掉
        t_break = time.time()
        th, box = break_async(mode)
        load.mark_fault()          # 故障起点就是注入起点，别等摘除完
        hit, tl_down, t_down = watch("DOWN", timeout=90, t0=t_break)
        th.join(timeout=30)
        if "err" in box:
            raise box["err"]
        time.sleep(2)
        load.stop()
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
    period = INTER + spec["per_check"]
    print("开始异常    : %s（第一次检查失败，状态变成 UP %d/%d）" % (first_fail, FALL - 1, FALL))
    how_fail = {"rst": "立即 ECONNREFUSED，几乎不等待",
                "stop": "等满 timeout connect",
                "drop": "等满 timeout check"}[mode]
    print("单次检查耗时: %ds（%s）→ 实际检查周期 %.0fs（= inter 5s + 该耗时）"
          % (spec["per_check"], how_fail, period))
    print("完全摘除    : %s（%d 次连续失败，期望 (fall-1)×周期 = %.0fs，加相位抖动上限 %.0fs）"
          % (t_down, FALL, (FALL - 1) * period, FALL * period))
    print("摘除窗口    : %s（两者之差 = 用户暴露在故障下的时长）" % window)
    print("首次转好    : %s（状态变成 DOWN 1/%d）" % (first_ok, RISE))
    print("完全恢复    : %s（%d 次连续成功，期望 %ds）" % (t_up, RISE, INTER * RISE))
    print("客户端      : %d 个并发，%d 次请求（%.1f rps，基线 %.0f rps 的 %.0f%%），失败 %d 次（%.2f%%）"
          % (client["clients"], client["requests"], client["rps"] or 0,
             base_rps, 100.0 * (client["rps"] or 0) / max(base_rps, 1),
             client["failures"], client["fail_pct"]))
    print("              延迟 p50 %.0f ms / p95 %.0f ms / 最大 %.0f ms"
          % (client["p50_ms"], client["p95_ms"], client["max_ms"]))
    if client["hung_over_25s"]:
        hs = [h[0] for h in client["hangs"]]
        print("              其中 %d 次挂满 25s 以上（第 %.1fs ~ %.1fs 之间发出，"
              "≈ 并发数 %d）" % (client["hung_over_25s"], min(hs), max(hs), client["clients"]))
        print("              请求已经发出去了，retries/redispatch 对已发出的请求无效")
    ps = client.get("per_sec_rps") or []
    if ps:
        print("              逐秒 rps（故障在第 %.1fs 触发）：" % (client["t_fault_s"] or 0))
        print("                " + " ".join(str(v) for v in ps))
    if client.get("shape"):
        print("              形状：%s（最长连续零吞吐 %ds，共 %d 段归零）"
              % (client["shape"], client["zero_max_s"], client["zero_runs"]))
    if client.get("post_fault_rps") is not None and base_rps > 0:
        print("              故障后稳态：%.1f rps = 基线的 %.0f%%（去掉刚踩雷的 3s）"
              % (client["post_fault_rps"], 100.0 * client["post_fault_rps"] / base_rps))
    if client["rps"] and base_rps > 0:
        ideal = client["clients"] * 1000.0 / max(client["p50_ms"], 0.1)
        print("              按 p50 推算 %d 并发本应能跑 %.0f rps，实测 %.0f rps（%.0f%%）"
              % (client["clients"], ideal, client["rps"], 100.0 * client["rps"] / ideal))

    lo, hi = spec["expect"]
    ok = t_down is not None and lo <= t_down <= hi
    print("判定        : %s（完全摘除期望 %d~%ds）" % ("PASS" if ok else "FAIL", lo, hi))

    return {
        "mode": mode,
        "title": spec["title"],
        "how": spec["how"],
        "per_check_s": spec["per_check"],
        "baseline_rps": round(base_rps, 1),
        "check_period_s": INTER + spec["per_check"],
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
    if "stop" in modes:
        # 兼容旧字段：早期只跑过这一种，外部脚本可能还在读顶层
        r = modes["stop"]
        merged["window_s"] = r["window_s"]
        merged["start_abnormal_s"] = r["start_abnormal_s"]
        merged["removed_s"] = r["removed_s"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    print("\n证据已写入 %s" % os.path.relpath(path, ROOT))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["rst", "stop", "drop", "both", "all"], default="all",
                    help="rst=端口关闭(立即 RST) stop=L3 黑洞(容器停掉) drop=L7 黑洞(容器冻住)；"
                         "both=stop+drop（旧默认）；all=三种形态全跑，做三档对照")
    ap.add_argument("--client-timeout", type=float, default=2.0,
                    help="客户端单次请求超时秒数。默认 2s 与 timeout connect 撞在一起，"
                         "看不出两种形态的差别；设 35s 才看得到黑洞下请求真的挂多久")
    ap.add_argument("--clients", type=int, default=1,
                    help="并发客户端数。默认 1 是串行，会把「挂住占比」压成「只挂了 1 个」，"
                         "量出来的是压测端的形状而不是系统的形状")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    global CLIENT_TIMEOUT, CLIENTS
    CLIENT_TIMEOUT = args.client_timeout
    CLIENTS = args.clients
    want = ALIAS.get(args.mode, args.mode)
    if want == "both":
        modes = ["stop", "drop"]
    elif want == "all":
        modes = ["rst", "stop", "drop"]
    else:
        modes = [want]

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
        print("%-10s %8s %8s %7s %14s %9s %9s"
              % ("故障形态", "摘除窗口", "完全摘除", "失败率", "故障后稳态", "整轮均值", "最大延迟"))
        for r in results:
            c = r["client"]
            pf = c.get("post_fault_rps")
            base = r.get("baseline_rps") or 0
            print("%-10s %7ss %7ss %6s%% %8.0f rps %3.0f%% %6.0f rps %8sms"
                  % (r["mode"], r["window_s"], r["removed_s"], c["fail_pct"],
                     pf or 0, (100.0 * (pf or 0) / base) if base else 0,
                     c["rps"] or 0, c["max_ms"]))
        ws = [r["window_s"] for r in results if r["window_s"]]
        if len(ws) >= 2:
            print("\n同一个 fall 3，换 %d 种坏法：窗口 %s（最大/最小 = %.1f 倍）"
                  % (len(ws), " → ".join("%.1fs" % w for w in ws),
                     max(ws) / min(ws) if min(ws) else 0))
            print("摘除窗口 = (fall-1) × (inter + 单次检查耗时)。真正决定 RTO 的不是 fall，")
            print("是「一次检查要花多久才算失败」——而它由故障形态决定，不是配置项。")
        if len(results) == 3:
            print("三档正好对上三种坏法：端口关掉(立即 RST) / 容器没了(等 connect 超时) "
                  "/ 进程冻住(等 check 超时)。")

    save(results, args.keep)
    return 0 if all(r["pass"] for r in results) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n被中断。清理：docker compose -f sim/local_ha/docker-compose.yml down -v")
        sys.exit(130)
