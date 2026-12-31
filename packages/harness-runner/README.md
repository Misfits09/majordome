# majordome-runner

Runs a Majordome member's harness turns (agents whose runtime is Claude Code or Codex) on the
member's own machine or VM, with the member's own sign-in. The runner keeps one outbound WebSocket
to the deployment; the platform never receives the member's Claude token.

It also ships `majordome-harness`, the supervisor every harness CLI runs under, in sandboxes (from the
harness tools image) and on runners: it starts the CLI, hands it its credential on a file
descriptor, serves the CLI's MCP connections over a Unix socket and multiplexes everything on one
stdio channel (`specifications/interfaces/harness.py`, `SupervisorFrame`).

## Install

The deployment serves the package matching its version; its runners page (Settings > Subscriptions &
runners) shows the exact command:

```bash
uv tool install https://<your-majordome>/v1/runners/package/majordome_runner-<version>-py3-none-any.whl
```

The wheel is also attached to each GitHub release.

## Use

```bash
majordome-runner login claude        # paste the token from `claude setup-token`; stored on this machine only
majordome-runner connect --url https://<your-majordome> --token rcrun_...
```

* **Container mode (default)** needs Docker or Podman. Each session gets a container from the
  sandbox image the platform names, with the session's folder (`~/.majordome-runner/sessions/<id>`)
  at `/workspace` and the harness tools image mounted read-only at `/opt/majordome-harness`.
* **Native mode** (`--native`) runs jobs directly on the machine, as you. The organization must
  allow it (`harness.runner_native_allowed`): an agent's commands then have your permissions.
  Claude Code and Codex must be on your `PATH`; Codex uses your own `codex login`.

## Environment

| Variable | Meaning |
| --- | --- |
| `MAJORDOME_RUNNER_TOKEN` | The runner token, instead of `--token` |
| `MAJORDOME_RUNNER_HOME` | Where sessions and credentials live (default `~/.majordome-runner`) |
| `MAJORDOME_RUNNER_MEMORY` | Memory of a session's container (default `8g`; `0`: no limit) |
| `MAJORDOME_RUNNER_CPUS` | CPUs of a session's container (default: no limit) |
| `MAJORDOME_RUNNER_PIDS` | Processes in a session's container (default `1024`; `0`: no limit) |
| `MAJORDOME_RUNNER_IDLE_MINUTES` | Stop a container after this long without use (default `30`; `0`: never) |
| `MAJORDOME_RUNNER_NEW_PRIVILEGES` | `1` lets commands gain privileges (`sudo`) in the container |

## Tests

* `tests/integration/test_runner_command.py`: the installed command (sign-in, connection, refusals).
* `tests/integration/test_runner_connection.py`: jobs that outlive a dropped connection.
* `tests/integration/test_docker_runner_host.py`: the session containers, on a real Docker.
* `tests/unit/test_runner_file_writes.py`: hostile paths and links.
* `tests/harness/test_harness_turns.py`: whole turns through the supervisor.
