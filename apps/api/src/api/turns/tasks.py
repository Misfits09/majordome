"""Starting, guarding and resuming turns as background tasks."""

import asyncio
import logging
from dataclasses import fields, replace
from typing import Any

from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from chat_bridges import turn_overlay
from fastapi import (
    FastAPI,
)
from git_engine.engine import GitEngine

from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.db.store import ResumableTurn, TurnTraceStore
from api.services.attachments import AttachmentService
from api.services.chat_links import links_of_member
from api.services.interrupted_work import build_interrupted_work, resume_notice
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.mission_records import RUN_ID_KEY, RunStore
from api.services.queued_messages import MergedMessage, QueuedMessage, QueuedMessageStore
from api.services.turn_resume import RESUME_NOTICE
from api.services.turn_trace import user_turn_index
from api.turns.context import TurnRequest, TurnSelection, WorkspaceStep
from api.turns.limits import (
    is_guest,
    join_refusal,
    last_guest_limits,
    last_limits,
    limits_of,
    strictest,
)
from api.turns.runner import execute_turn_background
from api.turns.shared import _background_tasks
from specifications.interfaces.agent import (
    TurnOverlay,
)
from specifications.interfaces.chat import CHAT_PLATFORMS, ChatMember
from specifications.interfaces.events import EventBusProtocol, EventType, SessionEvent
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import (
    SandboxDriverProtocol,
)
from specifications.interfaces.session import (
    SessionRecord,
    SessionStoreProtocol,
)

logger = logging.getLogger(__name__)


async def run_guarded_turn(
    session_id: str,
    prompt: str,
    orchestrator: AsyncReActOrchestrator,
    event_bus: EventBusProtocol,
    driver: SandboxDriverProtocol | None,
    registry: ToolRegistry | None,
    store: SessionStoreProtocol,
    model: str | None = None,
    git_engine: GitEngine | None = None,
    db_mgr: DatabaseSessionManager | None = None,
    message_id: str | None = None,
    author_user_id: str | None = None,
    attachment_service: AttachmentService | None = None,
    attachment_ids: list[str] | None = None,
    concurrency_gate: GlobalConcurrencyGate | None = None,
    session_locks: SessionWriteLocks | None = None,
    overlay: TurnOverlay | None = None,
    resume_attempt: int = 0,
    selection: TurnSelection | None = None,
    synthetic_prompt: bool = False,
    reasoning_effort: str | None = None,
    workspace_step: WorkspaceStep | None = None,
) -> None:
    """Run one turn under process-wide backpressure and a per-session single-writer lock.

    The shared entry point for every transport (web, Slack, webhooks): the lock makes a
    second message in the same session wait for the first instead of racing it. Without an
    injected gate (unit tests, in-memory store) the turn runs unguarded.
    """

    async def _execute() -> None:
        await execute_turn_background(
            session_id=session_id,
            prompt=prompt,
            orchestrator=orchestrator,
            event_bus=event_bus,
            driver=driver,
            registry=registry,
            store=store,
            model=model,
            git_engine=git_engine,
            db_mgr=db_mgr,
            message_id=message_id,
            author_user_id=author_user_id,
            attachment_service=attachment_service,
            attachment_ids=attachment_ids,
            overlay=overlay,
            resume_attempt=resume_attempt,
            selection=selection,
            synthetic_prompt=synthetic_prompt,
            concurrency_gate=concurrency_gate,
            session_locks=session_locks,
            reasoning_effort=reasoning_effort,
            workspace_step=workspace_step,
        )

    if concurrency_gate is not None and session_locks is not None:
        async with concurrency_gate.slot():
            async with session_locks.lock(session_id):
                await _execute()
        return
    await _execute()


def _spawn_background_turn(
    session_id: str,
    prompt: str,
    orchestrator: AsyncReActOrchestrator,
    event_bus: EventBusProtocol,
    driver: SandboxDriverProtocol | None,
    registry: ToolRegistry | None,
    store: SessionStoreProtocol,
    model: str | None = None,
    git_engine: GitEngine | None = None,
    db_mgr: DatabaseSessionManager | None = None,
    message_id: str | None = None,
    author_user_id: str | None = None,
    attachment_service: AttachmentService | None = None,
    attachment_ids: list[str] | None = None,
    concurrency_gate: GlobalConcurrencyGate | None = None,
    session_locks: SessionWriteLocks | None = None,
    overlay: TurnOverlay | None = None,
    resume_attempt: int = 0,
    selection: TurnSelection | None = None,
    synthetic_prompt: bool = False,
    reasoning_effort: str | None = None,
    workspace_step: WorkspaceStep | None = None,
) -> asyncio.Task[None]:
    task = asyncio.create_task(
        run_guarded_turn(
            session_id=session_id,
            prompt=prompt,
            orchestrator=orchestrator,
            event_bus=event_bus,
            driver=driver,
            registry=registry,
            store=store,
            model=model,
            git_engine=git_engine,
            db_mgr=db_mgr,
            message_id=message_id,
            author_user_id=author_user_id,
            attachment_service=attachment_service,
            attachment_ids=attachment_ids,
            concurrency_gate=concurrency_gate,
            session_locks=session_locks,
            overlay=overlay,
            resume_attempt=resume_attempt,
            selection=selection,
            synthetic_prompt=synthetic_prompt,
            reasoning_effort=reasoning_effort,
            workspace_step=workspace_step,
        )
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def start_turn(state: Any, session_id: str, prompt: str, **choices: Any) -> asyncio.Task[None]:
    """Start a turn with the services the application holds (``app.state``): the one place that
    knows their names, so no caller can miss the session's lock or the concurrency gate."""
    return _spawn_background_turn(
        session_id=session_id,
        prompt=prompt,
        orchestrator=state.orchestrator,
        event_bus=state.event_bus,
        driver=getattr(state, "sandbox_driver", None),
        registry=getattr(state, "tool_registry", None),
        store=state.session_store,
        git_engine=getattr(state, "git_engine", None),
        db_mgr=getattr(state, "db_manager", None),
        attachment_service=getattr(state, "attachment_service", None),
        concurrency_gate=getattr(state, "global_concurrency_gate", None),
        session_locks=getattr(state, "session_write_locks", None),
        **choices,
    )


def spawn_follow_up(req: TurnRequest, prompt: str, **changes: Any) -> asyncio.Task[None]:
    """Start a turn that carries on from ``req``: same services, same requester, same limits.

    What belonged to that turn alone stays with it: its message, its files, its choices."""
    following = replace(
        req,
        **{
            "prompt": prompt,
            "model": None,
            "message_id": None,
            "attachment_ids": None,
            "resume_attempt": 0,
            "selection": None,
            "synthetic_prompt": True,
            "workspace_step": None,
            "overlay": replace(req.overlay, attachments=()) if req.overlay else None,
            **changes,
        },
    )
    return _spawn_background_turn(**{f.name: getattr(following, f.name) for f in fields(following)})


async def owner_overlay(db_mgr: Any, record: SessionRecord) -> TurnOverlay | None:
    """The limits of a turn nobody asked for (a pull request's events).

    A guest may not publish when they ask; an event waking their session must not do it for
    them, nor for whoever last wrote there. A member's own session keeps what they last asked
    it under.
    """
    if is_guest(record.tenant_user_id):
        return last_guest_limits(record) or await strictest(db_mgr, record)
    last = last_limits(record)
    return last.overlay if last is not None else await strictest(db_mgr, record)


async def overlay_after_restart(
    state: Any, record: SessionRecord, author_user_id: str | None
) -> TurnOverlay | None:
    """The limits of a turn rebuilt from what is stored, for the person who asked it.

    A chat member's link is read again, so one undone meanwhile gives nothing.
    """
    db_mgr = getattr(state, "db_manager", None)
    if author_user_id is None:
        return await owner_overlay(db_mgr, record)
    kept = limits_of(record, author_user_id)
    if kept is not None and kept.overlay is None:
        return None
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    platform = str(metadata.get("chat_platform") or "")
    if platform not in CHAT_PLATFORMS:
        return kept.overlay if kept is not None else await strictest(db_mgr, record)
    links = await links_of_member(db_mgr, record.tenant_org_id, author_user_id)
    for link in links:
        if link.platform == platform:
            member = ChatMember(link.member_id, link.may_publish)
            return turn_overlay(platform, member, record.tenant_user_id)
    guest = is_guest(author_user_id) and kept is not None
    return kept.overlay if kept is not None and guest else await strictest(db_mgr, record)


async def queued_overlay(
    db_mgr: Any, record: SessionRecord, message: QueuedMessage
) -> TurnOverlay | None:
    """The limits stored with a held message; an older one, without them, gets the strictest."""
    if message.limits is None:
        return await strictest(db_mgr, record)
    stored = message.limits.get("overlay")
    return None if stored is None else TurnOverlay.from_stored(stored)


def _who_asked(record: SessionRecord) -> str | None:
    """Whose request the session's last turn was (None: the platform's). One from before the
    session kept it is the author's of the message it answered."""
    if (last := last_limits(record)) is not None:
        return last.author
    for message in reversed(record.conversation_history):
        if message.role == "user":
            return message.author_user_id
    return None


async def start_turn_on_session(
    app: FastAPI,
    org_id: str,
    session_id: str,
    prompt: str,
    *,
    resume_attempt: int = 0,
    synthetic_prompt: bool = False,
    message_id: str | None = None,
    author_user_id: str | None = None,
    held: QueuedMessage | None = None,
) -> bool:
    """Start a turn on an existing session that nobody typed into; False when it is gone.

    ``held`` is the stored message the turn runs, whose own limits then apply."""
    state = app.state
    token = current_tenant_org_id.set(org_id)
    try:
        record = await state.session_store.get_session(session_id)
        if record is None:
            return False
        start_turn(
            state,
            session_id,
            prompt,
            resume_attempt=resume_attempt,
            synthetic_prompt=synthetic_prompt,
            message_id=message_id,
            author_user_id=author_user_id,
            overlay=await queued_overlay(getattr(state, "db_manager", None), record, held)
            if held is not None
            else await overlay_after_restart(state, record, author_user_id),
        )
    finally:
        current_tenant_org_id.reset(token)
    return True


async def start_queued_turns(app: FastAPI, org_id: str, session_id: str) -> int:
    """Start, in order, the turns for the messages of ``session_id`` that no turn took.

    For a message whose replica restarted (the sweeper); a turn that ends here starts them
    itself (``TurnRunner._start_queued_turns``).
    """
    store = QueuedMessageStore(getattr(app.state, "db_manager", None))
    token = current_tenant_org_id.set(org_id)
    try:
        claimed = await store.claim_merged_turns(org_id, session_id, app.state.event_bus)
    finally:
        current_tenant_org_id.reset(token)
    for group in claimed:
        message = group.message
        await start_turn_on_session(
            app,
            org_id,
            session_id,
            message.content,
            message_id=message.id,
            author_user_id=message.author_user_id,
            held=message,
        )
    return len(claimed)


async def _resume_instruction(app: FastAPI, turn: ResumableTurn) -> str:
    """The instruction for the follow-up turn: where the interrupted one stopped, when known."""
    try:
        db_manager = getattr(app.state, "db_manager", None)
        transcripts = getattr(app.state, "transcript_store", None)
        if db_manager is None or transcripts is None:
            return RESUME_NOTICE
        trace = await TurnTraceStore(db_manager).get(turn.trace_id, turn.org_id)
        if trace is None:
            return RESUME_NOTICE
        messages = await transcripts.load(turn.session_id, turn.org_id)
        return resume_notice(RESUME_NOTICE, build_interrupted_work(trace, messages))
    except Exception:
        logger.exception("Could not describe where turn %s stopped", turn.trace_id)
        return RESUME_NOTICE


SENT_DURING_INTERRUPTION_NOTICE = (
    "While the work was interrupted the person sent the message(s) that end the conversation. "
    "Take them into account together with the original task."
)


async def _claim_what_may_join(state: Any, turn: ResumableTurn) -> list[MergedMessage]:
    """The held messages the resumed turn may take; the others get a turn of their own."""
    db_mgr = getattr(state, "db_manager", None)
    store = QueuedMessageStore(db_mgr)
    record = await state.session_store.get_session(turn.session_id, include_history=False)
    if record is None:
        return []
    running = last_limits(record)
    joining = []
    for message in await store.pending(turn.org_id, turn.session_id):
        overlay = await queued_overlay(db_mgr, record, message)
        if join_refusal(running, message.author_user_id, overlay) is None:
            joining.append(message.id)
    return await store.claim_merged_turns(turn.org_id, turn.session_id, state.event_bus, joining)


async def _take_messages_sent_during_interruption(app: FastAPI, turn: ResumableTurn) -> bool:
    """Put what the person sent while the turn waited to be resumed into the conversation.

    They follow the interrupted work in the history, in the order the model will read them, and
    cockpits show them as sent; the resumed turn then answers them with the task.
    """
    state = app.state
    token = current_tenant_org_id.set(turn.org_id)
    try:
        claimed = await _claim_what_may_join(state, turn)
        for group in claimed:
            message = ChatMessage(
                role="user",
                content=group.message.content,
                author_user_id=group.message.author_user_id,
            )
            saved = await state.session_store.mutate_session(
                turn.session_id,
                turn.org_id,
                lambda record, message=message: record.conversation_history.append(message),
            )
            await state.event_bus.publish(
                SessionEvent(
                    session_id=turn.session_id,
                    event_type=EventType.USER_MESSAGE,
                    payload={
                        "message_id": group.message.id,
                        "role": "user",
                        "content": group.message.content,
                        "author_user_id": group.message.author_user_id,
                        "turn_index": user_turn_index(saved.conversation_history if saved else []),
                    },
                )
            )
    finally:
        current_tenant_org_id.reset(token)
    return bool(claimed)


async def _waits_for_its_caller(app: FastAPI, turn: ResumableTurn) -> bool:
    """Whether the turn's session works for a live mission run that was paused: its caller
    resumes it, or nobody does."""
    token = current_tenant_org_id.set(turn.org_id)
    try:
        record = await app.state.session_store.get_session(turn.session_id, include_history=False)
        run_id = str(record.metadata.get(RUN_ID_KEY) or "") if record is not None else ""
        found = (
            await RunStore(getattr(app.state, "db_manager", None)).get(turn.org_id, run_id)
            if run_id
            else None
        )
    finally:
        current_tenant_org_id.reset(token)
    return found is not None and found[0].status == "paused"


async def resume_claimed_turn(app: FastAPI, turn: ResumableTurn) -> None:
    """Start the follow-up turn for an interrupted turn this replica has claimed."""
    if await _waits_for_its_caller(app, turn):
        return
    instruction = await _resume_instruction(app, turn)
    # Before what others sent meanwhile joins the conversation.
    token = current_tenant_org_id.set(turn.org_id)
    try:
        record = await app.state.session_store.get_session(turn.session_id)
        author = _who_asked(record) if record is not None else None
    finally:
        current_tenant_org_id.reset(token)
    if await _take_messages_sent_during_interruption(app, turn):
        instruction = f"{instruction}\n\n{SENT_DURING_INTERRUPTION_NOTICE}"
    await start_turn_on_session(
        app,
        turn.org_id,
        turn.session_id,
        instruction,
        resume_attempt=turn.resume_attempt + 1,
        synthetic_prompt=True,
        author_user_id=author,
    )
