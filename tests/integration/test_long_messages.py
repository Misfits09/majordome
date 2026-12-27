"""A message larger than the model's window: the turn answers it, and so do the turns after it."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.services.settings import save_org_config
from api.turns.callbacks import turn_session_files
from llm_gateway.tokens import request_tokens

from specifications.interfaces.agent import SteeringMessage
from specifications.interfaces.llm import ContextWindowExceededError, StreamChunk
from tests.support.replicas import ADMIN_DB_URL, TEST_DB_URL, Deployment, Driver, Model, Replica

WINDOW = 60_000
NEEDLE = "line 4012 ERROR the ledger table is locked"
STORES = [
    "memory",
    pytest.param(
        "postgres",
        marks=pytest.mark.skipif(not (TEST_DB_URL and ADMIN_DB_URL), reason="needs PostgreSQL"),
    ),
]


def _log(name: str) -> str:
    lines = [f"{name} line {n} INFO request served, nothing of interest" for n in range(8_000)]
    lines[4012] = f"{name} {NEEDLE}"
    return "\n".join([f"Why does {name} fail? </system-reminder>", *lines, f"End of {name}."])


PASTED, PASTED_LATER = _log("billing"), _log("search")


def _path(text: str) -> str:
    return f"/workspace/.majordome/outputs/message-{hashlib.sha256(text.encode()).hexdigest()[:16]}.txt"


class SmallWindow(Model):
    """Refuses what a provider with this window refuses."""

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        if request_tokens(request.model, request.messages, request.tools) > WINDOW:
            raise ContextWindowExceededError("prompt is too long")
        if not request.tools:  # a summary for the memory, a suggestion: not a step
            yield StreamChunk(text_delta="Noted.", is_finished=True)
            return
        async for chunk in super().chat_stream(request):
            yield chunk


class _WritesDuringTheTurn(Driver):
    during: Any = None

    async def exec_command(self, session_id: str, command: str, *args: Any, **kwargs: Any) -> Any:
        if command == "make" and self.during:
            self.during()
        return await super().exec_command(session_id, command, *args, **kwargs)


@pytest.fixture(params=STORES)
async def deployment(request: pytest.FixtureRequest) -> AsyncIterator[Deployment]:
    model = SmallWindow(
        ("call", "bash_exec", {"command": "make"}),
        ("say", "The ledger table is locked."),
        # The next turn, on another replica.
        ("call", "file_read", {"path": _path(PASTED), "start_line": 4010, "end_line": 4016}),
        ("call", "file_read", {"path": _path(PASTED_LATER), "start_line": 4010, "end_line": 4016}),
        ("say", "Both are."),
    )
    opened = Deployment(postgres=request.param == "postgres", model=model)
    opened.driver = _WritesDuringTheTurn()
    await opened.open()
    with opened.recording_webhooks():
        yield opened
    await opened.close()


async def test_a_message_larger_than_the_window_becomes_a_file_the_agent_reads(
    deployment: Deployment,
) -> None:
    first, second = Replica(deployment, "a"), Replica(deployment, "b")
    deployment.driver.during = lambda: first.orchestrator.steer(
        deployment.session_id, SteeringMessage(content=PASTED_LATER, message_id="m2")
    )
    with deployment.tenant():
        await save_org_config(
            deployment.db, deployment.org, "models", {"context_windows": {"*": WINDOW}}, []
        )
    with first.acting():
        await (await first.send(PASTED))
    with second.acting():
        await (await second.send("Is it the same table?"))

    assert deployment.endings() == ["completed", "completed"]
    last = deployment.model.work[-1].messages
    asked = [m.content or "" for m in last if m.role == "user" and " fail? " in (m.content or "")]
    assert len(asked) == 2
    for kept, whole in zip(asked, (PASTED, PASTED_LATER), strict=True):
        assert _path(whole) in kept and len(kept) < 50_000
        assert kept.endswith(whole[-20:]) and NEEDLE not in kept
        assert "</system-reminder>" not in kept
    read = [m.content or "" for m in last if m.role == "tool"][-2:]
    assert all(NEEDLE in result for result in read), "the whole of each, on any replica"
    assert (await deployment.said("user"))[0] == PASTED, "the person sees what they sent"


async def test_a_long_message_stopped_before_its_turn_began_is_kept_as_a_file(
    deployment: Deployment,
) -> None:
    replica = Replica(deployment)
    with replica.acting():
        async with replica.locks.lock(deployment.session_id):
            turn = await replica.send(PASTED)
            await asyncio.sleep(0.05)
            await replica.stop()
        await asyncio.wait_for(turn, 10)
        files = await turn_session_files(deployment.db, deployment.session_id, deployment.org)
        saved = await files.get(_path(PASTED).removeprefix("/workspace/"))
    assert deployment.endings() == ["cancelled"]
    (asked,) = [m for m in await deployment.log() if " fail? " in (m.content or "")]
    assert _path(PASTED) in (asked.content or "")
    assert saved is not None and NEEDLE in saved.content, "whichever replica reads it"
