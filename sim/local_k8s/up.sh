#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "== 0. 环境检查 =="
for c in kind kubectl docker; do
  if ! command -v "$c" >/dev/null 2>&1; then
    echo "缺 $c。macOS: brew install $c"
    exit 1
  fi
done
kind version
kubectl version --client 2>/dev/null | head -1

echo ""
echo "== 1. 创建 3 节点集群（control-plane + az-a + az-b）=="
if kind get clusters 2>/dev/null | grep -qx tccp; then
  echo "集群 tccp 已存在，跳过创建"
else
  kind create cluster --name tccp --config kind-config.yaml --wait 180s
fi

echo ""
echo "== 2. 节点与 AZ 标签 =="
kubectl get nodes -L topology.kubernetes.io/zone,pool

echo ""
echo "== 3. 装 metrics-server（HPA 依赖）=="
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
kubectl -n kube-system patch deployment metrics-server --type=json \
  -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]' 2>/dev/null \
  || echo "补丁已存在或无需补丁"
kubectl -n kube-system rollout status deployment/metrics-server --timeout=240s

echo ""
echo "== 4. 部署应用 + HPA + PDB =="
kubectl apply -f app.yaml
kubectl rollout status deployment/php-apache --timeout=180s

echo ""
echo "== 5. 初始分布（应当 az-a / az-b 各一个）=="
kubectl get pods -l app=php-apache -o custom-columns=\
NAME:.metadata.name,NODE:.spec.nodeName,STATUS:.status.phase

echo ""
echo "== 6. 等 HPA 拿到指标（最多 150s）=="
for i in $(seq 1 30); do
  cur=$(kubectl get hpa php-apache -o jsonpath='{.status.currentMetrics[0].resource.current.averageUtilization}' 2>/dev/null || true)
  if [ -n "$cur" ]; then
    echo "HPA 已出指标: CPU 平均 ${cur}%（目标 50%）"
    break
  fi
  printf '.'
  sleep 5
done

echo ""
echo "完成。下一步："
echo "  bash load.sh          # 加压，看 HPA 扩到 6 个"
echo "  bash az-failover.sh   # 模拟 az-b 整体故障，看 pod 全迁到 az-a"
echo "  bash down.sh          # 全部清理"
