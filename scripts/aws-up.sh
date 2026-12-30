#!/usr/bin/env bash
# Create the EKS cluster. THIS COSTS MONEY for every hour it exists.
# Terraform lists what it will create and waits for you to type "yes".
# Finish every session with scripts/aws-down.sh.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
ADMIN="$PWD/.detective/eks/admin.kubeconfig"

die() { echo "error: $*" >&2; exit 1; }
for tool in aws terraform kubectl docker uv; do
  command -v "$tool" >/dev/null || die "$tool is not installed"
done
account=$(aws sts get-caller-identity --query Account --output text) \
  || die "not signed in to AWS"

echo "AWS account: $account"
echo "Cost: roughly \$0.30 an hour, about \$7 a day if you forget it."
read -r -p "Is this your personal account, on the free plan or with a spend limit or budget alert set? [y/N] " answer
[ "$answer" = y ] || die "stopped; nothing was created"

terraform -chdir=infra/eks init -input=false
terraform -chdir=infra/eks apply

name=$(terraform -chdir=infra/eks output -raw cluster_name)
region=$(terraform -chdir=infra/eks output -raw region)
umask 077
mkdir -p "$(dirname "$ADMIN")"
aws eks update-kubeconfig --name "$name" --region "$region" --kubeconfig "$ADMIN" >/dev/null
# Tells the agent's AWS tools which cluster to read and which role to use.
cat > .detective/eks/aws.json <<JSON
{
  "region": "$region",
  "cluster_name": "$name",
  "reader_role_arn": "$(terraform -chdir=infra/eks output -raw reader_role_arn)"
}
JSON
terraform -chdir=infra/eks output -json scenario_values > .detective/eks/scenario.json
aws eks update-kubeconfig --name "$name" --region "$region" --kubeconfig .detective/eks/deployer.kubeconfig \
  --role-arn "$(terraform -chdir=infra/eks output -json scenario_values | uv run python -c 'import json, sys; print(json.load(sys.stdin)["deployer_role_arn"])')" >/dev/null
rm -f .detective/eks/aws-failure # the apply above put every AWS setting right
kubectl --kubeconfig "$ADMIN" wait --for=condition=Ready nodes --all --timeout=180s

./scripts/aws-app.sh

echo
echo "Ready, and billing. When you finish: ./scripts/aws-down.sh"
