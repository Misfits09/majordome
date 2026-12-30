#!/usr/bin/env bash
# Follows the quickstart as a newcomer: an empty folder, the installer, one task in a real sandbox,
# a restart, an update and a restore. The stack once came up looking fine with no database and a web
# app that could not reach the API; rendering the Compose file does not show that, only using it does.
#
#   docker compose -f deploy/docker-compose.yml build   # to test this checkout, not the release
#   scripts/ci/smoke_quickstart.sh
set -euo pipefail

DEPLOY="$(cd "$(dirname "$0")/../../deploy" && pwd)"
WORK="$(mktemp -d)"
export MAJORDOME_PORT="${MAJORDOME_PORT:-7170}" MAJORDOME_GIT_PORT="${MAJORDOME_GIT_PORT:-7171}"
# Its own project, so it never touches a trial someone is using on this machine.
export COMPOSE_PROJECT_NAME="majordome-smoke-$$"
export MAJORDOME_MODEL_STUB=deterministic
URL="http://localhost:$MAJORDOME_PORT"

cd "$WORK"
finish() {
    status=$?
    cd "$WORK/majordome" 2>/dev/null || exit "$status"
    [ "$status" -eq 0 ] || docker compose logs --tail 60
    docker ps -aq --filter "name=sandbox_ctr_${SESSION:-none}" | xargs -r docker rm -f >/dev/null
    docker compose down -v >/dev/null 2>&1
    rm -rf "$WORK"
    exit "$status"
}
trap finish EXIT

api() { # method, path, [body]
    curl -fsS -b "$WORK/cookies" -c "$WORK/cookies" -X "$1" "$URL$2" -H 'Content-Type: application/json' ${3:+-d "$3"}
}
field() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

MAJORDOME_SOURCE="file://$DEPLOY" sh <"$DEPLOY/install.sh"
cd majordome

[ "$(api GET /v1/ready | field "['database']['detail']")" = connected ] || { echo "The API runs without its database" >&2; exit 1; }
api POST /api/auth/dev-login '{"username":"newcomer","org_id":"default_org","roles":["member","admin"]}' >/dev/null
curl -fsS -b "$WORK/cookies" "$URL/chat/draft" -o /dev/null

SESSION="$(api POST /v1/sessions '{"title":"Quickstart"}' | field "['session_id']")"
# Cloning goes sandbox -> host -> gateway -> API -> GitHub: every hop a quickstart needs.
PROMPT='[stub:call clone_repository {\"repository\": \"octocat/Hello-World\"}]'
api POST "/v1/sessions/$SESSION/turns" "{\"prompt\": \"$PROMPT\", \"permission_mode\": \"auto\"}" >/dev/null
for _ in $(seq 1 90); do
    api GET "/v1/sessions/$SESSION" >session.json
    grep -q 'Cloned octocat/Hello-World' session.json && break
    sleep 2
done
grep -q 'Cloned octocat/Hello-World' session.json || { echo "The agent could not clone a public repository" >&2; cat session.json; exit 1; }

docker compose restart backend >/dev/null 2>&1
docker compose up -d --wait >/dev/null 2>&1
api GET "/v1/sessions/$SESSION" >session.json
grep -q 'Cloned octocat/Hello-World' session.json || { echo "The conversation was lost in a restart" >&2; exit 1; }

# Running it again updates, and saves the database first; a saved database can be gone back to.
cd "$WORK"
MAJORDOME_SOURCE="file://$DEPLOY" sh <"$DEPLOY/install.sh"
DUMP="$(ls majordome/backups/majordome-*.dump)"
api DELETE "/v1/sessions/$SESSION" >/dev/null
sh -s -- restore "$DUMP" <"$DEPLOY/install.sh"
api GET "/v1/sessions/$SESSION" >session.json
grep -q 'Cloned octocat/Hello-World' session.json || { echo "The restored database lacks the conversation" >&2; exit 1; }
echo "The quickstart works."
