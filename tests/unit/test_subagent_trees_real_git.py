"""A subagent's own tree, on real git: it cannot write the parent's files by path, it finds the
installed dependencies, a setup that fails or is stopped leaves nothing behind, and nothing of a
merged or empty child stays in the repository."""

# ruff: noqa: F811  (the imported fixtures are named again as parameters)
from __future__ import annotations

import asyncio
import subprocess
from typing import Any

import pytest
from agent_core import subagent_worktree as isolation

from specifications.interfaces.agent import (
    SubagentConfig,
    SubagentTaskRequest,
    SubagentTaskResult,
)
from specifications.interfaces.sandbox import ExecResult, SandboxStatus
from tests.unit.test_subagent_branches_real_git import (  # noqa: F401  (fixtures)
    LINES,
    REPO,
    Delegation,
    session_id,
    while_the_child_works,
    work,
)

GONE = (SandboxStatus.NON_EXISTENT, SandboxStatus.DESTROYED)


async def run_child(
    work: Delegation,
    mode: str,
    *calls: tuple[str, dict[str, Any]],
    events: asyncio.Queue[Any] | None = None,
) -> SubagentTaskResult:
    work.runner.configs = {
        "implementer": SubagentConfig(
            id="implementer",
            name="Implementer",
            role_title="Coder",
            description="Writes code",
            system_prompt="You code.",
            whitelisted_tools=[
                "bash_exec",
                "file_write",
                "file_edit",
                "apply_patch",
                "repo_foreach",
                "run_tests",
            ],
            isolation=mode,
        )
    }
    work.model.script = list(calls)
    work.model.issued = 0
    result: SubagentTaskResult = await work.runner.run(
        SubagentTaskRequest(role="implementer", task="Implement it"),
        session_id=work.session,
        event_queue=events,
    )
    return result


def shell(command: str) -> tuple[str, dict[str, Any]]:
    return ("bash_exec", {"command": command})


def refs(work: Delegation) -> list[str]:
    found = work.git("for-each-ref", "--format=%(refname)").splitlines()
    return [ref for ref in found if "subagent" in ref]


async def test_two_sides_adding_the_same_file_are_shown_both_versions(work: Delegation) -> None:
    while_the_child_works(
        work, lambda: (work.repo / "added.txt").write_text("the parent's version\n") and None
    )
    result = await run_child(
        work, "worktree", shell('echo "the child\'s version" > added.txt; perl -pi -e 1 a.txt')
    )
    before = work.git("status", "--porcelain")

    said = await work.merge(result.subagent_id)

    assert "Not merged" in said, said
    assert "the child's version" in said and "the parent's version" in said, said
    assert (work.repo / "added.txt").read_text() == "the parent's version\n"
    assert work.git("status", "--porcelain") == before


async def test_a_child_naming_the_parents_files_by_path_changes_its_own(
    work: Delegation,
) -> None:
    result = await run_child(
        work,
        "worktree",
        ("file_write", {"path": f"{REPO}/written.txt", "content": "w\n"}),
        (
            "file_edit",
            {"path": f"{REPO}/a.txt", "target_block": "line 12\n", "replacement_block": "twelve\n"},
        ),
        shell(f"cd {REPO} && echo shell > shell.txt"),
        ("bash_exec", {"command": "echo cwd > cwd.txt", "cwd": REPO}),
        shell(
            f"cat > {REPO}/doc.md <<'EOF'\nIt is cloned at {REPO}.\nEOF\necho ok >> {REPO}/doc.md"
        ),
        ("run_tests", {"command": f"cd {REPO} && echo tested > tested.txt"}),
        ("repo_foreach", {"command": "echo each > each.txt"}),
    )

    assert sorted(result.changed_files or []) == [
        "a.txt",
        "cwd.txt",
        "doc.md",
        "each.txt",
        "shell.txt",
        "tested.txt",
        "written.txt",
    ], result.summary
    assert (work.repo / "a.txt").read_text() == LINES
    assert not list(work.repo.glob("[!a]*.*")), "the parent's tree is untouched"
    assert "own tree changed" not in result.summary
    written = work.git("show", f"{result.branch}:doc.md")
    assert "worktrees" not in written, "what a heredoc writes into a file is left as written"
    assert written.endswith("ok")


async def test_a_patch_of_two_files_and_a_named_folder_stay_in_the_childs_tree(
    work: Delegation,
) -> None:
    diff = "".join(
        f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1 @@\n+by the child\n"
        for name in (f"{REPO}/one.txt", "two.txt")
    ).replace("b//", "/")
    result = await run_child(
        work,
        "worktree",
        ("apply_patch", {"patch_content": diff}),
        ("bash_exec", {"command": "echo child > three.txt", "cwd": REPO}),
    )
    names = ("one.txt", "two.txt", "three.txt")
    assert not [name for name in names if (work.repo / name).exists()], "the parent's tree"
    assert sorted(result.changed_files or []) == sorted(names), result


async def test_a_write_that_reaches_the_parents_tree_anyway_is_reported(work: Delegation) -> None:
    result = await run_child(work, "worktree", shell('up=../../..; echo x > "$up/app/leak.txt"'))

    assert (work.repo / "leak.txt").exists(), "the shell built the path by itself"
    assert "own tree changed" in result.summary and "leak.txt" in result.summary


async def test_a_worktree_has_the_installed_dependencies_and_never_commits_them(
    work: Delegation,
) -> None:
    (work.repo / ".gitignore").write_text("node_modules/\n.venv\nweb/vendor/\n")
    for folder in ("node_modules/left-pad", ".venv/bin", "web/vendor/lib"):
        (work.repo / folder).mkdir(parents=True)
        (work.repo / folder / "installed").write_text("yes\n")
    (work.repo / "web" / "index.js").write_text("x\n")

    result = await run_child(
        work,
        "worktree",
        shell(
            "cat node_modules/left-pad/installed .venv/bin/installed web/vendor/lib/installed "
            "> found.txt && git add -A"
        ),
    )

    assert result.changed_files == ["found.txt"], result.summary
    assert work.git("show", f"{result.branch}:found.txt") == "yes\nyes\nyes"
    system = work.model.requests[0].messages[0].content
    assert "node_modules" in system and "do not install" in system
    # Removing the child's tree removed the links, never what they point at.
    assert (work.repo / "node_modules" / "left-pad" / "installed").read_text() == "yes\n"
    assert (work.repo / ".venv" / "bin" / "installed").read_text() == "yes\n"


PYPROJECT = """[project]
name = "demo"
version = "0.1"
requires-python = ">=3.12"
[build-system]
requires = ["uv_build"]
build-backend = "uv_build"
"""


def done(work: Delegation, *command: str) -> str:
    ran = subprocess.run(command, cwd=work.repo, check=True, capture_output=True, text=True)
    return ran.stdout.strip()


@pytest.mark.parametrize("lock", ["kept", "removed"])
async def test_a_childs_uv_run_never_repoints_the_parents_environment(
    work: Delegation, lock: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for ours in ("UV_FROZEN", "UV_LOCKED"):  # set by CI for this repository, not for the demo
        monkeypatch.delenv(ours, raising=False)
    (work.repo / ".gitignore").write_text(".venv\n__pycache__/\n")
    (work.repo / "pyproject.toml").write_text(PYPROJECT)
    source = work.repo / "src" / "demo" / "__init__.py"
    source.parent.mkdir(parents=True)
    source.write_text("X = 'parent'\n")
    done(work, "uv", "sync", "--offline", "-q")
    if lock == "removed":  # The install from the repository is then the only sign.
        (work.repo / "uv.lock").unlink()
    work.git("add", "-A")
    work.git("commit", "-qm", "a uv project")

    result = await run_child(
        work,
        "worktree",
        shell(
            "echo \"X = 'child'\" > src/demo/__init__.py && "
            "uv run --offline -q python -c 'import demo; print(demo.X)' > found.txt"
        ),
    )

    assert work.git("show", f"{result.branch}:found.txt") == "child", result.summary
    python = str(work.repo / ".venv" / "bin" / "python")
    assert done(work, python, "-c", "import demo; print(demo.X)") == "parent"
    assert "Not linked from the main tree (.venv)" in work.model.requests[0].messages[0].content


async def test_a_worktrees_composer_autoloader_is_its_own(work: Delegation) -> None:
    (work.repo / ".gitignore").write_text("vendor/\n")
    parts = ["vendor/autoload.php", "vendor/composer/installed.json", "vendor/bin/phpunit"]
    parts.append("vendor/acme/lib/x")
    for part in parts:
        (work.repo / part).parent.mkdir(parents=True, exist_ok=True)
        (work.repo / part).write_text("x\n")

    result = await run_child(
        work,
        "worktree",
        shell(
            f"for f in {' '.join(parts)}; do case $(realpath $f) in "
            "*/worktrees/*) echo own;; *) echo main;; esac; done > found.txt"
        ),
    )

    # PHP resolves links before ``__DIR__``: what finds the sources must really be in the tree.
    assert work.git("show", f"{result.branch}:found.txt").split() == ["own", "own", "own", "main"]
    assert (work.repo / "vendor" / "composer" / "installed.json").read_text() == "x\n"


async def test_the_trees_path_a_command_wrote_is_merged_as_the_main_trees(
    work: Delegation,
) -> None:
    result = await run_child(
        work,
        "worktree",
        shell(f"echo ROOT={REPO} >> a.txt && echo ROOT={REPO} > 'new é.env'"),
    )

    assert (await work.merge(result.subagent_id)).startswith("Merged")
    for name in ("a.txt", "new é.env"):
        written = (work.repo / name).read_text().splitlines()[-1]
        assert written.endswith("/app") and "worktrees" not in written, written


async def test_a_merged_or_empty_child_leaves_no_ref(work: Delegation) -> None:
    idle = await run_child(work, "worktree", shell("true"))
    assert idle.changed_files == [] and refs(work) == [], refs(work)

    result = await run_child(work, "worktree", shell("echo f > f.txt"))
    assert f"refs/heads/{result.branch}" in refs(work)
    assert (await work.merge(result.subagent_id)).startswith("Merged")
    assert refs(work) == []


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
@pytest.mark.parametrize("how", ["fails", "is stopped"])
async def test_a_setup_that_does_not_finish_leaves_nothing_and_says_so(
    work: Delegation, monkeypatch: pytest.MonkeyPatch, mode: str, how: str
) -> None:
    reached = asyncio.Event()

    async def interrupt() -> None:
        reached.set()
        if how == "fails":
            raise RuntimeError("no space left on device")
        await asyncio.Event().wait()

    if mode == "sandbox":

        async def seed(driver: Any, parent: str, spec: Any) -> None:
            await work.sandboxes.seed(driver, parent, spec)
            await interrupt()

        monkeypatch.setattr(isolation, "seed_workspace_from", seed)
    else:
        ran = work.sandboxes.exec_command

        async def exec_command(sid: str, command: str, *a: Any, **k: Any) -> ExecResult:
            done = await ran(sid, command, *a, **k)
            if "worktree add" in command:
                await interrupt()
            return done

        monkeypatch.setattr(work.sandboxes, "exec_command", exec_command)
    events: asyncio.Queue[Any] = asyncio.Queue()
    child = asyncio.create_task(run_child(work, mode, events=events))
    await asyncio.wait_for(reached.wait(), 30)
    if how == "is stopped":
        child.cancel()
        with pytest.raises(asyncio.CancelledError):
            await child
    else:
        result = await child
        assert result.status == "failed" and "no space left" in result.summary

    said = [events.get_nowait() for _ in range(events.qsize())]
    assert [e.event_type for e in said] == ["subagent_started", "subagent_completed"]
    assert said[-1].payload["status"] == ("failed" if how == "fails" else "cancelled")
    assert refs(work) == []
    assert not list((work.sandboxes.folder(work.session) / ".majordome").glob("worktrees/*"))
    child_id = isolation.child_sandbox_id(work.session, said[0].payload["subagent_id"])
    assert await work.sandboxes.get_status(child_id) in GONE
