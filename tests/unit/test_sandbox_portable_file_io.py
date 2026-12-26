"""File I/O commands must run on minimal images: POSIX tools only, no interpreter."""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
from pathlib import Path

import pytest
from sandbox_driver import file_io
from sandbox_driver.utils import build_list_files_command, parse_list_files_output

from specifications.interfaces.sandbox import ExecResult


def _sh(command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)


class _Shell:
    """Runs the platform's file commands in the host's ``sh``; ``fail`` breaks the Nth one."""

    def __init__(self, fail: int | None = None) -> None:
        self.commands: list[str] = []
        self.fail = fail

    async def __call__(self, command: str, timeout_seconds: int) -> ExecResult:
        self.commands.append(command)
        if self.fail is not None and len(self.commands) == self.fail:
            raise ConnectionError("the exec connection dropped")
        done = await asyncio.to_thread(_sh, command)
        return ExecResult(done.returncode, done.stdout, done.stderr, 0)


# Sandboxes are Linux (GNU coreutils or busybox); BSD/macOS `stat` has no `-c`.
requires_gnu_stat = pytest.mark.skipif(
    subprocess.run(["stat", "-c", "%s", "/"], capture_output=True, check=False).returncode != 0,
    reason="host stat lacks -c",
)


async def test_commands_do_not_need_python() -> None:
    """Minimal images have a shell and core tools, no interpreter."""
    shell = _Shell()

    async def answer(command: str, timeout_seconds: int) -> ExecResult:
        shell.commands.append(command)
        return ExecResult(0, "1\neA==", "", 0)

    await file_io.write_bytes(answer, "/workspace/a.txt", b"x")
    await file_io.read_bytes(answer, "/workspace/a.txt")
    commands = [build_list_files_command("/workspace", 3), *shell.commands]
    assert not any("python" in command for command in commands)


@requires_gnu_stat
async def test_a_range_of_lines_is_what_reading_everything_would_give(tmp_path: Path) -> None:
    """A file over the whole-read limit still gives its lines, whatever the range asks."""
    contents = {
        "plain": b"".join(b"line %d\n" % n for n in range(60_000)),
        "no end": b"one\ntwo\nthree",
        "blank": b"\n\n\n",
        "progress": b"1%\r2%\rdone\n\xff\xfe\x00\nlast \xc3\xa9\n",
    }
    ranges = [
        (1, 3),
        (None, 2),
        (2, None),
        (0, 1),
        (3, 2),
        (50_000, 59_999),
        (None, 0),
        (99_999, 9),
    ]
    for name, content in contents.items():
        log = tmp_path / f"{name}.log"
        log.write_bytes(content)
        lines = content.splitlines(keepends=True) if name != "progress" else content.split(b"\n")
        if name == "progress":
            lines = [line + b"\n" for line in lines[:-1]]
        for start, end in ranges:
            found = await file_io.read_lines(_Shell(), str(log), start, end)
            assert found == b"".join(lines[max(0, (start or 1) - 1) : end]), (name, start, end)

    with pytest.raises(file_io.BlobTooLargeError, match="these lines"):
        await file_io.read_lines(_Shell(), str(tmp_path / "plain.log"), 5, None, max_bytes=1000)
    with pytest.raises(file_io.SandboxFilesystemError):
        await file_io.read_lines(_Shell(), str(tmp_path / "missing"), 1, 2)


@requires_gnu_stat
@pytest.mark.parametrize("size", [1_000, file_io.READ_CHUNK_BYTES * 2 + 1_000])
async def test_a_file_still_being_written_is_read_as_it_was_found(
    tmp_path: Path, size: int
) -> None:
    log = tmp_path / "server.log"
    log.write_bytes(os.urandom(size))
    found = log.read_bytes()
    shell = _Shell()

    async def growing(command: str, timeout_seconds: int) -> ExecResult:
        # The server appends between the size and every piece, the first command included.
        appending = f"head -c 100000 /dev/zero >> {shlex.quote(str(log))}"
        command = command.replace('echo "$s"; ', f'echo "$s"; {appending}; ')
        result = await shell(command, timeout_seconds)
        with log.open("ab") as handle:
            handle.write(b"x" * 100_000)
        return result

    assert await file_io.read_bytes(growing, str(log)) == found


@requires_gnu_stat
async def test_write_then_read_round_trips_large_unicode_content(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "dir" / "file with space.txt"
    content = ("héllo wörld ✓\n" * 60_000).encode()
    shell = _Shell()

    await file_io.write_bytes(shell, str(target), content)

    assert target.read_bytes() == content
    assert all(len(c.encode()) < 128 * 1024 for c in shell.commands), "each fits one argument"
    assert await file_io.read_bytes(shell, str(target)) == content
    assert [p.name for p in target.parent.iterdir()] == [target.name], "no partial file is left"


@requires_gnu_stat
@pytest.mark.parametrize("failing", [2, 3, 4])
async def test_an_interrupted_write_leaves_the_file_as_it_was(tmp_path: Path, failing: int) -> None:
    target = tmp_path / "work.py"
    original = b"uncommitted work\n" * 20_000
    target.write_bytes(original)

    with pytest.raises(ConnectionError):
        await file_io.write_bytes(_Shell(fail=failing), str(target), b"new\n" * 60_000)

    assert target.read_bytes() == original
    assert os.listdir(tmp_path) == ["work.py"]


@requires_gnu_stat
async def test_a_write_follows_a_link_and_refuses_a_folder(tmp_path: Path) -> None:
    real = tmp_path / "AGENTS.md"
    real.write_text("old")
    real.chmod(0o755)
    link = tmp_path / "CLAUDE.md"
    link.symlink_to("AGENTS.md")
    folder = tmp_path / "src"
    folder.mkdir()
    (folder / "keep.py").write_text("keep")
    shell = _Shell()

    assert await file_io.read_bytes(shell, str(link)) == b"old"
    await file_io.write_bytes(shell, str(link), b"new")

    assert link.is_symlink() and real.read_text() == "new"
    assert real.stat().st_mode & 0o777 == 0o755
    with pytest.raises(file_io.SandboxFilesystemError, match="folder"):
        await file_io.write_bytes(shell, str(folder), b"x")
    with pytest.raises(file_io.SandboxFilesystemError):
        await file_io.write_bytes(shell, str(real / "child"), b"x")
    with pytest.raises(FileExistsError):
        await file_io.write_bytes(shell, str(real), b"x", overwrite=False)
    assert (folder / "keep.py").read_text() == "keep" and real.read_text() == "new"


@requires_gnu_stat
async def test_a_read_only_file_is_not_overwritten(tmp_path: Path) -> None:
    if _sh("id -u").stdout.strip() == "0":
        pytest.skip("root may write anything")
    target = tmp_path / "locked"
    target.write_text("locked")
    target.chmod(0o444)

    with pytest.raises(file_io.SandboxFilesystemError, match="Permission denied"):
        await file_io.write_bytes(_Shell(), str(target), b"changed")

    assert target.read_text() == "locked"


@requires_gnu_stat
async def test_reading_a_folder_or_a_missing_file_is_not_found(tmp_path: Path) -> None:
    for path in (tmp_path, tmp_path / "nope"):
        with pytest.raises(FileNotFoundError):
            await file_io.read_bytes(_Shell(), str(path))


@requires_gnu_stat
def test_list_files_respects_depth_and_reports_types(tmp_path: Path) -> None:
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "top.txt").write_text("12345")
    (tmp_path / "a" / "b" / "deep.txt").write_text("x")

    out = _sh(build_list_files_command(str(tmp_path), 2))
    assert out.returncode == 0
    entries = {entry.path: entry for entry in parse_list_files_output(out.stdout)}
    assert str(tmp_path / "a" / "b") in entries
    assert str(tmp_path / "a" / "b" / "c") not in entries, "beyond max_depth"
    assert entries[str(tmp_path / "a")].is_dir
    assert entries[str(tmp_path / "top.txt")].size_bytes == 5
    assert not entries[str(tmp_path / "top.txt")].is_dir


@requires_gnu_stat
def test_odd_names_and_a_huge_folder_do_not_hide_the_listing(tmp_path: Path) -> None:
    (tmp_path / "two\nlines|and a pipe").write_text("x")
    (tmp_path / "plain").write_text("x")
    listed = parse_list_files_output(_sh(build_list_files_command(str(tmp_path), 1)).stdout)
    assert [e.path for e in listed] == [
        str(tmp_path / "plain"),
        str(tmp_path / "two\nlines|and a pipe"),
    ]

    crowd = tmp_path / "crowd"
    crowd.mkdir()
    for index in range(12_000):
        (crowd / f"entry-{index:05d}").touch()
    listed = parse_list_files_output(_sh(build_list_files_command(str(crowd), 1)).stdout)
    assert 5_000 < len(listed) <= 10_000


@requires_gnu_stat
def test_list_files_on_a_single_file_and_a_missing_path(tmp_path: Path) -> None:
    single = tmp_path / "one.txt"
    single.write_text("abc")
    listed = parse_list_files_output(_sh(build_list_files_command(str(single), 3)).stdout)
    assert [entry.path for entry in listed] == [str(single)]

    missing = _sh(build_list_files_command(str(tmp_path / "gone"), 3))
    assert missing.returncode == 0 and parse_list_files_output(missing.stdout) == []


def test_deadline_wrapper_kills_a_hung_command_inside_the_shell() -> None:
    import time

    from sandbox_driver.utils import (
        DEADLINE_EXIT_CODES,
        KILLED_EXIT_CODE,
        hit_deadline,
        wrap_with_deadline,
    )

    if subprocess.run(["sh", "-c", "command -v timeout"], capture_output=True).returncode != 0:
        pytest.skip("host has no timeout(1)")
    # The sandbox images ship GNU coreutils, whose timeout kills the command's whole process group.
    # The uutils timeout (Ubuntu 25.10+ hosts) kills only the shell and leaves its children running,
    # so on such a host this would test a timeout the sandboxes do not use.
    version = subprocess.run(["timeout", "--version"], capture_output=True, text=True).stdout
    if "GNU coreutils" not in version:
        pytest.skip("host timeout(1) is not GNU coreutils, which the sandbox images ship")
    started = time.monotonic()
    result = _sh(wrap_with_deadline("sleep 30; echo late", 1))
    elapsed = time.monotonic() - started
    # A container runtime reports a SIGKILLed process as 128+9; Python's subprocess reports the
    # signal as -9 because the wrapper `exec`s into timeout(1).
    code = KILLED_EXIT_CODE if result.returncode == -9 else result.returncode
    assert code in DEADLINE_EXIT_CODES and "late" not in result.stdout
    assert elapsed < 10
    assert hit_deadline(code, elapsed, 1)
    assert not hit_deadline(KILLED_EXIT_CODE, 0.1, 60), "an early 137 is the command's own failure"
    assert hit_deadline(124, 1.2, 1), "newer coreutils report the timeout as 124"
    assert not hit_deadline(124, 0.1, 60)


def test_deadline_wrapper_preserves_quoting_and_exit_status() -> None:
    from sandbox_driver.utils import wrap_with_deadline

    ok = _sh(wrap_with_deadline('echo "it\'s $((1+1))" && exit 3', 5))
    assert ok.stdout.strip() == "it's 2" and ok.returncode == 3


def test_a_long_command_appears_once_and_reports_its_status() -> None:
    from sandbox_driver.exec_stream import ExecStreams
    from sandbox_driver.utils import wrap_with_deadline

    command = "echo " + "x" * 60_000 + "; exit 3"
    wrapped = wrap_with_deadline(command, 5, "n1")
    assert len(wrapped) < len(command) + 1_000, "a second copy would break the argument limit"

    done = _sh(wrapped)
    streams = ExecStreams(nonce="n1")
    streams.feed("stdout", done.stdout.encode())
    streams.feed("stderr", done.stderr.encode())
    streams.close()

    assert streams.reported_exit == 3 and done.returncode == 3
    assert streams.stdout.text() == "x" * 60_000 + "\n" and streams.stderr.text() == ""


def test_output_cut_anywhere_keeps_its_characters_and_hides_the_marker() -> None:
    """A piece boundary may fall inside a character or inside the exit marker."""
    from sandbox_driver.exec_stream import ExecStreams

    data = "aé✓\x1e not a marker 𝄞\x1emjd:n1:7\x1eafter".encode()
    for cut in range(len(data) + 1):
        shown: list[str] = []
        streams = ExecStreams(shown.append, "n1")
        streams.feed("stdout", data[:cut])
        streams.feed("stdout", data[cut:])
        streams.close()
        assert streams.stdout.text() == "aé✓\x1e not a marker 𝄞after", cut
        assert "".join(shown) == streams.stdout.text(), cut
        assert streams.reported_exit == 7, cut


def test_bounded_output_keeps_both_ends() -> None:
    from sandbox_driver.utils import BoundedOutput

    out = BoundedOutput(limit=100)
    out.append("HEAD" + "x" * 500)
    out.append("y" * 500 + "TAIL")
    text = out.text()
    assert text.startswith("HEAD") and text.endswith("TAIL")
    assert "characters of output dropped" in text and len(text) < 300
    small = BoundedOutput(limit=100)
    small.append("abc")
    assert small.text() == "abc"


def test_commands_run_in_bash_when_the_image_has_it() -> None:
    """Models write bash; under dash `${PIPESTATUS[0]}` failed with "Bad substitution"."""
    from sandbox_driver.utils import wrap_with_deadline

    result = _sh(
        wrap_with_deadline('[[ 1 == 1 ]] && false | true; echo "pipe=${PIPESTATUS[0]}"', 5)
    )

    assert result.returncode == 0 and "pipe=1" in result.stdout
