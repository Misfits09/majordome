# rocket-runner

Runs a Rocket Chat member's harness turns (agents whose runtime is Claude Code or Codex) on the
member's own machine or VM, with the member's own sign-in. The runner keeps one outbound WebSocket
to the deployment; the platform never receives the member's Claude token.

It also ships `rocket-harness`, the supervisor every harness CLI runs under, in sandboxes (from the
harness tools image) and on runners: it starts the CLI, hands it its credential on a file
descriptor, serves the CLI's MCP connections over a Unix socket and multiplexes everything on one
stdio channel (`specifications/interfaces/harness.py`, `SupervisorFrame`).

## Install

The deployment serves the package matching its version; its runners page (Settings > Subscriptions &
runners) shows the exact command:

```bash
uv tool install https://<your-rocket>/v1/runners/package/rocket_runner-<version>-py3-none-any.whl
```

The wheel is also attached to each GitHub release.

## Use

```bash
rocket-runner login claude        # paste the token from `claude setup-token`; stored on this machine only
rocket-runner connect --url https://<your-rocket> --token rcrun_...
```

* **Container mode (default)** needs Docker or Podman. Each session gets a container from the
  sandbox image the platform names, with the session's folder (`~/.rocket-runner/sessions/<id>`)
  at `/workspace` and the harness tools image mounted read-only at `/opt/rocket-harness`.
* **Native mode** (`--native`) runs jobs directly on the machine, as you. The organization must
  allow it (`harness.runner_native_allowed`): an agent's commands then have your permissions.
  Claude Code and Codex must be on your `PATH`; Codex uses your own `codex login`.

## Environment

| Variable | Meaning |
| --- | --- |
| `ROCKET_RUNNER_TOKEN` | The runner token, instead of `--token` |
| `ROCKET_RUNNER_HOME` | Where sessions and credentials live (default `~/.rocket-runner`) |

## Tests

`tests/unit/harness/test_runner.py` (the runner's job relay and path mapping) and
`tests/harness/test_harness_turns.py` (whole turns through the supervisor).
