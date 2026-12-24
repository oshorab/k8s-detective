#!/usr/bin/env bash
# Create (or repair) the local kind cluster, sample app, and read-only access.
# Safe to re-run. Writes only to .detective/, never to ~/.kube/config.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
CLUSTER=k8s-detective
STATE="$PWD/.detective"
ADMIN="$STATE/admin.kubeconfig"
READER="$STATE/reader.kubeconfig"

die() { echo "error: $*" >&2; exit 1; }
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

admin() { kubectl --kubeconfig "$ADMIN" "$@"; }

echo "==> Applying read-only access and the sample app"
admin apply -f cluster/rbac.yaml -f cluster/sample-app.yaml >/dev/null
for app in checkout storefront; do
  admin -n shop rollout status "deployment/$app" --timeout=180s
done

echo "==> Writing the read-only kubeconfig"
server=$(admin config view --minify -o jsonpath='{.clusters[0].cluster.server}')
ca=$(admin config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
token=$(admin -n detective-system create token detective-reader --duration=720h)
cat > "$READER" <<YAML
apiVersion: v1
kind: Config
current-context: reader
clusters:
  - name: $CLUSTER
    cluster:
      server: $server
      certificate-authority-data: $ca
users:
  - name: reader
    user:
      token: $token
contexts:
  - name: reader
    context: {cluster: $CLUSTER, user: reader}
YAML

echo "==> Checking the guardrails"
can() { kubectl --kubeconfig "$READER" auth can-i "$@" --all-namespaces 2>/dev/null || true; }
[ "$(can list pods)" = yes ] || die "the reader cannot list pods"
for denied in "get secrets" "delete pods" "patch deployments" "create pods"; do
  # shellcheck disable=SC2086  # split into verb and resource on purpose
  [ "$(can $denied)" = no ] || die "the reader can '$denied', but must not"
done
echo "    reads allowed; secrets and writes denied"
echo
echo "Ready. Next: uv run detective scenario list"
