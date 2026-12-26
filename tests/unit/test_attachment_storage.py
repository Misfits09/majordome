"""Attached files reach the sandbox whenever it starts, and outlive the process that took them."""

from __future__ import annotations

import asyncio
import os
import pathlib
import threading
from collections.abc import Iterator
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import pytest
from api.services.attachments import AttachmentService
from api.services.blob_store import blob_store_from_env
from sandbox_driver.exceptions import SandboxNotFoundError
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import run_turn

from specifications.interfaces.sandbox import ExecResult, SandboxStatus
from tests.support.local_git_driver import LocalGitDriver


class _RunningOnly(FakeSandboxDriver):
    """Like a real driver: nothing can be written into a sandbox that is not running."""

    async def write_file(self, session_id: str, path: str, *args: Any, **kwargs: Any) -> None:
        if await self.get_status(session_id) != SandboxStatus.RUNNING:
            raise SandboxNotFoundError(f"Container for session {session_id} is not running.")
        await super().write_file(session_id, path, *args, **kwargs)


@pytest.fixture(autouse=True)
def folder(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = tmp_path / "attachments"
    monkeypatch.setenv("MAJORDOME_ATTACHMENTS_DIR", str(root))
    return root


async def test_a_file_attached_before_the_sandbox_runs_is_there_when_the_agent_looks() -> None:
    org = "attached_early"
    driver = _RunningOnly()
    stored = await AttachmentService(None, driver).store_content(
        session_id=f"session_{org}",
        org_id=org,
        name="spec.pdf",
        mime="application/pdf",
        content=b"%PDF-1.4 the whole specification",
    )

    outcome = await run_turn(
        org, driver=driver, script=[("file_read", {"path": stored.workspace_path})]
    )

    last = [r for r in outcome.model.requests if r.tools][-1]
    results = [m.content or "" for m in last.messages if m.role == "tool"]
    assert "the whole specification" in results[-1]


class _ShellSandbox(LocalGitDriver):
    """Not started until the test says so."""

    def __init__(self, workdir: pathlib.Path, shim_dir: pathlib.Path) -> None:
        super().__init__(workdir, shim_dir)
        self.status = SandboxStatus.NON_EXISTENT


async def test_a_large_binary_file_is_copied_whole_and_an_existing_copy_is_kept(
    tmp_path: pathlib.Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    driver = _ShellSandbox(workspace, tmp_path / "shim")
    service = AttachmentService(None, driver)  # type: ignore[arg-type]
    content = bytes(range(256)) * (11 * 4096)  # over the 10 MB a transfer defaults to
    stored = await service.store_content(
        session_id="s_big", org_id="o", name="scan.pdf", mime="application/pdf", content=content
    )
    copy = workspace / stored.workspace_path.removeprefix("/workspace/")
    assert not copy.exists()

    driver.status = SandboxStatus.RUNNING
    await service.copy_to_sandbox("s_big", "s_big", "o")
    assert await asyncio.to_thread(copy.read_bytes) == content

    copy.write_bytes(b"edited by the agent")
    await service.copy_to_sandbox("s_big", "s_big", "o")
    assert copy.read_bytes() == b"edited by the agent"


@pytest.mark.parametrize(
    "content",
    [bytes(range(256)) * 2400, "caf\u00e9 au lait\n".encode() * 40000],
    ids=["pdf", "text"],
)
async def test_tool_calls_that_start_the_sandbox_together_leave_one_whole_copy(
    tmp_path: pathlib.Path, content: bytes
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    driver = _ShellSandbox(workspace, tmp_path / "shim")
    service = AttachmentService(None, driver)  # type: ignore[arg-type]
    org = f"together_{tmp_path.name}"
    stored = await service.store_content(
        session_id="s_par", org_id=org, name="scan.pdf", mime="application/pdf", content=content
    )
    driver.status = SandboxStatus.RUNNING

    again = service.store_content(
        session_id="s_par", org_id=org, name="scan.pdf", mime="application/pdf", content=content
    )
    await asyncio.gather(*(service.copy_to_sandbox("s_par", "s_par", org) for _ in range(3)), again)

    copy = workspace / stored.workspace_path.removeprefix("/workspace/")
    assert await asyncio.to_thread(copy.read_bytes) == content
    assert await asyncio.to_thread(lambda: list(copy.parent.iterdir())) == [copy]


class _LosesConnection(_ShellSandbox):
    """Fails once, on the third command of a copy, as a dropped exec stream does."""

    left = 3

    async def exec_command(self, session_id: str, command: str, **kwargs: Any) -> ExecResult:
        if "base64 -d" in command:
            self.left -= 1
            if self.left == 0:
                raise ConnectionError("the exec stream was closed")
        return await super().exec_command(session_id, command, **kwargs)


async def test_a_copy_that_fails_midway_leaves_nothing_and_the_next_start_makes_it(
    tmp_path: pathlib.Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    driver = _LosesConnection(workspace, tmp_path / "shim")
    service = AttachmentService(None, driver)  # type: ignore[arg-type]
    content = b"a long log line\n" * 40000
    stored = await service.store_content(
        session_id="s_cut", org_id="o", name="build.log", mime="text/plain", content=content
    )
    driver.status = SandboxStatus.RUNNING
    copy = workspace / stored.workspace_path.removeprefix("/workspace/")

    await service.copy_to_sandbox("s_cut", "s_cut", "o")
    assert await asyncio.to_thread(lambda: list(copy.parent.iterdir())) == []
    assert stored.workspace_path == "", "nobody is told of a file that is not there"

    await service.copy_to_sandbox("s_cut", "s_cut", "o")
    assert await asyncio.to_thread(copy.read_bytes) == content
    assert stored.workspace_path.endswith("/build.log")


async def test_only_a_file_the_sandbox_is_without_is_said_to_be_missing(
    tmp_path: pathlib.Path,
) -> None:
    """A lost answer says nothing of the file, and a sandbox that went away gets it next time."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    driver = _ShellSandbox(workspace, tmp_path / "shim")
    driver.status = SandboxStatus.RUNNING
    service = AttachmentService(None, driver)  # type: ignore[arg-type]
    content = b"a long log line\n" * 40_000
    stored = await service.store_content(
        session_id="s_lost", org_id="o", name="build.log", mime="text/plain", content=content
    )
    works = driver.exec_command
    failures: list[Exception] = [ConnectionError("the stream was closed")]

    async def loses_one_answer(*args: Any, **kwargs: Any) -> ExecResult:
        if failures:
            raise failures.pop()
        return await works(*args, **kwargs)

    driver.exec_command = loses_one_answer  # type: ignore[method-assign]
    await service.copy_to_sandbox("s_lost", "s_lost", "o")
    assert stored.workspace_path.endswith("/build.log"), "it is there"

    (workspace / stored.workspace_path.removeprefix("/workspace/")).unlink()
    failures.append(SandboxNotFoundError("deleted meanwhile"))
    await service.copy_to_sandbox("s_lost", "s_lost", "o")
    assert stored.workspace_path.endswith("/build.log"), "the next start copies it"

    stored.workspace_path = ""
    ref = await service.build_ref(stored)
    assert "not copied into the workspace" in (ref.text or "")


async def test_attaching_a_file_again_restores_bytes_that_were_lost(folder: pathlib.Path) -> None:
    service = AttachmentService(None)
    first = await service.store_content(
        session_id="s_lost", org_id="o", name="a.log", mime="text/plain", content=b"boom\n"
    )
    (folder / first.sha256 / first.name).unlink()

    again = await service.store_content(
        session_id="s_lost", org_id="o", name="a.log", mime="text/plain", content=b"boom\n"
    )

    assert again.id == first.id and await service.read_bytes(again) == b"boom\n"


def test_a_retrieval_link_holds_on_another_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAJORDOME_ATTACHMENT_SIGNING_KEY", raising=False)
    monkeypatch.setenv("SESSION_SECRET", "invented-session-secret-for-this-test-only")
    token = AttachmentService(None).issue_token("att_1", "o")

    assert AttachmentService(None).verify_token(token, "att_1", "o")
    monkeypatch.setenv("SESSION_SECRET", "another-invented-session-secret-for-this-test")
    assert not AttachmentService(None).verify_token(token, "att_1", "o")


class _Bucket(BaseHTTPRequestHandler):
    """The S3 calls the platform makes, in path style."""

    objects: ClassVar[dict[str, bytes]] = {}
    last_modified = "Tue, 01 Dec 2026 10:00:00 GMT"

    def do_PUT(self) -> None:
        self.objects[self.path.split("?")[0]] = self.rfile.read(int(self.headers["Content-Length"]))
        self._answer(200, b"")

    def do_GET(self) -> None:
        body = self.objects.get(self.path.split("?")[0])
        if body is None:
            self._answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
        else:
            self._answer(200, body)

    def do_HEAD(self) -> None:
        # What S3 answers for an absent object to a key that may not list the bucket.
        self._answer(200 if self.path.split("?")[0] in self.objects else 403, b"")

    def do_DELETE(self) -> None:
        self.objects.pop(self.path.split("?")[0], None)
        self._answer(204, b"")

    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Last-Modified", self.last_modified)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, bytes]]:
    _Bucket.objects = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Bucket)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name, value in {
        "BUCKET": "uploads",
        "ENDPOINT_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "REGION": "eu-west-3",
        "ACCESS_KEY_ID": "invented-key-id",
        "SECRET_ACCESS_KEY": "invented-secret-key",
    }.items():
        monkeypatch.setenv(f"MAJORDOME_ATTACHMENTS_S3_{name}", value)
    yield _Bucket.objects
    server.shutdown()


async def test_with_a_bucket_files_are_kept_there_and_earlier_ones_stay_readable(
    folder: pathlib.Path, bucket: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as before_the_bucket:
        before_the_bucket.delenv("MAJORDOME_ATTACHMENTS_S3_BUCKET")
        old = await AttachmentService(None).store_content(
            session_id="s_s3", org_id="o", name="old.log", mime="text/plain", content=b"old\n"
        )

    new = await AttachmentService(None).store_content(
        session_id="s_s3", org_id="o", name="new.log", mime="text/plain", content=b"new\n"
    )
    another_replica = AttachmentService(None)

    assert bucket == {f"/uploads/attachments/{new.sha256}/new.log": b"new\n"}
    assert not (folder / new.sha256).exists()
    assert await another_replica.read_bytes(new) == b"new\n"
    assert await another_replica.read_bytes(old) == b"old\n"


async def test_deleting_reaches_the_bucket_and_the_earlier_folder_but_no_recent_upload(
    folder: pathlib.Path, bucket: dict[str, bytes]
) -> None:
    earlier = folder / "abc" / "old.log"
    earlier.parent.mkdir(parents=True)
    earlier.write_bytes(b"old")
    os.utime(earlier, (0, 0))
    blobs = blob_store_from_env()
    await blobs.put("def/new.log", b"new")
    written = parsedate_to_datetime(_Bucket.last_modified).timestamp()

    assert await blobs.delete("abc/old.log", written) and not earlier.exists()
    assert not await blobs.delete("def/new.log", written - 1)
    assert await blobs.get("def/new.log") == b"new"
    assert await blobs.delete("def/new.log", written + 1) and bucket == {}
