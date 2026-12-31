#!/usr/bin/env bash
set -e

APP_ID=10001

# A container that starts as root (Compose, docker run) hands its files over and goes on as an
# unprivileged user. Kubernetes starts it as that user directly.
drop_privileges() {
    [ "$(id -u)" = 0 ] || return 0
    case "$(printf '%s' "${MAJORDOME_RUN_AS_ROOT:-}" | tr '[:upper:]' '[:lower:]')" in
        true | 1 | yes) return 0 ;;
    esac

    local data="${MAJORDOME_ATTACHMENTS_DIR:-}" socket=/var/run/docker.sock groups="$APP_ID"
    case "${DOCKER_HOST:-}" in
        unix://*) socket="${DOCKER_HOST#unix://}" ;;
    esac
    # The Docker driver speaks to the daemon through its socket: take the socket's group.
    if [ -S "$socket" ]; then
        groups="$groups,$(stat -c %g "$socket")"
    fi
    # Releases up to 0.20.0 ran as root: what they wrote changes owner once.
    if [ -n "$data" ] && [ -d "$data" ] && [ -n "$(find "$data" ! -user "$APP_ID" -print -quit)" ]; then
        chown -R "$APP_ID:$APP_ID" "$data" || echo "[backend] could not take over $data" >&2
    fi

    local as_app=(setpriv --reuid="$APP_ID" --regid="$APP_ID" --groups="$groups")
    # Never trade a working install for a broken one.
    if ! "${as_app[@]}" sh -c '{ [ ! -d "$1" ] || [ -w "$1" ]; } && { [ ! -S "$2" ] || [ -w "$2" ]; }' \
        sh "$data" "$socket"; then
        echo "[backend] WARNING: staying root: user $APP_ID cannot write ${data:-its files} or use $socket." >&2
        return 0
    fi
    HOME=/home/majordome exec "${as_app[@]}" "$0" "$@"
}

drop_privileges "$@"

# Single-container deployments (compose, local) migrate on start. Kubernetes runs the same
# script in an init container and sets MAJORDOME_RUN_MIGRATIONS=false here, so replicas never
# race each other or hold schema-owner credentials longer than necessary.
if [ "${MAJORDOME_RUN_MIGRATIONS:-true}" != "false" ]; then
    /app/deploy/docker/migrate.sh
fi

echo "[backend] Starting Majordome Control Plane: $@"
exec "$@"
