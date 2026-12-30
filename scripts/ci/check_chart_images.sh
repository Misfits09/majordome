#!/usr/bin/env bash
# Every third-party image the chart names must still exist, for amd64 and arm64. The platform's
# own images are published by the release that names them, so they are not asked for.
set -euo pipefail

images=$(helm template check deploy/helm/platform -f deploy/helm/platform/ci/values.yaml \
    --set sandbox.snapshots.backup.enabled=true |
    sed -n 's/^ *image: *"\{0,1\}\([^" ]*\)"\{0,1\} *$/\1/p' | grep -v '^ghcr.io/misfits09/' | sort -u)

[ -n "$images" ] || { echo "no image found in the rendered chart" >&2; exit 1; }
for image in $images; do
    platforms=$(docker buildx imagetools inspect "$image") || {
        echo "$image does not resolve" >&2
        exit 1
    }
    for arch in linux/amd64 linux/arm64; do
        grep -q "$arch" <<<"$platforms" || { echo "$image has no $arch build" >&2; exit 1; }
    done
    echo "$image: ok"
done
