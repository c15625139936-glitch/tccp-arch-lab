#!/usr/bin/env python3
"""本地同构 HA 演练：haproxy 健康检查摘除窗口实测，对应 HA-08。

用法:
    python3 sim/local_ha/measure.py

退出码 0 = 摘除窗口落在 8~22s（fall 3 × inter 5s，允许一个检查周期的相位抖动）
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
INTER, FALL = 5, 3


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


def wait_status(pred, timeout):
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout:
        try:
            raw = statuses()
        except Exception:
            raw = {}
        last = raw.get(TARGET, "")
        if pred(last):
            return time.time() - t0
        time.sleep(0.2)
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


def main():
    print("启动 haproxy + 4 个后端（az-a 两台 / az-b 两台）…")
    sh("up", "-d", "--wait", "--wait-timeout", "120")
    st = wait_all_up()
    print("全部后端 UP:", st)

    load = Load()
    load.start()
    time.sleep(2)

    print("")
    print("停止 %s，开始计摘除时间…" % TARGET)
    sh("stop", TARGET)
    t_down = wait_status(lambda s: s != "UP", timeout=60)
    if t_down is None:
        raise SystemExit("摘除超时，状态没变化")

    time.sleep(3)
    load.stop_flag = True
    load.join(timeout=5)

    print("恢复 %s，开始计恢复时间…" % TARGET)
    sh("start", TARGET)
    t_up = wait_status(lambda s: s == "UP", timeout=60)

    print("")
    print("-" * 54)
    print("摘除时间    : %.1f s（期望 %ds × %d 次 = %ds，允许相位抖动）"
          % (t_down, INTER, FALL, INTER * FALL))
    print("恢复时间    : %s（期望 rise 2 × %ds = %ds）"
          % ("%.1f s" % t_up if t_up else "超时", INTER, 2 * INTER))
    print("窗口内请求  : %d 次，失败 %d 次，最大延迟 %.0f ms"
          % (load.total, load.fail, load.max_ms))
    ok = 8 <= t_down <= 22
    print("HA-08 判定  : %s" % ("PASS" if ok else "FAIL"))
    print("")
    print("对照 sim/failover.py 的 S1：模型取摘除 15s，错误率 0.58%。")
    print("本地 haproxy 开了 retries 3 + redispatch，窗口内的请求会被改派到健康后端，")
    print("失败数可能远低于模型值——差异来自重试策略，不是模型算错。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
