"""rocket-runner: a member's own machine as a Rocket Chat harness host.

The runner keeps one outbound WebSocket to a Rocket Chat deployment and runs the harness jobs of
its member's turns (the Claude Code or Codex CLI under the ``rocket-harness`` supervisor) in a
local container by default. The member's Claude token stays on this machine: the runner hands it
to the CLI on a file descriptor, and the platform never sees it.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("rocket-runner")
except PackageNotFoundError:  # run from a source tree
    __version__ = "0.0.0"
