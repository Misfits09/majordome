"""On a real Docker, a runner's containers: limited, made again when what they are made of
changed, given the member's Codex login only when asked, stopped when idle, removed with their
session."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from majordome_runner import credentials, hosts
from majordome_runner.agent import Job

# Any image with ``sh``, ``sleep``, ``find`` and ``flock``.
IMAGE = os.getenv("MAJORDOME_DOCKER_TOOLS_IMAGE", "python:3.12-slim")
pytestmark = pytest.mark.skipif(
    not shutil.which("docker")
    or subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0,
    reason=f"needs Docker and {IMAGE}",
)


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True).stdout.strip()


@pytest.fixture
async def machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[hosts.ContainerHost, str]]:
    home = tmp_path / "runner-home"
    monkeypatch.setattr(credentials, "HOME", home)
    monkeypatch.setattr(hosts, "HOME", home)
    login = tmp_path / "codex"
    login.mkdir()
    (login / "auth.json").write_text('{"tokens": "invented"}')
    monkeypatch.setenv("CODEX_HOME", str(login))
    # A tools image of this run, so no volume of another is touched.
    tools = f"majordome-test-runner-tools-{uuid.uuid4().hex[:8]}:1"
    builder = _docker(
        "create", IMAGE, "sh", "-c", "mkdir -p /opt/majordome-harness/bin"
    )  # fmt: skip
    _docker("start", "-a", builder)
    _docker("commit", "-c", 'CMD ["sh"]', builder, tools)
    _docker("rm", "-f", builder)
    host = hosts.ContainerHost("docker", IMAGE, tools)
    session = f"test-{uuid.uuid4().hex[:8]}"
    yield host, session
    _docker("rm", "-f", host.name(session))
    volume = "majordome-harness-tools-2-" + (await host._image_id(tools))[:32]
    _docker("volume", "rm", "-f", volume)
    _docker("rmi", "-f", tools)


def _until_docker_sees_it_gone(path: Path) -> None:
    """A Docker in a virtual machine takes a moment to see that a file was removed."""
    check = ["run", "--rm", "-v", f"{path.parent}:/seen", IMAGE, "test", "!", "-e"]
    for _ in range(30):
        if subprocess.run(["docker", *check, f"/seen/{path.name}"]).returncode == 0:
            return
        time.sleep(0.5)
    raise AssertionError(f"Docker still sees {path}")


def _inspect(name: str) -> dict[str, object]:
    found = json.loads(_docker("inspect", name) or "[]")
    return dict(found[0]) if found else {}


async def test_a_sessions_container_follows_what_it_is_made_of(
    machine: tuple[hosts.ContainerHost, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    host, session = machine
    name = host.name(session)
    await host.prepare(session)
    first = _inspect(name)
    limits = first["HostConfig"]
    assert isinstance(limits, dict)
    assert limits["SecurityOpt"] == ["no-new-privileges"]
    assert limits["PidsLimit"] == 1024 and limits["Memory"] == 8 * 1024**3
    assert hosts.CONTAINER_CODEX_LOGIN not in json.dumps(first["Mounts"])

    await host.prepare(session)
    assert _inspect(name)["Id"] == first["Id"]

    monkeypatch.setenv("MAJORDOME_RUNNER_MEMORY", "1g")
    await host.prepare(session)
    second = _inspect(name)
    assert second["Id"] != first["Id"]
    assert isinstance(second["HostConfig"], dict) and second["HostConfig"]["Memory"] == 1024**3


async def test_a_container_reaches_only_its_own_sessions_folder(
    machine: tuple[hosts.ContainerHost, str], tmp_path: Path
) -> None:
    host, session = machine
    private = tmp_path / "private"
    private.write_text("the member's file")
    await host.write_file("another", "/workspace/secret", "of another session", False)
    await host.prepare(session)

    workspace = hosts.session_dir(session) / "workspace"
    mounts = _inspect(host.name(session))["Mounts"]
    assert isinstance(mounts, list)
    assert {m["Destination"] for m in mounts} == {hosts.SANDBOX_WORKSPACE, hosts.SANDBOX_TOOLS}
    assert [m["Source"] for m in mounts if m["Type"] == "bind"] == [str(workspace)]

    # The agent plants a link in its folder; what the platform writes next replaces it.
    planted = await host.exec(session, f"ln -s {private} /workspace/note", "/workspace", 30)
    assert planted["exit_code"] == 0, planted["stderr"]
    seen = await host.exec(
        session, "cat /workspace/note /workspace/../another/workspace/secret", "/workspace", 30
    )
    assert seen["exit_code"] != 0 and seen["stdout"] == ""
    await host.write_file(session, "/workspace/note", "from the platform", False)
    assert private.read_text() == "the member's file"
    assert (workspace / "note").read_text() == "from the platform"


async def test_codex_in_a_container_signs_in_with_the_members_login(
    machine: tuple[hosts.ContainerHost, str],
) -> None:
    host, session = machine
    await host.prepare(session, login="codex")
    home = "/workspace/.majordome/harness/codex"
    start = {
        "t": "start",
        "argv": ["/opt/majordome-harness/bin/codex"],
        "env": {"CODEX_HOME": home},
    }
    Job(None, session, host)._transform(json.dumps(start).encode())  # type: ignore[arg-type]

    read = await host.exec(session, f"cat {home}/auth.json", "/workspace", 30)
    assert read["stdout"] == '{"tokens": "invented"}'
    # Codex renews its tokens in place: the member's own file has to get them.
    await host.exec(session, f"printf renewed > {home}/auth.json", "/workspace", 30)
    assert credentials.codex_login().read_text() == "renewed"


async def test_a_deleted_session_is_removed_after_the_member_signed_codex_out(
    machine: tuple[hosts.ContainerHost, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    host, session = machine
    name = host.name(session)
    await host.prepare(session, login="codex")
    await host.exec(session, "echo kept > work", "/workspace", 30)
    monkeypatch.setenv("MAJORDOME_RUNNER_IDLE_MINUTES", "0.0001")
    await host.stop_idle(set())

    login = credentials.codex_login()
    login.unlink()
    await asyncio.to_thread(_until_docker_sees_it_gone, login)
    await host.forget(session)

    assert _inspect(name) == {}
    assert not hosts.session_dir(session).exists()
    # Nothing stands where the next ``codex login`` writes.
    assert not login.exists()


async def test_idle_containers_stop_and_a_deleted_sessions_is_removed(
    machine: tuple[hosts.ContainerHost, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    host, session = machine
    name = host.name(session)
    await host.prepare(session)
    await host.exec(session, "mkdir -p sub && echo kept > sub/work", "/workspace", 30)

    await host.stop_idle(set())
    assert _docker("inspect", "-f", "{{.State.Running}}", name) == "true"
    monkeypatch.setenv("MAJORDOME_RUNNER_IDLE_MINUTES", "0.0001")
    await host.stop_idle({session})
    assert _docker("inspect", "-f", "{{.State.Running}}", name) == "true"
    await host.stop_idle(set())
    assert _docker("inspect", "-f", "{{.State.Running}}", name) == "false"
    await host.prepare(session)
    assert (await host.exec(session, "cat sub/work", "/workspace", 30))["stdout"] == "kept\n"

    await host.forget(session)
    assert _inspect(name) == {}
    assert not hosts.session_dir(session).exists()
