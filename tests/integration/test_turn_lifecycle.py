"""How a turn starts, stops and ends: over a real turn, in memory and on PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from agent_core.react_loop import ReActLoop
from agent_core.turn_end import STOPPED_NOTE
from api.routers import goals
from api.services.accepted_turns import AcceptedTurnStore, live_accepted
from api.services.queued_messages import hold_for_running_turn, turn_running
from api.services.session_purge import purge_session
from api.services.settings import save_org_config
from api.turns import runner as runner_module
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from llm_gateway.tokens import request_tokens

from specifications.interfaces.agent import TurnPolicy
from specifications.interfaces.events import EventType
from specifications.interfaces.llm import ChatMessage, StreamChunk
from specifications.interfaces.turn_marks import LAST_TURN_ERROR_KEY
from tests.support.replicas import ADMIN_DB_URL, TEST_DB_URL, Deployment, Model, Replica, eventually

PLAN = "The plan: first the tests, then the code. " * 8
SLOW = ("call", "bash_exec", {"command": "slow migration"})
STORES = [
    "memory",
    pytest.param(
        "postgres",
        marks=pytest.mark.skipif(not (TEST_DB_URL and ADMIN_DB_URL), reason="needs PostgreSQL"),
    ),
]


@pytest.fixture(params=STORES)
async def deployment(request: pytest.FixtureRequest) -> AsyncIterator[Deployment]:
    opened = await Deployment(postgres=request.param == "postgres").open()
    with opened.recording_webhooks():
        yield opened
    await opened.close()


async def _hold(replica: Replica, prompt: str, message_id: str, **choices: Any) -> Any:
    d = replica.deployment
    return await hold_for_running_turn(
        session_store=d.store,
        orchestrator=replica.orchestrator,
        event_bus=d.bus,
        db_mgr=d.db,
        org_id=d.org,
        session_id=d.session_id,
        prompt=prompt,
        delivery="queue",
        message_id=message_id,
        author_user_id=f"user_{d.org}",
        overlay=None,
        **choices,
    )


# -- Stop, at each moment of a turn --------------------------------------------------------


@pytest.mark.parametrize(
    "moment", ["at_once", "prompt", "working_memory", "opening", "opened", "started"]
)
async def test_a_stop_before_the_first_step_leaves_nothing_running(
    deployment: Deployment, moment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    replica, reached, release = Replica(deployment), asyncio.Event(), asyncio.Event()

    async def blocked(*_: Any, **__: Any) -> Any:
        reached.set()
        await release.wait()
        raise AssertionError("it went on")

    def then_blocked(step: Any) -> Any:
        async def wrapped(*args: Any, **choices: Any) -> Any:
            await step(*args, **choices)
            return await blocked()

        return wrapped

    if moment == "prompt":
        monkeypatch.setattr(runner_module, "build_system_prompt", blocked)
    elif moment == "working_memory":
        monkeypatch.setattr(replica.orchestrator.requests, "read_working_memory", blocked)
    elif moment in ("opening", "opened"):
        flush = replica.orchestrator.conversations.flush
        opening = blocked if moment == "opening" else then_blocked(flush)

        async def held(*args: Any) -> Any:
            # The opening write only: the stopped turn writes once more as it ends, and may do so
            # before ``stop`` returns.
            return await (flush if reached.is_set() else opening)(*args)

        monkeypatch.setattr(replica.orchestrator.conversations, "flush", held)
    elif moment == "started":
        monkeypatch.setattr(AcceptedTurnStore, "start", then_blocked(AcceptedTurnStore.start))
    with replica.acting():
        turn = await replica.send("Deploy it")
        if moment != "at_once":
            await asyncio.wait_for(reached.wait(), 5)
        await replica.stop()
        monkeypatch.undo()
        await asyncio.wait_for(turn, 10)

        assert deployment.model.requests == [], "no model call follows a Stop"
        assert deployment.endings() == ["cancelled"]
        assert [event for event, _ in deployment.webhooks] == ["turn.cancelled"]
        assert not (await deployment.session()).is_processing

        await asyncio.wait_for(await replica.send("What did I ask?"), 10)
    assert deployment.endings() == ["cancelled", "completed"]
    seen = deployment.model.last_conversation()
    assert seen.count(("user", "Deploy it")) == 1
    assert [text for role, text in seen if role == "assistant"] == [STOPPED_NOTE]
    kept = [(m.role, m.content) for m in await deployment.log()]
    assert kept[:3] == [
        ("user", "Deploy it"),
        ("assistant", STOPPED_NOTE),
        ("user", "What did I ask?"),
    ]
    assert not live_accepted


async def test_a_failure_while_the_turn_is_set_up_ends_it(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    replica = Replica(deployment)

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the sandbox did not answer")

    monkeypatch.setattr(replica.orchestrator.requests, "read_working_memory", broken)
    with replica.acting():
        await asyncio.wait_for(await replica.send("Go"), 10)
        monkeypatch.undo()
        await asyncio.wait_for(await replica.send("Again"), 10)
    assert deployment.endings() == ["failed", "completed"]


@pytest.mark.parametrize("waits_for", ["session", "slot"])
async def test_a_stop_reaches_a_turn_that_waits_to_start(
    deployment: Deployment, waits_for: str
) -> None:
    replica = Replica(deployment, slots=1)
    with replica.acting():
        if waits_for == "slot":
            occupied = replica.gate.slot()
        else:
            occupied = replica.locks.lock(deployment.session_id)
        async with occupied:
            turn = await replica.send("Delete the old rows")
            await asyncio.sleep(0.05)
            await replica.stop()
            if waits_for == "slot":
                await asyncio.wait_for(turn, 10)
        await asyncio.wait_for(turn, 10)
    assert deployment.model.requests == [] and deployment.endings() == ["cancelled"]
    assert await deployment.said("user") == ["Delete the old rows"], "what was sent is kept"


async def test_a_stop_in_the_middle_of_the_answer_keeps_it_and_starts_nothing_more(
    deployment: Deployment,
) -> None:
    deployment.model = Model(("hang", PLAN))
    replica = Replica(deployment)
    with replica.acting():
        turn = await replica.send("Write a plan")
        await asyncio.wait_for(deployment.model.streaming.wait(), 5)
        await replica.stop()
        await asyncio.wait_for(turn, 10)

        assert deployment.endings() == ["cancelled"]
        assert (await deployment.said())[-1] == PLAN.strip()
        ((event, details),) = deployment.webhooks
        assert (event, details["outcome"]) == ("turn.cancelled", "cancelled")
        assert len(deployment.model.requests) == 1, "no suggestion, title or summary"
        assert (await deployment.session()).metadata["last_turn_status"] == "cancelled"

        await asyncio.wait_for(await replica.send("Do point 2 differently"), 10)
    answers = [text for role, text in deployment.model.last_conversation() if role == "assistant"]
    assert "first the tests" in answers[-1] and STOPPED_NOTE in answers[-1]


async def test_what_a_person_queued_runs_after_their_stop_but_nothing_the_platform_started(
    deployment: Deployment,
) -> None:
    deployment.model = Model(SLOW)
    replica = Replica(deployment)
    with replica.acting():
        turn = await replica.send("Migrate")
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
        await _hold(replica, "then write the notes", "m-notes")
        await replica.send("CI ended.", synthetic_prompt=True)
        await replica.stop()
        await asyncio.wait_for(turn, 10)
        await deployment.ended(2)
        await asyncio.sleep(0.1)
    assert deployment.endings() == ["cancelled", "completed"]
    assert await deployment.said("user") == ["Migrate", "then write the notes"]


# -- one outcome ---------------------------------------------------------------------------


async def test_a_turn_that_breaks_in_the_middle_of_its_text_failed(deployment: Deployment) -> None:
    text = "Here is what I found so far. " * 10
    deployment.model = Model(("break", text))
    replica = Replica(deployment)
    with replica.acting():
        await asyncio.wait_for(await replica.send("Audit it"), 30)

        assert deployment.endings() == ["failed"]
        assert [event for event, _ in deployment.webhooks] == ["turn.failed"]
        session = await deployment.session()
        assert session.metadata["last_turn_status"] == "error"
        assert session.metadata[LAST_TURN_ERROR_KEY]["error"]
        partial, failure = (await deployment.said())[-2:]
        assert partial == text.strip() and failure.startswith("**The turn failed:**")

        deployment.model.steps = []
        await asyncio.wait_for(await replica.send("Go on"), 10)
    assert any(text.strip() in said for _, said in deployment.model.last_conversation())
    assert LAST_TURN_ERROR_KEY not in (await deployment.session()).metadata


async def test_a_failure_after_a_tool_call_starts_no_continuation(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment.model = Model(("call", "list_dir", {"path": "."}))
    replica = Replica(deployment)
    await deployment.store.mutate_session(
        deployment.session_id,
        deployment.org,
        lambda r: r.metadata.update(plan_md="- [ ] still to do"),
    )

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("engine error")

    monkeypatch.setattr(ReActLoop, "_after_tool_calls", broken)
    with replica.acting():
        await asyncio.wait_for(await replica.send("Do it all"), 10)
        await asyncio.sleep(0.1)
    assert deployment.endings() == ["failed"]
    history = (await deployment.session()).conversation_history
    assert not any("Turn Budget Exceeded" in (m.content or "") for m in history)


PRICEY = {"prompt_tokens": 1000, "completion_tokens": 200_000}


@pytest.mark.parametrize("last_step", ["a tool call", "an answer"])
async def test_the_cost_limit_ends_a_turn_with_words(
    deployment: Deployment, last_step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    step: tuple[Any, ...] = (
        ("call", "bash_exec", {"command": "rm -rf build"}, PRICEY)
        if last_step == "a tool call"
        else ("say", "The build is fixed.", PRICEY)
    )
    deployment.model = Model(step)
    replica = Replica(deployment)
    original = replica.orchestrator.process_user_turn

    def limited(*args: Any, policy: TurnPolicy, **kwargs: Any) -> Any:
        return original(*args, policy=replace(policy, max_turn_cost_usd=0.01), **kwargs)

    monkeypatch.setattr(replica.orchestrator, "process_user_turn", limited)
    with replica.acting():
        await asyncio.wait_for(await replica.send("Fix the build", model="claude-3-5-sonnet"), 10)
        answer = (await deployment.said())[-1]
        if last_step == "an answer":
            assert deployment.endings() == ["completed"] and answer == "The build is fixed."
        else:
            assert deployment.endings() == ["cost_limit"]
            assert "cost limit" in answer and "$0.01" in answer
            assert [event for event, _ in deployment.webhooks] == ["turn.failed"]
            assert "rm -rf build" not in deployment.driver.commands(), (
                "the call past the limit did not run"
            )
        monkeypatch.undo()
        await asyncio.wait_for(await replica.send("continue"), 10)
    roles = [role for role, _ in deployment.model.last_conversation()]
    assert roles[-3:] == ["user", "assistant", "user"], "the reply is in the next request"


async def test_a_stop_forgets_the_wake_that_waits_behind_the_turn(deployment: Deployment) -> None:
    deployment.model = Model(SLOW)
    replica = Replica(deployment)
    with replica.acting():
        turn = await replica.send("Migrate")
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
        wake = await replica.send("Your wait is over.", synthetic_prompt=True)
        await replica.stop()
        await asyncio.wait_for(asyncio.gather(turn, wake), 10)
    assert deployment.endings() == ["cancelled"]
    assert not live_accepted, "a server that stops waits for these"


@asynccontextmanager
async def _compacting(
    replica: Replica, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[[], Awaitable[dict[str, Any]]]]:
    """What the person's ``/compact`` answers, on this replica."""
    deployment = replica.deployment
    app = FastAPI()
    app.include_router(goals.router)
    app.state = replica.state

    async def owner(*_: Any, **__: Any) -> Any:
        return await deployment.session(), None

    monkeypatch.setattr(goals, "session_for_caller", owner)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as page:

        async def compact() -> dict[str, Any]:
            answer = await page.post(f"/v1/sessions/{deployment.session_id}/compact")
            body: dict[str, Any] = answer.json()
            return body

        yield compact


async def test_compacting_while_a_command_runs_leaves_the_turn_alone(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment.model = Model(SLOW)
    replica = Replica(deployment)
    async with _compacting(replica, monkeypatch) as compact:
        with replica.acting():
            turn = await replica.send("Migrate")
            await asyncio.wait_for(deployment.driver.running.wait(), 5)
            refused = await compact()
            deployment.driver.release.set()
            await asyncio.wait_for(turn, 10)
            (result,) = [m.content for m in await deployment.log() if m.role == "tool"]
            assert "done" in (result or ""), "the command's own result, and only that"
            assert refused["status"] == "skipped" and "turn is running" in refused["message"]
            for _ in range(3):
                await asyncio.wait_for(await replica.send(PLAN), 10)
            assert (await compact())["status"] == "compacted"


def _read(n: int, size: int) -> list[ChatMessage]:
    call = {"id": f"r{n}", "type": "function",
            "function": {"name": "file_read", "arguments": f'{{"path": "log{n}"}}'}}  # fmt: skip
    return [
        ChatMessage(role="assistant", tool_calls=[call]),
        ChatMessage(role="tool", content="alpha beta, " * (size // 12), tool_call_id=f"r{n}"),
    ]


async def _with_window(deployment: Deployment, window: int, log: list[ChatMessage]) -> None:
    with deployment.tenant():
        await save_org_config(
            deployment.db, deployment.org, "models", {"context_windows": {"*": window}}, []
        )
        await deployment.transcripts.append(deployment.session_id, deployment.org, log)


async def test_compacting_too_few_steps_forgets_nothing(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reads fill the window, and are all there is: nothing can be summarised yet."""
    done = "Done: the bug was in billing.py"
    log = [ChatMessage(role="user", content="Fix the bug, never touch prod")]
    log += [*_read(1, 30_000), *_read(2, 30_000), ChatMessage(role="assistant", content=done)]
    await _with_window(deployment, 16_000, log)
    replica = Replica(deployment)
    async with _compacting(replica, monkeypatch) as compact:
        with replica.acting():
            assert (await compact())["status"] == "skipped"
            await asyncio.wait_for(await replica.send("Which file was it?"), 10)
    said = "\n".join(m.content or "" for m in deployment.model.work[-1].messages)
    assert "Fix the bug, never touch prod" in said and done in said


async def test_compacting_on_request_fits_the_window_the_organization_set(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = 16_000
    log = []
    for n in range(8):
        log += [ChatMessage(role="user", content=f"Point {n}. " + "in detail, " * 1_000)]
        log += _read(n, 600)
    await _with_window(deployment, window, log)
    replica = Replica(deployment)
    async with _compacting(replica, monkeypatch) as compact:
        with replica.acting():
            assert (await compact())["status"] == "compacted"
    with deployment.tenant():
        kept = await deployment.compactions.get_latest_compaction(
            deployment.session_id, deployment.org
        )
    assert "Point 0." in "".join(m.content or "" for m in kept.compacted_messages)
    assert request_tokens("m", kept.compacted_messages) < window * 0.6


# -- the conversation, on several replicas ---------------------------------------------------


async def test_each_replica_sees_what_the_others_added_or_rewound(deployment: Deployment) -> None:
    a, b = Replica(deployment, "a"), Replica(deployment, "b")
    with a.acting():
        await (await a.send("Use PostgreSQL"))
    with b.acting():
        await (await b.send("No, use SQLite"))
    with a.acting():
        await (await a.send("Go on"))
    asked = [text for role, text in deployment.model.last_conversation() if role == "user"]
    assert asked == ["Use PostgreSQL", "No, use SQLite", "Go on"]

    # A rewind on ``a``, then as many messages again: ``b`` cannot tell from the length.
    with a.acting():
        await deployment.transcripts.truncate_to_turn(deployment.session_id, deployment.org, 1)
        await a.orchestrator.forget_conversation(deployment.session_id, propagate=False)
        await (await a.send("Use MariaDB"))
        await (await a.send("And Redis"))
    with b.acting():
        await (await b.send("Go on"))
    asked = [text for role, text in deployment.model.last_conversation() if role == "user"]
    assert asked == ["Use PostgreSQL", "Use MariaDB", "And Redis", "Go on"]


@pytest.mark.parametrize("failures", [1, 100])
async def test_a_failed_read_of_the_conversation_never_loses_it(
    deployment: Deployment, failures: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_core.conversation_log.RETRY_SECONDS", 0.001)
    with (first := Replica(deployment)).acting():
        await (await first.send("My name is Ada"))
    replica, left = Replica(deployment), [failures]
    original = deployment.transcripts.load

    async def load(*args: Any, **kwargs: Any) -> Any:
        if left[0]:
            left[0] -= 1
            raise ConnectionError("connection dropped")
        return await original(*args, **kwargs)

    monkeypatch.setattr(deployment.transcripts, "load", load)
    with replica.acting():
        await (await replica.send("Remember it"))
        left[0] = 0
        await (await replica.send("What is my name?"))
    assert deployment.endings() == [
        "completed",
        "failed" if failures > 1 else "completed",
        "completed",
    ]
    asked = [text for role, text in deployment.model.last_conversation() if role == "user"]
    assert asked[0] == "My name is Ada" and asked[-1] == "What is my name?"


# -- slots, clean-up and background work -----------------------------------------------------


async def test_turns_that_wait_for_their_session_take_no_slot(deployment: Deployment) -> None:
    replica = Replica(deployment, slots=1)
    with replica.acting():
        async with replica.locks.lock(deployment.session_id):
            queued = [await replica.send(f"message {n}") for n in range(2)]
            await asyncio.sleep(0.05)
            assert (replica.gate.active, replica.gate.queued) == (0, 0)
            async with asyncio.timeout(1), replica.gate.slot():
                pass  # Another session's turn starts.
        await asyncio.wait_for(asyncio.gather(*queued), 10)
    assert deployment.endings() == ["completed", "completed"]


@pytest.mark.parametrize(
    "step", ["_stop_turn_hold", "_close_tools", "_save_trace", "_record_metrics", "_mark_ending"]
)
async def test_a_clean_up_step_that_fails_leaves_the_session_free(
    deployment: Deployment, step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment.model = Model(SLOW)
    replica, original, broken = Replica(deployment), getattr(runner_module.TurnRunner, step), [1]

    async def breaks_once(self: Any) -> None:
        if broken:
            broken.pop()
            raise ConnectionError("the database went away")
        await original(self)

    monkeypatch.setattr(runner_module.TurnRunner, step, breaks_once)
    with replica.acting():
        await replica.send("First")
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
        await _hold(replica, "Second", "m-second")
        deployment.driver.release.set()
        await deployment.ended(2)
    assert await deployment.said("user") == ["First", "Second"]
    assert not (await deployment.session()).is_processing


async def test_the_next_message_does_not_wait_for_background_model_calls(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    never, summarising = asyncio.Event(), asyncio.Event()

    async def slow_summary(*_: Any, **__: Any) -> None:
        summarising.set()
        await never.wait()

    monkeypatch.setattr(runner_module, "housekeeping", slow_summary)
    replica = Replica(deployment, slots=1)
    with replica.acting():
        first = await replica.send("Hello")
        await asyncio.wait_for(summarising.wait(), 5)
        assert not await turn_running(
            deployment.store,
            replica.orchestrator,
            deployment.db,
            deployment.org,
            deployment.session_id,
        )
        second = await replica.send("And now this")
        await deployment.ended(2)
        never.set()
        await asyncio.gather(first, second)


# -- deleting a session ----------------------------------------------------------------------


async def test_deleting_a_session_stops_its_turn_and_opens_no_sandbox_again(
    deployment: Deployment,
) -> None:
    deployment.model = Model(
        SLOW, *[("call", "bash_exec", {"command": f"echo {n}"}) for n in range(5)]
    )
    replica = Replica(deployment)
    with replica.acting():
        turn = await replica.send("Work for an hour")
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
        await _hold(replica, "and then more", "m-more")

        await purge_session(replica.state, await deployment.session())
        await asyncio.wait_for(turn, 10)
        await asyncio.sleep(0.1)

    assert len(deployment.model.work) == 1 and not any(
        command.startswith("echo") for command in deployment.driver.commands()
    )
    assert await deployment.store.get_session(deployment.session_id) is None
    assert deployment.session_id not in deployment.driver._specs, "no workspace is left"


class _ChildThatReads(Model):
    """The parent follows the script; the child it delegates to never finishes reading."""

    async def chat_stream(self, request: Any) -> AsyncIterator[Any]:
        if any("Read everything" in str(m.content) for m in request.messages if m.role == "user"):
            await self.hold.wait()
        async for chunk in super().chat_stream(request):
            yield chunk


async def test_a_stop_leaves_background_subagents_and_a_deletion_ends_them(
    deployment: Deployment,
) -> None:
    delegation = {"role": "explorer", "task": "Read everything", "background": True}
    deployment.model = _ChildThatReads(("call", "delegate_subagent", delegation), SLOW)
    replica = Replica(deployment)
    children = replica.orchestrator.subagent_runner._background
    with replica.acting():
        turn = await replica.send("Look around")
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
        await replica.stop()
        await asyncio.wait_for(turn, 10)
        assert len(children) == 1

        await purge_session(replica.state, await deployment.session())
        await eventually(lambda: not children)


class ServiceUnavailableError(Exception):
    """What a provider's client raises while the provider is away."""


async def test_a_stop_while_the_provider_is_away_keeps_the_answer_given_so_far(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = deployment.model = Model(("cut", "The first half."), ("hang", "never kept"))
    answers = model.chat_stream

    async def breaks_after_the_cut(request: Any) -> AsyncIterator[StreamChunk]:
        cut = model.step_index == 1
        async for chunk in answers(request):
            yield chunk
            if cut and request.tools:
                raise ServiceUnavailableError("503")

    monkeypatch.setattr(model, "chat_stream", breaks_after_the_cut)
    a = Replica(deployment, "a")
    with a.acting():
        turn = await a.send("Explain")
        await eventually(
            lambda: any(
                p.get("status") == "retrying" for p in deployment.events(EventType.STATUS_CHANGED)
            )
        )
        await a.stop()
        await asyncio.wait({turn}, timeout=10)
    shown = "\n".join(await deployment.said("assistant"))
    log = "\n".join(m.content or "" for m in await deployment.log())
    assert "The first half." in shown and "The first half." in log
    assert "never kept" not in shown + log
