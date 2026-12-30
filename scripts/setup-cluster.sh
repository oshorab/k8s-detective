#!/usr/bin/env bash
# Create (or repair) the local kind cluster, sample app, and read-only access.
# Safe to re-run. Writes only to .detective/, never to ~/.kube/config.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
CLUSTER=k8s-detective
STATE="$PWD/.detective"
ADMIN="$STATE/admin.kubeconfig"

source scripts/lib.sh
for tool in docker kind kubectl; do
  command -v "$tool" >/dev/null || die "$tool is not installed (brew install kind kubectl)"
done
docker info >/dev/null 2>&1 || die "Docker is not running. Start Docker Desktop or OrbStack."

umask 077
mkdir -p "$STATE"

if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  echo "==> Using existing cluster $CLUSTER"
  kind export kubeconfig --name "$CLUSTER" --kubeconfig "$ADMIN" >/dev/null 2>&1
else
  echo "==> Creating cluster $CLUSTER"
  kind create cluster --config cluster/kind-config.yaml --kubeconfig "$ADMIN" --wait 120s
fi

echo "==> Applying the cluster DNS config"
# kind created this ConfigMap without kubectl's bookkeeping, so hide that warning.
kubectl --kubeconfig "$ADMIN" apply -f cluster/coredns.yaml >/dev/null 2>&1

install_app "$STATE" "$CLUSTER" 720h
echo
echo "Ready. Next: uv run detective scenario list"
