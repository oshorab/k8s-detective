#!/usr/bin/env bash
# Delete the local kind cluster and its saved credentials.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
kind delete cluster --name k8s-detective --kubeconfig "$PWD/.detective/admin.kubeconfig"
rm -f .detective/admin.kubeconfig .detective/reader.kubeconfig
