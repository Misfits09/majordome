#!/usr/bin/env bash
# Prepare the CI PostgreSQL the way production has it: an unprivileged application role (row-level
# security does not apply to a superuser), the pgvector extension, and default grants.
# Usage: provision_postgres.sh [host]   (PGPASSWORD must be exported)
set -euo pipefail
host="${1:-localhost}"
run() { psql -h "$host" -U postgres -d majordome -v ON_ERROR_STOP=1 -c "$1" >/dev/null; }

run "CREATE ROLE majordome_app LOGIN PASSWORD 'majordome_app';"
run "CREATE EXTENSION IF NOT EXISTS vector;"
run "GRANT ALL PRIVILEGES ON DATABASE majordome TO majordome_app;"
run "GRANT ALL ON SCHEMA public TO majordome_app;"
run "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO majordome_app;"
run "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO majordome_app;"
