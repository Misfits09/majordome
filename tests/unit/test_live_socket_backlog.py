"""A live run's caller that stops reading is disconnected, never left with holes in the run."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from api.events import AsyncIOEventBus
from api.sockets.live_socket import LiveSocket

from specifications.interfaces.events import (
    SUBSCRIBER_QUEUE_SIZE,
    EventType,
    SessionEvent,
)
from specifications.interfaces.live import CLOSE_FELL_BEHIND


async def test_a_caller_that_falls_behind_is_told_to_resume() -> None:
    bus = AsyncIOEventBus()
    reading = asyncio.Event()

    async def send_json(_message: Any) -> None:
        await reading.wait()

    websocket: Any = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(event_bus=bus)), send_json=send_json
    )
    run: Any = SimpleNamespace(session_id="live", options=SimpleNamespace(events="messages"))
    progress = asyncio.create_task(LiveSocket(websocket)._progress(run))
    await asyncio.sleep(0)
    for _ in range(SUBSCRIBER_QUEUE_SIZE + 10):
        await bus.publish(SessionEvent("live", EventType.TOKEN, {"delta": "a"}))
    reading.set()

    with pytest.raises(Exception) as closed:
        async with asyncio.timeout(5):
            await progress

    assert getattr(closed.value, "code", None) == CLOSE_FELL_BEHIND
