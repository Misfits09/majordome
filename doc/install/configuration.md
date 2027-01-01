---
title: Configuration reference
description: "Every environment variable and deployment setting."
---

This document provides a comprehensive catalog of all environment variables, policy settings, and runtime flags available in Majordome across the Control Plane, Sandbox Drivers, Security, and Integrations.

---

## 1. Environment Variables Catalog

How a variable reaches the API:

* **Docker Compose:** write it in the `.env` file beside `docker-compose.yml`, then run `docker compose up -d`. The API receives every line of that file, except what the Compose file computes itself (database addresses, `ENVIRONMENT`, `NEXTAUTH_URL`, `DEFAULT_SANDBOX_DRIVER`, developer sign-in on a server, the runner's and the clone gateway's addresses). A variable exported in your shell counts only when the Compose file lists it. Up to 0.20, `.env` was limited to that list too.
* **Helm:** see [Helm chart](/operate/helm-chart).
* **From source:** the shell, or `.env` at the root of the repository.

### Core Control Plane & LLM Routing

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `DEFAULT_SANDBOX_DRIVER` | string | `docker` | Active sandbox driver: `docker` for local container runtimes, `k8s` for Kubernetes clusters. |
| `MAJORDOME_DEFAULT_MODEL` | string | from the keys | Default model for sessions that do not specify one. Empty (the default) picks it from the provider keys the deployment holds, Anthropic first: `anthropic/claude-sonnet-5-5` with `ANTHROPIC_API_KEY`, else `openrouter/anthropic/claude-sonnet-5.5`, then OpenAI, Gemini and DeepSeek. An organization can prefer another provider (`models.default_provider`). |
| `LOG_LEVEL` | string | `INFO` | Configurable backend log verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. |
| `LOG_FORMAT` | string | `console` | Logging output structure: `console` (colored human-readable) or `json` (structured machine-readable for Datadog, Loki, CloudWatch). |
| `AGENT_MAX_TURNS` | int | `100` | Deployment default for the step limit of a turn (`0` = no limit). The organization's *Max steps per turn* setting and an agent's own limit take precedence. |
| `MAJORDOME_FALLBACK_MODELS` | string | `""` | Comma-separated models tried, in order, when the chosen model fails for a passing reason (overload, rate limit, lost connection). A model that failed is tried last for the next five minutes. E.g. `openrouter/openai/gpt-4o,openrouter/google/gemini-2.5-pro`. |
| `MAJORDOME_PROVIDER_WAIT_SECONDS` | int | `600` | How long a turn waits, pausing 30 to 60 seconds between tries (longer if the provider asks), when no model answers. The session says it is waiting and **Stop** ends it. A spent quota is not waited for. `0` fails the turn after the quick retries, as before. |
| `MAJORDOME_MODEL_MAX_RETRIES` | int | `2` | Retry attempts for transient provider errors (rate limit, timeout, 5xx) of calls outside the agent loop (titles, summaries, suggestions), delegated to LiteLLM (`num_retries`). The loop and subagents have their own retries. |
| `MAJORDOME_CODE_INDEX_MAX_SESSIONS` | int | `16` | Maximum number of per-session semantic code indexes kept in process memory (LRU). The index is derived data, so eviction is always safe. |
| `MAJORDOME_CODE_INDEX_MAX_BYTES` | int | `201326592` (192 MiB) | Total byte ceiling for all cached code indexes. A full session is ~9 MB (1500 chunks × 1536 float32 vectors); keep this well below `backend.resources.limits.memory`. |
| `MAJORDOME_CODE_INDEX_TTL_SECONDS` | int | `900` | Age after which a cached code index is dropped. A change to the indexed files rebuilds it at the next search that needs it. |
| `MAJORDOME_CODE_INDEX_MAX_FILES` | int | `300` | Maximum source files the semantic index embeds. It does not limit `code_search`'s definition lookup, which reads the whole repository. |
| `MAJORDOME_CODE_INDEX_MAX_CHUNKS` | int | `1500` | Maximum chunks stored per code index build. |
| `MAJORDOME_PROMPT_CACHE` | bool | `true` | Emit provider prompt-cache breakpoints on the stable system-prompt prefix and tool schemas (Anthropic-compatible models). |
| `MAJORDOME_ATTACHMENTS_DIR` | path | `/tmp/majordome_attachments` | Folder for uploaded files when no bucket is configured. Put it on a persistent volume, or every restart loses the uploads; the Helm chart and both Compose files do. Read too, after a bucket is configured, for files saved before it. |
| `MAJORDOME_ATTACHMENTS_S3_BUCKET` | string | `None` | Keeps uploaded files in this S3-compatible bucket. Required to run more than one backend replica. |
| `MAJORDOME_ATTACHMENTS_S3_PREFIX` | string | `attachments/` | Put before each object's name (`<sha256>/<file name>`, as in the folder). |
| `MAJORDOME_ATTACHMENTS_S3_REGION` | string | `None` | Region of the bucket. |
| `MAJORDOME_ATTACHMENTS_S3_ENDPOINT_URL` | URL | `None` | Address of an S3-compatible store (MinIO, Ceph, another cloud). Empty for AWS. |
| `MAJORDOME_ATTACHMENTS_S3_ADDRESSING_STYLE` | enum | `auto` | `auto`, `path` or `virtual`: how the bucket appears in the address. |
| `MAJORDOME_ATTACHMENTS_S3_ACCESS_KEY_ID` | secret | `None` | Access key. Without keys the usual AWS sources apply (a role bound to the service account, the environment). |
| `MAJORDOME_ATTACHMENTS_S3_SECRET_ACCESS_KEY` | secret | `None` | Secret of that key. |
| `MAJORDOME_ATTACHMENT_MAX_BYTES` | int | `26214400` (25 MiB) | Per-file upload cap enforced server-side for web and Slack attachments. |
| `MAJORDOME_ATTACHMENT_INLINE_BYTES` | int | `65536` (64 KiB) | Byte budget for inlining a text attachment's content into the model prompt; longer files are truncated with a marker. |
| `MAJORDOME_ATTACHMENT_SIGNING_KEY` | secret | *(derived)* | HMAC key for signed attachment retrieval. When unset, it is derived from `SESSION_SECRET`, so a link holds on every replica and after a restart. |
| `MAJORDOME_TOOL_MAX_CONCURRENCY` | int | `8` | How many tool calls of **one session** run at once; extra calls of that session queue. Delegations to subagents are counted apart from the tools the subagents run, so they never block each other. |
| `MAJORDOME_TOOL_PROCESS_CONCURRENCY` | int | `64` | How many tool calls run at once in one API process, all sessions together. A call waiting for a person (a question or an approval) holds neither limit. |
| `MAJORDOME_WEB_FETCH_ALLOW_PRIVATE` | bool | `false` | Lets server-side requests reach private, loopback and link-local addresses: the agent's `web_fetch`, and the MCP, OAuth and model endpoints that members and team administrators register (checked on the address each connection is made to). Helm: `search.allowPrivate`. Off by default so a prompt-injected agent cannot read cloud metadata or internal services; enable only for trusted single-tenant installs that need internal docs. |
| `MAJORDOME_TOOL_TIMEOUT_SECONDS` | int | `600` | Per-tool working-time budget; an over-budget tool is recorded with `status="timeout"` rather than failing the whole batch. Time spent waiting for a person (a question or an approval) does not count: those wait as long as it takes. A command tool (`bash_exec`, `run_tests`, `lint`, `typecheck`, `build`, `package_manager`, `repo_foreach`) whose command carries a longer `timeout_seconds` gets that long instead. A delegation to a subagent has no such budget: the subagent has its own step, cost and time limits. |
| `MAJORDOME_GLOBAL_CONCURRENCY_LIMIT` | int | `16` | Process-wide maximum number of concurrent turns. |
| `MAJORDOME_SESSION_LOCK_CAPACITY` | int | `256` | Maximum number of per-session single-writer locks retained (bounded registry). |
| `MAJORDOME_DB_PING_TIMEOUT_SECONDS` | int | `2` | Deadline for the `/v1/ready` PostgreSQL ping. |
| `MAJORDOME_DB_POOL_SIZE` | int | `5` | Connections each of the API's database pools keeps open. A process has up to three pools: requests and turns, background jobs, Slack. |
| `MAJORDOME_DB_MAX_OVERFLOW` | int | `10` | Connections each pool may open beyond that under load, and closes again. |
| `MAJORDOME_DB_COMMAND_TIMEOUT_SECONDS` | int | `120` | A query that got no answer for this long is given up (background jobs: ten times longer). `0`: never. |
| `MAJORDOME_DOCKER_THREADS` | int | `64` | Size of the Docker driver's private thread pool for the blocking Docker SDK (a long command holds a thread for its whole run). When full, further Docker calls queue; the rest of the API is unaffected. Watch `majordome_docker_blocking_calls`. |
| `MAJORDOME_TURN_AUTO_RESUME_ATTEMPTS` | int | `2` | How many times a task is resumed automatically after a restart interrupted it (`0` disables). Organizations can also opt out with `governance.auto_resume_turns`. |
| `MAJORDOME_SEARCH_PROVIDER` | enum | `duckduckgo` | `web_search` backend: `duckduckgo` (zero-config HTML fallback, fragile), `searxng` (your own instance; set `MAJORDOME_SEARXNG_URL`, enable the `json` format) `brave` (set `MAJORDOME_BRAVE_API_KEY`) or `tavily` (set `MAJORDOME_TAVILY_API_KEY`). Setup health warns while it is `duckduckgo`. A misconfigured provider is reported to the model, never silently replaced. |
| `MAJORDOME_SEARXNG_URL` | url | – | Base URL of the SearXNG instance (operator-configured, so a private address is fine). |
| `MAJORDOME_BRAVE_API_KEY` | secret | – | Brave Search API key, sent as a header only. |
| `MAJORDOME_TAVILY_API_KEY` | secret | – | Tavily API key, sent as a header only. |
| `MAJORDOME_WEB_FETCH_PROXY` | url | – | Egress proxy for `web_fetch`. Every hop is still vetted for private/link-local targets, but the address cannot be pinned, so the proxy should enforce its own allowlist. |
| `MAJORDOME_SKILL_SOURCE_MAX_FILES` | int | `50` | Most files one skill of a [followed repository](/use/skill-sources) may carry. A skill over it is shown with the reason and not imported; one already imported keeps what it had. |
| `MAJORDOME_SKILL_SOURCE_MAX_BYTES` | int | `5000000` | Most bytes of files one such skill may carry. |
| `MAJORDOME_SKILL_SOURCE_MAX_SKILLS` | int | `500` | Most skills read from one repository; those already imported come first. |
| `MAJORDOME_KB_MAX_DOCUMENT_CHARS` | int | `2000000` | Largest knowledge-base document accepted (`413` above it). |
| `MAJORDOME_KB_MAX_CHUNKS_PER_DOCUMENT` | int | `2000` | Most chunks one document may be split into and embedded (`413` above it). |
| `MAJORDOME_API_RATE_LIMIT_PER_USER` | int | `60` | Per-user API turn rate limit (per minute) on the authenticated path. Counted **per replica**: with N replicas the effective ceiling is up to N times this value. |
| `MAJORDOME_API_RATE_LIMIT_PER_ORG` | int | `300` | Per-organisation API turn rate limit (per minute) on the authenticated path. Counted per replica, like the per-user limit. |
| `ENCRYPTION_MASTER_KEY` | string | *(Required)* | Seals every stored secret (AES-256-GCM): provider keys, members' Git tokens and signing keys, MCP, Slack, sandbox, mission and webhook secrets. Use a long random value (`openssl rand -hex 32`); production refuses to start without one, or with a key published in the source (the development key, or the default of the trial Compose file). |
| `ENCRYPTION_PREVIOUS_KEYS` | string | `None` | Retired master keys, comma separated: read only, so what they sealed still opens. See [Rotating the master key](/administer/security#a-rotating-the-master-key). |
| `CREDENTIALS_ENCRYPTION_KEY` | secret | `None` | No longer seals anything. Set it only if you had set it up to 0.18: members' tokens sealed with it are read, and sealed again with the master key when the API starts. Remove it afterwards. If you had set it without `ENCRYPTION_MASTER_KEY`, set that one too (the same value will do). |
| `MAJORDOME_RESEAL_AT_START` | boolean | `true` | When the API starts, seal again with `ENCRYPTION_MASTER_KEY` what releases up to 0.18 sealed with another key. `false` leaves those values as they are (still readable), so that you can go back to 0.18. |
| `DATABASE_URL` | string | *(Required)* | Async PostgreSQL connection string for application runtime (e.g. `postgresql+asyncpg://majordome_app:pass@host:5432/majordome`). Enforces Row-Level Security. In production the API (and the migration step) does not start without it. |
| `MAJORDOME_RUN_AS_ROOT` | boolean | `false` | The API image, started as root (Compose, `docker run`), takes over the uploaded files and continues as user 10001. `true` keeps it root. Helm sets the user itself (`backend.podSecurityContext`). |
| `MAJORDOME_ALLOW_IN_MEMORY_STORE` | boolean | `false` | `true` lets production start without a database: every session, setting and credential then lives in the process and is lost at its next restart. |
| `ADMIN_DATABASE_URL` | string | `None` | Schema-owner PostgreSQL connection string used by Alembic migrations (DDL, RLS policies) and by the cross-tenant maintenance loops (interrupted-turn recovery, retention, MCP refresh) that row-level security would otherwise hide. It must be the role that owns the tables; it needs neither superuser nor `BYPASSRLS` (see [Production hardening](/operate/hardening)). |
| `MAJORDOME_ALLOW_LIMITED_MAINTENANCE` | boolean | `false` | In production the API does not start when the maintenance connection cannot see every organization's rows. `true` starts it anyway: scheduled missions, turn recovery, retention and Slack bots then do nothing. |
| `MAJORDOME_EVENT_BUS` | enum | `memory` | `memory` keeps events in-process (one replica). `postgres` shares events, per-session sequence numbers and approval/answer/cancel decisions between replicas over PostgreSQL `LISTEN`/`NOTIFY`, so a WebSocket on one replica follows a turn running on another: a conversation opened on any replica while a turn runs on another shows its steps, its thought in progress and its text so far at once, and the sidebar's status socket follows every replica's sessions. The Helm chart selects it automatically when more than one replica can run. |
| `MAJORDOME_CLUSTER_COORDINATION` | enum | `on` | With PostgreSQL, processes coordinate through the database: one turn at a time per session (advisory locks, all on one connection per process), a lease per running turn, and one leader for the singleton jobs. So a rolling update, or a second replica, never runs a turn twice. Turns cut off by a crash are recovered once their lease expires (45 seconds). `off` restores the single-process behaviour (every running turn is taken for dead at start-up), for a database behind a transaction-mode pooler; only with exactly one process, never with `MAJORDOME_EVENT_BUS=postgres`, which keeps it on. |
| `MAJORDOME_RUN_MIGRATIONS` | bool | `true` | The container entrypoint applies Alembic migrations before starting. The Helm chart sets `false` and migrates in an init container instead. |
| `MAJORDOME_MIGRATION_LOCK_TIMEOUT_SECONDS` | float | `5` | How long a migration waits for a table that is in use before it lets the application go on and tries again, up to 30 times. `0`: waits as long as it takes, and every query on that table waits behind it. |
| `MIGRATION_MAX_RETRIES` | int | `30` | How often the container tries the migrations again while the database does not answer. A schema this release cannot use is refused at once. |
| `MAJORDOME_AUTO_CREATE_SCHEMA` | bool | `false` | Development/test only: create tables with `create_all` at startup instead of requiring Alembic. Ignored when `ENVIRONMENT=production`. |
| `MAJORDOME_VERSION` | string | `dev` | The version the settings console shows. Release images set it to the release number (`0.5.0`) and dev images to `dev-DDMMYYYY-HHMM` (UTC); leave it unset for a build from source, which reports `dev`. |

### Docker Compose stacks

Read by `docker-compose.yml` (the trial) and `docker-compose.prod.yml` (a server), from the shell or the `.env` beside the file.

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `MAJORDOME_PORT` | int | `7070` | Trial only: the port of the web page, on this machine. Any free port except 3000. |
| `MAJORDOME_GIT_PORT` | int | `7071` | Port through which sandboxes clone code. It serves nothing else; keep it closed to the internet. |
| `MAJORDOME_DOMAIN` | string | *(Required on a server)* | Host name people open. The certificate is obtained for it. |
| `MAJORDOME_SITE_ADDRESS` | string | the domain | `:80` serves plain HTTP, for use behind your own TLS proxy. |
| `HTTP_PORT`, `HTTPS_PORT` | int | `80`, `443` | Host ports of the gateway on a server. |
| `MAJORDOME_VERSION` | string | the file's release | Which release of the images to run. |
| `MAJORDOME_STOP_GRACE_PERIOD` | duration | `60s` | How long Docker waits for the API to stop before it ends it. Keep it above `MAJORDOME_DRAIN_WAIT_SECONDS`. |
| `MAJORDOME_BACKEND_MEMORY_LIMIT`, `MCP_RUNNER_MEMORY_LIMIT` | size | `4g`, `2g` | Most memory the API and the MCP runner may take. `0`: no limit, as before 0.21. |
| `MAJORDOME_LOG_MAX_SIZE` | size | `20m` | Size at which a container starts a new log file; the last five are kept. A very large one, such as `1000g`, keeps everything, as before 0.21. The install command leaves the logs of a machine whose Docker uses another log driver (`journald`, `fluentd`, `awslogs`…) to that driver. |
| `MAJORDOME_ENV_FILE` | path | `.env` | Only with `docker compose --env-file <path>`: the same path, written in that file, so that the API receives its settings too. |

### Web application

Read by the `frontend` container, not by the API. There is no switch that turns the sign-in page off: the API refuses every call without a session.

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `BACKEND_URL` | url | `http://127.0.0.1:8000` | Where the web server passes `/v1`, `/api` and `/health`. The Compose files and the chart set it. |
| `BACKEND_INTERNAL_URL` | url | *(empty)* | Used instead of `BACKEND_URL` when set. |
| `NEXT_PUBLIC_WS_URL` | url | *(the page's own address)* | Where the browser opens live connections, when that is not the address of the page. Read when the image is **built**: it only counts in an image you build with it. |

### Authentication & Single Sign-On (OIDC / OAuth)

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `NEXTAUTH_URL` | string | `http://localhost:3000` | Canonical public URL of the Majordome web application. |
| `NEXTAUTH_SECRET` | string | *(Required in prod)* | Former name of `SESSION_SECRET`, used when that one is not set. |
| `LOCAL_AUTH_ENABLED` | bool | `false` | Enables email + password sign-in with built-in accounts (argon2id, lock-out after 5 failures for 15 minutes). Needs PostgreSQL. See [SSO & sign-in setup](/administer/sso). |
| `LOCAL_AUTH_RESET_ACROSS_ORGS` | bool | `false` | Lets an administrator of one organization reset the password of a person who also belongs to another. The password opens every organization of that person, so enable it only when the same people administer them all. Helm: `auth.local.resetAcrossOrganizations`. |
| `INITIAL_ADMIN_EMAIL` / `INITIAL_ADMIN_PASSWORD` | string | `None` | With local accounts, the first administrator is created from these on start (never modifies an existing account). `INITIAL_ADMIN_EMAIL` alone also promotes an SSO login with that address to administrator. |
| `OIDC_ISSUER` | string | `None` | The provider's issuer URL. Enterprise login and bearer-token validation find every endpoint and the signing keys through `<issuer>/.well-known/openid-configuration` (Okta, Azure AD / Entra, Google, Keycloak, Authentik, ...), and tokens must carry this `iss`. |
| `OIDC_SCOPES` | string | `openid email profile` | Scopes requested at login. |
| `OIDC_DISCOVERY_URL` | string | `<issuer>/.well-known/openid-configuration` | Override when the provider publishes its discovery document elsewhere. The document must still name `OIDC_ISSUER` as its issuer. |
| `OIDC_GROUPS_CLAIM` | string | `groups` | The ID token claim that lists a person's groups, which may give a role or a team (Helm: `auth.oidc.groupsClaim`). See [Groups](/administer/groups-and-scim). |
| `OIDC_ASSUME_EMAIL_VERIFIED` | bool | `false` | For a provider that never sends `email_verified`, such as Microsoft Entra ID: takes its addresses as verified. Otherwise such a sign-in is refused. Only when people cannot choose their address at the provider. Helm: `auth.oidc.assumeEmailVerified`. |
| `OIDC_JWKS_URL` | string | discovered | JWKS endpoint for bearer-token validation. Only needed for providers without OIDC discovery; otherwise the `jwks_uri` from discovery is used. |
| `OIDC_CLIENT_ID` | string | `None` | OAuth client ID for enterprise OpenID Connect. |
| `OIDC_CLIENT_SECRET` | string | `None` | OAuth client secret for enterprise OpenID Connect. |
| `GITHUB_CLIENT_ID` | string | `None` | The GitHub App's **Client ID**, for linking members' GitHub accounts (with `GITHUB_CLIENT_SECRET`, a client secret generated on the App's page). The App's Callback URL is `https://<your Majordome>/api/auth/github/callback`. |
| `GITHUB_CLIENT_SECRET` | string | `None` | The client secret that goes with `GITHUB_CLIENT_ID`. |
| `GITHUB_SIGN_IN_ENABLED` | bool | `false` | Also offers **Sign in with GitHub**, with the client above. Off, that client only links the accounts of people who are signed in. Helm: `auth.github.signIn`. |
| `GOOGLE_CLIENT_ID` | string | `None` | Google OAuth client ID for corporate Google Workspace login. |
| `GOOGLE_CLIENT_SECRET` | string | `None` | Google OAuth client secret. |
| `GOOGLE_ALLOWED_DOMAIN` | string | `None` | Optional domain restriction for Google logins (e.g. `company.com`). |
| `OIDC_PUBLIC_KEY` | string | `None` | Static PEM-formatted RSA public key for offline RS256 JWT signature verification. |
| `OIDC_AUDIENCE` | string | `None` | The audience (`aud`) a bearer token sent to the API must have been issued for. Unset, no bearer token of the provider is accepted. |
| `OIDC_BEARER_TRUST_CLAIMS` | bool | `false` | Gives a bearer token the organization and roles it claims, instead of its person's membership, and accepts any audience when `OIDC_AUDIENCE` is not set (then with `OIDC_JWKS_URL` or `OIDC_PUBLIC_KEY`). As before 0.21. Helm: `auth.oidc.trustBearerClaims`. |
| `ENVIRONMENT` | string | `development` | Set to `production` to fail closed: the API refuses to boot with a default/missing `SESSION_SECRET`/`ENCRYPTION_MASTER_KEY` or with `DEV_AUTH_BYPASS`, `MAJORDOME_DEV_LOGIN` or `ALLOW_DEV_LOGIN` enabled, and ignores the development identity. The Helm chart sets it to `production`. |
| `MAJORDOME_CONTENT_SECURITY_POLICY` | `enforce` \| `report-only` \| `off` | `enforce` | Read by the **web app**. Pages carry a content security policy: only their own scripts run, they talk to Majordome alone, images come from Majordome alone, and no other site can show them in a frame. `report-only` refuses nothing and lists in the browser's console what would be; `off` sends no policy (needed to embed the cockpit in another site). Helm: `frontend.contentSecurityPolicy`. |
| `MAJORDOME_DRAIN_TOKEN` | string | `None` | Lets a caller that sends it as a bearer token drain a replica (`POST /v1/drain`) from anywhere. Unset, only a Kubernetes pod may drain itself, as the Helm chart's hook does; with Docker Compose nobody can. |
| `SESSION_SECRET` | string | *(Required in prod)* | Signs the `majordome_session` cookie (>= 32 chars). Falls back to `NEXTAUTH_SECRET`. |
| `DEV_AUTH_BYPASS` | bool | `false` | **Local development only.** Gives anonymous requests an admin `dev_user` identity and honours `X-Tenant-*` / `X-User-Role` headers. Ignored (and refused at startup) in production. |
| `MAJORDOME_DEV_LOGIN` | bool | `false` | Enables the login-page developer form without the anonymous bypass. Roles are server-assigned and the org is fixed unless `DEV_AUTH_BYPASS` is also on. |
| `MAJORDOME_TRUST_PROXY_HEADERS` | bool | `false` | Trust `X-Tenant-User-Id`, `X-Tenant-Org-Id` and `X-User-Role` as identity, from your authenticating proxy alone: it must also send `MAJORDOME_PROXY_SECRET` or be listed in `MAJORDOME_IDENTITY_PROXIES`. Only enable behind a proxy that strips and re-sets these headers. |
| `MAJORDOME_PROXY_SECRET` | string | `None` | A long random value your authenticating proxy sends as `X-Majordome-Proxy-Secret`; a request without it establishes no identity from its headers. Helm: `backend.env.MAJORDOME_PROXY_SECRET`. |
| `MAJORDOME_IDENTITY_PROXIES` | string | `None` | Comma-separated CIDR ranges of authenticating proxies believed without the secret. List the proxy alone, never a range that holds sandboxes, the MCP runner or other workloads. `*` believes every caller, as before this release: only where nothing but the proxy can reach the API. |
| `MAJORDOME_GIT_LISTENER_PORT` | int | `None` | A second port that serves the git gateway and nothing else of the API, for sandboxes to reach. The Helm chart sets `8081` and opens only that port to them. |
| `MAJORDOME_TRUSTED_PROXIES` | string | `None` | Comma-separated CIDR ranges of your reverse proxies and load balancers (`10.0.0.0/8`). Only a connection from one of them has its `X-Forwarded-For` read, from the right, up to the first address that is not one of them: that is the caller that the IP ranges of a mission's webhook, the sign-in limits and the audit log see. Unset or empty, the header is ignored, except behind an authenticating proxy (`MAJORDOME_TRUST_PROXY_HEADERS`): when that proxy is in none of the ranges, the last address it added is the caller. The web app drops the header from what it passes to the API (`MAJORDOME_WEB_TRUST_FORWARDED_FOR`). The Compose files and the Helm chart set the private ranges (`10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`), where their gateway or ingress is; set it to nothing (`MAJORDOME_TRUSTED_PROXIES=` for Compose, `backend.env.MAJORDOME_TRUSTED_PROXIES: ""` for Helm) to ignore the header, or narrow it when other machines of those ranges reach the API directly: they could name any address. List only proxies that add the address they saw, and leave uvicorn's own `FORWARDED_ALLOW_IPS` unset (`*` would believe the caller). |
| `MAJORDOME_WEB_TRUST_FORWARDED_FOR` | bool | `false` | Read by the **web app**. It drops `X-Forwarded-For` from a request before passing it to the API, because a caller reaching it directly (a port-forward, a load balancer on the web app) could write any address; everyone who goes through it is then seen at its own address, with one shared sign-in limit. Set `true` only when a proxy of yours sends the API's paths through the web app and writes that header. The shipped gateway and ingress call the API themselves and need nothing. Helm: `frontend.trustForwardedFor`. |
| `MAJORDOME_SSO_ORG_MODE` | `single` \| `domain` | `single` | `single` puts every SSO user in `MAJORDOME_DEFAULT_ORG_ID`; `domain` derives the org from a corporate e-mail domain (public mail domains still map to the default org). |
| `MAJORDOME_DEFAULT_ORG_ID` | string | `default_org` | Organization for SSO users in `single` mode. |
| `SSO_ALLOWED_DOMAINS` | string | `None` | Comma-separated e-mail domains allowed to sign in with any provider; every other address is refused, even with an invitation or named in `ADMIN_EMAILS`. The org setting `general.sso_allowed_domains` applies in addition when `sso_enforce_domain_match` is on. Helm: `auth.allowedDomains`. |
| `SSO_OPEN_SIGN_IN` | bool | `false` | Lets anyone with a Google or GitHub account become a member. Off, those sign-ins admit only the allowed domains or, when none is set, members, people with an invitation, and `INITIAL_ADMIN_EMAIL` / `ADMIN_EMAILS`. An OIDC provider is not concerned: it decides itself who may sign in. Helm: `auth.openSignIn`. |
| `GITHUB_WEBHOOK_SECRET` | string | *(Required)* | HMAC secret for `POST /v1/webhooks/github`. Without it every webhook is rejected. |
| `GITHUB_ALLOWED_REPOS` | string | `None` | Comma-separated fnmatch patterns (`acme/*`) of repositories whose events may start sessions. |
| `MAJORDOME_WEBHOOK_ORG_ID` | string | `default_org` | Organization that owns sessions started by webhooks. |
| `MAJORDOME_PERSONAL_MISSION_CHECKS` | enum | *(refused)* | `allow` lets a member's personal mission report a required check with the organization's GitHub App. Otherwise only team and organization missions do. Helm: `backend.personalMissionChecks`. |
| `MAJORDOME_ALLOW_UNSIGNED_WEBHOOKS` | bool | `false` | Development only: accept webhooks when no secret is configured. Ignored in production. |

### Kubernetes Sandbox Driver (`K8sSandboxDriver`)

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `K8S_SANDBOX_NAMESPACE` | string | `agent-sandboxes` | Dedicated Kubernetes namespace where ephemeral sandbox Pods and PVCs are provisioned. |
| `K8S_DEFAULT_IMAGE` | string | `python:3.12-slim` | Default container image used for agent sandbox pods. |
| `K8S_STORAGE_CLASS` | string | Auto-detected | Explicit StorageClass name for PVC dynamic provisioning (e.g. `gp3`, `managed-csi`, `pd-balanced`, `local-path`). |
| `K8S_CLOUD_PROVIDER` | string | `None` | Cloud provider hint (`aws`, `azure`, `gcp`). Automatically configures default cloud storage class if `K8S_STORAGE_CLASS` is omitted. |
| `SANDBOX_INACTIVITY_PAUSE_SECONDS` | int | `1800` (30 min) | Set by `sandbox.inactivity.pauseSeconds` in the chart. Time of inactivity before a sandbox pod is hibernated (scale-to-zero) to free CPU and RAM while preserving the bound PVC. |
| `SANDBOX_INACTIVITY_CLEANUP_SECONDS` | int | `0` (off) | Idle time after which the Pod and PVC of a hibernated sandbox whose session no longer exists are removed. Workspaces of live sessions are never purged. |
| `K8S_FS_GROUP_CHANGE_POLICY` | string | `OnRootMismatch` | When Kubernetes gives the sandbox group its rights on a workspace volume (Helm `sandbox.fsGroupChangePolicy`). `OnRootMismatch`: once, on a new volume, so files keep the modes the agent gave them and large workspaces start faster. `Always`: at each new pod, as versions before did; use it when workspaces written by a root image must open under a non-root one. |
| `K8S_SANDBOX_RUNTIME_CLASS` | string | `None` | RuntimeClass for sandbox pods (e.g. `gvisor`, `kata-qemu`). |
| `K8S_SANDBOX_PROFILES` | JSON | *(empty)* | Placement profiles organization administrators may choose per sandbox type: an object of name → `{description, nodeSelector, tolerations, runtimeClassName, priorityClassName, labels, annotations, storageClassName, resources: {requests, limits}}` (Helm `sandbox.profiles`). An invalid definition is logged and offers no profile. |
| `K8S_WARMED_POOL_SIZE` | int | `0` | Idle Pods kept running in the sandbox namespace so that their nodes already hold the sandbox image. A session does not take one over: it still creates its own Pod, preferably on such a node, and saves the image download. |
| `K8S_WARMED_IMAGE` | string | Same as default | Image those Pods run, so the one their nodes keep. |
| `K8S_IMAGE_PULL_SECRETS` | string | `None` | Comma-delimited list of Kubernetes Secret names for pulling sandbox images from private container registries. |
| `MAJORDOME_PLATFORM_NAMESPACE` | string | `None` | Namespace of the API pods. With the two below, every restricted sandbox's NetworkPolicy allows the API's git gateway (and nothing else of the platform). Set by the Helm chart. |
| `MAJORDOME_PLATFORM_POD_LABELS` | string | `None` | `key=value,key=value` labels selecting the API pods. |
| `MAJORDOME_PLATFORM_POD_PORT` | int | `8000` | The API container's port. |
| `K8S_VOLUME_SNAPSHOT_CLASS` | string | `None` | The `VolumeSnapshotClass` workspace snapshots use (Helm `sandbox.snapshots.volumeSnapshotClass`); empty uses the cluster default. Snapshots need a CSI driver with snapshot support. |

### Docker Sandbox Driver (`DockerSandboxDriver`)

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `SANDBOX_INACTIVITY_PAUSE_SECONDS` | int | `1800` | Inactivity duration before stopping the Docker container while preserving its named volume. |
| `SANDBOX_INACTIVITY_CLEANUP_SECONDS` | int | `0` (off) | Idle time after which the container and volume of a session that no longer exists are pruned. |
| `DOCKER_SNAPSHOT_VOLUME` | string | `majordome_workspace_snapshots` | Docker volume where workspace snapshots are kept as archives. Back it up with your other volumes. |
| `DOCKER_SNAPSHOT_HELPER_IMAGE` | string | `alpine:3.20` | Small image (with `sh`, `tar` and `flock`) that writes and reads the snapshot archives and copies a workspace for a fork or a subagent; mirror it for air-gapped installs. |
| `SANDBOX_DOCKER_DISK_LIMIT` | string | `50Gi` | Docker only. What one sandbox may take of the host's disk, its workspace included. Docker does not limit it by itself, so the platform measures it about once a minute (less often when measuring takes long) and stops a sandbox that is over: its workspace is kept, whatever its size, and the agent is told. `0` sets no limit. |
| `MAJORDOME_INSTALLATION_ID` | string | *(from the database)* | Docker only. The name this installation gives its sandboxes, workspaces and egress proxies, so that several installations can share a Docker host: each pauses and cleans up its own only. By default it is derived from the identity of the PostgreSQL database. Set it when the server hides that identity, or to keep the name through a move to another database server. On Kubernetes, give each installation its own sandbox namespace. |
| `SANDBOX_KEEP_TERMINAL_PROCESSES` | bool | `false` | By default, closing a terminal or a harness connection ends the processes that run in it (both drivers); what was detached from it (`setsid`, `tmux`, a server a coding CLI left behind) stays. `true` leaves them running until the sandbox stops. |
| `SANDBOX_FILE_TOOLS_AS_ROOT` | bool | `false` | The file tools and the Files panel read and write as the sandbox's own user, so they can do what the agent's shell can and no more. `true` makes the Docker driver run them as root. |

### MCP runner (command MCP servers)

Command (stdio) MCP servers run in their own pod or container, the `mcp-runner` image. The API reaches it with the first two variables; the runner reads the rest. Without `MCP_RUNNER_URL` command servers are unavailable and remote (HTTP/SSE) servers are unaffected. The Helm chart (`mcpRunner.enabled`, on by default) and both Compose files set all of this for you.

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `MCP_RUNNER_URL` | url | *(empty)* | Where the API reaches the runner, for example `http://mcp-runner:8100`. |
| `MCP_RUNNER_TOKEN` | secret | *(none)* | Shared secret (16+ characters) the API presents to the runner; the runner refuses to start without it. Set it on both sides. |
| `MCP_RUNNER_ORG_ID` | string | *(empty)* | Runner: the only organization it serves. Empty: the first one that uses it. |
| `MCP_RUNNER_SHARED` | bool | `false` | Runner: `true` serves every organization, with **no isolation** between them (see [Command MCP servers](/administer/security)). |
| `MCP_RUNNERS` | JSON | *(empty)* | API: the runners of further organizations, `{"<org id>": {"url": "...", "token": "..."}}`, each with its own token. |
| `MCP_RUNNER_CACHE_DIR` | path | `/cache` | Runner: each organization's package caches (npm, uv), installed server programs and lasting server data. Mount a volume here. |
| `MCP_RUNNER_WORK_DIR` | path | `/tmp/mcp-work` | Runner: per-organization scratch directories. |
| `MCP_RUNNER_LISTEN_PORT` | int | `8100` | Runner: the port it listens on, for a runner started by hand. The images and the chart expect the default. |
| `MCP_RUNNER_MAX_PROCESSES` | int | `32` | Runner: servers running at once. |
| `MCP_RUNNER_MAX_PROCESSES_PER_ORG` | int | `8` | Runner: servers one organization may run at once. |
| `MCP_RUNNER_MAX_LIFETIME_SECONDS` | int | `1800` | Runner: a server is stopped after this long. |

### Slack Assistant (Socket Mode)

> [!NOTE]
> **Slack bots are configured in the cockpit.** Under **Settings → Slack**, administrators add one or more bots, each a Slack app with its own tokens (stored encrypted), agent or router, and response mode. `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` are **ignored** since 0.3.1 (start-up logs a warning when they are set); `SLACK_TEAM_ID`, `SLACK_DEFAULT_ORG_ID`, `SLACK_DM_POLICY`, `SLACK_OUTBOUND_CHANNELS`, `SLACK_ALLOWED_TOOLS` and `SLACK_WEB_BASE_URL` are deprecated in favour of the workspace binding and the organization's `slack` settings. The other variables below remain the operator's limits for every bot.

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `SLACK_BOT_TOKEN` | string | `""` | *(Ignored)* Each bot's token is entered in **Settings → Slack**. |
| `SLACK_APP_TOKEN` | string | `""` | *(Ignored)* Each bot's app-level token is entered in **Settings → Slack**. |
| `SLACK_THREAD_CONTEXT_LIMIT` | int | `20` | Number of recent messages from the current Slack thread auto-injected into the agent system prompt. |
| `SLACK_THREAD_CONTEXT_MAX_CHARS` | int | `6000` | Character budget for the injected Slack thread transcript (freshest messages kept). |
| `SLACK_READ_TOOL_MAX_CHARS` | int | `24000` | Character budget for the transcripts the on-demand `slack_read_thread` and `slack_read_channel_history` tools return. |
| `SLACK_TEAM_ID` | string | `""` | *(Deprecated)* Workspace id. Discovered automatically via `auth.test` on bot connection. |
| `SLACK_ALLOWED_TOOLS` | string | `*` | *(Deprecated)* Tool allowlist; use the organization's `slack.allowed_tools` setting or a bot's **Policy**. |
| `SLACK_BLOCKED_TOOLS` | string | `git_revert,git_open_pr,git_push` | Platform-wide deny list: tools denied to people who have not linked their account, across all Slack bots. Taking the publishing tools out of it does not let those people publish. |
| `SLACK_MAX_ATTACHMENTS_PER_TURN` | int | `5` | Slack files ingested per turn; the rest are skipped and reported back to the caller. |
| `SLACK_MAX_CONSECUTIVE_FAILURES` | int | `3` | Requests of one person that Majordome failed in a row (the provider, the sandbox, an internal error) before their next ones are paused (`0` disables). Nobody else is paused. |
| `SLACK_FAILURE_COOLDOWN_SECONDS` | int | `300` | How long that pause lasts. |
| `SLACK_USER_TURNS_PER_MINUTE` | int | `12` | Token-bucket capacity per `(team, user)`. Platform-level ceiling. |
| `SLACK_CHANNEL_TURNS_PER_MINUTE` | int | `30` | Token-bucket capacity per `(team, channel)`. Platform-level ceiling. |
| `SLACK_FILE_DOWNLOAD_TIMEOUT_SECONDS` | float | `30` | Download timeout for Slack-hosted files. |
| `SLACK_EXTERNAL_PEOPLE` | enum | `refuse` | Whether Slack guest accounts and people of other organizations (Slack Connect) may use the bots: `refuse` or `allow`. The organization setting `slack.external_people`, or a bot's **Policy**, overrides it. |
| `SLACK_DM_POLICY` | enum | `paired` | *(Deprecated)* Who the agent may DM. The organization's `slack.dm_policy` (`paired` unless changed), or a bot's **Policy**, takes its place. |
| `SLACK_HEALTH_CHECK_SECONDS` | float | `30` | How often the Socket Mode watchdog checks the connection; two failed checks in a row reconnect it (`0` disables it). |
| `MAJORDOME_PUBLIC_URL` | url | *(`NEXTAUTH_URL`; the Helm chart and both Compose files set it)* | Public address of the web app. Slack and chat threads, ticket comments and the Slack app manifest link to it (an organization can override Slack's links with `slack.web_base_url`). |
| `SLACK_OUTBOUND_CHANNELS` | csv | *(empty)* | *(Deprecated)* Channel ids where missions and web sessions may post while the organization's `slack.outbound_channels` is empty; `*`: every channel the bot was invited to. A Slack thread follows the organization's list only. Configured per bot under **Policy**. |

### Git Engine & GitHub App

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `GITHUB_APP_ID` | string | `None` | GitHub App ID used for authenticating API calls and generating installation tokens. |
| `GITHUB_APP_ALLOW_UNVERIFIED_INSTALLATION_MAPPING` | bool | `false` | By default an administrator maps an App installation only if their own GitHub account (the authorization given during the installation, else their linked account) has access to it. `true` maps any installation GitHub knows: only for a deployment with a single organization. |
| `GITHUB_APP_SLUG` | string | `None` | The App's URL slug; enables the "Install on a GitHub account" link in Settings > Organization > Git & GitHub. |
| `MAJORDOME_DEFAULT_SANDBOX_IMAGE` | string | `ghcr.io/misfits09/majordome-sandbox:0.21.1` | Default image for new sandboxes (`sandboxes.default_image`): the devbox with git, Python, Node, uv and ripgrep (its `gh` only points the agent to the `github_*` tools, since the sandbox holds no GitHub credential). Pinned to the platform's release. Set it to a mirror in your own registry for private or air-gapped installs. |
| `MAJORDOME_POLYGLOT_SANDBOX_IMAGE` | string | `ghcr.io/misfits09/majordome-sandbox-polyglot:0.21.1` | The *Polyglot* sandbox type every organization starts with: the devbox plus Go, Rust and Java 21. |
| `MAJORDOME_BROWSER_SANDBOX_IMAGE` | string | `ghcr.io/misfits09/majordome-sandbox-browser:0.21.1` | The *Browser* sandbox type every organization starts with: the devbox plus a headless Chromium (`browser` capability). |
| `GITHUB_APP_ALLOW_UNMAPPED_INSTALLATIONS` | bool | `false` | Legacy single-organization mode: mint App tokens for an installation no organization has mapped. Leave off when organizations share the platform. |
| `GITHUB_APP_PRIVATE_KEY` | string | `None` | RSA private key PEM for the GitHub App. |
| `GITHUB_WEBHOOK_SECRET` | string | `None` | HMAC SHA-256 secret configured in GitHub App settings to verify webhook payloads. It opens every organization with a mapped installation: never share it ([why](/administer/forges#webhook-secrets)). |
| `GITHUB_TRIGGER_LABEL` | string | `ai-fix` | The issue label of the built-in mission of an organization that has no mission on forge events (see Missions). The built-in mission follows a change of this label until someone edits its triggers. Helm: `github.triggerLabel`. |
| `GITLAB_URL` | string | `https://gitlab.com` | The GitLab the platform works with (gitlab.com or self-hosted): repositories on it are cloned through the git gateway, published and given merge requests. |
| `GITLAB_WEBHOOK_SECRET` | string | `None` | The deployment's secret token for GitLab webhooks (`POST /v1/webhooks/gitlab`); see [webhook secrets](/administer/forges#webhook-secrets). |
| `GITLAB_TOKEN` | string | `None` | A deployment token used for GitLab repositories when the member added none of their own (Settings > Git identity). |
| `BITBUCKET_WEBHOOK_SECRET` | string | `None` | The deployment's secret Bitbucket Cloud signs its webhooks with (`POST /v1/webhooks/bitbucket`); see [webhook secrets](/administer/forges#webhook-secrets). |
| `BITBUCKET_TOKEN` | string | `None` | A deployment credential used for Bitbucket repositories when the member added none of their own: a workspace or repository access token, or `e-mail:API token`. |
| `BITBUCKET_URL` / `BITBUCKET_API_URL` | string | `https://bitbucket.org` / `https://api.bitbucket.org/2.0` | Bitbucket Cloud's addresses. Change them only to go through a proxy; Bitbucket Data Center has another API and is not supported. |
| `FORGE_TOKENS_ORG_ID` | string | `None` | The only organization `GITLAB_TOKEN` and `BITBUCKET_TOKEN` may be used for. Empty: every organization of the deployment can reach what those tokens reach, so set it when there are several. |
| `MAJORDOME_WEBHOOK_SHARED_SECRET_ANY_ORG` | bool | `false` | With several organizations, lets the deployment's webhook secrets name any organization in `?org=` again, except one with its own [webhook secret](/administer/forges#webhook-secrets). For migrating only. |
| `JIRA_WEBHOOK_SECRET` | string | `None` | The deployment's secret of Jira webhooks (`POST /v1/webhooks/jira`, `X-Hub-Signature: sha256=…`); see [webhook secrets](/administer/forges#webhook-secrets). |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` | string | `None` | Where and as whom a session started from a Jira issue comments its outcome on the issue. |
| `LINEAR_WEBHOOK_SECRET` | string | `None` | The deployment's signing secret of Linear webhooks (`POST /v1/webhooks/linear`); see [webhook secrets](/administer/forges#webhook-secrets). |
| `LINEAR_API_KEY` | string | `None` | Key a session started from a Linear issue comments its outcome with. |
| `TRACKER_TOKENS_ORG_ID` | string | `None` | The only organization whose sessions comment with the Jira and Linear credentials above. Required when the deployment serves several organizations: left empty there, nothing is commented. |

### Microsoft Teams, Mattermost and Discord

Helm: `integrations.*` (secrets in the chart's Secret or `integrations.existingSecret`). Each platform is on when its variables are set.

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `TEAMS_APP_ID` | string | `None` | The Azure Bot's Microsoft App ID. Its messaging endpoint is `https://<your address>/v1/chat/teams/messages`. |
| `TEAMS_TENANT_ID` | string | `None` | The Microsoft Entra tenant of a single-tenant bot (its *App Tenant ID*), which is what Azure creates now. Leave empty only for an older multi-tenant bot. A message of another tenant is refused: give the tenant's ID, not its domain name, or list it in `TEAMS_ALLOWED_TENANT_IDS`. |
| `TEAMS_ALLOWED_TENANT_IDS` | string | `None` | Ids of the Microsoft Entra tenants whose people may write to the bot, comma separated; `*` accepts any tenant, as before. Empty: `TEAMS_TENANT_ID` alone. A multi-tenant bot with neither answers only people who linked their account. |
| `TEAMS_APP_PASSWORD` | string | `None` | The Azure Bot's client secret (for replies through the Bot Connector). |
| `MATTERMOST_URL` | string | `None` | The Mattermost server (`https://chat.example.com`). |
| `MATTERMOST_BOT_TOKEN` | string | `None` | A Mattermost bot account's access token. |
| `DISCORD_BOT_TOKEN` | string | `None` | A Discord bot's token. It needs no privileged intent. |
| `DISCORD_GUILD_IDS` | string | `None` | Ids of the Discord servers whose people may ask without linking an account, comma separated. Empty: only linked people, since anyone can join a public server. |
| `DISCORD_API_URL` | string | `https://discord.com/api/v10` | Discord's API address; change it only to go through a proxy. |
| `CHAT_BRIDGE_ORG_ID` | string | `MAJORDOME_WEBHOOK_ORG_ID` | The organization Teams, Mattermost and Discord work for: one per deployment. |
| `GIT_BOT_NAME` | string | `Majordome Bot` | Author name injected into Git commits. |
| `GIT_BOT_EMAIL` | string | `bot@majordome.internal` | Author email injected into Git commits. |
| `GIT_DEFAULT_BRANCH` | string | `main` | Default target branch for repository checkouts. |
| `MAJORDOME_PROVIDER_CATALOGUE` | bool | `1` | Read each model's context window and largest reply from OpenRouter's public listing at start-up and every six hours, so a new model is not held to a default window. Set `0` for an air-gapped deployment (LiteLLM's table and the model family are used instead). |
| `MAJORDOME_DRAIN_WAIT_SECONDS` | int | `0` | When the API stops, wait up to this long for the turns it is running to finish instead of interrupting them (they resume with a recap otherwise). Raise `backend.terminationGracePeriodSeconds` above it. Useful with several replicas or the cluster bus. |
| `MAJORDOME_GIT_GATEWAY_URL` | string | `http://host.docker.internal:8000` | The API's address **as a sandbox reaches it**, for the git gateway: sandboxes hold no GitHub credential and clone and fetch through `<url>/v1/git/…`. The Docker driver maps `host.docker.internal` to the host on every engine, so the default works when the API publishes port 8000 on the host; the Compose files set the gateway's `MAJORDOME_GIT_PORT`, and the Helm chart sets the backend Service's in-cluster address. |

### External harnesses (Claude Code and Codex)

Agents whose runtime is Claude Code or Codex run the vendor's CLI in their sandbox (or on a member's runner). See [External harnesses](/use/external-harnesses) and [Harness settings](/administer/external-harnesses).

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `MAJORDOME_HARNESS_TOOLS_IMAGE` | string | `ghcr.io/misfits09/majordome-harness-tools:0.11.2` | The tools image (pinned Claude Code and Codex CLIs, a standalone Python and the `majordome-harness` supervisor) mounted read-only at `/opt/majordome-harness` in harness sandboxes and runners' containers. Docker fills one volume per host from it; Kubernetes copies it with an init container. Point it at a mirror for private registries. |
| `MAJORDOME_HARNESS_SUBSCRIPTIONS_IN_SANDBOXES` | bool | `false` | Whether members' own subscriptions may run in this deployment's sandboxes (`harness.subscriptions_in_sandboxes`); otherwise only on their runners. Anthropic's terms allow a person to run the official Claude Code with their own subscription: check that your deployment's use fits them. |
| `MAJORDOME_HARNESS_DISABLED_KINDS` | csv | *(empty)* | Harnesses switched off for every organization (`claude_code`, `codex`), whatever the organizations chose. |
| `MAJORDOME_HARNESS_IDLE_SECONDS` | int | `600` | How long a session's CLI process stays warm after a turn, so a follow-up skips the start. |
| `MAJORDOME_HARNESS_MCP_PEER_CHECK` | bool | `true` | The platform's tools answer only to the harness CLI, and only once: another process of the sandbox or runner that connects gets nothing. Set to `false` if a CLI installed behind a wrapper loses its tools. Helm: `harness.mcpPeerCheck`. |
| `MAJORDOME_HARNESS_TOOLS_DIR` | path | `/opt/majordome-harness` | Where the harness tools are found in a sandbox. Only for development with the fake driver (point it at `tests/fixtures/harness/tools`). |
| `MAJORDOME_RUNNER_PACKAGE_DIR` | path | `/app/runner` | Where the backend image keeps the runner wheel it serves at `/v1/runners/package/<file>`. |
| `MAJORDOME_RUNNER_TOKEN` | string | *(empty)* | On a member's machine: the runner token, instead of `majordome-runner connect --token`. |
| `MAJORDOME_RUNNER_HOME` | path | `~/.majordome-runner` | On a member's machine: where the runner keeps sessions and the member's own sign-in (readable by them alone). |
| `CODEX_HOME` | path | `~/.codex` | On a member's machine: where `codex login` keeps the sign-in the runner gives Codex. |
| `MAJORDOME_RUNNER_MEMORY` | string | `8g` | On a member's machine: the memory of a session's container (`0`: no limit). |
| `MAJORDOME_RUNNER_CPUS` | number | *(empty)* | On a member's machine: the CPUs of a session's container (empty: no limit). |
| `MAJORDOME_RUNNER_PIDS` | integer | `1024` | On a member's machine: the processes of a session's container (`0`: no limit). |
| `MAJORDOME_RUNNER_IDLE_MINUTES` | number | `30` | On a member's machine: stop a session's container after this long without use (`0`: never). |
| `MAJORDOME_RUNNER_NEW_PRIVILEGES` | flag | *(empty)* | On a member's machine: `1` lets commands in a session's container gain privileges (`sudo`). |

### Sandbox sizing, web access, tracing and tuning

| Environment Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `SANDBOX_CPU_LIMIT` | string | `500m` | Kubernetes only. CPU limit of a sandbox **when no setting sets one**: the sandbox's resources (organization, sandbox type and agent) and a placement profile always win over this variable. |
| `SANDBOX_MEMORY_LIMIT` | string | `512Mi` | Kubernetes only. Memory limit of a sandbox under the same rule as `SANDBOX_CPU_LIMIT`. |
| `SANDBOX_CPU_REQUEST` | string | `50m` | Kubernetes only. CPU the scheduler reserves for a sandbox (a placement profile may override it). |
| `SANDBOX_MEMORY_REQUEST` | string | `128Mi` | Kubernetes only. Memory the scheduler reserves for a sandbox (a placement profile may override it). |
| `SANDBOX_EPHEMERAL_STORAGE_LIMIT` | string | `10Gi` | Kubernetes only. What a sandbox may write outside `/workspace`, on its node's own disk. Past it that sandbox is evicted and starts again at the next command, its workspace kept. `0` sets no limit (Helm: `sandbox.ephemeralStorage.limit`; a placement profile may override it). |
| `SANDBOX_EPHEMERAL_STORAGE_REQUEST` | string | `512Mi` | Kubernetes only. The node disk the scheduler reserves for a sandbox. `0` reserves none (Helm: `sandbox.ephemeralStorage.request`). |
| `CLOUD_PROVIDER` | string | *(unset)* | Cloud of the cluster (`aws`, `azure`, `gcp`), used to pick a persistent-volume storage class when none is configured. `K8S_CLOUD_PROVIDER` is the same variable. |
| `MAJORDOME_EGRESS_PROXY_IMAGE` | string | `python:3.12-slim` | Docker driver only. Image of the allow-listing egress proxy started for restricted sandboxes, and the base of the firewall image below: a Debian or Alpine image with `python3` (for another base, set the firewall image too). |
| `MAJORDOME_NETWORK_GATE_IMAGE` | string | built once | Docker driver only. Image of the per-sandbox firewall; it needs `python3` and `iptables`. Unset, the driver builds it from the proxy image on first use (which needs its distribution's package mirror); set it on air-gapped hosts. A sandbox whose firewall cannot be installed does not start. |
| `MAJORDOME_SANDBOX_ALLOWED_INTERNAL_CIDRS` | list | empty | Internal ranges sandboxes may reach, as comma-separated CIDRs (an internal package mirror, a self-hosted forge). Every other private, shared, link-local and cloud metadata address, the Docker host and other sandboxes stay blocked, whatever an organization chooses. `0.0.0.0/0,::/0` removes the block (on Docker, unrestricted sandboxes then get the plain default network). Set on the Helm chart with `sandbox.networkPolicy.allowedInternalCidrs`. An organization with `block_internal_subnets` keeps these ranges closed to its own sandboxes. |
| `CORS_ALLOW_ORIGINS` | string | `http://localhost:3000` | Comma-separated origins the API accepts cross-origin browser requests from. |
| `ADMIN_EMAILS` | string | *(unset)* | Comma-separated e-mail addresses that receive the administrator role when they sign in (`INITIAL_ADMIN_EMAIL` does the same for one address). |
| `OPENROUTER_API_KEY` | secret | *(unset)* | The deployment's own OpenRouter key: the fallback when a member and the organization have no key of their own (see the *Members' own keys* model setting); an organization credential for the same provider replaces it for that organization. |
| `LITELLM_LOCAL_MODEL_COST_MAP` | boolean | `True` | Model prices, context sizes and supported parameters come from the table shipped with the release. `False` downloads LiteLLM's current table from its public repository at each start: newer models and prices, but behaviour and spend can then change without a release (Helm: `global.downloadModelPrices`). |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | string | *(unset)* | Turns on OpenTelemetry tracing and names the OTLP collector. Without it tracing is off. |
| `OTEL_SERVICE_NAME` | string | `majordome-api` | Service name reported with traces. |
| `MAJORDOME_TERMINAL_RECONNECT_SECONDS` | int | `30` | Seconds a terminal whose page was reloaded or disconnected is kept, so the same person in the same browser tab gets the shell back. Then it is closed. `0` closes it at once. With several API replicas the reload must reach the replica that holds the shell (see *Running more than one replica* in [Production hardening](/operate/hardening)). |
| `MAJORDOME_TERMINAL_IDLE_SECONDS` | int | `900` | Seconds without input after which an interactive terminal is closed. A terminal in which a command still runs stays open until the command has ended. |
| `MAJORDOME_MAX_CACHED_SESSIONS` | int | `256` | Sessions whose conversation the orchestrator keeps in memory (least recently used evicted first). |
| `ALEMBIC_CONFIG` | path | *(auto)* | Path of `alembic.ini` for migrations when it is not in the working directory. |
| `GITHUB_API_URL` | string | `https://api.github.com` | GitHub API base URL. For GitHub Enterprise Server, `https://ghe.example.com/api/v3`: every GitHub address follows it (see [GitHub Enterprise Server](/administer/github#github-enterprise-server)). Helm: `github.apiUrl`. |
| `GITHUB_APP_DEFAULT_PERMISSIONS` | string | `contents:read,pull_requests:read` | Permissions the GitHub App token requests when the organization's *app_token_permissions* setting is empty. |

### Retired variable names

These names still work but log a warning at start-up; use the name on the right.

| Retired name | Use instead |
| :--- | :--- |
| `MAX_TURNS` | `AGENT_MAX_TURNS` |
| `SANDBOX_DRIVER` | `DEFAULT_SANDBOX_DRIVER` |
| `DEFAULT_MODEL` | `MAJORDOME_DEFAULT_MODEL` |

---

### Who may open a chat thread's session

| Variable | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `MAJORDOME_CHAT_LINK_ACCESS` | `public` \| `threads` | `public` | `public`: a session opened in Slack, Mattermost or Discord is readable from its link by every member of the organization only when the platform confirms the channel is public; otherwise only those who took part, and whoever it is shared with, can open it. Threads of sessions created before this rule count as participants-only until someone writes in them again. `threads`: the earlier rule, every shared thread is readable from its link, a private channel's too. Helm: `security.chatLinkAccess`. |

## 2. Settings you change in the app

Environment variables configure the **deployment**. Everything about how the agent behaves for your organization (models, spend, approval policy, sandboxes, Slack, GitHub rules, member defaults) is a **setting** you change in the app under *Settings*. Each setting has a policy saying who decides it (the operator, the organization, or the member within the organization's default, which an administrator can lock); a few take their operator default from an environment variable (for example `AGENT_MAX_TURNS`, `GIT_BOT_NAME`, `GIT_BOT_EMAIL`, `GIT_DEFAULT_BRANCH`, `GITHUB_APP_DEFAULT_PERMISSIONS`). They are all listed, with defaults and descriptions, in the [settings reference](/administer/settings-reference).
