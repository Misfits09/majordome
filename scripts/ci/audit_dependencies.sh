#!/usr/bin/env bash
# Fail when a locked dependency, Python or Node, has a known vulnerability.
set -euo pipefail
cd "$(dirname "$0")/../.."

requirements=$(mktemp)
trap 'rm -f "$requirements"' EXIT
uv export --frozen --quiet --all-packages --all-groups --all-extras --no-emit-workspace \
    --format requirements-txt --output-file "$requirements"
uvx pip-audit==2.10.1 --disable-pip --require-hashes --requirement "$requirements"

pnpm audit
