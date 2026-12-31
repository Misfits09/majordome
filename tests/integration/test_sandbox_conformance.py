"""What every sandbox driver refuses and answers, the fake one included.

The fake runs always; a real engine joins with the variables of ``test_sandbox_live.py``. A test
double that accepts what a real sandbox refuses hides the defect it was meant to catch.
"""

from __future__ import annotations

import pytest
from sandbox_driver.exceptions import SandboxFilesystemError, SandboxNotFoundError
from sandbox_driver.utils import MAX_CAPTURED_CHARS

from tests.integration.test_sandbox_live import DRIVERS, Live, live

__all__ = ["live"]

pytestmark = pytest.mark.parametrize("live", ["fake", *DRIVERS], indirect=True)


async def _started(live: Live) -> str:
    # Who owns the workspace of a sandbox that may not be root is the image's affair.
    return await live.started(require_non_root=False)


async def _use_every_way(live: Live, session_id: str) -> None:
    driver = live.driver
    with pytest.raises(SandboxNotFoundError):
        await driver.exec_command(session_id, "echo hello")
    with pytest.raises(SandboxNotFoundError):
        await driver.write_file(session_id, "note.txt", "text")
    with pytest.raises(SandboxNotFoundError):
        await driver.read_file(session_id, "note.txt")
    with pytest.raises(SandboxNotFoundError):
        await driver.list_files(session_id)
    assert not await driver.apply_patch(session_id, "note.txt", "@@ -1 +1 @@\n-text\n+other\n")


async def test_files_and_commands_need_a_running_sandbox(live: Live) -> None:
    spec = live.spec(require_non_root=False)
    await live.driver.ensure_workspace(spec)
    await _use_every_way(live, spec.session_id)

    await live.driver.start_sandbox(spec.session_id)
    await live.driver.write_file(spec.session_id, "note.txt", "text\n")
    await live.driver.hibernate_sandbox(spec.session_id)
    await _use_every_way(live, spec.session_id)

    await live.driver.start_sandbox(spec.session_id)
    assert await live.driver.read_file(spec.session_id, "note.txt") == "text\n"


@pytest.mark.parametrize(
    "command",
    [
        "echo 'unterminated && pytest -q",
        "cd /workspace/nowhere && pytest -q",
        "cat mypy.ini",
        "no-such-program --check",
    ],
)
async def test_a_command_a_shell_refuses_fails(live: Live, command: str) -> None:
    session_id = await _started(live)

    result = await live.driver.exec_command(session_id, command)

    assert result.exit_code != 0
    assert "passed" not in result.stdout and "Success" not in result.stdout


async def test_missing_files_and_folders_are_refused(live: Live) -> None:
    session_id = await _started(live)
    await live.driver.write_file(session_id, "folder/inside.txt", "x")

    for path in ("missing.txt", "folder"):
        with pytest.raises(FileNotFoundError):
            await live.driver.read_file(session_id, path)
    with pytest.raises(SandboxFilesystemError):
        await live.driver.write_file(session_id, "folder", "over a folder")
    with pytest.raises(SandboxFilesystemError):
        await live.driver.write_file(session_id, "folder/inside.txt/below", "under a file")


async def test_a_long_output_is_bounded_and_keeps_both_ends(live: Live) -> None:
    session_id = await _started(live)
    long = "START\n" + "x" * (MAX_CAPTURED_CHARS * 2) + "\nEND\n"
    await live.driver.write_file(session_id, "long.log", long)

    result = await live.driver.exec_command(session_id, "cat long.log")

    assert result.exit_code == 0
    assert len(result.stdout) < MAX_CAPTURED_CHARS + 200
    assert result.stdout.startswith("START") and result.stdout.rstrip().endswith("END")


async def test_a_large_file_reads_back_whole(live: Live) -> None:
    session_id = await _started(live)
    large = "".join(f"line {number:07d}\n" for number in range(250_000))
    await live.driver.write_file(session_id, "large.txt", large)

    assert await live.driver.read_file(session_id, "large.txt") == large


async def test_a_copy_of_a_stopped_workspace_holds_its_files(live: Live) -> None:
    source = await _started(live)
    await live.driver.write_file(source, "kept.txt", "from the source\n")
    await live.driver.hibernate_sandbox(source)
    spec = live.spec(require_non_root=False)

    await live.driver.copy_workspace(source, spec)
    await live.driver.start_sandbox(spec.session_id)

    assert await live.driver.read_file(spec.session_id, "kept.txt") == "from the source\n"
