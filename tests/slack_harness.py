"""Test harness: a SlackAssistant wired to a scripted orchestrator through the real event bus.

In production the Slack assistant starts a turn through the shared turn pipeline and renders
the events that pipeline publishes on the session bus. These tests exercise Slack's own
concerns (admission, rendering, gates) with a scripted orchestrator standing in for the
model: ``OrchestratorPipeline`` plays the role of ``run_guarded_turn``, translating the
orchestrator's events onto a real ``AsyncIOEventBus`` exactly as the turn handler does.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any

from api.events import AsyncIOEventBus
from api.turns.limits import TurnLimits, remember
from slack_assistant.assistant import SlackAssistant

from specifications.interfaces.agent import (
    AgentBinding,
    AgentEvent,
    AgentOrchestratorProtocol,
    SystemPrompt,
    TurnOverlay,
)
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol

_DIRECT = {
    "tool_call": EventType.TOOL_STARTED,
    "file_diff": EventType.FILE_DIFF,
    "interactive_question": EventType.DECISION_REQUIRED,
    "status": EventType.STATUS_CHANGED,
}


def to_bus_event(session_id: str, event: AgentEvent) -> SessionEvent | None:
    """Mirror of the translation ``execute_turn_background`` applies to orchestrator events."""
    if event.event_type == "thought":
        if event.payload.get("is_reasoning"):
            return None
        return SessionEvent(session_id, EventType.TOKEN, {"delta": event.payload.get("delta", "")})
    if event.event_type == "approval_required":
        return SessionEvent(
            session_id,
            EventType.APPROVAL_REQUIRED,
            {"policy_decision": "require_human", **event.payload},
        )
    if event.event_type == "tool_call":
        raw = event.payload.get("arguments", "{}")
        arguments = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        return SessionEvent(
            session_id, EventType.TOOL_STARTED, {**event.payload, "arguments": arguments}
        )
    mapped = _DIRECT.get(event.event_type)
    return SessionEvent(session_id, mapped, dict(event.payload)) if mapped else None


class OrchestratorPipeline:
    """Runs a turn on ``orchestrator`` and publishes it on the bus like the real handler."""

    def __init__(
        self,
        orchestrator: AgentOrchestratorProtocol,
        bus: AsyncIOEventBus,
        binding: AgentBinding | None = None,
        store: SessionStoreProtocol | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.bus = bus
        self.binding = binding
        self.store = store
        self.calls: list[dict[str, Any]] = []
        # One writer per session, as ``run_guarded_turn``'s session lock: a second message
        # waits for the turn before it.
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def __call__(
        self,
        *,
        session_id: str,
        prompt: str,
        overlay: TurnOverlay,
        author_user_id: str,
        message_id: str | None = None,
    ) -> None:
        self.calls.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "overlay": overlay,
                "author": author_user_id,
            }
        )
        async with self._locks[session_id]:
            await self._run(session_id, prompt, overlay, author_user_id, message_id)

    async def _store(
        self, session_id: str, message: ChatMessage, limits: TurnLimits | None = None
    ) -> None:
        if self.store is None:
            return
        record = await self.store.get_session(session_id)

        def keep(stored: SessionRecord) -> None:
            stored.conversation_history.append(message)
            if limits is not None:
                remember(stored, limits)

        if record is not None:
            await self.store.mutate_session(session_id, record.tenant_org_id, keep)

    async def _run(
        self,
        session_id: str,
        prompt: str,
        overlay: TurnOverlay,
        author_user_id: str,
        message_id: str | None,
    ) -> None:
        limits = TurnLimits(author_user_id, overlay)
        await self._store(session_id, ChatMessage(role="user", content=prompt), limits)
        await self.bus.publish(
            SessionEvent(
                session_id,
                EventType.USER_MESSAGE,
                {
                    "message_id": message_id or "m",
                    "role": "user",
                    "content": prompt,
                    "author_user_id": author_user_id,
                    "turn_index": 1,
                },
            )
        )
        await self.bus.publish(
            SessionEvent(
                session_id,
                EventType.STATUS_CHANGED,
                {
                    "status": "running",
                    "message": "Analyzing instruction...",
                    "turn_start": True,
                    **({"message_id": message_id} if message_id else {}),
                },
            )
        )
        answer: list[str] = []
        binding = self.binding
        persona = binding.system_prompt if binding and binding.system_prompt else ""
        tools = binding.whitelisted_tools if binding else None
        tools = overlay.tool_scope(tools)
        try:
            async for event in self.orchestrator.process_user_turn(
                session_id,
                prompt,
                model=binding.model if binding else None,
                system_prompt_parts=SystemPrompt(
                    stable=f"{persona}\n{overlay.stable_suffix}".strip(),
                    dynamic=f"{overlay.others_wrote}\n{overlay.dynamic}".strip(),
                ),
                whitelisted_tools=tools,
                denied_tools=overlay.denied_tools,
                max_turns=binding.max_turns if binding else None,
                enabled_toolsets=overlay.enabled_toolsets,
            ):
                translated = to_bus_event(session_id, event)
                if translated is None:
                    continue
                if translated.event_type is EventType.TOOL_STARTED:
                    answer.clear()
                elif translated.event_type is EventType.TOKEN:
                    answer.append(str(translated.payload.get("delta", "")))
                await self.bus.publish(translated)
        except Exception as err:
            await self.bus.publish(SessionEvent(session_id, EventType.ERROR, {"error": str(err)}))
            await self.bus.publish(
                SessionEvent(
                    session_id,
                    EventType.STATUS_CHANGED,
                    {"status": "error", "message": f"The turn failed: {err}", "final": True},
                )
            )
            return
        # As the runner: the answer is stored, then the closing event says so.
        await self._store(session_id, ChatMessage(role="assistant", content="".join(answer)))
        await self.bus.publish(
            SessionEvent(
                session_id,
                EventType.STATUS_CHANGED,
                {"status": "completed", "message": "Agent turn complete.", "final": True},
            )
        )


def make_slack(
    orchestrator: AgentOrchestratorProtocol,
    *,
    binding: AgentBinding | None = None,
    **kwargs: Any,
) -> SlackAssistant:
    """A SlackAssistant whose turns run ``orchestrator`` through the shared-pipeline contract."""
    bus = AsyncIOEventBus()
    pipeline = OrchestratorPipeline(orchestrator, bus, binding, kwargs.get("session_store"))
    assistant = SlackAssistant(
        orchestrator=orchestrator, event_bus=bus, run_turn_fn=pipeline, **kwargs
    )
    assistant.pipeline = pipeline  # type: ignore[attr-defined]
    return assistant


def refused_by_slack(sent: dict[str, Any]) -> str:
    """Why Slack would refuse what was sent (a message or a view, with its Block Kit limits),
    or ""."""
    view = sent.get("view")
    if view is not None:
        return _view_refusal(json.loads(view) if isinstance(view, str) else view)
    if len(sent.get("text") or "") > 40_000:
        return "msg_too_long"
    blocks = sent.get("blocks") or []
    return _blocks_refusal(json.loads(blocks) if isinstance(blocks, str) else blocks, 50)


def _view_refusal(view: dict[str, Any]) -> str:
    if len(view.get("private_metadata") or "") > 3000:
        return "invalid_arguments: private_metadata over 3000 characters"
    if any(_text_length(view.get(part)) > 24 for part in ("title", "submit", "close")):
        return "invalid_arguments: view title or button over 24 characters"
    return _blocks_refusal(view.get("blocks") or [], 100)


def _text_length(text: dict[str, Any] | None) -> int:
    return len((text or {}).get("text", ""))


def _blocks_refusal(blocks: list[dict[str, Any]], limit: int) -> str:
    if len(blocks) > limit:
        return f"invalid_blocks: more than {limit} blocks"
    return next(filter(None, map(_block_refusal, blocks)), "")


def _block_refusal(block: dict[str, Any]) -> str:
    kind, elements = block.get("type"), block.get("elements") or []
    fields = block.get("fields") or []
    if kind == "section" and _text_length(block.get("text")) > 3000:
        return "invalid_blocks: section text over 3000 characters"
    if len(fields) > 10 or any(_text_length(field) > 2000 for field in fields):
        return "invalid_blocks: too many fields, or a field over 2000 characters"
    if kind == "header" and _text_length(block.get("text")) > 150:
        return "invalid_blocks: header over 150 characters"
    if (kind == "actions" and len(elements) > 25) or (kind == "context" and len(elements) > 10):
        return f"invalid_blocks: too many elements in a {kind} block"
    accessories = [block[key] for key in ("accessory", "element") if key in block]
    return next(filter(None, map(_element_refusal, [*elements, *accessories])), "")


def _element_refusal(element: dict[str, Any]) -> str:
    kind, options = element.get("type"), element.get("options") or []
    if len(options) > (10 if kind in ("checkboxes", "radio_buttons") else 100):
        return f"invalid_blocks: too many options for {kind}"
    if any(
        len(option.get("value", "")) > 150 or _text_length(option.get("text")) > 75
        for option in options
    ):
        return "invalid_blocks: option label over 75 or value over 150 characters"
    if kind == "button" and (
        _text_length(element.get("text")) > 75 or len(element.get("value", "")) > 2000
    ):
        return "invalid_blocks: button label or value too long"
    return ""
