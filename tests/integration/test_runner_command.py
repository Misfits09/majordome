"""``majordome-runner`` as a member runs it: the installed command, against the real routes."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from api.services.harness.runners import create_runner, revoke_runner

from tests.integration.test_runner_connection import (  # noqa: F401 (fixtures)
    _ECHO,
    _line,
    _session,
    _until,
    hub,
    platform,
)

COMMAND = str(Path(sys.executable).with_name("majordome-runner"))


def _environment(home: Path, **extra: str) -> dict[str, str]:
    kept = {k: v for k, v in os.environ.items() if not k.startswith("MAJORDOME_RUNNER")}
    return {**kept, "MAJORDOME_RUNNER_HOME": str(home), **extra}


def _run(home: Path, *args: str, typed: str = "", **extra: str) -> subprocess.CompletedProcess[str]:
    # In a session of its own there is no terminal, so the hidden prompt reads what is piped.
    return subprocess.run(
        [COMMAND, *args],
        input=typed,
        env=_environment(home, **extra),
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
    )


@pytest.fixture
async def connected(platform: SimpleNamespace, tmp_path: Path) -> AsyncIterator[SimpleNamespace]:  # noqa: F811
    """A native runner started by the command, its token in the environment."""
    org = "runner_command"
    info, token = await create_runner(None, org, "u1", "laptop")
    process = await asyncio.create_subprocess_exec(
        COMMAND, "connect", "--url", platform.url, "--native",
        env=_environment(tmp_path / "home", MAJORDOME_RUNNER_TOKEN=token),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip
    try:
        await _until(lambda: platform.hub.host_for(info.id), 30)
        yield SimpleNamespace(process=process, info=info, org=org, home=tmp_path / "home")
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def test_a_member_connects_runs_a_job_and_is_told_when_the_runner_is_removed(
    platform: SimpleNamespace,  # noqa: F811
    connected: SimpleNamespace,
) -> None:
    await _session(platform, connected.org, "session_command")
    host = platform.hub.host_for(connected.info.id)
    await host.prepare("session_command")
    channel = await host.open("session_command", [sys.executable, "-c", _ECHO], {}, "/workspace")
    assert (await _line(channel)).startswith("pid ")
    await channel.write(b"hello\n")
    assert await _line(channel) == "1 hello"
    assert (connected.home / "sessions" / "session_command" / "workspace").is_dir()

    await revoke_runner(None, connected.org, "u1", connected.info.id)
    platform.hub.remove(connected.info.id)

    said, _ = await asyncio.wait_for(connected.process.communicate(), 20)
    assert connected.process.returncode == 1
    assert "an agent's commands run on this machine with your permissions" in said.decode()
    assert "wrong, or the runner was removed" in said.decode()


def test_a_sign_in_is_kept_for_the_member_alone(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stored = home / "credentials.json"
    stored.write_text('{"other": "invented-kept"}')
    stored.chmod(0o644)

    # The file is never readable by others, not even while it is written.
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; os.umask(0); os.chmod = lambda *a, **k: None\n"
            "from majordome_runner.cli import main; raise SystemExit(main(['login', 'claude']))",
        ],
        input="  invented-claude-token \n",
        env=_environment(home),
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
    )

    assert done.returncode == 0, done.stderr
    assert "invented-claude-token" not in done.stdout + done.stderr
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    assert stored.read_text() == '{"other": "invented-kept", "claude": "invented-claude-token"}'
    assert [p.name for p in home.iterdir()] == ["credentials.json"]


def test_what_is_missing_is_said_before_anything_runs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    empty = _run(home, "login", "claude", typed="\n")
    assert (empty.returncode, empty.stderr.splitlines()[-1]) == (1, "No token given.")
    assert not (home / "credentials.json").exists()

    url = ("connect", "--url", "http://127.0.0.1:9")
    no_token = _run(home, *url)
    assert no_token.returncode == 1 and "Give the runner token" in no_token.stderr

    # Without a container engine it never falls back to running on the machine itself.
    alone = tmp_path / "bin"
    alone.mkdir()
    no_engine = _run(home, *url, "--token", "invented", PATH=str(alone))
    assert no_engine.returncode == 1 and "Docker or Podman is needed" in no_engine.stderr
    assert shutil.which("docker", path=str(alone)) is None
