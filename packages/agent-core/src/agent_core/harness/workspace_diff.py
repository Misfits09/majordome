"""The diff of one file a harness CLI changed, for the cockpit's diff cards."""

from __future__ import annotations

import posixpath
import shlex
from collections.abc import Awaitable, Callable

from specifications.interfaces.agent import FileDiff
from specifications.interfaces.sandbox import ExecResult

# Runs a shell command where the CLI runs: (command, workdir, timeout seconds) -> result.
RunCommand = Callable[[str, str, int], Awaitable[ExecResult]]


async def file_diff(run: RunCommand, path: str, workdir: str = "/workspace") -> FileDiff | None:
    """``path``'s diff against its repository's ``HEAD`` (a new file against nothing); ``None``
    outside a repository or when nothing changed."""
    absolute = path if path.startswith("/") else posixpath.normpath(posixpath.join(workdir, path))
    folder = shlex.quote(posixpath.dirname(absolute))
    name = shlex.quote(absolute)
    script = (
        f"root=$(git -C {folder} rev-parse --show-toplevel 2>/dev/null) || exit 0; "
        f'echo "$root"; cd "$root" || exit 0; '
        f"if git ls-files --error-unmatch -- {name} >/dev/null 2>&1; "
        f"then git diff --no-color HEAD -- {name}; "
        f"else git diff --no-color --no-index /dev/null {name}; fi; true"
    )
    result = await run(script, workdir, 30)
    root, _, body = (result.stdout or "").partition("\n")
    root = root.strip()
    if not root or not body.strip():
        return None
    lines = body.splitlines()
    return FileDiff(
        # Relative to /workspace, as every other diff the cockpit shows.
        path=absolute.removeprefix("/workspace/"),
        diff_content=body,
        additions=sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++")),
        deletions=sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---")),
        is_new_file="new file mode" in body or "--- /dev/null" in body,
    )
