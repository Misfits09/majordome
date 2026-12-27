"""The file tools keep a file exactly: size, encoding, line endings and every line shown.

They run against a real shell through the Kubernetes driver's own ``read_file`` and
``write_file``, with a command's output cut at the cap the drivers apply.
"""

from __future__ import annotations

import glob
import hashlib
import os
import pathlib
import re
import shlex
import shutil
import subprocess
from dataclasses import replace
from typing import Any

import pytest
from agent_core.tools import tier2
from agent_core.tools.code_search import search_code
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.utils import BoundedOutput

from specifications.interfaces.sandbox import ExecResult
from tests.support.local_git_driver import LocalShellDriver


class _SandboxShell(LocalShellDriver):
    """A real shell, as strict as a sandbox's."""

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        # The sandbox's ``sh`` is dash or busybox, stricter than the bash a Mac calls ``sh``.
        if dash := shutil.which("dash"):
            command = f"{dash} -c {shlex.quote(command)}"
        return await super().exec_command(session_id, command, *a, **k)


class _ClampedShell(_SandboxShell):
    """A real shell whose output is bounded as a driver's is."""

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        result = await super().exec_command(session_id, command, *a, **k)
        kept = BoundedOutput()
        kept.append(result.stdout)
        return replace(result, stdout=kept.text())


@pytest.fixture
def workspace(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


@pytest.fixture
def registry(workspace: pathlib.Path, tmp_path: pathlib.Path) -> ToolRegistry:
    driver = _ClampedShell(workspace, tmp_path / "shim")
    return ToolRegistry(driver=driver, session_id="s")  # type: ignore[arg-type]


def _digest(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def test_a_large_file_is_edited_and_patched_without_losing_a_line(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    lines = [f"row {number:07d} of the fixture, padded to forty bytes" for number in range(60_000)]
    target = workspace / "big.txt"
    target.write_text("\n".join(lines) + "\n")
    assert target.stat().st_size > 2_500_000

    edited = await registry.call_tool(
        "file_edit",
        {"path": "big.txt", "target_block": lines[30_000], "replacement_block": "changed"},
    )
    patched = await registry.call_tool(
        "apply_patch",
        {"path": "big.txt", "patch_content": f"@@ -50001 +50001 @@\n-{lines[50_000]}\n+patched\n"},
    )

    assert "Successfully edited" in edited and "successfully applied" in patched
    lines[30_000], lines[50_000] = "changed", "patched"
    assert _digest(target) == hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("file_edit", {"target_block": "old", "replacement_block": "new"}),
        ("apply_patch", {"patch_content": "@@ -1 +1 @@\n-old\n+new\n"}),
        ("apply_patch", {"patch_content": "--- a/{0}\n+++ b/{0}\n@@ -1 +1 @@\n-old\n+new\n"}),
        ("file_write", {"content": "new\n"}),
    ],
)
async def test_changing_a_file_through_a_link_changes_the_file_it_names(
    registry: ToolRegistry,
    workspace: pathlib.Path,
    tool: str,
    arguments: dict[str, str],
) -> None:
    folder = workspace / "my repo"
    (folder / "docs").mkdir(parents=True)
    (folder / "docs" / "AGENTS.md").write_text("old\n")
    (folder / "CLAUDE.md").symlink_to("docs/AGENTS.md")
    path = "my repo/CLAUDE.md"

    answer = await registry.call_tool(
        tool, {"path": path, **{name: text.format(path) for name, text in arguments.items()}}
    )

    assert "Error" not in answer, answer
    assert (folder / "CLAUDE.md").is_symlink()
    assert (folder / "docs" / "AGENTS.md").read_text() == "new\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write to any file")
async def test_a_link_opens_no_file_the_sandbox_user_cannot_write(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    (workspace / "system").write_text("old\n")
    (workspace / "system").chmod(0o444)
    (workspace / "shadow").symlink_to("system")

    answer = await registry.call_tool("file_write", {"path": "shadow", "content": "new\n"})

    assert answer.startswith("Error") and "ermission denied" in answer, answer
    assert (workspace / "system").read_text() == "old\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read any file")
async def test_a_file_that_cannot_be_read_is_never_said_to_be_new(
    workspace: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    (workspace / "secret").write_text("old\n")
    (workspace / "secret").chmod(0o200)

    said, diff = await tier2.file_write(
        _ClampedShell(workspace, tmp_path / "shim"), "s", "secret", "new\n"
    )

    assert "Successfully wrote" in said and diff is None


@pytest.mark.parametrize("path", ["loop", "docs", "to-docs"])
async def test_what_is_not_a_file_is_not_written_over(
    registry: ToolRegistry, workspace: pathlib.Path, path: str
) -> None:
    (workspace / "docs").mkdir()
    (workspace / "docs" / "kept.md").write_text("kept\n")
    (workspace / "to-docs").symlink_to("docs")
    (workspace / "loop").symlink_to("loop")

    answer = await registry.call_tool("file_write", {"path": path, "content": "x\n"})

    assert answer.startswith("Error"), answer
    assert (workspace / "loop").is_symlink() and (workspace / "to-docs").is_symlink()
    assert (workspace / "docs" / "kept.md").read_text() == "kept\n"


async def test_a_file_over_the_limit_is_shown_in_ranges_and_never_changed(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    target = workspace / "huge.log"
    target.write_text("line of a very large log\n" * 499_999 + "its last\rline\n")
    before = _digest(target)

    for name, arguments in (
        ("file_edit", {"target_block": "line", "replacement_block": "x"}),
        ("apply_patch", {"patch_content": "@@ -1 +1 @@\n-line of a very large log\n+x\n"}),
    ):
        answer = await registry.call_tool(name, {"path": "huge.log", **arguments})
        assert "larger than the 10 MB" in answer, answer
    first = await registry.call_tool("file_read", {"path": "huge.log"})
    end = await registry.call_tool("file_read", {"path": "huge.log", "start_line": 499_999})
    assert "call file_read with start_line=401 to continue" in first
    assert "500000\tits last\rline\n" in end and "end of file" in end
    assert _digest(target) == before


@pytest.mark.parametrize("width", [20, 300])
async def test_following_the_footers_returns_every_line_of_a_file(
    registry: ToolRegistry, workspace: pathlib.Path, width: int
) -> None:
    lines = [f"{number:04d}-" + "x" * width for number in range(1, 1001)]
    (workspace / "long.py").write_text("\n".join(lines) + "\n")

    seen: list[str] = []
    start = 1
    for _ in range(40):
        answer = await registry.call_tool("file_read", {"path": "long.py", "start_line": start})
        assert "hidden" not in answer
        shown = re.findall(r"^ *(\d+)\t(.*)$", answer, re.MULTILINE)
        footer = re.search(r"lines (\d+)-(\d+) of 1000", answer)
        assert footer is not None
        assert [int(number) for number, _ in shown] == list(
            range(int(footer[1]), int(footer[2]) + 1)
        )
        seen += [text for _, text in shown]
        following = re.search(r"start_line=(\d+) to continue", answer)
        if following is None:
            break
        start = int(following[1])

    assert seen == lines


@pytest.mark.parametrize("encoding", ["latin-1", "utf-16"])
async def test_a_file_that_is_not_utf8_is_never_rewritten(
    registry: ToolRegistry, workspace: pathlib.Path, encoding: str
) -> None:
    target = workspace / "legacy.properties"
    target.write_bytes("name = café\nother = 1\n".encode(encoding))
    before = target.read_bytes()

    read = await registry.call_tool("file_read", {"path": "legacy.properties"})
    edited = await registry.call_tool(
        "file_edit",
        {"path": "legacy.properties", "target_block": "other = 1", "replacement_block": "o = 2"},
    )
    patched = await registry.call_tool(
        "apply_patch",
        {"path": "legacy.properties", "patch_content": "@@ -2 +2 @@\n-other = 1\n+other = 2\n"},
    )

    rewritten = await registry.call_tool(
        "file_write", {"path": "legacy.properties", "content": read.split("\n[")[0]}
    )

    assert "is not UTF-8" in read and "\ufffd" in read
    assert "not UTF-8" in edited and "not UTF-8" in patched
    assert "nothing was written" in rewritten
    assert target.read_bytes() == before


async def test_edits_and_patches_keep_a_files_own_line_endings(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    target = workspace / "windows.cs"
    original = "\ufeffone\r\ntwo\x0cstill two\r\nthree\x85still three\r\nfour\r\nfive"
    target.write_bytes(original.encode())

    await registry.call_tool(
        "file_edit",
        {"path": "windows.cs", "target_block": "one\nalso", "replacement_block": "x"},
    )
    assert target.read_bytes() == original.encode()
    await registry.call_tool(
        "file_edit",
        {
            "path": "windows.cs",
            "target_block": "three\x85still three\nfour",
            "replacement_block": "3\x854\nfour\nfour and a half",
        },
    )
    patch = "--- a/windows.cs\n+++ b/windows.cs\n@@ -1,2 +1,2 @@\n-one\n+1\n two\x0cstill two\n"
    await registry.call_tool("apply_patch", {"path": "windows.cs", "patch_content": patch})

    expected = "\ufeff1\r\ntwo\x0cstill two\r\n3\x854\r\nfour\r\nfour and a half\r\nfive"
    assert target.read_bytes() == expected.encode()


@pytest.mark.parametrize(
    "target_block",
    ["using A;\nusing B;", "using A;  ", "\ufeffusing A;\nusing B;"],
    ids=["crlf block", "trailing space", "block copied with the mark"],
)
async def test_an_edit_of_the_first_line_keeps_the_byte_order_mark(
    registry: ToolRegistry, workspace: pathlib.Path, target_block: str
) -> None:
    target = workspace / "Program.cs"
    target.write_bytes("\ufeffusing A;\r\nusing B;\r\n".encode())

    answer = await registry.call_tool(
        "file_edit",
        {"path": "Program.cs", "target_block": target_block, "replacement_block": "using C;"},
    )

    assert "Successfully edited" in answer, answer
    assert target.read_bytes().startswith("\ufeffusing C;\r\n".encode())
    assert target.read_bytes().count("\ufeff".encode()) == 1


@pytest.mark.parametrize(
    ("before", "patch", "after"),
    [
        pytest.param(
            "- \nitem\n", "@@ -1,2 +1 @@\n-- \n item\n", "item\n", id="an empty list item"
        ),
        pytest.param(
            "select 1;\n-- \n-- old\nfrom t;\n",
            "@@ -1,4 +1,3 @@\n select 1;\n--- \n--- old\n+-- new\n from t;\n",
            "select 1;\n-- new\nfrom t;\n",
            id="sql comments",
        ),
        pytest.param(
            "a\n- \n",
            "@@ -1,2 +1 @@\n a\n-- \n",
            "a\n",
            id="the last line of the patch",
        ),
        pytest.param(
            "a\n",
            "@@ -1 +1 @@\n-a\n+b\n-- \n2.39.5 (Apple Git-154)\n",
            "b\n",
            id="the signature of format-patch",
        ),
    ],
)
async def test_a_removed_line_starting_with_a_dash_is_not_taken_for_a_signature(
    registry: ToolRegistry, workspace: pathlib.Path, before: str, patch: str, after: str
) -> None:
    target = workspace / "f.sql"
    target.write_text(before)

    answer = await registry.call_tool("apply_patch", {"path": "f.sql", "patch_content": patch})

    assert "successfully applied" in answer, answer
    assert target.read_text() == after


async def test_a_removed_comment_is_counted_as_a_removed_line(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    (workspace / "q.sql").write_text("select 1;\n-- old\n")

    answer = await registry.call_tool(
        "file_edit", {"path": "q.sql", "target_block": "-- old\n", "replacement_block": ""}
    )

    assert "(+0/-1)" in answer, answer


async def test_reading_a_folder_says_it_is_one(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    (workspace / "sub").mkdir()

    answer = await registry.call_tool("file_read", {"path": "sub"})

    assert answer.startswith("Error") and "is a folder" in answer, answer


ORIGINAL = "".join(f"line {number}\n" for number in range(1, 41))


def _patched(**changes: str) -> str:
    return "".join(f"{changes.get(f'l{n}', f'line {n}')}\n" for n in range(1, 41))


@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        pytest.param(
            "@@ -2 +2 @@\n-line 2\n+two\n@@ def somewhere @@\n line 29\n-line 30\n+thirty\n",
            _patched(l2="two", l30="thirty"),
            id="a header without line numbers",
        ),
        pytest.param(
            "@@ -10,0 +11 @@\n+inserted\n",
            ORIGINAL.replace("line 10\n", "line 10\ninserted\n"),
            id="an insertion without context",
        ),
        pytest.param(
            "@@ -5,2 +5,2 @@\n-line 25\n+moved\n line 26\n",
            _patched(l25="moved"),
            id="line numbers far off",
        ),
    ],
)
def test_every_hunk_lands_where_it_belongs(patch: str, expected: str) -> None:
    from sandbox_driver.patcher import patch_text

    assert patch_text(ORIGINAL, patch) == expected


def test_an_empty_context_line_may_omit_its_space() -> None:
    from sandbox_driver.patcher import patch_text

    source = "def a():\n\n    return 1\n"
    patch = "@@ -1,3 +1,3 @@\n def a():\n\n-    return 1\n+    return 2\n\n"

    assert patch_text(source, patch) == "def a():\n\n    return 2\n"


@pytest.mark.parametrize("context", [0, 3])
def test_a_diff_from_git_applies_as_git_wrote_it(tmp_path: pathlib.Path, context: int) -> None:
    from sandbox_driver.patcher import patch_text

    before = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\nk\nl\nlast"
    after = "new first\na\nb\nc\nd\ne2\nf\ng\nh\nj\nk\nl\nlast\nappended\n"
    (tmp_path / "before").write_text(before)
    (tmp_path / "after").write_text(after)
    diff = subprocess.run(
        ["git", "diff", "--no-index", f"-U{context}", "before", "after"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    ).stdout

    assert patch_text(before, diff) == after


@pytest.mark.parametrize(
    ("patch", "says"),
    [
        ("@@ -2 +2 @@\n-line 2\n+two\n@@ -9 +9 @@\n-nine\n+9\n", "hunk 2 of 2"),
        ("@@ -2 +2 @@\n-line 2\n+two\n@@ -9 +9 @@\nline 9\n-line 10\n", "starts with neither"),
        ("@@ @@\n+nowhere\n", "no place for its lines"),
    ],
)
async def test_a_patch_that_cannot_apply_whole_changes_nothing(
    registry: ToolRegistry, workspace: pathlib.Path, patch: str, says: str
) -> None:
    target = workspace / "f.txt"
    target.write_text(ORIGINAL)

    answer = await registry.call_tool("apply_patch", {"path": "f.txt", "patch_content": patch})

    assert "unchanged" in answer and says in answer, answer
    assert target.read_text() == ORIGINAL


_ONE = "--- a/a.py\n+++ b/a.py\n@@ -2 +2 @@\n-x\n+y\n"
_OTHER = "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-A = 1\n+A = 2\n"
_GIT = "diff --git a/{0} b/{0}\nindex 1234567..89abcde 100644\n"


_BOTH = [
    pytest.param(_GIT.format("a.py") + _ONE + _GIT.format("b.py") + _OTHER, id="git"),
    pytest.param(_ONE + _OTHER, id="markers"),
    pytest.param(_ONE + "\n" + _OTHER, id="a blank line between"),
    pytest.param(_OTHER + _ONE, id="the other file first"),
    pytest.param(f"```diff\n{_ONE}```\n```diff\n{_OTHER}```\n", id="fences"),
    pytest.param((_ONE + _OTHER).replace("\n", "\r\n"), id="crlf"),
]


@pytest.mark.parametrize("patch", _BOTH)
async def test_a_path_takes_only_its_own_section_of_a_patch_of_two_files(
    registry: ToolRegistry, workspace: pathlib.Path, patch: str
) -> None:
    for name in ("a.py", "b.py"):
        (workspace / name).write_text("A = 1\nx\n")

    answer = await registry.call_tool("apply_patch", {"path": "a.py", "patch_content": patch})

    assert "successfully applied to 'a.py'" in answer, answer
    assert (workspace / "a.py").read_text() == "A = 1\ny\n"
    assert (workspace / "b.py").read_text() == "A = 1\nx\n"


@pytest.mark.parametrize(
    "patch",
    [
        pytest.param(_ONE + "-- \n2.39.5\n\n" + _GIT.format("b.py") + _OTHER, id="mails"),
        pytest.param(
            "*** Update File: a.py\n@@\n-x\n+y\n*** Update File: b.py\n@@\n-A = 1\n+A = 2\n",
            id="envelope",
        ),
    ],
)
async def test_a_patch_of_two_files_never_lands_in_one(
    registry: ToolRegistry, workspace: pathlib.Path, patch: str
) -> None:
    for name in ("a.py", "b.py"):
        (workspace / name).write_text("A = 1\nx\n")

    refused = await registry.call_tool("apply_patch", {"path": "a.py", "patch_content": patch})

    assert "unchanged" in refused and "one file at a time" in refused, refused
    assert (workspace / "a.py").read_text() == "A = 1\nx\n"


@pytest.mark.parametrize(
    ("before", "patch"),
    [
        pytest.param(
            "# T\nold\n```sh\nrm x\n",
            "@@ -1,5 +1,5 @@\n # T\n-old\n+new\n```sh\n-rm x\n+rm y\n",
            id="a fence",
        ),
        pytest.param(
            "# T\nold\n```sh\nrm x\n",
            "@@\n # T\n-old\n+new\n```sh\n-rm x\n+rm y\n",
            id="a fence and no line numbers",
        ),
        pytest.param(
            "old\n*** note\nx\n", "@@ -1,2 +1,2 @@\n-old\n+new\n*** note\n-x\n", id="stars"
        ),
        pytest.param(
            "a\n- \nfoo\n", "@@ -1,3 +1,2 @@\n a\n-- \nfoo\n", id="an empty item, then text"
        ),
    ],
)
async def test_no_change_is_left_out_of_a_patch_reported_as_applied(
    registry: ToolRegistry, workspace: pathlib.Path, before: str, patch: str
) -> None:
    (workspace / "f.md").write_text(before)

    answer = await registry.call_tool("apply_patch", {"path": "f.md", "patch_content": patch})

    assert "unchanged" in answer, answer
    assert (workspace / "f.md").read_text() == before


_CHUNK = "-old\n+new\n"
_NAMES = "--- a/f\n+++ b/f\n"


@pytest.mark.parametrize(
    "above",
    [
        pytest.param(_CHUNK, id="alone"),
        pytest.param(_NAMES + _CHUNK, id="after the names"),
        pytest.param(_GIT.format("f") + _NAMES + " # T\n" + _CHUNK, id="after git's names"),
        pytest.param(_NAMES + "+new\n", id="an added line"),
        pytest.param(_NAMES + "--- old\n+++ new\n", id="like names, after the names"),
        pytest.param(_CHUNK + _NAMES, id="before the names"),
        pytest.param(f"*** Begin Patch\n*** Update File: f\n{_CHUNK}", id="envelope"),
    ],
)
async def test_a_change_above_the_first_hunk_header_is_never_dropped(
    registry: ToolRegistry, workspace: pathlib.Path, above: str
) -> None:
    before = "# T\nold\n-- old\nfoo\n"
    (workspace / "f").write_text(before)

    answer = await registry.call_tool(
        "apply_patch", {"path": "f", "patch_content": f"{above}@@\n-foo\n+bar\n"}
    )

    assert "unchanged" in answer and "Start every group of changes" in answer, answer
    assert (workspace / "f").read_text() == before


@pytest.mark.parametrize(
    "above",
    [
        pytest.param("Changes:\n- foo is bar\n+ faster\n\n" + _NAMES, id="a list"),
        pytest.param(
            "From 12ab Mon Sep 17\nSubject: [PATCH] bar\n\n- foo is bar\n---\n f | 2 +-\n\n"
            + _GIT.format("f")
            + _NAMES,
            id="a mailed commit",
        ),
        pytest.param("Index: f\n=====\n--- f\t(revision 1)\n+++ f\t(working copy)\n", id="svn"),
        pytest.param("+++ b/f\n", id="one name"),
    ],
)
def test_what_is_written_above_a_diff_does_not_stop_it(above: str) -> None:
    from sandbox_driver.patcher import patch_text

    assert patch_text("foo\n", f"{above}@@ -1 +1 @@\n-foo\n+bar\n") == "bar\n"


async def test_lines_that_read_like_file_names_are_changed_like_any_other(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    hunks = "@@ -1 +1 @@\n--- i;\n+++ i;\n@@ -3 +3 @@\n-b\n+c\n"
    (workspace / "f").write_text("-- i;\na\nb\n")

    answer = await registry.call_tool(
        "apply_patch", {"path": "f", "patch_content": f"{_NAMES}{hunks}"}
    )

    assert "Failed" not in answer, answer
    assert (workspace / "f").read_text() == "++ i;\na\nc\n"


@pytest.mark.parametrize("counts", ["@@ -2,2 +2,2 @@", "@@ -2,4 +2,4 @@", "@@ -2,9 +2 @@"])
@pytest.mark.parametrize(("old", "new"), [("a/", "b/"), ("", ""), ("./", "./")])
@pytest.mark.parametrize("other", ["b.py", "Makefile"])
async def test_a_file_is_taken_out_of_a_diff_whose_header_counts_too_many_lines(
    registry: ToolRegistry, workspace: pathlib.Path, counts: str, old: str, new: str, other: str
) -> None:
    diff = (_ONE.replace("@@ -2 +2 @@", counts) + _OTHER).replace("- a/", f"- {old}")
    diff = diff.replace("+ b/", f"+ {new}").replace("b.py", other)

    for path, result in (("a.py", "A = 1\ny\n"), (other, "A = 2\nx\n")):
        (workspace / path).write_text("A = 1\nx\n")
        answer = await registry.call_tool("apply_patch", {"path": path, "patch_content": diff})

        assert "successfully applied" in answer, answer
        assert (workspace / path).read_text() == result


@pytest.mark.parametrize(
    "diff",
    [
        pytest.param(
            _NAMES + "@@ -1 +1 @@\n-old\n+new\n" + _NAMES + "@@ -2 +2 @@\n-x\n+y\n", id="twice"
        ),
        pytest.param(_NAMES + "@@ -1 +1 @@\n-old\n+new\n@@ -2 +2 @@\n", id="cut short"),
        pytest.param("--- /dev/null\n+++ b/f\n+one\n+two\n", id="a new file without a hunk"),
        pytest.param("--- /dev/null\n+++ b/f\n@@ -0,0 +1,2 @@\n+one\ntwo\n", id="a line unmarked"),
    ],
)
async def test_a_section_that_would_lose_a_change_is_refused(
    registry: ToolRegistry, workspace: pathlib.Path, diff: str
) -> None:
    created = "/dev/null" in diff
    if not created:
        (workspace / "f").write_text("old\nx\n")

    answer = await registry.call_tool("apply_patch", {"path": "f", "patch_content": diff})

    assert answer.startswith("Failed"), answer
    assert (workspace / "f").exists() != created
    assert created or (workspace / "f").read_text() == "old\nx\n"


async def test_a_diff_converted_to_crlf_does_not_convert_the_files(
    registry: ToolRegistry, workspace: pathlib.Path
) -> None:
    (workspace / "a.py").write_text("A = 1\nx\n")
    created = "--- /dev/null\n+++ b/{0}\n@@ -0,0 +1,2 @@\n+one{1}\n+two{1}\n"
    diff = (_ONE + created.format("new.py", "")).replace("\n", "\r\n")

    for path, content in (("a.py", diff), ("new.py", diff), ("w.cs", created.format("w.cs", "\r"))):
        answer = await registry.call_tool("apply_patch", {"path": path, "patch_content": content})
        assert "Failed" not in answer, answer

    assert (workspace / "a.py").read_bytes() == b"A = 1\ny\n"
    assert (workspace / "new.py").read_bytes() == b"one\ntwo\n"
    assert (workspace / "w.cs").read_bytes() == b"one\r\ntwo\r\n", "a file that is CRLF itself"


_RG = pytest.param(
    True, marks=pytest.mark.skipif(not shutil.which("rg"), reason="needs ripgrep"), id="rg"
)
_PLAIN = pytest.param(False, id="without-rg")
_TREE = (
    "a.ts",
    "a.tsx",
    "foo.py",
    "barfoo.py",
    "x.ts",
    "src/a.ts",
    "src/x.ts",
    "src/deep/er/b.tsx",
    "src/deep/er/foo.py",
    "pkg/src/c.ts",
    "with space/d e.ts",
    "app/[id]/page.tsx",
    "app/i/page.tsx",
    "app/[user-id]/page.tsx",
    "app/[[...slug]]/page.tsx",
)


def _search_driver(tmp_path: pathlib.Path, with_rg: bool) -> LocalShellDriver:
    """A repository in a folder of the workspace, which is where commands start."""
    workspace = tmp_path / "ws"
    for relative in _TREE:
        target = workspace / "proj" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("needle\n")
    driver = _SandboxShell(workspace, tmp_path / "shim")
    if not with_rg:
        # As strict as BusyBox's: no long option, and none in a letter it does not know.
        grep = tmp_path / "shim" / "grep"
        grep.write_text(
            "#!/bin/sh\nfor each; do case $each in "
            '--) break;; --*) echo "unrecognized option: $each"; exit 1;; esac; done\n'
            'exec /usr/bin/grep "$@"\n'
        )
        grep.chmod(0o755)
        driver._path = f"{tmp_path / 'shim'}:/usr/bin:/bin"
    return driver


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
@pytest.mark.parametrize(
    "pattern", ["*.ts", "src/**/*.ts", "**/x.ts", "src/**/*.{ts,tsx}", "src/*.ts"]
)
async def test_grep_search_reads_a_glob_from_the_searched_folder(
    tmp_path: pathlib.Path, with_rg: bool, pattern: str
) -> None:
    driver = _search_driver(tmp_path, with_rg)

    out = await tier2.grep_search(
        driver,  # type: ignore[arg-type]
        "s",
        "needle",
        path="/workspace/proj",
        file_glob=pattern,
        files_only=True,
    )

    expected = [f"/workspace/proj/{p}" for p in _expected(tmp_path, pattern)]
    assert sorted(out.splitlines()) == expected


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
@pytest.mark.parametrize("path", [".", "proj", "/workspace/proj/", "linked", "proj/a.ts"])
async def test_grep_search_without_a_glob_reads_every_file_but_gits_own(
    tmp_path: pathlib.Path, with_rg: bool, path: str
) -> None:
    driver = _search_driver(tmp_path, with_rg)
    git = tmp_path / "ws" / "proj" / ".git"
    git.mkdir()
    (git / "config").write_text("needle\n")
    (tmp_path / "ws" / "linked").symlink_to("proj")

    out = await tier2.grep_search(driver, "s", "needle", path=path)  # type: ignore[arg-type]

    if path == "proj/a.ts":
        assert out == "1:needle"
        return
    base = {".": "./proj/", "proj": "proj/", "linked": "linked/"}.get(path, path)
    assert sorted(out.splitlines()) == sorted(f"{base}{each}:1:needle" for each in _TREE)


def _expected(tmp_path: pathlib.Path, pattern: str) -> list[str]:
    """The files Python's ``glob`` names; a pattern without a folder matches at any depth."""
    if "/" not in pattern:
        pattern = f"**/{pattern}"
    patterns = [pattern]
    if braces := re.search(r"\{([^}]*)\}", pattern):
        patterns = [pattern.replace(braces[0], option) for option in braces[1].split(",")]
    found: set[str] = set()
    for each in patterns:
        found.update(glob.glob(each, root_dir=tmp_path / "ws" / "proj", recursive=True))
    return sorted(found)


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
@pytest.mark.parametrize(
    "pattern",
    [
        "*.ts",
        "**/*.{ts,tsx}",
        "src/**/*.{ts,tsx}",
        "src/[xyz].ts",
        "src/[!x].ts",
        "**/foo.py",
        "src/**",
        "*/a.ts",
        "?.ts",
        "with space/*.ts",
    ],
)
async def test_glob_files_matches_what_the_pattern_says(
    tmp_path: pathlib.Path, with_rg: bool, pattern: str
) -> None:
    driver = _search_driver(tmp_path, with_rg)

    out = await tier2.glob_files(driver, "s", pattern, "/workspace/proj")  # type: ignore[arg-type]

    root = tmp_path / "ws" / "proj"
    expected = [p for p in _expected(tmp_path, pattern) if (root / p).is_file()]
    assert sorted(out.splitlines()) == [f"/workspace/proj/{p}" for p in expected]


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
@pytest.mark.parametrize("folder", ["/workspace", "/workspace/proj", "/workspace/proj/src"])
@pytest.mark.parametrize(
    "pattern",
    ["/workspace/proj/src/**/*.ts", "/workspace/**/src/*.ts", "proj/src/*.ts", "**/proj/src/*.ts"],
)
async def test_a_pattern_may_spell_out_the_way_to_the_searched_folder(
    tmp_path: pathlib.Path, with_rg: bool, folder: str, pattern: str
) -> None:
    driver = _search_driver(tmp_path, with_rg)

    listed = await tier2.glob_files(driver, "s", pattern, folder)  # type: ignore[arg-type]
    searched = await tier2.grep_search(
        driver,  # type: ignore[arg-type]
        "s",
        "needle",
        folder,
        pattern,
        files_only=True,
    )

    expected = ["/workspace/proj/src/a.ts", "/workspace/proj/src/x.ts"]
    if pattern == "/workspace/**/src/*.ts" and not folder.endswith("src"):
        expected.insert(0, "/workspace/proj/pkg/src/c.ts")
    assert sorted(listed.splitlines()) == expected
    assert sorted(searched.splitlines()) == expected


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
async def test_glob_files_looks_deeper_when_the_folder_itself_has_no_match(
    tmp_path: pathlib.Path, with_rg: bool
) -> None:
    driver = _search_driver(tmp_path, with_rg)

    out = await tier2.glob_files(driver, "s", "src/deep/**/*.py", "/workspace")  # type: ignore[arg-type]

    *files, note = out.splitlines()
    assert files == ["/workspace/proj/src/deep/er/foo.py"]
    assert "any depth" in note


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
async def test_searches_look_deeper_when_the_folder_itself_has_no_match(
    tmp_path: pathlib.Path, with_rg: bool
) -> None:
    driver = _search_driver(tmp_path, with_rg)
    (tmp_path / "ws/proj/src/r.ts").write_text("function needle() {}\n")
    where = {"path": "/workspace", "file_glob": "src/*.ts"}

    grep = await tier2.grep_search(driver, "s", "function needle", **where)  # type: ignore[arg-type]
    symbols = await search_code(driver, "s", "function needle", **where)  # type: ignore[arg-type]

    assert symbols.splitlines()[0] == "Definitions:"
    for out in (grep, symbols.partition("\n")[2]):
        found, note = out.splitlines()
        assert found.startswith("/workspace/proj/src/r.ts:1:") and "any depth" in note


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
@pytest.mark.parametrize(
    ("pattern", "folders"),
    [
        ("app/[id]/*.tsx", ["[id]", "i"]),
        ("app/\\[id\\]/*.tsx", ["[id]"]),
        ("app/[user-id]/*.tsx", ["[user-id]"]),
        ("app/[[...slug]]/*.tsx", ["[[...slug]]"]),
    ],
)
async def test_a_folder_named_in_brackets_is_found_by_its_name(
    tmp_path: pathlib.Path, with_rg: bool, pattern: str, folders: list[str]
) -> None:
    driver = _search_driver(tmp_path, with_rg)
    root = "/workspace/proj"

    listed = await tier2.glob_files(driver, "s", pattern, root)  # type: ignore[arg-type]
    searched = await tier2.grep_search(
        driver,
        "s",
        "needle",
        root,
        pattern,
        files_only=True,  # type: ignore[arg-type]
    )

    expected = sorted(f"{root}/app/{folder}/page.tsx" for folder in folders)
    assert sorted(listed.splitlines()) == expected
    assert sorted(searched.splitlines()) == expected


@pytest.mark.parametrize("with_rg", [_RG, _PLAIN])
@pytest.mark.parametrize("path", ["proj/src/a.ts", "./proj/src/a.ts", "/workspace/proj/src/a.ts"])
@pytest.mark.parametrize(
    ("pattern", "listed"),
    [("*.ts", True), ("a.ts", True), ("**/*.ts", True), ("src/*.ts", True), ("*.py", False)],
)
async def test_glob_files_takes_a_file_for_the_path(
    tmp_path: pathlib.Path, with_rg: bool, path: str, pattern: str, listed: bool
) -> None:
    driver = _search_driver(tmp_path, with_rg)

    out = await tier2.glob_files(driver, "s", pattern, path)  # type: ignore[arg-type]

    if listed:
        assert out.splitlines()[0] == path.removeprefix("./"), out
    else:
        assert out.startswith("No files matched"), out


@pytest.mark.skipif(not shutil.which("rg"), reason="needs ripgrep")
async def test_glob_files_says_when_ignored_files_match(tmp_path: pathlib.Path) -> None:
    driver = _search_driver(tmp_path, True)
    root = tmp_path / "ws" / "proj"
    (root / ".git").mkdir()
    (root / ".gitignore").write_text("generated/\n")
    (root / "generated").mkdir()
    (root / "generated" / "api.go").write_text("x\n")

    out = await tier2.glob_files(driver, "s", "**/*.go", "/workspace/proj")  # type: ignore[arg-type]

    assert "No files matched" in out and "generated/api.go" in out
