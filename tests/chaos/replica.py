"""An API replica for the crash test: the real app on PostgreSQL, with a model that behaves like
one (it repeats a step only if it cannot see that it did it) and a sandbox that logs to a file
shared by the replicas.

Run as ``python -m tests.chaos.replica PORT``; ``REPLICA_HANGS=1`` makes its model never answer
once the step is done, so it can be killed in the middle of the turn.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import uvicorn
from api.services import turn_trace
from llm_gateway.stub import CALL_MARKER, DeterministicStubGateway
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.llm import ChatMessage, ModelRequest, StreamChunk

# A short lease, so the survivor takes over in seconds. Set before the app imports them.
turn_trace.LEASE_HEARTBEAT_SECONDS = 1
turn_trace.LEASE_TTL_SECONDS = 4

_stream = DeterministicStubGateway.chat_stream
_exec = FakeSandboxDriver.exec_command


def _prompt_text(messages: list[ChatMessage]) -> str:
    if any(message.role == "tool" for message in messages):
        return "The step is done."
    asked = [
        m.content for m in messages if m.role == "user" and CALL_MARKER.search(m.content or "")
    ]
    return asked[-1] or "" if asked else "Nothing to do."


async def _chat_stream(
    self: DeterministicStubGateway, request: ModelRequest
) -> AsyncIterator[StreamChunk]:
    if os.getenv("REPLICA_HANGS") and any(m.role == "tool" for m in request.messages):
        Path(os.environ["REPLICA_LOG"]).with_suffix(".hanging").touch()
        await asyncio.sleep(3600)
    async for chunk in _stream(self, request):
        yield chunk


def _note_step() -> None:
    with Path(os.environ["REPLICA_LOG"]).open("a") as log:
        log.write(f"{os.getpid()}\n")


async def _exec_command(self: FakeSandboxDriver, *args: Any, **kwargs: Any) -> Any:
    command = str(kwargs.get("command") or args[1])
    if "majordome-step" in command:
        _note_step()
    return await _exec(self, *args, **kwargs)


DeterministicStubGateway._prompt_text = staticmethod(_prompt_text)  # type: ignore[method-assign]
DeterministicStubGateway.chat_stream = _chat_stream  # type: ignore[method-assign]
FakeSandboxDriver.exec_command = _exec_command  # type: ignore[method-assign]

if __name__ == "__main__":
    uvicorn.run("api.main:app", port=int(sys.argv[1]), log_level="warning")
