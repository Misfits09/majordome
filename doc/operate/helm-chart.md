---
title: Helm chart reference
description: "What the chart installs and the values that matter."
---

The chart is published as an OCI package, `oci://ghcr.io/misfits09/charts/majordome`: you need no checkout. For a first install, follow [Kubernetes with Helm](/install/kubernetes); this page is the reference.

---

## 1. Chart Structure

```text
deploy/helm/platform/
├── Chart.yaml                  # Chart metadata and semantic versioning
├── values.yaml                 # Configurable deployment values
├── templates/
│   ├── _helpers.tpl            # Template name and label helpers
│   ├── backend/
│   │   ├── deployment.yaml     # Backend FastAPI control plane (2+ replicas)
│   │   ├── service.yaml        # ClusterIP service on port 8000
│   │   ├── serviceaccount.yaml # ServiceAccount for sandbox management
│   │   └── rbac.yaml           # Role & RoleBinding in agent-sandboxes
│   ├── frontend/
│   │   ├── deployment.yaml     # Next.js 16 standalone server (2+ replicas)
│   │   └── service.yaml        # ClusterIP service on port 3000
│   ├── ingress.yaml            # Ingress rules for Web UI and REST/WebSocket API
│   ├── mcp-runner/             # Dedicated pod for command MCP servers (optional, on by default)
│   │   ├── deployment.yaml     # Non-root, read-only root filesystem, caps dropped
│   │   ├── service.yaml        # ClusterIP on port 8100
│   │   ├── pvc.yaml            # Package-cache volume
│   │   ├── secret.yaml         # Shared token (generated once, kept across upgrades)
│   │   └── networkpolicy.yaml  # Ingress from the backend only; internet egress, no private networks
│   ├── configmap.yaml          # Environment settings
│   ├── secrets.yaml            # Database connection, encryption key, Slack tokens
│   └── sandboxes/
│       ├── namespace.yaml      # Dedicated agent-sandboxes namespace
│       ├── networkpolicy.yaml  # SSRF metadata blocking (169.254.169.254)
│       └── resourcequota.yaml  # Caps max pods and storage in sandboxes namespace
```

---

## 2. Install

A production `values.yaml`, with your own PostgreSQL:

```yaml
global:
  domain: agents.example.com

auth:
  sessionSecret: "<32 characters or more>"
  initialAdminEmail: you@example.com
  oidc:                                 # or auth.local for password sign-in
    issuer: https://login.example.com
    clientId: majordome
    clientSecret: "<client secret>"

backend:
  encryption:
    masterKey: "<openssl rand -hex 32>"
  database:
    url: "postgresql+asyncpg://majordome_app:<password>@pg.internal:5432/majordome"
    adminUrl: "postgresql+asyncpg://<schema owner>:<password>@pg.internal:5432/majordome"

postgresql:
  enabled: false                        # true, the default, runs one in the cluster and ignores backend.database

sandbox:
  storageClass: gp3                     # managed-csi on AKS, pd-balanced on GKE
```

```bash
helm install majordome oci://ghcr.io/misfits09/charts/majordome \
  --version 0.20.0 \
  --namespace majordome --create-namespace \
  --values values.yaml
```

List every value of a release, or upgrade to it:

```bash
helm show values oci://ghcr.io/misfits09/charts/majordome --version 0.20.0
```

```bash
helm upgrade majordome oci://ghcr.io/misfits09/charts/majordome \
  --version 0.20.0 \
  --namespace majordome --values values.yaml
```

---

## 3. External Kubernetes Secrets & Production Hardening

In production environments, credentials should not be stored in plaintext inside `values.yaml`. Majordome natively supports referencing existing Kubernetes Secrets (e.g. provisioned via **External Secrets Operator**, **Sealed Secrets**, **Vault CSI Provider**, or **AWS/GCP Secrets Manager**).

When an `existingSecret` is configured, Majordome bypasses internal Secret creation and mounts credentials directly into the backend Pod using Kubernetes `secretKeyRef`.

### Database Credentials
With your own PostgreSQL (`postgresql.enabled: false`), give `backend.database.url` (the application
role) and `backend.database.adminUrl` (the schema owner, which runs the migrations; the same URL if
one role does both), or a Secret that holds both. URLs given by `backend.extraEnv` or
`backend.extraSecretRefs` are taken too. Argo CD and `helm template`, which cannot see whether a
release already runs with `url` alone, render it for both roles as 0.20.0 did: set `adminUrl` there.
```yaml
backend:
  database:
    existingSecret: "my-db-credentials"
    existingSecretKey: "DATABASE_URL"              # the default
    existingSecretAdminKey: "ADMIN_DATABASE_URL"   # the default; both keys must exist
```

### Scaling out

The backend scales horizontally once uploaded files are in a bucket (see
[Uploaded files](#uploaded-files)). With `backend.eventBus: auto` (the default) the chart turns on the
PostgreSQL-backed event bus whenever autoscaling is enabled or `backend.replicas > 1`: all replicas
number a session's events from one shared counter, deliver them to each other's WebSocket clients
and forward approvals, answers and cancels to the replica running the turn (a decision nobody
holds is still reported as "not found"). Delivery is at-most-once, like the single-process bus;
a client that misses events resumes by sequence number or refetches the session snapshot.
`ClientIP` session affinity stays on as a safety net for the few caches that are still per pod.

Autoscaling is on when `backend.autoscaling.enabled` is `true`, or when it is left empty and
`minReplicas`, `maxReplicas` or `targetCPUUtilizationPercentage` is set. Set it to `false` to keep
`backend.replicas` whatever the others say.

### Uploaded files

Files people attach are kept in an S3-compatible bucket, or else on a volume of the backend:

```yaml
backend:
  attachments:
    s3:
      bucket: "majordome-uploads"
      region: "eu-west-3"
      existingSecret: "majordome-s3"   # AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
```

| Without a bucket | With a bucket |
| :--- | :--- |
| A `ReadWriteOnce` claim (`<release>-attachments`, 10Gi, kept on uninstall) | No volume |
| One replica only: the chart refuses `backend.replicas > 1` and autoscaling | Any number of replicas |
| The pod is recreated on upgrade, with a short interruption | Rolling upgrade |

`backend.attachments.persistence` sets the claim (`storageClass`, `size`, `existingClaim`). Without a
default storage class, name one there; `persistence.enabled: false` keeps files inside the
container, where every restart loses them.

To move from the volume to a bucket, copy the files before you switch. Their names are the same:

```bash
kubectl cp <backend-pod>:/var/lib/majordome/attachments ./attachments
aws s3 sync ./attachments s3://majordome-uploads/attachments/
```

The key needs `s3:GetObject`, `s3:PutObject` and `s3:DeleteObject` on the bucket's objects. Retention
windows delete expired files; in a bucket with versioning, add a lifecycle rule that also expires
noncurrent versions, or they stay.

With the ingress-nginx controller, the chart allows request bodies large enough for one upload
(`nginx.ingress.kubernetes.io/proxy-body-size`: 30 MB by default, more when you raise
`backend.env.MAJORDOME_ATTACHMENT_MAX_BYTES`; an annotation you write yourself stays). Another
controller or proxy in front needs the same, or uploads fail above its own limit.

### Database Migrations

Alembic is the only thing that changes the schema. Each backend pod runs an `migrate` init container
(`/app/deploy/docker/migrate.sh`) as the schema owner (`ADMIN_DATABASE_URL`) before the API
container starts; concurrent replicas queue on a PostgreSQL advisory lock, so a three-replica
rollout applies each revision exactly once. The API itself only *verifies* the database is at the
Alembic head it was built for and **refuses to start** (`ENVIRONMENT=production`) otherwise - it
never creates tables or RLS policies at runtime, and it never silently falls back to in-memory
storage in production.

```yaml
backend:
  migrations:
    enabled: true   # set to false only if your pipeline runs `alembic upgrade head` itself
```

### Bundled PostgreSQL passwords

The bundled database has two roles, the superuser that migrates and the application role. Set
`postgresql.password` (and `appPassword`, or one serves both), name a Secret, or leave them empty:

```yaml
postgresql:
  existingSecret: "my-pg-secret"                  # its one password serves both roles
  existingSecretPasswordKey: "POSTGRES_PASSWORD"  # the default
```

- **Empty:** two passwords are generated and kept across upgrades, in the Secret
  `<release>-majordome-postgres-passwords`. A release installed by 0.20.0 keeps the password it has,
  including the former default `postgres_prod_password`: set a new `password` to replace it.
- **Changing a password:** the server takes the configured passwords at each start. The chart
  restarts it when the values change; after changing your own Secret, restart it
  (`kubectl rollout restart statefulset <release>-majordome-postgres`), then the backend. With URLs
  of your own (`backend.database.existingSecret`, `backend.extraEnv` or `backend.extraSecretRefs`), or
  with `postgresql.syncPasswords: false`, the roles are left as they are. Argo CD cannot look into a
  Secret of `extraSecretRefs`: with a database URL in one, set `syncPasswords: false`.
- **Argo CD, `helm template`:** a tool that renders without reading the cluster cannot see the
  passwords in use. Set them, or a Secret. With none, they are derived from
  `backend.encryption.masterKey`, else from `auth.sessionSecret`, and a release installed by 0.20.0
  takes the derived ones at its next sync. With both of those in Secrets, or with
  `postgresql.syncPasswords: false`, the chart renders 0.20.0's default, `postgres_prod_password`,
  which is public: set a password there.

Only the backend's pods may connect to the database (`postgresql.networkPolicy`): list other peers,
such as your backup job, in `additionalFrom`, or set `enabled: false`.

### Encryption Master Key
```yaml
backend:
  encryption:
    existingSecret: "my-vault-secret"
    existingSecretKey: "ENCRYPTION_MASTER_KEY" # Defaults to ENCRYPTION_MASTER_KEY
    # Only while you rotate the key: where this Secret holds the retired ones
    existingSecretPreviousKeysKey: "ENCRYPTION_PREVIOUS_KEYS"
```
With an inline `masterKey`, put the retired keys in `previousKeys`. See
[Rotating the master key](/administer/security#a-rotating-the-master-key).

### AI Model Provider API Keys
Configure provider keys using unified `existingSecret` / `existingSecretKey` parameters:
```yaml
models:
  openrouter:
    existingSecret: "external-ai-keys"
    existingSecretKey: "OPENROUTER_API_KEY"
  anthropic:
    existingSecret: "external-ai-keys"
    existingSecretKey: "ANTHROPIC_API_KEY"
  openai:
    existingSecret: "external-ai-keys"
    existingSecretKey: "OPENAI_API_KEY"
  deepseek:
    existingSecret: "external-ai-keys"
    existingSecretKey: "DEEPSEEK_API_KEY"
  gemini:
    existingSecret: "external-ai-keys"
    existingSecretKey: "GEMINI_API_KEY"
```

### GitHub App & Slack Integrations
Depending on your setup, you can configure GitHub App automation and/or Slack Socket Mode. All keys are optional. There is no deployment-wide GitHub token: organizations use their mapped App installation, members their own linked account.

```yaml
# If using GitHub App automation or live PR creation:
github:
  existingSecret: "github-credentials"
  # Set only the keys you use:
  existingSecretAppIdKey: "GITHUB_APP_ID"                  # GitHub App ID
  existingSecretPrivateKeyKey: "GITHUB_APP_PRIVATE_KEY"     # RSA private key PEM
  existingSecretWebhookSecretKey: "GITHUB_WEBHOOK_SECRET"   # Webhook HMAC secret
```

The GitLab, Jira, Linear, Teams, Mattermost, Bitbucket and Discord credentials of `integrations` can
come from a Secret of yours instead, named in `integrations.existingSecret`, whose keys are the
variables (`GITLAB_TOKEN`, `JIRA_API_TOKEN`, ...). Client secrets, keys and passwords written in the
values are stored in the chart's Secrets: no Deployment holds one in clear.

Slack tokens are not deployment values: each Slack bot's tokens are pasted in **Settings → Slack** and stored encrypted with the master key. The chart's former `backend.slack.botToken`, `appToken` and `existingSecret*` values were removed in 0.3.1.

### Authentication & Single Sign-On (Google, GitHub & OIDC)
Majordome supports Google Workspace, GitHub OAuth, and OIDC JWT validation out of the box. You can configure identity providers via Helm values:
```yaml
auth:
  # enabled: false offers none of the providers below; unset, naming one is enough
  nextauthUrl: "https://majordome.company.com" # Optional: defaults to https://{{ .Values.global.domain }} if TLS enabled, else http://
  # Initial administrator bootstrapping:
  initialAdminEmail: "admin@company.com" # First-time setup administrator email
  adminEmails: "lead@company.com, ops@company.com" # Comma-separated list of additional administrators
  # Either provide a plaintext secret or load it from an external Kubernetes Secret (Vault, External Secrets Operator, etc.):
  existingSecret: "corporate-auth-secrets" # Kubernetes Secret name
  existingSecretNextAuthKey: "NEXTAUTH_SECRET" # Secret key (defaults to NEXTAUTH_SECRET)
  # nextauthSecret: "strong-random-32-chars" # Alternative: plaintext secret if not using existingSecret
  # Optional: Corporate OIDC (Keycloak, Okta, Azure AD)
  oidc:
    issuer: "https://auth.company.com"
    # audience: "majordome" # to accept the provider's bearer tokens on the API
    # assumeEmailVerified: true # for a provider that never sends email_verified (Entra ID)
    # groupsClaim: "groups" # the claim that lists a person's groups, which may give a role or a team
    clientId: "my-oidc-client-id"
    existingSecret: "corporate-auth-secrets"
    existingSecretClientSecretKey: "OIDC_CLIENT_SECRET"
  # The only e-mail domains that may sign in, even for invited people and listed administrators.
  # Leave it out to admit members, invited people and those administrators from any domain:
  allowedDomains: "company.com"
  # openSignIn: true # anyone with a Google or GitHub account becomes a member
  # Optional: Google Workspace SSO with Domain Restriction
  google:
    clientId: "12345-xxx.apps.googleusercontent.com"
    allowedDomain: "company.com" # Same, and pre-filters the account chooser
    existingSecret: "corporate-auth-secrets"
    existingSecretClientSecretKey: "GOOGLE_CLIENT_SECRET"
  # Optional: GitHub OAuth (links members' accounts; signIn also offers GitHub sign-in)
  github:
    signIn: true
    clientId: "gh-client-id"
    existingSecret: "corporate-auth-secrets"
    existingSecretClientSecretKey: "GITHUB_CLIENT_SECRET"
```

### Sandbox Inactivity Reconciliation & Storage
```yaml
sandbox:
  namespace: "agent-sandboxes"
  storageClass: "gp3" # Cloud CSI storage class: gp3 (AWS), managed-csi (Azure), pd-balanced (GCP)
  inactivity:
    pauseSeconds: 1800 # 30 minutes idle -> hibernate sandbox pod
    cleanupSeconds: 0 # 0 = never purge on a timer; >0 purges workspaces of deleted sessions only
  runtimeClassName: "" # e.g. gvisor / kata-qemu
  fsGroupChangePolicy: OnRootMismatch # Always: reset the group's rights at every new pod
  # Placement profiles organization administrators may choose per sandbox type (only
  # operators define them). Pod-spec field names; every field optional.
  profiles:
    gpu:
      description: "GPU pool for ML work"
      nodeSelector: {pool: gpu}
      tolerations: [{key: nvidia.com/gpu, operator: Exists, effect: NoSchedule}]
      resources: {requests: {cpu: "2", memory: 8Gi}, limits: {cpu: "8", memory: 32Gi}}
  quota:
    enabled: true
    pods: "50"                 # sandboxes running at once
    volumes: ""                # workspace volumes, sleeping sessions included; empty: 4 per pod
    requestsStorage: "6000Gi"  # what those volumes ask for together (30Gi each by default)
  # What a sandbox may write outside its workspace, on its node's disk; "0" sets no limit.
  ephemeralStorage: {limit: "10Gi", request: "512Mi"}
```

### PostgreSQL Persistence
When using the built-in PostgreSQL component (`postgresql.enabled: true`), it is deployed as a Kubernetes `StatefulSet` backed by a persistent volume (`volumeClaimTemplate`) rather than ephemeral storage:
```yaml
postgresql:
  enabled: true
  persistence:
    enabled: true
    storageClass: "gp3" # or your cluster default
    size: "10Gi"
```

### Injecting Custom Extra Secrets or Environment Variables
```yaml
backend:
  extraSecretRefs:                 # names of Secrets whose keys become variables
    - "custom-company-secrets"
  extraEnv:
    - name: "CUSTOM_LOG_LEVEL"
      value: "DEBUG"
```

### Pod security

Every pod the chart makes meets the Kubernetes `restricted` Pod Security Standard: unprivileged
user, no capabilities, seccomp, read-only root filesystem (writable folders are volumes), and no
service account token except where the API needs one. Each of `backend`, `frontend` and `postgresql`
has `podSecurityContext` and `securityContext` values.

| Component | User | To know |
| :--- | :--- | :--- |
| Backend | 10001 | `HOME` is `/tmp`. `runAsUser: 0` with `runAsNonRoot: false` makes it root again |
| Frontend | 1001 | |
| PostgreSQL | 999 | The `postgres` user of the Debian images; an Alpine image needs 70 |

Releases up to 0.20.0 ran the API as root and wrote the volume of uploaded files as root. On most
storage `fsGroup` hands it over. `hostPath` and NFS volumes (the `local-path` class of k3s among them)
ignore it, so an upgrade adds an init container, as root, that changes the owner of that volume. It
stays on that release's Deployment, and costs one look at the files at each start.

- In a namespace that enforces `restricted`, set `backend.volumePermissions.enabled: false`.
- Argo CD and `helm template` cannot see the volume: set `backend.volumePermissions.enabled: true`
  for that upgrade if your storage ignores `fsGroup`.
- An NFS export with `root_squash` refuses the change of owner, and uploads then fail: keep the API
  root with `backend.podSecurityContext.runAsUser: 0` and `runAsNonRoot: false`.

### Private registries, placement and volumes

```yaml
global:
  imagePullSecrets: ["internal-registry"]   # in the release namespace; sandboxes: sandbox.imagePullSecrets

backend:          # frontend, mcpRunner and postgresql take the same keys
  nodeSelector: {pool: platform}
  tolerations: [{key: platform, operator: Exists}]
  affinity: {}
  topologySpreadConstraints: []
  extraVolumes: [{name: corporate-ca, secret: {secretName: corporate-ca}}]
  extraVolumeMounts: [{name: corporate-ca, mountPath: /etc/corporate}]
```

### Namespace of the sandboxes

```yaml
sandbox:
  namespace: "agent-sandboxes"
  createNamespace: true        # false: use a namespace that exists
  podSecurity:
    enforce: baseline          # Pod Security level of the namespace the chart makes; "" sets none
```

`helm uninstall` leaves this namespace and the workspace volumes in it: they are the only copy of
unpushed work. Delete them yourself with `kubectl delete namespace agent-sandboxes`. To install again
under another release name, set `createNamespace: false`.

### Probes, Draining, Autoscaling & Session Affinity
Probes for both tiers are configurable through `backend.probes.*` / `frontend.probes.*`. The backend readiness probe targets `/v1/ready` (PostgreSQL ping + code-index stats); liveness stays on the static `/health`:

```yaml
backend:
  # One replica by default. More of them share events through PostgreSQL and need
  # backend.attachments.s3.bucket for uploaded files.
  replicas: 1
  service:
    sessionAffinity: ClientIP
    sessionAffinityTimeoutSeconds: 3600
  probes:
    readiness:
      path: /v1/ready
  terminationGracePeriodSeconds: 60        # drain grace period
  autoscaling:
    enabled: ""      # true | false; empty: on once a setting below is given
    minReplicas: ""  # empty: 1
    maxReplicas: ""  # empty: 4; more than 1 needs backend.attachments.s3.bucket
    targetCPUUtilizationPercentage: ""  # empty: 70
  podDisruptionBudget:
    enabled: true              # made when two replicas are guaranteed (replicas, or minReplicas)
    minAvailable: 1
    blockDrains: false         # true: with one replica too, which stops every node drain
  # Sized against the M2 code-index math: ~9 MB/session, 192 MiB process ceiling.
  resources:
    limits:
      memory: 2Gi
    requests:
      memory: 1Gi
```

Rollouts use `maxUnavailable: 0` / `maxSurge: 1` with an S3 bucket for uploaded files (with a volume the old pod stops before the new one starts), and the `preStop` hook calls `POST /v1/drain` so `/v1/ready` fails before SIGTERM and the pod leaves Service endpoints while in-flight turns complete.

Every key of `backend.env` reaches the API (an empty one stays unset). Those that look like a
credential (`KEY`, `SECRET`, `TOKEN`, `PASSWORD`, `DSN`, ...) go to the chart's Secret, the others to
its ConfigMap, which the web app reads too. A value that is a URL with its credentials (`HTTPS_PROXY`) goes to the Secret too.
Where a value of the chart sets the same variable
(`backend.logLevel` for `LOG_LEVEL`), the value wins. Operational variables:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `MAJORDOME_GLOBAL_CONCURRENCY_LIMIT` | `16` | Process-wide concurrent-turn ceiling |
| `MAJORDOME_SESSION_LOCK_CAPACITY` | `256` | Bound on the bounded per-session single-writer lock registry |
| `MAJORDOME_DB_PING_TIMEOUT_SECONDS` | `2` | Deadline for the `/v1/ready` PostgreSQL ping |
| `MAJORDOME_DB_POOL_SIZE`, `MAJORDOME_DB_MAX_OVERFLOW` | `5`, `10` | Size of each database pool, and what it may open beyond it (see [connections](/operate/hardening#database-connections)) |
| `MAJORDOME_DB_COMMAND_TIMEOUT_SECONDS` | `120` | A query without an answer for this long is given up (`0`: never) |
| `MAJORDOME_TOOL_MAX_CONCURRENCY` | `8` | Concurrent tool calls per session |
| `MAJORDOME_TOOL_PROCESS_CONCURRENCY` | `64` | Concurrent tool calls per API process (all sessions) |
| `MAJORDOME_TOOL_TIMEOUT_SECONDS` | `600` | Per-tool working-time budget (waits for a person excluded); a command's own longer `timeout_seconds` raises it for that call |

---

## 4. Operational & Security Architecture

1. **Direct Ingress Routing:** Ingress routes `/api` and `/v1` directly to backend service port 8000, and WebSocket `/ws` with upgraded connection headers, while all frontend UI routes target Next.js.
2. **Slack Socket Mode:** The Helm chart creates zero Ingress rules or public ports for Slack. Slack Bolt connects outbound via WebSockets.
3. **Dedicated Sandbox Namespace:** Sandboxes live in `agent-sandboxes`, completely isolated from the control plane namespace (`majordome`).
4. **Fine-Grained RBAC:** The backend `ServiceAccount` possesses RBAC permissions to create, delete, and exec pods strictly within `agent-sandboxes`. It has zero permissions in any other namespace. The role was audited against the verbs the driver actually calls: pods (`get`, `list`, `create`, `delete`, `patch`), persistent volume claims (`get`, `list`, `create`, `delete`), per-sandbox NetworkPolicies (`get`, `create`, `update`, `delete`) and `pods/exec`; there is no `watch` and no access to secrets or other kinds. The chart was installed on a throwaway k3d cluster to check the contract: migrations reach head, the backend becomes Ready with the database connected, unauthenticated calls return 401, and a sandbox lifecycle (create, exec, file I/O, PTY, restricted egress, destroy) runs under exactly this role. Sandbox isolation relies on non-root, dropped capabilities, seccomp and the NetworkPolicy; a read-only root filesystem is not applied because agents install toolchains, and the per-container process limit is the kubelet's `podPidsLimit`, which your cluster should set (Docker sandboxes set it per container). Allowlisted host names are resolved to addresses when the sandbox starts, and the pod is given those addresses for them. Beyond the namespace-wide `ResourceQuota`, `sandboxes.max_running_sandboxes` caps one organization so it cannot use up the shared capacity.
5. **No ServiceAccount Mounts in Sandboxes:** All sandbox Pods run with `automountServiceAccountToken: false` to guarantee untrusted code executed in `/workspace` cannot authenticate to Kubernetes APIs.
6. **Container Privilege Hardening & Capability Dropping:** Sandbox containers enforce `allowPrivilegeEscalation: false`, drop dangerous capabilities (`NET_RAW`, `SYS_ADMIN`, `SYS_PTRACE`, `DAC_READ_SEARCH`), and enforce Seccomp profile `RuntimeDefault`.
7. **SSRF Mitigation & Internal Cluster Whitelisting (`NetworkPolicy`):**
   - Restricts egress from `agent-sandboxes`: no private (RFC 1918), shared (`100.64.0.0/10`), link-local or cloud metadata address, which also keeps sandboxes away from each other and from cluster workloads (`blockInternalSubnets: true`).
   - Allows DNS to the cluster's resolver only (`clusterDns`; empty, the default, means CoreDNS, NodeLocal DNSCache and, for GKE with Cloud DNS, port 53 of the metadata address; set your own peers on OpenShift or with a custom resolver).
   - Lets only the operator open an internal range: `sandbox.networkPolicy.allowedInternalCidrs` opens it to unrestricted sandboxes, and to restricted ones whose organization lists it. An organization's own list never opens one.
   - Allows further egress rules (`allowedEgressRules`), e.g. to an in-cluster package mirror by pod selector; they apply to unrestricted sandboxes only.

## MCP runner values

Command (stdio) MCP servers run in a dedicated pod, started per turn and stopped with the turn. Set `mcpRunner.enabled=false` to omit it entirely (nothing of it is rendered; remote MCP servers are unaffected and command servers show as unavailable in the app).

| Value | Default | Meaning |
| :--- | :--- | :--- |
| `mcpRunner.enabled` | `true` | Deploy the runner and point the backend at it (`MCP_RUNNER_URL`, `MCP_RUNNER_TOKEN`) |
| `mcpRunner.image.repository` / `.tag` | `ghcr.io/misfits09/majordome-mcp-runner` / chart version | Runner image; mirror it for private or air-gapped clusters |
| `mcpRunner.token` | `""` | Shared secret; empty generates one and keeps it across upgrades (needs permission to read Secrets at render time, as Helm normally has) |
| `mcpRunner.existingSecret` / `.existingSecretKey` | `""` / `MCP_RUNNER_TOKEN` | Use a Secret you manage instead |
| `mcpRunner.maxProcesses` / `.maxProcessesPerOrg` | `32` / `8` | Servers running at once, in total and for one organization |
| `mcpRunner.organizationId` | `""` | The organization the runner serves; empty: the first one that uses it |
| `mcpRunner.organizations` | `[]` | Further organizations, each given a runner of its own ([why](/administer/security)): an id, or a map with `id` and `token` or `existingSecret` / `existingSecretKey` (needed when the chart is rendered without reading the cluster, as Argo CD does) |
| `mcpRunner.shared` | `false` | One runner for every organization, with no isolation between them |
| `mcpRunner.maxLifetimeSeconds` | `1800` | A server is stopped after this long |
| `mcpRunner.persistence.enabled` / `.size` / `.storageClass` / `.existingClaim` | `true` / `5Gi` / cluster default / `""` | Volume for the package caches, installed server programs and lasting server data (mounted at its `isolated/` sub-directory); without it they live on an emptyDir and are fetched again after a restart |
| `mcpRunner.resources` | 100m / 256Mi, limit 2Gi memory | Sizing for the runner pod (each running server uses memory from it) |
| `mcpRunner.networkPolicy.enabled` | `true` | Ingress only from the backend; egress to DNS and the internet |
| `mcpRunner.networkPolicy.blockInternalSubnets` | `true` | Also forbid private, shared, link-local and cloud metadata addresses (DNS goes to `clusterDns` only) |
| `mcpRunner.networkPolicy.allowedEgressRules` | `[]` | Extra egress rules, e.g. an in-cluster service a server must reach |

The runner holds only the secret it shares with the backend: no database credentials, no master key and no Kubernetes access (`automountServiceAccountToken: false`).

## Observability values

| Value | Default | Meaning |
| :--- | :--- | :--- |
| `backend.logFormat` | `console` | `json` emits one correlated JSON object per line (`request_id`, `org_id`, `user_id`, `session_id`, `trace_id`) |
| `observability.otlpEndpoint` | `""` | OTLP/HTTP collector URL; empty disables tracing |
| `observability.serviceName` | `majordome-api` | `service.name` resource attribute |
| `monitoring.prometheusRule.enabled` | `false` | Installs the alert rules (needs the Prometheus Operator) |
| `monitoring.prometheusRule.labels` | `{}` | Labels your Prometheus selects rules on, such as `release: prometheus` |

## Agent web access values

| Value | Default | Meaning |
| :--- | :--- | :--- |
| `search.provider` | `duckduckgo` | `web_search` backend: `duckduckgo`, `searxng` or `brave` |
| `search.searxngUrl` | `""` | Your SearXNG base URL (enable its `json` format) |
| `search.braveApiKey` | `""` | Brave Search API key (stored in the chart secret) |
| `search.fetchProxy` | `""` | Egress proxy for `web_fetch` (hops are still vetted) |
| `backend.env.MAJORDOME_KB_MAX_DOCUMENT_CHARS` | `2000000` | Largest knowledge-base document |
| `backend.env.MAJORDOME_KB_MAX_CHUNKS_PER_DOCUMENT` | `2000` | Most chunks one document may produce |
| `backend.env.MAJORDOME_RESEAL_AT_START` | `true` | `false` keeps what releases up to 0.18 sealed with another key, so that you can go back to 0.18 |
| `backend.env.MAJORDOME_ALLOW_LIMITED_MAINTENANCE` | `false` | `true` starts the API although `ADMIN_DATABASE_URL` cannot see every organization's rows |
| `global.airGapped` | `false` | Nothing is fetched from the internet at startup: neither model prices, whatever `global.downloadModelPrices` says, nor the model catalogue (see [air-gapped installs](/install/air-gapped)) |
| `global.downloadModelPrices` | `false` | Downloads LiteLLM's current model price table at each start instead of using the one shipped with the release (`LITELLM_LOCAL_MODEL_COST_MAP`) |
| `sandbox.defaultImage` | `""` | Image new sandboxes start from (sets `MAJORDOME_DEFAULT_SANDBOX_IMAGE`); empty uses the published devbox `ghcr.io/misfits09/majordome-sandbox:latest` with git, Python, Node, uv, gh and ripgrep. Point it at a mirror for private or air-gapped clusters |
| `sandbox.imagePullSecrets` | `[]` | Image-pull Secrets (in the sandbox namespace) for a private registry |


## Public URL

The backend receives `MAJORDOME_PUBLIC_URL`, derived the same way as the web app's `NEXTAUTH_URL` (`auth.nextauthUrl`, else `https://<global.domain>` when ingress TLS is on, else `http://<global.domain>`). Slack uses it for the "Open in Majordome" link on every thread; an organization can override it with the `slack.web_base_url` setting.
