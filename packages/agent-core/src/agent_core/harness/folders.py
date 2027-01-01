"""Removing a folder of the harness home, on whichever host runs the CLI."""

from __future__ import annotations

from pathlib import PurePosixPath

from specifications.interfaces.harness import HarnessUnavailableError
from specifications.interfaces.sandbox import ExecResult

_WORKSPACE = PurePosixPath("/workspace")


def remove_folder_command(path: str) -> str:
    """Remove ``path``, following no link below the workspace: one on the way is removed itself.

    What ran in the session may have put one there, and on a runner the command runs as the
    member. The double quotes hold the runner's own folder, which replaces ``/workspace``.
    """
    folder = PurePosixPath(path)
    below = [
        p for p in (folder, *folder.parents) if p != _WORKSPACE and p.is_relative_to(_WORKSPACE)
    ]
    parts = " ".join(f'"{p}"' for p in reversed(below))
    return f'for p in {parts}; do [ ! -L "$p" ] || rm -f -- "$p"; done; rm -rf -- "{folder}"'


def check_removed(path: str, result: ExecResult) -> None:
    """A CLI never starts beside files that could not be removed."""
    if result.exit_code != 0:
        raise HarnessUnavailableError(
            "harness_unavailable", f"Could not clear {path}: {result.stderr.strip()[-300:]}"
        )
