"""One patch over several files, and one edit over every occurrence."""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Iterator
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.dispatcher import ToolDispatcher
from agent_core.edit_preview import edit_preview
from agent_core.tools.patch_files import edited_paths
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.exceptions import SandboxError

from tests.unit.test_file_tools_exact import _ClampedShell

REPO = "/workspace/repo"


class Disk:
    """The repository's files on a real disk, behind a real shell."""

    def __init__(self, root: pathlib.Path, files: dict[str, str]) -> None:
        self.repo = root / "ws" / "repo"
        self.repo.mkdir(parents=True)
        for name, text in files.items():
            target = self.repo / name.removeprefix(f"{REPO}/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode())
        self.driver = _ClampedShell(root / "ws", root / "shim")
        self.registry = ToolRegistry(driver=self.driver, session_id="s_many")  # type: ignore[arg-type]

    @property
    def files(self) -> dict[str, str]:
        return {
            f"{REPO}/{path.relative_to(self.repo).as_posix()}": path.read_bytes().decode()
            for path in self.repo.rglob("*")
            if path.is_file() and ".ruff_cache" not in path.parts
        }

    def lock(self, locked: str) -> None:
        """Writing ``locked`` fails."""
        write = self.driver.write_file

        async def refuse(session_id: str, path: str, *args: Any, **kwargs: Any) -> None:
            if path == locked:
                raise SandboxError("Permission denied")
            await write(session_id, path, *args, **kwargs)

        self.driver.write_file = refuse  # type: ignore[method-assign]


@pytest.fixture
def in_repository() -> Iterator[None]:
    context = ExecutionContext(
        session_id="s_many",
        event_queue=asyncio.Queue(),
        parent_model="m",
        active_repository=REPO,
    )
    token = current_execution_ctx.set(context)
    yield
    current_execution_ctx.reset(token)


def _section(name: str, old: str, new: str) -> str:
    return f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-{old}\n+{new}\n"


THREE = (
    _section("a.py", "one", "1")
    + _section("lib/b.py", "two", "2")
    + "--- /dev/null\n+++ b/c.py\n@@ -0,0 +1 @@\n+three\n"
)
BEFORE = {f"{REPO}/a.py": "one\n", f"{REPO}/lib/b.py": "two\n"}
AFTER = {f"{REPO}/a.py": "1\n", f"{REPO}/lib/b.py": "2\n", f"{REPO}/c.py": "three\n"}


async def _patch(disk: Disk, patch: str) -> str:
    return await disk.registry.call_tool("apply_patch", {"patch_content": patch})


async def test_a_patch_over_three_files_changes_them_all(
    in_repository: None, tmp_path: pathlib.Path
) -> None:
    disk = Disk(tmp_path, BEFORE)

    answer = await _patch(disk, THREE)

    assert "applied to 3 files: a.py, lib/b.py, c.py" in answer, answer
    assert disk.files == AFTER


@pytest.mark.parametrize(
    ("patch", "locked", "says"),
    [
        (THREE.replace("-two", "-absent"), "", "does not match"),
        (THREE, f"{REPO}/lib/b.py", "Permission denied"),
        (THREE, f"{REPO}/c.py", "Permission denied"),
        (THREE + _section("missing.py", "x", "y"), "", "File not found"),
        (THREE + _section("a.py", "one", "uno"), "", "two sections"),
        (THREE + "--- a/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-one\n", "", "deleted or renamed"),
        ("@@ -1 +1 @@\n-x\n+y\n" + THREE, "", "before the first file"),
    ],
    ids=["a hunk", "the second write", "the third write", "no file", "twice", "delete", "stray"],
)
async def test_a_patch_over_several_files_applies_fully_or_not_at_all(
    in_repository: None, tmp_path: pathlib.Path, patch: str, locked: str, says: str
) -> None:
    disk = Disk(tmp_path, BEFORE)
    disk.lock(locked)

    answer = await _patch(disk, patch)

    assert says in answer, answer
    assert disk.files == BEFORE


async def test_a_multi_file_patch_is_seen_as_an_edit_of_each_of_its_files(
    in_repository: None, tmp_path: pathlib.Path
) -> None:
    disk = Disk(tmp_path, BEFORE)
    dispatcher = ToolDispatcher(disk.registry)
    arguments = {"patch_content": THREE}
    assert edited_paths("apply_patch", arguments) == ["a.py", "lib/b.py", "c.py"]

    # Another edit of one of its files waits for the patch, and the patch for it.
    async with dispatcher.file_lock("s_many", f"{REPO}/lib/b.py"):
        patching = asyncio.create_task(dispatcher.run_guarded("s_many", "apply_patch", arguments))
        await asyncio.sleep(0.05)
        assert disk.files == BEFORE
    await patching

    assert disk.files == AFTER


async def test_a_patch_stopped_while_writing_puts_the_files_back(
    in_repository: None, tmp_path: pathlib.Path
) -> None:
    disk = Disk(tmp_path, BEFORE)
    write = disk.driver.write_file
    stuck = asyncio.Event()

    async def hang_on_the_new_file(session_id: str, path: str, *args: Any, **kwargs: Any) -> None:
        if path == f"{REPO}/c.py":
            stuck.set()
            await asyncio.sleep(60)
        await write(session_id, path, *args, **kwargs)

    disk.driver.write_file = hang_on_the_new_file  # type: ignore[method-assign]
    patching = asyncio.create_task(_patch(disk, THREE))
    await stuck.wait()

    patching.cancel()
    with pytest.raises(asyncio.CancelledError):
        await patching

    assert disk.files == BEFORE


@pytest.mark.parametrize("stopped", [False, True], ids=["a timeout", "a stop"])
@pytest.mark.parametrize("last", ["lib/b.py", "c.py"], ids=["a change", "a new file"])
async def test_a_write_that_applied_before_failing_is_put_back(
    in_repository: None, tmp_path: pathlib.Path, last: str, stopped: bool
) -> None:
    disk = Disk(tmp_path, BEFORE)
    write = disk.driver.write_file
    applied = asyncio.Event()

    async def apply_then_fail(session_id: str, path: str, *args: Any, **kwargs: Any) -> None:
        await write(session_id, path, *args, **kwargs)
        if path == f"{REPO}/{last}" and not applied.is_set():
            applied.set()
            if stopped:
                await asyncio.sleep(60)
            raise SandboxError("timed out")

    disk.driver.write_file = apply_then_fail  # type: ignore[method-assign]
    patching = asyncio.create_task(_patch(disk, THREE))
    await applied.wait()

    if stopped:
        patching.cancel()
        with pytest.raises(asyncio.CancelledError):
            await patching
    else:
        answer = await patching
        assert "no file was changed" in answer and "timed out" in answer, answer

    assert disk.files == BEFORE


@pytest.mark.parametrize("stopped", [False, True], ids=["a timeout", "a stop"])
async def test_a_file_that_cannot_be_checked_is_named_and_a_stop_stays_one(
    in_repository: None, tmp_path: pathlib.Path, stopped: bool
) -> None:
    disk = Disk(tmp_path, BEFORE)
    write, run = disk.driver.write_file, disk.driver.exec_command
    lost = asyncio.Event()

    async def lose_the_sandbox(session_id: str, path: str, *args: Any, **kwargs: Any) -> None:
        await write(session_id, path, *args, **kwargs)

        async def gone(*_: Any, **__: Any) -> None:
            raise SandboxError("the sandbox is gone")

        disk.driver.exec_command = gone  # type: ignore[method-assign]
        lost.set()
        if stopped:
            await asyncio.sleep(60)
        raise SandboxError("timed out")

    disk.driver.write_file = lose_the_sandbox  # type: ignore[method-assign]
    patching = asyncio.create_task(_patch(disk, _section("a.py", "one", "1")))
    await lost.wait()

    if stopped:
        patching.cancel()
        with pytest.raises(asyncio.CancelledError):
            await patching
    else:
        answer = await patching
        assert "May still hold the change, check: a.py" in answer, answer
        assert "unchanged" not in answer and "no file was changed" not in answer, answer
    disk.driver.exec_command = run  # type: ignore[method-assign]


async def test_a_plain_diff_of_two_names_needs_a_path(
    in_repository: None, tmp_path: pathlib.Path
) -> None:
    files = {f"{REPO}/a.py": "one\n", f"{REPO}/a.py.orig": "one\n"}
    disk = Disk(tmp_path, files)
    patch = "--- a.py.orig\n+++ a.py\n@@ -1 +1 @@\n-one\n+1\n"

    unsure = await _patch(disk, patch)

    assert "name different files" in unsure and "`path`" in unsure, unsure
    assert disk.files == files

    await disk.registry.call_tool("apply_patch", {"path": "a.py", "patch_content": patch})
    assert disk.files == {**files, f"{REPO}/a.py": "1\n"}


async def test_the_date_diff_u_writes_is_not_part_of_the_name(
    in_repository: None, tmp_path: pathlib.Path
) -> None:
    disk = Disk(tmp_path, BEFORE)
    then, now = "1970-01-01 00:00:00 +0000", "2026-01-01 10:00:00 +0000"
    patch = (
        f"--- a.py\t{then}\n+++ a.py\t{now}\n@@ -1 +1 @@\n-one\n+1\n"
        f"--- /dev/null\t{then}\n+++ c.py\t{now}\n@@ -0,0 +1 @@\n+three\n"
    )

    answer = await _patch(disk, patch)

    assert "applied to 2 files: a.py, c.py" in answer, answer
    assert disk.files == {**BEFORE, f"{REPO}/a.py": "1\n", f"{REPO}/c.py": "three\n"}


async def test_every_occurrence_is_renamed_in_one_call(
    in_repository: None, tmp_path: pathlib.Path
) -> None:
    disk = Disk(tmp_path, {f"{REPO}/m.py": "total = 1\r\nprint(total)\r\nreturn total\r\n"})
    registry = disk.registry
    call = {"path": "m.py", "target_block": "total", "replacement_block": "amount"}

    once = await registry.call_tool("file_edit", call)
    everywhere = await registry.call_tool("file_edit", {**call, "replace_all": True})

    assert "3 exact locations" in once and "replace_all" in once
    assert "3 places" in everywhere, everywhere
    assert disk.files[f"{REPO}/m.py"] == "amount = 1\r\nprint(amount)\r\nreturn amount\r\n"
    assert "every occurrence" in edit_preview("file_edit", {**call, "replace_all": True}, 500)


@pytest.mark.parametrize(
    ("source", "block"),
    [
        # Matched line by line, whatever the trailing spaces.
        ("if x:  \n    go()\nif x:\t\n    go()\n", "if x:\n    go()"),
        ("if x:\n    go()\nif x:\n    go()\n", "if x:\n    go()\n"),
    ],
)
async def test_every_matching_block_of_lines_is_replaced(
    in_repository: None, tmp_path: pathlib.Path, source: str, block: str
) -> None:
    disk = Disk(tmp_path, {f"{REPO}/m.py": source})
    registry = disk.registry

    answer = await registry.call_tool(
        "file_edit",
        {"path": "m.py", "target_block": block, "replacement_block": "go()\n", "replace_all": True},
    )

    assert "2 places" in answer, answer
    assert disk.files[f"{REPO}/m.py"] == "go()\ngo()\n"


async def test_an_empty_block_is_never_replaced_everywhere(
    in_repository: None, tmp_path: pathlib.Path
) -> None:
    disk = Disk(tmp_path, {f"{REPO}/m.py": "abc\n"})
    registry = disk.registry

    answer = await registry.call_tool(
        "file_edit",
        {"path": "m.py", "target_block": "", "replacement_block": "x", "replace_all": True},
    )

    assert "cannot be empty" in answer
    assert disk.files[f"{REPO}/m.py"] == "abc\n"


@pytest.mark.parametrize("header", ["@@ -1,2 +1,2 @@", "@@"])
async def test_changed_lines_that_read_like_file_names_keep_the_later_hunks(
    in_repository: None, tmp_path: pathlib.Path, header: str
) -> None:
    disk = Disk(tmp_path, {f"{REPO}/q.sql": "select 1;\n-- old title\nx\ny\nlast\n"})
    patch = (
        "--- a/q.sql\n+++ b/q.sql\n"
        f"{header}\n select 1;\n--- old title\n+++ new title\n"
        "@@ -5 +5 @@\n-last\n+end\n"
    )

    answer = await disk.registry.call_tool("apply_patch", {"path": "q.sql", "patch_content": patch})

    assert "successfully applied" in answer, answer
    assert disk.files[f"{REPO}/q.sql"] == "select 1;\n++ new title\nx\ny\nend\n"
