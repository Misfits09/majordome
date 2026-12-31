"""A setting written in .env reaches the process that reads it, in both Compose files."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from api.bootstrap.environment_notices import IGNORED_BY_COMPOSE_0_20, log_environment_notices
from api.security_guards import production_config_problems

from scripts import check_docs

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
FILES = ("docker-compose.yml", "docker-compose.prod.yml")
REQUIRED = {
    "POSTGRES_PASSWORD": "invented-owner-password",
    "MAJORDOME_APP_DB_PASSWORD": "invented-app-password",
    "ENCRYPTION_MASTER_KEY": "invented-master-key-invented-key",
    "SESSION_SECRET": "invented-session-secret-invented",
    "MCP_RUNNER_TOKEN": "invented-runner-token",
    "MAJORDOME_DOMAIN": "agents.example.com",
}

pytestmark = pytest.mark.skipif(
    not os.getenv("CI")
    and (
        shutil.which("docker") is None
        or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0
    ),
    reason="Docker Compose is not installed",
)


def _stack(
    folder: Path, file: str, settings: dict[str, str], more: dict[str, str] | None = None
) -> dict[str, dict[str, Any]]:
    """The services, as Compose resolves them; ``more`` files are given to it after the first."""
    folder.mkdir(exist_ok=True)
    shutil.copy(DEPLOY / file, folder / file)
    for name, text in (more or {}).items():
        (folder / name).write_text(text)
    files = [argument for name in (file, *(more or {})) for argument in ("-f", name)]
    lines = [f"{name}='{value}'\n" for name, value in (REQUIRED | settings).items()]
    (folder / ".env").write_text("".join(lines))
    done = subprocess.run(
        ["docker", "compose", *files, "config", "--format", "json"],
        cwd=folder,
        env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/")},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    services: dict[str, dict[str, Any]] = json.loads(done.stdout)["services"]
    return services


def _resolved(folder: Path, file: str, settings: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Each service's environment, as Compose hands it over."""
    services = _stack(folder, file, settings)
    return {name: service.get("environment") or {} for name, service in services.items()}


def _settings_the_api_reads() -> set[str]:
    names: set[str] = set()
    for root in ("apps/api/src", "packages"):
        for source in (check_docs.ROOT / root).rglob("*.py"):
            if "tests" not in source.parts and "mcp-runner" not in source.parts:
                names |= check_docs._environment_names(source)
    return names - check_docs.NOT_DEPLOYMENT_CONFIGURATION


@pytest.mark.parametrize("file", FILES)
def test_every_setting_of_the_env_file_reaches_the_api(tmp_path: Path, file: str) -> None:
    names = (_settings_the_api_reads() | IGNORED_BY_COMPOSE_0_20) - set(REQUIRED)
    before = _resolved(tmp_path / "before", file, {})
    after = _resolved(tmp_path / "after", file, {name: f"from-env-{name}" for name in names})

    api = after["backend"]
    kept = {name for name in names if api.get(name) != f"from-env-{name}"}
    # What the file computes from the rest of the stack: a value of .env would break it.
    assert kept <= {
        "DATABASE_URL",
        "ADMIN_DATABASE_URL",
        "ENVIRONMENT",
        "DEV_AUTH_BYPASS",
        "MAJORDOME_DEV_LOGIN",
        "ALLOW_DEV_LOGIN",
        "DEFAULT_SANDBOX_DRIVER",
        "MAJORDOME_ATTACHMENTS_DIR",
        "MAJORDOME_DEFAULT_SANDBOX_IMAGE",
        "MAJORDOME_GIT_GATEWAY_URL",
        "MCP_RUNNER_URL",
        "NEXTAUTH_URL",
    }
    assert "MAJORDOME_GIT_GATEWAY_URL" in kept
    changed = {name for name in kept if api[name] != before["backend"][name]}
    assert changed <= {"MAJORDOME_DEFAULT_SANDBOX_IMAGE"}, "it follows MAJORDOME_VERSION"
    # Nothing of it is meant for the containers that run other people's code or face the web.
    for service in ("mcp-runner", "frontend", "gateway", "postgres"):
        received = {k for k, v in after[service].items() if before[service].get(k) != v}
        assert received <= {"MCP_RUNNER_TOKEN"}, service


@pytest.mark.parametrize("file", FILES)
def test_the_database_passwords_stay_out_of_the_api_settings(tmp_path: Path, file: str) -> None:
    api = _resolved(tmp_path / "stack", file, {})["backend"]
    assert not api["POSTGRES_PASSWORD"] and not api["MAJORDOME_APP_DB_PASSWORD"]
    assert REQUIRED["POSTGRES_PASSWORD"] in api["ADMIN_DATABASE_URL"]


@pytest.mark.parametrize("file", FILES)
def test_an_upgrade_names_the_settings_that_start_to_count(
    tmp_path: Path, file: str, caplog: pytest.LogCaptureFixture
) -> None:
    log_environment_notices(_resolved(tmp_path / "plain", file, {})["backend"])
    assert not caplog.records, "nothing changed for a .env the previous files read in full"

    settings = {
        "GOOGLE_ALLOWED_DOMAIN": "example.com",
        "GITLAB_TOKEN": "invented-gitlab-token",
        "ROCKET_DEFAULT_MODEL": "x",
    }
    log_environment_notices(_resolved(tmp_path / "used", file, settings)["backend"])
    said = caplog.text
    assert "GOOGLE_ALLOWED_DOMAIN" in said and "GITLAB_TOKEN" in said
    assert "ROCKET_DEFAULT_MODEL" in said and "MAJORDOME_" in said
    assert "invented" not in said


def test_a_server_still_starts_with_developer_sign_in_left_in_its_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Up to 0.20 these lines did nothing there; the API refuses to start in production with them."""
    left = dict.fromkeys(("DEV_AUTH_BYPASS", "MAJORDOME_DEV_LOGIN", "ALLOW_DEV_LOGIN"), "true")
    api = _resolved(tmp_path / "stack", "docker-compose.prod.yml", left)["backend"]
    for name in ("ENVIRONMENT", "DATABASE_URL", "SESSION_SECRET", "ENCRYPTION_MASTER_KEY", *left):
        monkeypatch.setenv(name, api[name])
    assert production_config_problems() == []


def test_a_setting_left_empty_in_the_env_file_is_the_default() -> None:
    """The .env template lists settings without a value; the API then starts as without them."""
    names = _settings_the_api_reads() | IGNORED_BY_COMPOSE_0_20
    blank = dict.fromkeys(names - {"HOME", "ENVIRONMENT"}, "")
    program = (
        "import os\n"
        "from api.main import app\n"
        "from fastapi.testclient import TestClient\n"
        "from api.routers.terminal import _idle_limit_seconds\n"
        "from api.services.terminal_shells import reconnect_seconds\n"
        "from sandbox_driver.docker_driver import DockerSandboxDriver\n"
        "from unittest.mock import MagicMock\n"
        "assert _idle_limit_seconds() and reconnect_seconds()\n"
        "assert DockerSandboxDriver(client=MagicMock()).inactivity_pause_seconds\n"
        "with TestClient(app) as client:\n"
        "    assert client.get('/v1/ready').status_code == 200\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program],
        cwd=check_docs.ROOT,
        env=os.environ
        | blank
        | {
            "ENVIRONMENT": "development",
            "DEFAULT_SANDBOX_DRIVER": "fake",
            "PYTHONPATH": f"{check_docs.ROOT}/apps/api/src:{check_docs.ROOT}",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-3000:]


def _runners_of_the_documentation() -> str:
    page = (check_docs.DOC / "administer" / "security.md").read_text()
    return page.split("```yaml\n# docker-compose.runners.yml", 1)[1].split("```", 1)[0]


@pytest.mark.parametrize("file", FILES)
def test_programs_of_the_mcp_runner_cannot_reach_the_database(tmp_path: Path, file: str) -> None:
    more = {"docker-compose.runners.yml": "#" + _runners_of_the_documentation()}
    documented = file == "docker-compose.prod.yml"
    settings = {"MCP_RUNNER_TOKEN_GLOBEX": "invented-other-runner-token"}
    stack = _stack(tmp_path / "stack", file, settings, more if documented else None)
    networks = {name: set(service.get("networks") or {}) for name, service in stack.items()}

    runners = [name for name in networks if name.startswith("mcp-runner")]
    assert len(runners) == (2 if documented else 1)
    for runner in runners:
        assert not networks[runner] & networks["postgres"]
        assert networks[runner] & networks["backend"]
    if documented:
        assert not networks[runners[0]] & networks[runners[1]], "one organization's from another's"
    assert networks["postgres"] & networks["backend"] and networks["gateway"] & networks["frontend"]


@pytest.mark.parametrize("file", FILES)
def test_limits_can_be_lifted_from_the_env_file(tmp_path: Path, file: str) -> None:
    usual = _stack(tmp_path / "usual", file, {})
    assert all("max-size" in usual[name]["logging"]["options"] for name in ("backend", "postgres"))
    assert int(usual["backend"]["mem_limit"]) > 0

    lifted = {
        "MAJORDOME_STOP_GRACE_PERIOD": "2h",
        "MAJORDOME_BACKEND_MEMORY_LIMIT": "0",
        "MCP_RUNNER_MEMORY_LIMIT": "0",
        "MAJORDOME_LOG_MAX_SIZE": "1000g",
    }
    stack = _stack(tmp_path / "lifted", file, lifted)
    assert stack["backend"]["stop_grace_period"] == "2h0m0s"
    assert not int(stack["backend"].get("mem_limit") or 0)
    assert not int(stack["mcp-runner"].get("mem_limit") or 0)
    assert stack["backend"]["logging"]["options"]["max-size"] == "1000g"
