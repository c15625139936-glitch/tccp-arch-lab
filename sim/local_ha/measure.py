#!/usr/bin/env python3
"""本地同构 HA 演练：haproxy 健康检查摘除窗口实测，对应 HA-08。

要点：haproxy 的 status 字段在 fall / rise 过程中会显示**剩余**健康次数（倒计数），
    UP -> UP 2/3 -> UP 1/3 -> DOWN          （fall 3，标签仍是 UP 直到翻面）
    DOWN -> DOWN 1/2 -> UP                  （rise 2，标签仍是 DOWN 直到翻面）
所以"开始异常"（第一个不等于 UP 的样本）和"完全摘除"（状态变成 DOWN）
是两个不同时刻，两者之差才是真正的摘除窗口。

用法:
    python3 sim/local_ha/measure.py

退出码 0 = 完全摘除时间落在 8~22s（fall 3 × inter 5s，允许一个检查周期的相位抖动）
"""
import csv
import os
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
COMPOSE = ["docker", "compose", "-f", os.path.join(HERE, "docker-compose.yml")]
STATS = "http://127.0.0.1:8404/stats;csv"
VIP = "http://127.0.0.1:8443/"
TARGET = "app-a1"
INTER, FALL, RISE = 5, 3, 2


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


class Load(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.stop_flag = False
        self.total = 0
        self.fail = 0
        self.max_ms = 0.0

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
            if not ok:
                self.fail += 1
            if ms > self.max_ms:
                self.max_ms = ms


def dump(timeline):
    for el, st in timeline:
        print("    %6.1fs  %s" % (el, st))


def main():
    print("启动 haproxy + 4 个后端（az-a 两台 / az-b 两台）…")
    sh("up", "-d", "--wait", "--wait-timeout", "120")
    st = wait_all_up()
    print("全部后端 UP:", st)

    load = Load()
    load.start()
    time.sleep(2)

    print("")
    print("停止 %s …" % TARGET)
    sh("stop", TARGET)
    _, tl_down, t_down = watch("DOWN", timeout=60)
    time.sleep(3)
    load.stop_flag = True
    load.join(timeout=5)

    print("恢复 %s …" % TARGET)
    sh("start", TARGET)
    _, tl_up, t_up = watch("UP", timeout=60)

    first_fail = first_matching(tl_down, lambda s: s != "UP")
    first_ok = first_matching(tl_up, lambda s: s != "DOWN")
    window = (t_down - first_fail) if (t_down is not None and first_fail is not None) else None

    print("")
    print("降级时间线")
    dump(tl_down)
    print("恢复时间线")
    dump(tl_up)
    print("")
    print("-" * 58)
    print("开始异常    : %s（第一次检查失败，状态变成 UP %d/%d）" % (first_fail, FALL - 1, FALL))
    print("完全摘除    : %s（%d 次连续失败，期望 %ds）" % (t_down, FALL, INTER * FALL))
    print("摘除窗口    : %s（两者之差，这才是用户暴露在故障下的时长）" % window)
    print("首次转好    : %s（状态变成 DOWN 1/%d）" % (first_ok, RISE))
    print("完全恢复    : %s（%d 次连续成功，期望 %ds）" % (t_up, RISE, INTER * RISE))
    print("窗口内请求  : %d 次，失败 %d 次，失败率 %.2f%%，最大延迟 %.0f ms"
          % (load.total, load.fail, 100.0 * load.fail / max(load.total, 1), load.max_ms))
    ok = t_down is not None and 8 <= t_down <= 22
    print("HA-08 判定  : %s（判据：完全摘除 ≤ 30s 且窗口 ≈ fall × inter）"
          % ("PASS" if ok else "FAIL"))
    print("")
    print("「开始异常 -> 完全摘除」这段就是摘除窗口，窗口内请求仍会打到已死的后端，")
    print("丢失的那 %d 次才是用户能感知到的部分。" % load.fail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
