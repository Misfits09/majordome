# Production Docker Compose

For single-node servers, internal departmental tools, and staging instances, Majordome provides a complete, turnkey Docker Compose deployment in `deploy/docker-compose.prod.yml`.

---

## 1. Stack Topology

The compose stack spins up three healthy, interconnected containers:

```mermaid
flowchart TD
    subgraph Host ["Host Server"]
        Ports["Host Ports\n3000 (Web UI) • 8000 (API)"]
        Sock["/var/run/docker.sock"]
        Vol[("Docker Volume\npostgres_data")]
    end

    subgraph ComposeStack ["Docker Compose Network (majordome_default)"]
        PG["Container: majordome_postgres\n(pgvector/pgvector:pg16)\n- Runs init-rls.sh (least-privilege majordome_app role)\n- Healthcheck: pg_isready"]
        Backend["Container: majordome_backend\n(FastAPI ASGI Control Plane)\n- Waits for PG healthy\n- Runs alembic upgrade head\n- Healthcheck: curl /health"]
        Frontend["Container: majordome_frontend\n(Next.js 15 Standalone)\n- Waits for Backend healthy\n- Healthcheck: wget /"]
    end

    Ports --> Frontend
    Ports --> Backend
    Backend --> Sock
    PG --> Vol
    Backend --> PG
    Frontend --> Backend
```

---

## 2. Launching the Production Stack

The stack **refuses to start without real secrets** and runs the API with `ENVIRONMENT=production`:
no developer login, no anonymous identity, no trusted proxy headers, secrets and sign-in required.

```bash
cd majordome

# 1. Create your settings: every REQUIRED value, plus one sign-in method (OIDC, GitHub or Google)
cp deploy/.env.example deploy/.env
$EDITOR deploy/.env          # generate secrets with: openssl rand -hex 32

# 2. Start the stack in the background
docker compose --env-file deploy/.env -f deploy/docker-compose.prod.yml up -d
```

Put a TLS-terminating reverse proxy in front of ports 3000 and 8000 and set `NEXTAUTH_URL`,
`NEXT_PUBLIC_API_URL` and `NEXT_PUBLIC_WS_URL` to the public URLs. PostgreSQL is not published to the host.

> **Security note.** The Docker sandbox driver needs the host's Docker socket, which is equivalent
> to root on the machine for anyone who controls the backend. Use this stack for a single trusted
> team; for multi-user or internet-facing installs use the Kubernetes driver with the Helm chart.

### Health Check Verification
```bash
docker compose --env-file deploy/.env -f deploy/docker-compose.prod.yml ps
```
All services (`majordome_postgres`, `majordome_backend`, `majordome_frontend`) must report healthy status.

---

## 3. Automated Database Initialization & Migrations

1. **RLS User Provisioning (`init-rls.sh`):** On first boot the Postgres container creates the non-superuser `majordome_app` role with the password from `MAJORDOME_APP_DB_PASSWORD`. The role can read and write rows but cannot create or alter tables; it is the role PostgreSQL's row-level security actually binds.
2. **Schema Migration Entrypoint (`entrypoint.backend.sh` -> `migrate.sh`):** When the backend starts, its entrypoint applies `alembic upgrade head` as the schema owner (`ADMIN_DATABASE_URL`), so all tables, indexes and Row-Level Security policies exist before traffic is served. The API itself only verifies the schema version.

---

## 4a. MCP runner

Both stacks include an `mcp-runner` service for command (stdio) MCP servers: read-only, non-root, no capabilities, not published on the host, with its package cache in the `mcp_runner_cache` volume. The evaluation stack uses a throwaway token; `docker-compose.prod.yml` requires `MCP_RUNNER_TOKEN` (`openssl rand -hex 24`).

## 4. Docker Sandbox Integration

The backend container mounts `/var/run/docker.sock`:
```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock
```
This enables `DockerSandboxDriver` inside the container to dynamically spin up sibling sandbox containers on the host Docker daemon.
