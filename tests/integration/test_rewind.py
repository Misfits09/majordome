"""Rewind, *Edit and resend* and *Regenerate* on the application as it starts, with real turns
and real git: what goes back, and what must stay."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from agent_core import AsyncReActOrchestrator, ToolRegistry
from api.db.session import current_tenant_org_id
from api.main import app
from api.services.artifacts import get_artifact_store
from api.services.cluster import ClusterSessionLocks
from api.services.subagent_transcripts import get_subagent_transcript_store
from api.services.waits import SessionWait
from api.turns.failure import FAILED_ANSWER_PREFIX
from api.turns.tasks import start_turn
from httpx import ASGITransport, AsyncClient
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import SteeringMessage, SubagentTranscriptRecord
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import (
    GoalStatus,
    SessionArtifact,
    SessionGoal,
    SessionRecord,
)
from tests.support.local_git_driver import LocalGitDriver
from tests.turn_harness import ScriptedModel

ORG = "default_org"
HEADERS = {
    "X-Tenant-Org-Id": ORG,
    "X-Tenant-User-Id": "dev_user",
    "X-User-Role": "developer",
}


async def _run(state: Any, session_id: str, prompt: str, **choices: Any) -> None:
    turn = await start_turn(state, session_id, prompt, **choices)
    assert turn is not None
    await turn


class GitSandbox(LocalGitDriver, FakeSandboxDriver):
    """Commands and files are real; the sandbox's life cycle is the fake driver's."""

    def __init__(self, tmp_path: Path) -> None:
        FakeSandboxDriver.__init__(self)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        LocalGitDriver.__init__(self, workspace, tmp_path / "shims")


@dataclass
class Platform:
    http: AsyncClient
    sandbox: GitSandbox
    model: ScriptedModel
    repo: Path
    session_id: str = ""
    asked: list[str] = field(default_factory=list)

    def git(self, *args: str, repo: Path | None = None) -> str:
        done = subprocess.run(
            ["git", *args], cwd=repo or self.repo, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def add_repository(self, name: str) -> Path:
        repo = self.sandbox.workdir / name
        repo.mkdir()
        self.git("init", "-q", "-b", "main", repo=repo)
        self.git("config", "user.name", "Dev", repo=repo)
        self.git("config", "user.email", "dev@example.com", repo=repo)
        (repo / "base").write_text("base\n")
        self.git("add", "-A", repo=repo)
        self.git("commit", "-qm", "base", repo=repo)
        return repo

    def files(self, repo: Path | None = None) -> list[str]:
        return sorted(p.name for p in (repo or self.repo).iterdir() if p.is_file())

    async def turn(self, prompt: str, *commands: str) -> None:
        """One turn of the agent: it runs ``commands`` in the repository, then answers."""
        self.model.script = [("bash_exec", {"command": c, "cwd": str(self.repo)}) for c in commands]
        self.model.issued = 0
        self.model.final_text = f"Answer to: {prompt}"
        self.asked.append(prompt)
        await _run(app.state, self.session_id, prompt, author_user_id="dev_user")

    async def rewind(self, turn: int, **body: Any) -> Any:
        return await self.http.post(
            f"/v1/sessions/{self.session_id}/rewind",
            json={"target_turn": turn, **body},
            headers=HEADERS,
        )

    async def session(self) -> dict[str, Any]:
        found = await self.http.get(f"/v1/sessions/{self.session_id}", headers=HEADERS)
        return dict(found.json())

    async def questions(self) -> list[str]:
        history = (await self.session())["conversation_history"]
        return [m["content"] for m in history if m["role"] == "user"]

    def seen_by_the_model(self) -> str:
        steps = [r for r in self.model.requests if r.tools]
        return "\n".join(str(m.content) for m in steps[-1].messages)


@asynccontextmanager
async def started_application() -> AsyncIterator[None]:
    """The application with everything its own start installs. In a task of its own: a fixture's
    two halves run in different tasks, which the MCP server's cancel scope refuses."""
    ready, stop = asyncio.Event(), asyncio.Event()

    async def run() -> None:
        async with app.router.lifespan_context(app):
            ready.set()
            await stop.wait()

    running = asyncio.create_task(run())
    started = asyncio.create_task(ready.wait())
    await asyncio.wait({running, started}, return_when=asyncio.FIRST_COMPLETED)
    if running.done():
        await running
    try:
        yield
    finally:
        stop.set()
        await running


@pytest.fixture(params=["memory", "postgres"])
async def platform(
    request: pytest.FixtureRequest,
    no_unfinished_work: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Platform]:
    database = os.getenv("TEST_DATABASE_URL")
    if request.param == "postgres" and not database:
        pytest.skip("needs TEST_DATABASE_URL")
    if request.param == "postgres":
        monkeypatch.setenv("DATABASE_URL", database or "")
        # As with several replicas: a session's turns are then serialized across them.
        monkeypatch.setenv("MAJORDOME_EVENT_BUS", "postgres")
        # A turn that another test left in this database would play this one's script.
        monkeypatch.setattr("api.bootstrap.background.resume_interrupted_turns", AsyncMock())
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    async with started_application():
        sandbox, model = GitSandbox(tmp_path), ScriptedModel()
        registry = ToolRegistry(driver=sandbox, session_id="unused")
        shipped = app.state.orchestrator
        app.state.sandbox_driver = sandbox
        app.state.tool_registry = registry
        app.state.orchestrator = AsyncReActOrchestrator(
            gateway=model,
            registry=registry,
            transcript_store=shipped.conversations.transcript_store,
            compaction_store=shipped.conversations.compaction_store,
        )
        token = current_tenant_org_id.set(ORG)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            made = Platform(http, sandbox, model, tmp_path)
            made.repo = made.add_repository("app")
            created = await http.post("/v1/sessions", json={"title": "Work"}, headers=HEADERS)
            assert created.status_code == 200, created.text
            made.session_id = created.json()["session_id"]
            yield made
        current_tenant_org_id.reset(token)


async def three_turns_and_a_talk(platform: Platform) -> None:
    await platform.turn("one", "echo 1 > one")
    await platform.turn("two", "echo 2 > two")
    await platform.turn("only talk")
    await platform.turn("four", "echo 4 > four", "echo 4 >> one")


async def test_a_rewind_changes_the_conversation_and_no_file(platform: Platform) -> None:
    await three_turns_and_a_talk(platform)
    (platform.repo / "by hand").write_text("not committed\n")
    before = platform.git("status", "--porcelain"), platform.git("tag", "-l")
    artifacts = get_artifact_store(getattr(app.state, "db_manager", None))
    await artifacts.create_artifact(
        SessionArtifact(
            id="art_kept",
            session_id=platform.session_id,
            tenant_org_id=ORG,
            title="Report",
            filename="report.md",
            artifact_type="markdown",
            content="# Report",
        )
    )

    response = await platform.rewind(2)

    assert response.status_code == 200, response.text
    assert response.json()["files"] == []
    assert await platform.questions() == ["one", "two"]
    assert platform.files() == ["base", "by hand", "four", "one", "two"]
    assert (platform.git("status", "--porcelain"), platform.git("tag", "-l")) == before
    assert [a.id for a in await artifacts.list_artifacts(platform.session_id, ORG)] == ["art_kept"]

    # The agent forgot what was removed, and only that.
    await platform.turn("again")
    remembered = platform.seen_by_the_model()
    assert "Answer to: two" in remembered and "again" in remembered
    assert "only talk" not in remembered and "four" not in remembered


async def test_going_back_to_the_last_turn_keeps_its_checklist(platform: Platform) -> None:
    await platform.turn("one")
    await platform.turn("two")

    def plan(record: SessionRecord) -> None:
        items = [{"id": "1", "title": "Write the tests", "status": "in_progress"}]
        record.checklist = items
        record.metadata = {**(record.metadata or {}), "checklist": items, "plan_md": "# Plan"}

    await app.state.session_store.mutate_session(platform.session_id, ORG, plan)

    assert (await platform.rewind(2)).status_code == 200

    kept = await app.state.session_store.get_session(platform.session_id, ORG)
    assert [item["title"] for item in kept.metadata["checklist"]] == ["Write the tests"]
    assert kept.metadata["plan_md"] == "# Plan"
    assert await platform.questions() == ["one", "two"]


@pytest.mark.parametrize("copy", [False, True])
async def test_the_agents_memory_is_cut_where_the_conversation_is(
    platform: Platform, copy: bool
) -> None:
    await platform.turn("one")
    platform.model.final_text = "Answer to the wake-up"
    await _run(app.state, platform.session_id, "The checks passed.", synthetic_prompt=True)

    def refused(record: Any) -> None:
        # A turn refused before it reached the model (a spending limit) is in the conversation only.
        record.conversation_history.append(ChatMessage(role="user", content="two, refused"))

    await app.state.session_store.mutate_session(platform.session_id, ORG, refused)
    await platform.turn("three")
    await platform.turn("four")

    if copy:
        forked = await platform.http.post(
            f"/v1/sessions/{platform.session_id}/fork", json={"up_to_turn": 3}, headers=HEADERS
        )
        platform.session_id = forked.json()["session_id"]
    else:
        assert (await platform.rewind(3)).status_code == 200
    await platform.turn("again")

    remembered = platform.seen_by_the_model()
    assert "Answer to the wake-up" in remembered and "Answer to: three" in remembered
    assert "four" not in remembered


async def refuse(platform: Platform, said: str) -> None:
    """A turn refused before it reached the model: the conversation has it, the log does not."""

    def record(session: Any) -> None:
        for role, text in (("user", said), ("assistant", f"{FAILED_ANSWER_PREFIX} over budget")):
            session.conversation_history.append(ChatMessage(role=role, content=text))

    await app.state.session_store.mutate_session(platform.session_id, ORG, record)


async def test_a_message_sent_again_after_a_refusal_is_forgotten_with_its_answer(
    platform: Platform,
) -> None:
    await platform.turn("one")
    await refuse(platform, "go")
    await platform.turn("go")
    assert await platform.questions() == ["one", "go", "go"]

    assert (await platform.rewind(2)).status_code == 200
    await platform.turn("again")

    remembered = platform.seen_by_the_model()
    assert "Answer to: one" in remembered and "Answer to: go" not in remembered


@pytest.mark.parametrize("copy", [False, True])
async def test_a_retry_that_was_refused_costs_nothing_of_the_failed_turn_before_it(
    platform: Platform, copy: bool
) -> None:
    await platform.turn("set up")
    await platform.turn("continue", "echo 'half of the work' | tee half")

    def failed(session: Any) -> None:
        session.conversation_history[-1].content = f"{FAILED_ANSWER_PREFIX} the model went away"

    await app.state.session_store.mutate_session(platform.session_id, ORG, failed)
    await refuse(platform, "continue")

    if copy:
        forked = await platform.http.post(
            f"/v1/sessions/{platform.session_id}/fork", json={"up_to_turn": 2}, headers=HEADERS
        )
        platform.session_id = forked.json()["session_id"]
    else:
        assert (await platform.rewind(2)).status_code == 200
    await platform.turn("again")

    assert "half of the work" in platform.seen_by_the_model()


async def test_a_command_is_forgotten_though_its_words_are_not_the_ones_logged(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def expand(prompt: str, *_: Any) -> str:
        return "Follow the runbook." if prompt == "/deploy" else prompt

    monkeypatch.setattr("api.turns.runner._expand_slash_command", expand)
    await platform.turn("go")
    await refuse(platform, "go")
    await platform.turn("/deploy")
    await platform.turn("go")

    assert (await platform.rewind(1)).status_code == 200
    await platform.turn("again")

    remembered = platform.seen_by_the_model()
    assert "Answer to: go" in remembered
    assert "runbook" not in remembered and "/deploy" not in remembered


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (1, {"base": "base\n", "one": "1\n"}),
        (2, {"base": "base\n", "one": "1\n", "two": "2\n"}),
        (3, {"base": "base\n", "one": "1\n", "two": "2\n"}),
    ],
)
async def test_restoring_files_brings_back_exactly_what_the_turn_left(
    platform: Platform, target: int, expected: dict[str, str]
) -> None:
    await three_turns_and_a_talk(platform)
    platform.git("add", "-A")
    platform.git("commit", "-qm", "published work")
    head = platform.git("rev-parse", "HEAD")
    (platform.repo / "by hand").write_text("not committed\n")

    response = await platform.rewind(target, restore_files=True)

    assert response.status_code == 200, response.text
    (outcome,) = response.json()["files"]
    assert outcome["restored"] and outcome["repository"] == "/workspace/app"
    assert {n: (platform.repo / n).read_text() for n in platform.files()} == expected
    assert platform.git("rev-parse", "HEAD") == head, "a branch never moves"
    assert platform.git("show", f"{outcome['saved_as']}:by hand") == "not committed"


async def test_files_outside_any_repository_are_said_to_stay_as_they_are(
    platform: Platform,
) -> None:
    shutil.rmtree(platform.repo / ".git")
    await platform.turn("one", "echo 1 > one")
    await platform.turn("two", "echo 2 > two")

    response = await platform.rewind(1, restore_files=True)

    (outcome,) = response.json()["files"]
    assert outcome["repository"] == "/workspace" and not outcome["restored"]
    assert "no git repository" in outcome["detail"]
    assert await platform.questions() == ["one"]
    assert platform.files() == ["base", "one", "two"]


async def test_a_repository_the_removed_turns_left_alone_is_not_touched(
    platform: Platform,
) -> None:
    await platform.turn("one", "echo 1 > one")
    await platform.turn("two")
    (platform.repo / "by hand").write_text("not committed\n")

    response = await platform.rewind(1, restore_files=True)

    (outcome,) = response.json()["files"]
    assert not outcome["restored"] and "stay as they are" in outcome["detail"]
    assert platform.files() == ["base", "by hand", "one"]


async def test_a_turn_number_used_twice_restores_the_turn_still_in_the_conversation(
    platform: Platform,
) -> None:
    await platform.turn("one", "echo 1 > one")
    await platform.turn("two", "echo 2 > two")
    await platform.turn("three", "echo 3 > three")
    assert (await platform.rewind(1)).status_code == 200
    await platform.turn("two, again", "echo 2 > two-again")
    await platform.turn("three, again", "echo 3 > three-again")

    response = await platform.rewind(2, restore_files=True)

    assert response.json()["files"][0]["restored"]
    assert platform.files() == ["base", "one", "three", "two", "two-again"], (
        "as the new third message found them, not the removed one"
    )


@pytest.mark.parametrize("edited", [True, False])
async def test_files_go_back_past_turns_that_an_earlier_rewind_removed(
    platform: Platform, edited: bool
) -> None:
    """A rewind leaves files alone, so what a removed turn wrote is still there afterwards."""
    await platform.turn("one", "echo 1 > one")
    await platform.turn("two", "echo 2 > two")
    assert (await platform.rewind(1)).status_code == 200
    if edited:
        await platform.turn("two, again", "echo 2 > two-again")

    response = await platform.rewind(1, restore_files=True)

    (outcome,) = response.json()["files"]
    assert outcome["restored"], outcome
    assert platform.files() == ["base", "one"]


async def test_a_pruned_snapshot_is_said_and_never_replaced_by_a_later_one(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_core.tools.git_tools.MAX_CHECKPOINTS", 2)
    for turn in ("one", "two", "three", "four"):
        await platform.turn(turn, f"echo x > {turn}")

    response = await platform.rewind(1, restore_files=True)

    (outcome,) = response.json()["files"]
    assert not outcome["restored"] and "no snapshot" in outcome["detail"]
    assert platform.files() == ["base", "four", "one", "three", "two"]


@pytest.mark.parametrize(("target", "restored"), [(2, False), (3, True)])
async def test_a_snapshot_that_could_not_be_taken_is_never_replaced_by_a_later_one(
    platform: Platform, target: int, restored: bool
) -> None:
    await platform.turn("one", "echo 1 > one")
    # Git refuses to save a folder holding a repository without a commit.
    await platform.turn("two", "git init -q nested && echo n > nested/n")
    await platform.turn("three", "echo 3 > three", "rm -rf nested")
    await platform.turn("four", "echo 4 > four")

    response = await platform.rewind(target, restore_files=True)

    outcome = next(f for f in response.json()["files"] if f["repository"] == "/workspace/app")
    assert outcome["restored"] is restored, outcome
    assert restored or "no snapshot" in outcome["detail"]
    assert platform.files() == ["base", *([] if restored else ["four"]), "one", "three"]
    listed = await platform.http.get(
        f"/v1/sessions/{platform.session_id}/checkpoints", headers=HEADERS
    )
    assert not [c for c in listed.json()["checkpoints"] if "missed" in c["name"]]


async def date_questions(platform: Platform, *times: int) -> None:
    """Each turn was asked, and answered, at these times."""

    def date(record: Any) -> None:
        ages = iter(times)
        for message in record.conversation_history:
            if message.role == "user":
                at = next(ages)
            message.created_at = at

    await app.state.session_store.mutate_session(platform.session_id, ORG, date)


@pytest.mark.parametrize(("target", "restored"), [(1, False), (2, True)])
async def test_a_repository_added_after_the_turn_is_never_said_to_be_as_it_left_it(
    platform: Platform, target: int, restored: bool
) -> None:
    await platform.turn("one")
    await platform.turn(
        "two", "git clone -q . ../late && git -C ../late config user.name D && echo 2 > ../late/two"
    )
    await platform.turn("three", "echo 3 > ../late/three")
    now = int(time.time())
    await date_questions(platform, now - 100, now + 1, now + 2)

    response = await platform.rewind(target, restore_files=True)

    (outcome,) = [f for f in response.json()["files"] if f["repository"] == "/workspace/late"]
    assert outcome["restored"] is restored, outcome
    assert restored or "added after this turn" in outcome["detail"]
    left = ["base", "two"] if restored else ["base", "three", "two"]
    assert platform.files(platform.sandbox.workdir / "late") == left


async def turn_with_a_message_sent_during_it(platform: Platform) -> None:
    orchestrator = app.state.orchestrator
    ran = platform.sandbox.exec_command

    async def steer_after_the_first_file(session_id: str, command: str, *a: Any, **k: Any) -> Any:
        result = await ran(session_id, command, *a, **k)
        if "echo 1 > one" in command:
            message = SteeringMessage(
                content="and also two", message_id="m1", author_user_id="dev_user"
            )
            assert orchestrator.steer(session_id, message)
        return result

    platform.sandbox.exec_command = steer_after_the_first_file  # type: ignore[method-assign]
    await platform.turn("one", "echo 1 > one", "echo 2 > two")
    assert await platform.questions() == ["one", "and also two"]


async def test_files_go_back_to_a_message_sent_during_a_turn(platform: Platform) -> None:
    await turn_with_a_message_sent_during_it(platform)

    response = await platform.rewind(1, restore_files=True)

    assert response.json()["files"][0]["restored"], response.text
    assert platform.files() == ["base", "one"]
    await platform.turn("again")
    assert "and also two" not in platform.seen_by_the_model()


async def test_a_traced_turn_says_where_it_ends_so_going_back_to_it_keeps_all_of_it(
    platform: Platform,
) -> None:
    if getattr(app.state, "db_manager", None) is None:
        pytest.skip("turns are traced in PostgreSQL only")
    await turn_with_a_message_sent_during_it(platform)
    await platform.turn("three", "echo 3 > three")

    ends = []
    for offset in (0, 1):  # A page of one: the turn after it is on the next page.
        page = await platform.http.get(
            f"/v1/sessions/{platform.session_id}/turns?limit=1&offset={offset}", headers=HEADERS
        )
        (turn,) = page.json()["turns"]
        ends.append((turn["turn_index"], turn["last_turn_index"]))
    assert ends == [(1, 2), (3, 3)]

    response = await platform.rewind(ends[0][1], restore_files=True)

    assert response.json()["files"][0]["restored"], response.text
    assert await platform.questions() == ["one", "and also two"]
    assert platform.files() == ["base", "one", "two"]


async def test_the_conversation_says_which_files_came_with_a_message(platform: Platform) -> None:
    uploaded = await platform.http.post(
        f"/v1/sessions/{platform.session_id}/attachments",
        files={"file": ("notes.txt", b"the notes", "text/plain")},
        headers=HEADERS,
    )
    assert uploaded.status_code in (200, 201), uploaded.text
    file_id = uploaded.json()["attachment_id"]
    platform.model.script = []
    await _run(
        app.state,
        platform.session_id,
        "read it",
        author_user_id="dev_user",
        attachment_ids=[file_id],
    )
    await platform.turn("next")
    forked = await platform.http.post(
        f"/v1/sessions/{platform.session_id}/fork", json={}, headers=HEADERS
    )

    async def files() -> list[Any]:
        history = (await platform.session())["conversation_history"]
        return [m["files"] for m in history if m["role"] == "user"]

    sent = {"id": file_id, "name": "notes.txt", "mime": "text/plain", "size": 9}
    assert await files() == [[sent], None]
    # Only the session that holds a file can send it: the fork has its own record of it.
    platform.session_id = forked.json()["session_id"]
    [[copy], nothing] = await files()
    assert nothing is None
    assert copy == {**sent, "id": copy["id"]}
    assert copy["id"] not in (None, file_id)


async def test_restoring_files_needs_a_running_sandbox_and_changes_nothing_without(
    platform: Platform,
) -> None:
    await platform.turn("one", "echo 1 > one")
    await platform.turn("two", "echo 2 > two")
    platform.sandbox.status = SandboxStatus.HIBERNATED

    refused = await platform.rewind(1, restore_files=True)

    assert refused.status_code == 409 and "sandbox is not running" in refused.json()["detail"]
    assert await platform.questions() == ["one", "two"]
    assert (await platform.rewind(1)).status_code == 200
    assert await platform.questions() == ["one"]


async def test_a_rewind_decided_on_another_conversation_than_this_one_is_refused(
    platform: Platform,
) -> None:
    """A page that missed what someone else sent (or removed) would name the wrong turn."""
    await three_turns_and_a_talk(platform)

    refused = await platform.rewind(2, restore_files=True, expected_turns=3)

    assert refused.status_code == 409 and "it now has 4 turn(s)" in refused.json()["detail"]
    assert await platform.questions() == ["one", "two", "only talk", "four"]
    assert platform.files() == ["base", "four", "one", "two"]
    assert (await platform.rewind(2, expected_turns=4)).status_code == 200


async def test_a_rewind_is_refused_while_a_turn_runs(platform: Platform) -> None:
    await platform.turn("one")
    running, release = asyncio.Event(), asyncio.Event()
    locks = app.state.session_write_locks
    assert isinstance(locks, ClusterSessionLocks) == bool(os.getenv("DATABASE_URL"))
    if isinstance(locks, ClusterSessionLocks):
        locks = ClusterSessionLocks(locks._dsn)  # another replica runs it

    async def hold() -> None:
        async with locks.lock(platform.session_id):
            running.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await running.wait()
    refused = await platform.rewind(1, restore_files=True)
    release.set()
    await holder

    assert refused.status_code == 409, refused.text
    assert (await platform.rewind(1)).status_code == 200


async def test_only_what_the_removed_turns_started_is_ended(platform: Platform) -> None:
    now = int(time.time())
    await platform.turn("one")
    await platform.turn("two")

    await date_questions(platform, now - 100, now - 50)
    transcripts = get_subagent_transcript_store(getattr(app.state, "db_manager", None))
    # Both finished after the second message; the first was at work in the background since before.
    for subagent_id, seconds in (("sub_kept", 80), ("sub_removed", 5)):
        await transcripts.save_transcript(
            SubagentTranscriptRecord(
                id=f"sat_{subagent_id}_{platform.session_id}",
                session_id=platform.session_id,
                org_id=ORG,
                subagent_id=subagent_id,
                role="explorer",
                task="Look",
                summary="Done",
                status="completed",
                turns_taken=1,
                tool_calls_count=0,
                duration_ms=seconds * 1000,
                tokens=0,
                cost_usd=0.0,
                changed_files=[],
                artefacts=[],
                messages=[],
                created_at=now - 10,
            )
        )
    for wait_id, at in (("w_kept", now - 90), ("w_removed", now - 40)):
        await app.state.wait_store.create_wait(
            SessionWait(
                id=wait_id,
                session_id=platform.session_id,
                tenant_org_id=ORG,
                kind="time",
                target="later",
                deadline=now + 3600,
                created_at=at,
            )
        )
    await app.state.goal_store.create_goal(
        SessionGoal(
            id="goal_1",
            session_id=platform.session_id,
            tenant_org_id=ORG,
            description="Ship it",
            created_at=now - 90,
        )
    )

    assert (await platform.rewind(1)).status_code == 200

    active = await app.state.wait_store.list_active_waits(platform.session_id, ORG)
    assert [w.id for w in active] == ["w_kept"]
    goal = await app.state.goal_store.get_goal(platform.session_id, ORG)
    assert goal.status == GoalStatus.ACTIVE
    kept = await transcripts.list_transcripts(platform.session_id, ORG)
    assert [t.subagent_id for t in kept] == ["sub_kept"]


async def test_a_fork_of_an_earlier_turn_restores_with_the_snapshots_it_copied(
    platform: Platform,
) -> None:
    await platform.turn("one", "echo 1 > one")
    await platform.turn("two", "echo 2 > two")
    await platform.turn("three", "echo 3 > three")
    forked = await platform.http.post(
        f"/v1/sessions/{platform.session_id}/fork", json={"up_to_turn": 1}, headers=HEADERS
    )
    assert forked.status_code == 200, forked.text
    platform.session_id = forked.json()["session_id"]  # the same folder stands for its copy
    await platform.turn("two in the fork", "echo 2 > two-forked")

    response = await platform.rewind(1, restore_files=True)

    assert response.json()["files"][0]["restored"], response.text
    assert platform.files() == ["base", "one"], "as turn 1 left them, not as the fork got them"
