---
title: Security and compliance
description: "How tenants are isolated, how secrets are kept, and what is audited."
---

Majordome is built with defense-in-depth principles for enterprise compliance and secure autonomous code execution.

---

## 1. Security Architecture Summary

```
+-----------------------------------------------------------------------------+
| LAYER 1: NETWORK & INGRESS SECURITY                                         |
| - Slack: 100% outbound Socket Mode (No inbound ports or public IP needed)    |
| - GitHub Webhooks: HMAC SHA-256 signature verification                      |
| - OIDC SSO: RS256 JWT signature verification via corporate JWKS             |
+-----------------------------------------------------------------------------+
                                      |
+-----------------------------------------------------------------------------+
| LAYER 2: TENANT ISOLATION (DATABASE)                                        |
| - PostgreSQL 16 Row-Level Security (RLS) enforced at the database engine    |
| - Non-superuser application connections (majordome_app) cannot bypass RLS      |
| - Transaction-local tenant context injection (SET LOCAL app.current_org_id) |
+-----------------------------------------------------------------------------+
                                      |
+-----------------------------------------------------------------------------+
| LAYER 3: CREDENTIAL SECURITY (AT REST)                                      |
| - Model credentials encrypted with hardware-grade AES-256-GCM               |
| - PBKDF2 HMAC-SHA256 (100,000 iterations) with random 16-byte salt per key  |
| - 96-bit unique IVs and 128-bit authentication tags prevent tampering        |
+-----------------------------------------------------------------------------+
                                      |
+-----------------------------------------------------------------------------+
| LAYER 4: RUNTIME SANDBOX ISOLATION                                          |
| - Sandboxes isolated in dedicated agent-sandboxes namespace                 |
| - Kubernetes NetworkPolicy blocks cloud metadata (169.254.169.254/32 SSRF)  |
| - ResourceQuotas prevent runaway CPU/memory or container sprawl             |
+-----------------------------------------------------------------------------+
                                      |
+-----------------------------------------------------------------------------+
| LAYER 5: SUPPLY CHAIN & COMMIT ATTESTATION                                  |
| - Mandatory Co-authored-by git trailers attribute human and AI contributors |
| - Signed commits (GitHub API or GPG), published only through git_push       |
+-----------------------------------------------------------------------------+
```

---

## 2. Cloud Instance Metadata Mitigation (SSRF)

When an autonomous agent runs arbitrary code (such as a developer test suite), malicious dependencies could attempt to exfiltrate IAM role credentials by querying cloud instance metadata endpoints:
- AWS IMDSv1/v2: `http://169.254.169.254/latest/meta-data/`
- GCP Metadata Server: `http://169.254.169.254/computeMetadata/v1/`
- Azure Instance Metadata: `http://169.254.169.254/metadata/instance`

Majordome mitigates this attack vector at the Kubernetes networking layer via an automated `NetworkPolicy`:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: sandbox-network-policy
  namespace: agent-sandboxes
spec:
  podSelector: {}
  policyTypes:
    - Egress
  egress:
    - to:
        - ipBlock:
            cidr: 0.0.0.0/0
            except:  # abridged: see `kubectl get networkpolicy`
              - 169.254.0.0/16   # metadata, link-local
              - 10.0.0.0/8       # private networks, the cluster's own included
              - 172.16.0.0/12
              - 192.168.0.0/16
              - 100.64.0.0/10
```
All agent sandboxes can access the public internet (to clone repositories, install packages, and query APIs), but not cloud metadata, your private networks or the cluster. To let them reach an internal service, name its range: see [Network egress](/administer/sandboxes#network-egress).

---

## 3. Container & Pod Security Hardening

To ensure defense-in-depth against malicious workloads or container escapes executed during autonomous sessions:

### A. Kubernetes Driver Hardening (`K8sSandboxDriver`)
1. **Service Account Token Isolation (`automountServiceAccountToken: false`):**
   Sandbox pods do not mount Kubernetes ServiceAccount tokens under `/var/run/secrets/kubernetes.io/serviceaccount`. Untrusted code running in the sandbox cannot query or compromise cluster APIs.
2. **Privilege Escalation Block (`allowPrivilegeEscalation: false`):**
   Prevents sandbox processes from gaining more privileges than their parent process (disables `setuid` binaries).
3. **Seccomp Profile (`RuntimeDefault`):**
   Enforces the kernel's default seccomp profile, filtering dangerous or deprecated system calls.
4. **Linux Capability Drops:**
   Explicitly drops dangerous Linux capabilities including `NET_RAW` (packet sniffing / spoofing), `SYS_ADMIN` (namespace/mount manipulation), `SYS_PTRACE` (cross-process memory inspection), and `DAC_READ_SEARCH`.

### B. Docker Driver Hardening (`DockerSandboxDriver`)
1. **No New Privileges (`security_opt=["no-new-privileges:true"]`):**
   Guarantees that child processes cannot acquire additional privileges via setuid executables.
2. **Capability Drops (`cap_drop`):**
   Drops `NET_RAW`, `SYS_ADMIN`, `SYS_PTRACE`, and `DAC_READ_SEARCH`.
3. **Fork Bomb Protection (`pids_limit=256`):**
   Restricts the total process count per sandbox container to 256, protecting host daemon availability.
4. **Volume Tenant Isolation:**
   Each session mounts an isolated Docker named volume (`sandbox_vol_<sessionId>`) labelled with the owning organization and user ID.

---

## 4. Unauthenticated Slack Hardening

The Slack bot is intentionally reachable by **anyone in the workspace**, with no Majordome account required. That reach is bounded and observable rather than trusted:

* **Per-workspace quotas** (`slack_workspace_quotas`, migration `007`, RLS-scoped by `org_id`) cap turns per rolling hour and concurrent sessions, and the organization's *Slack workspace* spend limits cap what the workspace's guests spend. The check runs **before** any orchestrator call, so an over-limit request costs zero model tokens and never creates a session.
* **Token-bucket rate limits** per `(team, user)` and `(team, channel)` bound bursts; the buckets live in a bounded in-process LRU so they cannot grow without bound. Rejection counters are exposed on `GET /v1/slack/status`.
* **Server-side tool enforcement:** the Slack tool allowlist and destructive-tool blocklist (`git_revert`, `git_open_pr`, `git_push` by default) are enforced in `ToolRegistry.call_tool`, the same gate that enforces plan mode. The model is never asked to police itself.
* **Abuse guardrails:** a per-turn attachment cap and a pause after several failed requests in a row stop one person's retries from burning budget.
* **Observable denials:** every rejection produces an ephemeral reply to the caller (ephemeral messages are used where Slack supports them) and a status-endpoint counter, so a limit is never an invisible empty response.

Verification: unit tests cover quota/rate-limit allow/deny/expire on an injected fake clock and guardrail decisions; an integration test proves an over-limit turn is rejected with an ephemeral reply and **no** orchestrator call.

---

## 4a. Command MCP servers

A command (stdio) MCP server is an administrator-supplied program, so it never runs in the API pod (which holds the database credentials and the master key) or in an agent sandbox (where the agent's code could read its credentials). It runs in the MCP runner: a separate pod, non-root with a read-only root filesystem and no capabilities, no Kubernetes token, and a NetworkPolicy that accepts connections only from the backend and allows internet egress but not private networks. Each server starts with a clean environment (only the variables configured for it, never the runner's own secret), in its own process group, and is killed when its turn ends or after `maxLifetimeSeconds`. Registering one, an install script, and a member's own values (stored encrypted, never returned) are administrator/owner-only and the first two are recorded in the audit log. The servers of one runner run as the same user in the same container: they can read each other's environment and files. **A runner therefore serves one organization**, and refuses every other. With one organization there is nothing to configure: the runner serves the first organization that uses it.

### One runner per organization

With several organizations, give each its own runner. An organization's id is the `org_id` of `GET /v1/me/access`.

* **Helm:** set `mcpRunner.organizationId` to the organization the existing runner serves (otherwise the first one to use it takes it), and list the others in `mcpRunner.organizations`. Each gets its own Deployment, Service, volume and token.
* **Docker Compose:** set `MCP_RUNNER_ORG_ID`, and add one service per further organization, each with its own token, volume and network, so runners cannot reach each other:

```yaml
# docker-compose.runners.yml, started with: docker compose -f docker-compose.prod.yml -f docker-compose.runners.yml up -d
services:
  mcp-runner-globex:
    extends: {file: docker-compose.prod.yml, service: mcp-runner} # same image and hardening
    environment:
      MCP_RUNNER_TOKEN: ${MCP_RUNNER_TOKEN_GLOBEX:?}
      MCP_RUNNER_ORG_ID: globex_com
    volumes: [mcp_runner_data_globex:/cache]
    networks: [runner-globex]
  backend:
    environment:
      MCP_RUNNERS: '{"globex_com":{"url":"http://mcp-runner-globex:8100","token":"${MCP_RUNNER_TOKEN_GLOBEX}"}}'
    networks: [default, runner-globex]
networks:
  runner-globex: {}
volumes:
  mcp_runner_data_globex:
```

**Tokens with Helm.** Each runner's token is generated and kept across upgrades. Where the chart is rendered without reading the cluster (Argo CD, `helm template`), each render would make new ones and restart the backend and these runners, so name every token yourself: `mcpRunner.token` or `existingSecret` for the first runner, and a map for each of the others.

```yaml
mcpRunner:
  organizationId: acme_com
  existingSecret: majordome-mcp-runner-acme # its key: MCP_RUNNER_TOKEN
  organizations:
    - id: globex_com
      existingSecret: majordome-mcp-runner-globex # or token: "..."
```

Use letters and digits (`openssl rand -hex 32`), different for every runner. After changing a Secret you manage, restart the backend and that runner.

The API ignores `MCP_RUNNERS`, and turns command servers off, when it is malformed or two runners share a token.

**Assign every runner** (`organizationId`, `MCP_RUNNER_ORG_ID`) once there are several organizations. An unassigned runner records its owner in a directory its own servers can delete, so after a restart another organization could take it. A runner of your own manifests must not have an exec health check: it would hand the runner's token to its servers.

**Moving a runner to another organization** (the wrong one used it first, for example): assign it, restart it, then empty its volume. It refuses the assigned organization while another's files are there. This deletes that organization's packages, installed programs and Memory notes.

```bash
docker compose -f docker-compose.prod.yml exec mcp-runner sh -c 'rm -rf /cache/*'   # Compose
kubectl exec -n majordome deploy/majordome-mcp-runner -- sh -c 'rm -rf /cache/*'     # Helm
```

**Sharing one runner anyway.** `mcpRunner.shared=true` (Compose: `MCP_RUNNER_SHARED=true`) lets every organization use the one runner. Each keeps its own caches and Memory notes in normal use, but **nothing stops a server of one organization from reading another's credentials and files**: use it only when the organizations trust each other.

### Upgrading a runner from an earlier version

Earlier versions kept one cache for every organization, so no server sees it any more: packages are downloaded again and install scripts run again. It stays on disk, at the root of the Helm volume (the runner now mounts its `isolated/` sub-directory) and in the Compose volume `mcp_runner_cache` (the runner now uses `mcp_runner_data`). If you run the runner from your own manifests, mount an empty volume at `/cache`: it refuses one that holds the old shared cache.

The **Memory** connector kept its notes in that cache. They are not carried over, and with several organizations they are mixed and must not be. On an installation that only ever had one organization, you can restore them: find `memory.jsonl` under `npm/_npx/` on the old volume and copy it to `orgs/<organization id>/data/<server id>/memory.jsonl` on the new one.

## 4b. What the browser may do

What the agent writes can hold something a web page or an issue told it to write, so the cockpit limits what an answer can do in the reader's browser:

* **Images from other sites wait for a click.** Loading an image tells its host whatever its address holds, which could be part of a private file. A click has Majordome fetch it (public addresses only, 10 MB at most; not SVG, which can carry a script and is offered as a link), so the site never sees the reader either. **Settings > Organization > General > Trusted image hosts** (`image_hosts`) lists the sites whose images show at once, such as `images.example.com` or `*.example.com`; a listed site that redirects to one that is not needs a click again; list only sites where nobody else can read the requests. On a public session link, images from other sites are links.
* **HTML artifacts** are drawn in a sandboxed frame that runs no script and loads nothing from other sites, whatever `MAJORDOME_CONTENT_SECURITY_POLICY` is set to. Downloaded files, artifacts and uploads are saved instead of opened, images excepted.
* **Security headers.** Every page has a content security policy, cannot be framed by another site, and gives no address away to the sites it links to. If something of yours stops working, set `MAJORDOME_CONTENT_SECURITY_POLICY=report-only` on the web app, look at the browser's console, and tell us. Majordome does not send `Strict-Transport-Security`: set it on the proxy that holds your certificate.

## 4c. Public session links

A session owner can create a read-only public link (`/shared/<token>`). It is a bearer capability: anyone holding it can read the conversation's questions and answers (never tool calls, files, the terminal or reasoning) until it expires (1-30 days) or is revoked. The feature is **off by default**; enable it with `general.public_session_links`. Turning it off immediately disables every link already issued, and creating or revoking a link is recorded in the audit log. Responses carry `Cache-Control: no-store`, `X-Robots-Tag: noindex` and `Referrer-Policy: no-referrer`.

## 5. Audit, Redaction & Data Governance

"Who ran what, when, with what result" is answerable from a durable, tenant-scoped audit
trail, and sensitive values are kept out of prompts, logs and outbound messages.

### A. Audit trail (`audit_events`, migration `008`, RLS-scoped by `org_id`)
One row is written for every sensitive action, with the actor and (for approvals) the
approver attribution:

| Event | Recorded for |
| :--- | :--- |
| `tool_call` | every tool execution, with status, duration and the redaction count |
| `approval_request` / `approval_decision` | each human or policy gate, including who approved/denied |
| `model_call` | each provider call, with effective model and token totals |
| `credential_change` | linking/unlinking a GitHub credential (never the secret) |
| `settings_change` | org/user settings mutations (keys only, never values) |
| `git_publish` | each branch the agent published (`git_push`, `git_open_pr`): repository, branch, how it was signed and the head commit, from the publication's own summary |

Administrators read the trail with `GET /v1/admin/audit?cursor=`, keyset-paginated newest
first; the response also carries the retention windows in force.

### B. Per-org approval policy
An organisation may declare, in its `governance` settings, which risk levels are
`auto_approve`d or `deny`ed: `{"approval_policy": {"auto_approve": ["low"], "deny": ["critical"]}}`.
Anything not named **keeps the human gate** — the default never silently approves a risky
action. The decision is enforced server-side on the `approval_required` event; the model
is never asked to police itself.

Questions the agent asks (`ask_question`) wait for an answer, however long it takes. For
sessions nobody watches, such as ones a script drives through the API, set
`{"question_timeout_seconds": 300}`: once the time is up the question closes unanswered
(clients receive `decision_submitted` with no option chosen) and the agent continues with
its recommended option, or its best judgement, and states the assumption it made.

### C. Redaction pipeline
Applied to tool output and arguments **before** they enter the trace, the persisted history and the
terminal log, and to any value written through the memory service:

* the exact values of the session's **secret variables** (sandbox types) are always removed,
  from tool output, tool arguments, file diffs, the agent's text, reasoning and checklist, subagent reports, artifacts and the stored answer, even with
  redaction switched off. The model of a Claude Code or Codex agent reads the output of its own
  commands before the platform does, so it receives values they print; the session's record does not. Values under 6 characters are left alone. To let the agent read a
  value, store it as a plain variable instead;
* built-in secret patterns are active whenever redaction is enabled: known token formats
  (GitHub, GitLab, AWS, Google, Stripe, OpenAI, Anthropic, OpenRouter, Slack, npm, Hugging
  Face, JWT), whole private key blocks, literals given to a `password`, `secret`, `api_key`,
  `access_token` or `client_secret` (also as `db_password=` or `--password=`), and passwords and
  random-looking literals in dotenv, JSON and URL shapes (also lines naming a `JWT_KEY`, a
  `MASTER_KEY` or a `secret_key`). Names, calls, templates, paths and references
  (`/api/v1/reset-password`, `#/components/schemas/Password`) are left as they are so that source
  code stays readable; for the same reason a password that is only a word
  (`password: "correcthorse"`) is removed where it stands as a setting (`password=correcthorse`
  alone on its line or as an option), not inside code, YAML or JSON. Pattern matching is **best effort**: it misses
  secrets with no recognisable shape, so it is no reason to put a credential where the agent
  can read it;
* tool arguments are redacted in every event, approval request, trace and stored message; the
  command itself runs as the agent wrote it;
* what the agent writes itself (text, reasoning, checklist, working plan, file diffs) loses
  secret values and known token formats only, so its code is not rewritten;
* PII patterns and org-supplied regexes (`redaction_patterns`) are **off by default** and
  org-tunable, because a false positive silently destroys legitimate content. Write one expression
  per line, in [RE2 syntax](https://github.com/google/re2/wiki/Syntax): it takes a time
  proportional to the text whatever the expression, so none can stall the platform. Look-around and
  back-references are refused at the save; one saved by an earlier version still runs, and a text it
  takes too long over is withheld;
* the replacement marker and a count are always recorded (`redacted`/`redaction_count` on
  the audit row, `redacted` on the stored tool call), and `CredentialCipher.fingerprint`
  provides a correlation token that never reveals the removed value.

### D. Retention windows
Per-org windows for sessions, traces, memories, attachments and audit rows are configured
in the `governance` settings domain (`session_retention_days`, `trace_retention_days`,
`memory_retention_days`, `attachment_retention_days`, `audit_retention_days`). An unset
window means "keep indefinitely". Finished mission runs, with the events they received and their
deliveries, go after `mission_run_retention_days` (90 by default) or with the sessions, whichever
comes first; 0 keeps them as long as sessions. The retention sweep runs every hour on the
schema-owner connection (RLS is forced) and purges only rows older than the configured cutoff.

* **Sessions.** One that is working, waits for something, has an open mission run or a running
  sandbox is kept however old it is. A shared session (opened to the organization, a team,
  collaborators or by a public link, chat threads and the runs of team missions included) is kept
  too, until someone deletes it;
  `session_retention_includes_shared` deletes those as well, as versions before it did.
* **Whatever way a session is deleted** (by its owner, an administrator's clean-up, retention), its
  workspace, the workspaces its subagents left, their snapshots and its files go with it. What
  cannot be deleted then, because the cluster or the bucket does not answer, is tried again every
  few minutes at first, then daily, until it is gone. Files go within the hours that follow.
* **Usage.** Each model call is kept for `usage_detail_months` (13 by default), then summed up per
  day and turn: totals and their split by person, agent, key and model do not change. 0 keeps
  every call.
* **Code embeddings** that no semantic code search has used for `code_embedding_retention_days`
  (60 by default) are deleted, and computed again when they are needed. 0 keeps them.

 With an expired attachment, or an expired session, the uploaded files go too,
from the volume or the S3 bucket, unless another conversation holds the same file. While the
storage refuses to delete a file, its row stays and the next sweep tries again.

### E. Model data governance
The organization's `models` settings carry `provider_allowlist`, `zero_retention` and `region`,
with `allowed_models` and `forbidden_models`. One rule set covers every model call: a turn's model,
subagents, fail-over and fast models, titles, summaries, manual `/compact`, the Slack classifier,
embeddings and Claude Code or Codex turns. A call the rules exclude is refused before anything is
sent.

* **Provider allowlist**: only the listed providers receive data. A fast or fail-over model or a
  subagent role outside it is also refused when saved.
* **Zero retention**: OpenRouter calls ask for zero-data-retention routing; self-hosted providers
  (`ollama`, `ollama_chat`, `hosted_vllm`, `vllm`, `lm_studio`) are accepted; every other provider is
  refused. Provider preferences cannot weaken it.
* **Region**: sent to a provider whose request can name it, and required of it; self-hosted models are
  accepted and every other provider is refused.
* The allowed and forbidden model patterns name chat models; embeddings obey the other rules.

### F. Rate limits beyond Slack
Every turn a person asks for is bounded per user and per org with token buckets, whether it comes from the API, the cockpit's live connection, a session opened with a first message or a template
(`MAJORDOME_API_RATE_LIMIT_PER_USER`, `MAJORDOME_API_RATE_LIMIT_PER_ORG`), matching the Slack
path's per-`(team,user)`/`(team,channel)` limits. A rejection returns `429` with a
`Retry-After` header (on the live connection, a `rate_limited` refusal of the message, which the cockpit puts back in the box) and increments `majordome_quota_rejections_total{scope="api_user"|"api_org"}`.

**Member-registered endpoints.** Remote MCP servers, their OAuth endpoints and a member's or team
administrator's model `api_base` are resolved, checked and connected to in one step: the address a
connection uses is the one that passed, so a name whose answer changes cannot lead inside. A model
endpoint inside the network needs an organization key, or a team key saved by an organization
administrator (team keys saved before this rule must be saved again). Behind an `HTTP(S)_PROXY` the
proxy resolves and connects, and must enforce the same rule.

### G. Workspace network egress
Sandboxes have open Internet access by default, and on both drivers never reach private, shared or
link-local addresses, the cloud metadata service or each other; only the operator opens an internal range
(`MAJORDOME_SANDBOX_ALLOWED_INTERNAL_CIDRS`, `sandbox.networkPolicy.allowedInternalCidrs` on the chart). An
organisation restricts further with `egress_allowlist` and `block_internal_subnets` in its `governance`
settings. On Kubernetes a restricted pod is labelled `majordome.fly/egress=restricted`, excluded from the
chart's namespace-wide egress policy, and given its own NetworkPolicy (created before the pod starts)
allowing the cluster's DNS plus the allowlisted CIDRs, IPs and hosts, minus the blocked ranges. Host names
are resolved once at sandbox start and written into the pod's `/etc/hosts`; NetworkPolicy enforcement needs
a CNI that implements it. On Docker a firewall in each sandbox's network enforces the block, and restricted
sandboxes go through an allow-listing proxy. See [Sandboxes](/administer/sandboxes#network-egress).

Verification: unit tests cover redaction positive/negative cases, retention-cutoff
selection, the approval policy, egress translation and the rate limiter; an integration
test proves a tool call produces an actor-attributed audit row and that a secret in tool
output is redacted in the **stored** trace.

---

## 6. Secret Lifecycle & Rotation

Every secret is stored **write-only** and never echoed. Rotation is a recurring operational
duty; the table below states the blast radius so an operator knows whether a change is a
config edit or a data migration.

| Secret | Protects | Rotation effect |
| :--- | :--- | :--- |
| `ENCRYPTION_MASTER_KEY` | Every secret stored in the database: provider keys, members' Git tokens, signing keys and Slack connections, MCP server and member credentials, Slack bot tokens, sandbox variables, mission and webhook secrets (AES-256-GCM) | **Follow §A.** Changing it alone makes every stored secret unreadable. |
| Slack bot and app tokens | Each bot's connection to Slack | Safe to rotate: regenerate them in the Slack app, then enter them in **Settings → Slack**; the bot reconnects. They are database rows: there is no variable for them. |
| Provider keys (`OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `GEMINI_API_KEY`) | Platform-provided model access | Safe to rotate: issue a new key at the provider, update `values.yaml` (or the `existingSecret`), rolling-restart. Organization and member credentials are database rows, see §A below. |
| `MAJORDOME_ATTACHMENT_SIGNING_KEY` | Signed attachment retrieval URLs | Safe to rotate: it only invalidates outstanding preview tokens. When unset, an ephemeral per-process key is used and tokens never leave the pod. |
| Auth secrets (`NEXTAUTH_SECRET`, OIDC/Google/GitHub client secrets, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_WEBHOOK_SECRET`) | SSO sessions, webhook signature verification, Git automation | Rotate at the identity provider / GitHub App, then update the secret and rolling-restart. Session cookies signed with the old `NEXTAUTH_SECRET` are invalidated. |

### A. Rotating the master key

Values are always sealed with `ENCRYPTION_MASTER_KEY`. The keys listed in
`ENCRYPTION_PREVIOUS_KEYS` only open what they sealed, so nothing becomes unreadable while you rotate.

1. Take a database backup and prove that it restores.
2. With several backend replicas, first add the **new** key to `ENCRYPTION_PREVIOUS_KEYS` and restart, so
   that no replica meets a value it cannot open during step 3.
3. Set `ENCRYPTION_MASTER_KEY` to the new key and `ENCRYPTION_PREVIOUS_KEYS` to the old one
   (`backend.encryption.masterKey` and `previousKeys` in the Helm chart), then restart the backend.
   With `backend.encryption.existingSecret`, the chart reads both keys from that Secret: add the old
   key to it, set `backend.encryption.existingSecretPreviousKeysKey` to the name of that entry, and
   leave `previousKeys` empty (the chart refuses to render otherwise). For step 2, the entry holds
   the new key.
4. Seal the stored values again, from a backend container. The command reads the same environment as the
   API, so no key is typed:

   ```bash
   # Kubernetes; with Docker Compose: docker compose exec backend python scripts/...
   kubectl exec deploy/majordome-backend -- python scripts/rotate_master_key.py           # counts only
   kubectl exec deploy/majordome-backend -- python scripts/rotate_master_key.py --apply
   ```

5. Run it once more without `--apply`. When it reports `0` values to seal again and exits with `0`, remove
   the old key from `ENCRYPTION_PREVIOUS_KEYS`, restart, and delete it from your vault.

The command covers every column that holds a secret. It refuses `--apply` while `ENCRYPTION_MASTER_KEY`
is a key published in the source. It commits in small batches: if it is interrupted,
run it again. A value that no configured key opens is listed and left untouched, and the exit code is `1`:
find the key it needs, or have its owner enter the secret again, before you remove a key.

The API does not start in production with a key published in the source: the development key, or
the default of the trial Compose file (`deploy/docker-compose.yml`). If yours is one of them, rotate
it as above, with that key as the old one. Outside production it starts, and warns: anyone who reads
a copy of such a database can open its secrets.

If the old key **leaked**, rotating it is not enough: whoever has a copy of the database can still open the
secrets it held. Revoke and replace those secrets too.

#### Installs up to 0.18: members' tokens

Up to 0.18, members' Git tokens, signing keys and Slack connections were sealed with
`CREDENTIALS_ENCRYPTION_KEY`, and with a **key published in the source code** when it was not set. No
provided file set it. The API now seals them again with the master key when it starts, and logs how many.
It moves nothing when the master key is itself published: the trial Compose file has such a default, so
set `ENCRYPTION_MASTER_KEY` there to protect them. Secrets already sealed with the default stay readable
when you also set `ENCRYPTION_PREVIOUS_KEYS` to it.
Old backups keep the old form. If you had not set that variable and someone else may have read the database
or a backup, ask members to reconnect GitHub, GitLab, Bitbucket and Slack, to revoke the old tokens, and to
replace their signing keys.

During the upgrade, replicas of the older release cannot read the tokens already sealed again: a member may
look disconnected until the last one is replaced. To be able to go back to 0.18, start the first time with
`MAJORDOME_RESEAL_AT_START=false`; tokens saved in the meantime will need to be entered again.

### B. Rotation order that never bricks a deployment

1. Take a verified database backup (prove it restores — see the
   [Disaster Recovery runbook](/operate/disaster-recovery)).
2. For the master key, follow §A instead: the key changes first, then the stored values.
3. Update the secret in the vault / `existingSecret`; **do not** edit plaintext into
   `values.yaml` in production.
4. Rolling-restart; confirm `/v1/ready` is `200`.
5. Verify: a stored model credential resolves and an existing OAuth token still decrypts before deleting
   the old key from the vault.

### C. Supply chain: dependency audit & SBOM

* **Dependency audit.** `scripts/ci/audit_dependencies.sh` checks every locked Python and Node
  dependency, the documentation toolchain included, against the published advisories and fails on
  any. The *Dependency audit* workflow runs it every day, on `master` and on every pull request that
  changes a dependency.
* **Updates.** Dependabot proposes updates every week, in one pull request; major versions are left to you. A Node package is installed three days after its
  release at the earliest (`minimumReleaseAge`), and proposed updates are at least seven days old, so that
  a hijacked release has time to be withdrawn.
* **SBOM.** `scripts/generate_sbom.py` emits a deterministic CycloneDX 1.5 document from
  `uv.lock`, `pnpm-lock.yaml` and the Dockerfile base images; `release.yml` runs it on every tag
  and attaches the artifact (and best-effort Syft image SBOMs) to the GitHub Release, so every
  release is accompanied by a machine-readable bill of materials.
* **Base images.** Both runtime images track maintained LTS lines (`python:3.12-slim-bookworm`,
  `node:22-alpine`). The one unpinned supply-chain input, the `uv` builder image, is pinned to
  the toolchain version the lockfiles were produced with rather than `uv:latest`.


