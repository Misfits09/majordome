"""Running a project's tests, checks, installs and processes, on a real shell where it matters."""

from __future__ import annotations

import asyncio
import pathlib
import shutil
from typing import Any

import pytest
from agent_core.dispatcher import ToolDispatcher
from agent_core.tools import lsp, package_manager, tier2
from agent_core.tools.builtin import workspace
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.exceptions import SandboxTimeoutError
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult
from tests.support.local_git_driver import LocalShellDriver


@pytest.fixture(autouse=True)
def _no_checker_from_another_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """Where a checker was found is cached per session and sandbox path, which tests share."""
    monkeypatch.setattr(lsp, "_BINARY_CACHE", {})


# The closing lines real runners print for a run with one or more failures.
PYTEST = (
    "..FF..\nFAILED tests/test_a.py::test_x - assert 1 == 2\n=== 2 failed, 10 passed in 0.31s ===\n"
)
JEST = "Test Suites: 1 failed, 2 passed, 3 total\nTests:       1 failed, 5 passed, 6 total\nTime: 1 s\n"
CARGO = (
    "test result: FAILED. 3 passed; 2 failed; 0 ignored; 0 measured\n"
    "test result: ok. 7 passed; 0 failed; 0 ignored; 0 measured\n"
)
GO = "--- FAIL: TestPay (0.00s)\nFAIL\nFAIL\texample.com/pay\t0.012s\nok  \texample.com/util\t0.004s\n"
MOCHA = "  5 passing (20ms)\n  1 failing\n"
# A suite that cannot load fails no test.
UNLOADED = "Test Suites: 1 failed, 1 passed, 2 total\nTests:       2 passed, 2 total\n"
VITEST = " Test Files  1 failed | 1 passed (2)\n      Tests  2 passed (2)\n"


@pytest.mark.parametrize(
    ("output", "said"),
    [
        (PYTEST, "2 failed, 10 passed in 0.31s"),
        (JEST, "Tests:       1 failed, 5 passed, 6 total"),
        (CARGO, "test result: FAILED. 3 passed; 2 failed; 0 ignored; 0 measured"),
        (GO, "FAIL\texample.com/pay\t0.012s"),
        (MOCHA, "1 failing"),
        (UNLOADED, "Test Suites: 1 failed, 1 passed, 2 total"),
        (VITEST, "Test Files  1 failed | 1 passed (2)"),
        ("==== 12 passed, 1 warning in 2.0s ====\n", "12 passed, 1 warning in 2.0s"),
        ("test result: ok. 7 passed; 0 failed\n", "test result: ok. 7 passed; 0 failed"),
    ],
)
def test_the_summary_of_a_test_run_says_what_failed(output: str, said: str) -> None:
    assert tier2._summarize_test_output(output) == said


class _SlowSandbox(FakeSandboxDriver):
    """A command that runs for ``takes`` seconds and prints before its own deadline stops it."""

    def __init__(self, takes: float) -> None:
        super().__init__()
        self.takes = takes

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        if "echo slow" not in command and "__MAJORDOME" not in command:
            return ExecResult(0, "", "", 1)
        limit = k.get("timeout_seconds", a[1] if len(a) > 1 else 120)
        await asyncio.sleep(min(self.takes, limit))
        if self.takes > limit:
            raise SandboxTimeoutError("stopped", stdout="step one done\n")
        return ExecResult(0, "step one done\nall done\n", "", 1)


@pytest.mark.parametrize("tool", ["run_tests", "lint", "typecheck", "build", "bash_exec"])
async def test_a_command_that_times_out_keeps_what_it_printed(tool: str) -> None:
    registry = ToolRegistry(driver=_SlowSandbox(takes=5), session_id="s")
    arguments = {"command": "echo slow", "timeout_seconds": 1}

    out = await ToolDispatcher(registry).run_guarded("s", tool, arguments)

    assert out.startswith("Command timed out after 1s") and "step one done" in out
    assert "process_start" in out


@pytest.mark.parametrize("tool", ["run_tests", "lint", "bash_exec"])
async def test_the_budget_of_a_call_follows_the_timeout_asked_for(tool: str) -> None:
    registry = ToolRegistry(driver=_SlowSandbox(takes=2), session_id="s")
    dispatcher = ToolDispatcher(registry, tool_timeout_seconds=1)
    arguments = {"command": "echo slow", "timeout_seconds": 30}

    out = await dispatcher.run_guarded("s", tool, arguments)

    assert "all done" in out


async def test_one_repository_timing_out_keeps_the_others(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = _SlowSandbox(takes=0)

    async def run(session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        if k.get("workdir") == "/workspace/b":
            raise SandboxTimeoutError("stopped", stdout="half of b\n")
        return ExecResult(0, "whole output\n", "", 1)

    async def repositories(*_: Any) -> list[str]:
        return ["/workspace/a", "/workspace/b", "/workspace/c"]

    monkeypatch.setattr(driver, "exec_command", run)
    monkeypatch.setattr(workspace, "list_repositories", repositories)
    registry = ToolRegistry(driver=driver, session_id="s")

    out = await registry.call_tool("repo_foreach", {"command": "make test"})

    assert out.count("whole output") == 2 and "half of b" in out
    assert "2 passed, 1 failed" in out


class _Project:
    """A repository on a real shell, whose tools are stand-ins that say how they were run."""

    def __init__(self, tmp_path: pathlib.Path, files: dict[str, str]) -> None:
        self.root = tmp_path / "ws" / "app"
        (self.root / ".git").mkdir(parents=True)
        self.shims = tmp_path / "shim"
        self.driver = LocalShellDriver(tmp_path / "ws", self.shims)
        self.registry = ToolRegistry(driver=self.driver, session_id="s")  # type: ignore[arg-type]
        for name, content in files.items():
            self.write(name, content)

    def write(self, name: str, content: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        if content.startswith("#!"):
            path.chmod(0o755)

    def command(self, name: str, script: str) -> None:
        """A program on the sandbox's PATH."""
        path = self.shims / name
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    async def call(self, tool: str, **arguments: Any) -> str:
        return await self.registry.call_tool(tool, arguments)


def _says(text: str) -> str:
    return f'#!/bin/sh\necho "{text} $*"\n'


@pytest.mark.parametrize(
    ("tool", "program"), [("run_tests", "pytest"), ("lint", "ruff"), ("typecheck", "mypy")]
)
async def test_a_python_tool_of_the_projects_environment_is_used(
    tmp_path: pathlib.Path, tool: str, program: str
) -> None:
    project = _Project(
        tmp_path,
        {
            ".venv/bin/" + program: _says("from the virtualenv"),
            "svc/pyproject.toml": "[project]\nname='svc'\n",
        },
    )

    out = await project.call(tool, path="app/svc")

    assert "from the virtualenv" in out and "PASSED" in out, out


async def test_a_uv_lockfile_runs_the_tool_through_uv(tmp_path: pathlib.Path) -> None:
    lock = '[[package]]\nname = "pytest"\nversion = "8.0.0"\n'
    project = _Project(tmp_path, {"pyproject.toml": "[project]\n", "uv.lock": lock})
    project.command("uv", 'echo "uv $*"')

    out = await project.call("run_tests")

    assert "uv run --frozen pytest -q" in out, out


@pytest.mark.parametrize(
    ("files", "ran"),
    [
        ({"Makefile": "typecheck:\n\t@echo made typecheck\n"}, "made typecheck"),
        ({"Makefile": "check:\n\t@echo made check\n"}, "made check"),
        ({"package.json": '{"scripts": {"typecheck": "echo npm typecheck"}}'}, "npm typecheck"),
    ],
)
async def test_the_type_check_a_project_declares_is_the_one_that_runs(
    tmp_path: pathlib.Path, files: dict[str, str], ran: str
) -> None:
    out = await _Project(tmp_path, files).call("typecheck")

    assert ran in out and "PASSED" in out, out


async def test_a_makefile_test_target_runs_the_tests(tmp_path: pathlib.Path) -> None:
    files = {"Makefile": "test:\n\t@echo 4 passed\n", "tests/notes.txt": ""}

    out = await _Project(tmp_path, files).call("run_tests")

    assert out.startswith("[make] Tests PASSED") and "4 passed" in out, out


_STAND_IN = 'echo "$(basename "$0") $* in $(basename "$PWD")"'
# A pnpm front end and a uv back end in one repository.
_BOTH = {
    "package.json": '{"packageManager": "pnpm@9.0.0"}',
    "pnpm-lock.yaml": "",
    "uv.lock": "",
}


@pytest.mark.parametrize(
    ("files", "folder", "ran"),
    [
        ({"package.json": '{"packageManager": "yarn@4.1.0"}'}, "app", "yarn install in app"),
        ({"package.json": "{}", "yarn.lock": ""}, "app", "yarn install --immutable in app"),
        ({"package.json": "{}", "bun.lock": ""}, "app", "bun install --frozen-lockfile in app"),
        (
            {"package.json": "{}", "pnpm-lock.yaml": "", "pnpm-workspace.yaml": "",
             "packages/api/package.json": "{}"},
            "app/packages/api",
            "pnpm install --frozen-lockfile in api",
        ),
        (
            {"package.json": '{"workspaces": ["web"]}', "package-lock.json": "{}",
             "web/package.json": "{}"},
            "app/web",
            "npm ci in web",
        ),
        (
            {"yarn.lock": "", "package.json": "{}", "tools/package.json": "{}"},
            "app/tools",
            "yarn install in tools",
        ),
        (
            {"package.json": "{}", "pnpm-lock.yaml": "", "svc/pyproject.toml": "[project]\n"},
            "app/svc",
            "uv sync in svc",
        ),
        ({**_BOTH, "apps/api/pyproject.toml": "[project]\n"}, "app/apps/api",
         "uv sync --frozen in api"),
        (
            {**_BOTH, "api/requirements.txt": "flask", "api/.venv/bin/python": _says("venv")},
            "app/api",
            "venv -m pip install -r requirements.txt",
        ),
        (
            {"package.json": "{}", "pyproject.toml": "[project]\n", "uv.lock": ""},
            "app",
            "uv sync --frozen in app",
        ),
    ],
)  # fmt: skip
async def test_dependencies_are_installed_with_the_projects_own_manager(
    tmp_path: pathlib.Path, files: dict[str, str], folder: str, ran: str
) -> None:
    project = _Project(tmp_path, files)
    for manager in ("npm", "pnpm", "bun", "uv"):
        project.command(manager, _STAND_IN)
    project.command("yarn", f'[ "$1" = --version ] && {{ echo 4.1.0; exit; }}; {_STAND_IN}')

    out = await project.call("package_manager", path=folder)

    assert ran in out.splitlines(), out


async def test_a_requirements_project_installs_and_records_what_it_adds(
    tmp_path: pathlib.Path,
) -> None:
    project = _Project(
        tmp_path,
        {
            "requirements.txt": "requests==1.0\nflask-cors==1\nflask==2",
            ".venv/bin/python": _says("venv python"),
        },
    )

    installed = await project.call("package_manager")
    await project.call("package_manager", action="add", packages=["flask>=3", "Flask_Cors==2"])
    await project.call("package_manager", action="remove", packages=["requests"])

    assert "venv python -m pip install -r requirements.txt" in installed, installed
    assert (project.root / "requirements.txt").read_text() == "flask>=3\nFlask_Cors==2\n"


@pytest.mark.parametrize(
    ("output", "cause"),
    [
        ("npm error code E404\nnpm error 404 Not Found\n", "npm error code E404"),
        ("yarn add v1.22\nerror Couldn't find package\n", "error Couldn't find package"),
        ("  \u00d7 No solution found\n", "\u00d7 No solution found"),
    ],
)
def test_the_cause_of_a_failed_install_is_named(output: str, cause: str) -> None:
    assert package_manager.parse_failure(output) == cause


def _uv_project(tmp_path: pathlib.Path) -> _Project:
    """A project with its own rules and ``ruff`` only in its virtualenv."""
    project = _Project(
        tmp_path,
        {
            "pyproject.toml": "[tool.ruff.lint]\nselect = ['F']\n",
            "src/pkg/m.py": "import os\n\n\ndef total(a):\n    return a\n",
        },
    )
    ruff = shutil.which("ruff")
    assert ruff, "ruff is a development dependency"
    project.write(".venv/bin/ruff", f'#!/bin/sh\nexec {ruff} "$@"\n')
    return project


async def test_valid_code_of_a_project_with_its_own_rules_gets_no_diagnostic(
    tmp_path: pathlib.Path,
) -> None:
    project = _uv_project(tmp_path)
    long_line = "x = '" + "y" * 200 + "'"

    # Too long for ``E501``, which the project does not select; ``import os`` was unused before.
    out = await project.call(
        "file_edit",
        path="/workspace/app/src/pkg/m.py",
        target_block="    return a",
        replacement_block=f"    {long_line}\n    return a, x",
    )

    assert "Diagnostics" not in out, out


async def test_a_problem_the_edit_brought_is_reported_and_an_older_one_is_not(
    tmp_path: pathlib.Path,
) -> None:
    project = _uv_project(tmp_path)

    out = await project.call(
        "file_edit",
        path="/workspace/app/src/pkg/m.py",
        target_block="    return a",
        replacement_block="    return a + missing",
    )

    assert "F821" in out and "missing" in out, out
    assert "F401" not in out, out


async def test_an_edit_that_leaves_a_name_undefined_elsewhere_is_reported(
    tmp_path: pathlib.Path,
) -> None:
    project = _uv_project(tmp_path)
    project.write("src/pkg/n.py", "import os\n\n\ndef where():\n    return os.getcwd()\n")

    out = await project.call(
        "apply_patch",
        patch_content="--- a/src/pkg/n.py\n+++ b/src/pkg/n.py\n@@ -1,3 +1,2 @@\n-import os\n \n \n",
        path="/workspace/app/src/pkg/n.py",
    )

    assert "n.py:4" in out and "F821" in out, out


async def test_typescript_is_checked_with_the_projects_settings(tmp_path: pathlib.Path) -> None:
    project = _Project(
        tmp_path, {"web/tsconfig.json": "{}", "web/src/a.ts": "export const a = 1;\n"}
    )
    project.write(
        "web/node_modules/.bin/tsc",
        '#!/bin/sh\ncase "$*" in *"-p "*web/tsconfig.json) '
        'echo "src/a.ts(1,14): error TS2322: changed line"; '
        'echo "src/b.ts(1,1): error TS2322: another file"; exit 2;; esac\n'
        'echo "src/a.ts(1,1): error TS17004: no tsconfig"; exit 2\n',
    )

    out = await project.call(
        "file_edit", path="/workspace/app/web/src/a.ts", target_block="= 1", replacement_block="= 2"
    )

    assert "changed line" in out and "another file" not in out and "no tsconfig" not in out, out


def _tsc_project(tmp_path: pathlib.Path, config: str, script: str) -> _Project:
    files = {"web/tsconfig.json": config, "web/app/(auth)/page.tsx": "export const a = 1;\n"}
    project = _Project(tmp_path, files)
    project.write("web/node_modules/.bin/tsc", f"#!/bin/sh\n{script}\nexit 2\n")
    return project


async def _edit_page(project: _Project) -> str:
    page = "/workspace/app/web/app/(auth)/page.tsx"
    return await project.call("file_edit", path=page, target_block="= 1", replacement_block="= (2")


async def test_a_file_in_a_route_group_gets_its_diagnostics(tmp_path: pathlib.Path) -> None:
    said = "echo \"app/(auth)/page.tsx(1,21): error TS1005: ')' expected.\""

    out = await _edit_page(_tsc_project(tmp_path, "{}", said))

    assert "TS1005" in out, out


async def test_a_solution_tsconfig_still_reports_a_syntax_error(tmp_path: pathlib.Path) -> None:
    """``files: []`` with references checks nothing; the file alone has none of its settings."""
    script = (
        'case "$*" in *"-p "*) exit 0;; esac\n'
        'echo "web/app/(auth)/page.tsx(1,21): error TS1005: expected."\n'
        "echo \"web/app/(auth)/page.tsx(1,1): error TS2307: Cannot find module '@/x'.\""
    )
    config = '{\n  "files": [],\n  "references": [{"path": "./tsconfig.app.json"}]\n}\n'

    out = await _edit_page(_tsc_project(tmp_path, config, script))

    assert "TS1005" in out and "TS2307" not in out, out


async def test_dependencies_between_repositories_come_from_their_manifests(
    tmp_path: pathlib.Path,
) -> None:
    repositories = {
        "api": {"pyproject.toml": '[project]\nname = "acme-api"\n'},
        "web": {"package.json": '{"name": "@acme/web"}'},
        # Names "api" and "web" all over, but depends on neither.
        "unrelated": {
            "package.json": '{"name": "x", "description": "a web api", '
            '"dependencies": {"fastapi-client": "1", "web-vitals": "2", "api": "3"}}',
            "requirements.txt": "# uses the api\nfastapi==1\n",
        },
        "worker": {"requirements.txt": "Acme_API>=2\n"},
        "docs": {"package.json": '{"dependencies": {"ui": "file:../web"}}'},
        "cli": {"go.mod": "module example.com/cli\n\nrequire (\n\texample.com/lib/pkg v1.0.0\n)\n"},
        "lib": {"go.mod": "module example.com/lib\n"},
    }
    project = _Project(tmp_path, {})
    for repository, files in repositories.items():
        for name, content in files.items():
            project.write(f"../{repository}/{name}", content)
        (project.root.parent / repository / ".git").mkdir()

    out = await project.call("workspace_status")

    depends = {
        cells[0]: cells[4]
        for line in out.splitlines()
        if (cells := [c.strip() for c in line.strip("|").split("|")]) and len(cells) == 5
    }
    assert depends["unrelated"] == "None", out
    assert (depends["worker"], depends["docs"], depends["cli"]) == ("api", "web", "lib"), out
