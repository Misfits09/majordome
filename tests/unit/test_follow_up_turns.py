"""Turns that carry on from another: whose they are, and what they may publish."""

from __future__ import annotations

from typing import Any

import pytest
from agent_core.permissions import SLACK_READ_TOOLSET
from api.events import AsyncIOEventBus
from api.services.queued_messages import QueuedMessageStore
from api.store import InMemorySessionStore
from api.turns.context import TurnRequest
from api.turns.tasks import overlay_for_author
from chat_bridges.bridge import PUBLISH_TOOLS

from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.events import EventType, SessionEvent
from tests.turn_harness import ScriptedModel, run_turn


def _asked_by_ada(overlay: TurnOverlay | None) -> Any:
    return TurnRequest(
        "s", "p", None, None, None, None, None, author_user_id="ada", overlay=overlay
    )  # type: ignore[arg-type]


def test_a_queued_message_never_publishes_as_the_person_before_it() -> None:
    """In a shared thread, what Bob wrote while Ada's turn ran is run after it: as Bob."""
    ada = TurnOverlay(
        stable_suffix="thread",
        gated_tools=PUBLISH_TOOLS,
        publish_as_user_id="ada",
        enabled_toolsets=frozenset({SLACK_READ_TOOLSET}),
    )

    same = overlay_for_author(_asked_by_ada(ada), "ada")
    other = overlay_for_author(_asked_by_ada(ada), "bob")

    assert same is not None and same.publish_as_user_id == "ada"
    assert other is not None and other.publish_as_user_id is None
    assert PUBLISH_TOOLS <= frozenset(other.denied_tools or ()) and not other.forge_writes
    assert other.enabled_toolsets == ada.enabled_toolsets, "what it may read is the thread's"
    assert overlay_for_author(_asked_by_ada(None), "bob") is None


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
