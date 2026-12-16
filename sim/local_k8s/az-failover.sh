#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

MODE="${1:-drain}"

NODE_B=$(kubectl get nodes -l topology.kubernetes.io/zone=az-b -o jsonpath='{.items[0].metadata.name}')
if [ -z "$NODE_B" ]; then
  echo "找不到 az-b 节点"; exit 1
fi

if [ "$MODE" = "--restore" ]; then
  echo "恢复 $NODE_B"
  kubectl uncordon "$NODE_B"
  kubectl get nodes -L topology.kubernetes.io/zone
  exit 0
fi

echo "== 模拟 az-b 整体故障：cordon + drain $NODE_B =="
kubectl cordon "$NODE_B"
kubectl drain "$NODE_B" --ignore-daemonsets --delete-emptydir-data --timeout=180s

echo ""
echo "== 观察 pod 迁移（每 5s 一行，共 30s）=="
for i in $(seq 1 6); do
  printf "  pods: "
  kubectl get pods -l app=php-apache -o custom-columns=\
N:.spec.nodeName --no-headers 2>/dev/null | sort | uniq -c | tr '\n' ' '
  echo ""
  sleep 5
done

echo ""
echo "== 按可用区统计 =="
kubectl get pods -l app=php-apache -o custom-columns=\
NAME:.metadata.name,NODE:.spec.nodeName --no-headers 2>/dev/null \
| awk '{print $2}' | while read -r n; do
    kubectl get node "$n" -o jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}'; echo ""
  done | sort | uniq -c

echo ""
echo "要点："
echo "  1. PDB minAvailable=1 让 drain 不会一次清空，滚动驱逐、边起边停。"
echo "  2. topologySpreadConstraints 只能让调度\"尽量\"均匀；az-b 没了以后"
echo "     所有副本被迫挤在 az-a —— 这就是 N-1 余量被吃掉的样子，"
echo "     和 sim/failover.py 里 S5 单可用区场景是同一件事。"
echo "  3. 恢复：bash az-failover.sh --restore"
