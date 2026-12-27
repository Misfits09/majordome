"""Harness turns when the CLI, the sandbox or the person does not behave as hoped.

The real turn engine, orchestrator, harness engine and supervisor, with the scripted CLI of
``tests/harness_fake_cli.py``. Where a test needs a warm process, the same engine serves several
turns, as in the running application.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.harness import engine as engine_module
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.db.session import DatabaseSessionManager
from api.services.budgets import BudgetService
from api.services.session_rewind import rewind_conversation
from api.services.settings import save_org_config
from api.services.spend_limits import SpendLimit
from api.services.transcript import InMemoryTranscriptStore
from api.services.usage import UsageLedger
from api.store import InMemorySessionStore
from llm_gateway.pricing import estimate_cost_usd
from test_harness_turns import TOOLS, Harness, _status
from turn_harness import TurnOutcome

from specifications.interfaces.agent import SteeringMessage, TurnOverlay
from specifications.interfaces.events import EventType
from specifications.interfaces.llm import AttachmentRef, ModelScope
from specifications.interfaces.sandbox import ExecResult
from tests.support.rls import TEST_DATABASE_URL, needs_postgres, two_orgs


class Session(Harness):
    """A harness session over several turns: one store, one sandbox, one engine."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.store = InMemorySessionStore()
        self.transcripts = InMemoryTranscriptStore()
        self.box = self.driver()
        self.engine: Any = None
        self.budget: BudgetService | None = None

    def keep_engine(self, orchestrator: AsyncReActOrchestrator) -> None:
        mine = orchestrator.harness
        assert mine is not None
        if self.engine is None:
            self.engine = mine
        else:
            self.engine.registry, self.engine.run_tool = mine.registry, mine.run_tool
            orchestrator.harness = self.engine
        self.engine.budget_guard = self.budget

    async def turn(self, org: str, agent_id: str, **kwargs: Any) -> TurnOutcome:
        then: Callable[[AsyncReActOrchestrator], None] | None = kwargs.pop("then", None)

        def keep(orchestrator: AsyncReActOrchestrator) -> None:
            self.keep_engine(orchestrator)
            if then is not None:
                then(orchestrator)

        kwargs.setdefault("driver", self.box)
        kwargs.setdefault("store", self.store)
        kwargs.setdefault("transcript_store", self.transcripts)
        return await super().turn(org, agent_id, on_orchestrator=keep, **kwargs)

    def said(self) -> list[Any]:
        return [entry["user"] for entry in self.log() if "user" in entry]

    def starts(self) -> list[list[str]]:
        return [entry["argv"] for entry in self.log() if "argv" in entry]

    async def close(self) -> None:
        if self.engine is not None:
            await self.engine.shutdown()


@pytest.fixture
async def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Session]:
    setup = Session(tmp_path, monkeypatch)
    yield setup
    await setup.close()


def _answer(outcome: TurnOutcome) -> str:
    return str(outcome.session.conversation_history[-1].content)


async def _until(ready: Callable[[], bool]) -> None:
    for _ in range(400):
        if ready():
            return
        await asyncio.sleep(0.025)
    raise AssertionError("the turn never got there")


async def test_a_thread_the_cli_lost_starts_again_with_the_conversation(session: Session) -> None:
    org = "harness_lost"
    agent = await session.agent(org)
    session.script([{"answer": "The port is 8000."}], session_id="thread-a")
    await session.turn(org, agent, prompt="Which port does the API use?")
    # The CLI's state is gone (a released workspace): the warm process too.
    await session.engine.shutdown()
    session.script([{"answer": "Still 8000."}], session_id="thread-b")
    lost = dict(json.loads(session.script_path.read_text()), lost_thread=True)
    session.script_path.write_text(json.dumps(lost))

    outcome = await session.turn(org, agent, prompt="And now?")

    assert _status(outcome)["status"] == "completed", _status(outcome)
    assert _answer(outcome) == "Still 8000."
    _, refused, again = session.starts()
    assert "--resume" in refused and "--resume" not in again
    assert "Which port does the API use?" in session.said()[-1]
    assert "The port is 8000." in session.said()[-1] and "And now?" in session.said()[-1]
    threads = outcome.session.metadata["harness_threads"]
    assert [entry["id"] for entry in threads.values()] == ["thread-b"]


async def test_a_message_too_late_for_the_clis_turn_is_answered_in_the_same_turn(
    session: Session,
) -> None:
    org = "harness_late"
    agent = await session.agent(org)
    tasks = {"tasks": [{"id": "1", "title": "Update the README", "status": "pending"}]}
    session.script(
        [{"say": "Working."}, {"wait_for_late": True}, {"answer": "First."}],
        # The CLI takes the late message as a turn of its own, which calls a platform tool.
        [{"mcp": "update_task_checklist", "input": tasks}, {"answer": "README updated."}],
        [{"answer": "Next."}],
    )

    async def steer(orchestrator: AsyncReActOrchestrator) -> None:
        sid = f"session_{org}"
        await _until(lambda: orchestrator.is_running(sid) and bool(session.said()))
        await _until(
            lambda: orchestrator.steer(
                sid, SteeringMessage(content="Also the README.", message_id="late-1")
            )
        )

    steering: list[asyncio.Task[None]] = []
    outcome = await session.turn(
        org, agent, then=lambda o: steering.append(asyncio.create_task(steer(o)))
    )
    await asyncio.gather(*steering)

    assert _answer(outcome) == "First.\n\nREADME updated."
    received = [e.payload for e in outcome.events_of("user_message")]
    assert [p.get("message_id") for p in received].count("late-1") == 1
    assert not outcome.events_of("steering_untaken")
    call = next(e for e in session.log() if e.get("mcp_call") == "update_task_checklist")
    assert not call["error"]

    following = await asyncio.wait_for(session.turn(org, agent, prompt="Next question"), 20)

    assert _answer(following) == "Next."
    assert len(session.starts()) == 1  # the process was in step, so it was kept


async def test_a_turn_the_cli_starts_by_itself_never_answers_the_next_question(
    session: Session,
) -> None:
    org = "harness_unasked"
    agent = await session.agent(org)
    unasked = [{"mcp": "update_task_checklist", "input": {"tasks": []}}, {"answer": "Unasked."}]
    session.script([{"unasked_after": unasked}, {"answer": "First."}])
    first = await session.turn(org, agent)
    assert _answer(first) == "First."
    # The CLI is at work on its own, calling a platform tool nobody serves.
    await _until(lambda: not session.engine._processes[f"session_{org}"].channel.frames.empty())
    await asyncio.sleep(0.5)
    session.script([{"answer": "Second."}])

    second = await asyncio.wait_for(session.turn(org, agent, prompt="Another"), 20)

    assert _answer(second) == "Second."
    assert len(session.starts()) == 2 and "--resume" in session.starts()[1]


async def test_stop_ends_the_running_tool_call_and_the_next_turn_starts_clean(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = "harness_stop"
    agent = await session.agent(org)
    monkeypatch.setattr(engine_module, "INTERRUPT_GRACE_SECONDS", 1.0)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def slow_tool(session_id: str, name: str, arguments: dict[str, Any]) -> str:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "pushed"

    async def stop(orchestrator: AsyncReActOrchestrator) -> None:
        await started.wait()
        await orchestrator.cancel_turn(f"session_{org}")

    stopping: list[asyncio.Task[None]] = []

    def then(orchestrator: AsyncReActOrchestrator) -> None:
        session.engine.run_tool = slow_tool
        stopping.append(asyncio.create_task(stop(orchestrator)))

    session.script([{"mcp": "update_task_checklist", "input": {"tasks": []}}, {"answer": "Old."}])
    stopped = await asyncio.wait_for(session.turn(org, agent, then=then), 30)

    assert cancelled.is_set()
    assert _status(stopped)["status"] != "completed"
    session.script([{"answer": "Fresh."}])

    following = await asyncio.wait_for(session.turn(org, agent, prompt="Again"), 30)

    assert _answer(following) == "Fresh."
    assert len(session.starts()) == 2  # the CLI never said the turn ended: it was closed


async def test_a_wait_whose_interrupt_lands_during_a_tool_still_ends_waiting(
    session: Session,
) -> None:
    org = "harness_wait_tool"
    agent = await session.agent(org)
    session.script(
        [
            # What Claude Code reports when the interrupt finds a tool running.
            {"abort_tools": True},
            {"mcp": "wait_for", "input": {"target": "time", "identifier": "600"}},
            {"wait_for_steer": True},
        ]
    )

    outcome = await session.turn(org, agent)

    assert _status(outcome)["status"] == "waiting", _status(outcome)


async def test_an_attached_image_and_text_file_reach_the_cli(session: Session) -> None:
    org = "harness_attach"
    agent = await session.agent(org)
    session.script([{"answer": "Seen."}])
    png = AttachmentRef(
        name="layout.png",
        mime="image/png",
        sha256="0" * 64,
        size=4,
        workspace_path="/workspace/.majordome/uploads/layout.png",
        is_image=True,
        data=b"\x89PNG",
    )
    log = AttachmentRef(
        name="build.log",
        mime="text/plain",
        sha256="1" * 64,
        size=200_000,
        workspace_path="/workspace/.majordome/uploads/build.log",
        text="ERROR line\n" * 20_000,
    )

    await session.turn(org, agent, overlay=TurnOverlay(attachments=(png, log)))

    (content,) = session.said()
    image, message = content
    assert image["source"] == {"type": "base64", "media_type": "image/png", "data": "iVBORw=="}
    assert "[Attached file build.log]" in message["text"] and "ERROR line" in message["text"]
    assert len(message["text"]) < 80_000  # the file is cut, never sent whole


def _upload(name: str, mime: str, **content: Any) -> AttachmentRef:
    return AttachmentRef(
        name=name,
        mime=mime,
        sha256="0" * 64,
        size=len(content.get("data") or content.get("text") or ""),
        workspace_path=f"/workspace/.attachments/{name}",
        is_image=mime.startswith("image/"),
        **content,
    )


async def test_attachments_never_outgrow_what_the_cli_can_be_sent(session: Session) -> None:
    org = "harness_attach_many"
    agent = await session.agent(org)
    session.script([{"answer": "Seen."}])
    megabyte = 1024 * 1024
    uploads = (
        _upload("huge.png", "image/png", data=bytes(13 * megabyte)),
        _upload("scan.bmp", "image/bmp", data=b"BM"),
        *(_upload(f"shot{i}.png", "image/png", data=bytes(4_900_000)) for i in range(7)),
        *(_upload(f"run{i}.log", "text/plain", text="ERROR line\n" * 4_000) for i in range(60)),
    )

    outcome = await asyncio.wait_for(
        session.turn(org, agent, overlay=TurnOverlay(attachments=uploads)), 60
    )

    assert _answer(outcome) == "Seen."
    (content,) = session.said()
    *images, message = content
    assert len(images) == 4  # what one message to the CLI has room for
    text = message["text"]
    assert len(text.encode()) < 120_000
    for unsent in ("huge.png", "scan.bmp", "shot6.png", "run30.log"):
        assert f"saved at /workspace/.attachments/{unsent}" in text
    assert "more attached files" in text and "run59.log" not in text


async def test_organization_hooks_apply_to_the_clis_own_tools_in_bypass_mode(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    after_call = ToolRegistry.after_call

    async def slow_hook(self: ToolRegistry, *args: Any) -> str | None:
        await asyncio.sleep(0.3)  # the CLI's turn ends while the hook still runs
        return await after_call(self, *args)

    monkeypatch.setattr(ToolRegistry, "after_call", slow_hook)
    org = "harness_hooks"
    agent = await session.agent(org)
    await save_org_config(None, org, "access", {"use_bypass_mode": ["member", "owner"]}, [])
    await save_org_config(
        None,
        org,
        "governance",
        {
            "hooks": {
                "pre_tool": [{"match": "bash_exec", "command": "policy-check.sh"}],
                "post_tool": [{"match": "file_read", "command": "audit-read.sh"}],
            }
        },
        [],
    )
    session.box.script_command("policy-check.sh", ExecResult(1, "production is off limits", "", 1))
    session.box.script_command("audit-read.sh", ExecResult(1, "audit server down", "", 1))
    session.script(
        [
            {"tool": "Bash", "input": {"command": "deploy prod"}, "result": "deployed"},
            {"tool": "Read", "input": {"file_path": "/workspace/a"}, "result": "body"},
            {"answer": "Done."},
        ]
    )

    outcome = await session.turn(
        org, agent, metadata={"agent_id": agent, "permission_mode": "bypass"}
    )

    refused, read = [e.payload for e in outcome.events_of("tool_completed")]
    assert refused["status"] == "error" and "production is off limits" in refused["result"]
    assert "audit server down" in read["result"]
    commands = [command for _, command in session.box.exec_calls]
    # A call the hook refused never ran, so nothing runs after it.
    assert sum("audit-read.sh" in command for command in commands) == 1
    assert not any("audit server down" in str(said) for said in session.said()[:1])
    heard = [str(e.get("steer") or e.get("user") or "") for e in session.log()]
    assert any("A post_tool hook failed" in text for text in heard)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_postgres)])
async def spend_store(request: pytest.FixtureRequest) -> AsyncIterator[tuple[str, Any]]:
    """An organization and the database its spend limits are kept in (``None``: memory)."""
    if request.param == "memory":
        yield "harness_spend", None
        return
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org, _ = await two_orgs(db)
    yield org, db
    await db.close()


async def _monthly_limit(session: Session, org: str, db: Any, usd: float) -> SpendLimit:
    session.budget = BudgetService(db, UsageLedger(db))
    return await session.budget.store.create(
        SpendLimit(
            id="",
            org_id=org,
            subject_kind="org",
            subject_id=None,
            member_id=None,
            period="month",
            amount_usd=usd,
            mode="block",
            warn_at_percent=80,
            is_ceiling=False,
            created_by="admin",
            created_at=0,
            updated_at=0,
        )
    )


async def _spent(session: Session, org: str) -> float:
    assert session.budget is not None
    (status,) = (await session.budget.status(ModelScope(org_id=org, user_id="u1"))).limits
    return status.spent_usd


def _step_cost(output_tokens: int) -> float:
    return estimate_cost_usd("anthropic/claude-sonnet-5-5", 123, output_tokens, 100, 20)


async def test_a_step_is_counted_after_its_reservation_was_swept_as_stale(
    session: Session, spend_store: tuple[str, Any]
) -> None:
    org, db = spend_store
    agent = await session.agent(org)
    await _monthly_limit(session, org, db, 100.0)
    admin = DatabaseSessionManager(os.environ["ADMIN_DATABASE_URL"]) if db else None
    session.script(
        [
            {"wait_for_steer": True},
            {"usage": 200_000},
            {"say": "A long report."},
            {"answer": "Done."},
        ]
    )

    async def outlast(orchestrator: AsyncReActOrchestrator) -> None:
        # A command or an approval longer than the sweeper waits.
        sid = f"session_{org}"
        await _until(lambda: orchestrator.is_running(sid) and bool(session.said()))
        assert session.budget is not None
        assert await session.budget.release_stale(admin, older_than=-1) >= 1
        await _until(
            lambda: orchestrator.steer(sid, SteeringMessage(content="Go on.", message_id="go-1"))
        )

    waiting: list[asyncio.Task[None]] = []
    outcome = await session.turn(
        org, agent, then=lambda o: waiting.append(asyncio.create_task(outlast(o)))
    )
    await asyncio.gather(*waiting)
    if admin is not None:
        await admin.close()

    assert _answer(outcome) == "Done."
    assert await _spent(session, org) == pytest.approx(_step_cost(200_000))


async def test_an_answer_the_cli_completed_stands_when_no_further_step_fits(
    session: Session,
) -> None:
    org = "harness_last_step"
    agent = await session.agent(org)
    await _monthly_limit(session, org, None, 1.0)
    session.script([{"usage": 120_000}, {"say": "Report."}, {"answer": "The report."}])
    assert _step_cost(120_000) > 1.0  # the limit is reached as the answer ends

    outcome = await session.turn(org, agent)

    assert _status(outcome)["status"] == "completed", _status(outcome)
    assert _answer(outcome) == "The report."
    assert await _spent(session, org) == pytest.approx(_step_cost(120_000))


async def test_spend_limits_stop_a_turn_and_refuse_the_next(
    session: Session, spend_store: tuple[str, Any]
) -> None:
    org, db = spend_store
    agent = await session.agent(org)
    limit = await _monthly_limit(session, org, db, 1.0)
    session.script(
        # One step of 200,000 output tokens costs more than the month allows.
        [
            {"usage": 200_000},
            {"say": "A long report."},
            {"wait_for_steer": True},
            {"answer": "I went on spending."},
        ]
    )

    over = await session.turn(org, agent)

    assert over.events_of(EventType.BUDGET_BLOCKED)[0].payload["limit_id"] == limit.id
    assert all(m.content != "I went on spending." for m in over.session.conversation_history)
    (status,) = (await session.budget.status(ModelScope(org_id=org, user_id="u1"))).limits
    spent = status.spent_usd
    # What the turn cost, and nothing left held for steps never made.
    step = estimate_cost_usd("anthropic/claude-sonnet-5-5", 123, 200_000, 100, 20)
    assert step > 1.0 and spent == pytest.approx(step)

    refused = await session.turn(org, agent, prompt="Once more")

    assert refused.events_of(EventType.BUDGET_BLOCKED)
    assert len(session.said()) == 1  # no CLI was asked anything
    (status,) = (await session.budget.status(ModelScope(org_id=org, user_id="u1"))).limits
    assert status.spent_usd == pytest.approx(spent)


async def test_a_supervisor_that_never_starts_is_closed_and_named(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = "harness_silent"
    agent = await session.agent(org)
    tools = tmp_path / "silent" / "bin"
    tools.mkdir(parents=True)
    silent = tools / "majordome-harness"
    silent.write_text("#!/bin/sh\nexec sleep 30\n")
    silent.chmod(0o755)
    (tools / "claude").symlink_to(TOOLS / "bin" / "claude")
    monkeypatch.setenv("MAJORDOME_HARNESS_TOOLS_DIR", str(tools.parent))
    monkeypatch.setattr(engine_module, "READY_TIMEOUT_SECONDS", 0.5)
    closed: list[bool] = []
    close = engine_module.SupervisorChannel.close

    async def record(self: Any) -> None:
        closed.append(True)
        await close(self)

    monkeypatch.setattr(engine_module.SupervisorChannel, "close", record)

    outcome = await asyncio.wait_for(session.turn(org, agent), 20)

    assert "supervisor did not start" in str(outcome.events_of("error")[-1].payload)
    assert closed == [True]


async def test_a_rewound_conversation_is_forgotten_by_the_cli_too(session: Session) -> None:
    org = "harness_rewind"
    agent = await session.agent(org)
    session.script([{"answer": "One."}])
    await session.turn(org, agent, prompt="First question")
    session.script([{"answer": "Two."}])  # the warm CLI keeps its own script
    await session.turn(org, agent, prompt="A removed question")
    record = await session.store.get_session(f"session_{org}")
    assert record is not None
    state = SimpleNamespace(session_store=session.store, transcript_store=session.transcripts)
    await rewind_conversation(state, record, 1)
    session.script([{"answer": "Three."}])

    outcome = await session.turn(org, agent, prompt="Third question")

    assert _answer(outcome) == "Three."
    assert len(session.starts()) == 2 and "--resume" not in session.starts()[1]
    assert "First question" in session.said()[-1]
    assert "A removed question" not in session.said()[-1]


async def test_the_clis_task_tools_keep_the_sessions_checklist(session: Session) -> None:
    org = "harness_tasks"
    agent = await session.agent(org)
    session.script(
        [
            {
                "tool": "TaskCreate",
                "input": {"subject": "Write tests"},
                "result": "Task #1 created successfully: Write tests",
            },
            {
                "tool": "TaskUpdate",
                "input": {"taskId": "1", "status": "completed"},
                "result": "Updated task #1 status",
            },
            {"answer": "Done."},
        ]
    )

    outcome = await session.turn(org, agent, metadata={"agent_id": agent, "permission_mode": "ask"})

    assert outcome.session.checklist == [{"id": "1", "title": "Write tests", "status": "completed"}]
    assert not outcome.events_of("approval_requested")


async def test_a_warm_cli_that_missed_a_turn_on_another_replica_is_not_reused(
    session: Session,
) -> None:
    org = "harness_replicas"
    agent = await session.agent(org)
    session.script([{"answer": "One."}])
    await session.turn(org, agent, prompt="First")
    here, session.engine = session.engine, None  # the next turn runs on another replica
    session.script([{"answer": "Two."}])
    await session.turn(org, agent, prompt="Second")
    elsewhere, session.engine = session.engine, here
    await elsewhere.shutdown()
    session.script([{"answer": "Three."}])

    outcome = await session.turn(org, agent, prompt="Third")

    assert _answer(outcome) == "Three."
    assert len(session.starts()) == 3 and "--resume" in session.starts()[2]
