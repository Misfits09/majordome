"""Package-manager abstraction tool: uv / poetry / pip and pnpm / npm / yarn / bun.

The manager is selected from what the *workspace itself declares* — its lockfile and,
for Node projects, the ``packageManager`` field — up to the repository's root, rather than from
whichever binary happens to be installed, so an agent installs the way the project already does.
Installs are lockfile-aware (frozen/CI variants when a lockfile exists) and failures
are parsed into a concise cause string, because raw installer output is long and
repetitive while the actionable line is a single error code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, cast

from sandbox_driver.exceptions import SandboxTimeoutError

from agent_core.tools.clamp import clamp_output
from agent_core.tools.globbing import sh_quote as _sh_quote
from agent_core.tools.live_output import live_chunk
from agent_core.tools.tier2 import timed_out_report
from specifications.interfaces.sandbox import ExecResult, SandboxDriverProtocol

PackageAction = Literal["install", "add", "remove"]

_ACTIONS: frozenset[str] = frozenset({"install", "add", "remove"})

_NODE_LOCKS: tuple[str, ...] = ("pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb")
_NODE_LOCKS += ("package-lock.json", "npm-shrinkwrap.json")
_PYTHON_LOCKS = ("poetry.lock", "uv.lock")
_NODE_MANAGERS = ("pnpm", "yarn", "bun", "npm")
# The lockfiles that bind an install by each manager.
_LOCKS_OF: dict[str, set[str]] = {
    "pnpm": {"pnpm-lock.yaml"},
    "npm": {"package-lock.json", "npm-shrinkwrap.json"},
    "yarn": {"yarn.lock"},
    "bun": {"bun.lock", "bun.lockb"},
    "poetry": {"poetry.lock"},
    "uv": {"uv.lock"},
}
# Per ecosystem: the manifest, its lockfiles, and what makes a folder above a workspace.
_ECOSYSTEMS: tuple[tuple[str, tuple[str, ...], set[str]], ...] = (
    ("package.json", _NODE_LOCKS, {"workspaces", "pnpm-workspace.yaml"}),
    ("pyproject.toml", _PYTHON_LOCKS, {"uv.lock"}),
)
# Files probed to learn what a folder declares; :func:`detect_manager` holds the priority.
_PROBE_FILES: tuple[str, ...] = (
    *_NODE_LOCKS,
    *_PYTHON_LOCKS,
    "pnpm-workspace.yaml",
    "pyproject.toml",
    "requirements.txt",
    "package.json",
)


@dataclass(frozen=True)
class _PackageManager:
    """A selectable package manager: its commands, with and without a lockfile to respect."""

    label: str
    binary: str
    install: str
    locked_install: str
    add: str
    remove: str
    dev_flag: str


_YARN_LOCKED = (
    'case "$(yarn --version)" in 1.*) yarn install --frozen-lockfile;; '
    "*) yarn install --immutable;; esac"
)
_VENV = "{ [ -x .venv/bin/python ] || python3 -m venv .venv; } && .venv/bin/python -m pip"
_PIP_INSTALL = f"{_VENV} install -r requirements.txt"

_PACKAGE_MANAGERS: tuple[_PackageManager, ...] = (
    _PackageManager(
        "pnpm",
        "pnpm",
        "pnpm install",
        "pnpm install --frozen-lockfile",
        "pnpm add {packages}",
        "pnpm remove {packages}",
        "-D",
    ),
    _PackageManager(
        "npm",
        "npm",
        "npm install",
        "npm ci",
        "npm install {packages}",
        "npm uninstall {packages}",
        "--save-dev",
    ),
    _PackageManager(
        "yarn",
        "yarn",
        "yarn install",
        _YARN_LOCKED,
        "yarn add {packages}",
        "yarn remove {packages}",
        "--dev",
    ),
    _PackageManager(
        "bun",
        "bun",
        "bun install",
        "bun install --frozen-lockfile",
        "bun add {packages}",
        "bun remove {packages}",
        "-d",
    ),
    _PackageManager(
        "poetry",
        "poetry",
        "poetry install",
        "poetry install",
        "poetry add {packages}",
        "poetry remove {packages}",
        "--group dev",
    ),
    _PackageManager(
        "uv",
        "uv",
        "uv sync",
        "uv sync --frozen",
        "uv add {packages}",
        "uv remove {packages}",
        "--dev",
    ),
    # A project that only lists requirements: the file is kept in step with what is installed.
    _PackageManager(
        "pip",
        "python3",
        _PIP_INSTALL,
        _PIP_INSTALL,
        f"{_VENV} install {{packages}}",
        f"{_VENV} uninstall -y {{packages}}",
        "",
    ),
)

_MANAGER_BY_LABEL: dict[str, _PackageManager] = {pm.label: pm for pm in _PACKAGE_MANAGERS}

_FAILURE_PATTERNS: tuple[str, ...] = (
    r"ERR_PNPM_[^\n]*",
    r"npm (?:ERR!|error) code [^\n]*",
    r"npm (?:ERR!|error) [^\n]*",
    r"➤ YN\d+: [^\n]*(?:Error|error)[^\n]*",
    r"(?m)^error:? [^\n]*",
    r"error\[[A-Z0-9]+\][^\n]*",
    r"ERROR: [^\n]*",
    r"Could not find a version[^\n]*",
    r"No matching distribution[^\n]*",
    r"\u00d7 [^\n]*",  # uv's resolver marks its failure with a multiplication sign
    r"Error: [^\n]*",
)


def candidates() -> tuple[_PackageManager, ...]:
    """Expose the ordered package-manager candidates for inspection and tests."""
    return _PACKAGE_MANAGERS


def detect_manager(
    present: set[str],
    package_json_text: str = "",
    pyproject_text: str = "",
) -> str | None:
    """Select the package manager the workspace declares, in priority order.

    Lockfiles win over manifest fields, which win over a bare manifest: a project
    that committed ``pnpm-lock.yaml`` has already declared pnpm regardless of what
    else is installed. Python projects without a lockfile default to ``uv`` because
    that is the platform's declared tool.
    """
    for lock in _NODE_LOCKS:
        if lock in present:
            return "npm" if lock.endswith(("lock.json", "wrap.json")) else re.split("[-.]", lock)[0]
    for name in _NODE_MANAGERS:
        if f"declares:{name}" in present or _declares_package_manager(package_json_text, name):
            return name
    if "pnpm-workspace.yaml" in present:
        return "pnpm"
    if "poetry.lock" in present or "[tool.poetry]" in pyproject_text:
        return "poetry"
    if "uv.lock" in present or "[tool.uv]" in pyproject_text or "pyproject.toml" in present:
        return "uv"
    if "package.json" in present:
        return "npm"
    return "pip" if "requirements.txt" in present else None


def inherit(here: set[str], above: list[set[str]]) -> tuple[set[str], set[str]]:
    """What the folder declares once the folders above it (nearest first) are read, and the
    lockfiles that bind an install there: its own, or those of the workspace it belongs to."""
    manifests = {"package.json", "pyproject.toml", "requirements.txt"}
    present = set(here)
    if not present & manifests:
        present |= next((level for level in above if level & (manifests | set(_NODE_LOCKS))), set())
    binding = present & {*_NODE_LOCKS, *_PYTHON_LOCKS}
    for manifest, locks, workspace in _ECOSYSTEMS:
        if manifest not in present or binding & set(locks):
            continue
        node = manifest == "package.json"  # ``packageManager`` says nothing about Python
        for level in above:
            found = {n for n in level if n in locks or (node and n.startswith("declares:"))}
            if found:
                present |= found
                if level & workspace:
                    binding |= found & set(locks)
                break
    return present, binding


def _declares_package_manager(package_json_text: str, name: str) -> bool:
    """Whether package.json pins the manager via its ``packageManager`` field."""
    if not package_json_text:
        return False
    return bool(re.search(rf'"packageManager"\s*:\s*"{name}(?:@|")', package_json_text))


def parse_failure(output: str) -> str:
    """Extract the single actionable error line from installer output."""
    for pattern in _FAILURE_PATTERNS:
        match = re.search(pattern, output)
        if match:
            return match.group(0).strip()
    return ""


def _probe_command() -> str:
    """List what each folder declares, from the project's up to the repository's root."""
    files = " ".join(_PROBE_FILES)
    checks = (
        f'for f in {files}; do [ -f "$d/$f" ] && echo "$p$f"; done; '
        'if [ -f "$d/package.json" ]; then '
        'grep -q \'"workspaces"\' "$d/package.json" && echo "${p}workspaces"; '
        'm=$(sed -n \'s/.*"packageManager"[[:space:]]*:[[:space:]]*"\\([a-z]*\\).*/\\1/p\' '
        '"$d/package.json" | head -n 1); [ -n "$m" ] && echo "${p}declares:$m"; fi'
    )
    return (
        "d=$PWD; n=0; p=__MAJORDOME_FILE__:; while :; do "
        f"{checks}; "
        'if [ -e "$d/.git" ] || [ "$d" = /workspace ] || [ "$d" = / ]; then break; fi; '
        'd=$(dirname "$d"); n=$((n+1)); p="__MAJORDOME_ABOVE__:$n:"; done; '
        "echo '__MAJORDOME_PKGJSON__'; cat package.json 2>/dev/null || true; "
        "echo '__MAJORDOME_PYPROJECT__'; cat pyproject.toml 2>/dev/null || true"
    )


def _parse_probe(stdout: str) -> tuple[set[str], list[set[str]], str, str]:
    present: set[str] = set()
    above: dict[int, set[str]] = {}
    package_json: list[str] = []
    pyproject: list[str] = []
    section: str | None = None
    for line in stdout.splitlines():
        if section is None and line.startswith("__MAJORDOME_FILE__:"):
            present.add(line.split(":", 1)[1])
        elif section is None and line.startswith("__MAJORDOME_ABOVE__:"):
            _, level, name = line.split(":", 2)
            above.setdefault(int(level), set()).add(name)
        elif line == "__MAJORDOME_PKGJSON__":
            section = "package_json"
        elif line == "__MAJORDOME_PYPROJECT__":
            section = "pyproject"
        elif section == "package_json":
            package_json.append(line)
        elif section == "pyproject":
            pyproject.append(line)
    levels = [above[level] for level in sorted(above)]
    return present, levels, "\n".join(package_json), "\n".join(pyproject)


def _record_requirements(action: PackageAction, packages: list[str], dev: bool) -> str:
    """Keep the requirements file(s) saying what is installed."""
    target = "requirements-dev.txt" if dev and action == "add" else "requirements.txt"
    files = [target] if action == "add" else ["requirements.txt", "requirements-dev.txt"]
    steps: list[str] = []
    for package in packages:
        named = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", package)
        if not named:
            continue  # an option or a URL: nothing that names a line
        name = re.sub(r"[-_.]", "[-_.]", named[0])
        line = _sh_quote(f"^{name}([^A-Za-z0-9._-]|$)")
        for path in files:
            steps.append(
                f"if [ -f {path} ]; then grep -viE {line} {path} > .mj-req; "
                f"cat .mj-req > {path}; rm -f .mj-req; fi"
            )
        if action == "add":
            steps.append(f"printf '%s\\n' {_sh_quote(package)} >> {target}")
    if not steps:
        return ""
    newline = f'[ -s {target} ] && [ -n "$(tail -c1 {target})" ] && echo >> {target}; '
    return f" && {{ {newline if action == 'add' else ''}{'; '.join(steps)}; }}"


def _build_command(
    manager: _PackageManager,
    action: PackageAction,
    packages: list[str],
    dev: bool,
    locked: bool,
) -> str:
    guard = (
        f"if ! command -v {manager.binary} >/dev/null 2>&1; then "
        f"echo 'MAJORDOME_PKG_ERROR: {manager.binary} is not installed in the sandbox'; "
        "exit 127; fi; "
    )
    if action == "install":
        return f"{guard}{manager.locked_install if locked else manager.install}"
    quoted = " ".join(_sh_quote(package) for package in packages)
    template = manager.add if action == "add" else manager.remove
    command = template.replace("{packages}", quoted)
    if dev and action == "add" and manager.dev_flag:
        command = f"{command} {manager.dev_flag}"
    if manager.label == "pip":
        command += _record_requirements(action, packages, dev)
    return f"{guard}{command}"


def _format_result(manager: _PackageManager, action: PackageAction, result: ExecResult) -> str:
    raw = "\n".join(
        part for part in ((result.stdout or "").strip(), (result.stderr or "").strip()) if part
    )
    verdict = "PASSED" if result.exit_code == 0 else f"FAILED (exit {result.exit_code})"
    header = f"[package_manager/{manager.label}] {action.upper()} {verdict}"
    failure = parse_failure(raw)
    if failure and result.exit_code != 0:
        header += f" — {failure}"
    body = clamp_output(raw) if raw else "(no output)"
    return f"{header}\n\n{body}"


async def package_manager(
    driver: SandboxDriverProtocol,
    session_id: str,
    action: str = "install",
    packages: list[str] | None = None,
    manager: str | None = None,
    dev: bool = False,
    timeout_seconds: int = 600,
    workdir: str = "/workspace",
) -> str:
    """Manage project dependencies with the workspace's declared package manager."""
    if action not in _ACTIONS:
        return f"Error: unsupported package_manager action '{action}' (expected install/add/remove)"
    if action in ("add", "remove") and not packages:
        return f"Error: package_manager action '{action}' requires a non-empty 'packages' list"

    probe = await driver.exec_command(
        session_id=session_id, command=_probe_command(), workdir=workdir, timeout_seconds=30
    )
    here, above, package_json_text, pyproject_text = _parse_probe(probe.stdout or "")
    present, binding = inherit(here, above)

    label = manager or detect_manager(present, package_json_text, pyproject_text)
    if label is None:
        return (
            "[package_manager/auto] FAILED — no uv/pnpm/npm/poetry project detected (nor yarn, "
            "bun or requirements.txt): no lockfile or manifest up to the repository's root."
        )
    selected = _MANAGER_BY_LABEL.get(label)
    if selected is None:
        return f"Error: unknown package manager '{label}' (expected {', '.join(_MANAGER_BY_LABEL)})"

    typed_action = cast(PackageAction, action)
    locked = bool(binding & _LOCKS_OF.get(label, set()))
    command = _build_command(selected, typed_action, packages or [], dev, locked)
    try:
        result = await driver.exec_command(
            session_id=session_id,
            command=command,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            on_stdout_chunk=live_chunk(),
        )
    except SandboxTimeoutError as err:
        return timed_out_report(err, timeout_seconds)
    return _format_result(selected, typed_action, result)
