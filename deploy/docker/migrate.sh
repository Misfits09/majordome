#!/usr/bin/env bash
# Apply database migrations as the schema owner. Safe to run from many replicas at once:
# Alembic's env.py serialises runs with a PostgreSQL advisory lock.
set -euo pipefail

MIGRATION_URL="${ADMIN_DATABASE_URL:-${DATABASE_URL:-}}"
if [ -z "$MIGRATION_URL" ]; then
    mode=$(printf '%s' "${ENVIRONMENT:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
    case "$(printf '%s' "${MAJORDOME_ALLOW_IN_MEMORY_STORE:-}" | tr '[:upper:]' '[:lower:]')" in
        true | 1 | yes) mode="" ;;
    esac
    if [ "$mode" = "production" ]; then
        echo "[migrate] ERROR: no DATABASE_URL or ADMIN_DATABASE_URL in production." >&2
        exit 1
    fi
    echo "[migrate] No ADMIN_DATABASE_URL or DATABASE_URL set; nothing to migrate."
    exit 0
fi

MAX_RETRIES="${MIGRATION_MAX_RETRIES:-30}"
COUNT=0
echo "[migrate] Applying database migrations via Alembic..."
while true; do
    STATUS=0
    DATABASE_URL="$MIGRATION_URL" alembic upgrade head || STATUS=$?
    [ "$STATUS" -ne 0 ] || break
    # Alembic's own refusals (a schema this release cannot use): waiting changes nothing.
    if [ "$STATUS" -eq 255 ]; then
        echo "[migrate] ERROR: this release cannot migrate the database (see above)." >&2
        exit 1
    fi
    COUNT=$((COUNT + 1))
    if [ "$COUNT" -ge "$MAX_RETRIES" ]; then
        echo "[migrate] ERROR: migrations did not apply after $MAX_RETRIES attempts." >&2
        exit 1
    fi
    echo "[migrate] Not applied yet, trying again ($COUNT/$MAX_RETRIES)..."
    sleep 2
done
echo "[migrate] The database schema is ready."
