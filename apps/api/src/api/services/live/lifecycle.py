"""The life of a live run: opened, started, left, paused, resumed, forgotten.

A run is paused in two steps. ``pausing`` is decided under the record's lock, together with the
run's own status, so a turn that ends at that moment settles nothing; the turn is then stopped, and
only once it is really over does ``paused`` let the caller resume. A replica that dies anywhere in
between leaves a record ``sweep`` finishes.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import replace
from typing import Any

from fastapi import FastAPI

from api.db.session import current_tenant_org_id
from api.services.live.records import LiveCallStore, LiveRun, LiveRunStore
from api.services.live.wake import wake_of
from api.services.mission_delayed import event_from_json, event_json
from api.services.mission_delivery import end_run, mission_store
from api.services.mission_owner import OWNER_BLOCKED, owner_may_run
from api.services.mission_records import START_FAILED, RunStore
from api.services.mission_runs import start_run
from api.services.mission_sessions import stop_session
from api.services.mission_settling import run_turn_ended
from api.services.queued_messages import hold_for_running_turn, turn_running
from api.services.run_credentials import RunCredentialStore, Sealed
from api.turns.tasks import start_turn
from specifications.interfaces.automation import Mission, TriggerEvent
from specifications.interfaces.live import (
    MAX_LIVE_RUNS_PER_MISSION,
    CallerTool,
    LiveOptions,
)

logger = logging.getLogger(__name__)

TICKET_SECONDS = 60
# How long a stopped turn is waited for, and a replica that was pausing a run is trusted to finish.
STOPPING_SECONDS = 20
# Beyond its own allowance, before another replica takes a silent connection for lost.
SWEEP_MARGIN_SECONDS = 10

CONTINUE_PROMPT = (
    "The program that started this run was disconnected, so your work was stopped; it is back. The "
    "conversation and the workspace are as you left them. A tool that was running has no result: "
    "check what it did before repeating it, then continue the original task."
)
ABANDONED = "The caller disconnected and did not come back."

_background: set[asyncio.Task[None]] = set()


class LiveError(Exception):
    """The run cannot be opened, started or resumed; the message is for its caller."""


def _db(app: FastAPI) -> Any:
    return getattr(app.state, "db_manager", None)


# -- tokens ----------------------------------------------------------------------------------


def _new_token(kind: str, run: LiveRun) -> str:
    """A one-time token. It names its run (neither id is a secret), so the record is read under
    its organization's row-level security."""
    return f"{kind}_{secrets.token_urlsafe(32)}.{run.run_id}.{run.org_id}"


def _hash(token: str) -> str:
    # 256 random bits: a fast hash is enough, as for API tokens.
    return hashlib.sha256(token.encode()).hexdigest()


def _matches(token: str, kept: str) -> bool:
    return bool(kept) and hmac.compare_digest(_hash(token), kept)


def read_token(token: str) -> tuple[str, str]:
    """(organization, run) a token names, ``("", "")`` when it is not one."""
    parts = token.split(".", 2)
    return (parts[2], parts[1]) if len(parts) == 3 and parts[1] and parts[2] else ("", "")


# -- opening and starting ----------------------------------------------------------------------


async def open_run(
    app: FastAPI,
    mission: Mission,
    options: LiveOptions,
    event: TriggerEvent,
    tools: tuple[CallerTool, ...],
    sealed: Sealed,
    run_id: str,
) -> str:
    """Keep the call until its caller connects; the ticket that starts it."""
    store = LiveRunStore(_db(app))
    if await store.open_count(mission.org_id, mission.id) >= MAX_LIVE_RUNS_PER_MISSION:
        raise LiveError("This mission has too many live runs already.")
    run = LiveRun(
        run_id=run_id,
        org_id=mission.org_id,
        mission_id=mission.id,
        caller_user_id=event.caller_user_id,
        event=event_json(event),
        tools=tools,
        options=options,
    )
    ticket = _new_token("mlt", run)
    if sealed:
        await RunCredentialStore(_db(app)).put(mission.org_id, mission.id, run_id, sealed)
    await store.create(replace(run, ticket=_hash(ticket)))
    return ticket


async def renew_ticket(app: FastAPI, org_id: str, run_id: str) -> str:
    """A new ticket for a call that was opened and never started (its caller lost the answer); the
    old one is void. ``""`` when the run started, or its time to start is over."""
    ticket = ""

    def renew(run: LiveRun, _status: str) -> tuple[LiveRun, str] | None:
        nonlocal ticket
        if run.state != "opening":
            return None
        ticket = _new_token("mlt", run)
        return replace(run, ticket=_hash(ticket)), ""

    renewed = await LiveRunStore(_db(app)).change(org_id, run_id, renew) if run_id else None
    return ticket if renewed is not None else ""


async def never_started(app: FastAPI, org_id: str, run_id: str) -> bool:
    """Whether the call was given up before its run did anything: it may be opened again."""
    if not run_id or await LiveRunStore(_db(app)).get(org_id, run_id) is not None:
        return False
    found = await RunStore(_db(app)).get(org_id, run_id)
    return found is None or found[0].error_kind == START_FAILED


async def start(app: FastAPI, ticket: str, connection_id: str) -> tuple[LiveRun, str]:
    """Take the ticket and start the run: (the run, its first resume token)."""
    org_id, run_id = read_token(ticket)
    store = LiveRunStore(_db(app))
    token = ""

    def take(run: LiveRun, _status: str) -> tuple[LiveRun, str] | None:
        nonlocal token
        late = time.time() - run.changed_at > TICKET_SECONDS
        if run.state != "opening" or late or not _matches(ticket, run.ticket):
            return None
        token = _new_token("mlr", run)
        connected = replace(run, state="connected", ticket="", connection_id=connection_id)
        return replace(connected, sent_token=_hash(token), seen_at=int(time.time())), ""

    run = await store.change(org_id, run_id, take) if run_id else None
    if run is None:
        raise LiveError("This ticket is not valid (any more): open the run again.")
    try:
        session_id = await _start_run(app, run)
    except BaseException:
        await _discard(app, run)
        raise
    started = await store.change(
        org_id, run_id, lambda held, _: (replace(held, session_id=session_id, event={}), "")
    )
    return started or replace(run, session_id=session_id), token


async def _start_run(app: FastAPI, run: LiveRun) -> str:
    mission = await mission_store(app).get(run.org_id, run.mission_id)
    if mission is None or not mission.enabled:
        raise LiveError("The mission is switched off.")
    outcome = await start_run(app, mission, event_from_json(run.event), run_id=run.run_id)
    if outcome.status not in ("created", "resumed"):
        raise LiveError(outcome.reason or "The run could not start.")
    return outcome.session_id


async def _discard(app: FastAPI, run: LiveRun) -> None:
    """Forget a call whose run never started."""
    await RunCredentialStore(_db(app)).delete(run.org_id, run.run_id)
    await LiveRunStore(_db(app)).delete(run.org_id, run.run_id)


# -- the connection ----------------------------------------------------------------------------


async def acknowledge(app: FastAPI, run: LiveRun, connection_id: str) -> None:
    """The caller holds its newest resume token: the one before it is spent."""

    def spend(held: LiveRun, _status: str) -> tuple[LiveRun, str] | None:
        if not held.sent_token or held.connection_id != connection_id:
            return None
        return replace(held, resume_token=held.sent_token, sent_token=""), ""

    await LiveRunStore(_db(app)).change(run.org_id, run.run_id, spend)


async def resume(app: FastAPI, resume_token: str, connection_id: str) -> tuple[LiveRun, str]:
    """Take the run over on a new connection: (the run, its next resume token). A paused run goes
    on; one that is over is returned as it is, for its result."""
    org_id, run_id = read_token(resume_token)
    store = LiveRunStore(_db(app))
    await _until_paused(store, org_id, run_id)
    await _require_owner(app, store, org_id, run_id)
    token, was_paused = "", False

    def take(run: LiveRun, status: str) -> tuple[LiveRun, str] | None:
        nonlocal token, was_paused
        holds_new = _matches(resume_token, run.sent_token)
        if not holds_new and not _matches(resume_token, run.resume_token):
            return None
        if run.state == "over":
            return run, ""
        if run.state == "paused" and _forgotten(run):
            return None
        token = _new_token("mlr", run)
        was_paused = status == "paused"
        taken = replace(
            run,
            state="connected",
            connection_id=connection_id,
            resume_token=run.sent_token if holds_new else run.resume_token,
            sent_token=_hash(token),
            seen_at=int(time.time()),
        )
        return taken, "running" if was_paused else ""

    run = await store.change(org_id, run_id, take) if run_id else None
    if run is None:
        raise LiveError("This resume token is not valid (any more).")
    await wake_of(app.state.event_bus).changed(run_id)
    if was_paused:
        await _work_on(app, run, CONTINUE_PROMPT, synthetic=True)
    return run, token


async def _require_owner(app: FastAPI, store: LiveRunStore, org_id: str, run_id: str) -> None:
    """A paused run of a personal mission goes on as its owner: only while they still may."""
    run = await store.get(org_id, run_id) if run_id else None
    if run is None or run.state == "over":
        return
    mission = await mission_store(app).get(org_id, run.mission_id)
    if mission is not None and not await owner_may_run(_db(app), mission):
        raise LiveError(OWNER_BLOCKED)


async def _until_paused(store: LiveRunStore, org_id: str, run_id: str) -> None:
    deadline = time.monotonic() + STOPPING_SECONDS
    while time.monotonic() < deadline:
        run = await store.get(org_id, run_id) if run_id else None
        if run is None or run.state != "pausing":
            return
        await asyncio.sleep(0.2)


async def _work_on(app: FastAPI, run: LiveRun, prompt: str, *, synthetic: bool) -> None:
    """A further turn of the run, as the member it runs as; the run ends with it."""
    record = await app.state.session_store.get_session(run.session_id, include_history=False)
    mission = await mission_store(app).get(run.org_id, run.mission_id)
    if record is None or mission is None:
        return
    task = await start_turn(
        app.state,
        run.session_id,
        prompt,
        model=f"tier:{mission.model_tier}" if mission.model_tier else None,
        author_user_id=record.tenant_user_id,
        synthetic_prompt=synthetic,
    )
    if task is not None:
        task.add_done_callback(lambda _done: run_turn_ended(app, run.org_id, run.run_id))


async def tell(app: FastAPI, run: LiveRun, text: str) -> bool:
    """Give the agent a message from the caller, at its next step; ``False`` when the run ended."""
    state = app.state
    found = await RunStore(_db(app)).get(run.org_id, run.run_id)
    if found is None or found[0].status != "running" or found[0].finished_at:
        return False
    record = await state.session_store.get_session(run.session_id, include_history=False)
    if record is None:
        return False
    kept = await hold_for_running_turn(
        session_store=state.session_store,
        orchestrator=state.orchestrator,
        event_bus=state.event_bus,
        db_mgr=_db(app),
        org_id=run.org_id,
        session_id=run.session_id,
        prompt=text,
        delivery="steer",
        message_id=None,
        author_user_id=record.tenant_user_id,
        overlay=None,
    )
    if not kept:
        await _work_on(app, run, text, synthetic=False)
    return True


# -- leaving -----------------------------------------------------------------------------------


async def disconnected(app: FastAPI, run: LiveRun, connection_id: str) -> None:
    """The connection closed: the run goes on for the grace period, then is paused."""

    def leave(held: LiveRun, _status: str) -> tuple[LiveRun, str] | None:
        if held.state != "connected" or held.connection_id != connection_id:
            return None
        return replace(held, state="disconnected"), ""

    if await LiveRunStore(_db(app)).change(run.org_id, run.run_id, leave) is None:
        return
    task = asyncio.create_task(_pause_after_grace(app, run, connection_id))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _pause_after_grace(app: FastAPI, run: LiveRun, connection_id: str) -> None:
    await asyncio.sleep(run.options.grace_seconds)
    try:
        await pause(app, run.org_id, run.run_id, connection_id)
    except Exception:
        logger.exception("Live run %s could not be paused; the sweep will", run.run_id)


async def pause(app: FastAPI, org_id: str, run_id: str, connection_id: str) -> None:
    """Stop the work of a run whose caller (on ``connection_id``) is gone."""

    def leave(held: LiveRun, status: str) -> tuple[LiveRun, str] | None:
        gone = held.state in ("connected", "disconnected") and held.connection_id == connection_id
        # A run that ended, or whose result is being delivered, needs no caller any more.
        return (replace(held, state="pausing"), "paused") if gone and status == "running" else None

    run = await LiveRunStore(_db(app)).change(org_id, run_id, leave)
    if run is not None:
        await _finish_pausing(app, run)


async def _finish_pausing(app: FastAPI, run: LiveRun) -> None:
    token = current_tenant_org_id.set(run.org_id)
    try:
        # Stopped first: a call given up while the Stop is still on its way (to another replica)
        # is an answer to the waiting tool, and the model would be asked to go on from it.
        await _stop_work(app, run)
        await LiveCallStore(_db(app)).cancel_open(run.org_id, run.run_id)
        if run.options.resume_minutes == 0 or not run.resume_token:
            # Nobody can resume it: the caller may not, or was lost before it held a token.
            await _give_up(app, run)
            return

        def rest(held: LiveRun, _status: str) -> tuple[LiveRun, str] | None:
            return (replace(held, state="paused"), "") if held.state == "pausing" else None

        await LiveRunStore(_db(app)).change(run.org_id, run.run_id, rest)
        await mission_store(app).mark_run(run.org_id, run.mission_id, run.session_id, "paused")
        await wake_of(app.state.event_bus).changed(run.run_id)
    finally:
        current_tenant_org_id.reset(token)


async def _stop_work(app: FastAPI, run: LiveRun) -> None:
    """Stop the session and wait for its turn to be over: the next one must not meet it."""
    state = app.state
    await stop_session(app, run.org_id, run.session_id)
    deadline = time.monotonic() + STOPPING_SECONDS
    while time.monotonic() < deadline:
        if not await turn_running(
            state.session_store, state.orchestrator, _db(app), run.org_id, run.session_id
        ):
            return
        await asyncio.sleep(0.1)
    logger.warning("The turn of live run %s did not stop in time", run.run_id)


async def _give_up(app: FastAPI, run: LiveRun) -> None:
    mission = await mission_store(app).get(run.org_id, run.mission_id)
    if mission is not None and await end_run(app, mission, run.run_id, "failed", ABANDONED):
        await mission_store(app).mark_run(run.org_id, mission.id, run.session_id, "failed")


def _forgotten(run: LiveRun) -> bool:
    """Whether the time to come back to a run that is paused, or over, has passed."""
    return time.time() - run.changed_at > run.options.resume_minutes * 60


# -- the sweep ---------------------------------------------------------------------------------


async def sweep(app: FastAPI, admin_db: Any) -> None:
    """Finish what a connection's own replica did not: tickets nobody used, callers whose replica
    died with their connection, paused runs nobody came back to, and old records."""
    for run in await LiveRunStore(_db(app)).everywhere(admin_db):
        token = current_tenant_org_id.set(run.org_id)
        try:
            await _sweep_one(app, run)
        except Exception:
            logger.exception("Live run %s could not be swept", run.run_id)
        finally:
            current_tenant_org_id.reset(token)


async def _sweep_one(app: FastAPI, run: LiveRun) -> None:
    idle = time.time() - run.changed_at
    if run.state == "opening":
        if idle > TICKET_SECONDS + SWEEP_MARGIN_SECONDS:
            await _discard(app, run)
    elif run.state == "over":
        if _forgotten(run):
            await LiveRunStore(_db(app)).delete(run.org_id, run.run_id)
    elif run.state == "paused":
        if _forgotten(run):
            await _give_up(app, run)
    elif run.state == "pausing":
        if idle > 2 * STOPPING_SECONDS:
            await _finish_pausing(app, run)
    elif _lost(run, idle):
        await pause(app, run.org_id, run.run_id, run.connection_id)


def _lost(run: LiveRun, idle: float) -> bool:
    options = run.options
    if run.state == "disconnected":
        return idle > options.grace_seconds + SWEEP_MARGIN_SECONDS
    silent = options.ping_seconds * (options.allowed_misses + 1) + options.grace_seconds
    return time.time() - run.seen_at > silent + SWEEP_MARGIN_SECONDS
