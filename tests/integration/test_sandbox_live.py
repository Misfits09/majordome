"""The same sandbox behaviours against a real Docker engine and a real Kubernetes cluster.

Opt-in. ``MAJORDOME_DOCKER_LIVE=1`` runs on the local engine; ``MAJORDOME_K8S_LIVE=1`` with a
``KUBECONFIG`` whose context is ``k3d-*`` runs in a namespace it creates and deletes.
``MAJORDOME_LIVE_IMAGE`` is the sandbox image (imported into the cluster for Kubernetes) and
``MAJORDOME_LIVE_NAME_PREFIX`` starts the name of everything created on Docker.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from agent_core.tools.tier2 import file_read, git_status
from kubernetes_asyncio import client, config
from sandbox_driver import blobs, k8s_driver, k8s_names
from sandbox_driver.docker_driver import SNAPSHOT_VOLUME, DockerSandboxDriver
from sandbox_driver.docker_egress import POLICY_LABEL, proxy_name
from sandbox_driver.exceptions import (
    SandboxError,
    SandboxExecutionError,
    SandboxNotFoundError,
    SandboxStartError,
)
from sandbox_driver.fake_driver import FakeSandboxDriver
from sandbox_driver.file_io import BlobTooLargeError
from sandbox_driver.k8s_driver import K8sSandboxDriver
from sandbox_driver.loopback_http import request_loopback
from sandbox_driver.sandbox_use import SandboxUse, sandbox_use

from specifications.interfaces.sandbox import (
    ResourceLimits,
    SandboxDriverProtocol,
    SandboxStatus,
    WorkspaceSnapshot,
    WorkspaceSpec,
)

IMAGE = os.getenv("MAJORDOME_LIVE_IMAGE", "majordome-sandbox:dev")
PREFIX = os.getenv("MAJORDOME_LIVE_NAME_PREFIX", "majordome-live-")


def _opt_in(variable: str, driver: str) -> Any:
    reason = f"set {variable}=1 to run against a real {driver}"
    return pytest.param(driver, marks=pytest.mark.skipif(os.getenv(variable) != "1", reason=reason))


DRIVERS = [_opt_in("MAJORDOME_DOCKER_LIVE", "docker"), _opt_in("MAJORDOME_K8S_LIVE", "k8s")]
ONLY_DOCKER, ONLY_K8S = DRIVERS[:1], DRIVERS[1:]


class _NamedDockerDriver(DockerSandboxDriver):
    def _get_volume_name(self, session_id: str) -> str:
        return f"{PREFIX}vol-{session_id}"

    def _get_container_name(self, session_id: str) -> str:
        return f"{PREFIX}ctr-{session_id}"

    def _get_gate_name(self, session_id: str) -> str:
        return f"{PREFIX}net-{session_id}"


@dataclass
class Live:
    kind: str
    driver: Any
    created: list[str]
    namespace: str = ""

    def spec(self, **extra: Any) -> WorkspaceSpec:
        session_id = f"{PREFIX}{uuid.uuid4().hex[:8]}"
        self.created.append(session_id)
        base = WorkspaceSpec(
            session_id,
            "org",
            "user",
            container_image=IMAGE,
            require_non_root=True,
            resources=ResourceLimits(cpu_cores=1.0, memory_limit="512Mi", disk_size="1Gi"),
        )
        return replace(base, **extra)

    async def started(self, **extra: Any) -> str:
        spec = self.spec(**extra)
        await self.driver.ensure_workspace(spec)
        await self.driver.start_sandbox(spec.session_id)
        return spec.session_id

    async def sh(self, session_id: str, command: str, seconds: int = 60) -> str:
        result = await self.driver.exec_command(session_id, command, timeout_seconds=seconds)
        assert result.exit_code == 0, (command[:200], result.stderr[-2000:])
        return str(result.stdout)


@pytest_asyncio.fixture(params=DRIVERS)
async def live(request: pytest.FixtureRequest) -> AsyncIterator[Live]:
    created: list[str] = []
    if request.param == "fake":
        # The conformance suite holds the fake to what it asks of the real drivers.
        yield Live("fake", FakeSandboxDriver(), created)
        return
    if request.param == "docker":
        driver: SandboxDriverProtocol = _NamedDockerDriver(default_image=IMAGE)
        target = Live("docker", driver, created)
        try:
            yield target
        finally:
            for session_id in created:
                await driver.destroy_workspace(session_id)
        return
    _, active = config.list_kube_config_contexts()
    assert active["name"].startswith("k3d-"), f"refusing to run against context {active['name']}"
    await config.load_kube_config()
    namespace = f"majordome-live-{uuid.uuid4().hex[:6]}"
    api = client.CoreV1Api()
    await api.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=namespace)))
    try:
        yield Live("k8s", K8sSandboxDriver(namespace=namespace), created, namespace)
    finally:
        await api.delete_namespace(namespace)
        await api.api_client.close()


async def _eventually(check: Callable[[], Awaitable[bool]], seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while not await check():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.5)
    return True


async def test_binary_files_and_long_commands_arrive_whole(live: Live) -> None:
    session = await live.started()
    for size in (49_000, 50_000, 200_000, 3_000_000):
        data = os.urandom(size)
        await blobs.write_bytes(live.driver, session, f"/workspace/in/{size}.bin", data)
        digest = await live.sh(session, f"sha256sum in/{size}.bin")
        assert digest.split()[0] == hashlib.sha256(data).hexdigest(), size
        assert await blobs.read_bytes(live.driver, session, f"/workspace/in/{size}.bin") == data

    heredoc = "cat > long.txt <<'END'\n" + "x" * 140_000 + "\nEND\nwc -c < long.txt"
    assert (await live.sh(session, heredoc)).strip() == "140001"


async def test_file_tools_keep_links_and_folders_and_have_no_extra_rights(live: Live) -> None:
    session = await live.started()
    driver = live.driver
    await live.sh(
        session,
        "echo one > real.txt && ln -s real.txt link.txt && mkdir d && echo k > d/keep "
        "&& echo f > file && echo ro > locked && chmod 444 locked "
        "&& printf '#!/bin/sh\\n' > run.sh && chmod 750 run.sh",
    )

    await driver.write_file(session, "link.txt", "two\n")
    assert await driver.read_file(session, "link.txt") == "two\n"
    assert await live.sh(session, "test -L link.txt && cat real.txt") == "two\n"
    await driver.write_file(session, "run.sh", "#!/bin/sh\necho 2\n")
    assert (await live.sh(session, "stat -c %a run.sh")).strip() == "750"
    for path in ("d", "file/child", "/etc/profile", "locked", "/usr/local/bin/gh"):
        with pytest.raises(SandboxError):
            await driver.write_file(session, path, "overwritten")
    assert await live.sh(session, "cat d/keep file locked") == "k\nf\nro\n"
    assert "overwritten" not in await live.sh(session, "cat /etc/profile")
    with pytest.raises((SandboxError, FileNotFoundError)):
        await driver.read_file(session, "d")


async def test_output_keeps_its_characters_and_its_status(live: Live) -> None:
    session = await live.started()
    printed = await live.sh(session, "python3 -c \"print('é' * 300000, end='')\"")
    assert printed.count("\ufffd") == 0
    assert set(printed) == {"é"}
    assert len(printed) == 300_000
    failed = await live.driver.exec_command(session, "cd /nowhere-at-all && true")
    assert failed.exit_code != 0


async def test_a_server_left_in_the_background_does_not_hold_the_call(live: Live) -> None:
    session = await live.started()
    began = time.monotonic()
    result = await live.driver.exec_command(
        session, "python3 -m http.server 8765 & sleep 1; echo started", timeout_seconds=40
    )
    assert time.monotonic() - began < 15
    assert result.exit_code == 0 and "started" in result.stdout, result
    # The server still answers, although what it logs is no longer read.
    for _ in range(3):
        got = await live.sh(session, "curl -s -m 5 -o /dev/null -w '%{http_code}' 127.0.0.1:8765")
        assert got == "200"


async def test_a_background_process_that_never_stops_printing_blocks_no_later_command(
    live: Live,
) -> None:
    for command in ("yes & echo done", "yes >&2 & echo done", "yes & echo done; exit 0"):
        session = await live.started()
        result = await live.driver.exec_command(session, command, timeout_seconds=20)
        assert result.exit_code == 0 and "still running" in result.stderr
        for word in ("one", "two"):
            began = time.monotonic()
            assert await live.sh(session, f"echo {word}", 20) == f"{word}\n"
            assert time.monotonic() - began < 10
        await live.driver.destroy_workspace(session)


async def test_what_ends_by_itself_soon_after_the_command_is_not_said_to_run(live: Live) -> None:
    session = await live.started()
    result = await live.driver.exec_command(session, "(sleep 0.3; echo late) & echo now")
    assert result.stdout == "now\nlate\n" and result.stderr == ""


_LENGTH_SERVER = """
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        size = len(self.rfile.read(int(self.headers['Content-Length'])))
        self.send_response(200); self.end_headers(); self.wfile.write(str(size).encode())
HTTPServer(('127.0.0.1', 8766), H).serve_forever()
"""


async def test_a_preview_forwards_a_body_up_to_its_limit(live: Live) -> None:
    session = await live.started()
    await live.driver.write_file(session, "len.py", _LENGTH_SERVER)
    await live.sh(session, "python3 len.py > /tmp/len.log 2>&1 & sleep 1")
    for size in (40_000, 60_000, 65_536):
        response = await request_loopback(
            live.driver, session, 8766, "/", method="POST", body=b"a" * size
        )
        assert response.body == str(size).encode()


async def test_odd_names_and_many_files_do_not_hide_a_folder(live: Live) -> None:
    session = await live.started()
    await live.sh(
        session,
        "mkdir odd many && touch \"odd/$(printf 'two\\nlines')\" odd/plain "
        "&& cd many && seq 1 12000 | xargs touch",
        seconds=120,
    )
    await live.sh(
        session,
        "(while :; do touch odd/tmp$$; rm -f odd/tmp$$; done > /dev/null 2>&1 &) ",
    )
    for _ in range(5):
        names = {entry.path for entry in await live.driver.list_files(session, "odd", 1)}
        assert {"/workspace/odd/plain", "/workspace/odd/two\nlines"} <= names
    assert len(await live.driver.list_files(session, "many", 1)) == 10_000


async def _running(live: Live, session: str, marker: str) -> bool:
    found = await live.driver.exec_command(session, f"pgrep -f 'sleep {marker}[0]' || true")
    return bool(found.stdout.strip())


async def test_closing_a_terminal_or_a_process_ends_what_ran_in_it(live: Live) -> None:
    session = await live.started()
    pty = await live.driver.open_pty(session, 80, 24)
    await pty.write(b"sleep 7770 & nohup sleep 8880 >/dev/null 2>&1 & sleep 9990\n")
    process = await live.driver.open_process(
        session, ["sh", "-c", "sh -c 'setsid sleep 4440 &'; setsid -w sleep 5550"]
    )

    for marker in ("777", "888", "999", "444", "555"):
        assert await _eventually(lambda m=marker: _running(live, session, m)), marker
    await pty.close()
    await process.close()

    for marker in ("777", "888", "999", "555"):

        async def gone(m: str = marker) -> bool:
            return not await _running(live, session, m)

        assert await _eventually(gone), marker
    assert await _running(live, session, "444"), "a server that detached itself stays"


async def test_a_terminal_is_busy_only_while_something_runs_in_it(live: Live) -> None:
    session = await live.started()
    pty = await live.driver.open_pty(session, 80, 24)

    async def busy() -> bool:
        return await pty.busy()

    async def waiting() -> bool:
        return not await pty.busy()

    assert await _eventually(waiting), "a shell at its prompt"
    for command in (b"sleep 7770\n", b"sleep 7770 &\n", b"sh -c 'while :; do :; done'\n"):
        await pty.write(command)
        assert await _eventually(busy), command
        await live.sh(session, "pkill -f '[s]leep 7770|[w]hile :' || true")
        assert await _eventually(waiting), command
    await pty.write(b"while [ ! -e stop ]; do :; done\n")
    assert await _eventually(busy), "a loop in the shell itself"
    assert await pty.busy()
    await live.sh(session, "touch stop")
    assert await _eventually(waiting)
    await pty.write(b"setsid sleep 4440\n")
    assert await _eventually(lambda: _running(live, session, "444"))
    before = live.driver._last_activity[session]
    assert not await pty.busy(), "it outlives the terminal"
    assert live.driver._last_activity[session] == before, "looking is no use of the sandbox"
    await pty.close()


@pytest.mark.parametrize("as_root", ["false", "true"])
async def test_a_range_of_a_file_too_large_to_read_whole(
    live: Live, monkeypatch: pytest.MonkeyPatch, as_root: str
) -> None:
    monkeypatch.setenv("SANDBOX_FILE_TOOLS_AS_ROOT", as_root)
    session = await live.started()
    await live.sh(session, "seq -f 'line %.0f of a long log' 1 1500000 > big.log")
    driver = live.driver
    with pytest.raises(BlobTooLargeError):
        await driver.read_file(session, "big.log")

    assert await driver.read_file(session, "big.log", 1, 2) == (
        "line 1 of a long log\nline 2 of a long log\n"
    )
    assert await driver.read_file(session, "big.log", 1_499_999) == (
        "line 1499999 of a long log\nline 1500000 of a long log\n"
    )
    middle = await driver.read_file(session, "big.log", 700_001, 740_000)
    assert middle == "".join(f"line {n} of a long log\n" for n in range(700_001, 740_001))
    assert await driver.read_file(session, "big.log", 1_500_001, 1_500_009) == ""

    text = await file_read(driver, session, "big.log", 900_000, 900_001)
    assert "900000\tline 900000 of a long log\n" in text
    assert "start_line=900002 to continue" in text


async def test_git_works_in_a_repository_at_the_workspace_itself(live: Live) -> None:
    session = await live.started()
    await live.sh(session, "git init -q && echo x > uncommitted.txt")

    status = await git_status(live.driver, session)

    assert "uncommitted.txt" in status, status
    await live.sh(
        session,
        "git add -A && git -c user.name=t -c user.email=t@example.invalid commit -qm one",
    )


# Without the group's permissions: Kubernetes gives it all of the user's (``fsGroup``) each time a
# new pod mounts a volume, the source's and the copy's not at the same moment.
_TREE = (
    "find . -path ./.git/index -prune -o -type f -exec sha256sum {} + | sort; "
    "find . -mindepth 1 -printf '%M %l %p\\n' "
    "| sed -E 's/^(.{4}).{3}/\\1---/' | sort"
)


async def test_a_copy_of_a_workspace_has_everything_and_leaves_the_source(live: Live) -> None:
    source = await live.started()
    await live.sh(
        source,
        "git init -q && head -c 300000 /dev/urandom > blob.bin && mkdir -p s/t && echo hi > s/t/f "
        "&& ln -s s/t/f link && printf '#!/bin/sh\\n' > run && chmod 755 run "
        "&& echo secret > private && chmod 600 private && git add -A "
        "&& git -c user.name=t -c user.email=t@example.invalid commit -qm one",
    )
    child = live.spec()

    copied = await live.driver.copy_workspace(source, child)
    await live.driver.start_sandbox(child.session_id)

    assert copied.is_repository and copied.files > 4, copied
    assert await live.sh(child.session_id, _TREE) == await live.sh(source, _TREE)
    assert "one" in await live.sh(child.session_id, "git log --oneline")
    await live.sh(child.session_id, "echo changed > s/t/f && touch new")
    assert await live.sh(source, "cat s/t/f; ls new 2>/dev/null || true") == "hi\n"


_CHURN = """
mkdir -p files cache && cd files && i=0
while [ $i -lt 1500 ]; do echo $i > $i; i=$((i+1)); done; cd ../cache
(while :; do for k in 1 2 3 4 5 6 7 8 9; do echo x > t$k; mkdir s$k; echo y > s$k/f; done
 rm -rf t* s*; done) >/dev/null 2>&1 &
cd .. && (while :; do for k in 1 2 3 4; do echo data > .t$k; mv .t$k saved$k; done
 head -c 2000000 /dev/zero > log; : > log; done) >/dev/null 2>&1 &
"""


async def test_a_workspace_is_copied_whole_while_its_files_come_and_go(live: Live) -> None:
    """A fork or a subagent starts while the parent's tests or watchers write."""
    source = await live.started()
    await live.sh(source, _CHURN)

    for _ in range(5):
        child = live.spec()
        await live.driver.copy_workspace(source, child)
        await live.driver.start_sandbox(child.session_id)
        listed = await live.sh(child.session_id, "ls files | wc -l; cat saved*")
        assert listed.split() == ["1500", *["data"] * 4]
        await live.driver.destroy_workspace(child.session_id)

    if live.kind == "docker":
        for _ in range(5):
            snapshot = await live.driver.snapshot_workspace(source, "in use")
            await live.driver.delete_snapshot(snapshot)


async def test_sessions_whose_long_ids_start_alike_share_nothing(live: Live) -> None:
    one, other = (
        live.spec(session_id=f"{PREFIX}{'long' * 10}"[:51] + f"_{uuid.uuid4().hex[:12]}")
        for _ in range(2)
    )
    live.created += [one.session_id, other.session_id]
    for spec in (one, other):
        await live.driver.ensure_workspace(spec)
        await live.driver.start_sandbox(spec.session_id)
    await live.sh(one.session_id, "echo one > mine")

    assert await live.sh(other.session_id, "ls") == ""
    await live.driver.destroy_workspace(other.session_id)
    assert await live.sh(one.session_id, "cat mine") == "one\n"


@pytest.mark.parametrize("live", ONLY_DOCKER, indirect=True)
async def test_a_restricted_sandbox_gets_its_removed_proxy_back_at_the_next_start(
    live: Live,
) -> None:
    session = await live.started(egress_allowlist=["example.com"])
    engine = live.driver._client
    policy = engine.containers.get(live.driver._get_container_name(session)).labels[POLICY_LABEL]
    fetch = "curl -s -o /dev/null -m 20 -w '%{http_code}' https://example.com || true"
    try:
        assert await live.sh(session, fetch) == "200"
        engine.containers.get(proxy_name(policy)).remove(force=True)
        assert await live.sh(session, fetch) == "000"

        await live.driver.start_sandbox(session)

        assert await live.sh(session, fetch) == "200"
    finally:
        await live.driver.destroy_workspace(session)
        engine.containers.get(proxy_name(policy)).remove(force=True)


@pytest.mark.parametrize("live", ONLY_K8S, indirect=True)
async def test_a_restore_takes_over_from_one_whose_process_died(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await live.started()
    monkeypatch.setattr(K8sSandboxDriver, "_require_snapshot", AsyncMock())
    snapshot = WorkspaceSnapshot("snap_x", session, "x", 0, "none", live.kind, 0)
    dead = K8sSandboxDriver(namespace=live.namespace)
    core_v1, _ = await dead._ensure_clients()
    current = await dead._current_claim(session)
    half_made = dead._restored_claim(session, live.driver._specs[session], current, 1, snapshot)
    await core_v1.create_namespaced_persistent_volume_claim(live.namespace, half_made)
    with monkeypatch.context() as killed:
        killed.setattr(dead, "_delete_pod_quietly", AsyncMock())
        async with dead._volume_pod(
            live.driver._specs[session], [(half_made.metadata.name, False)]
        ):
            pass
    monkeypatch.setattr(k8s_driver, "RESTORE_ABANDONED_SECONDS", 0)

    # ``local-path`` ignores the snapshot: what counts is that the volume could be made again.
    await live.driver.restore_workspace(session, snapshot)

    monkeypatch.undo()
    assert await live.driver._claim_name(session) == half_made.metadata.name
    assert await live.driver._volume_pods(core_v1) == []
    await live.driver.start_sandbox(session)
    assert await live.sh(session, "echo up") == "up\n"


@pytest.mark.parametrize("live", ONLY_K8S, indirect=True)
async def test_a_long_session_of_an_earlier_release_keeps_its_sandbox_and_workspace(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = live.spec(session_id=f"{PREFIX}{'long' * 10}"[:51] + f"_{uuid.uuid4().hex[:12]}")
    session = spec.session_id
    live.created.append(session)
    earlier = K8sSandboxDriver(namespace=live.namespace)
    with monkeypatch.context() as before:
        before.setattr(k8s_driver, "object_name", k8s_names.shortened_name)
        # The annotation did not exist: an empty one is read the same way.
        before.setattr(k8s_driver, "SESSION_ID_ANNOTATION", "majordome.fly/none")
        await earlier.ensure_workspace(spec)
        await earlier.start_sandbox(session)
        await earlier.exec_command(session, "echo precious > work.txt")
        pod = earlier._pod_name(session)

    await live.driver.ensure_workspace(spec)
    await live.driver.start_sandbox(session)
    assert await live.driver._pod_name_of(session) == pod != live.driver._pod_name(session)
    assert await live.sh(session, "cat work.txt") == "precious\n"
    claim = await live.driver._current_claim(session)
    assert k8s_names.annotated_session(claim) == session

    await live.driver.hibernate_sandbox(session)
    await live.driver.start_sandbox(session)
    assert await live.sh(session, "cat work.txt") == "precious\n"
    await live.driver.destroy_workspace(session)
    assert await live.driver._current_claim(session) is None


async def test_a_snapshot_that_cannot_be_used_leaves_the_workspace(live: Live) -> None:
    session = await live.started()
    await live.sh(session, "echo precious > work.txt")
    missing = WorkspaceSnapshot("snap_x", session, "x", 0, f"{session}-none.tgz", live.kind, 0)

    with pytest.raises(SandboxError):
        await live.driver.restore_workspace(session, missing)

    await live.driver.start_sandbox(session)
    assert await live.sh(session, "cat work.txt") == "precious\n"
    with pytest.raises(SandboxNotFoundError):
        await live.driver.snapshot_workspace(f"{PREFIX}never", "x")


@pytest.mark.parametrize("live", ONLY_DOCKER, indirect=True)
async def test_a_restore_is_whole_or_not_at_all(live: Live) -> None:
    session = await live.started()
    await live.sh(session, "echo before > work.txt && head -c 400000 /dev/urandom > big")
    snapshot = await live.driver.snapshot_workspace(session, "good")
    try:
        await live.driver.start_sandbox(session)
        await live.sh(session, "echo after > work.txt && touch later")
        await live.driver.restore_workspace(session, snapshot)
        await live.driver.start_sandbox(session)
        assert await live.sh(session, "cat work.txt; ls -A") == "before\nbig\nwork.txt\n"

        await live.sh(session, "echo kept > work.txt")
        await asyncio.to_thread(
            live.driver._snapshot_run,
            ["sh", "-c", f"truncate -s 2000 /snapshots/{snapshot.location}"],
            {SNAPSHOT_VOLUME: {"bind": "/snapshots", "mode": "rw"}},
        )
        with pytest.raises(SandboxError):
            await live.driver.restore_workspace(session, snapshot)
        await live.driver.start_sandbox(session)
        assert await live.sh(session, "cat work.txt; ls -A") == "kept\nbig\nwork.txt\n"
    finally:
        await live.driver.delete_snapshot(snapshot)


@pytest.mark.parametrize("live", ONLY_DOCKER, indirect=True)
async def test_two_processes_restoring_one_docker_workspace_leave_it_whole(live: Live) -> None:
    session = await live.started()
    await live.sh(session, "head -c 30000000 /dev/urandom > big && echo before > work.txt")
    other = _NamedDockerDriver(default_image=IMAGE)
    snapshot = await live.driver.snapshot_workspace(session, "good")
    try:
        for _ in range(4):
            outcomes = await asyncio.gather(
                *(d.restore_workspace(session, snapshot) for d in (live.driver, other)),
                return_exceptions=True,
            )
            assert None in outcomes, outcomes
            refused = [str(outcome) for outcome in outcomes if outcome is not None]
            assert all("another restore" in reason for reason in refused), refused
            await live.driver.start_sandbox(session)
            assert await live.sh(session, "cat work.txt; ls -A") == "before\nbig\nwork.txt\n"
    finally:
        await live.driver.delete_snapshot(snapshot)


@pytest.mark.parametrize("live", ONLY_K8S, indirect=True)
async def test_two_replicas_restoring_one_claim_leave_one_workspace(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await live.started()
    monkeypatch.setattr(K8sSandboxDriver, "_require_snapshot", AsyncMock())
    snapshot = WorkspaceSnapshot("snap_x", session, "x", 0, "none", live.kind, 0)
    other = K8sSandboxDriver(namespace=live.namespace)

    outcomes = await asyncio.gather(
        *(d.restore_workspace(session, snapshot) for d in (live.driver, other)),
        return_exceptions=True,
    )

    assert sorted(outcome is None for outcome in outcomes) == [False, True], outcomes
    assert any("another restore" in str(outcome) for outcome in outcomes), outcomes
    assert await other._claim_name(session) == await live.driver._claim_name(session)
    await live.driver.start_sandbox(session)
    assert await live.sh(session, "echo up") == "up\n"


async def test_running_out_of_memory_is_said(live: Live) -> None:
    session = await live.started()
    await live.sh(session, "touch /tmp/scratch")
    hog = "python3 -c 'x = bytearray(900 * 1024 * 1024); print(len(x))'"
    if live.kind == "docker":
        result = await live.driver.exec_command(session, hog)
        assert result.exit_code == 137
        assert "memory" in result.stderr, result.stderr
        return
    with pytest.raises(SandboxExecutionError) as raised:
        await live.driver.exec_command(session, hog)
    assert "out of memory" in str(raised.value), raised.value
    assert "wss://" not in str(raised.value)
    await asyncio.sleep(3)
    await live.driver.start_sandbox(session)
    assert "restarted" in (live.driver.take_restart_notice(session) or "")


@pytest.mark.parametrize("delay", [0.05, 0.6, 2.0])
async def test_deleting_during_a_start_leaves_nothing(live: Live, delay: float) -> None:
    spec = live.spec()
    await live.driver.ensure_workspace(spec)

    async def delete_later() -> None:
        await asyncio.sleep(delay)
        await live.driver.destroy_workspace(spec.session_id)

    start, deleted = await asyncio.gather(
        live.driver.start_sandbox(spec.session_id), delete_later(), return_exceptions=True
    )

    assert deleted is None, deleted
    assert start is None or isinstance(start, SandboxNotFoundError), start

    async def nothing_left() -> bool:
        if live.kind == "docker":
            names = [c.name for c in live.driver._client.containers.list(all=True)]
            names += [v.name for v in live.driver._client.volumes.list()]
            return not any(spec.session_id in name for name in names)
        api = client.CoreV1Api()
        try:
            pods = await api.list_namespaced_pod(live.namespace)
            claims = await api.list_namespaced_persistent_volume_claim(live.namespace)
            return not pods.items and not claims.items
        finally:
            await api.api_client.close()

    assert await _eventually(nothing_left, 60)


@pytest.mark.parametrize("live", ONLY_DOCKER, indirect=True)
async def test_an_image_that_cannot_be_pulled_is_a_start_error(live: Live) -> None:
    spec = live.spec(container_image="registry.invalid/majordome/none:1")
    await live.driver.ensure_workspace(spec)

    with pytest.raises(SandboxStartError, match=r"registry\.invalid/majordome/none:1"):
        await live.driver.start_sandbox(spec.session_id)


@pytest.mark.parametrize("live", ONLY_K8S, indirect=True)
async def test_a_recreated_pod_is_protected_and_unrestricted_leaves_no_policy(live: Live) -> None:
    spec = live.spec(egress_allowlist=["example.com"])
    await live.driver.ensure_workspace(spec)
    await live.driver.start_sandbox(spec.session_id)
    api, networking = client.CoreV1Api(), client.NetworkingV1Api()
    try:
        assert (await networking.list_namespaced_network_policy(live.namespace)).items
        await live.driver.hibernate_sandbox(spec.session_id)
        await live.driver.ensure_workspace(replace(spec, egress_allowlist=[]))
        await live.driver.start_sandbox(spec.session_id)
        assert not (await networking.list_namespaced_network_policy(live.namespace)).items

        live.driver.hold_awake(spec.session_id, 600)
        await live.driver._sync_protection(spec.session_id)
        pod_name = live.driver._pod_name(spec.session_id)
        await api.delete_namespaced_pod(pod_name, live.namespace, grace_period_seconds=0)
        await asyncio.sleep(3)
        await live.driver.start_sandbox(spec.session_id)
        pod = await api.read_namespaced_pod(pod_name, live.namespace)
        annotations = pod.metadata.annotations
        assert annotations["cluster-autoscaler.kubernetes.io/safe-to-evict"] == "false"
    finally:
        await api.api_client.close()
        await networking.api_client.close()


@pytest.mark.parametrize("live", ONLY_K8S, indirect=True)
async def test_a_pod_deleted_during_a_command_is_an_error(live: Live) -> None:
    session = await live.started()

    async def delete_later() -> None:
        await asyncio.sleep(2)
        api = client.CoreV1Api()
        pod = live.driver._pod_name(session)
        await api.delete_namespaced_pod(pod, live.namespace, grace_period_seconds=0)
        await api.api_client.close()

    ran, _ = await asyncio.gather(
        live.driver.exec_command(session, "echo begun; sleep 30", timeout_seconds=60),
        delete_later(),
        return_exceptions=True,
    )

    assert isinstance(ran, SandboxExecutionError), ran
    assert "begun" in ran.stdout
    assert "wss://" not in str(ran)


@pytest.mark.parametrize("live", ONLY_DOCKER, indirect=True)
async def test_an_edit_of_a_missing_folder_is_created_for_the_agent(live: Live) -> None:
    session = await live.started()
    await live.driver.write_file(session, "new/deep/file.txt", "hello\n")
    owners = await live.sh(session, "stat -c '%U %a' new new/deep new/deep/file.txt")
    assert owners.split() == ["agent", "755", "agent", "755", "agent", "644"]
    with pytest.raises(FileExistsError):
        await live.driver.write_file(session, "new/deep/file.txt", "x", overwrite=False)


@pytest.mark.parametrize("live", ONLY_DOCKER, indirect=True)
@pytest.mark.parametrize("non_root", [True, False])
async def test_the_root_file_tools_switch_writes_what_the_shell_can_still_edit(
    live: Live, monkeypatch: pytest.MonkeyPatch, non_root: bool
) -> None:
    monkeypatch.setenv("SANDBOX_FILE_TOOLS_AS_ROOT", "true")
    session = await live.started(require_non_root=non_root)
    driver = live.driver

    await driver.write_file(session, "new/deep/file.txt", "one\n")
    await live.sh(
        session,
        "echo two >> new/deep/file.txt && touch new/deep/more && echo ro > locked "
        "&& chmod 444 locked && printf '#!/bin/sh\\n' > run.sh && chmod 750 run.sh "
        "&& ln -s run.sh link.sh",
    )
    await driver.write_file(session, "locked", "changed\n")
    await driver.write_file(session, "link.sh", "#!/bin/sh\necho 2\n")
    await driver.write_file(session, "/etc/majordome-test", "system\n")
    # The agent's own tools go the same way, for a file its user may not read.
    assert "root:" in await file_read(driver, session, "/etc/shadow")

    assert await driver.read_file(session, "link.sh") == "#!/bin/sh\necho 2\n"
    assert await driver.read_file(session, "new/deep/file.txt") == "one\ntwo\n"
    assert await live.sh(session, "cat locked /etc/majordome-test") == "changed\nsystem\n"
    owners = await live.sh(session, "stat -c '%U %a' new/deep/file.txt locked run.sh")
    assert owners.split() == ["agent", "644", "agent", "444", "agent", "750"]
    with pytest.raises(FileExistsError):
        await driver.write_file(session, "locked", "x", overwrite=False)
    for missing in ("nothing", "new"):
        with pytest.raises(FileNotFoundError):
            await driver.read_file(session, missing)
    with pytest.raises(SandboxError):
        await driver.write_file(session, "new", "x")

    # The platform's own commands stay the user's: a root without capabilities cannot signal it.
    process = await driver.open_process(session, ["sh", "-c", "sleep 5550; true"])
    assert await _eventually(lambda: _running(live, session, "555"))
    await process.close()

    async def gone() -> bool:
        return not await _running(live, session, "555")

    assert await _eventually(gone)


async def test_a_log_still_being_written_can_be_read(live: Live) -> None:
    session = await live.started()
    await live.sh(session, "head -c 800000 /dev/zero | tr '\\0' a > big.log && echo s > small.log")
    await live.sh(
        session,
        "(while :; do head -c 4000 /dev/zero | tr '\\0' b >> big.log; echo more >> small.log; "
        "sleep 0.01; done) >/dev/null 2>&1 &",
    )

    for _ in range(3):
        assert (await live.driver.read_file(session, "big.log")).startswith("a" * 800_000)
        assert (await live.driver.read_file(session, "small.log")).startswith("s\n")


@pytest.mark.parametrize("live", ONLY_K8S, indirect=True)
async def test_a_long_session_restores_into_a_claim_the_backup_can_label(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_id = f"{PREFIX}mdeadbeef_acme_payments_service_1234"
    live.created.append(long_id)
    await live.driver.ensure_workspace(replace(live.spec(), session_id=long_id))
    await live.driver.start_sandbox(long_id)
    # A local cluster has no CSI snapshots, and its storage ignores a claim's data source.
    monkeypatch.setattr(live.driver, "_require_snapshot", AsyncMock())
    snapshot = WorkspaceSnapshot("snap_x", long_id, "x", 0, "none", live.kind, 0)
    api = client.CoreV1Api()
    try:
        for _ in range(2):
            await live.driver.restore_workspace(long_id, snapshot)
            name = await live.driver._claim_name(long_id)
            # As the backup CronJob labels its snapshots: the API server validates the value.
            labels = {"metadata": {"labels": {"majordome/backup-of": name}}}
            await api.patch_namespaced_persistent_volume_claim(name, live.namespace, labels)
            await live.driver.start_sandbox(long_id)
            assert await live.sh(long_id, "echo up") == "up\n"
    finally:
        await api.api_client.close()


@pytest.mark.parametrize("live", ONLY_DOCKER, indirect=True)
async def test_filling_the_hosts_disk_ends_that_sandbox_only(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_DISK_LIMIT", "200M")
    session, neighbour = await live.started(), await live.started()
    await live.sh(session, "echo kept >/workspace/f && head -c 300000000 /dev/zero >/tmp/full")
    await live.sh(neighbour, "head -c 100000000 /dev/zero >/workspace/full")

    await live.driver._stop_what_fills_the_disk()

    assert await live.driver.get_status(session) == SandboxStatus.HIBERNATED
    assert await live.driver.get_status(neighbour) == SandboxStatus.RUNNING
    await live.driver.start_sandbox(session)
    assert (
        await live.sh(session, "cat /workspace/f; ls /tmp/full 2>/dev/null || echo gone")
        == "kept\ngone\n"
    )
    assert "disk" in live.driver.take_restart_notice(session)


async def _use(live: Live, session: str) -> SandboxUse:
    use = await sandbox_use(live.driver._file_runner(session, is_activity=False))
    assert use is not None
    return use


async def test_what_runs_in_a_sandbox_is_seen_by_a_process_that_started_none_of_it(
    live: Live,
) -> None:
    session = await live.started()
    assert await _use(live, session) == SandboxUse()

    command = asyncio.create_task(live.sh(session, "sleep 6"))
    assert await _eventually(lambda: _attended(live, session))
    await command
    assert not (await _use(live, session)).commands

    await live.sh(session, "setsid sh -c 'echo $$ >/tmp/left; exec sleep 300' >/dev/null 2>&1 &")
    left = await _use(live, session)
    assert left.would_lose_work and not left.is_attended
    await live.sh(session, "kill $(cat /tmp/left)")

    terminal = await live.driver.open_pty(session)
    await terminal.write(b"echo ready\n")
    await terminal.read()
    assert (await _use(live, session)).is_attended, "someone types"
    await terminal.write(b"sleep 300\n")
    assert await _eventually(lambda: _works(live, session))
    await terminal.write(b"\x03")
    assert await _eventually(lambda: _at_rest(live, session))
    await terminal.write(b"while :; do :; done\n")
    assert await _eventually(lambda: _works(live, session))
    await terminal.close()
    assert await _eventually(lambda: _empty(live, session))


async def _attended(live: Live, session: str) -> bool:
    return (await _use(live, session)).is_attended


async def _works(live: Live, session: str) -> bool:
    return (await _use(live, session)).commands


async def _at_rest(live: Live, session: str) -> bool:
    use = await _use(live, session)
    return not use.commands and use.terminal_idle is not None


async def _empty(live: Live, session: str) -> bool:
    return await _use(live, session) == SandboxUse()
