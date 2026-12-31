"""A subagent's work, from its own tree back into the session's, on real git: nothing it did is
lost, and merging it never damages what the parent has."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core import AsyncReActOrchestrator, ToolRegistry
from agent_core import subagent_worktree as isolation
from agent_core.context import ExecutionContext, current_execution_ctx
from api.services.sandbox_sessions import live_sessions
from api.services.session_purge import purge_session
from api.services.workspace_release import IdleWorkspace, release_idle_workspaces
from api.store import InMemorySessionStore
from api.turns import subagent_callbacks
from sandbox_driver.k8s_names import object_name

from specifications.interfaces.agent import (
    SubagentConfig,
    SubagentTaskRequest,
    SubagentTaskResult,
    TurnCallbacks,
    TurnPolicy,
)
from specifications.interfaces.sandbox import ExecResult, SandboxStatus, WorkspaceSpec
from specifications.interfaces.session import KEPT_SANDBOXES_KEY, SessionRecord
from tests.support.local_sandboxes import LocalSandboxes
from tests.turn_harness import ScriptedModel

SESSION = "session_parent"
REPO = "/workspace/app"
LINES = "".join(f"line {n}\n" for n in range(1, 21))


def spec_of(session_id: str) -> WorkspaceSpec:
    return WorkspaceSpec(
        session_id=session_id, tenant_org_id="o", tenant_user_id="u", container_image="i"
    )


@dataclass
class Delegation:
    sandboxes: LocalSandboxes
    model: ScriptedModel
    registry: ToolRegistry
    runner: Any
    session: str

    @property
    def repo(self) -> Path:
        return self.sandboxes.folder(self.session) / "app"

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    async def delegate(self, mode: str, *commands: str) -> SubagentTaskResult:
        """A child of its own tree runs ``commands`` in it and says it is done."""
        self.runner.configs = {
            "implementer": SubagentConfig(
                id="implementer",
                name="Implementer",
                role_title="Coder",
                description="Writes code",
                system_prompt="You code.",
                whitelisted_tools=["bash_exec"],
                isolation=mode,
            )
        }
        self.model.script = [("bash_exec", {"command": c}) for c in commands]
        self.model.issued = 0
        result: SubagentTaskResult = await self.runner.run(
            SubagentTaskRequest(role="implementer", task="Implement it"), session_id=self.session
        )
        return result

    async def merge(self, subagent_id: str) -> str:
        return str(
            await self.registry.call_tool("merge_subagent_branch", {"subagent_id": subagent_id})
        )

    async def child_status(self, result: SubagentTaskResult) -> SandboxStatus:
        child = isolation.child_sandbox_id(self.session, result.subagent_id)
        return await self.sandboxes.get_status(child)


@pytest.fixture
def session_id() -> str:
    return SESSION


@pytest.fixture
async def work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> AsyncIterator[Delegation]:
    sandboxes = LocalSandboxes(tmp_path)
    monkeypatch.setattr(isolation, "seed_workspace_from", sandboxes.seed)
    await sandboxes.ensure_workspace(spec_of(session_id))
    await sandboxes.start_sandbox(session_id)
    registry, model = ToolRegistry(driver=sandboxes, session_id=session_id), ScriptedModel()
    orchestrator = AsyncReActOrchestrator(gateway=model, registry=registry)
    made = Delegation(sandboxes, model, registry, orchestrator.subagent_runner, session_id)
    made.repo.mkdir()
    made.git("init", "-q", "-b", "main")
    made.git("config", "user.name", "Dev")
    made.git("config", "user.email", "dev@example.com")
    (made.repo / "a.txt").write_text(LINES)
    made.git("add", "-A")
    made.git("commit", "-qm", "base")

    async def child_spec(child_id: str) -> WorkspaceSpec:
        return spec_of(child_id)

    token = current_execution_ctx.set(
        ExecutionContext(
            session_id=session_id,
            event_queue=asyncio.Queue(),
            parent_model="test-model",
            active_repository=REPO,
            policy=TurnPolicy(permission_mode="auto"),
            callbacks=TurnCallbacks(subagent_sandbox_spec=child_spec),
        )
    )
    yield made
    current_execution_ctx.reset(token)


def change(line: int, text: str) -> str:
    return f'perl -pi -e "s/^line {line}$/{text}/" a.txt'


def while_the_child_works(work: Delegation, act: Callable[[], None]) -> None:
    """Run ``act`` in the session's tree once the child has its own."""
    ran = work.sandboxes.exec_command

    async def exec_command(session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        if "perl -pi" in command:
            act()
        return await ran(session_id, command, *a, **k)

    work.sandboxes.exec_command = exec_command  # type: ignore[method-assign]


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
async def test_a_child_that_edits_the_lines_its_parent_edits_keeps_its_branch(
    work: Delegation, mode: str
) -> None:
    (work.repo / "draft").write_text("the parent's, before\n")
    mine = LINES.replace("line 3\n", "the parent's line\n")
    while_the_child_works(work, lambda: (work.repo / "a.txt").write_text(mine) and None)

    result = await work.delegate(mode, change(3, "the child's line"))

    assert result.status == "completed", result.summary
    assert result.changed_files == ["a.txt"], "the parent's draft is the start, not a change"
    assert "the child's line" in work.git("show", f"{result.branch}:a.txt")
    if mode == "sandbox":
        assert await work.child_status(result) in (
            SandboxStatus.NON_EXISTENT,
            SandboxStatus.DESTROYED,
        )

    # A true conflict: refused, shown, and the parent's tree and index are as they were.
    before = work.git("status", "--porcelain")
    said = await work.merge(result.subagent_id)
    assert "Not merged" in said and "the child's line" in said and "the parent's line" in said
    assert (work.repo / "a.txt").read_text() == mine
    assert work.git("status", "--porcelain") == before
    assert work.git("ls-files", "-u") == ""


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
async def test_a_branch_merges_into_files_the_parent_has_edited(
    work: Delegation, mode: str
) -> None:
    edited = LINES.replace("line 18\n", "edited before\n")
    (work.repo / "a.txt").write_text(edited)
    (work.repo / "new.txt").write_text("".join(f"n{n}\n" for n in range(9)))
    work.git("add", "a.txt")
    later = edited.replace("line 12\n", "edited after\n")
    while_the_child_works(work, lambda: (work.repo / "a.txt").write_text(later) and None)

    result = await work.delegate(
        mode,
        change(3, "the child's line") + "\necho child >> new.txt; mkdir -p d; echo x > 'd/é f'",
    )
    said = await work.merge(result.subagent_id)

    assert said.startswith("Merged"), said
    assert (work.repo / "a.txt").read_text() == later.replace("line 3\n", "the child's line\n")
    assert (work.repo / "new.txt").read_text().endswith("n8\nchild\n")
    assert (work.repo / "d" / "é f").read_text() == "x\n"
    assert work.git("log", "--format=%s", "main") == "base", "nothing is committed for the parent"


async def test_a_change_larger_than_a_commands_output_comes_back_whole(work: Delegation) -> None:
    result = await work.delegate(
        "sandbox", "python3 -c \"open('big', 'w').write('0123456789abcdef\\n' * 90000)\""
    )
    assert result.branch, result.summary
    assert work.git("cat-file", "-s", f"{result.branch}:big") == str(17 * 90_000)


async def test_work_that_cannot_be_brought_back_is_kept_said_and_collected_later(
    work: Delegation,
) -> None:
    ran = work.sandboxes.exec_command
    broken = True

    async def exec_command(session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        if broken and session_id == SESSION and "fetch" in command:
            return ExecResult(1, "", "error: No space left on device", 0)
        return await ran(session_id, command, *a, **k)

    work.sandboxes.exec_command = exec_command  # type: ignore[method-assign]
    result = await work.delegate("sandbox", "echo feature > feature.txt")

    assert result.status == "partial" and result.branch is None
    assert "No space left on device" in result.summary and result.subagent_id in result.summary
    assert await work.child_status(result) == SandboxStatus.HIBERNATED

    assert "still kept" in await work.merge(result.subagent_id)
    broken = False
    assert (await work.merge(result.subagent_id)).startswith("Merged")
    assert (work.repo / "feature.txt").read_text() == "feature\n"
    assert await work.child_status(result) in (SandboxStatus.NON_EXISTENT, SandboxStatus.DESTROYED)


async def test_work_brought_back_later_is_merged_even_if_its_sandbox_cannot_be_deleted(
    work: Delegation, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("the cluster does not answer")

    with monkeypatch.context() as down:
        down.setattr(isolation, "bring_back_branch", fails)
        result = await work.delegate("sandbox", "echo feature > feature.txt")
    monkeypatch.setattr(work.sandboxes, "destroy_workspace", fails)

    assert (await work.merge(result.subagent_id)).startswith("Merged")
    assert (work.repo / "feature.txt").read_text() == "feature\n"


async def test_a_worktree_is_only_removed_once_its_branch_holds_the_work(
    work: Delegation,
) -> None:
    lock = '"$(git rev-parse --absolute-git-dir)/index.lock"'
    result = await work.delegate("worktree", f"echo feature > feature.txt; touch {lock}")

    assert result.status == "partial" and "index.lock" in result.summary
    kept = Path(work.sandboxes.folder(SESSION)) / ".majordome" / "worktrees" / result.subagent_id
    assert (kept / "feature.txt").read_text() == "feature\n"

    (work.repo / ".git" / "worktrees" / result.subagent_id / "index.lock").unlink()
    assert (await work.merge(result.subagent_id)).startswith("Merged")
    assert (work.repo / "feature.txt").read_text() == "feature\n"
    assert not kept.exists()


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
async def test_work_on_another_branch_than_the_childs_own_comes_back_too(
    work: Delegation, mode: str
) -> None:
    result = await work.delegate(
        mode, "git checkout -q -b elsewhere && echo feature > feature.txt && git add -A"
    )
    assert result.changed_files == ["feature.txt"], result.summary


AS_CHILD = "git -c user.name=c -c user.email=c@x"
FEATURE = "echo feature > feature.txt"


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
@pytest.mark.parametrize(
    "commands",
    [
        f"git checkout -q -b fix main && {FEATURE}",
        f"git reset -q --hard main && {FEATURE}",
        f"git checkout -q -b fix release && {FEATURE} && git add -A && {AS_CHILD} commit -qm f",
        f"{FEATURE} && git add -A && {AS_CHILD} commit -qm f && git checkout -q --detach release",
        f"{FEATURE} && git add -A && git reset -q --soft main && {AS_CHILD} commit -qm squashed",
        f"git checkout -q --orphan pages && git rm -rfq . && {FEATURE}",
    ],
)
async def test_a_child_that_leaves_its_starting_point_never_takes_the_parents_files_with_it(
    work: Delegation, mode: str, commands: str
) -> None:
    work.git("checkout", "-q", "-b", "release")
    (work.repo / "released.txt").write_text("of the release\n")
    work.git("add", "-A")
    work.git("commit", "-qm", "release")
    work.git("checkout", "-q", "main")
    mine = LINES.replace("line 3\n", "the parent's line\n")
    (work.repo / "a.txt").write_text(mine)
    (work.repo / "untracked.txt").write_text("the parent's\n")

    result = await work.delegate(mode, commands)
    said = await work.merge(result.subagent_id)

    assert result.changed_files == ["feature.txt"], "only what the child did is its change"
    assert said.startswith("Merged"), said
    assert (work.repo / "a.txt").read_text() == mine
    assert (work.repo / "untracked.txt").read_text() == "the parent's\n"
    assert (work.repo / "feature.txt").read_text() == "feature\n"
    assert not (work.repo / "released.txt").exists()


COMMITTED = f"git add -A && {AS_CHILD} commit -qm f"
LOOK = "git checkout -q --detach main"


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
@pytest.mark.parametrize(
    ("commands", "first", "second"),
    [
        # Committed, then a look at another commit that leaves a file behind.
        (f"{FEATURE} && {COMMITTED} && {LOOK} && echo r > report.txt", "feature.txt", "report.txt"),
        # The same, with the work on a branch it made.
        (
            f"git checkout -q -b fix && {FEATURE} && {COMMITTED} && {LOOK} && echo r > report.txt",
            "feature.txt",
            "report.txt",
        ),
        # On two branches it made, neither the one it ended on.
        (
            f"git checkout -q -b one main && {FEATURE} && {COMMITTED} && "
            f"git checkout -q -b two main && echo r > report.txt && {COMMITTED} && {LOOK}",
            "feature.txt",
            "report.txt",
        ),
        # A first try, then another from the start: the one it ended on is its answer.
        (
            f"echo try > feature.txt && {COMMITTED} && git checkout -q -b again main && "
            f"{FEATURE} && {COMMITTED}",
            "feature.txt",
            "",
        ),
    ],
)
async def test_everything_a_child_left_on_several_commits_comes_back_and_is_named(
    work: Delegation, mode: str, commands: str, first: str, second: str
) -> None:
    mine = LINES.replace("line 3\n", "the parent's line\n")
    (work.repo / "a.txt").write_text(mine)

    result = await work.delegate(mode, commands)

    names = [result.subagent_id, f"{result.subagent_id}-2"]
    assert names[1] in result.summary and f"{names[0]}-3" not in result.summary
    files = {
        name: work.git(
            "diff", "--name-only", isolation.base_ref_of(name), isolation.branch_of(name)
        )
        for name in names
    }
    if second:
        assert sorted(files.values()) == [first, second]
        for name in names:
            said = await work.merge(name)
            assert said.startswith("Merged"), said
            assert (names[1] in said.replace(f"subagent/{names[1]}", "")) == (name == names[0])
        assert (work.repo / "report.txt").read_text() == "r\n"
    else:
        assert (await work.merge(names[0])).startswith("Merged")
        assert work.git("show", f"subagent/{names[1]}:{first}") == "try"
    assert (work.repo / "feature.txt").read_text() == "feature\n"
    assert (work.repo / "a.txt").read_text() == mine
    if "-b fix &&" in commands or commands.startswith("echo feature"):
        assert files[names[0]] == "feature.txt", "what it committed comes first"


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
@pytest.mark.parametrize(
    "commands",
    [
        # Its commits once more, on a branch for them.
        f"{FEATURE} && {COMMITTED} && git branch -q first && git checkout -q -b clean main && "
        f"{AS_CHILD} cherry-pick first",
        # A later branch that continues its own.
        f"echo part > feature.txt && {COMMITTED} && git checkout -q -b more && {FEATURE} && "
        f"{COMMITTED} && {LOOK}",
        # A look at what the session's tree committed meanwhile, and at what a remote has.
        f"{FEATURE} && {COMMITTED} && git checkout -q -b seen origin/main && {LOOK}",
    ],
)
async def test_work_that_is_all_on_one_branch_is_not_said_to_be_elsewhere(
    work: Delegation, mode: str, commands: str
) -> None:
    upstream = work.sandboxes.folder(work.session) / "upstream"
    work.git("clone", "-q", ".", str(upstream))
    work.git("remote", "add", "origin", str(upstream))
    for args in (("config", "user.name", "U"), ("config", "user.email", "u@example.com")):
        work.git("-C", str(upstream), *args)
    if "origin/main" in commands:
        work.git("-C", str(upstream), "commit", "-q", "--allow-empty", "-m", "theirs")
        commands = f"git fetch -q origin && {commands}"

    result = await work.delegate(mode, commands)

    assert result.changed_files == ["feature.txt"], result.summary
    assert "also left" not in result.summary, result.summary
    said = await work.merge(result.subagent_id)
    assert said.startswith("Merged") and "also left" not in said, said
    assert (work.repo / "feature.txt").read_text() == "feature\n"


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
async def test_an_edit_made_elsewhere_that_conflicts_with_the_parents_is_shown_not_merged(
    work: Delegation, mode: str
) -> None:
    mine = LINES.replace("line 3\n", "the parent's line\n")
    (work.repo / "a.txt").write_text(mine)

    result = await work.delegate(
        mode, "git checkout -qf -b fix main && " + change(3, "the child's line")
    )
    said = await work.merge(result.subagent_id)

    assert result.status == "completed" and result.changed_files == ["a.txt"], result.summary
    assert "Not merged" in said and "the child's line" in said and "the parent's line" in said
    assert (work.repo / "a.txt").read_text() == mine


@pytest.mark.parametrize("mode", ["worktree", "sandbox"])
@pytest.mark.parametrize("commands", ["git checkout -qf --detach main", "git reset -q --hard main"])
async def test_a_child_that_only_looked_at_another_commit_changed_nothing(
    work: Delegation, mode: str, commands: str
) -> None:
    (work.repo / "a.txt").write_text("the parent's edit\n")

    result = await work.delegate(mode, commands)

    assert result.status == "completed" and result.changed_files == [], result.summary
    assert "no changes to merge" in await work.merge(result.subagent_id)
    assert (work.repo / "a.txt").read_text() == "the parent's edit\n"


async def test_work_made_elsewhere_is_the_same_when_bringing_it_back_is_tried_again(
    work: Delegation,
) -> None:
    ran = work.sandboxes.exec_command
    broken = True

    async def exec_command(session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        if broken and session_id == SESSION and "fetch" in command:
            return ExecResult(1, "", "error: No space left on device", 0)
        return await ran(session_id, command, *a, **k)

    work.sandboxes.exec_command = exec_command  # type: ignore[method-assign]
    (work.repo / "a.txt").write_text("the parent's edit\n")
    result = await work.delegate("sandbox", f"{FEATURE}; git add -A; git reset -q --hard main")
    looked = await work.delegate("sandbox", f"git reset -q --hard main && {FEATURE}")
    assert (result.status, looked.status) == ("partial", "partial")

    broken = False
    assert "no changes to merge" in await work.merge(result.subagent_id)
    assert (await work.merge(looked.subagent_id)).startswith("Merged")
    assert (work.repo / "a.txt").read_text() == "the parent's edit\n"
    assert (work.repo / "feature.txt").read_text() == "feature\n"


@pytest.mark.parametrize("childs", ["settings.local", "settings.local/deep/f"])
async def test_a_file_git_ignores_here_is_never_overwritten_by_a_merge(
    work: Delegation, childs: str
) -> None:
    result = await work.delegate(
        "worktree", f'mkdir -p "$(dirname {childs})" && echo the-childs > {childs}'
    )
    (work.repo / ".gitignore").write_text("settings.local\n")
    (work.repo / "settings.local").write_text("mine\n")

    said = await work.merge(result.subagent_id)

    assert "Not merged" in said, said
    assert (work.repo / "settings.local").read_text() == "mine\n"


async def test_a_child_may_turn_a_file_of_the_repository_into_a_folder(work: Delegation) -> None:
    result = await work.delegate("worktree", "rm a.txt && mkdir a.txt && echo part > a.txt/one")

    said = await work.merge(result.subagent_id)

    assert said.startswith("Merged"), said
    assert (work.repo / "a.txt" / "one").read_text() == "part\n"


@pytest.mark.parametrize("replaced", ["echo a file > d", "ln -s a.txt d"])
@pytest.mark.parametrize("ignored", [True, False])
async def test_a_child_may_turn_a_folder_into_a_file_unless_ignored_files_would_go_with_it(
    work: Delegation, replaced: str, ignored: bool
) -> None:
    (work.repo / "d" / "empty").mkdir(parents=True)
    (work.repo / "d" / "x").write_text("x\n")
    (work.repo / ".gitignore").write_text("*.local\n")
    work.git("add", "-A")
    work.git("commit", "-qm", "a folder")
    if ignored:
        (work.repo / "d" / "é.local").write_text("mine\n")
    result = await work.delegate("worktree", f"rm -r d && {replaced}")

    said = await work.merge(result.subagent_id)

    if ignored:
        assert "Not merged" in said and "d/é.local exists here, and git ignores it" in said, said
        assert (work.repo / "d" / "é.local").read_text() == "mine\n"
        assert (work.repo / "d" / "x").read_text() == "x\n"
    else:
        assert said.startswith("Merged"), said
        assert not (work.repo / "d").is_dir()


@pytest.mark.parametrize("subagent_id", ["../..", "sub_1; touch x", ""])
async def test_only_a_subagents_id_names_a_tree_to_collect(
    work: Delegation, subagent_id: str
) -> None:
    before = sorted(p.name for p in work.repo.iterdir())
    assert "is not a subagent's id" in await work.merge(subagent_id)
    assert sorted(p.name for p in work.repo.iterdir()) == before


def in_a_turn(work: Delegation, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, SessionRecord]:
    """Give the children what a turn of the API gives them, on a session of a real store."""
    store = InMemorySessionStore()
    session = SessionRecord(work.session, "o", "u", "Work")
    store._sessions[work.session] = session
    ctx: Any = SimpleNamespace(
        req=SimpleNamespace(db_mgr=None, store=store, driver=work.sandboxes, git_engine=None),
        session=session,
        session_id=work.session,
        redactor=None,
        binding=None,
        governance=SimpleNamespace(egress=None),
    )

    async def child_spec(_store: Any, _db: Any, _session: str, child: str, *_: Any) -> Any:
        return spec_of(child)

    monkeypatch.setattr(subagent_callbacks, "child_workspace_spec", child_spec)
    turn = current_execution_ctx.get()
    assert turn is not None
    turn.callbacks = replace(
        turn.callbacks,
        subagent_sandbox_spec=subagent_callbacks._sandbox_spec(ctx),
        subagent_transcript_persister=subagent_callbacks._transcript_persister(ctx),
    )
    return store, session


GONE = (SandboxStatus.NON_EXISTENT, SandboxStatus.DESTROYED)


@pytest.mark.parametrize("ending", ["deleted", "released"])
async def test_a_kept_sandbox_lives_as_long_as_its_sessions_workspace(
    work: Delegation, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    store, session = in_a_turn(work, monkeypatch)

    async def fails(*_: Any, **__: Any) -> None:
        raise isolation.IsolationError("no room")

    monkeypatch.setattr(isolation, "bring_back_branch", fails)
    result = await work.delegate("sandbox", "echo feature > feature.txt")
    assert await work.child_status(result) == SandboxStatus.HIBERNATED

    if ending == "deleted":
        await purge_session(
            SimpleNamespace(session_store=store, sandbox_driver=work.sandboxes), session
        )
    else:
        await work.sandboxes.hibernate_sandbox(SESSION)
        idle = IdleWorkspace(SESSION, "o", 0, None, None)

        async def one_day(_: IdleWorkspace) -> int:
            return 1

        assert await release_idle_workspaces([idle], work.sandboxes, store, one_day)

    assert await work.child_status(result) in GONE


@pytest.mark.parametrize("session_id", ["review_myorg_customer_portal_frontend_812"])
async def test_a_sandbox_whose_child_never_ended_is_deleted_with_its_session(
    work: Delegation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its replica died: nothing of the child's own end ran."""
    store, session = in_a_turn(work, monkeypatch)
    working, forever = asyncio.Event(), asyncio.Event()
    ran = work.sandboxes.exec_command
    children: list[str] = []

    async def exec_command(session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        if command == "the child works":
            children.append(session_id)
            working.set()
            await forever.wait()
        return await ran(session_id, command, *a, **k)

    work.sandboxes.exec_command = exec_command  # type: ignore[method-assign]
    child = asyncio.create_task(work.delegate("sandbox", "the child works"))
    await asyncio.wait_for(working.wait(), 60)
    assert isolation.session_of_sandbox(children[0]) is None, "the id does not say whose it is"
    try:
        await purge_session(
            SimpleNamespace(session_store=store, sandbox_driver=work.sandboxes), session
        )
        assert await work.sandboxes.get_status(children[0]) in GONE
    finally:
        forever.set()
        await child


async def test_a_session_forgets_the_sandboxes_of_its_children_only_once_they_are_deleted(
    work: Delegation, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = in_a_turn(work, monkeypatch)

    async def kept() -> Any:
        record = await store.get_session(work.session)
        return record.metadata[KEPT_SANDBOXES_KEY]

    await work.delegate("sandbox", FEATURE)
    assert await kept() == []

    async def fails(_: str) -> None:
        raise RuntimeError("the cluster does not answer")

    monkeypatch.setattr(work.sandboxes, "destroy_workspace", fails)
    left = await work.delegate("sandbox", FEATURE)
    assert await kept() == [isolation.child_sandbox_id(SESSION, left.subagent_id)]


# A mission's session id may take the whole 64 characters a sandbox is named from.
LONG_SESSION = "m1a2b3c4d_group_project_" + "x" * 40


@pytest.mark.parametrize("session_id", [LONG_SESSION])
async def test_a_long_session_id_never_has_its_own_tree_taken_for_a_childs(
    work: Delegation,
) -> None:
    (work.repo / "a.txt").write_text("the parent's edit\n")
    (work.repo / "draft").write_text("the parent's, new\n")
    before = work.git("rev-parse", "HEAD"), work.git("status", "--porcelain")

    result = await work.delegate("sandbox", "true")

    for subagent_id in (result.subagent_id, "sub_mistyped"):
        said = await work.merge(subagent_id)
        assert "no changes to merge" in said, said
    assert (work.git("rev-parse", "HEAD"), work.git("status", "--porcelain")) == before
    assert await work.sandboxes.get_status(LONG_SESSION) == SandboxStatus.RUNNING


@pytest.mark.parametrize("length", [18, 36, 37, 59, 64])
def test_every_child_has_a_sandbox_id_of_its_own_that_kubernetes_keeps_whole(length: int) -> None:
    session = ("s" * length)[:length]
    children = [isolation.child_sandbox_id(session, f"sub_0000000{n}") for n in range(3)]
    twin = isolation.child_sandbox_id(session[:-1] + "t", "sub_00000000")

    assert len({session, *children, twin}) == 5
    # What the Kubernetes driver names a pod and its volume.
    assert len({object_name(name) for name in (session, *children, twin)}) == 5
    # A reaper is told the session the id names, or that it names none: never another one.
    assert {isolation.session_of_sandbox(child) for child in children} <= {session, None}
    assert isolation.session_of_sandbox(session) == session


@pytest.mark.parametrize("session_id", [LONG_SESSION])
async def test_the_reaper_never_purges_the_kept_work_of_a_long_session(
    work: Delegation, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any, **__: Any) -> None:
        raise isolation.IsolationError("no room")

    monkeypatch.setattr(isolation, "bring_back_branch", fails)
    store = InMemorySessionStore()
    await store.create_session(SessionRecord(LONG_SESSION, "o", "u", "Work"))
    result = await work.delegate("sandbox", "echo feature > feature.txt")
    child = isolation.child_sandbox_id(LONG_SESSION, result.subagent_id)

    # The drivers purge a hibernated workspace only when this says its session is gone.
    assert await work.child_status(result) == SandboxStatus.HIBERNATED
    gone = isolation.child_sandbox_id("gone", "sub_00000000")
    assert await live_sessions(None, store, [child, gone]) == {child}


@pytest.mark.parametrize(
    "session", ["teams_a_1qhNL--qpUtm-fake-invented-id_", "teams_a--.0123456789abcdef", "a--b-"]
)
async def test_the_reaper_keeps_the_workspace_of_a_session_whose_id_has_hyphens(
    session: str,
) -> None:
    store = InMemorySessionStore()
    await store.create_session(SessionRecord(session, "o", "u", "Work"))
    child = isolation.child_sandbox_id(session, "sub_00000000")

    assert await live_sessions(None, store, [session, child]) == {session, child}
    await store.delete_session(session)
    unsaid = {name for name in (session, child) if isolation.session_of_sandbox(name) is None}
    assert await live_sessions(None, store, [session, child]) == unsaid


async def test_a_worktree_whose_last_commit_failed_is_collected_before_it_is_merged(
    work: Delegation,
) -> None:
    lock = '"$(git rev-parse --absolute-git-dir)/index.lock"'
    result = await work.delegate(
        "worktree",
        "echo one > one.txt && git add -A && git -c user.name=c -c user.email=c@x "
        f"commit -qm part && echo two > two.txt && touch {lock}",
    )
    assert result.status == "partial", result.summary

    assert "still kept" in await work.merge(result.subagent_id)
    assert not (work.repo / "one.txt").exists(), "half a change is never merged as the whole"
    (work.repo / ".git" / "worktrees" / result.subagent_id / "index.lock").unlink()

    assert (await work.merge(result.subagent_id)).startswith("Merged")
    assert (work.repo / "two.txt").read_text() == "two\n"
    assert (work.repo / "one.txt").read_text() == "one\n"


async def test_a_merge_that_fails_half_way_never_says_the_tree_is_unchanged(
    work: Delegation,
) -> None:
    (work.repo / "d").mkdir()
    (work.repo / "d" / "x.txt").write_text("x\n")
    result = await work.delegate("worktree", change(3, "the child's line") + "; echo y > d/x.txt")
    (work.repo / "d").chmod(0o500)
    try:
        said = await work.merge(result.subagent_id)
    finally:
        (work.repo / "d").chmod(0o700)

    assert (work.repo / "a.txt").read_text() != LINES, "this merge did write part of it"
    assert "unchanged" not in said and "partly" in said, said
