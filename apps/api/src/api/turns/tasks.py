"""Starting, guarding and resuming turns as background tasks."""

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import fields, replace
from typing import Any, cast

from agent_core.turn_stop import TurnStop, TurnStoppedError
from chat_bridges import turn_overlay
from fastapi import (
    FastAPI,
)

from api.db.session import current_tenant_org_id
from api.db.store import ResumableTurn, TurnTraceStore
from api.services.accepted_turns import (
    AcceptedTurn,
    AcceptedTurnStore,
    TurnChoices,
    live_accepted,
)
from api.services.chat_links import links_of_member
from api.services.interrupted_work import build_interrupted_work, resume_notice
from api.services.metrics import session_locks_of
from api.services.mission_records import RUN_ID_KEY, RunStore
from api.services.queued_messages import MergedMessage, QueuedMessage, QueuedMessageStore
from api.services.shutdown import is_draining
from api.services.turn_resume import RESUME_NOTICE, resume_id
from api.turns.context import TurnRequest, WorkspaceStep
from api.turns.limits import (
    is_guest,
    last_guest_limits,
    last_limits,
    limits_of,
    strictest,
)
from api.turns.runner import TurnRunner, run_traced
from api.turns.shared import _background_tasks
from specifications.interfaces.agent import (
    TurnOverlay,
)
from specifications.interfaces.chat import CHAT_PLATFORMS, ChatMember
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)


# What a turn is run with, whoever asks for it; the rest of a ``TurnRequest`` is about the turn.
_SERVICES = (
    "orchestrator",
    "event_bus",
    "driver",
    "registry",
    "store",
    "git_engine",
    "db_mgr",
    "attachment_service",
    "concurrency_gate",
    "session_locks",
)


def _services_of(state: Any) -> dict[str, Any]:
    """The services the application holds (``app.state``): the one place that knows their names,
    so no caller can miss the session's lock or the concurrency gate."""
    return {
        "orchestrator": state.orchestrator,
        "event_bus": state.event_bus,
        "driver": getattr(state, "sandbox_driver", None),
        "registry": getattr(state, "tool_registry", None),
        "store": state.session_store,
        "git_engine": getattr(state, "git_engine", None),
        "db_mgr": getattr(state, "db_manager", None),
        "attachment_service": getattr(state, "attachment_service", None),
        "concurrency_gate": getattr(state, "global_concurrency_gate", None),
        "session_locks": session_locks_of(state),
    }


async def _accept(req: TurnRequest, ends_waits: Sequence[str] = ()) -> TurnRequest | None:
    """``req`` with its stop switch and its durable record; ``None`` when there is nothing to
    run (see ``AcceptedTurnStore.accept``).

    The switch comes first: a Stop pressed while the record is written reaches the turn."""
    if req.stop is None:
        req = replace(req, stop=TurnStop())
        req.orchestrator.stops.register(req.session_id, cast(TurnStop, req.stop))
    if req.accepted is not None:
        return req
    record = await req.store.get_session(req.session_id, include_history=False)
    if record is None:
        return req  # Its first phase says so, or creates it in development.
    accepted = await AcceptedTurnStore(req.db_mgr).accept(
        record.tenant_org_id,
        req.session_id,
        req.prompt,
        message_id=req.message_id,
        author_user_id=req.author_user_id,
        limits={"overlay": None if req.overlay is None else req.overlay.stored()},
        choices=TurnChoices.of(
            model=req.model,
            selection=req.selection,
            reasoning_effort=req.reasoning_effort,
            attachment_ids=req.attachment_ids,
            overlay=req.overlay,
            synthetic=req.synthetic_prompt,
            pre_checks=req.workspace_step is not None,
        ),
        ends_waits=ends_waits,
    )
    return replace(req, accepted=accepted) if accepted is not None else None


async def run_guarded_turn(**request: Any) -> None:
    """Run one turn (the fields of ``TurnRequest``) under process-wide backpressure and a
    per-session single-writer lock, once it is recorded as accepted.

    The shared entry point for every transport (web, Slack, webhooks): the lock makes a
    second message in the same session wait for the first instead of racing it. Without an
    injected gate (unit tests, in-memory store) the turn runs unguarded.
    """
    req = await _accept(TurnRequest(**request))
    if req is None:
        return
    runner = TurnRunner(req)
    if req.concurrency_gate is None or req.session_locks is None:
        await run_traced(req.session_id, runner)
        await runner.aftercare()
        return
    reached = False
    try:
        # The session's lock first: a turn waiting behind another of its session works on
        # nothing, so it must not keep a slot from the other sessions.
        async with req.session_locks.lock(req.session_id):
            if not await runner.may_run():
                if req.accepted is not None and not is_draining():
                    await follow_turn(req, req.accepted.org_id)
                return
            async with AsyncExitStack() as held:
                try:
                    with runner.stop.interrupts():
                        await held.enter_async_context(req.concurrency_gate.slot())
                except TurnStoppedError:
                    pass  # ``run`` records that the turn was stopped.
                reached = True
                await run_traced(req.session_id, runner)
    except BaseException:
        if not reached:
            await runner.give_back()
        raise
    # A suggestion, a title and a summary call a model: the next turn does not wait for them.
    await runner.aftercare()


def _spawn_background_turn(**request: Any) -> asyncio.Task[None]:
    task = asyncio.create_task(run_guarded_turn(**request))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def _start(req: TurnRequest, ends_waits: Sequence[str] = ()) -> asyncio.Task[None] | None:
    accepted = await _accept(req, ends_waits)
    if accepted is None:
        return None
    return _spawn_background_turn(**{f.name: getattr(accepted, f.name) for f in fields(accepted)})


async def start_turn(
    state: Any, session_id: str, prompt: str, *, ends_waits: Sequence[str] = (), **choices: Any
) -> asyncio.Task[None] | None:
    """Accept a turn and start it with the application's services. ``None`` when there is nothing
    to run: its message is known already, or the waits it follows were cancelled."""
    request = TurnRequest(session_id=session_id, prompt=prompt, **_services_of(state), **choices)
    return await _start(request, ends_waits)


async def spawn_follow_up(
    req: TurnRequest, prompt: str, *, ends_waits: Sequence[str] = (), **changes: Any
) -> asyncio.Task[None] | None:
    """Start a turn that carries on from ``req``: same services, same requester, same limits.

    What belonged to that turn alone stays with it: its message, its files, its choices."""
    following = {
        "author_user_id": req.author_user_id,
        "overlay": replace(req.overlay, attachments=(), dynamic="", others_wrote="")
        if req.overlay
        else None,
        "synthetic_prompt": True,
        **changes,
    }
    services = {name: getattr(req, name) for name in _SERVICES}
    request = TurnRequest(session_id=req.session_id, prompt=prompt, **services, **following)
    return await _start(request, ends_waits)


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
            agent = kept.overlay.default_agent_id if kept is not None and kept.overlay else None
            current = turn_overlay(platform, member, record.tenant_user_id)
            return replace(current, default_agent_id=agent)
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
    accepted: AcceptedTurn | None = None,
    ends_waits: Sequence[str] = (),
) -> bool:
    """Start a turn on an existing session that nobody typed into; False when it is gone, or when
    what the turn follows was withdrawn. ``accepted``: its record, when it has one."""
    state = app.state
    token = current_tenant_org_id.set(org_id)
    try:
        record = await state.session_store.get_session(session_id, include_history=False)
        if record is None:
            return False
        started = await start_turn(
            state,
            session_id,
            prompt,
            ends_waits=ends_waits,
            resume_attempt=resume_attempt,
            synthetic_prompt=synthetic_prompt,
            message_id=message_id,
            author_user_id=author_user_id,
            accepted=accepted,
            overlay=await overlay_after_restart(state, record, author_user_id),
        )
    finally:
        current_tenant_org_id.reset(token)
    return started is not None


@asynccontextmanager
async def _or_given_back(db_mgr: Any, accepted: AcceptedTurn) -> AsyncIterator[None]:
    """While the start of a kept turn is prepared: a failure leaves the turn for a later try,
    instead of accepted by a process that will never run it."""
    try:
        yield
    except BaseException:
        await AcceptedTurnStore(db_mgr).release(accepted)
        raise


async def start_next_turn(
    services: Mapping[str, Any], org_id: str, session_id: str, app: FastAPI | None = None
) -> MergedMessage | None:
    """Start the turn of the session's oldest message that no turn took; what it runs. One that
    was to carry on an interrupted turn is returned without being started: ``start_queued_turns``
    knows how. Without the ``app``, a mission run that has pre-checks is left to the sweeper."""
    db_mgr, sessions = services["db_mgr"], services["store"]
    record = await sessions.get_session(session_id, include_history=False)
    if record is None:
        return None
    group = await QueuedMessageStore(db_mgr).claim_next_turn(
        org_id, session_id, services["event_bus"]
    )
    if group is None or group.message.choices.resumes:
        return group
    message, choices = group.message, group.message.choices
    pre_checks: WorkspaceStep | None = None
    if choices.pre_checks and app is None:
        await AcceptedTurnStore(db_mgr).release(group.accepted)
        return group
    async with _or_given_back(db_mgr, group.accepted):
        if choices.pre_checks and app is not None:
            pre_checks = await _pre_checks_of(app, record)
        await _start(
            TurnRequest(
                session_id=session_id,
                prompt=message.content,
                **services,
                message_id=message.id,
                author_user_id=message.author_user_id,
                model=choices.model,
                selection=choices.selection,
                reasoning_effort=choices.reasoning_effort,
                attachment_ids=list(choices.attachment_ids),
                synthetic_prompt=choices.synthetic,
                workspace_step=pre_checks,
                overlay=choices.onto(await queued_overlay(db_mgr, record, message)),
                accepted=group.accepted,
            )
        )
    return group


async def _pre_checks_of(app: FastAPI, record: SessionRecord) -> WorkspaceStep | None:
    """The workspace step of the mission run the session works for, as its start would run it."""
    from api.services.mission_delayed import event_from_json
    from api.services.mission_delivery import mission_store
    from api.services.mission_workspace import run_step

    run_id = str(record.metadata.get(RUN_ID_KEY) or "")
    found = await RunStore(getattr(app.state, "db_manager", None)).get(record.tenant_org_id, run_id)
    event = found[1].get("event") if found is not None else None
    if found is None or not isinstance(event, dict):
        return None
    mission = await mission_store(app).get(record.tenant_org_id, found[0].mission_id)
    if mission is None:
        return None
    return run_step(app, mission, event_from_json(event), run_id, follow_up=True)


async def follow_turn(req: TurnRequest, org_id: str) -> bool:
    """Start, as a turn of ``req``'s session ends, the next of the messages no turn took."""
    services = {name: getattr(req, name) for name in _SERVICES}
    while (group := await start_next_turn(services, org_id, req.session_id)) is not None:
        if not group.message.choices.resumes:
            return True
        # The person's later turn has ended meanwhile: the old work is not taken up behind it.
        await AcceptedTurnStore(req.db_mgr).withdraw(group.accepted)
    return False


async def start_queued_turns(app: FastAPI, org_id: str, session_id: str) -> int:
    """Start the turn of the oldest message of ``session_id`` that no turn took (the sweeper, for
    one whose replica stopped). That turn starts the next as it ends (``follow_turn``). One that
    cannot start is kept for the next pass, and does not keep other sessions from starting theirs.
    """
    token = current_tenant_org_id.set(org_id)
    try:
        group = await start_next_turn(_services_of(app.state), org_id, session_id, app)
        resumes = group.message.choices.resumes if group is not None else None
        if group is not None and resumes is not None:
            turn = ResumableTurn(
                trace_id=resumes,
                session_id=session_id,
                org_id=org_id,
                resume_attempt=group.message.choices.resume_attempt - 1,
            )
            await resume_claimed_turn(app, turn)
    except Exception:
        logger.exception("The kept message of session %s could not start its turn", session_id)
        return 0
    finally:
        current_tenant_org_id.reset(token)
    return 0 if group is None else 1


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


async def _resume_record(state: Any, turn: ResumableTurn) -> AcceptedTurn:
    """The record of the turn that carries ``turn`` on: written with the claim, or now."""
    row_id = resume_id(turn.trace_id)
    written = await AcceptedTurnStore(getattr(state, "db_manager", None)).accept(
        turn.org_id,
        turn.session_id,
        RESUME_NOTICE,
        message_id=row_id,
        author_user_id=None,
        limits=None,
        choices=TurnChoices(
            synthetic=True, resumes=turn.trace_id, resume_attempt=turn.resume_attempt + 1
        ),
    )
    live_accepted.add(row_id)
    return written or AcceptedTurn(row_id, turn.org_id, turn.session_id, turn.trace_id)


async def resume_claimed_turn(app: FastAPI, turn: ResumableTurn) -> None:
    """Start the follow-up turn for an interrupted turn this replica has claimed. What people
    sent meanwhile joins it at its first step (``TurnRunner``), as it would have joined that one."""
    token = current_tenant_org_id.set(turn.org_id)
    try:
        db_mgr = getattr(app.state, "db_manager", None)
        accepted = await _resume_record(app.state, turn)
        async with _or_given_back(db_mgr, accepted):
            record = await app.state.session_store.get_session(turn.session_id)
            if record is None or await _waits_for_its_caller(app, turn):
                await AcceptedTurnStore(db_mgr).withdraw(accepted)
                return
            await start_turn_on_session(
                app,
                turn.org_id,
                turn.session_id,
                await _resume_instruction(app, turn),
                resume_attempt=turn.resume_attempt + 1,
                synthetic_prompt=True,
                author_user_id=_who_asked(record),
                accepted=accepted,
            )
    finally:
        current_tenant_org_id.reset(token)
