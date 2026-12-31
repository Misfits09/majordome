"""The durable record of every turn: accepted, started, stopped, or handed to another replica.

A turn is accepted before anything of it runs: its text, its files and its sender's choices are a
row of ``session_queued_messages`` (``accepted``) that names the replica to run it. The row becomes
``started`` once the agent has the message and just before the model is asked anything, so a
server that stops earlier leaves a turn another one starts afresh, and one that stops later leaves
a turn that is resumed: never both, never neither.

A Stop is recorded here before anything is cancelled. It takes back what was accepted and marks
what runs, in the order ``start`` locks them, so that a turn beginning at that very moment is
either refused its start or marked as stopped.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from typing import Any, Literal, cast

from sqlalchemy import CursorResult, and_, case, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from api.db.models import SessionQueuedMessageModel, SessionWaitModel, TurnTraceModel
from api.db.store import (
    TURN_STATUS_CANCELLED,
    TURN_STATUS_INTERRUPTED,
    TURN_STATUS_RUNNING,
    may_be_continued,
)
from api.services.turn_resume import RESUME_WINDOW_SECONDS, resume_id
from api.services.turn_trace import (
    INTERRUPTED_TURN_ERROR,
    LEASE_TTL_SECONDS,
    PROCESS_INSTANCE_ID,
)
from api.services.waits import get_wait_store
from api.turns.context import TurnSelection
from specifications.interfaces.agent import TurnOverlay

PENDING, ACCEPTED, STARTED = "pending", "accepted", "started"
TAKEN, CANCELLED = "taken", "cancelled"
# The ``delivery`` of a prompt the platform wrote (a wake, a resume, a continuation): nobody's
# message, so it is neither listed nor merged with one, and a Stop drops it.
PLATFORM_TURN = "turn"
MAX_ID_CHARS = 64

# What this process accepted and has not begun: its lease loop keeps these its own, and a stopping
# server waits for them. A turn leaves the set as soon as it starts or will not run here.
live_accepted: set[str] = set()

# Without a database (development and tests): by organization, then id.
memory_rows: dict[str, dict[str, SessionQueuedMessageModel]] = {}


def now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class TurnChoices:
    """What a turn is started with besides its text, kept with it until it begins."""

    model: str | None = None
    agent_id: str | None = None
    raw: bool = False
    selected: bool = False
    reasoning_effort: str | None = None
    attachment_ids: tuple[str, ...] = ()
    synthetic: bool = False
    # A mission run's pre-checks come before its first request.
    pre_checks: bool = False
    # The interrupted turn this one carries on, and how many times the work was resumed.
    resumes: str | None = None
    resume_attempt: int = 0
    # What a transport gathered for this request alone (a Slack thread).
    dynamic: str = ""
    others_wrote: str = ""

    @classmethod
    def of(
        cls,
        *,
        model: str | None = None,
        selection: TurnSelection | None = None,
        reasoning_effort: str | None = None,
        attachment_ids: Sequence[str] | None = None,
        overlay: TurnOverlay | None = None,
        synthetic: bool = False,
        pre_checks: bool = False,
        resumes: str | None = None,
        resume_attempt: int = 0,
    ) -> TurnChoices:
        files = [*(attachment_ids or [])]
        if overlay is not None:
            files += [a.attachment_id for a in overlay.attachments if a.attachment_id]
        return cls(
            model=model,
            agent_id=selection.agent_id if selection else None,
            raw=selection.raw if selection else False,
            selected=selection is not None,
            reasoning_effort=reasoning_effort,
            attachment_ids=tuple(files),
            synthetic=synthetic,
            pre_checks=pre_checks,
            resumes=resumes,
            resume_attempt=resume_attempt,
            dynamic=overlay.dynamic if overlay else "",
            others_wrote=overlay.others_wrote if overlay else "",
        )

    @property
    def selection(self) -> TurnSelection | None:
        return TurnSelection(agent_id=self.agent_id, raw=self.raw) if self.selected else None

    def onto(self, overlay: TurnOverlay | None) -> TurnOverlay | None:
        """The stored limits of the sender with the context gathered for this request."""
        if overlay is None or not (self.dynamic or self.others_wrote):
            return overlay
        return replace(overlay, dynamic=self.dynamic, others_wrote=self.others_wrote)

    def stored(self) -> dict[str, Any]:
        kept = {f.name: getattr(self, f.name) for f in fields(self)}
        kept["attachment_ids"] = list(self.attachment_ids)
        return {name: value for name, value in kept.items() if value}

    @classmethod
    def from_stored(cls, stored: dict[str, Any] | None) -> TurnChoices:
        known = {f.name for f in fields(cls)}
        values = {name: value for name, value in (stored or {}).items() if name in known}
        return cls(**{**values, "attachment_ids": tuple(values.get("attachment_ids") or ())})


@dataclass(frozen=True)
class AcceptedTurn:
    """A turn this process is to run, stored until it begins."""

    id: str
    org_id: str
    session_id: str
    resumes: str | None = None


def session_rows(org_id: str, session_id: str) -> list[SessionQueuedMessageModel]:
    """The session's rows of a deployment without a database, oldest first."""
    rows = [r for r in memory_rows.get(org_id, {}).values() if r.session_id == session_id]
    return sorted(rows, key=lambda r: (r.created_at, r.id))


class AcceptedTurnStore:
    def __init__(self, db_mgr: Any) -> None:
        self._db = db_mgr

    async def accept(
        self,
        org_id: str,
        session_id: str,
        content: str,
        *,
        message_id: str | None,
        author_user_id: str | None,
        limits: dict[str, Any] | None,
        choices: TurnChoices,
        ends_waits: Sequence[str] = (),
    ) -> AcceptedTurn | None:
        """Keep a turn this process is about to run.

        ``None`` when there is nothing to run: the same message is known already (a client or a
        chat platform sent it again), or the waits it follows (``ends_waits``, settled together
        with it) are no longer the caller's: a person stopped the session meanwhile.
        """
        values = {
            "id": usable_id(message_id),
            "session_id": session_id,
            "org_id": org_id,
            "content": content,
            "delivery": PLATFORM_TURN if choices.synthetic or ends_waits else "queue",
            "author_user_id": author_user_id,
            "limits": limits,
            "status": ACCEPTED,
            "request": choices.stored(),
            "owner_instance": PROCESS_INSTANCE_ID,
            "owner_seen_at": int(time.time()),
            "created_at": now_ms(),
        }
        if self._db is None:
            held = get_wait_store(None)
            waits = [await held.get_wait(session_id, w, org_id) for w in ends_waits]
            if waits and all(wait is None or wait.status != "claimed" for wait in waits):
                return None
            for wait_id in ends_waits:
                await held.resolve_wait(session_id, wait_id, org_id)
            row_id = await insert_row(None, values)
        else:
            async with self._db.session(tenant_org_id=org_id) as session:
                if ends_waits and not await _complete_waits(session, session_id, ends_waits):
                    return None
                row_id = await insert_row(session, values)
        if row_id is None:
            return None
        live_accepted.add(row_id)
        return AcceptedTurn(row_id, org_id, session_id, choices.resumes)

    async def knows(self, org_id: str, session_id: str, message_id: str) -> bool:
        """Whether the session has this message already: a client whose connection dropped sends
        it again under the same id, not knowing whether it arrived."""
        if self._db is None:
            row = memory_rows.get(org_id, {}).get(message_id)
        else:
            async with self._db.session(tenant_org_id=org_id) as session:
                row = await session.get(SessionQueuedMessageModel, message_id)
        return row is not None and row.session_id == session_id

    async def begins(self, turn: AcceptedTurn, trace_id: str) -> None:
        """Note the trace of the turn that prepares: until it has started, that trace is not work
        to resume but a turn to run afresh."""
        if self._db is None:
            return
        async with self._db.session(tenant_org_id=turn.org_id) as session:
            await session.execute(
                update(SessionQueuedMessageModel)
                .where(
                    SessionQueuedMessageModel.id == turn.id,
                    SessionQueuedMessageModel.status == ACCEPTED,
                )
                .values(turn_id=trace_id)
            )

    async def standing(
        self, turn: AcceptedTurn, trace_id: str | None = None
    ) -> Literal["ours", "stopped", "gone"]:
        """Whether this process is still to run the turn: a person may have stopped it, a peer may
        have it, or the turn it was to carry on ended by itself. ``trace_id``: the trace of the
        turn that asks, which may have been cut off just after its start was recorded."""
        if self._db is None:
            row = memory_rows.get(turn.org_id, {}).get(turn.id)
            if row is not None and (row.status == ACCEPTED or _started_as(row, trace_id)):
                return "ours"
            return "stopped"
        async with self._db.session(tenant_org_id=turn.org_id) as session:
            row = await session.get(SessionQueuedMessageModel, turn.id)
            if row is None:
                return "gone"
            if row.status == CANCELLED:
                return "stopped"
            if _started_as(row, trace_id):
                return "ours"
            if row.status != ACCEPTED or row.owner_instance != PROCESS_INSTANCE_ID:
                return "gone"
            if turn.resumes is None:
                return "ours"
            interrupted = await session.get(TurnTraceModel, turn.resumes)
            continues = interrupted is not None and may_be_continued(interrupted)
            return "ours" if continues else "gone"

    async def start(self, turn: AcceptedTurn, trace_id: str) -> bool:
        """Record that the turn begins; ``False`` when it must not: a person stopped it, a peer
        has it, or the turn it was to carry on turned out to have ended by itself."""
        try:
            return await self._start(turn, trace_id)
        finally:
            live_accepted.discard(turn.id)

    async def _start(self, turn: AcceptedTurn, trace_id: str) -> bool:
        if self._db is None:
            row = memory_rows.get(turn.org_id, {}).get(turn.id)
            if row is None or row.status != ACCEPTED:
                return False
            row.status, row.turn_id = STARTED, trace_id
            return True
        async with self._db.session(tenant_org_id=turn.org_id) as session:
            row = await session.get(SessionQueuedMessageModel, turn.id, with_for_update=True)
            if row is None or row.status != ACCEPTED or row.owner_instance != PROCESS_INSTANCE_ID:
                return False
            if turn.resumes is not None:
                interrupted = await session.get(TurnTraceModel, turn.resumes, with_for_update=True)
                if interrupted is None or not may_be_continued(interrupted):
                    row.status = CANCELLED
                    return False
                interrupted.continued_by = trace_id
            row.status, row.turn_id = STARTED, trace_id
        return True

    async def _settle(self, turn: AcceptedTurn, **values: Any) -> None:
        live_accepted.discard(turn.id)
        if self._db is None:
            row = memory_rows.get(turn.org_id, {}).get(turn.id)
            if row is not None and row.status == ACCEPTED:
                for name, value in values.items():
                    setattr(row, name, value)
            return
        async with self._db.session(tenant_org_id=turn.org_id) as session:
            await session.execute(
                update(SessionQueuedMessageModel)
                .where(
                    SessionQueuedMessageModel.id == turn.id,
                    SessionQueuedMessageModel.status == ACCEPTED,
                    SessionQueuedMessageModel.owner_instance == PROCESS_INSTANCE_ID,
                )
                .values(**values)
            )

    async def withdraw(self, turn: AcceptedTurn) -> None:
        """The turn will not run here: it was stopped, refused, or is no longer needed. One that a
        peer has is left as it is."""
        await self._settle(turn, status=CANCELLED)

    async def release(self, turn: AcceptedTurn) -> None:
        """Leave the turn to another replica, which may start it at once."""
        await self._settle(turn, status=PENDING, owner_instance=None, startable_at=now_ms())

    async def is_expected(self, org_id: str, session_id: str) -> bool:
        """Whether a turn of the session is accepted and has not begun."""
        return ACCEPTED in await self._statuses(org_id, session_id)

    async def has_work(self, org_id: str, session_id: str) -> bool:
        """Whether something kept for the session will start a turn."""
        return bool(await self._statuses(org_id, session_id))

    async def _statuses(self, org_id: str, session_id: str) -> set[str]:
        waiting = (PENDING, ACCEPTED)
        if self._db is None:
            return {r.status for r in session_rows(org_id, session_id) if r.status in waiting}
        async with self._db.session(tenant_org_id=org_id) as session:
            found = await session.execute(
                select(SessionQueuedMessageModel.status)
                .where(
                    SessionQueuedMessageModel.session_id == session_id,
                    SessionQueuedMessageModel.status.in_(waiting),
                )
                .distinct()
            )
            return {str(status) for status in found.scalars()}

    async def stop(self, org_id: str, session_id: str) -> None:
        """Record that a person stopped the session's work: nothing accepted or running for it
        begins, goes on or is taken up again. Messages kept for after the turn stay."""
        accepted_or_platform = or_(
            SessionQueuedMessageModel.status == ACCEPTED,
            and_(
                SessionQueuedMessageModel.status == PENDING,
                SessionQueuedMessageModel.delivery == PLATFORM_TURN,
            ),
        )
        if self._db is None:
            for row in session_rows(org_id, session_id):
                if row.status == ACCEPTED or (
                    row.status == PENDING and row.delivery == PLATFORM_TURN
                ):
                    row.status = CANCELLED
            return
        now = int(time.time())
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(SessionQueuedMessageModel)
                .where(SessionQueuedMessageModel.session_id == session_id, accepted_or_platform)
                .values(status=CANCELLED)
            )
            await session.execute(
                update(TurnTraceModel)
                .where(
                    TurnTraceModel.session_id == session_id,
                    TurnTraceModel.status == TURN_STATUS_RUNNING,
                    TurnTraceModel.stop_requested_at.is_(None),
                )
                .values(stop_requested_at=now, pending_decision=None)
            )
            # Cut off by a restart, and not taken up again yet.
            await session.execute(
                update(TurnTraceModel)
                .where(
                    TurnTraceModel.session_id == session_id,
                    TurnTraceModel.status == TURN_STATUS_INTERRUPTED,
                    TurnTraceModel.continued_by.is_(None),
                    TurnTraceModel.ended_at >= now - RESUME_WINDOW_SECONDS,
                )
                .values(status=TURN_STATUS_CANCELLED, stop_requested_at=now, pending_decision=None)
            )


def _started_as(row: SessionQueuedMessageModel, trace_id: str | None) -> bool:
    return trace_id is not None and row.status == STARTED and row.turn_id == trace_id


def usable_id(message_id: str | None) -> str:
    """The sender's own id for the message, when the column can hold it."""
    if message_id and len(message_id) <= MAX_ID_CHARS:
        return message_id
    return f"msg_{uuid.uuid4().hex[:16]}"


def _id_within(session_id: str, message_id: str) -> str:
    """The id of a message whose own is taken by another session: always the same one, so that
    sending it again is still recognised."""
    return f"msg_{hashlib.sha256(f'{session_id}\n{message_id}'.encode()).hexdigest()[:32]}"


async def insert_row(session: Any, values: dict[str, Any]) -> str | None:
    """Store a message or prompt; the id it has, ``None`` when the session holds one of that id
    already: its client, or a chat platform, sent it twice. An id another session uses is
    replaced. ``session`` is a database session, or ``None`` for the in-memory rows.

    Raises ``LookupError`` when the session does not exist (any more)."""
    if session is None:
        rows = memory_rows.setdefault(values["org_id"], {})
        if (known := rows.get(values["id"])) is not None:
            if known.session_id == values["session_id"]:
                return None
            values = {**values, "id": _id_within(values["session_id"], values["id"])}
            if values["id"] in rows:
                return None
        rows[values["id"]] = SessionQueuedMessageModel(**deepcopy(values))
        return str(values["id"])
    for row in (values, {**values, "id": _id_within(values["session_id"], values["id"])}):
        try:
            stored = await session.execute(
                insert(SessionQueuedMessageModel)
                .values(**row)
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(SessionQueuedMessageModel.id)
            )
        except IntegrityError as err:
            raise LookupError(f"Session {values['session_id']} does not exist") from err
        if stored.scalar_one_or_none() is not None:
            return str(row["id"])
        known = await session.get(SessionQueuedMessageModel, row["id"])
        if known is not None and known.session_id == values["session_id"]:
            return None
    raise RuntimeError("The message could not be stored")


async def _complete_waits(session: Any, session_id: str, wait_ids: Sequence[str]) -> bool:
    ended = await session.execute(
        update(SessionWaitModel)
        .where(
            SessionWaitModel.session_id == session_id,
            SessionWaitModel.id.in_(wait_ids),
            SessionWaitModel.status == "claimed",
        )
        .values(status="completed", completed_at=int(time.time()))
    )
    return _rowcount(ended) > 0


def _rowcount(result: Any) -> int:
    return int(cast(CursorResult[Any], result).rowcount or 0)


async def renew_accepted(admin_db: Any) -> None:
    """This replica is alive and still means to run what it accepted (administrative connection)."""
    if not live_accepted:
        return
    async with admin_db.session() as session:
        await session.execute(
            update(SessionQueuedMessageModel)
            .where(
                SessionQueuedMessageModel.id.in_(list(live_accepted)),
                SessionQueuedMessageModel.status == ACCEPTED,
                SessionQueuedMessageModel.owner_instance == PROCESS_INSTANCE_ID,
            )
            .values(owner_seen_at=int(time.time()))
        )


async def reclaim_orphans(admin_db: Any, silent_since: int | None) -> list[tuple[str, str]]:
    """Give back the turns accepted by a replica that stopped before they began; their
    (organization, session), so that each is started again (administrative connection).

    ``silent_since``: a peer that showed no life since then is gone. ``None``, for a deployment of
    one replica: whatever another process accepted is.
    """
    gone = (
        SessionQueuedMessageModel.owner_instance.is_distinct_from(PROCESS_INSTANCE_ID)
        if silent_since is None
        else or_(
            SessionQueuedMessageModel.owner_seen_at.is_(None),
            SessionQueuedMessageModel.owner_seen_at < silent_since,
        )
    )
    # Or this process itself could neither run it nor give it back (its database was away).
    dropped = and_(
        SessionQueuedMessageModel.owner_instance == PROCESS_INSTANCE_ID,
        SessionQueuedMessageModel.id.not_in(list(live_accepted)),
        SessionQueuedMessageModel.owner_seen_at < int(time.time()) - LEASE_TTL_SECONDS,
    )
    # A resume comes soon after the interruption or not at all: the person has moved on.
    too_old = and_(
        SessionQueuedMessageModel.id.startswith(resume_id("")),
        SessionQueuedMessageModel.created_at < now_ms() - RESUME_WINDOW_SECONDS * 1000,
    )
    async with admin_db.session() as session:
        reclaimed = (
            await session.execute(
                update(SessionQueuedMessageModel)
                .where(SessionQueuedMessageModel.status == ACCEPTED, or_(gone, dropped))
                .values(
                    status=case((too_old, CANCELLED), else_=PENDING),
                    owner_instance=None,
                    startable_at=now_ms(),
                )
                .returning(
                    SessionQueuedMessageModel.org_id,
                    SessionQueuedMessageModel.session_id,
                    SessionQueuedMessageModel.turn_id,
                )
            )
        ).all()
        # The trace such a turn opened while it prepared holds nothing; its next run opens one.
        if prepared := [row.turn_id for row in reclaimed if row.turn_id]:
            await session.execute(
                delete(TurnTraceModel).where(
                    TurnTraceModel.id.in_(prepared),
                    TurnTraceModel.status.in_((TURN_STATUS_RUNNING, TURN_STATUS_INTERRUPTED)),
                    or_(
                        TurnTraceModel.error.is_(None),
                        TurnTraceModel.error == INTERRUPTED_TURN_ERROR,
                    ),
                )
            )
    return sorted({(str(row.org_id), str(row.session_id)) for row in reclaimed})
