#!/usr/bin/env bash
# The previous release must still run on the schema of this one: that is what a rollback is.
# Migrates an empty database with this checkout, then starts the previous release on it as its
# container does and runs one task. Needs ADMIN_DATABASE_URL and TEST_DATABASE_URL
# (scripts/ci/provision_postgres.sh) and the tags; PREVIOUS_RELEASE names another commit.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
PREVIOUS="${PREVIOUS_RELEASE:-$(git describe --tags --abbrev=0 --match 'v[0-9]*' HEAD^)}"
if ! git cat-file -e "$PREVIOUS:apps/api/src/api/db/compatibility.py" 2>/dev/null; then
    echo "$PREVIOUS cannot start on a newer schema: nothing to check until the next release."
    exit 0
fi

OLD="$(mktemp -d)"
PORT="${ROLLBACK_PORT:-8099}"
API=""
finish() {
    status=$?
    [ -z "$API" ] || kill "$API" 2>/dev/null || true
    [ "$status" -eq 0 ] || tail -40 "$OLD/api.log" 2>/dev/null || true
    rm -rf "$OLD"
    exit "$status"
}
trap finish EXIT

migrate() { MIGRATION_MAX_RETRIES=3 uv run --no-dev bash deploy/docker/migrate.sh; }
migrate
git archive "$PREVIOUS" | tar -x -C "$OLD"
cd "$OLD"
unset VIRTUAL_ENV
migrate

export DATABASE_URL="$TEST_DATABASE_URL" MAJORDOME_DEV_LOGIN=true MAJORDOME_MODEL_STUB=deterministic
export ENCRYPTION_MASTER_KEY=0123456789abcdef0123456789abcdef DEFAULT_SANDBOX_DRIVER=fake
PYTHONPATH=".:apps/api/src" uv run --no-dev uvicorn api.main:app --port "$PORT" >"$OLD/api.log" 2>&1 &
API=$!
URL="http://127.0.0.1:$PORT"
for _ in $(seq 1 60); do
    curl -fs "$URL/v1/ready" >"$OLD/ready.json" && break
    kill -0 "$API" || { echo "$PREVIOUS does not start on this schema" >&2; exit 1; }
    sleep 1
done
# Without its database it would run in memory and prove nothing.
grep -q connected "$OLD/ready.json" || { echo "$PREVIOUS runs without the database" >&2; exit 1; }

api() { # method, path, body
    curl -fsS -b "$OLD/cookies" -c "$OLD/cookies" -X "$1" "$URL$2" -H 'Content-Type: application/json' ${3:+-d "$3"}
}
api POST /api/auth/dev-login '{"username":"rollback","org_id":"default_org","roles":["member","admin"]}' >/dev/null
SESSION="$(api POST /v1/sessions '{"title":"Rolled back"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["session_id"])')"
api POST "/v1/sessions/$SESSION/turns" '{"prompt":"hello"}' >/dev/null
for _ in $(seq 1 60); do
    api GET "/v1/sessions/$SESSION" | grep -q '"role": *"assistant"' && { echo "$PREVIOUS runs on this schema."; exit 0; }
    sleep 1
done
echo "$PREVIOUS did not finish a turn on this schema" >&2
exit 1
