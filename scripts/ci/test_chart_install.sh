#!/usr/bin/env bash
# Install the chart as it stands on a throwaway k3d cluster, with its bundled database, then use it
# once through the web app. Needs docker, k3d, kubectl, helm, curl and the images
# majordome-backend:ci, majordome-frontend:ci and majordome-sandbox:ci. Uses its own kubeconfig;
# never touches the current context.
set -euo pipefail

CLUSTER="chart-install-$$"
WORK="$(mktemp -d)"
export KUBECONFIG="$WORK/kubeconfig"
NS=majordome
PORT="${PORT:-3900}"
FORWARD=""

finish() {
    status=$?
    if [ "$status" -ne 0 ]; then
        kubectl -n "$NS" get pods -o wide >&2 || true
        kubectl -n agent-sandboxes get pods,pvc >&2 || true
        kubectl -n "$NS" logs -l app.kubernetes.io/component=backend --all-containers --tail=80 >&2 || true
    fi
    [ -z "$FORWARD" ] || kill "$FORWARD" 2>/dev/null || true
    k3d cluster delete "$CLUSTER" >/dev/null 2>&1 || true
    rm -rf "$WORK"
    exit "$status"
}
trap finish EXIT

k3d cluster create "$CLUSTER" --kubeconfig-update-default=false --kubeconfig-switch-context=false \
    --no-lb --wait --timeout 180s >/dev/null
k3d kubeconfig get "$CLUSTER" >"$KUBECONFIG"
# A finished tarball each, and ask the node: a streamed import can be cut short with exit 0.
for image in majordome-backend majordome-frontend majordome-sandbox; do
    docker save "$image:ci" -o "$WORK/$image.tar"
    k3d image import "$WORK/$image.tar" -c "$CLUSTER" >/dev/null
    docker exec "k3d-$CLUSTER-server-0" crictl inspecti "$image:ci" >/dev/null 2>&1 ||
        { echo "$image:ci is not in the k3d node" >&2; exit 1; }
    rm "$WORK/$image.tar"
done

cat >"$WORK/values.yaml" <<'VALUES'
global:
  domain: localhost
auth:
  sessionSecret: "ci-only-session-secret-0123456789abcdef0123456789"
  initialAdminEmail: admin@example.com
  local:
    enabled: true
    initialAdminPassword: "ci-only-first-password-0123"
backend:
  encryption:
    masterKey: "ci-only-master-key-0123456789abcdef"
  image: {repository: majordome-backend, tag: ci, pullPolicy: Never}
  env:
    MAJORDOME_MODEL_STUB: deterministic
frontend:
  replicas: 1
  image: {repository: majordome-frontend, tag: ci, pullPolicy: Never}
mcpRunner:
  enabled: false
ingress:
  enabled: false
sandbox:
  defaultImage: majordome-sandbox:ci
VALUES

helm install majordome deploy/helm/platform --namespace "$NS" --create-namespace \
    --values "$WORK/values.yaml" >/dev/null
kubectl -n "$NS" wait --for=condition=Available deployment --all --timeout=10m
kubectl -n "$NS" port-forward \
    "$(kubectl -n "$NS" get service -l app.kubernetes.io/component=frontend -o name)" \
    "$PORT:3000" >/dev/null &
FORWARD=$!
for _ in $(seq 1 30); do
    curl -fsS -o /dev/null --max-time 5 "http://localhost:$PORT/login" 2>/dev/null && break
    sleep 2
done
scripts/ci/check_first_use.sh "http://localhost:$PORT" admin@example.com ci-only-first-password-0123
