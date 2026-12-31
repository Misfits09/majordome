# mcp-runner

Runs **command (stdio) MCP servers** in a dedicated pod, away from both the control plane and the agent's sandbox, and carries their JSON-RPC to the control plane over an authenticated WebSocket.

* `mcp_runner.server` - the runner service (FastAPI): `GET /health` and `WS /v1/stdio`, one socket per server process.
* `mcp_runner.tenancy` - which organization a runner serves, and where its files live.
* `mcp_runner.process` - starts a command with a clean environment in its own process group, with bounded output.
* `mcp_runner.client` - the transport the API uses (`runner_stdio_transport`); install with the `client` extra.
* `mcp_runner.protocol` - the wire frames and the validation both sides apply.

The runner never receives the control plane's secrets: the server's environment is exactly the variables the administrator configured, plus `PATH`, `HOME` and the organization's package caches (`/cache/orgs/<organization id>`, on a volume, so `npx`/`uvx` downloads survive restarts). Capacity is bounded, and a process is killed when its socket closes or after `MCP_RUNNER_MAX_LIFETIME_SECONDS`.

## One organization per runner

The servers of a runner share a user and a volume, so one can read the environment and files of the others. A runner therefore serves **one organization** and refuses the rest: the one named by `MCP_RUNNER_ORG_ID`, else the first that uses it. Its volume must hold no other organization's files, nor the caches earlier versions kept at its root: the runner refuses to start servers until it is given an empty volume.

With several organizations, run one runner for each, with its own `MCP_RUNNER_ORG_ID`, token, volume and network, and name the further ones in the API's `MCP_RUNNERS`. `MCP_RUNNER_SHARED=true` serves every organization from one runner with **no isolation** between them. The Helm chart and Compose steps are in [`doc/administer/security.md`](../../doc/administer/security.md).

## Install and test

```bash
uv sync --dev
uv run pytest tests/unit/test_mcp_runner.py tests/unit/test_mcp_runner_tenancy.py tests/integration/test_mcp_runner_integration.py
```

## Run

```bash
MCP_RUNNER_TOKEN=$(openssl rand -hex 24) uv run python -m mcp_runner   # listens on :8100
```

## Environment variables

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `MCP_RUNNER_TOKEN` | required (>= 16 chars) | Shared secret the control plane presents as a bearer token. |
| `MCP_RUNNER_ORG_ID` | empty | The only organization served. Empty: the first one that uses the runner. Set it as soon as there are several. |
| `MCP_RUNNER_SHARED` | `false` | `true` serves every organization, with no isolation between them. |
| `MCP_RUNNER_CACHE_DIR` | `/cache` | The organization's package caches (npm, uv), installed programs and lasting data. Mount a volume here. |
| `MCP_RUNNER_WORK_DIR` | `/tmp/mcp-work` | Per-organization scratch directories (also each server's `HOME`). |
| `MCP_RUNNER_LISTEN_PORT` | `8100` | Port the runner listens on. The images and the chart expect the default. |
| `MCP_RUNNER_MAX_PROCESSES` | `32` | Servers running at once. |
| `MCP_RUNNER_MAX_PROCESSES_PER_ORG` | `8` | Servers one organization may run at once. |
| `MCP_RUNNER_MAX_LIFETIME_SECONDS` | `1800` | A server is stopped after this long. |

The API reaches the runner with `MCP_RUNNER_URL` and the same `MCP_RUNNER_TOKEN`, and further organizations' runners with `MCP_RUNNERS`: `{"<organization id>": {"url": "...", "token": "..."}}`.
