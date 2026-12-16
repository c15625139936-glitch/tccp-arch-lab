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
echo "############ 附带：重新生成开通手册 ############"
python3 -B arch/plan.py arch/topology.yaml > arch/runbook.md
echo "[out] arch/runbook.md（$(wc -l < arch/runbook.md) 行）"

echo
echo "=========== 全部通过 ==========="
echo "证据：evidence/arch_gate_1.0.json / arch_gate_0.9-bad.json / failover_sim.json / eda_sim.json / cost_bep.json"
