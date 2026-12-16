#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地数据层一致性实验：故障瞬间到底丢多少行？

── 为什么必须 docker kill，而不是 docker stop ────────────────────────────
docker stop 发 SIGTERM，PostgreSQL 走 fast shutdown：把已提交的 WAL 全部落盘，
再给从库发一个 shutdown checkpoint。从库收到后就安静地停下等后续 WAL，
此时提升——**一行不丢**。于是"异步复制有丢失窗口"这个结论会被测成假的。

AZ 断电的物理形态是 SIGKILL：进程瞬间消失，已提交的 WAL 在**主库磁盘**上，
但还没 ship 出去的那一段，从库永远收不到。所以这里一律 docker kill。

── 三场实验 ──────────────────────────────────────────────────────────────
A  async  PG 异步流复制，压着写入时杀主库 → 量丢失行数 + 丢失时间窗
B  sync   PG 同步提交（synchronous_commit=on + synchronous_standby_names='*'）
          同样杀主库 → 丢失必须为 0，代价体现在 tps / 平均延迟上
C  redis  内存主从，杀主库 → 量丢失 ops；再演示 min-replicas-to-write 的反向代价

── 用法 ─────────────────────────────────────────────────────────────────
    python3 sim/local_data/measure.py             # 三场全跑（约 2~3 分钟）
    python3 sim/local_data/measure.py --only pg   # 只跑 A/B
    python3 sim/local_data/measure.py --keep      # 跑完不清理容器，方便自己进去看

退出码 0 = 判据全过：B 零丢失，C 的 min-replicas 确实拦住了写入。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
COMPOSE = ["docker", "compose", "-f", os.path.join(HERE, "docker-compose.yml")]

C_PRIMARY = "ld-pg-primary"
C_STANDBY = "ld-pg-standby"
C_INIT = "ld-pg-standby-init"
C_RP = "ld-redis-primary"
C_RR = "ld-redis-replica"

DB = "recon"
KILL_AT = 12.0          # 压测开始多少秒后杀主库
POLL = 0.2              # 采样间隔（受 docker exec 往返影响，实测约 0.2~0.3s）
PRINT_EVERY = 1.0       # 时间线每秒打一行
CLIENTS = 16            # 必须与 load-pg.sh 的 -c 一致（Little 定律兜底要用它）

# 一条 SQL 同时拿到：有几个从库在 streaming、落后多少字节、主库已提交到第几行
LAG_SQL = (
    "SELECT (SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming'), "
    "coalesce((SELECT max(pg_wal_lsn_diff(pg_current_wal_lsn(), flush_lsn)) "
    "          FROM pg_stat_replication), -1)::bigint, "
    "(SELECT coalesce(max(id), 0) FROM ledger)"
)


# ── 进程与容器 ────────────────────────────────────────────────────────────

def dc(*args, check=True, timeout=300):
    try:
        p = subprocess.run(COMPOSE + list(args), capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "docker compose %s 超过 %ss 没返回。最常见的两个原因：\n"
            "  1) 首次拉镜像太慢（Docker Hub 在国内可能被限速）——先手动 docker pull postgres:16-alpine 看看速率\n"
            "  2) 某个容器卡在依赖等待——docker ps -a 看谁还是 running/created"
            % (" ".join(args), timeout))
    if check and p.returncode != 0:
        raise RuntimeError("docker compose %s 失败:\n%s%s"
                           % (" ".join(args), p.stdout.strip(), p.stderr.strip()))
    return p


def dc_stream(*args, timeout=900):
    """把 compose 命令的输出实时打到终端。只用于拉镜像这类慢且需要可见性的操作：
    capture_output 会把下载进度全吞掉，卡住时你分不清是网络慢还是逻辑挂死。"""
    print("    $ docker compose %s" % " ".join(args))
    p = subprocess.Popen(COMPOSE + list(args), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, bufsize=1)
    # 读 stdout 是阻塞的，超时只能靠看门狗线程强杀，否则一条输出都没有时会永久卡住
    watchdog = threading.Timer(timeout, p.kill)
    watchdog.start()
    try:
        for line in p.stdout:
            line = line.rstrip()
            if line:
                print("      " + line[:160])
        p.wait(timeout=30)
    finally:
        watchdog.cancel()
        if p.poll() is None:
            p.kill()
    if p.returncode != 0:
        raise RuntimeError("docker compose %s 失败（exit=%s）" % (" ".join(args), p.returncode))


class SqlError(RuntimeError):
    pass


_BIN = {}


def bin_of(container, name, fallback):
    """镜像变体（debian/alpine、prefix /usr/local 或 /usr/local/pgsql）不同，
    不猜路径，进容器问一次。"""
    key = (container, name)
    if key in _BIN:
        return _BIN[key]
    for cand in (name, fallback):
        p = subprocess.run(["docker", "exec", container, "sh", "-c",
                            "command -v %s >/dev/null 2>&1 || test -x %s" % (cand, cand)],
                           capture_output=True, text=True)
        if p.returncode == 0:
            _BIN[key] = cand
            return cand
    raise RuntimeError("容器 %s 里找不到 %s" % (container, name))


def psql(container, sql, timeout=40):
    exe = bin_of(container, "psql", "/usr/local/pgsql/bin/psql")
    p = subprocess.run(["docker", "exec", container, exe,
                        "-At", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                        "-d", DB, "-c", sql],
                       capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise SqlError((p.stderr or p.stdout).strip())
    return p.stdout.strip()


def rcli(container, *args):
    exe = bin_of(container, "redis-cli", "/usr/local/bin/redis-cli")
    p = subprocess.run(["docker", "exec", container, exe] + list(args),
                       capture_output=True, text=True, timeout=20)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def wait_until(fn, timeout, what, interval=0.5):
    t0, last = time.time(), ""
    while time.time() - t0 < timeout:
        try:
            r = fn()
            if r:
                return r
        except (SqlError, RuntimeError) as e:
            last = str(e).splitlines()[0] if str(e) else ""
        time.sleep(interval)
    raise RuntimeError("等待超时 %ss：%s（最后一次错误：%s）" % (timeout, what, last or "无"))


def ledger_rate(timeline):
    """吞吐不从 pgbench 的总结里读，直接从账本自己算。

    pgbench 在连接被打断后不保证还会打印 tps 总结（取决于它退出的路径），
    而账本上的行数增量是事实，不受这个影响。用首尾样本的 (Δ行 / Δt) 即可。
    """
    if len(timeline) < 2:
        return None
    a, b = timeline[0], timeline[-1]
    dt = b["t"] - a["t"]
    dr = b["max_id"] - a["max_id"]
    if dt <= 0 or dr <= 0:
        return None
    return dr / dt


def check_latency(nclients, tps):
    """pgbench 没给出平均延迟时，用 Little 定律估：L = λW → W = 并发数 / 吞吐。
    闭环压测（固定 16 个连接）下这个估计相当准，用来做 A/B 对比足够了。"""
    if not tps:
        return None
    return nclients * 1000.0 / tps


def container_state(name):
    """返回 (Status, ExitCode)，容器不存在返回 (None, None)。"""
    p = subprocess.run(["docker", "inspect", "-f",
                        "{{.State.Status}}|{{.State.ExitCode}}", name],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None, None
    st, code = p.stdout.strip().split("|")
    return st, int(code)


PG_SERVICES = ("pg-primary", "pg-standby-init", "pg-standby", "load-pg",
               "redis-primary", "redis-replica", "load-redis")


def dump_logs(tail=40):
    """把关键容器的状态和日志全打出来。出事时唯一有用的东西就是这个，
    所以绝不能像第一版那样在 finally 里先 down -v 把容器删掉。"""
    print("\n---- docker compose ps -a ----")
    print((dc("ps", "-a", check=False, timeout=60).stdout or "").strip())
    for svc in PG_SERVICES:
        out = (dc("logs", "--tail", str(tail), svc, check=False, timeout=60).stdout or "").strip()
        if out:
            print("\n---- %s 日志（最后 %d 行）----" % (svc, tail))
            print("\n".join(out.splitlines()[-tail:]))


def wait_primary(timeout=120):
    """等主库能连，但先看它活着没有——容器都退了就别傻等 150 秒。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        st, code = container_state(C_PRIMARY)
        if st in ("exited", "dead", "removing"):
            dump_logs()
            raise RuntimeError("主库容器已退出（exit=%s），日志见上" % code)
        try:
            if psql(C_PRIMARY, "SELECT 1") == "1":
                return
        except SqlError:
            pass
        time.sleep(1)
    raise RuntimeError("主库 %ss 内没能接受连接（容器状态 %s）" % (timeout, container_state(C_PRIMARY)[0]))


def setup_primary():
    """把建账号、建表、放通 replication 全放在这里，走 psql 直连。

    为什么不用 /docker-entrypoint-initdb.d：
    那条路径由官方 entrypoint 在临时服务器阶段执行，出错时容器直接退出，
    而容器一退出，你**看不到任何 SQL 错误**——只有一个"container is not running"。
    放在主进程里跑，每一步都能打印，报错就是 psql 的原文。
    """
    steps = [
        ("复制账号 repl",
         "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'repl') "
         "THEN CREATE ROLE repl WITH REPLICATION LOGIN PASSWORD 'replpass'; END IF; END $$"),
        ("账本表 ledger",
         "CREATE TABLE IF NOT EXISTS ledger ("
         " id bigserial PRIMARY KEY,"
         " shop_id integer NOT NULL,"
         " order_id text NOT NULL,"
         " amount numeric(12,2) NOT NULL,"
         " ts timestamptz NOT NULL DEFAULT clock_timestamp())"),
        ("索引 ledger_shop_idx",
         "CREATE INDEX IF NOT EXISTS ledger_shop_idx ON ledger (shop_id)"),
        ("探针表 probe",
         "CREATE TABLE IF NOT EXISTS probe ("
         " id bigserial PRIMARY KEY,"
         " ts timestamptz NOT NULL DEFAULT clock_timestamp())"),
    ]
    for name, sql in steps:
        psql(C_PRIMARY, sql)
        print("        ✓ %s" % name)

    # `host all all all` 不覆盖 replication 这个伪库名，必须单列一行，否则 pg_basebackup 被拒
    cmd = ('grep -q "host replication repl all" "$PGDATA/pg_hba.conf" || '
           'echo "host replication repl all scram-sha-256" >> "$PGDATA/pg_hba.conf"')
    p = subprocess.run(["docker", "exec", C_PRIMARY, "sh", "-c", cmd],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("写 pg_hba.conf 失败：%s" % (p.stderr or p.stdout).strip())
    psql(C_PRIMARY, "SELECT pg_reload_conf()")
    print("        ✓ pg_hba 放通 replication")


def run_one_shot(name, timeout, what):
    """起一个一次性容器并在主进程里等它退出，边等边报进度。

    为什么不用 compose 的 `depends_on: service_completed_successfully`：
    那玩意会让 `up -d` 整体阻塞，且不输出任何东西。一旦被依赖的容器卡住，
    你只能看到一个 300 秒的 TimeoutExpired，既不知道卡在谁身上也不知道为什么。
    在这里自己等，进度可见、失败能把日志打出来。
    """
    dc("up", "-d", name, timeout=120)
    t0, last_note = time.time(), 0.0
    while time.time() - t0 < timeout:
        st, code = container_state(what)
        if st == "exited":
            return code, round(time.time() - t0, 2)
        if st is None:
            raise RuntimeError("容器 %s 不存在，compose 没把它建起来" % what)
        el = time.time() - t0
        if el - last_note >= 10:
            print("     …%s进行中 %.0fs（容器状态 %s）" % (name, el, st))
            last_note = el
        time.sleep(1)
    raise RuntimeError("%s 超过 %ss 仍未退出（状态 %s）" % (what, timeout, container_state(what)[0]))


def parse_pgbench(text):
    tps = lat = None
    m = re.search(r"tps = ([\d.]+)", text)
    if m:
        tps = float(m.group(1))
    m = re.search(r"latency average = ([\d.]+) ms", text)
    if m:
        lat = float(m.group(1))
    return tps, lat


# ── PG 场景 ───────────────────────────────────────────────────────────────

def streaming_state():
    v = psql(C_PRIMARY, "SELECT state FROM pg_stat_replication LIMIT 1")
    return v if v == "streaming" else None


def bootstrap_pg(sync):
    dc("down", "-v", check=False, timeout=180)

    print("  [1/5] 拉镜像（首次可能几分钟）…")
    dc_stream("pull", "pg-primary")

    print("  [2/5] 启动主库…")
    dc("up", "-d", "pg-primary", timeout=180)
    wait_primary()
    print("        主库就绪")

    print("  [3/5] 建复制账号 / 账本表 / 放通 replication…")
    setup_primary()

    print("  [4/5] pg_basebackup 拉基线到从库…")
    code, took = run_one_shot("pg-standby-init", 240, C_INIT)
    if code != 0:
        log = dc("logs", "pg-standby-init", check=False).stdout
        print("        ---- pg-standby-init 日志 ----")
        print("\n".join(log.splitlines()[-25:]))
        print("        ------------------------------")
        raise RuntimeError("从库基线失败，exit=%s" % code)
    print("        基线完成，耗时 %.1fs" % took)

    print("  [5/5] 启动从库并等它进入 streaming…")
    dc("up", "-d", "pg-standby", timeout=180)
    wait_until(streaming_state, 150, "从库进入 streaming", 1.0)
    print("        复制状态: streaming")
    if sync:
        psql(C_PRIMARY, "ALTER SYSTEM SET synchronous_standby_names = '*'")
        psql(C_PRIMARY, "SELECT pg_reload_conf()")
        wait_until(lambda: psql(C_PRIMARY, "SELECT sync_state FROM pg_stat_replication LIMIT 1") == "sync",
                   40, "从库 sync_state 变 sync", 0.5)
        sc = psql(C_PRIMARY, "SHOW synchronous_commit")
        print("  同步配置: synchronous_standby_names='*'  synchronous_commit=%s" % sc)


def forensic_max_id():
    """取证：把被 SIGKILL 的旧主库重新拉起来，读它自己的 max(id)。

    为什么非做不可：异步复制下，从库通常只落后几百微秒到几毫秒，落到行数上
    可能只有个位数。如果拿"轮询到的最后一个 max(id)"当基准，采样间隔（0.2s，
    约几百行）比真实丢失量大一个数量级，两者一减必然出负数 → 恒被判成"零丢失"。
    这是纯粹的口径错误，不是结论。

    旧主库被杀只是进程消失，已提交的 WAL 早在 COMMIT 时 fsync 过了，
    crash recovery 能把它们全部恢复出来。所以它自己的 max(id) 就是
    "断电那一刻主库到底提交到第几行"的精确值。

    副作用：此刻集群短暂处于双主状态（旧主库复活、新主库已提升）。
    这正是真实故障切换最危险的窗口——本实验只在取证期间让双主存在几秒，
    不向旧主库写入任何东西，读完立刻停掉。
    """
    print("  >>> 取证：重启被杀的旧主库，看它自己丢没丢（只读 max(id)）")
    dc("start", "pg-primary", check=False)
    t0 = time.time()
    while time.time() - t0 < 90:
        try:
            v = int(psql(C_PRIMARY, "SELECT coalesce(max(id), 0) FROM ledger"))
        except (SqlError, RuntimeError):
            time.sleep(0.5)
            continue
        dt = round(time.time() - t0, 2)
        print("  %5.2fs  crash recovery 完成，旧主库 max(id)=%d" % (dt, v))
        dc("stop", "pg-primary", check=False)
        return v, dt
    dc("stop", "pg-primary", check=False)
    raise RuntimeError("旧主库 90s 内没能重新接受连接")


def act_pg(tag, sync):
    print("\n=== %s ===" % tag)
    bootstrap_pg(sync=sync)

    started = int(psql(C_PRIMARY, "SELECT coalesce(max(id), 0) FROM ledger"))
    print("  起始最大 id: %d" % started)

    dc("up", "-d", "load-pg")

    t0 = time.time()
    timeline, last_print = [], -99.0
    pre_rows = started
    while True:
        el = time.time() - t0
        if el >= KILL_AT:
            break
        try:
            n, lag, mx = psql(C_PRIMARY, LAG_SQL).split("|")
            n, lag, mx = int(n), int(lag), int(mx)
        except (SqlError, ValueError) as e:
            print("  采样失败（跳过）: %s" % str(e).splitlines()[0])
            time.sleep(POLL)
            continue
        timeline.append({"t": round(el, 2), "replicas": n, "lag_bytes": lag, "max_id": mx})
        pre_rows = mx
        if el - last_print >= PRINT_EVERY:
            print("  %5.2fs  从库 %d  落后 %7d 字节  已提交 %7d 行" % (el, n, lag, mx))
            last_print = el
        time.sleep(POLL)

    # ── 断电 ──
    kill_epoch = time.time()
    print("  >>> docker kill 主库（SIGKILL，模拟 AZ 断电）")
    dc("kill", "pg-primary", check=False)

    # ── 故障发现 ──
    t_detect = None
    while time.time() - kill_epoch < 90:
        try:
            s = psql(C_STANDBY, "SELECT coalesce((SELECT status FROM pg_stat_wal_receiver), 'none')")
        except SqlError:
            s = "query-failed"
        if s != "streaming":
            t_detect = time.time() - kill_epoch
            print("  %5.2fs  从库察觉主库消失（wal receiver = %s）" % (t_detect, s))
            break
        time.sleep(0.1)
    if t_detect is None:
        raise RuntimeError("90s 内从库没察觉到主库消失")

    # 丢失结算必须在 promote **之前**读，否则会被提升后的新写入污染
    row = psql(C_STANDBY,
               "SELECT coalesce(max(id), 0), coalesce(extract(epoch from max(ts)), 0), count(*) FROM ledger")
    mx_after, ts_after, cnt_after = row.split("|")
    mx_after, ts_after, cnt_after = int(mx_after), float(ts_after), int(cnt_after)

    # ── 提升 ──
    tp = time.time()
    psql(C_STANDBY, "SELECT pg_promote(true, 120)")
    t_promote = time.time() - tp
    print("  %5.2fs  提升完成（pg_promote 返回）" % (time.time() - kill_epoch))

    t_write = None
    while time.time() - kill_epoch < 120:
        try:
            psql(C_STANDBY, "INSERT INTO probe DEFAULT VALUES")
            t_write = time.time() - kill_epoch
            break
        except SqlError:
            time.sleep(0.1)
    if t_write is None:
        raise RuntimeError("提升后 120s 内仍写不进去")

    # 先收压测结果、再把压测端打死：取证要重启旧主库，绝不能让任何东西写进去
    pg_tps, pg_lat = parse_pgbench(dc("logs", "load-pg", check=False).stdout)
    dc("kill", "load-pg", check=False)

    tps = ledger_rate(timeline) or pg_tps
    if pg_lat is not None:
        lat, lat_src = pg_lat, "pgbench"
    else:
        lat, lat_src = check_latency(CLIENTS, tps), "little"

    crash_rows, recovery_s = forensic_max_id()

    # 精确丢失 = 旧主库 crash recovery 后的已提交行数 − 从库提升后存活行数
    lost_rows = max(0, crash_rows - mx_after)
    lost_ms = max(0.0, (kill_epoch - ts_after) * 1000.0)

    print("  ── 结算 ──")
    print("  旧主库已提交(取证)    : %d 行   ← crash recovery 恢复出来的真值" % crash_rows)
    print("  轮询最后观测(仅参考)  : %d 行   ← 采样滞后约 %.1fs" % (pre_rows, POLL))
    print("  新主库存活            : %d 行（count(*) = %d）" % (mx_after, cnt_after))
    print("  丢失行数              : %d" % lost_rows)
    print("  丢失时间窗            : %.0f ms（最后一次成功提交 → 断电）" % lost_ms)
    print("  故障发现 / 提升 / 可写 : %.2fs / %.2fs / %.2fs"
          % (t_detect, t_promote, t_write))
    print("  施压吞吐(账本算)      : %s tps" % ("%.0f" % tps if tps else "?"))
    print("  平均延迟              : %s ms（来源：%s）"
          % ("%.2f" % lat if lat else "?", lat_src if lat else "无"))

    return {
        "mode": "sync" if sync else "async",
        "replicas_streaming": timeline[-1]["replicas"] if timeline else 0,
        "max_lag_bytes": max([s["lag_bytes"] for s in timeline], default=-1),
        "samples": len(timeline),
        "kill_at_s": KILL_AT,
        "rows_before_polled": pre_rows,
        "rows_before_crash": crash_rows,
        "crash_recovery_s": recovery_s,
        "rows_after": mx_after,
        "rows_survived_count": cnt_after,
        "lost_rows": lost_rows,
        "lost_window_ms": round(lost_ms, 1),
        "detect_s": round(t_detect or 0, 2),
        "promote_s": round(t_promote, 2),
        "writable_s": round(t_write or 0, 2),
        "throughput_tps": round(tps, 1) if tps else None,
        "latency_ms": round(lat, 2) if lat else None,
        "latency_source": lat_src if lat else None,
        "pgbench_reported_tps": pg_tps,
        "pgbench_reported_latency_ms": pg_lat,
        "clients": CLIENTS,
        "timeline": timeline,
    }


# ── Redis 场景 ────────────────────────────────────────────────────────────

def redis_get(container, key):
    rc, out, err = rcli(container, "GET", key)
    if rc != 0:
        raise RuntimeError("redis GET 失败: %s %s" % (out, err))
    return int(out) if out.isdigit() else 0


def redis_info(container, section):
    rc, out, _ = rcli(container, "INFO", section)
    if rc != 0:
        raise RuntimeError("redis INFO 失败")
    d = {}
    for line in out.splitlines():
        if ":" in line and not line.startswith("#"):
            k, v = line.split(":", 1)
            d[k.strip()] = v.strip()
    return d


def act_redis():
    print("\n=== C. Redis 内存主从（异步复制，AOF 关闭）===")
    dc("down", "-v", check=False, timeout=180)
    dc_stream("pull", "redis-primary")
    dc("up", "-d", "redis-primary", "redis-replica")
    wait_until(lambda: redis_info(C_RR, "replication").get("master_link_status") == "up",
               90, "redis 主从链路 up", 0.5)
    print("  主从链路: up")

    rcli(C_RP, "CONFIG", "SET", "min-replicas-to-write", "0")
    dc("up", "-d", "load-redis")

    t0 = time.time()
    samples, last_print = [], -99.0
    pre_val, pre_offset = 0, 0
    while time.time() - t0 < 8.0:
        el = time.time() - t0
        try:
            pre_val = redis_get(C_RP, "ctr")
            pre_offset = int(redis_info(C_RP, "replication").get("master_repl_offset", 0))
        except RuntimeError as e:
            print("  采样失败（跳过）: %s" % e)
            time.sleep(POLL)
            continue
        samples.append({"t": round(el, 2), "value": pre_val, "offset": pre_offset})
        if el - last_print >= 1.0:
            print("  %5.2fs  ctr=%d  主库 offset=%d" % (el, pre_val, pre_offset))
            last_print = el
        time.sleep(POLL)

    if not samples:
        raise RuntimeError("redis 压测期间一次都没采到 ctr，检查 load-redis 是否真的在写")

    kill_epoch = time.time()
    print("  >>> docker kill redis-primary")
    dc("kill", "redis-primary", check=False)

    # 先量"从库到底落后多少字节"，再提升——提升后 offset 语义就变了
    t_detect = None
    while time.time() - kill_epoch < 30:
        try:
            info = redis_info(C_RR, "replication")
        except RuntimeError:
            info = {}
        if info.get("master_link_status") == "down":
            t_detect = time.time() - kill_epoch
            print("  %5.2fs  从库察觉链路断开（slave_repl_offset=%s）"
                  % (t_detect, info.get("slave_repl_offset", "?")))
            break
        time.sleep(0.1)
    if t_detect is None:
        raise RuntimeError("30s 内从库没察觉链路断开")
    gap_bytes = max(0, pre_offset - int(info.get("slave_repl_offset", 0)))

    tp = time.time()
    rcli(C_RR, "REPLICAOF", "NO", "ONE")
    t_promote = time.time() - tp
    post_val = redis_get(C_RR, "ctr")
    lost_ops = max(0, pre_val - post_val)
    print("  断电前主库 ctr=%d  提升后 ctr=%d  丢失 %d 次 INCR"
          % (pre_val, post_val, lost_ops))
    print("  从库落后字节 %d（未收到的复制流），提升耗时 %.2fs" % (gap_bytes, t_promote))

    # ── 反向代价：宁可拒写，也不丢数据 ──
    rcli(C_RR, "CONFIG", "SET", "min-replicas-to-write", "1")
    rcli(C_RR, "CONFIG", "SET", "min-replicas-max-lag", "2")
    rc, out, err = rcli(C_RR, "SET", "probe:1", "1")
    blocked = ("NOREPLICAS" in out) or ("NOREPLICAS" in err) or rc != 0
    reply = (out or err).splitlines()
    reply = reply[0] if reply else "(空回复)"
    print("  开启 min-replicas-to-write=1 后再写：%s"
          % ("被拒绝 —— " + reply if blocked else "居然写成功了？！"))
    rcli(C_RR, "CONFIG", "SET", "min-replicas-to-write", "0")

    return {
        "samples": len(samples),
        "pre_value": pre_val,
        "post_value": post_val,
        "lost_ops": lost_ops,
        "lost_window_ms": round((kill_epoch - (t0 + samples[-1]["t"])) * 1000.0, 1),
        "replica_lag_bytes": gap_bytes,
        "detect_s": round(t_detect or 0, 2),
        "promote_s": round(t_promote, 2),
        "min_replicas_blocked_write": bool(blocked),
        "blocked_write_reply": (out or err)[:120],
    }


# ── 汇总 ──────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["pg", "redis"], help="只跑某一组")
    ap.add_argument("--keep", action="store_true", help="跑完不清理容器")
    args = ap.parse_args()

    print("本地数据层一致性实验  (docker compose, 见 sim/local_data/README.md)")
    t_start = time.time()
    result = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "host": sys.platform,
        "kill_at_s": KILL_AT,
        "note": "docker kill = SIGKILL 模拟断电；docker stop 是 fast shutdown，会测出零丢失的假结论",
    }

    failed = False
    try:
        if args.only != "redis":
            result["pg_async"] = act_pg("A. PostgreSQL 异步流复制", sync=False)
            result["pg_sync"] = act_pg("B. PostgreSQL 同步提交（零丢失对照）", sync=True)
        if args.only != "pg":
            result["redis"] = act_redis()
    except Exception:
        failed = True
        try:
            dump_logs()
        except Exception:
            pass
        raise
    finally:
        if failed:
            print("\n容器和日志都保留着，没自动清理。排查完执行：bash sim/local_data/down.sh")
        elif not args.keep:
            dc("down", "-v", check=False, timeout=180)

    # ── 总结 ──
    def cell(d, key, fmt="%s"):
        v = d.get(key)
        return fmt % v if v is not None else "-"

    print("\n" + "=" * 62)
    if "pg_async" in result and "pg_sync" in result:
        a, b = result["pg_async"], result["pg_sync"]
        rows = [
            ("", "异步复制", "同步提交"),
            ("丢失行数", str(a["lost_rows"]), str(b["lost_rows"])),
            ("丢失时间窗(ms)", "%.0f" % a["lost_window_ms"], "%.0f" % b["lost_window_ms"]),
            ("吞吐(tps)", cell(a, "throughput_tps", "%.0f"), cell(b, "throughput_tps", "%.0f")),
            ("平均延迟(ms)", cell(a, "latency_ms", "%.2f"), cell(b, "latency_ms", "%.2f")),
            ("延迟来源", str(a["latency_source"] or "-"), str(b["latency_source"] or "-")),
            ("故障发现(s)", "%.2f" % a["detect_s"], "%.2f" % b["detect_s"]),
            ("提升+可写(s)", "%.2f" % (a["promote_s"] + a["writable_s"]),
             "%.2f" % (b["promote_s"] + b["writable_s"])),
        ]
        for r in rows:
            print("%-20s %14s %14s" % r)
        if a.get("latency_ms") and b.get("latency_ms"):
            print("\n同步的代价：延迟 ×%.1f，吞吐 ×%.2f"
                  % (b["latency_ms"] / a["latency_ms"],
                     (b["throughput_tps"] or 0) / (a["throughput_tps"] or 1)))
    if "redis" in result:
        r = result["redis"]
        print("\nRedis：丢失 %d 次 INCR，从库落后 %d 字节，min-replicas 拦写=%s"
              % (r["lost_ops"], r["replica_lag_bytes"],
                 "是" if r["min_replicas_blocked_write"] else "否"))
    print("=" * 62)

    out = os.path.join(ROOT, "evidence", "local_data.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print("证据已写入 %s（%.1fs）" % (os.path.relpath(out, ROOT), time.time() - t_start))

    # ── 判据 ──
    ok = True
    if "pg_sync" in result:
        if result["pg_sync"]["lost_rows"] != 0:
            print("FAIL: 同步提交下不该丢行，丢了 %d 行 —— 实验装置有问题，先别信任何结论"
                  % result["pg_sync"]["lost_rows"])
            ok = False
    if "pg_async" in result and result["pg_async"]["lost_rows"] == 0:
        print("注意: 异步复制这次也零丢失。不是结论错了，是采样瞬间复制刚好追上；"
              "重跑一次或加大 -c 连接数再看。")
    if "redis" in result and not result["redis"]["min_replicas_blocked_write"]:
        print("FAIL: min-replicas-to-write=1 且无可用从库时，写入应当被拒")
        ok = False
    print("判定:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n被中断。清理容器：bash sim/local_data/down.sh")
        sys.exit(130)
    except Exception as e:
        print("\n出错: %s" % e)
        print("清理容器：bash sim/local_data/down.sh")
        raise
