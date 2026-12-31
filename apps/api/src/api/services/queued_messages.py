"""Messages a person sends while a turn runs: steering it, or queued for after it.

Kept in ``session_queued_messages`` rather than the process's memory, so a restart or another
replica loses none of them. A steering message is also handed to the running turn directly (the
fast path); the turn marks it ``taken`` when the model gets it. When a turn ends, every message
it did not take, and every queued one, runs next, in order: consecutive messages of one person
become a single message (``merge_by_author``), so three nudges sent while the agent worked get
one answer, not three, and what must wait for that turn stays pending until it has ended. A
message left pending (its replica restarted) is picked up by the sweeper.
"""

from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from sqlalchemy import func, or_, select, update

from api.db.models import SessionQueuedMessageModel
from api.services.accepted_turns import (
    ACCEPTED,
    CANCELLED,
    PENDING,
    PLATFORM_TURN,
    TAKEN,
    AcceptedTurn,
    AcceptedTurnStore,
    TurnChoices,
    insert_row,
    live_accepted,
    memory_rows,
    now_ms,
    session_rows,
    usable_id,
)
from api.services.turn_resume import awaiting_resume
from api.services.turn_trace import PROCESS_INSTANCE_ID, session_running_turn
from api.turns.limits import join_refusal, last_limits
from specifications.interfaces.agent import SteeringMessage, TurnOverlay
from specifications.interfaces.event_payloads import MessagePendingPayload
from specifications.interfaces.events import EventType, SessionEvent

Delivery = Literal["steer", "queue"]
# A pending message older than this, on a session with no running turn, is started by the sweeper.
STRANDED_AFTER_SECONDS = 60


@dataclass(frozen=True)
class QueuedMessage:
    id: str
    session_id: str
    org_id: str
    content: str
    delivery: str
    author_user_id: str | None
    created_at: int  # epoch milliseconds: messages sent in one second keep their order
    # What its sender may do (``{"overlay": ..., "reason": ...}``, see ``api.turns.limits``), and
    # why it did not join the running turn; None: unknown.
    limits: dict[str, Any] | None = None
    # What its sender chose for it: the model, the agent, the files.
    choices: TurnChoices = field(default_factory=TurnChoices)

    @property
    def reason(self) -> str | None:
        return (self.limits or {}).get("reason")

    def runs_like(self, other: QueuedMessage) -> bool:
        """Whether one turn may run both: the same person, the same choices, the same limits.
        Files stay with the message they were sent with, and a platform's prompt is nobody's."""
        if self.author_user_id != other.author_user_id or self.choices != other.choices:
            return False
        if self.choices.attachment_ids or PLATFORM_TURN in (self.delivery, other.delivery):
            return False
        if self.limits is None or other.limits is None:
            return self.limits is other.limits
        return bool(self.limits.get("overlay") == other.limits.get("overlay"))


@dataclass(frozen=True)
class MergedMessage:
    """What one next turn runs: the first message's id and author, every text in order.

    ``absorbed`` are the ids of the later messages it replaced; their pending entries in the
    cockpits are withdrawn, since the one message shown now carries them.
    """

    message: QueuedMessage
    absorbed: tuple[str, ...] = ()

    @property
    def accepted(self) -> AcceptedTurn:
        """The turn this process is to run for it, once claimed."""
        message = self.message
        return AcceptedTurn(message.id, message.org_id, message.session_id, message.choices.resumes)


def merge_by_author(messages: list[QueuedMessage]) -> list[MergedMessage]:
    """Fold consecutive messages of the same author, under the same limits, into one, keeping
    the order sent.

    A different author starts a new message: a shared conversation must keep who said what.
    """
    merged: list[MergedMessage] = []
    for message in messages:
        if merged and merged[-1].message.runs_like(message):
            previous = merged[-1]
            merged[-1] = MergedMessage(
                replace(
                    previous.message, content=f"{previous.message.content}\n\n{message.content}"
                ),
                (*previous.absorbed, message.id),
            )
        else:
            merged.append(MergedMessage(message))
    return merged


def _plain(row: SessionQueuedMessageModel) -> QueuedMessage:
    return QueuedMessage(
        id=row.id,
        session_id=row.session_id,
        org_id=row.org_id,
        content=row.content,
        delivery=row.delivery,
        author_user_id=row.author_user_id,
        created_at=row.created_at,
        limits=deepcopy(row.limits),
        choices=TurnChoices.from_stored(row.request),
    )


class QueuedMessageStore:
    def __init__(self, db_mgr: Any) -> None:
        self._db = db_mgr

    async def add(
        self,
        org_id: str,
        session_id: str,
        message_id: str,
        content: str,
        delivery: Delivery,
        author_user_id: str | None,
        limits: dict[str, Any] | None = None,
        choices: TurnChoices | None = None,
    ) -> str | None:
        """Keep a message; its id, or ``None`` when the session holds it already."""
        values = {
            "id": usable_id(message_id),
            "session_id": session_id,
            "org_id": org_id,
            "content": content,
            "delivery": delivery,
            "author_user_id": author_user_id,
            "limits": limits,
            "status": PENDING,
            "request": choices.stored() if choices else None,
            "created_at": now_ms(),
        }
        if self._db is None:
            return await insert_row(None, values)
        async with self._db.session(tenant_org_id=org_id) as session:
            return await insert_row(session, values)

    async def _move(
        self, org_id: str, session_id: str, status: str, ids: list[str] | None
    ) -> list[QueuedMessage]:
        """Atomically move the session's pending messages (or those of ``ids``) to ``status``.

        One UPDATE ... RETURNING under the row lock, so a turn ending here and the sweeper on
        another replica can never both start the same message.
        """
        if self._db is None:
            rows = [
                r
                for r in session_rows(org_id, session_id)
                if r.status == PENDING and (ids is None or r.id in ids)
            ]
            for row in rows:
                row.status = status
            return sorted((_plain(r) for r in rows), key=lambda m: (m.created_at, m.id))
        condition = [
            SessionQueuedMessageModel.session_id == session_id,
            SessionQueuedMessageModel.status == PENDING,
        ]
        if ids is not None:
            condition.append(SessionQueuedMessageModel.id.in_(ids))
        async with self._db.session(tenant_org_id=org_id) as session:
            result = await session.execute(
                update(SessionQueuedMessageModel)
                .where(*condition)
                .values(status=status)
                .returning(SessionQueuedMessageModel)
            )
            moved = [_plain(r) for r in result.scalars().all()]
        return sorted(moved, key=lambda m: (m.created_at, m.id))

    async def mark_taken(self, org_id: str, session_id: str, message_id: str) -> None:
        await self._move(org_id, session_id, TAKEN, [message_id])

    async def offer(self, org_id: str, session_id: str) -> None:
        """Let another replica start the session's kept messages at once: this one stops."""
        if self._db is None:
            for row in session_rows(org_id, session_id):
                if row.status == PENDING:
                    row.startable_at = now_ms()
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(SessionQueuedMessageModel)
                .where(
                    SessionQueuedMessageModel.session_id == session_id,
                    SessionQueuedMessageModel.status == PENDING,
                )
                .values(startable_at=now_ms())
            )

    async def cancel(self, org_id: str, session_id: str, message_id: str) -> bool:
        return bool(await self._move(org_id, session_id, CANCELLED, [message_id]))

    async def claim_next_turn(
        self, org_id: str, session_id: str, event_bus: Any
    ) -> MergedMessage | None:
        """Take what the session's next turn runs: its oldest pending message, with those that
        follow it and may be answered together. The others stay pending, and listed, until that
        turn has ended.

        One transaction under the rows' locks: a turn ending here and the sweeper of another
        replica never both start a message, and a crash leaves it accepted by this replica, from
        which it is reclaimed.
        """
        if self._db is None:
            rows = [r for r in session_rows(org_id, session_id) if r.status == PENDING]
            group = _accept_first(rows)
        else:
            async with self._db.session(tenant_org_id=org_id) as session:
                found = await session.execute(
                    select(SessionQueuedMessageModel)
                    .where(
                        SessionQueuedMessageModel.session_id == session_id,
                        SessionQueuedMessageModel.status == PENDING,
                    )
                    .order_by(SessionQueuedMessageModel.created_at, SessionQueuedMessageModel.id)
                    .with_for_update()
                )
                group = _accept_first(list(found.scalars()))
        if group is None:
            return None
        live_accepted.add(group.message.id)
        for message_id in group.absorbed:
            # The client only removes the pending entry; the text now lives in the merged one.
            await event_bus.publish(
                SessionEvent(
                    session_id=session_id,
                    event_type=EventType.MESSAGE_CANCELLED,
                    payload={"message_id": message_id},
                )
            )
        return group

    async def pending(self, org_id: str, session_id: str) -> list[QueuedMessage]:
        """The messages people sent that no turn has taken, oldest first."""
        if self._db is None:
            rows = [r for r in session_rows(org_id, session_id) if r.status == PENDING]
        else:
            async with self._db.session(tenant_org_id=org_id) as session:
                result = await session.execute(
                    select(SessionQueuedMessageModel).where(
                        SessionQueuedMessageModel.session_id == session_id,
                        SessionQueuedMessageModel.status == PENDING,
                    )
                )
                rows = list(result.scalars().all())
        messages = [_plain(r) for r in rows if r.delivery != PLATFORM_TURN]
        return sorted(messages, key=lambda m: (m.created_at, m.id))


def _accept_first(rows: list[SessionQueuedMessageModel]) -> MergedMessage | None:
    """Fold what the next turn runs into the first row, which this process accepts."""
    groups = merge_by_author([_plain(row) for row in rows])
    if not groups:
        return None
    group = groups[0]
    for row in rows:
        if row.id == group.message.id:
            row.status, row.content = ACCEPTED, group.message.content
            row.owner_instance, row.owner_seen_at = PROCESS_INSTANCE_ID, int(time.time())
        elif row.id in group.absorbed:
            row.status = TAKEN
    return group


async def stranded_sessions(admin_db: Any, now: int | None = None) -> list[tuple[str, str]]:
    """(org, session) with a message pending for longer than ``STRANDED_AFTER_SECONDS``, or that
    its replica gave back.

    Read on the schema-owner connection: the sweeper serves every organization.
    """
    moment = now_ms() if now is None else now * 1000
    cutoff = moment - STRANDED_AFTER_SECONDS * 1000
    if admin_db is None:
        return sorted(
            {
                (r.org_id, r.session_id)
                for rows in memory_rows.values()
                for r in rows.values()
                if r.status == PENDING
                and (r.created_at <= cutoff or (r.startable_at or moment + 1) <= moment)
            }
        )
    async with admin_db.session() as session:
        result = await session.execute(
            select(SessionQueuedMessageModel.org_id, SessionQueuedMessageModel.session_id)
            .where(
                SessionQueuedMessageModel.status == PENDING,
                or_(
                    SessionQueuedMessageModel.created_at <= cutoff,
                    func.coalesce(SessionQueuedMessageModel.startable_at, moment + 1) <= moment,
                ),
            )
            .distinct()
        )
        return [(str(org), str(session_id)) for org, session_id in result.all()]


async def turn_running(
    session_store: Any, orchestrator: Any, db_manager: Any, org_id: str, session_id: str
) -> bool:
    """Whether a turn of the session runs, here or on another replica, or is about to: one a
    restart cut off and that the resume pass will continue takes the message like a running one.

    With a database, the turn's own trace says so: the session's busy flag is cleared only when
    a turn ends, so one whose process died would hold every later message for a turn that does
    not exist. Without one (an in-memory deployment) the flag is all there is.
    """
    if orchestrator is not None and orchestrator.is_running(session_id):
        return True
    if await AcceptedTurnStore(db_manager).is_expected(org_id, session_id):
        return True
    if db_manager is not None:
        return await session_running_turn(
            db_manager, session_id, org_id
        ) is not None or await awaiting_resume(db_manager, org_id, session_id)
    record = await session_store.get_session(session_id, include_history=False)
    return record is not None and record.is_processing


@dataclass(frozen=True)
class Held:
    """What became of a message kept while a turn ran."""

    delivery: Delivery
    # Why it does not join the running turn, to tell the person who sent it.
    reason: str | None = None


async def hold_for_running_turn(
    *,
    session_store: Any,
    orchestrator: Any,
    event_bus: Any,
    db_mgr: Any,
    org_id: str,
    session_id: str,
    prompt: str,
    delivery: Delivery,
    message_id: str | None,
    author_user_id: str | None,
    overlay: TurnOverlay | None,
    choices: TurnChoices | None = None,
) -> Held | None:
    """Keep a message sent while a turn of the session runs (here or on another replica).

    ``None`` means no turn runs and the caller starts one now. ``overlay`` is what the sender
    may do (None: as in the web app); it is stored with the message. A steering message is also
    handed to a turn running in this process, which takes it at its next step, unless the turn
    may do more than the sender: it then waits for a turn of its own, as does one with files,
    which a running turn cannot take (``choices``: what the sender chose, for that turn).
    """
    if not await turn_running(session_store, orchestrator, db_mgr, org_id, session_id):
        return None
    record = await session_store.get_session(session_id, include_history=False)
    reason = None
    if record is not None and delivery == "steer":
        running = last_limits(record) if record.is_processing else None
        reason = join_refusal(running, author_user_id, overlay)
    choices = choices or TurnChoices.of(overlay=overlay)
    if reason is not None or choices.attachment_ids:
        delivery = "queue"
    stored = {"overlay": None if overlay is None else overlay.stored(), "reason": reason}
    kept_id = await QueuedMessageStore(db_mgr).add(
        org_id, session_id, message_id or "", prompt, delivery, author_user_id, stored, choices
    )
    if kept_id is None:
        return Held(delivery, reason)
    payload: MessagePendingPayload = {
        "message_id": kept_id,
        "delivery": delivery,
        "content": prompt,
        "author_user_id": author_user_id,
    }
    if reason is not None:
        payload["reason"] = reason
    await event_bus.publish(
        SessionEvent(
            session_id=session_id, event_type=EventType.MESSAGE_PENDING, payload=dict(payload)
        )
    )
    if delivery == "steer":
        orchestrator.steer(
            session_id,
            SteeringMessage(content=prompt, message_id=kept_id, author_user_id=author_user_id),
        )
    return Held(delivery, reason)
