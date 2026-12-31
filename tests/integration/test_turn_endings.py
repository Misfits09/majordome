"""Each way a turn can end, told the same everywhere: to the client, the organization's webhook,
the conversation the person reads, the turn's trace, and the model at the next request.

Over a real turn, in memory and on PostgreSQL. What surrounds each ending (when a Stop comes, what
a peer takes up) is in ``test_turn_lifecycle.py`` and ``test_turn_takeover.py``."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from agent_core.turn_end import STOPPED_NOTE
from api.services import shutdown
from api.services.settings import save_org_config
from api.turns.outcome import Outcome

from specifications.interfaces.events import EventType
from tests.integration.test_turn_lifecycle import PLAN, PRICEY, SLOW, STORES
from tests.integration.test_turn_takeover import _lock_lost_to_a_peer, _statuses
from tests.support.replicas import Deployment, Model, Replica

ASKED = "Migrate the billing service"
LOOK = ("call", "list_dir", {"path": "."})


async def _to_its_end(_: Replica, __: asyncio.Task[None]) -> None:
    return None


async def _stopped_in_a_command(replica: Replica, _: asyncio.Task[None]) -> None:
    await asyncio.wait_for(replica.deployment.driver.running.wait(), 5)
    await replica.stop()


async def _stopped_in_its_text(replica: Replica, _: asyncio.Task[None]) -> None:
    await asyncio.wait_for(replica.deployment.model.streaming.wait(), 5)
    await replica.stop()


async def _server_stops(replica: Replica, turn: asyncio.Task[None]) -> None:
    await asyncio.wait_for(replica.deployment.driver.running.wait(), 5)
    shutdown.begin_shutdown()
    turn.cancel()


async def _peer_takes_the_session(replica: Replica, turn: asyncio.Task[None]) -> None:
    await asyncio.wait_for(replica.deployment.driver.running.wait(), 5)
    _lock_lost_to_a_peer(turn)


@dataclass(frozen=True)
class Case:
    outcome: Outcome
    steps: tuple[Any, ...]
    # The closing event's status, the webhook, the session's mark and the trace.
    told: tuple[str, str, str, str]
    # Found in the conversation the person reads, and in what the model is sent next.
    shown: str
    read: str
    drive: Callable[[Replica, asyncio.Task[None]], Awaitable[None]] = _to_its_end
    settings: tuple[str, dict[str, Any]] = ("general", {})


DONE = ("completed", "turn.completed", "completed", "completed")
STOPPED = ("cancelled", "turn.cancelled", "cancelled", "cancelled")
FAILED = ("error", "turn.failed", "error", "error")
# The turn goes on elsewhere: its end is told there.
ELSEWHERE = ("", "", "", "interrupted")
CASES = {
    "an answer": Case(Outcome.COMPLETED, (LOOK, ("say", "It is migrated.")), DONE, "is migrated",
        "is migrated"),
    "an answer cut at the output limit": Case(
        Outcome.COMPLETED, (("cut", PLAN),) * 12, DONE, "output token limit",
        "first the tests",
    ),
    "the step limit": Case(
        Outcome.STEP_LIMIT, (LOOK, LOOK, LOOK), DONE,
        "the scripted task", "the scripted task", settings=("general", {"max_turns": 2}),
    ),
    "the cost limit": Case(
        Outcome.COST_LIMIT, ((*LOOK, PRICEY),),
        ("completed", "turn.failed", "cost_limit", "completed"),
        "cost limit", "cost limit", settings=("budgets", {"max_turn_cost_usd": 0.01}),
    ),
    "a wait": Case(
        Outcome.WAITING,
        (("say_and_call", "I wait for the copy.", "wait_for", {"target": "time", "identifier": "600"}),),
        ("waiting", "turn.completed", "waiting", "completed"),
        "I wait for the copy.", "I wait for the copy.",
    ),
    "a Stop in a command": Case(
        Outcome.CANCELLED, (SLOW,), STOPPED, "The turn was stopped", STOPPED_NOTE,
        _stopped_in_a_command,
    ),
    "a Stop in its text": Case(
        Outcome.CANCELLED, (LOOK, ("hang", PLAN)), STOPPED, PLAN.strip(), STOPPED_NOTE,
        _stopped_in_its_text,
    ),
    "a provider that fails": Case(
        Outcome.FAILED, (("break", ""),), FAILED, "The turn failed", ASKED
    ),
    "a provider that fails in its text": Case(
        Outcome.FAILED, (LOOK, ("break", PLAN)), FAILED, "The turn failed", PLAN.strip()
    ),
    "a server that stops": Case(Outcome.INTERRUPTED, (SLOW,), ELSEWHERE, "", ASKED, _server_stops),
    "a session a peer took": Case(
        Outcome.SUPERSEDED, (SLOW,), ELSEWHERE, "", ASKED, _peer_takes_the_session
    ),
}  # fmt: skip


def test_every_ending_is_here() -> None:
    assert {case.outcome for case in CASES.values()} == set(Outcome)


@pytest.fixture(params=STORES)
async def deployment(request: pytest.FixtureRequest) -> AsyncIterator[Deployment]:
    opened = await Deployment(postgres=request.param == "postgres").open()
    with opened.recording_webhooks():
        yield opened
    shutdown.reset_for_tests()
    await opened.close()


def _paired(messages: list[Any]) -> None:
    """Every tool call has its one result, right after it: providers refuse anything else."""
    due: list[str] = []
    for message in messages:
        if message.role == "tool":
            assert message.tool_call_id in due
            due.remove(message.tool_call_id)
            continue
        assert not due, "a call was left without its result"
        due = [call["id"] for call in message.tool_calls or []]
    assert not due


@pytest.mark.parametrize("name", CASES)
async def test_an_ending_is_told_the_same_everywhere(deployment: Deployment, name: str) -> None:
    case = CASES[name]
    status, webhook, mark, trace = case.told
    domain, values = case.settings
    model = deployment.model = Model(*case.steps)
    replica = Replica(deployment)
    with replica.acting():
        await save_org_config(deployment.db, deployment.org, domain, values, [])
        turn = await replica.send(ASKED, model="claude-3-5-sonnet")
        await case.drive(replica, turn)
        await asyncio.wait({turn}, timeout=20)
        assert turn.done()
        await asyncio.sleep(0.05)

        closing = [e for e in deployment.events(EventType.STATUS_CHANGED) if e.get("final")]
        assert [(e["status"], e["outcome"]) for e in closing] == (
            [(status, case.outcome.value)] if status else []
        )
        assert [(event, d["outcome"]) for event, d in deployment.webhooks] == (
            [(webhook, case.outcome.value)] if webhook else []
        )
        session = await deployment.session()
        assert await deployment.said("user") == [ASKED]
        if status:
            assert not session.is_processing
            assert session.metadata["last_turn_status"] == mark
            shown = session.conversation_history[1:]
            assert case.shown in str([(m.content, m.tool_calls) for m in shown])
        if deployment.db is not None:
            assert await _statuses(deployment) == [trace]

        # The person writes again: the model reads what happened, once, in a valid conversation.
        shutdown.reset_for_tests()
        model.steps = []
        await save_org_config(deployment.db, deployment.org, domain, {}, [])
        await asyncio.wait_for(await replica.send("And now?"), 10)
    assert deployment.endings()[-1] == "completed"
    read = deployment.model.last_conversation()
    users = [text for role, text in read if role == "user"]
    assert users.count(ASKED) == 1 and users[-1] == "And now?"
    assert any(case.read in text for _, text in read)
    _paired(model.work[-1].messages)
