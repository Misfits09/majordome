"""Turns that carry on from another: whose they are, and what they may publish."""

from __future__ import annotations

from typing import Any

import pytest
from api.events import AsyncIOEventBus
from api.services.queued_messages import QueuedMessageStore
from api.store import InMemorySessionStore

from specifications.interfaces.events import EventType, SessionEvent
from tests.turn_harness import ScriptedModel, run_turn


async def test_a_failed_turn_is_stored_before_clients_are_told_it_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client reads the session again on the closing status: the failure must be in it."""

    class _Broken(ScriptedModel):
        async def chat_stream(self, request: Any) -> Any:
            raise RuntimeError("provider down")
            yield

    store, seen = InMemorySessionStore(), []
    publish = AsyncIOEventBus.publish

    async def note(bus: AsyncIOEventBus, event: SessionEvent) -> Any:
        if event.event_type is EventType.STATUS_CHANGED and event.payload.get("final"):
            record = await store.get_session(event.session_id)
            assert record is not None
            seen.append(record.conversation_history[-1].content)
        return await publish(bus, event)

    monkeypatch.setattr(AsyncIOEventBus, "publish", note)
    await run_turn("org_failed_last", store=store, model=_Broken())

    assert len(seen) == 1 and "provider down" in seen[0]


async def test_a_message_kept_while_a_colleagues_turn_runs_is_answered_as_its_author() -> None:
    store, org = InMemorySessionStore(), "org_queued_author"

    class _Interrupted(ScriptedModel):
        async def chat_stream(self, request: Any) -> Any:
            if not self.requests:
                await QueuedMessageStore(None).add(
                    org, f"session_{org}", "m2", "And mine?", "queue", "bob"
                )
            async for chunk in super().chat_stream(request):
                yield chunk

    from api.turns.shared import _background_tasks

    model = _Interrupted()
    await run_turn(org, store=store, author="ada", model=model)
    for task in list(_background_tasks):
        await task

    record = await store.get_session(f"session_{org}")
    assert record is not None
    asked = [(m.author_user_id, m.content) for m in record.conversation_history if m.role == "user"]
    assert asked == [("ada", "Please go ahead."), ("bob", "And mine?")]
    assert "bob" in {scope.requester_user_id for scope in model.scopes if scope}
