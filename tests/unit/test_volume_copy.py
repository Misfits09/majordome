"""The shell that copies or archives a workspace in use: files that go or change meanwhile are
part of the workspace's life, anything else is a failure."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from sandbox_driver.volume_copy import archive_script, copy_script, parse_copy_report

GONE = [
    "cp: can't stat './cache/t28.done': No such file or directory",
    "cp: cannot stat './it s \"odd\"': No such file or directory",
    "cp: './cache/s1': No such file or directory",
    "cp: cannot open './big' for reading: No such file or directory",
    "cp: preserving permissions for '/to/cache/s1': No such file or directory",
    "find: './cache': No such file or directory",
]
REPLACED = "cp: skipping file './a1', as it was replaced while being copied"
FULL = "cp: write error: No space left on device"


def _tool(folder: Path, name: str, attempts: list[tuple[list[str], int]], works: str) -> None:
    """A ``name`` that prints and exits as told, one entry per call, the last one for good."""
    lines = [
        "#!/bin/sh",
        f'n=$(cat "{folder}/n" 2>/dev/null || echo 0)',
        f'echo $((n+1)) >"{folder}/n"',
    ]
    for index, (printed, status) in enumerate(attempts):
        (folder / f"out{index}").write_text("".join(f"{line}\n" for line in printed))
        last = index == len(attempts) - 1
        lines.append(
            f"if [ $n -{'ge' if last else 'eq'} {index} ]; then {works}; "
            f'cat "{folder}/out{index}" >&2; exit {status}; fi'
        )
    (folder / name).write_text("\n".join(lines))
    (folder / name).chmod(0o755)


def _run(script: str, tools: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"}
    return subprocess.run(
        ["/bin/sh", "-c", script], env=env, capture_output=True, text=True, timeout=30
    )


@pytest.fixture
def places(tmp_path: Path) -> tuple[Path, Path, Path]:
    source, target, tools = tmp_path / "from", tmp_path / "to", tmp_path / "tools"
    for folder in (source / ".git", target, tools):
        folder.mkdir(parents=True)
    (source / "kept").write_text("kept")
    return source, target, tools


@pytest.mark.parametrize(
    ("attempts", "copied"),
    [
        ([(GONE, 1)], True),
        ([([REPLACED], 1), (GONE, 1)], True),
        ([([REPLACED], 1)], False),
        ([([*GONE, FULL], 1)], False),
        # BusyBox's cp and a folder deleted before it was opened; the second time it is copied.
        ([([], 1), ([], 0)], True),
        # Killed for memory after files had gone: what is there is not the workspace.
        ([(GONE, 137)], False),
        ([([], 1)], False),
        (
            [(["cp: can't create '/to/kept': No such file or directory"], 1)],
            False,
        ),
        ([(["cp: can't open './secret': Permission denied"], 1)], False),
    ],
)
def test_a_copy_fails_only_for_what_is_not_the_workspace_moving_on(
    places: tuple[Path, Path, Path], attempts: list[tuple[list[str], int]], copied: bool
) -> None:
    source, target, tools = places
    # What an earlier attempt left, read-only as git's objects are, must not reach the result.
    works = f'[ ! -e "{target}/left" ] || echo "cp: left over" >&2; '
    works += f'mkdir "{target}/left"; echo x >"{target}/left/f"; chmod 555 "{target}/left"; '
    works += f'mkdir "{target}/.git"'
    _tool(tools, "cp", attempts, works)

    done = _run(copy_script(str(source), str(target)), tools)

    assert (done.returncode == 0) is copied, (done.stdout, done.stderr)
    if copied:
        report = parse_copy_report(done.stdout)
        assert (report.files, report.is_repository) == (1, True)
    else:
        assert done.stderr.strip(), "a failure says why"


@pytest.mark.parametrize(
    ("attempts", "archived"),
    [
        (
            [
                (["tar: short read"], 1),
                (["tar: ./t1: No such file or directory", "tar: error exit delayed from previous errors"], 1),
            ],
            True,
        ),
        ([(["tar: ./t1: File removed before we read it", "tar: .: file changed as we read it"], 1)], True),
        ([(["tar: ./t1: No such file or directory", "tar: write error: No space left on device"], 1)], False),
        ([(["tar: short read"], 1)], False),
    ],
)  # fmt: skip
def test_an_archive_exists_only_when_it_is_whole(
    places: tuple[Path, Path, Path], attempts: list[tuple[list[str], int]], archived: bool
) -> None:
    source, target, tools = places
    _tool(tools, "tar", attempts, 'echo data >"$2"')

    done = _run(archive_script(str(source), f"{target}/a.tgz"), tools)

    assert (done.returncode == 0) is archived, done.stderr
    assert [path.name for path in target.iterdir()] == (["a.tgz"] if archived else [])


def test_a_folder_that_cannot_be_read_is_not_taken_for_one_that_went(
    places: tuple[Path, Path, Path],
) -> None:
    source, target, tools = places
    closed = source / "closed"
    closed.mkdir(mode=0o000)
    if os.access(closed, os.R_OK):
        pytest.skip("root reads every folder")
    _tool(tools, "cp", [(GONE, 1)], ":")

    done = _run(copy_script(str(source), str(target)), tools)

    assert done.returncode == 1
    assert "closed: Permission denied" in done.stderr.replace("'", "")


def test_an_ordinary_workspace_is_copied_and_archived_whole(
    places: tuple[Path, Path, Path],
) -> None:
    source, target, tools = places
    (source / 'it\'s a "name"').write_bytes(b"\x00\xff")
    (source / "link").symlink_to("kept")
    (source / "deep" / "er").mkdir(parents=True)

    done = _run(copy_script(str(source), str(target)), tools)
    archived = _run(archive_script(str(source), f"{tools}/a.tgz"), tools)

    assert done.returncode == archived.returncode == 0, (done.stderr, archived.stderr)
    assert sorted(p.name for p in target.iterdir()) == sorted(p.name for p in source.iterdir())
    assert (target / "link").is_symlink()
    assert parse_copy_report(done.stdout).is_repository
