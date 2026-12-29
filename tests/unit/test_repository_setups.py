"""Organization-defined setups run before the first command in a matching folder, once."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from api.services.git_gateway_env import gateway_url
from api.services.repository_setups import (
    RepositorySetup,
    RepositorySetupStore,
    _memory_setups,
    matching_folders,
    prepare_folder,
    remote_path,
)
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult
from tests.turn_harness import run_turn

PER_SERVICE = RepositorySetup(
    id="s1",
    repository="acme/backend-services",
    folder="*",
    command="vendir sync -l && make base",
)
ROOT = RepositorySetup(id="s2", repository="acme/*", folder="", command="go mod download")


def test_a_pattern_folder_applies_to_the_top_level_folder_a_command_runs_in() -> None:
    found = matching_folders([PER_SERVICE, ROOT], "acme/backend-services", "history/service")

    assert [(s.id, folder) for s, folder in found] == [("s2", ""), ("s1", "history")]
    assert matching_folders([PER_SERVICE], "acme/backend-services", "") == []
    assert matching_folders([PER_SERVICE], "acme/other", "history") == []
    disabled = PER_SERVICE.model_copy(update={"enabled": False})
    assert matching_folders([disabled], "acme/backend-services", "history") == []


class _Sandbox(FakeSandboxDriver):
    """A sandbox with backend-services cloned, recording what ran where."""

    def __init__(self, setup_fails: bool = False, setup_takes: float = 0.0) -> None:
        super().__init__()
        self.ran: list[tuple[str, str | None]] = []
        self.markers: dict[str, str] = {}
        self.setup_fails = setup_fails
        self.setup_takes = setup_takes
        self.setups_started = 0
        self.ended_first: list[str] = []

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        workdir = k.get("workdir")
        if command == "git remote get-url origin":
            return ExecResult(0, "https://github.com/acme/backend-services.git\n", "", 1)
        if command.startswith("cat /workspace/.majordome/setup-"):
            marker = command.split()[1]
            return ExecResult(
                0 if marker in self.markers else 1, self.markers.get(marker, ""), "", 1
            )
        if command.startswith("mkdir -p /workspace/.majordome && printf"):
            marker = command.rsplit("> ", 1)[1]
            self.markers[marker] = command.split("printf %s ", 1)[1].split(" >")[0].strip("'")
            return ExecResult(0, "", "", 1)
        if "vendir sync" in command:
            self.setups_started += 1
            await asyncio.sleep(self.setup_takes)
            self.ran.append((command, workdir))
            if self.setup_fails:
                return ExecResult(2, "", "protoc failed: chdir pb: no such file or directory", 1)
            return ExecResult(0, "done", "", 1)
        self.ran.append((command, workdir))
        return ExecResult(0, "ok", "", 1)


def _tool_results(outcome: Any) -> list[str]:
    last = [r for r in outcome.model.requests if r.tools][-1]
    return [m.content or "" for m in last.messages if m.role == "tool"]


@pytest.fixture(autouse=True)
def setups() -> Any:
    _memory_setups.clear()
    yield
    _memory_setups.clear()


async def test_the_setup_runs_once_before_the_first_command_in_the_service() -> None:
    org = "org_repo_setup"
    await RepositorySetupStore(None).save(org, PER_SERVICE)
    driver = _Sandbox()
    cwd = "/workspace/backend-services/history"

    outcome = await run_turn(
        org,
        driver=driver,
        script=[
            ("bash_exec", {"command": "make test", "cwd": cwd}),
            ("bash_exec", {"command": "make build", "cwd": cwd}),
        ],
    )

    setup_runs = [r for r in driver.ran if "vendir sync" in r[0]]
    assert setup_runs == [("vendir sync -l && make base", cwd)], "once, in the service folder"
    assert [c for c, _ in driver.ran if c.startswith("make")] == ["make test", "make build"]
    results = _tool_results(outcome)
    assert results[0].startswith("[Setup of backend-services/history ran")


HISTORY = "/workspace/backend-services/history"


def _commands(driver: _Sandbox) -> list[str]:
    return [c for c, _ in driver.ran if "vendir sync" not in c and c.startswith(("make", "ls"))]


def _bash(command: str, cwd: str = HISTORY) -> tuple[str, dict[str, Any]]:
    return ("bash_exec", {"command": command, "cwd": cwd})


async def test_a_failed_setup_warns_each_command_and_is_not_run_again() -> None:
    org = "org_repo_setup_fails"
    await RepositorySetupStore(None).save(org, PER_SERVICE)
    driver = _Sandbox(setup_fails=True)

    outcome = await run_turn(org, driver=driver, script=[_bash("make test"), _bash("ls")])

    assert driver.setups_started == 1
    assert _commands(driver) == ["make test", "ls"], "the agent can still look and try"
    first, second = _tool_results(outcome)[:2]
    assert "chdir pb" in first and "administrator" in first and "ok" in first
    assert "failed earlier" in second and "chdir pb" not in second


async def test_a_setup_that_requires_success_refuses_the_commands_without_running_again() -> None:
    org = "org_repo_setup_required"
    await RepositorySetupStore(None).save(
        org, PER_SERVICE.model_copy(update={"blocks_on_failure": True})
    )
    driver = _Sandbox(setup_fails=True)

    outcome = await run_turn(org, driver=driver, script=[_bash("make test"), _bash("ls")])

    assert driver.setups_started == 1 and _commands(driver) == []
    assert all("did not run" in result for result in _tool_results(outcome)[:2])


async def test_commands_that_start_together_wait_for_one_setup() -> None:
    """Delegated agents and calls from sandbox code run commands side by side."""
    driver = _Sandbox(setup_takes=0.2)
    setups = [PER_SERVICE.model_copy(update={"id": "per-service"})]

    async def command(folder: str) -> int:
        await prepare_folder(driver, "session-parallel", setups, folder)
        return sum("vendir sync" in ran for ran, _ in driver.ran)

    ended = await asyncio.gather(*map(command, [HISTORY, HISTORY, f"{HISTORY}/service"]))

    assert driver.setups_started == 1
    assert ended == [1, 1, 1], "no command went on before the setup ended"


@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "cd backend-services/history && make test"},
        {"command": "cd backend-services && cd history && make test"},
        {"command": "cd history && make test", "cwd": "/workspace/backend-services"},
        {"command": "cd 'backend-services/history'; make test"},
        {"command": "cd /workspace/backend-services/history\nmake test"},
    ],
)
async def test_a_command_that_starts_with_cd_gets_the_setup_of_that_folder(
    arguments: dict[str, str],
) -> None:
    org = f"org_repo_setup_cd_{sum(map(ord, arguments['command']))}"
    await RepositorySetupStore(None).save(org, PER_SERVICE)
    driver = _Sandbox()

    await run_turn(org, driver=driver, script=[("bash_exec", arguments)])

    setups = [r for r in driver.ran if "vendir sync" in r[0]]
    assert setups == [("vendir sync -l && make base", HISTORY)]


async def test_a_setup_longer_than_the_tool_budget_does_not_cost_the_command_its_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = "org_repo_setup_slow"
    monkeypatch.setenv("MAJORDOME_TOOL_TIMEOUT_SECONDS", "1")
    await RepositorySetupStore(None).save(org, PER_SERVICE)
    driver = _Sandbox(setup_takes=1.5)

    outcome = await run_turn(org, driver=driver, script=[_bash("make test")])

    assert _commands(driver) == ["make test"]
    assert "Setup of backend-services/history ran" in _tool_results(outcome)[0]


async def test_a_cancelled_setup_is_attempted_again() -> None:
    org = "org_repo_setup_cancelled"
    await RepositorySetupStore(None).save(org, PER_SERVICE)

    class Interrupted(_Sandbox):
        async def exec_command(
            self, session_id: str, command: str, *a: Any, **k: Any
        ) -> ExecResult:
            if "vendir sync" in command and self.setups_started == 0:
                self.setups_started += 1
                raise TimeoutError("the call ran out of time")
            return await super().exec_command(session_id, command, *a, **k)

    driver = Interrupted()

    await run_turn(org, driver=driver, script=[_bash("make test"), _bash("make test")])

    assert driver.setups_started == 2 and _commands(driver) == ["make test"]


def _headers(role: str) -> dict[str, str]:
    return {"X-Tenant-Org-Id": "org_setups_api", "X-Tenant-User-Id": "u1", "X-User-Role": role}


def test_administrators_manage_setups_and_members_cannot() -> None:
    from api.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        body = {"repository": "Acme/API", "folder": "/svc/", "command": "make base"}
        assert (
            client.post(
                "/v1/repository-setups", json=body, headers=_headers("developer")
            ).status_code
            == 403
        )
        assert client.get("/v1/repository-setups", headers=_headers("developer")).status_code == 403

        saved = client.post("/v1/repository-setups", json=body, headers=_headers("admin")).json()
        assert (saved["repository"], saved["folder"]) == ("acme/api", "svc")
        listed = client.get("/v1/repository-setups", headers=_headers("admin")).json()
        assert [s["id"] for s in listed] == [saved["id"]]
        missing = client.delete("/v1/repository-setups/nope", headers=_headers("admin"))
        assert missing.status_code == 404
        gone = client.delete(f"/v1/repository-setups/{saved['id']}", headers=_headers("admin"))
        assert gone.status_code == 200


@pytest.mark.parametrize(
    ("remote", "repository"),
    [
        ("https://github.com/Acme/Backend.git\n", "acme/backend"),
        ("git@gitlab.example.com:group/sub/repo.git", "group/sub/repo"),
        ("ssh://git@gitlab.example.com:2222/group/sub/repo", "group/sub/repo"),
        (f"{gateway_url()}/v1/git/acme/backend.git", "acme/backend"),
        (f"{gateway_url()}/v1/git/gitlab/group/sub/repo.git", "group/sub/repo"),
        ("/srv/mirror", ""),
    ],
)
def test_a_setup_pattern_matches_the_whole_path_of_a_repository(
    remote: str, repository: str
) -> None:
    assert remote_path(remote) == repository
    group = RepositorySetup(id="s3", repository="group/*", command="make")
    assert bool(matching_folders([group], remote_path(remote), "")) is (
        repository.startswith("group/")
    )
