"""A member's runner and the platform over a real WebSocket: what a dropped, moved, refused or
replaced connection does to the runner, its jobs and what the platform believes of it."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
import websockets
from api.routers import harness as harness_routes
from api.services.harness import runner_hub
from api.services.harness.admission import admit, choose_host
from api.services.harness.runners import (
    create_runner,
    member_runners,
    record_presence,
    revoke_runner,
)
from api.store import InMemorySessionStore
from fastapi import FastAPI
from majordome_runner import agent, credentials, hosts
from majordome_runner import supervisor as supervisor_module
from majordome_runner.agent import Runner

from specifications.interfaces.harness import HarnessSpec, HarnessUnavailableError
from specifications.interfaces.session import SessionRecord

# A job that says which process it is, then answers every line with a count.
_ECHO = (
    "import os, sys\n"
    "print('pid', os.getpid(), flush=True)\n"
    "for count, line in enumerate(sys.stdin, 1):\n"
    "    print(count, line.strip(), flush=True)\n"
)


@pytest.fixture(autouse=True)
def runner_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "runner-home"
    monkeypatch.setattr(credentials, "HOME", home)
    monkeypatch.setattr(credentials, "_FILE", home / "credentials.json")
    monkeypatch.setattr(hosts, "HOME", home)
    return home


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> runner_hub.RunnerHub:
    fresh = runner_hub.RunnerHub()
    monkeypatch.setattr(harness_routes, "RUNNER_HUB", fresh)
    monkeypatch.setattr("api.services.harness.runner_host.RUNNER_HUB", fresh)
    monkeypatch.setattr(harness_routes, "isolation_problem", _no_problem)
    return fresh


async def _no_problem(*_: object) -> None:
    return None


@pytest.fixture
async def platform(hub: runner_hub.RunnerHub) -> AsyncIterator[SimpleNamespace]:
    app = FastAPI()
    app.include_router(harness_routes.router)
    app.state.db_manager = None
    app.state.session_store = InMemorySessionStore()
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning", lifespan="off"))
    serving = asyncio.ensure_future(server.serve())
    await _until(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}", store=app.state.session_store, hub=hub)
    server.should_exit = True
    server.force_exit = True
    await serving


async def _until(ready: Callable[[], Any], seconds: float = 8.0) -> Any:
    for _ in range(int(seconds / 0.02)):
        if found := ready():
            return found
        await asyncio.sleep(0.02)
    raise AssertionError("Timed out")


async def _connected(platform: SimpleNamespace, org: str) -> tuple[Runner, Any, asyncio.Task[bool]]:
    info, token = await create_runner(None, org, "u1", "laptop")
    runner = Runner(platform.url, token, hosts.NativeHost(Path("/nowhere")))
    running = asyncio.ensure_future(runner.run_forever())
    await _until(lambda: platform.hub.host_for(info.id))
    return runner, info, running


async def _session(platform: SimpleNamespace, org: str, session_id: str) -> None:
    """A session the platform holds: the runner removes what it keeps of any other."""
    await platform.store.create_session(
        SessionRecord(session_id=session_id, tenant_org_id=org, tenant_user_id="u1", title="t")
    )


async def _line(channel: Any) -> str:
    while True:
        stream, data = await asyncio.wait_for(channel.read(), 8)
        if stream != "stderr":
            return str(data.decode().strip())


def _drop(runner: Runner) -> None:
    """The network goes away under the runner's socket, with no close frame."""
    runner._ws.transport.abort()


async def _stop(running: asyncio.Task[bool]) -> None:
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)


async def test_a_running_job_goes_on_after_the_connection_drops(
    platform: SimpleNamespace,
) -> None:
    await _session(platform, "runner_resume", "session_resume")
    runner, info, running = await _connected(platform, "runner_resume")
    host = platform.hub.host_for(info.id)
    await host.prepare("session_resume")
    channel = await host.open("session_resume", [sys.executable, "-c", _ECHO], {}, "/workspace")
    pid = await _line(channel)
    await channel.write(b"before\n")
    assert await _line(channel) == "1 before"

    _drop(runner)
    await _until(lambda: platform.hub.host_for(info.id) is None)
    # Written while nobody is connected: it must reach the same program, once.
    await channel.write(b"while away\n")
    assert await _line(channel) == "2 while away"
    await channel.write(b"after\n")
    assert await _line(channel) == "3 after"
    assert [job.process.pid for job in runner.jobs.values()] == [int(pid.split()[1])]
    await _stop(running)


async def test_a_runner_that_does_not_come_back_ends_its_jobs_on_both_sides(
    platform: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner_hub, "RESUME_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(agent, "RESUME_GRACE_SECONDS", 0.3)
    await _session(platform, "runner_gone", "session_gone")
    runner, info, running = await _connected(platform, "runner_gone")
    host = platform.hub.host_for(info.id)
    await host.prepare("session_gone")
    channel = await host.open("session_gone", [sys.executable, "-c", _ECHO], {}, "/workspace")
    await _line(channel)
    process = next(iter(runner.jobs.values())).process

    async def unreachable(*_: object, **__: object) -> None:
        raise OSError("no network")

    monkeypatch.setattr(runner, "run_once", unreachable)
    _drop(runner)

    ended = [await asyncio.wait_for(channel.read(), 8) for _ in range(2)]
    assert ended == [("stderr", b"The runner disconnected."), ("", b"")]
    await asyncio.wait_for(process.wait(), 8)
    await _stop(running)


async def test_a_connection_lost_while_resending_still_ends_the_jobs_in_time(
    platform: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Longer than the first retry, so the new connection arrives while the job still runs.
    monkeypatch.setattr(agent, "RESUME_GRACE_SECONDS", 3.0)
    monkeypatch.setattr(agent, "STOP_SECONDS", 0.5)
    await _session(platform, "runner_midway", "session_midway")
    runner, info, running = await _connected(platform, "runner_midway")
    host = platform.hub.host_for(info.id)
    await host.prepare("session_midway")
    ticking = "import time\nwhile True:\n    print('tick', flush=True); time.sleep(0.05)"
    channel = await host.open("session_midway", [sys.executable, "-c", ticking], {}, "/workspace")
    await _line(channel)
    process = next(iter(runner.jobs.values())).process
    take_over = runner._take_over

    resent: list[str] = []

    async def unreachable() -> None:
        raise OSError("no network")

    async def lost_while_resending(ws: Any, welcome: dict[str, Any]) -> None:
        async def broken(data: str) -> None:
            resent.append(data)
            raise websockets.ConnectionClosedError(None, None)

        monkeypatch.setattr(runner, "run_once", unreachable)
        monkeypatch.setattr(ws, "send", broken)
        await take_over(ws, welcome)

    monkeypatch.setattr(runner, "_take_over", lost_while_resending)
    _drop(runner)

    await asyncio.wait_for(process.wait(), 12)
    assert resent and not runner.jobs
    await _stop(running)


async def test_a_refused_token_ends_the_runner_with_the_reason(
    platform: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    _, token = await create_runner(None, "runner_refused", "u1", "laptop")
    wrong = Runner(platform.url, token[:-4] + "0000", hosts.NativeHost(Path("/nowhere")))

    assert await asyncio.wait_for(wrong.run_forever(), 5) is False
    assert "wrong, or the runner was removed" in caplog.text


async def test_a_runner_removed_while_connected_stops(
    platform: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    _, info, running = await _connected(platform, "runner_revoked")
    await revoke_runner(None, "runner_revoked", "u1", info.id)
    platform.hub.remove(info.id)

    assert await asyncio.wait_for(running, 8) is False
    assert "wrong, or the runner was removed" in caplog.text


async def test_a_runner_that_moved_to_another_replica_stays_online(
    platform: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = "runner_moved"
    _, token = await create_runner(None, org, "u1", "laptop")
    address = platform.url.replace("http", "ws") + "/v1/runners/connect"

    # Each replica has its own hub and name.
    hubs = {name: runner_hub.RunnerHub() for name in ("replica-a", "replica-b")}

    def act_as(replica: str) -> None:
        monkeypatch.setattr(harness_routes.socket, "gethostname", lambda: replica)
        monkeypatch.setattr(harness_routes, "RUNNER_HUB", hubs[replica])

    async def connect(replica: str) -> Any:
        act_as(replica)
        socket = await websockets.connect(address)
        await socket.send(json.dumps({"op": "hello", "token": token}))
        assert json.loads(await socket.recv())["op"] == "welcome"
        await asyncio.sleep(0.1)
        return socket

    first = await connect("replica-a")
    second = await connect("replica-b")
    act_as("replica-a")
    await first.close()
    await asyncio.sleep(0.3)

    (runner,) = await member_runners(None, org, "u1")
    assert runner.online and runner.connected_replica == "replica-b"
    await second.close()


async def test_a_runner_held_by_another_replica_is_not_chosen(hub: runner_hub.RunnerHub) -> None:
    org = "runner_elsewhere"
    info, _ = await create_runner(None, org, "u1", "laptop")
    await record_presence(None, org, info.id, replica="another-replica")
    session = SessionRecord(session_id="s", tenant_org_id=org, tenant_user_id="u1", title="t")

    preferred = HarnessSpec(kind="claude_code", host="runner_then_sandbox", auth="api_key")
    assert (await choose_host(None, org, "u1", preferred)).host == "sandbox"
    only = HarnessSpec(kind="claude_code", host="runner", auth="api_key")
    with pytest.raises(HarnessUnavailableError, match="another server"):
        await choose_host(None, org, "u1", only)
    native = HarnessSpec(kind="claude_code", host="runner", auth="api_key", fallback="native")
    assert await admit(None, session, "u1", native) is None


async def test_the_runner_removes_only_the_folders_of_deleted_sessions(
    platform: SimpleNamespace, runner_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = "runner_forgets"
    monkeypatch.setattr(agent, "SWEEP_SECONDS", 0.2)
    for session_id in ("session_kept", "session_deleted"):
        await _session(platform, org, session_id)
    runner, info, running = await _connected(platform, org)
    host = platform.hub.host_for(info.id)
    for session_id in ("session_kept", "session_deleted"):
        await host.prepare(session_id)
        await host.write_file(session_id, "/workspace/work.txt", "mine", False)
    channel = await host.open("session_deleted", [sys.executable, "-c", _ECHO], {}, "/workspace")
    await _line(channel)
    # Another deployment's folder, on the same machine: not this platform's to judge.
    hosts.note_session("session_elsewhere", "ws://another.test org/u1")

    await platform.store.delete_session("session_deleted", tenant_org_id=org)

    sessions = runner_home / "sessions"
    await _until(lambda: not (sessions / "session_deleted").exists())
    await asyncio.sleep(0.5)
    assert (sessions / "session_kept" / "workspace" / "work.txt").read_text() == "mine"
    assert (sessions / "session_elsewhere").is_dir()
    assert not runner.jobs
    await _stop(running)


async def test_retries_start_soon_again_after_a_connection_that_lasted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    runner = Runner("http://majordome.test", "rcrun_x.y.z", hosts.NativeHost(Path("/nowhere")))
    lasted = iter([False, False, False, True])
    waited: list[float] = []

    async def drop() -> None:
        if next(lasted, False):
            runner._connected_at = asyncio.get_running_loop().time() - agent.SETTLED_SECONDS
        if len(waited) == 4:
            raise PermissionError("enough")
        raise OSError("network changed")

    async def wait(seconds: float) -> None:
        if seconds != agent.SWEEP_SECONDS:
            waited.append(seconds)
            return
        await asyncio.Event().wait()

    monkeypatch.setattr(runner, "run_once", drop)
    monkeypatch.setattr(agent, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": wait}))

    assert await asyncio.wait_for(runner.run_forever(), 5) is False
    assert waited == [1.0, 2.0, 4.0, 1.0]


@pytest.mark.parametrize("ending", ["stop", signal.SIGTERM, signal.SIGHUP])
async def test_ending_a_job_ends_the_program_its_supervisor_runs(
    ending: str | signal.Signals,
) -> None:
    supervisor = str(Path(supervisor_module.__file__))
    process = await asyncio.create_subprocess_exec(
        sys.executable, supervisor, "serve",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    job = agent.Job(process, "session_end", hosts.NativeHost(Path("/nowhere")))
    # A CLI that works on after its input ends, as one in the middle of a turn does.
    busy = "import os, time\nprint(os.getpid(), flush=True)\ntime.sleep(60)\n"
    await job.feed(
        json.dumps({"t": "start", "argv": [sys.executable, "-c", busy]}).encode() + b"\n"
    )
    assert process.stdout is not None
    frame: dict[str, Any] = {}
    while frame.get("t") != "cli":
        frame = json.loads(await asyncio.wait_for(process.stdout.readline(), 8))
    group = int(frame["data"])
    try:
        if isinstance(ending, str):
            await job.stop()
        else:
            process.send_signal(ending)
            await asyncio.wait_for(process.wait(), 8)
        with pytest.raises(ProcessLookupError):
            os.killpg(group, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)
