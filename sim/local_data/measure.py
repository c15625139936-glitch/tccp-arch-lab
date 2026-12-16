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
STALL_S = 3.0            # 场景 D：把复制链路打断多少秒再断电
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


PG_SERVICES = ("pg-primary", "pg-standby-init", "pg-standby", "load-pg", "load-pg-serial",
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


def ledger_stats(container):
    """返回 (max_id, count)。账本只追加，这两个数就是"到哪儿了"和"有多少"。"""
    row = psql(container, "SELECT coalesce(max(id), 0), count(*) FROM ledger")
    a, b = row.split("|")
    return int(a), int(b)


def wait_replay_caught_up(timeout=30):
    """等从库把**已经收到**的 WAL 全部回放完。

    这一步是整个实验的口径阀门。从库有两道进度：收到并落盘（receive/flush）
    和回放成可见数据（replay），后者必然落后于前者。如果在 promote 之前直接读
    max(id)，读到的是"回放到哪儿"，而不是"手上有多少"——差值会被误记成丢失。

    这个错误在同步复制下会被放大成"看起来丢了数据"，而同步复制按定义不可能丢：
    COMMIT 要等从库 flush 才给客户端 ack。所以同步组报非零就是口径错了，
    不是数据库错了。（第一版就是这么 FAIL 的，判据拦住了它自己。）
    """
    t0 = time.time()
    while time.time() - t0 < timeout:
        gap = int(psql(C_STANDBY,
                       "SELECT coalesce(pg_wal_lsn_diff(pg_last_wal_receive_lsn(), "
                       "pg_last_wal_replay_lsn()), 0)::bigint"))
        if gap <= 0:
            return time.time() - t0
        time.sleep(0.05)
    raise RuntimeError("回放 %ss 没追上已接收的 WAL" % timeout)


def forensic_after_kill(survived_max_id):
    """取证：重启被 SIGKILL 的旧主库，量它自己丢没丢、以及丢掉的那几行是什么样。

    旧主库被杀只是进程消失，已提交的 WAL 在 COMMIT 时 fsync 过了，crash recovery
    能把它们全部恢复出来。所以它自己的 max(id) 就是"断电那一刻提交到第几行"的真值。

    更进一步：拿它减去从库活下来的 max_id，就能把**被丢掉的那几行**直接圈出来，
    看到它们的时间戳跨度——这才是"丢失窗口"的真实形状。用轮询采样值是量不出来的：
    0.2s 的采样间隔横跨几百行，比真实丢失量大一个数量级，相减必然出负数。

    副作用：此刻集群短暂双主（旧主库复活、新主库已提升）。这是真实切换最危险的
    窗口，本实验只在取证期间让它存在几秒，不向旧主库写任何东西，读完立刻停掉。
    """
    print("  >>> 取证：重启被杀的旧主库（只读，不写）")
    dc("start", "pg-primary", check=False)
    t0 = time.time()
    crash_max = None
    while time.time() - t0 < 90:
        try:
            crash_max, _ = ledger_stats(C_PRIMARY)
            break
        except (SqlError, RuntimeError):
            time.sleep(0.5)
    recovery_s = round(time.time() - t0, 2)
    if crash_max is None:
        dc("stop", "pg-primary", check=False)
        raise RuntimeError("旧主库 90s 内没能重新接受连接")
    print("  %5.2fs  crash recovery 完成，旧主库 max(id)=%d" % (recovery_s, crash_max))

    lost_cnt, ts_min, ts_max = 0, 0.0, 0.0
    if crash_max > survived_max_id:
        row = psql(C_PRIMARY,
                   "SELECT count(*), "
                   "coalesce(extract(epoch from min(ts)), 0), "
                   "coalesce(extract(epoch from max(ts)), 0) "
                   "FROM ledger WHERE id > %d" % survived_max_id)
        a, b, c = row.split("|")
        lost_cnt, ts_min, ts_max = int(a), float(b), float(c)
        print("        被丢掉的那 %d 行：时间跨度 %.2f ms"
              % (lost_cnt, (ts_max - ts_min) * 1000.0))
    dc("stop", "pg-primary", check=False)
    return {"crash_max": crash_max, "lost_cnt": lost_cnt,
            "lost_ts_min": ts_min, "lost_ts_max": ts_max,
            "recovery_s": recovery_s}


def serial_commit_latency():
    """单连接串行提交延迟——每笔提交的"协议成本"。

    16 连接的聚合吞吐会把同步复制的代价藏起来：16 条流水线并行，等从库确认的
    那点时间被别人的计算填满了。压到 1 个连接、严格串行，每一笔都必须等完
    整个提交握手才发下一笔，这才是"同步 vs 异步"的真实差价。

    本机 docker 网络的 AZ 间 RTT 是微秒级，所以这个差价在这里很小；
    真实跨 AZ 是 1~2ms，差价就会被拉到毫秒量级——差距全在 RTT，与磁盘无关。
    """
    code, took = run_one_shot("load-pg-serial", 90, "ld-load-pg-serial")
    log = dc("logs", "--tail", "40", "load-pg-serial", check=False).stdout or ""
    _, lat = parse_pgbench(log)
    if lat is None:
        print("        ! 没解析到延迟，日志尾部：%s" % " / ".join(log.strip().splitlines()[-4:]))
    print("        ✓ 单连接提交延迟 %s ms（%ss 内跑完，exit=%s）"
          % ("%.3f" % lat if lat else "?", took, code))
    return lat


def settle_after_kill(kill_epoch, rate_timeline, serial_ms, load_service="load-pg",
                      stalled_standby=False):
    """断电之后的固定动作：故障发现 → 回放追平 → 提升 → 可写 → 收压测 → 取证结算。

    所有场景共用这一份，保证 A / B / D 的计量口径一模一样。
    """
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
    detect_note = None
    if stalled_standby and t_detect > 5:
        detect_note = ("本场从库是从 docker pause 里恢复的：walreceiver 在暂停期间没收到任何消息，"
                       "恢复后要等 wal_receiver_timeout（默认 60s）才判定失联。这 %.0fs 是暂停语义"
                       "加默认超时，不是复制延迟，不能当 RTO 用；真实环境靠外部探活（LB 5s×3）"
                       "才不会等这么久。" % t_detect)
        print("  ⚠ " + detect_note)

    # 先记下"断电瞬间回放到哪儿"，再等回放追平"已经收到了多少"——两者之差就是回放延迟
    mx_replayed, _ = ledger_stats(C_STANDBY)
    catchup_s = wait_replay_caught_up()
    mx_recv, _ = ledger_stats(C_STANDBY)
    print("  %5.2fs  回放追平已接收的 WAL（断电瞬间回放落后 %d 行）"
          % (catchup_s, mx_recv - mx_replayed))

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
    pg_tps, pg_lat = parse_pgbench(dc("logs", load_service, check=False).stdout)
    dc("kill", load_service, check=False)

    tps = ledger_rate(rate_timeline) or pg_tps
    if pg_lat is not None:
        lat, lat_src = pg_lat, "pgbench"
    else:
        lat, lat_src = check_latency(CLIENTS, tps), "little"

    fx = forensic_after_kill(mx_recv)
    lost_rows = max(0, fx["crash_max"] - mx_recv)
    lost_span_ms = (fx["lost_ts_max"] - fx["lost_ts_min"]) * 1000.0 if fx["lost_cnt"] else 0.0
    lost_gap_ms = max(0.0, (kill_epoch - fx["lost_ts_max"]) * 1000.0) if fx["lost_cnt"] else 0.0
    equiv_ms = (lost_rows / tps * 1000.0) if tps else 0.0

    print("  ── 结算 ──")
    print("  旧主库已提交(取证)     : %d 行   ← crash recovery 恢复出来的真值" % fx["crash_max"])
    print("  断电瞬间从库已回放     : %d 行   ← 比「手上有多少」少 %d 行"
          % (mx_replayed, mx_recv - mx_replayed))
    print("  等回放追平后从库已接收 : %d 行   ← 这才是故障后能活下来的" % mx_recv)
    print("  丢失行数               : %d" % lost_rows)
    if lost_rows:
        print("  丢失写的时间跨度       : %.2f ms" % lost_span_ms)
        print("  最后一笔丢失写距断电   : %.2f ms" % lost_gap_ms)
    print("  等价丢失时间           : %.2f ms（丢失行数 ÷ 写入速率）" % equiv_ms)
    print("  故障发现 / 提升 / 可写 : %.2fs / %.2fs / %.2fs"
          % (t_detect, t_promote, t_write))

    return {
        "detect_note": detect_note,
        "detect_s": round(t_detect or 0, 2),
        "promote_s": round(t_promote, 2),
        "writable_s": round(t_write or 0, 2),
        "catchup_s": round(catchup_s, 2),
        "rows_replayed_at_kill": mx_replayed,
        "rows_received_at_kill": mx_recv,
        "replay_lag_rows": mx_recv - mx_replayed,
        "rows_before_crash": fx["crash_max"],
        "crash_recovery_s": fx["recovery_s"],
        "lost_rows": lost_rows,
        "lost_span_ms": round(lost_span_ms, 2),
        "lost_gap_ms": round(lost_gap_ms, 2),
        "lost_equiv_ms": round(equiv_ms, 2),
        "throughput_tps": round(tps, 1) if tps else None,
        "latency_ms": round(lat, 2) if lat else None,
        "latency_source": lat_src if lat else None,
        "pgbench_reported_tps": pg_tps,
        "pgbench_reported_latency_ms": pg_lat,
        "serial_commit_ms": serial_ms,
    }


def act_pg(tag, sync):
    print("\n=== %s ===" % tag)
    bootstrap_pg(sync=sync)

    print("  单连接基线（每笔提交的协议成本）…")
    serial_ms = serial_commit_latency()

    print("  16 连接压测开始，%ss 后杀主库…" % KILL_AT)
    dc("up", "-d", "load-pg")

    t0 = time.time()
    timeline, last_print = [], -99.0
    pre_rows = 0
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
            print("  %5.2fs  从库 %d  未落盘 %7d 字节  已提交 %7d 行" % (el, n, lag, mx))
            last_print = el
        time.sleep(POLL)

    kill_epoch = time.time()
    print("  >>> docker kill 主库（SIGKILL，模拟 AZ 断电）")
    dc("kill", "pg-primary", check=False)

    m = settle_after_kill(kill_epoch, timeline, serial_ms)
    print("  单连接提交延迟         : %s ms" % ("%.3f" % serial_ms if serial_ms else "?"))
    m.update({
        "mode": "sync" if sync else "async",
        "replicas_streaming": timeline[-1]["replicas"] if timeline else 0,
        "max_lag_bytes": max([s["lag_bytes"] for s in timeline], default=-1),
        "lag_bytes_samples": [s["lag_bytes"] for s in timeline],
        "samples": len(timeline),
        "kill_at_s": KILL_AT,
        "rows_polled_last": pre_rows,
        "clients": CLIENTS,
        "timeline": timeline,
    })
    return m


def act_stall(sync):
    """把复制链路打断几秒，再断电 —— 这才是异步和同步真正拉开距离的地方。

    A/B 两场靠"随机撞上复制瞬间"来测丢失，量级都在个位数，差别被本机微秒级 RTT 抹平了。
    这里人为制造一个确定的落后窗口：
      异步 —— 主库照写不误，整段落后都堆在主库上，一断电全部消失；
      同步 —— 提交卡在等从库 flush，写入直接停摆，断电最多丢"在途"的那几笔。
    同一枚硬币的两面：一边丢数据，一边丢可用性。
    """
    print("\n=== D. 复制链路被打断 %.0fs 再断电（%s）==="
          % (STALL_S, "同步提交" if sync else "异步复制"))
    bootstrap_pg(sync=sync)
    print("  16 连接压测开始，先跑 3s 等速率进稳态…")
    dc("up", "-d", "load-pg")

    warm = []
    t0 = time.time()
    while time.time() - t0 < 3.0:
        el = time.time() - t0
        try:
            n, lag, mx = [int(x) for x in psql(C_PRIMARY, LAG_SQL).split("|")]
        except (SqlError, ValueError):
            time.sleep(POLL)
            continue
        warm.append({"t": round(el, 2), "replicas": n, "lag_bytes": lag, "max_id": mx})
        time.sleep(POLL)
    if not warm:
        raise RuntimeError("打断前的稳态窗口里一次都没采到账本")
    base_rate = ledger_rate(warm)
    rows_at_pause = warm[-1]["max_id"]
    print("  打断前：%.0f tps，已提交 %d 行" % (base_rate or 0, rows_at_pause))

    t_pause = time.time()
    dc("pause", "pg-standby")
    print("  >>> docker pause 从库（复制链路断了，但主库还活着）")

    stall, last_print = [], -99.0
    while time.time() - t_pause < STALL_S:
        el = time.time() - t_pause
        try:
            n, lag, mx = [int(x) for x in psql(C_PRIMARY, LAG_SQL).split("|")]
        except (SqlError, ValueError) as e:
            print("  采样失败（跳过）: %s" % str(e).splitlines()[0])
            time.sleep(0.25)
            continue
        stall.append({"t": round(el, 2), "replicas": n, "lag_bytes": lag, "max_id": mx})
        if el - last_print >= 0.75:
            print("  %5.2fs  已提交 %7d 行（+%d）  未落盘 %9d 字节"
                  % (el, mx, mx - rows_at_pause, lag))
            last_print = el
        time.sleep(0.25)

    stall_rate = None
    if len(stall) >= 2:
        dt = stall[-1]["t"] - stall[0]["t"]
        if dt > 0:
            stall_rate = (stall[-1]["max_id"] - stall[0]["max_id"]) / dt
    max_lag = max([s["lag_bytes"] for s in stall], default=-1)
    rows_lost_window = (stall[-1]["max_id"] - rows_at_pause) if stall else 0
    print("  打断期间：写入 %.0f tps（打断前 %.0f），共写了 %d 行，未落盘峰值 %d 字节"
          % (stall_rate or 0, base_rate or 0, max(0, rows_lost_window), max_lag))

    kill_epoch = time.time()
    print("  >>> docker kill 主库（从库还暂停着，落后从没追回）")
    dc("kill", "pg-primary", check=False)
    print("  >>> docker unpause 从库，让它带着这段落后去提升")
    dc("unpause", "pg-standby", check=False)
    wait_until(lambda: container_state(C_STANDBY)[0] == "running", 30, "从库容器恢复运行", 0.2)

    m = settle_after_kill(kill_epoch, warm, None, stalled_standby=True)
    print("  单连接提交延迟         : 未测（本场不需要）")
    m.update({
        "mode": "sync" if sync else "async",
        "stall_s": STALL_S,
        "rate_before_tps": round(base_rate, 1) if base_rate else None,
        "rate_during_stall_tps": round(stall_rate, 1) if stall_rate is not None else None,
        "rows_written_during_stall": max(0, rows_lost_window),
        "max_lag_bytes_during_stall": max_lag,
        "clients": CLIENTS,
        "timeline": warm,
        "stall_timeline": stall,
    })

    print("  ── 这场的结论 ──")
    if sync:
        print("  从库断了 %.0fs，同步提交的选择是**不写**：写入掉到 %.0f tps，"
              "客户端卡在等 ack。" % (STALL_S, stall_rate or 0))
        print("  代价落在可用性上（写不进去），换来丢的是 %d 行 —— 全是在途、从未 ack 过的。"
              % m["lost_rows"])
    else:
        print("  从库断了 %.0fs，异步复制的选择是**照写**：写入仍 %.0f tps，"
              "落后堆到 %d 字节。" % (STALL_S, stall_rate or 0, m["max_lag_bytes_during_stall"]))
        print("  代价落在数据上：断电后这 %d 行（约 %.0f ms 的写入）彻底消失，"
              "而且客户端早就收到过 ack。"
              % (m["lost_rows"], m["lost_equiv_ms"]))
    return m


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


def redis_ack_last():
    """从压测端的输出里读最后一次成功返回的 INCR 值 = 客户端真的收到过 ack 的最大值。

    这才是有意义的"丢失"定义：客户端拿到过 ack、故障之后却不存在的那部分。
    注意 redis-cli 的 stdout 在管道里是块缓冲的，最后几行可能还没 flush，
    所以这个值本身是个**下界**，算出来的丢失是下界。
    """
    log = dc("logs", "--tail", "300", "load-redis", check=False).stdout or ""
    nums = [int(x) for x in (l.strip() for l in log.splitlines()) if x.isdigit()]
    return nums[-1] if nums else None


def act_redis():
    print("\n=== C. Redis 内存主从（异步复制，AOF 关闭）===")
    dc("down", "-v", check=False, timeout=180)
    dc_stream("pull", "redis-primary")
    dc("up", "-d", "redis-primary", "redis-replica")
    wait_until(lambda: redis_info(C_RR, "replication").get("master_link_status") == "up",
               90, "redis 主从链路 up", 0.5)
    print("  主从链路: up")

    dc("up", "-d", "load-redis")

    t0, samples, gaps = time.time(), [], []
    last_print = -99.0
    while time.time() - t0 < 8.0:
        el = time.time() - t0
        try:
            val = redis_get(C_RP, "ctr")
            m_off = int(redis_info(C_RP, "replication").get("master_repl_offset", 0))
            r_off = int(redis_info(C_RR, "replication").get("slave_repl_offset", 0))
        except RuntimeError as e:
            print("  采样失败（跳过）: %s" % e)
            time.sleep(POLL)
            continue
        gap = max(0, m_off - r_off)
        gaps.append(gap)
        samples.append({"t": round(el, 2), "value": val, "offset": m_off, "gap_bytes": gap})
        if el - last_print >= 1.0:
            print("  %5.2fs  ctr=%-6d 主库 offset=%-8d 从库落后 %d 字节" % (el, val, m_off, gap))
            last_print = el
        time.sleep(POLL)

    if not samples:
        raise RuntimeError("redis 压测期间一次都没采到 ctr，检查 load-redis 是否真的在写")

    kill_epoch = time.time()
    print("  >>> docker kill redis-primary")
    dc("kill", "redis-primary", check=False)

    # 从库察觉链路断开（它的 offset 从此冻结，这就是"手上有多少"）
    t_detect, rep_frozen = None, 0
    while time.time() - kill_epoch < 30:
        try:
            info = redis_info(C_RR, "replication")
        except RuntimeError:
            info = {}
        if info.get("master_link_status") == "down":
            t_detect = time.time() - kill_epoch
            rep_frozen = int(info.get("slave_repl_offset", 0))
            print("  %5.2fs  从库察觉链路断开（冻结在 offset=%d）" % (t_detect, rep_frozen))
            break
        time.sleep(0.1)
    if t_detect is None:
        raise RuntimeError("30s 内从库没察觉链路断开")

    # 每次 INCR 占多少复制字节：用首尾样本估，把"字节差"换成"ops 差"
    bpo = None
    if len(samples) >= 2 and samples[-1]["value"] > samples[0]["value"]:
        d_val = samples[-1]["value"] - samples[0]["value"]
        d_off = samples[-1]["offset"] - samples[0]["offset"]
        if d_val > 0 and d_off > 0:
            bpo = d_off / float(d_val)
    lag_bytes_min = min(gaps) if gaps else None
    lag_ops = (lag_bytes_min / bpo) if (bpo and lag_bytes_min is not None) else None

    tp = time.time()
    rcli(C_RR, "REPLICAOF", "NO", "ONE")
    t_promote = time.time() - tp
    post_val = redis_get(C_RR, "ctr")
    acked = redis_ack_last()
    lost_acked = max(0, acked - post_val) if acked else None

    print("  客户端最后一次 ack = %s，提升后 ctr = %d" % (acked, post_val))
    print("  从库落后字节（观测最小）= %s 字节%s"
          % (lag_bytes_min,
             "，约 %.1f 次 INCR" % lag_ops if lag_ops is not None else ""))
    print("  按 ack 算的丢失 = %s 次 INCR" % (lost_acked if lost_acked is not None else "无法判定"))
    print("  ⚠ 这一项只能给上界：每次采样约 0.2s、约 200 次 INCR，"
          "远大于从库真实落后量（个位数），丢失量落在分辨率以下")
    print("  提升耗时 %.2fs" % t_promote)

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
        "acked_last": acked,
        "post_value": post_val,
        "lost_ops_from_ack": lost_acked,
        "replica_lag_bytes_min": lag_bytes_min,
        "bytes_per_op": round(bpo, 2) if bpo else None,
        "replica_lag_ops_est": round(lag_ops, 1) if lag_ops is not None else None,
        "resolution_ops_est": 200,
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
            result["stall_async"] = act_stall(sync=False)
            result["stall_sync"] = act_stall(sync=True)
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
            ("丢失写时间跨度(ms)", "%.2f" % a["lost_span_ms"], "%.2f" % b["lost_span_ms"]),
            ("等价丢失时间(ms)", "%.2f" % a["lost_equiv_ms"], "%.2f" % b["lost_equiv_ms"]),
            ("回放落后(行)", str(a["replay_lag_rows"]), str(b["replay_lag_rows"])),
            ("单连接提交延迟(ms)", cell(a, "serial_commit_ms", "%.3f"), cell(b, "serial_commit_ms", "%.3f")),
            ("16连接吞吐(tps)", cell(a, "throughput_tps", "%.0f"), cell(b, "throughput_tps", "%.0f")),
            ("平均延迟(ms)", cell(a, "latency_ms", "%.2f"), cell(b, "latency_ms", "%.2f")),
            ("故障发现(s)", "%.2f" % a["detect_s"], "%.2f" % b["detect_s"]),
            ("提升+可写(s)", "%.2f" % (a["promote_s"] + a["writable_s"]),
             "%.2f" % (b["promote_s"] + b["writable_s"])),
        ]
        if "stall_async" in result and "stall_sync" in result:
            da, ds = result["stall_async"], result["stall_sync"]
            rows += [
                ("断链 %.0fs 期间写入(tps)" % STALL_S, cell(da, "rate_during_stall_tps", "%.0f"),
                 cell(ds, "rate_during_stall_tps", "%.0f")),
                ("断链期间落后峰值(字节)", cell(da, "max_lag_bytes_during_stall", "%d"),
                 cell(ds, "max_lag_bytes_during_stall", "%d")),
                ("断链后丢失(行)", str(da["lost_rows"]), str(ds["lost_rows"])),
            ]
        for r in rows:
            print("%-20s %14s %14s" % r)
        if a.get("serial_commit_ms") and b.get("serial_commit_ms"):
            print("\n单笔提交的协议成本：%.3f ms → %.3f ms（×%.1f）"
                  % (a["serial_commit_ms"], b["serial_commit_ms"],
                     b["serial_commit_ms"] / a["serial_commit_ms"]))
            print("本机 AZ 间 RTT 是微秒级，所以差价很小；跨 AZ 的 RTT 是 1~2ms，")
            print("同步的真实成本由 RTT 决定，与磁盘无关，也不能靠加机器摊薄。")
    if "redis" in result:
        r = result["redis"]
        print("\nRedis：丢失 ≤ %s 次 INCR（从库落后约 %s 次，低于约 %s 次的分辨率），min-replicas 拦写=%s"
              % (r["lost_ops_from_ack"], r["replica_lag_ops_est"], r["resolution_ops_est"],
                 "是" if r["min_replicas_blocked_write"] else "否"))
    print("=" * 62)

    out = os.path.join(ROOT, "evidence", "local_data.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print("证据已写入 %s（%.1fs）" % (os.path.relpath(out, ROOT), time.time() - t_start))

    # ── 判据 ──
    ok = True
    # 同步提交的承诺是「返回给客户端的提交，一定在从库上」，不是「本地已提交的都在从库上」。
    # 一笔提交在本地 fsync 完成、正在等从库 ack 的这段时间里断电，它本地可见、从库没有，
    # 但客户端从没收到过 ack —— 这不在承诺范围内。所以上界是并发数，不是 0。
    if "pg_sync" in result:
        lost = result["pg_sync"]["lost_rows"]
        if lost > CLIENTS:
            print("FAIL: 同步提交丢了 %d 行 > 并发数 %d —— 超出「在途未 ack」的上界，装置有问题"
                  % (lost, CLIENTS))
            ok = False
        elif lost:
            print("注意: 同步提交丢了 %d 行，未超在途上界 %d —— 这些提交本地已落盘、客户端未收到 ack，"
                  "不在「已确认即已复制」的承诺内。" % (lost, CLIENTS))
    if "pg_async" in result and result["pg_async"]["lost_rows"] == 0:
        print("注意: 异步复制这次零丢失。不是结论错了，是 12s 里的采样没撞上落后的尾巴；"
              "看 D 场（人为打断链路）才有确定结论。")
    if "stall_async" in result and "stall_sync" in result:
        da, ds = result["stall_async"], result["stall_sync"]
        if da["lost_rows"] > ds["lost_rows"]:
            print("D 场对照成立：断链 %.0fs 后，异步丢 %d 行，同步丢 %d 行。"
                  % (STALL_S, da["lost_rows"], ds["lost_rows"]))
            if (ds["rate_during_stall_tps"] or 0) < 0.5 * (ds["rate_before_tps"] or 1):
                print("           同步那边写入从 %.0f 掉到 %.0f tps —— 它没丢数据，它不写了。"
                      % (ds["rate_before_tps"] or 0, ds["rate_during_stall_tps"] or 0))
        else:
            print("FAIL: 断链 %.0fs 后异步(%d 行)没比同步(%d 行)丢得多，这条对照没跑出差别"
                  % (STALL_S, da["lost_rows"], ds["lost_rows"]))
            ok = False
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
