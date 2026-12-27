"""Verification tool suite: lint, typecheck, and build with per-ecosystem detection.

Detection prefers *project-declared* entrypoints (npm scripts, Makefile targets)
over guessing commands, and always reports which runner was selected so the agent
can correct course. Wrapping native runners (ruff, mypy, tsc, clippy, go vet)
is intentional: they are the ecosystem standard.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sandbox_driver.exceptions import SandboxTimeoutError

from agent_core.tools.clamp import clamp_output
from agent_core.tools.live_output import live_chunk
from agent_core.tools.project_tool import FIND_PYTHON_TOOL
from agent_core.tools.tier2 import timed_out_report
from specifications.interfaces.sandbox import SandboxDriverProtocol

CheckKind = Literal["lint", "typecheck", "build"]


@dataclass(frozen=True)
class _Candidate:
    """A selectable verification runner: required binary + project-shape guard."""

    label: str
    guard: str
    command: str
    binary: str = ""  # also required on the PATH; a project's own tool is found by the guard


def _npm_script_guard(script: str) -> str:
    """Shell guard asserting the project declares a given npm script."""
    return (
        "[ -f package.json ] && "
        f"node -e \"const s=(require('./package.json').scripts||{{}});"
        f"process.exit(s['{script}']?0:1)\" 2>/dev/null"
    )


def _npm(script: str, label: str) -> _Candidate:
    return _Candidate(label, _npm_script_guard(script), f"npm run {script} --silent", "npm")


def _make(target: str, label: str) -> _Candidate:
    return _Candidate(label, f"grep -qsE '^{target}:' Makefile", f"make {target}", "make")


def _python(tool: str, files: str, arguments: str) -> _Candidate:
    """A tool of the project's Python environment (``project_tool.FIND_PYTHON_TOOL``)."""
    return _Candidate(tool, f"{{ {files}; }} && __mj_find {tool}", f'$MJ_RUN "$MJ_BIN" {arguments}')


_CANDIDATES: dict[CheckKind, list[_Candidate]] = {
    "lint": [
        _npm("lint", "npm-lint"),
        _python(
            "ruff", "[ -f pyproject.toml ] || [ -f ruff.toml ] || [ -f .ruff.toml ]", "check ."
        ),
        _Candidate("clippy", "[ -f Cargo.toml ]", "cargo clippy --all-targets", "cargo"),
        _Candidate("go-vet", "[ -f go.mod ]", "go vet ./...", "go"),
        _make("lint", "make-lint"),
    ],
    "typecheck": [
        _npm("type-check", "npm-typecheck"),
        _npm("typecheck", "npm-typecheck"),
        _python("mypy", "[ -f pyproject.toml ] || [ -f mypy.ini ]", "."),
        _Candidate("tsc", "[ -f tsconfig.json ]", "npx --no-install tsc --noEmit", "npx"),
        _Candidate("cargo-check", "[ -f Cargo.toml ]", "cargo check", "cargo"),
        _Candidate("go-build", "[ -f go.mod ]", "go build ./...", "go"),
        _make("typecheck", "make-typecheck"),
        _make("type-check", "make-typecheck"),
        _make("check", "make-check"),
    ],
    "build": [
        _npm("build", "npm-build"),
        _Candidate("uv-build", "[ -f pyproject.toml ] && [ -f uv.lock ]", "uv build", "uv"),
        _Candidate(
            "python-build",
            "{ [ -f pyproject.toml ] || [ -f setup.py ]; }",
            "if [ -x .venv/bin/python ]; then .venv/bin/python -m build; else python -m build; fi",
            "python",
        ),
        _Candidate("cargo-build", "[ -f Cargo.toml ]", "cargo build", "cargo"),
        _Candidate("go-build", "[ -f go.mod ]", "go build ./...", "go"),
        _make("build", "make-build"),
    ],
}


def candidates_for(kind: CheckKind) -> list[_Candidate]:
    """Expose the ordered runner candidates for a verification kind."""
    return list(_CANDIDATES[kind])


def _detection_script(kind: CheckKind) -> str:
    """Build the shell snippet that selects and runs the first available runner."""
    branches: list[str] = []
    for index, candidate in enumerate(_CANDIDATES[kind]):
        keyword = "if" if index == 0 else "elif"
        required = f" && command -v {candidate.binary} >/dev/null 2>&1" if candidate.binary else ""
        branches.append(
            f"{keyword} {candidate.guard}{required}; then "
            f"echo '__MAJORDOME_TOOL__:{candidate.label}'; {candidate.command}"
        )
    joined = "; ".join(branches)
    return (
        f"{FIND_PYTHON_TOOL}{joined}; else echo '__MAJORDOME_TOOL__:none'; "
        f"echo 'No {kind} runner detected (checked npm scripts, ruff/mypy, tsc, cargo, go, make).'; exit 2; fi"
    )


def _extract_runner_label(output: str) -> str:
    match = re.search(r"__MAJORDOME_TOOL__:(\w[\w-]*)", output)
    return match.group(1) if match else ""


_SUMMARY_PATTERNS = (
    r"Found \d+ errors?[^\n]*",
    r"\d+ problems? \([^)]*\)",
    r"error\[[A-Z0-9]+\][^\n]*",
    r"Successfully compiled[^\n]*",
    r"Compiling [^\n]*",
    r"go: [^\n]*",
    r"makeself|[0-9]+ files? \(",
)


def summarize(output: str) -> str:
    """Extract a concise error/warning summary line from common checker output."""
    for pattern in _SUMMARY_PATTERNS:
        found = re.search(pattern, output)
        if found:
            return found.group(0).strip()
    return ""


async def run_check(
    driver: SandboxDriverProtocol,
    session_id: str,
    kind: CheckKind,
    command: str | None = None,
    timeout_seconds: int = 600,
    workdir: str = "/workspace",
) -> str:
    """Run a lint/typecheck/build check and return a compact, parsed verdict."""
    if command:
        check_command = command
        runner = "custom"
    else:
        check_command = _detection_script(kind)
        runner = "auto"

    try:
        result = await driver.exec_command(
            session_id=session_id,
            command=check_command,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            on_stdout_chunk=live_chunk(),
        )
    except SandboxTimeoutError as err:
        return timed_out_report(err, timeout_seconds)
    raw = "\n".join(
        part for part in ((result.stdout or "").strip(), (result.stderr or "").strip()) if part
    )
    runner = _extract_runner_label(raw) or runner
    verdict = "PASSED" if result.exit_code == 0 else f"FAILED (exit {result.exit_code})"
    header = f"[{kind}/{runner}] {verdict}"
    summary = summarize(raw)
    if summary:
        header += f" — {summary}"
    body = clamp_output(raw) if raw else "(no output)"
    return f"{header}\n\n{body}"
