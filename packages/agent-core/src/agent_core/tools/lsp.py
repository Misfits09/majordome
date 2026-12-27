"""Post-edit diagnostics: the project's own checker, on the file just edited.

Runs the checker the project installed (else the one on the ``PATH``), from the repository's
root and with its configuration, and reports only what the edit is answerable for: problems on
the changed lines, plus syntax errors and names left undefined anywhere in the file. A missing
checker or a clean result says nothing. This is not a language server.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
import re
import shlex
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agent_core.context import current_execution_ctx

if TYPE_CHECKING:
    from specifications.interfaces.agent import FileDiff
    from specifications.interfaces.sandbox import SandboxDriverProtocol

logger = logging.getLogger(__name__)

# What a checker prints when the project's dependencies or generated code are missing: a setup
# step not run yet, not an error in the edited file. Reported as such, once per turn, instead of
# "Syntax/Type Issue" after every edit (four times in one session, for a missing `make base`).
_SETUP_FAILURES = (
    "does not contain package",
    "no required module provides package",
    "cannot find module providing package",
    "missing go.sum entry",
    "go: updates to go.mod needed",
    "ModuleNotFoundError",
)
DIAGNOSTICS_LABEL = "[Diagnostics on your edit]"
SETUP_LABEL = "[Diagnostics unavailable: the project is not set up]"
MAX_REPORTED = 10
MAX_REPORTED_CHARS = 240
# ``path:line:col: message`` (ruff, go) or ``path(line,col): message`` (tsc).
# The path may hold ``(``: Next.js route groups are folders named ``(auth)``.
_PROBLEM = re.compile(r"^(?P<path>\S.*?)(?::(?P<line>\d+):\d+:|\((?P<at>\d+),\d+\):) ")
# What a file checked without its project's settings can still be trusted on.
_SYNTAX_ERROR = re.compile(r"\bTS(?:1\d{3}|17008)\b")
# Broken wherever it is: an edit that removes an import or a bracket shows up elsewhere.
_ALWAYS_REPORTED = re.compile(
    r"\b(?:F821|F822|E999|SyntaxError|invalid-syntax|TS2304|TS2552|TS1\d{3})\b"
)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


def setup_failure(output: str) -> str | None:
    """The line that shows ``output`` comes from a missing setup step, or ``None``."""
    for line in output.splitlines():
        if any(marker in line for marker in _SETUP_FAILURES):
            return line.strip()[:240]
    return None


def _report(output: str) -> str | None:
    """What the agent is told about a failed check: the errors, or (once per turn) the setup."""
    missing = setup_failure(output)
    if missing is None:
        lines = [line[:MAX_REPORTED_CHARS] for line in output.splitlines()[:MAX_REPORTED]]
        return f"\n\n{DIAGNOSTICS_LABEL}\n" + "\n".join(lines)
    ctx = current_execution_ctx.get()
    if ctx is not None:
        if ctx.setup_noted:
            return None
        ctx.setup_noted = True
    return (
        f"\n\n{SETUP_LABEL}\n{missing}\n"
        "This is the environment, not your edit: run the repository's setup (its skill, AGENTS.md "
        "or Makefile: dependencies, code generation) before relying on diagnostics or tests."
    )


def changed_lines(diff_content: str) -> set[int]:
    """The line numbers of the new file that a unified diff touched."""
    changed: set[int] = set()
    line = 0
    for text in diff_content.splitlines():
        if hunk := _HUNK.match(text):
            line = int(hunk[1])
        elif line and text.startswith("-"):
            changed.add(line)
        elif line:
            if text.startswith("+"):
                changed.add(line)
            line += 1
    return changed


def _problems_of_the_edit(output: str, file_path: str, root: str, changed: set[int]) -> list[str]:
    found = []
    for line in output.splitlines():
        problem = _PROBLEM.match(line)
        if problem is None:
            continue
        if posixpath.normpath(posixpath.join(root, problem["path"])) != file_path:
            continue
        number = int(problem["line"] or problem["at"])
        if number in changed or _ALWAYS_REPORTED.search(line):
            found.append(line)
    return found


@dataclass(frozen=True)
class _Checker:
    binary: str
    path: str  # where it was found
    root: str  # the repository it is run from
    tsconfig: str
    solution: bool = False  # the tsconfig only references others: it checks no file itself


# Cache lookups per session with a TTL to avoid stale results while avoiding
# re-running them on every single edit.
_BINARY_CACHE: dict[tuple[str, str, str], tuple[_Checker | None, float]] = {}
CACHE_TTL_SECONDS = 60.0


async def _resolve_binary(
    driver: SandboxDriverProtocol,
    session_id: str,
    binary: str,
    directory: str,
) -> _Checker | None:
    """The checker the project installed (searched up to its root), else one on the ``PATH``."""
    now = time.time()
    key = (session_id, binary, directory)
    if key in _BINARY_CACHE:
        cached, cached_at = _BINARY_CACHE[key]
        if (now - cached_at) < CACHE_TTL_SECONDS:
            return cached

    script = (
        f"d={shlex.quote(directory)}; found=; config=; while :; do "
        f'for c in "$d/.venv/bin/{binary}" "$d/node_modules/.bin/{binary}"; do '
        '[ -z "$found" ] && [ -x "$c" ] && found=$c; done; '
        '[ -z "$config" ] && [ -f "$d/tsconfig.json" ] && config="$d/tsconfig.json"; '
        'if [ -e "$d/.git" ] || [ "$d" = /workspace ] || [ "$d" = / ]; then break; fi; '
        'd=$(dirname "$d"); done; '
        f'[ -n "$found" ] || found=$(command -v {binary}) || exit 1; '
        'solution=; grep -qsE \'"files"[[:space:]]*:[[:space:]]*\\[[[:space:]]*\\]\' "$config" '
        "&& config= && solution=1; "
        'printf "%s\\n%s\\n%s\\n%s\\n" "$found" "$d" "$config" "$solution"'
    )
    checker = None
    try:
        res = await driver.exec_command(session_id=session_id, command=script, timeout_seconds=3)
        lines = res.stdout.split("\n")
        if res.exit_code == 0 and len(lines) >= 4:
            checker = _Checker(binary, lines[0], lines[1] or directory, lines[2], bool(lines[3]))
    except Exception:
        logger.debug("Could not look for %s", binary)

    _BINARY_CACHE[key] = (checker, now)
    return checker


_BINARIES = {".py": "ruff", ".go": "go", ".rs": "cargo", ".ts": "tsc", ".tsx": "tsc"}


def _diagnostic_command(checker: _Checker, file_path: str) -> tuple[str, str, int]:
    """``(command, folder, seconds)`` for the checker that was found."""
    run, directory = shlex.quote(checker.path), posixpath.dirname(file_path)
    if checker.binary == "go":
        # Package-aware vet of the file's directory, from inside its module.
        return f"{run} vet {shlex.quote(directory)}", directory, 8
    if checker.binary == "cargo":
        return f"{run} check --quiet", directory, 8
    if checker.binary == "ruff":
        # The project's own rules: no ``--select``.
        options = "check --no-fix --force-exclude --output-format=concise"
        return f"{run} {options} {shlex.quote(file_path)}", checker.root, 8
    if not checker.tsconfig:
        # Modern defaults, so that valid syntax is not refused for want of the settings.
        modern = " --jsx preserve --target esnext --module esnext" if checker.solution else ""
        command = f"{run} --noEmit --pretty false{modern} {shlex.quote(file_path)}"
        return command, checker.root, 30
    # The project's settings (JSX, path aliases); the build cache stays out of the project.
    cache = hashlib.sha256(checker.tsconfig.encode()).hexdigest()[:16]
    options = f"--incremental --tsBuildInfoFile /tmp/majordome/tsc/{cache}.tsbuildinfo"
    command = f"{run} --noEmit --pretty false {options} -p {shlex.quote(checker.tsconfig)}"
    return command, posixpath.dirname(checker.tsconfig), 30


async def run_diagnostics_on_file(
    driver: SandboxDriverProtocol | None,
    session_id: str | None,
    file_path: str,
    diff: FileDiff | None,
) -> str | None:
    """Check the file an edit changed, if the project's checker is in the sandbox.

    Returns the message to add to the edit's result, or None when there is nothing to say.
    """
    if driver is None or not session_id or not file_path or diff is None:
        return None

    binary = _BINARIES.get(posixpath.splitext(file_path)[1].lower())
    if not binary:
        return None
    directory = posixpath.dirname(file_path) or "/workspace"
    checker = await _resolve_binary(driver, session_id, binary, directory)
    if checker is None:
        return None

    command, folder, seconds = _diagnostic_command(checker, file_path)
    try:
        res = await driver.exec_command(
            session_id=session_id, command=command, workdir=folder, timeout_seconds=seconds
        )
    except Exception:
        logger.debug("Diagnostics check failed or timed out for %s", file_path)
        return None
    output = (res.stdout + "\n" + res.stderr).strip()
    if res.exit_code == 0 or not output:
        return None
    # A compiler's errors are all real, whatever their line; a linter's or ``tsc``'s on the
    # lines the edit did not touch were there before it.
    if binary in ("ruff", "tsc"):
        problems = _problems_of_the_edit(
            output, file_path, folder, changed_lines(diff.diff_content)
        )
        if checker.solution:
            problems = [line for line in problems if _SYNTAX_ERROR.search(line)]
        if not problems:
            return _report(output) if setup_failure(output) else None
        output = "\n".join(problems)
    return _report(output)
