---
title: Sandboxes
description: The images members can choose, what each can do, and the limits that apply.
---

A **sandbox** is the container a session runs in. You decide which ones your organization offers under **Settings → Sandboxes**.

## The catalogue

![The sandbox catalogue](../assets/screenshots/sandboxes.png)

Each entry has a **name**, an **image**, a **description**, optional **capabilities** and exactly one is the **default**.

* The first time your organization is used, the catalogue is created with one entry: the deployment's default image (`MAJORDOME_DEFAULT_SANDBOX_IMAGE`; the development image with git, GitHub CLI, Python with `uv`, Node and build tools), plus any images an older install had allowed.
* Members choose a sandbox when they start a session (a picker appears once there are two or more); a session keeps the one it started with. Starting a session with an image that is not in the catalogue is refused.
* An agent can name the sandbox its sessions start in (**Settings → Agents**, the agent's *Sandbox* section), for example a high-CPU type for a backend agent. It is used when the person starting the session leaves the picker on its first option, which then reads, for example, **Agent's: High CPU**; a sandbox picked there wins. An agent whose type was removed uses the default.
* You cannot remove the default or the last entry; make another entry the default first.
* Changes are recorded in the audit log.

Build your own image from the development image to add toolchains and warm caches (`FROM` the default, add what your repositories need), push it to a registry the cluster can pull from, and add it here. Installed dependencies persist in a session's workspace across restarts, so a custom image mostly saves the first install.

## Runtime of a sandbox type

Each entry can also set, under **Runtime**:

* **Placement profile**: a node pool and its sizing (node selector, tolerations, runtime class, priority class, storage class, CPU and memory requests and limits) that your platform operator defined in the deployment (Helm `sandbox.profiles`). Administrators choose one; only operators define them, because in a cluster several organizations share, a toleration could put sandboxes on nodes reserved for something else. A profile's CPU and memory replace the sizing below.
* **CPU cores, memory and workspace disk**: this type's sizing instead of the organization's (an agent's own sizing still wins).
* **Release the workspace after (days)**: this type's own delay (see *Sleeping and cleanup*); empty uses the organization's.

## Environment variables of a sandbox type

An entry can set **environment variables** that every command of its sessions receives (shell commands, tests, builds, background processes), for example `GOPRIVATE=github.com/acme/*` so Go fetches private modules directly instead of through the public proxy. Tick **Secret** for a credential: its value is stored encrypted and never shown again (leave the field empty when editing to keep it). The exact value is removed from everything the platform's own agent reads and the session records (command output, tool arguments, subagent reports, artifacts and answers), so `env` shows the variable's name with `[REDACTED:secret_variable]`. A [Claude Code or Codex agent](/administer/external-harnesses) runs its own commands and reads their output directly: its model does receive a value a command prints, and only what the session shows and records is redacted. It is still in the environment of every command: the agent can use it, transform it (encode it, print it letter by letter) or send it somewhere, so give a session only the secrets its work needs, scoped as narrowly as the service allows. Values shorter than 6 characters are not removed, and a value that is also an ordinary word is hidden wherever it appears. Members do not see a type's variables.

* Names are letters, digits and `_`; at most 50 variables of up to 8,192 characters each.
* Variables the platform owns cannot be set: `PATH`, `HOME`, `SHELL`, `USER`, `PWD`, `HOSTNAME` and anything starting with `GIT_`, `MAJORDOME_` or `LD_`. The platform's own credentials (such as the GitHub token) always win over a type's variables.
* A change applies from the session's next turn.

The agent can set its own variables for a session with `env_set` (they last for the rest of the session, over the type's), remove them with `env_unset` and list them with `env_list`.

The settings menu marks these pages **ADMIN**: what you change applies to every member.

**Agents outside Majordome.** With **`mcp_enabled`** on, members open sandboxes from their own agents through the [sandbox MCP](/use/sandbox-mcp), with a personal API token; **`mcp_max_open_sandboxes`** (10 by default) caps how many each keeps open. Those agents run commands with a type's variables like the platform's agent does, so they can read a secret's value: offer a type with secrets only to the teams allowed to hold them. No model of the platform's is called for them.

## Capabilities

| Capability | What it enables | What the image must contain |
| :--- | :--- | :--- |
| **Browser tools** | The agent can open a page it built and read its text, console errors and failed requests, optionally with a screenshot (`browser_inspect`), and use a browser step by step that keeps its cookies and page between calls: navigate, click, type, take screenshots and record a video of what it did (`browser_session`). The browser runs in the sandbox, so it follows the sandbox's network egress. | Chromium and Playwright. The `majordome-sandbox-browser` image (built from `deploy/docker/Dockerfile.sandbox-browser`) has both. |

Capabilities are an explicit promise: ticking *Browser tools* on an image that lacks Chromium makes the tool fail, and an entry without it never offers the tool. **Looking at images** is not a sandbox capability: the agent can open any image in the workspace (`view_image`), and whether it can see it depends on the model.

## Resources and behaviour

Under **Sandbox runtime** on the same page:

| Setting | Effect |
| :--- | :--- |
| CPU and memory limit | Per sandbox. |
| Maximum running sandboxes | Per organization; at the cap, an idle sandbox is put to sleep to make room. `0` means no limit. |
| Require non-root | Refuse images that run as root. |
| Allow terminal | Let members open an interactive shell in their sandbox. It closes within seconds when the person loses access to the session, and closing it ends what runs in it (the operator sets how long a reloaded page has to get its shell back, `MAJORDOME_TERMINAL_RECONNECT_SECONDS`). |
| Run repository setup | Run `.majordome/setup.sh` / dev container hooks after the agent clones a repository. |
| Maximum background processes | Servers and watchers one session may run at once (default 5). |
| Process keep-awake (minutes) | How long a sandbox with a running process is kept out of idle sleep. |

### Parallel write subagents

When an agent delegates work concurrently using parallel subagents (`delegate_subagents_parallel`), each write-capable subagent operates in its own isolated git worktree (`.majordome/worktrees/<id>`). To prevent memory exhaustion and compiler out-of-memory errors during concurrent builds, parallel write subagents require a sandbox profile with **at least 2 CPU cores and 4 GiB RAM**. If a sandbox has smaller resource limits, delegations are automatically serialized one-by-one.

## Network egress

Sandboxes have open Internet access by default, so package registries and web pages work. Whatever an organization chooses, they never reach private, shared or link-local addresses, the cloud metadata service, the Docker host or another sandbox, on Docker and on Kubernetes alike. What stays reachable is what the platform gives a sandbox (the git gateway, previews) and the services the session starts itself on `localhost`.

Only the operator opens an internal range, for a package mirror or a self-hosted forge: `MAJORDOME_SANDBOX_ALLOWED_INTERNAL_CIDRS` ([configuration](/install/configuration)), or `sandbox.networkPolicy.allowedInternalCidrs` in the Helm chart.

### Trusted preset

An organization, or one mission, can give up open access for the **trusted preset**: an organization under **Settings → Security & data → Sandbox network access** (`governance.network_access = trusted`), a mission under **Agent → Sandbox network** (Advanced) or with `"network_access": "trusted"` in the [API](/api/rest). A mission can only narrow what its organization chose: under an organization with open access and its own egress allowlist, a mission on the preset reaches only the preset's hosts that a name or `*.suffix` of that list matches (the list's networks are left out), which can be none beyond the platform's own services.

With the preset a sandbox reaches:

* package registries: PyPI, npm and Yarn, Go, crates.io and rustup, RubyGems, Maven Central and Gradle, Node.js, and the Debian, Ubuntu and Alpine package mirrors;
* the forges the deployment works with (for github.com, its API, archive, release and raw file hosts too);
* for an agent that runs a coding CLI, that vendor's endpoints;
* what the organization's egress allowlist adds (a private registry, a documentation site).

The platform's own services (git gateway, previews) stay reachable, and model calls are made by the platform, not by the sandbox. Server-side web search and page fetching are not part of the sandbox and are not limited by this choice.

The governance settings restrict an organization further: `egress_allowlist` (host names, IP addresses or CIDR blocks and, on Docker, `*.suffix` names) is, with open access, the only thing a sandbox may reach once it lists anything, and `block_internal_subnets` keeps the operator's opened ranges closed to the organization's sandboxes. Rules apply to the address actually connected to. An allowlist never opens an internal range by itself.

* **Docker**: each sandbox shares the network of a small companion container whose firewall holds the rules, for every protocol. A sandbox with an allowlist has no route out but an allow-listing HTTP/HTTPS proxy, so a program that does not honour the proxy variables cannot connect.
* **Kubernetes**: NetworkPolicies, which need a CNI that enforces them. They know addresses, not names: a listed host name is resolved when the sandbox starts and keeps those addresses until it restarts, and a `*.suffix` pattern is refused when you save it (one saved by an earlier version stays listed and opens nothing). List each host name, or its CIDR blocks.

A change applies when a sandbox next starts, or at the session's next use of a running one. One in which nothing runs is replaced, its workspace kept. One in which a command, a background process or a terminal in use runs is not interrupted:

* **Kubernetes**: the running pod takes the new rules at once. A listed host name whose address changed since the pod started is reached again once the pod is replaced.
* **Docker**: stricter rules for a sandbox without an allowlist apply at once, open connections included. A sandbox that comes under a (narrower) allowlist loses its network, except the platform's own services, until it is replaced; hosts added to an allowlist open then too. That happens at the first command after its processes have ended, and the agent is told so.

## Sleeping and cleanup

A sandbox starts with the first tool call that needs it. When the session then asks for something else (another sandbox type, image or limits, or a coding CLI agent), the next turn that finds nothing running in it replaces the sandbox and keeps the workspace. Until then the sandbox stays as it was made, and the agent is told to stop the background processes it no longer needs. A coding CLI agent cannot work in a sandbox started without its tools: while something runs there, its turn stops with a message that asks you to end it first (in the terminal, or by asking the built-in agent). Going back to the built-in agent keeps the sandbox, unless an egress allowlist has to close the CLI vendor's hosts again. On Kubernetes that call waits up to 2 minutes for the pod, long enough for the cluster to add a node to a full pool. A pod still waiting after that is kept, and the next call waits on it; a pod whose image cannot be pulled fails at once with the reason.

A sandbox with no activity for the idle period is stopped and its workspace volume is kept (the operator sets the period with `SANDBOX_INACTIVITY_PAUSE_SECONDS`: 30 minutes by default), so the next turn finds the repositories it cloned. Sandboxes executing an active turn or running background processes are held awake and never hibernated mid-flight. In multi-replica deployments, the inactivity reaper runs under cluster leader election and cross-checks active running turns and recent turn activity from the database, preventing non-executing replicas from prematurely hibernating active sandboxes. Running background processes end when a sandbox sleeps.

A kept volume still costs storage. After **`workspace_release_days`** (Settings → Sandboxes, 7 days by default, 0 = keep it as long as the session exists) without activity in the session, the volume is deleted too; a sandbox type can set its own delay. The session stays: its next turn starts with a blank sandbox, and the agent is told the workspace was released, so it clones again (work that was not pushed is gone). Workspaces are also removed with their session: the operator's clean-up (`SANDBOX_INACTIVITY_CLEANUP_SECONDS`, off by default) only purges the workspace of a session that no longer exists, and purges nothing when that cannot be checked.

## Files kept with a session

A tool result too long for the conversation (over `general.output_offload_threshold`, 6,000 characters by default) reaches the agent as its beginning and its end, and is saved whole (also what a tool had already cut from it) as a file of its own under `/workspace/.majordome/outputs/`, which the agent reads a range at a time with `file_read`. A large JSON result keeps every field; only forge and ticket results drop link and schema fields, and then say which. The file is kept with the session in the database, not only in the sandbox: it is there for a tool that needs no sandbox (an MCP server's large answer), after a restart and on every replica, and it is copied into the workspace when a sandbox starts later, so `grep_search` or a command finds it too. An agent that [runs without a sandbox](/use/extend#agent-switches) keeps its notes and plans the same way.

* **`general.session_files_max_mb`** (64 MB by default) bounds what one session keeps: past it, its least recently written files are removed. One file keeps at most a sixteenth of that, up to 4 MB; a longer one keeps its beginning and its end, and says what was cut.
* **`governance.session_file_retention_days`** (empty by default) removes files not written for that many days; otherwise they go with their session.

## Snapshots of a whole workspace

A session's whole workspace (every repository it cloned, uncommitted work included) can be saved and restored: under **Workspace snapshots** in the session's *Turn history* panel, or with `POST /v1/sessions/{id}/snapshots`, then `…/snapshots/{snapshot}/restore`. A restore replaces the workspace and restarts the sandbox on it at the next command; it waits for no turn to be running. A snapshot that is missing or damaged is refused and the workspace stays as it was (a restore therefore needs room for both for a moment). One restore of a session runs at a time: a second one is refused and changes nothing. On Kubernetes a snapshot is a CSI `VolumeSnapshot` (the operator sets the class); with Docker, an archive of the session's volume. **Snapshot before pausing** (`sandboxes.snapshot_before_hibernate`) takes one each time the idle reaper pauses a sandbox; a session keeps the newest `sandboxes.workspace_snapshots_kept`.

## Dev container images

When the agent clones a repository whose `.devcontainer/devcontainer.json` names an `image` that the catalogue offers, the session runs on that image from its next command (`sandboxes.use_devcontainer_image`, on by default); the workspace is kept. An image the catalogue does not offer is never used, and the agent is told so. A dev container that builds its own image (`build`, Compose, features) is not built: add the image it produces to the catalogue.

## Shipped sandbox types

Every organization's catalogue starts with **Devbox** (the default), **Polyglot** (the devbox plus Go, Rust and Java 21, for polyglot repositories and heavier builds) and **Browser** (the devbox plus a headless Chromium, with the `browser` capability). Their images are pinned to the platform's release; operators point them at a mirror with `MAJORDOME_DEFAULT_SANDBOX_IMAGE`, `MAJORDOME_POLYGLOT_SANDBOX_IMAGE` and `MAJORDOME_BROWSER_SANDBOX_IMAGE`. A workspace's disk is its type's, else **Workspace disk** (`sandboxes.disk_size`, 30Gi). A subagent role with its own sandbox gets one of the session's type, with the same egress rules.
