-- Enable vector extension for embeddings if available
CREATE EXTENSION IF NOT EXISTS vector;

-- Ensure application user exists for Row-Level Security (RLS) enforcement.
-- Connecting as non-superuser majordome_app ensures PostgreSQL kernel enforces RLS policies.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'majordome_app') THEN
        CREATE ROLE majordome_app WITH LOGIN PASSWORD 'postgres_prod_password';
    ELSE
        ALTER ROLE majordome_app WITH PASSWORD 'postgres_prod_password';
    END IF;
END
$$;

GRANT ALL PRIVILEGES ON DATABASE majordome TO majordome_app;
GRANT ALL PRIVILEGES ON SCHEMA public TO majordome_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO majordome_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO majordome_app;
