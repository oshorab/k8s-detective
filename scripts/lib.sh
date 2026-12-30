# Shared by setup-cluster.sh and aws-app.sh. Run from the repository root.

die() { echo "error: $*" >&2; exit 1; }

admin() { kubectl --kubeconfig "$STATE_DIR/admin.kubeconfig" "$@"; }

write_kubeconfig() { # service account, output file
  local token server ca
  server=$(admin config view --minify -o jsonpath='{.clusters[0].cluster.server}')
  ca=$(admin config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
  token=$(admin -n detective-system create token "$1" --duration="$TOKEN_LIFE")
  cat > "$2" <<YAML
apiVersion: v1
kind: Config
current-context: $1
clusters:
  - name: $CLUSTER_NAME
    cluster:
      server: $server
      certificate-authority-data: $ca
users:
  - name: $1
    user:
      token: $token
contexts:
  - name: $1
    context: {cluster: $CLUSTER_NAME, user: $1}
YAML
}

can() { kubectl --kubeconfig "$STATE_DIR/reader.kubeconfig" auth can-i "$@" --all-namespaces 2>/dev/null || true; }

# Install the sample app and the reader and fixer accounts, then check that the
# reader really is read-only.
install_app() { # state directory, cluster name, token lifetime
  STATE_DIR=$1 CLUSTER_NAME=$2 TOKEN_LIFE=$3
  local app denied

  echo "==> Applying read-only access and the sample app"
  admin apply -f cluster/rbac.yaml -f cluster/sample-app.yaml -f cluster/fixer-rbac.yaml >/dev/null
  for app in checkout storefront; do
    admin -n shop rollout status "deployment/$app" --timeout=180s
  done
  admin -n detective-system wait --for=condition=Ready pod/dns-debug --timeout=180s

  echo "==> Writing the reader and fixer credentials"
  write_kubeconfig detective-reader "$STATE_DIR/reader.kubeconfig"
  write_kubeconfig detective-fixer "$STATE_DIR/fixer.kubeconfig"

  echo "==> Checking the guardrails"
  [ "$(can list pods)" = yes ] || die "the reader cannot list pods"
  for denied in "get secrets" "delete pods" "patch deployments" "create pods"; do
    # shellcheck disable=SC2086  # split into verb and resource on purpose
    [ "$(can $denied)" = no ] || die "the reader can '$denied', but must not"
  done
  echo "    reads allowed; secrets and writes denied"
}
