#!/usr/bin/env bash
set -euo pipefail
kubectl delete pod load --ignore-not-found 2>/dev/null || true
kind delete cluster --name tccp
