#!/usr/bin/env bash
# What a new installation is for: its first administrator signs in, sets their own password,
# starts a session and the agent runs one command in a sandbox.
# Usage: check_first_use.sh URL EMAIL INITIAL_PASSWORD   (the server runs the stub model)
set -euo pipefail

URL="$1" EMAIL="$2" PASSWORD="$3"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

api() { # method, path, [body]
    curl -fsS --max-time 60 -b "$WORK/cookies" -c "$WORK/cookies" -X "$1" "$URL$2" \
        -H 'Content-Type: application/json' ${3:+-d "$3"}
}
field() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

signed_in="$(api POST /api/auth/local/login "{\"email\": \"$EMAIL\", \"password\": \"$PASSWORD\"}")"
if [ "$(field '["must_change_password"]' <<<"$signed_in")" = True ]; then
    api POST /api/auth/local/password \
        "{\"current_password\": \"$PASSWORD\", \"new_password\": \"$PASSWORD-changed\"}" >/dev/null
fi

session="$(api POST /v1/sessions '{"title": "First use"}' | field '["session_id"]')"
# The number is computed in the sandbox, so finding it proves the command ran there.
# shellcheck disable=SC2016
api POST "/v1/sessions/$session/turns" \
    '{"prompt": "[stub:call bash_exec {\"command\": \"echo first-use-$((40 + 2))\"}]", "permission_mode": "auto"}' \
    >/dev/null
for _ in $(seq 1 150); do
    api GET "/v1/sessions/$session/turns" >"$WORK/turns.json"
    grep -q "${EXPECTED_OUTPUT-first-use-42}" "$WORK/turns.json" &&
        [ "$(api GET "/v1/sessions/$session" | field '["is_processing"]')" = False ] &&
        { echo "First use works: signed in, and the agent ran a command in session $session."; exit 0; }
    sleep 2
done
echo "The agent's command did not run in a sandbox:" >&2
head -c 4000 "$WORK/turns.json" >&2
exit 1
