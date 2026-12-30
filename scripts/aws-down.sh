#!/usr/bin/env bash
# Delete the EKS cluster, then look for anything still running.
# Terraform lists what it will delete and waits for you to type "yes".
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
ADMIN="$PWD/.detective/eks/admin.kubeconfig"

die() { echo "error: $*" >&2; exit 1; }
[ -f infra/eks/terraform.tfstate ] || die "no Terraform state here, so nothing to delete from this folder"
aws sts get-caller-identity >/dev/null || die "not signed in to AWS"
region=$(terraform -chdir=infra/eks output -raw region 2>/dev/null) || region=us-east-2

# Kubernetes creates load balancers and disks that Terraform doesn't know about.
# Remove those first, or they keep billing after the cluster is gone.
if [ -f "$ADMIN" ] && kubectl --kubeconfig "$ADMIN" --request-timeout=15s get nodes >/dev/null 2>&1; then
  read -r -p "Delete all ingresses, load balancers and volumes in the EKS cluster? [y/N] " answer
  [ "$answer" = y ] || die "stopped; the cluster is STILL RUNNING and billing"
  kubectl --kubeconfig "$ADMIN" delete ingress --all --all-namespaces --timeout=300s
  kubectl --kubeconfig "$ADMIN" get services --all-namespaces \
    -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.namespace} {.metadata.name}{"\n"}{end}' |
    while read -r namespace service; do
      kubectl --kubeconfig "$ADMIN" -n "$namespace" delete service "$service" --timeout=300s </dev/null
    done
  # A volume in use can't be deleted, so stop the sample app first.
  kubectl --kubeconfig "$ADMIN" delete namespace shop --ignore-not-found --timeout=300s
  kubectl --kubeconfig "$ADMIN" delete pvc --all --all-namespaces --timeout=300s
  # The disks themselves are deleted a little later, while the cluster still exists.
  if [ -n "$(kubectl --kubeconfig "$ADMIN" get pv --output name)" ]; then
    kubectl --kubeconfig "$ADMIN" wait --for=delete pv --all --timeout=180s
  fi
else
  echo "warning: can't reach the cluster, so check the list at the end carefully" >&2
fi

terraform -chdir=infra/eks destroy
rm -f .detective/eks/*.kubeconfig .detective/eks/aws.json .detective/eks/scenario.json .detective/eks/aws-failure

echo
echo "==> Still in $region (includes anything of yours unrelated to this project)"
left=0
show() { # label, then an aws command that prints ids
  local label=$1 ids
  shift
  ids=$(aws --region "$region" --output text "$@") || die "could not check $label; look in the AWS console"
  if [ -n "$ids" ] && [ "$ids" != None ]; then
    echo "    $label: $ids"
    left=1
  fi
}
show "EKS clusters" eks list-clusters --query 'clusters[]'
show "EC2 instances" ec2 describe-instances --query 'Reservations[].Instances[].InstanceId' \
  --filters Name=instance-state-name,Values=pending,running,stopping,stopped
show "Load balancers" elbv2 describe-load-balancers --query 'LoadBalancers[].LoadBalancerName'
show "Classic load balancers" elb describe-load-balancers --query 'LoadBalancerDescriptions[].LoadBalancerName'
show "Disks" ec2 describe-volumes --query 'Volumes[].VolumeId'
show "NAT gateways" ec2 describe-nat-gateways --query 'NatGateways[].NatGatewayId' \
  --filter Name=state,Values=pending,available
show "Elastic IPs" ec2 describe-addresses --query 'Addresses[].PublicIp'
if [ "$left" = 0 ]; then
  echo "    nothing"
else
  echo "Anything above may still be billing."
fi
