#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "== 加压（busybox 无限循环打 Service）=="
kubectl delete pod load --ignore-not-found >/dev/null 2>&1 || true
kubectl run load --image=busybox:1.36 --restart=Never -- \
  sh -c 'while true; do wget -q -O- http://php-apache; done'

echo "等 10s 让请求打满…"
sleep 10

echo ""
echo "== 观察 HPA 扩容（每 10s 一行，共 90s）=="
for i in $(seq 1 9); do
  kubectl get hpa php-apache --no-headers 2>/dev/null || true
  printf "  pods: "
  kubectl get pods -l app=php-apache -o custom-columns=\
N:.spec.nodeName --no-headers 2>/dev/null | sort | uniq -c | tr '\n' ' '
  echo ""
  sleep 10
done

echo ""
echo "== 当前分布（按可用区）=="
kubectl get pods -l app=php-apache -o custom-columns=\
NAME:.metadata.name,NODE:.spec.nodeName --no-headers 2>/dev/null \
| awk '{print $2}' | while read -r n; do
    kubectl get node "$n" -o jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}'; echo ""
  done | sort | uniq -c

echo ""
echo "HPA 应该在 30~60s 内从 2 扩到 6。扩容有上限是因为 maxReplicas=6，"
echo "不是因为节点扛得住——这正好对上 topology.yaml 里\"每节点 90qps\"的容量假设。"
echo ""
echo "清理压力源：kubectl delete pod load"
