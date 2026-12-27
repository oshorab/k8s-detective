#!/usr/bin/env bash
# Install the sample app on the EKS cluster and write its credentials.
# Safe to re-run. EKS limits the credentials to 24 hours, so run it again if a
# session lasts longer than that.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/lib.sh
umask 077
[ -f .detective/eks/admin.kubeconfig ] || die "no EKS cluster here. Run ./scripts/aws-up.sh first."
install_app "$PWD/.detective/eks" k8s-detective-eks 24h
echo
echo "Use this cluster with: DETECTIVE_TARGET=eks uv run detective ..."
