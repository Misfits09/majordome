"""A subagent in the background, over whole turns: its report wakes the session that waits for it,
and one that is cancelled asks the model for nothing more. In memory and on PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.services.subagent_runs import get_subagent_run_store
from api.turns import waits

from specifications.interfaces.llm import StreamChunk
from tests.integration.test_turn_lifecycle import STORES
from tests.support.replicas import Deployment, Model, Replica, eventually

DELEGATE = (
    "call",
    "delegate_subagent",
    {"role": "explorer", "task": "Read the ledger", "background": True},
)
LOOK = ("call", "list_dir", {"path": "."})


class ParentAndChild(Model):
    """The main agent follows ``steps`` (``$CHILD`` is the id it was given), its subagent
    ``child_steps``, each one only once ``go_on`` is set."""

    def __init__(self, *steps: Any, child: tuple[Any, ...]) -> None:
        super().__init__(*steps)
        self.child = Model(*child)
        self.child_asked, self.go_on = asyncio.Event(), asyncio.Event()

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        if request.tools and "delegate_subagent" not in {tool.name for tool in request.tools}:
            self.child_asked.set()
            await self.go_on.wait()
            async for chunk in self.child.chat_stream(request):
                yield chunk
            return
        found = re.search(r"sub_[0-9a-f]+", " ".join(m.content or "" for m in request.messages))
        if request.tools and found:
            self.steps = json.loads(json.dumps(self.steps).replace("$CHILD", found[0]))
            self.steps = [tuple(step) for step in self.steps]
        async for chunk in super().chat_stream(request):
            yield chunk


@pytest.fixture(params=STORES)
async def deployment(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Deployment]:
    monkeypatch.setattr(waits, "SUBAGENT_POLL_SECONDS", 0.02)
    opened = await Deployment(postgres=request.param == "postgres").open()
    with opened.recording_webhooks():
        yield opened
    await opened.close()


async def _run(deployment: Deployment, subagent_id: str) -> Any:
    store = get_subagent_run_store(deployment.db)
    return await store.get_run(deployment.org, deployment.session_id, subagent_id)


async def _child_id(deployment: Deployment) -> str:
    log = " ".join(m.content or "" for m in await deployment.log())
    found = re.search(r"sub_[0-9a-f]+", log)
    assert found
    return found[0]


async def test_a_background_subagents_report_wakes_the_session_that_waits_for_it(
    deployment: Deployment,
) -> None:
    model = deployment.model = ParentAndChild(
        DELEGATE,
        ("call", "wait_for", {"target": "subagent", "identifier": "$CHILD"}),
        ("say", "The ledger balances."),
        child=(LOOK, ("say", "LEDGER-OK"), ("call", "report", {"summary": "LEDGER-OK"})),
    )
    replica = Replica(deployment)
    with replica.acting():
        await asyncio.wait_for(await replica.send("Check the ledger"), 10)
        assert deployment.endings() == ["waiting"], "the turn is over, the child is not"
        await asyncio.sleep(0.1)
        assert deployment.endings() == ["waiting"], "nothing wakes it before the child ends"

        model.go_on.set()
        await deployment.ended(2)
        child = await _child_id(deployment)
        assert (await _run(deployment, child)).status == "completed"
    assert deployment.endings() == ["waiting", "completed"]
    assert (await deployment.said())[-1] == "The ledger balances."
    last = "\n".join(m.content or "" for m in model.work[-1].messages)
    assert f"Subagent {child} finished" in last and "LEDGER-OK" in last
    assert await deployment.said("user") == ["Check the ledger"], "the wake is not the person's"


async def test_a_cancelled_background_subagent_asks_the_model_for_nothing_more(
    deployment: Deployment,
) -> None:
    model = deployment.model = ParentAndChild(
        DELEGATE,
        ("call", "bash_exec", {"command": "slow build"}),
        ("call", "subagent_cancel", {"subagent_id": "$CHILD"}),
        ("call", "subagent_status", {"subagent_id": "$CHILD"}),
        ("say", "Stopped it."),
        child=(LOOK,) * 5,
    )
    replica = Replica(deployment)
    with replica.acting():
        turn = await replica.send("Look, then change your mind")
        await asyncio.wait_for(model.child_asked.wait(), 5)
        await asyncio.wait_for(deployment.driver.running.wait(), 5)
        deployment.driver.release.set()
        await asyncio.wait_for(turn, 10)
        # Whatever held its request back lets go now: nobody is there to go on.
        model.go_on.set()
        await eventually(lambda: not replica.orchestrator.subagent_runner._background)
        await asyncio.sleep(0.1)
        run = await _run(deployment, await _child_id(deployment))
    assert deployment.endings() == ["completed"]
    assert model.child.requests == []
    assert run.status == "cancelled"
    status = [m.content or "" for m in model.work[-1].messages if m.role == "tool"][-1]
    assert "cancelled" in status
