---
title: Production hardening
description: "What to lock down before other people rely on it."
---

This guide covers operational best practices for deploying Majordome in mission-critical enterprise environments.

---

## 1. Managed PostgreSQL Integration

In enterprise production, do not run stateful PostgreSQL containers inside your Kubernetes cluster. Instead, connect to an external managed database with automated failover and multi-AZ replication:

- **AWS:** Amazon Aurora PostgreSQL (or RDS PostgreSQL 16) with `pgvector` extension enabled.
- **Azure:** Azure Database for PostgreSQL Flexible Server (v16).
- **Google Cloud:** Cloud SQL for PostgreSQL (v16).

Use `pgvector` 0.8 or later: from that version, knowledge base searches go through a vector index. With an older one they compare the question with every chunk of the collections a person may read, which is slow from tens of thousands of chunks on. The upgrade builds the index when it finds the right version, and logs a warning when it does not. A newer server image or package does not update the extension of an existing database: `SELECT extversion FROM pg_extension WHERE extname = 'vector'` says which version it has. To update it afterwards, run the first statement as the role that installed the extension, then the second as the schema owner:

```sql
ALTER EXTENSION vector UPDATE;
CREATE INDEX CONCURRENTLY ix_knowledge_chunks_embedding
  ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);
```

### Provisioning Application Roles for Row-Level Security
Run this one-time provisioning script as the database superuser (`postgres` / `cloudsqladmin` / `rds_superuser`):

```sql
-- 1. Enable vector extension for documentation/codebase RAG
CREATE EXTENSION IF NOT EXISTS vector;

-- 2. Create the non-superuser application role
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'majordome_app') THEN
        CREATE ROLE majordome_app WITH LOGIN PASSWORD 'YOUR_STRONG_PROD_PASSWORD';
    END IF;
END
$$;

-- 3. Grant schema permissions
GRANT ALL PRIVILEGES ON DATABASE majordome TO majordome_app;
GRANT ALL PRIVILEGES ON SCHEMA public TO majordome_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO majordome_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO majordome_app;
```

Run the `ALTER DEFAULT PRIVILEGES` lines as the role you put in `ADMIN_DATABASE_URL`: they apply to
the tables that role creates.

### The schema owner role
`ADMIN_DATABASE_URL` names the role that owns the tables. It runs the migrations and the jobs that
cross organizations: scheduled missions, recovery of interrupted turns, retention, Slack bots.
Row-level security is forced on every tenant table, so it applies to the owner too.

- **A superuser, or a role with `BYPASSRLS`,** sees every row and needs nothing more.
- **Any other owner,** which is what many managed databases give you, works too. The migrations add
  a policy named `schema_owner_maintenance` to each table. It lets that role, and only that role,
  see every organization while it migrates or runs maintenance.

The migrations need the role that **owns** the tables; with another one they stop before changing
anything. In production, the API does not start when its maintenance connection cannot see every
row, because schedules would silently never fire. `MAJORDOME_ALLOW_LIMITED_MAINTENANCE=true` starts
it anyway.

---

## 2. Migrations

The chart and the Compose files migrate the database by themselves: an init container (Kubernetes) or
the API's container (Compose) runs `deploy/docker/migrate.sh` as the role of `ADMIN_DATABASE_URL`
before the new version serves. There is no job of your own to add.

- **Several replicas** can start together: one migrates, the others wait for it.
- **The old version keeps serving meanwhile.** A migration that has to wait for a table lets the
  application go on after 5 seconds and tries again, for a few minutes
  (`MAJORDOME_MIGRATION_LOCK_TIMEOUT_SECONDS`). If a long report or a `pg_dump` holds the table
  longer, the new pods start again until it is free.
- **Each migration is saved on its own**, so an upgrade that is interrupted goes on where it stopped.
- **Back up first**, and see [Rolling back a release](/operate/disaster-recovery#7-rolling-back-a-release).

---

## 3. High Availability & Horizontal Pod Autoscaling (HPA)

Both the **Backend Control Plane** and **Frontend Web** tiers are stateless and scale horizontally behind standard Kubernetes Services.

### Horizontal Pod Autoscaler (HPA) Manifest
```yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: majordome-backend-hpa
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: majordome-backend
  minReplicas: 2
  maxReplicas: 10
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: 70
```

---

## 4. Disaster Recovery & Backup Strategy

### A. Database Backups (`pg_dump`)
Automate daily logical backups, and restore into a new database, never over the live one:
[Backup commands](/operate/disaster-recovery#3-backup-commands) and
[Restore runbook](/operate/disaster-recovery#4-restore-runbook).

### B. Master Encryption Key Custody
The `ENCRYPTION_MASTER_KEY` encrypts every secret stored in the database.
> [!CAUTION]
> If `ENCRYPTION_MASTER_KEY` is lost, all of them are permanently unrecoverable. Store this secret in an enterprise secret vault (AWS Secrets Manager, HashiCorp Vault, Azure Key Vault).

---

## 5. Health Probes, Draining & Capacity

Both the backend and frontend deployments expose a **startup, liveness and readiness** probe, wired through `backend.probes.*` / `frontend.probes.*` in `values.yaml`:

| Probe | Backend path | Purpose |
| :--- | :--- | :--- |
| Startup | `/health` | Absorbs first-boot latency (30 × 5 s) without tripping liveness |
| Liveness | `/health` | **Static** signal — a hung process restarts, a database outage does **not** |
| Readiness | `/v1/ready` | Pings PostgreSQL with a hard timeout and reports code-index stats; returns **503** when the database is unreachable so traffic drains away |

The backend `resources` are sized against the M2 code-index math: each full session is ~9 MB (1500 chunks × 1536 float32), the process-wide code-index ceiling is 192 MiB (`MAJORDOME_CODE_INDEX_MAX_BYTES`), and tokenizer/context buffers add headroom — hence `requests.memory: 1Gi` and `limits.memory: 2Gi`. Raise the ceiling only after raising the limit.

### Graceful drain

Rolling updates use `maxUnavailable: 0` / `maxSurge: 1` when uploaded files are in an S3 bucket (a backend that keeps them on its volume is replaced by the new pod instead, with a short interruption), and each backend pod has `terminationGracePeriodSeconds: 60` plus a `preStop` hook:

```yaml
lifecycle:
  preStop:
    exec:
      command: ["/bin/sh", "-c", "curl -fsS -X POST http://127.0.0.1:8000/v1/drain || true; sleep 10"]
```

`POST /v1/drain` flips the pod into draining mode, which makes `/v1/ready` fail so Kubernetes removes it from Service endpoints **before** SIGTERM; in-flight turns then finish within the grace period. From then on the pod starts no turn: a message sent over REST is refused with `503` and `Retry-After`, open conversations move to another pod, and what was accepted already (a queued message, an event, a scheduled run) is left, stored, to another pod or to the next one. It is accepted only from the pod itself: a call from another address, or through a proxy, is refused. To drain a replica from elsewhere, or outside Kubernetes, set `MAJORDOME_DRAIN_TOKEN` and send it as `Authorization: Bearer <token>`.

A turn can run for hours, far longer than any grace period. By default a turn still running when the pod stops is interrupted and resumed on another pod with a recap of what it had done. To let turns finish instead, set `backend.env.MAJORDOME_DRAIN_WAIT_SECONDS` (shutdown waits that long for the turns this replica runs, then stops) and raise `backend.terminationGracePeriodSeconds` above it, `preStop` included. A new pod leaves alone the turns whose process still shows a sign of life, so this holds with one replica too: with PostgreSQL, processes coordinate through the database (`MAJORDOME_CLUSTER_COORDINATION`, on by default), and a turn cut off by a crash is recovered once its 45-second lease expires.

### Running more than one replica

With `backend.eventBus: auto` (the default) the chart switches the backend to the **PostgreSQL event bus** as soon as more than one replica can run (`replicas > 1` or autoscaling enabled):

- Session events, their sequence numbers, approval / question answers and cancels are shared through `LISTEN`/`NOTIFY`, so a WebSocket on one pod follows a turn running on another. A conversation opened on a pod that is not running its turn asks the pod that is for what it has streamed since its last stored step, so no sticky sessions are needed at the ingress. Each session's status changes also go to its organization's topic for the sidebar socket (`/v1/sidebar/ws`).
- A session runs **one turn at a time cluster-wide** (a PostgreSQL advisory lock held for the life of the turn; it is released with the connection if the pod dies). A turn whose pod dies is marked `interrupted` once its lease goes stale, and one replica **resumes it automatically**: a fresh turn tells the agent the server restarted and it continues from the saved conversation and the (surviving) sandbox. This happens at most `MAJORDOME_TURN_AUTO_RESUME_ATTEMPTS` times per task, only within 15 minutes of the interruption, never when the user has written since, and never when the organization sets `governance.auto_resume_turns` to off; otherwise the user can still retry from the inspector.
- **Slack Socket Mode runs on one elected replica.** Slack delivers every event to every open connection, so the replicas elect a leader through a PostgreSQL advisory lock; the others stay on standby (they still serve account connection and workspace binding) and one takes over within seconds if the leader stops.
- Still per pod: the code-index cache (derived, rebuilt on demand) and the API rate-limit counters (effective ceiling up to N times the configured value). `ClientIP` affinity on the backend Service remains as a safety net, not a requirement.
- An open **terminal** belongs to the pod that holds its connection. A page reload gets the shell back only on that pod; on another one it gets a new shell, and the old one ends with what runs in it after `MAJORDOME_TERMINAL_RECONNECT_SECONDS`. Ingress controllers that send requests straight to the pods, as ingress-nginx does, skip the Service's `ClientIP` affinity: to keep shells across reloads, turn on their own (for ingress-nginx, `nginx.ingress.kubernetes.io/affinity: cookie` in `ingress.annotations`).

### What one sandbox may take from its node

CPU and memory are the sandbox type's. On Kubernetes, what a sandbox writes outside `/workspace` is limited too (`sandbox.ephemeralStorage`, 10Gi): past it that sandbox is evicted and starts again, with its workspace. The number of processes is the kubelet's setting: set [`podPidsLimit`](https://kubernetes.io/docs/concepts/policy/pid-limiting/) (for example `1024`) on the nodes that run sandboxes, or one runaway fork can exhaust the node. Docker sandboxes are limited to 256 processes each. On Docker, a sandbox that takes more than `SANDBOX_DOCKER_DISK_LIMIT` (50Gi, its workspace included) of the host's disk is stopped, its workspace kept. That is a measurement about once a minute, not a quota: a fast writer can pass the limit in between, so keep free space on the host, and PostgreSQL's data on another disk where you can.

### Database connections

Each API process opens at most this many connections to PostgreSQL, whatever the number of turns that run or wait for a person:

- three pools (requests and turns, background jobs, Slack) of `MAJORDOME_DB_POOL_SIZE` + `MAJORDOME_DB_MAX_OVERFLOW` each: 45 with the defaults;
- one that listens to the other replicas, one that holds the locks of the sessions with a turn, and one for each job or chat bot this replica is the leader of (three jobs).

So plan about 50 connections per replica plus one per connected bot. PostgreSQL accepts 100 by default (`max_connections`): with three replicas or more, raise it or lower the two variables. Pools reach their maximum only under load.

After a failover each pooled connection is checked before it is used, so requests go on without an error once the server is back.

## 6. Observability: `/metrics`, Alerts & Dashboard

The backend exposes Prometheus text metrics at `GET /metrics` (no scrape sidecar required). The documented series:

| Metric | Type | Meaning |
| :--- | :--- | :--- |
| `majordome_turns_total{kind,outcome}` | counter | Ended turns (conversational / sandbox), by how they ended: `completed`, `step_limit`, `cost_limit`, `waiting`, `cancelled`, `failed`, `interrupted`, `superseded` |
| `majordome_turn_duration_seconds{kind}` | histogram | End-to-end turn duration, up to 8 hours |
| `majordome_model_failures_total{model,reason,key}` | counter | Model calls that failed, each try counted. `reason`: `credentials`, `not_found`, `rate_limit`, `timeout`, `context_window`, `refused`, `incomplete`, `unavailable`. `key`: `platform` (the deployment's) or `own` (a member's or an organization's) |
| `majordome_sandbox_failures_total{operation,error}` | counter | Sandboxes that could not be prepared or started |
| `majordome_http_requests_total{code}` | counter | HTTP answers by class (`2xx` … `5xx`), without probes and scrapes |
| `majordome_turn_time_to_first_token_seconds{kind}` | histogram | TTFT (target: under 2 s conversational / under 6 s sandbox, p95) |
| `majordome_tool_calls_total{tool}` | counter | Tool invocations |
| `majordome_tool_duration_seconds{tool}` | histogram | Tool execution duration |
| `majordome_model_tokens_total{model,type}` | counter | Prompt/completion/cache tokens from the ledger |
| `majordome_model_cost_usd_total{model}` | counter | Estimated model spend |
| `majordome_prompt_cache_hit_ratio` | gauge | Cached prompt tokens ÷ prompt tokens (target: ≥60% on long sessions) |
| `majordome_websocket_connections` | gauge | Open cockpit WebSockets |
| `majordome_code_index_{sessions,bytes}` | gauge | Code-index cache footprint |
| `majordome_code_index_{hits,misses,evictions,refusals}_total` | counter | Cache events |
| `majordome_quota_rejections_total{scope}` | counter | Quota/rate-limit denials |
| `majordome_event_broadcast_failures_total` | counter | Events and decisions that did not reach the other replicas |
| `majordome_auth_failures_total{reason}` | counter | Requests rejected for missing / invalid credentials |
| `majordome_turn_{queue_depth,active,concurrency_limit}` | gauge | Backpressure |
| `majordome_docker_blocking_calls` | gauge | Docker SDK calls running or queued on the driver's own thread pool |

Ready to use, in the repository:

- **Alert rules:** `deploy/helm/platform/files/alerts.yaml` — failing turns, model providers, sandboxes and HTTP answers, availability, TTFT/Turn p95, cache hit ratio, cost, queue backlog, code-index footprint and quota rejections.
  - On Kubernetes with the Prometheus Operator, `monitoring.prometheusRule.enabled: true` installs them; put the labels your Prometheus selects rules on in `monitoring.prometheusRule.labels`.
  - Elsewhere, name the file under `rule_files` in `prometheus.yml` and call the scrape job `majordome-backend`.
  - `MajordomeModelCostSpike` fires above $5 spent in one hour by the whole installation: set it to what you expect.
- **Grafana dashboard:** `doc/operate/grafana-dashboard.json` — importable dashboard (uid `majordome-ops`) for TTFT, turn throughput and outcomes, model, sandbox and HTTP failures, cache ratio, tool/model activity, code-index footprint, backpressure and quota rejects.

### Prompt Cache Telemetry (`majordome_prompt_cache_hit_ratio`)

The `majordome_prompt_cache_hit_ratio` gauge tracks `cache_read_tokens ÷ prompt_tokens` across model dispatches. On multi-step agent turns, target hit ratio is $\ge 60\%$.
- **Request layout:** each request starts with exactly what the previous one sent: the tools in a stable order, the system prompt, then the conversation, which only grows. Notes, reminders and images are added at its end. A compaction, or a change of model or of MCP tools, makes the provider read it once more.
- **Waits:** Claude forgets a cached prompt after five minutes; `models.prompt_cache_duration: 1h` keeps it for an hour, at a higher price for what is written.
- **Sticky Session Routing:** Outbound completions set the session ID on `user` and `prompt_cache_key`, enabling upstream providers and proxies (such as OpenRouter) to route subsequent turn steps to the same GPU worker.
- **Cache-Aware Cost:** Cached prompt reads benefit from provider-native discounts (e.g., 90% discount on Anthropic Claude and DeepSeek), tracked per call and recorded in the tenant usage ledger.

Backpressure is bounded process-wide by `MAJORDOME_GLOBAL_CONCURRENCY_LIMIT` (default 16) with the waiting depth exposed as `majordome_turn_queue_depth`; each session is additionally guarded by a single-writer lock (`MAJORDOME_SESSION_LOCK_CAPACITY`, default 256).

### Logs and traces

- **Correlated logs.** With `backend.logFormat: json` every line is one JSON object carrying `request_id`, `org_id`, `user_id`, `session_id` and (when tracing is on) `trace_id` / `span_id`, so one turn can be followed across the API, tool and sandbox layers by filtering on `session_id`. Every response carries an `X-Request-ID` header (a well-formed inbound id from your gateway is kept). Credentials, tool arguments and command lines are never logged.
- **Traces.** Set `observability.otlpEndpoint` (any OTLP/HTTP collector: Tempo, Jaeger, Honeycomb, an OpenTelemetry Collector) to export spans: the HTTP/WebSocket request, `agent.turn`, `agent.tool` (per tool, with its status) and `sandbox.exec` (per command, with the driver and exit code). Tool arguments and command lines are deliberately not span attributes. Headers, sampling and resource attributes use the standard `OTEL_*` variables (put credentials such as `OTEL_EXPORTER_OTLP_HEADERS` in a secret). Without an endpoint no exporter is started and spans are no-ops.
- **Authentication failures** are counted in `majordome_auth_failures_total{reason}` (alert `MajordomeAuthFailuresHigh`) and logged with method, path and client address; failed password sign-ins are additionally audit events.

### Session Storage and Secret Redaction

Tool results are redacted before they are stored or shown, so a secret a command prints does not enter the conversation, its events or later prompts.

## Check what you install

From 0.21.0, every release image, the Helm chart and the release's files are signed by the workflow that built them, with its own identity: there is no key to distribute. Each signature carries the provenance (repository, commit and workflow). Check one with the [GitHub CLI](https://cli.github.com) before you use it:

```bash
# An image, or the chart (ghcr.io/misfits09/charts/majordome:<version>)
gh attestation verify oci://ghcr.io/misfits09/majordome-backend:<version> --repo Misfits09/majordome
# A file of the release page
gh attestation verify docker-compose.prod.yml --repo Misfits09/majordome
```

Base images are named by digest, and the tools the images download (Claude Code, Codex, Go, rustup) are checked against their publishers' SHA-256. Each release's bill of materials lists them.

