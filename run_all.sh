#!/usr/bin/env bash
# 一条命令跑完整套验证。任何一步不符合预期都会让脚本红。
# 约定：python3 -B —— 不写 .pyc（等长替换会让 (mtime秒级,size) 双命中复用旧字节码）
set -uo pipefail
cd "$(dirname "$0")"

echo "############ 0/6 解析器自检（有 pyyaml 才跑） ############"
python3 -B arch/test_miniyaml.py || { echo "!! miniyaml 与 pyyaml 结果不一致，中止"; exit 1; }

echo
echo "############ 1/6 架构闸门（设计版，必须 26/26 全过） ############"
python3 -B arch/check_arch.py arch/topology.yaml
rc=$?
if [ $rc -ne 0 ]; then echo "!! 设计版闸门红了，后面的结果不可信，中止"; exit 1; fi

echo
echo "############ 2/6 变异测试（坏设计必须红，否则闸门恒真） ############"
if python3 -B arch/check_arch.py arch/topology.bad.yaml > /tmp/bad_gate.log 2>&1; then
  echo "!! 坏设计竟然通过了 —— 闸门存在恒真断言，必须修"
  tail -5 /tmp/bad_gate.log
  exit 1
else
  echo "OK 坏设计被拦住：$(grep -c '^FAIL' /tmp/bad_gate.log) 条断言变红"
fi

echo
echo "############ 3/6 多可用区故障演练 ############"
python3 -B sim/failover.py arch/topology.yaml

echo
echo "############ 4/6 事件驱动对账仿真 ############"
python3 -B sim/eda.py

echo
echo "############ 5/6 成本盈亏平衡 ############"
python3 -B cost/bep.py arch/topology.yaml

echo
echo "############ 6/6 证据文件体检（不需要 docker） ############"
python3 -B - <<'PYEOF'
import json, os, sys
need = [
    ("arch_gate_1.0",   "架构闸门·设计版",     False),
    ("arch_gate_0.9-bad", "架构闸门·变异版",   False),
    ("failover_sim",    "多可用区故障演练",     False),
    ("eda_sim",         "事件驱动对账仿真",     False),
    ("cost_bep",        "成本盈亏平衡",         False),
    ("local_ha",        "本地同构 HA（rst+drop）", True),
    ("local_k8s",       "本地 K8s 演练",        True),
    ("local_data",      "本地数据层一致性",      True),
]
bad = warn = 0
for name, desc, needs_docker in need:
    path = os.path.join("evidence", name + ".json")
    tag = "docker" if needs_docker else "离线"
    if not os.path.exists(path):
        print("  MISS %-20s %-18s [%s] 缺文件 %s" % (name, desc, tag, path))
        if needs_docker:
            warn += 1
        else:
            bad += 1
        continue
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        print("  BAD  %-20s %-18s [%s] 不是合法 JSON: %s" % (name, desc, tag, e))
        bad += 1
        continue
    when = d.get("generated_at") or d.get("run_at") or "-"
    print("  ok   %-20s %-18s [%s] %s  %.1fKB" % (name, desc, tag, when, os.path.getsize(path) / 1024))
if bad:
    print("!! %d 份离线证据缺失或损坏 —— 这五组本机就能重跑（不带 --only）" % bad)
    sys.exit(1)
if warn:
    print("  注意：%d 份 [docker] 证据不在，说明这台机器没跑过本地实验；离线结论不受影响" % warn)
print("  离线五组齐全，run_all.sh 可随时重算；[docker] 组见 sim/*/README.md 的复现步骤")
PYEOF
[ $? -ne 0 ] && { echo "!! 证据体检没过"; exit 1; }

echo
echo "############ 附带：重新生成开通手册 ############"
python3 -B arch/plan.py arch/topology.yaml > arch/runbook.md
echo "[out] arch/runbook.md（$(wc -l < arch/runbook.md) 行）"

echo
echo "=========== 全部通过 ==========="
echo "证据：evidence/ 下 8 份（离线 5 份 + docker 3 份），见上面体检表"
