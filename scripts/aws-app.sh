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

echo "==> Building the receipts image and pushing it to ECR"
value() { uv run python -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$1" "$2"; }
region=$(value .detective/eks/aws.json region)
repository=$(value .detective/eks/scenario.json receipts_repository)
# The nodes are x86, whatever this computer is.
docker build --quiet --platform linux/amd64 --provenance=false --tag "$repository:1" cluster/receipts
# Keep the short-lived ECR password out of your own Docker settings.
login=$(mktemp -d)
trap 'rm -rf "$login"' EXIT
DOCKER_HOST=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
export DOCKER_HOST
aws ecr get-login-password --region "$region" |
  docker --config "$login" login --username AWS --password-stdin "${repository%%/*}" >/dev/null 2>&1
docker --config "$login" push --quiet "$repository:1"

echo "==> Installing the parts of the app that use AWS"
DETECTIVE_TARGET=eks uv run detective scenario reset
echo
echo "Use this cluster with: DETECTIVE_TARGET=eks uv run detective ..."
