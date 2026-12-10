#!/bin/sh
# First-boot database setup for the production compose stack.
#
# The API connects as the unprivileged `majordome_app` role so PostgreSQL enforces row-level
# security (a superuser bypasses it). Its password comes from the environment instead of
# being baked into the image or a SQL file.
set -eu

: "${MAJORDOME_APP_DB_PASSWORD:?MAJORDOME_APP_DB_PASSWORD must be set}"

psql -v ON_ERROR_STOP=1 -v app_password="$MAJORDOME_APP_DB_PASSWORD" \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;

SELECT format('CREATE ROLE majordome_app WITH LOGIN PASSWORD %L', :'app_password')
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'majordome_app') \gexec
SELECT format('ALTER ROLE majordome_app WITH PASSWORD %L', :'app_password') \gexec

-- Least privilege: the API reads and writes rows but never changes the schema (Alembic, run
-- as the owner, does). Tables the owner creates later are granted automatically.
GRANT CONNECT ON DATABASE majordome TO majordome_app;
GRANT USAGE ON SCHEMA public TO majordome_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO majordome_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO majordome_app;
SQL
