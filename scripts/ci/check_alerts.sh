#!/usr/bin/env bash
# Replays traffic over the alert rules the chart installs. Uses promtool, or its image.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cp "$ROOT/deploy/helm/platform/files/alerts.yaml" "$ROOT/tests/observability/alerts_test.yaml" "$WORK"
chmod -R a+rX "$WORK"
if command -v promtool >/dev/null; then
    cd "$WORK"
    promtool check rules alerts.yaml
    promtool test rules alerts_test.yaml
else
    # Standard input and not a mount: a Docker in a virtual machine does not see every folder.
    tar -C "$WORK" -cf - . | docker run --rm -i --entrypoint sh "${PROMETHEUS_IMAGE:-prom/prometheus:v3.5.0}" -c \
        'mkdir /tmp/rules && cd /tmp/rules && tar -xf - && promtool check rules alerts.yaml && promtool test rules alerts_test.yaml'
fi
