"""PostgreSQL-backed SessionStore implementation conforming to SessionStoreProtocol."""

import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from sqlalchemy import (
    CursorResult,
    and_,
    case,
    delete,
    false,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import array as sql_array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.elements import ColumnElement

from api.services.guest_ids import is_guest_id
from specifications.interfaces.agent import AnswerNotTakenError
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import (
    MISSION_RUN_KEY,
    OWNING_TEAM_KEY,
    RESTRICTED_KEY,
    SHARED_TEAMS_KEY,
    SessionCursor,
    SessionListView,
    SessionPage,
    SessionRecord,
    SessionSource,
    SessionStoreProtocol,
    encode_session_cursor,
)

from .history_on_use import reading_on_use
from .models import (
    OrganizationModel,
    SessionModel,
    SessionQueuedMessageModel,
    TurnTraceModel,
    UserModel,
)
from .session import DatabaseSessionManager
from .turn_calls import (
    forget_recorded_calls,
    merge_calls,
    record_call,
    select_traces_with_calls,
)

AUTO_PROVISION_ENV_FLAG = "MAJORDOME_AUTO_PROVISION_TENANTS"

# Canonical terminal/intermediate states of a turn trace row. A turn is inserted as
# `running` and updated in place to one of the terminal states, so the row's lifecycle is
# exactly: running -> completed | cancelled | error | interrupted. ``cancelled``: a person stopped
# it. How it ended in more detail is in its ``tokens["outcome"]`` (``turns/outcome.py``).
TURN_STATUS_RUNNING = "running"
TURN_STATUS_COMPLETED = "completed"
TURN_STATUS_CANCELLED = "cancelled"
TURN_STATUS_ERROR = "error"
TURN_STATUS_INTERRUPTED = "interrupted"
TurnStanding = Literal["ours", "stopped", "gone"]


def auto_provision_tenants_enabled() -> bool:
    """Whether unknown tenant identities may be created on demand.

    Off by default: in production a tenant identity comes from the identity provider,
    and a session referencing an unknown user must fail loudly (the database enforces
    this with a foreign key). Development, E2E and CI enable it so a developer — or a
    test impersonating a tenant through headers — works without pre-seeding rows.
    """
    return os.getenv(AUTO_PROVISION_ENV_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


async def ensure_tenant_identity(session: AsyncSession, org_id: str, user_id: str) -> None:
    """Idempotently create the organization and user a tenant operation references."""
    if await session.get(OrganizationModel, org_id) is None:
        session.add(OrganizationModel(id=org_id, name=org_id, slug=org_id.replace("_", "-")))
        await session.flush()
    if await session.get(UserModel, user_id) is None:
        session.add(
            UserModel(
                id=user_id,
                org_id=org_id,
                email=f"{user_id}@auto-provisioned.local",
                name=user_id.replace("_", " ").title(),
            )
        )
        await session.flush()
        # Imported here: the services layer imports this package.
        from api.services.memberships import ensure_membership

        await ensure_membership(session, user_id, org_id, "member")


@dataclass
class TurnTraceRecord:
    """A persisted turn trace row, decoupled from the ORM entity."""

    id: str
    session_id: str
    org_id: str
    turn_index: int
    started_at: int
    ended_at: int | None
    status: str
    reasoning_summary: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    diff_paths: list[str] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    tokens: dict[str, Any] = field(default_factory=dict)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    owner_instance: str | None = None
    heartbeat_at: int | None = None
    resume_attempt: int = 0


@dataclass(frozen=True)
class TurnUsage:
    """What a trace says of the turn's time and tokens."""

    turn_index: int
    started_at: int
    ended_at: int | None
    status: str
    tokens: dict[str, Any]


@dataclass(frozen=True)
class ResumableTurn:
    """An interrupted turn this replica has claimed and must now resume."""

    trace_id: str
    session_id: str
    org_id: str
    resume_attempt: int


# ``resumed_by`` of an interrupted turn that a person's answer or next message carries on, instead
# of a replica.
CARRIED_ON_BY_PERSON = "person"


def may_be_continued(trace: TurnTraceModel) -> bool:
    """Whether another turn may still carry this one on: it was cut off, nobody stopped it, and
    nothing has taken it over."""
    return (
        trace.status == TURN_STATUS_INTERRUPTED
        and trace.continued_by is None
        and trace.stop_requested_at is None
    )


def _not_begun() -> ColumnElement[bool]:
    """A trace whose turn was still preparing: its message is run afresh instead
    (``accepted_turns.reclaim_orphans``)."""
    return (
        select(1)
        .where(
            SessionQueuedMessageModel.turn_id == TurnTraceModel.id,
            SessionQueuedMessageModel.status.in_(("accepted", "pending")),
        )
        .exists()
    )


def _status_is(status: str) -> ColumnElement[bool]:
    """Written out, not bound: the partial indexes on the status are chosen on it."""
    return TurnTraceModel.status == literal(status, literal_execute=True)


def has_workspace() -> ColumnElement[bool]:
    """Sessions whose sandbox may still exist (the partial index ``ix_sessions_with_workspace``)."""
    return SessionModel.sandbox_status != literal(
        SandboxStatus.NON_EXISTENT.value, literal_execute=True
    )


class TurnTraceStore:
    """PostgreSQL repository for durable turn traces, scoped by tenant RLS."""

    def __init__(self, manager: DatabaseSessionManager) -> None:
        self.manager = manager

    def _model_to_record(
        self, model: TurnTraceModel, recorded: list[dict[str, Any]] | None = None
    ) -> TurnTraceRecord:
        return TurnTraceRecord(
            id=model.id,
            session_id=model.session_id,
            org_id=model.org_id,
            turn_index=model.turn_index,
            started_at=model.started_at,
            ended_at=model.ended_at,
            status=model.status,
            reasoning_summary=model.reasoning_summary,
            tool_calls=merge_calls(model.tool_calls, recorded),
            diff_paths=list(model.diff_paths or []),
            approvals=list(model.approvals or []),
            tokens=dict(model.tokens or {}),
            attachments=list(model.attachments or []),
            error=model.error,
            owner_instance=model.owner_instance,
            heartbeat_at=model.heartbeat_at,
            resume_attempt=model.resume_attempt,
        )

    def _to_model(self, trace: TurnTraceRecord) -> TurnTraceModel:
        return TurnTraceModel(
            id=trace.id,
            session_id=trace.session_id,
            org_id=trace.org_id,
            turn_index=trace.turn_index,
            started_at=trace.started_at,
            ended_at=trace.ended_at,
            status=trace.status,
            reasoning_summary=trace.reasoning_summary,
            tool_calls=trace.tool_calls,
            diff_paths=trace.diff_paths,
            approvals=trace.approvals,
            tokens=trace.tokens,
            attachments=trace.attachments,
            error=trace.error,
            owner_instance=trace.owner_instance,
            heartbeat_at=trace.heartbeat_at,
            resume_attempt=trace.resume_attempt,
        )

    async def begin(self, trace: TurnTraceRecord) -> None:
        """Insert the durable ``running`` marker a turn leaves before doing any work.

        Without this row a process death mid-turn leaves no evidence, so nothing can be
        recovered. The marker is created under the tenant RLS context of
        the turn's organization.
        """
        async with self.manager.session(tenant_org_id=trace.org_id) as session:
            session.add(self._to_model(trace))

    async def complete(self, trace: TurnTraceRecord) -> bool:
        """Finalize the row begun for this turn; ``False`` when another turn carries it on, whose
        account of the work then stands.

        The same row is updated, so a turn never leaves two traces. The insert fallback covers
        only the case where the begin write was skipped (database unavailable at turn start).
        """
        async with self.manager.session(tenant_org_id=trace.org_id) as session:
            row = await session.get(TurnTraceModel, trace.id, with_for_update=True)
            if row is None:
                session.add(self._to_model(trace))
                return True
            if row.continued_by is not None:
                return False
            status, error = trace.status, trace.error
            if status == TURN_STATUS_INTERRUPTED and row.stop_requested_at is not None:
                # Stopped by a person while the server was stopping: nothing is to be resumed.
                status, error = TURN_STATUS_CANCELLED, None
            row.status, row.error = status, error
            for name in (
                "ended_at",
                "reasoning_summary",
                "tool_calls",
                "diff_paths",
                "approvals",
                "tokens",
                "attachments",
            ):
                setattr(row, name, getattr(trace, name))
            await forget_recorded_calls(session, trace.id)
            if status != TURN_STATUS_INTERRUPTED:
                # A finished turn is waiting on nobody. An interrupted one keeps its question:
                # the person can still answer it after the restart.
                row.pending_decision = None
            return True

    async def amend_usage(
        self, trace_id: str, tenant_org_id: str, usage: Callable[[], Mapping[str, Any]]
    ) -> bool:
        """Put ``usage()`` in the tokens of an ended turn; ``False`` while the turn's own end is
        still to be written. Read under the row's lock, so a later total is never replaced by an
        earlier one. A turn carried on elsewhere keeps that account."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            row = await session.get(TurnTraceModel, trace_id, with_for_update=True)
            if row is None or row.continued_by is not None:
                return True
            if row.ended_at is None:
                return False
            row.tokens = {**(row.tokens or {}), **usage()}
            return True

    async def hold(self, trace_id: str, tenant_org_id: str, owner_instance: str) -> TurnStanding:
        """Make sure the turn is still this replica's before it writes its answer. ``gone``: it
        was silent for too long and another turn carries it on. ``stopped``: a person stopped it
        on a replica this one did not hear."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            row = await session.get(TurnTraceModel, trace_id, with_for_update=True)
            if row is None:
                return "ours"
            if row.continued_by is not None:
                return "gone"
            if row.stop_requested_at is not None:
                return "stopped"
            if row.status == TURN_STATUS_INTERRUPTED:
                row.status, row.ended_at, row.error = TURN_STATUS_RUNNING, None, None
            row.owner_instance, row.heartbeat_at = owner_instance, int(time.time())
            return "ours"

    async def discard(self, trace_id: str, tenant_org_id: str) -> None:
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            await session.execute(delete(TurnTraceModel).where(TurnTraceModel.id == trace_id))

    async def beat(
        self, owner_instance: str, live: Sequence[str], now: int | None = None
    ) -> list[str]:
        """Refresh the heartbeat of the turns this replica runs (``live``), and return those it
        must stop: a person asked for it, or another replica, which believed this one dead,
        carries them on (administrative connection)."""
        if not live:
            return []
        mine = and_(
            TurnTraceModel.id.in_(list(live)), TurnTraceModel.owner_instance == owner_instance
        )
        async with self.manager.session() as session:
            await session.execute(
                update(TurnTraceModel)
                .where(
                    mine,
                    TurnTraceModel.continued_by.is_(None),
                    TurnTraceModel.status.in_((TURN_STATUS_RUNNING, TURN_STATUS_INTERRUPTED)),
                )
                .values(
                    heartbeat_at=now if now is not None else int(time.time()),
                    # It was only slow: the turn goes on.
                    status=TURN_STATUS_RUNNING,
                    ended_at=None,
                    error=None,
                )
            )
            lost = await session.execute(
                select(TurnTraceModel.id).where(
                    TurnTraceModel.id.in_(list(live)),
                    or_(
                        TurnTraceModel.continued_by.is_not(None),
                        TurnTraceModel.stop_requested_at.is_not(None),
                    ),
                )
            )
            return [str(trace_id) for trace_id in lost.scalars()]

    async def running_count(self, owner_instance: str) -> int:
        """How many turns this replica is running (administrative connection)."""
        async with self.manager.session() as session:
            result = await session.execute(
                select(func.count())
                .select_from(TurnTraceModel)
                .where(
                    _status_is(TURN_STATUS_RUNNING),
                    TurnTraceModel.owner_instance == owner_instance,
                )
            )
            return int(result.scalar_one())

    async def mark_running_as_interrupted(self, error: str, stale_before: int | None = None) -> int:
        """Recover ``running`` rows whose process stopped serving, returning how many flipped.

        Must run on the administrative connection: RLS is FORCEd and keyed on the tenant,
        so the application role can neither see nor update another tenant's rows. With a
        single replica every ``running`` row at startup belongs to a dead process
        (``stale_before=None``). With several, only rows whose heartbeat is older than
        ``stale_before`` (or was never written) are recovered, so a replica starting up does
        not interrupt turns its healthy peers are running.
        """
        condition = [_status_is(TURN_STATUS_RUNNING)]
        if stale_before is not None:
            condition.append(
                or_(
                    TurnTraceModel.heartbeat_at.is_(None),
                    TurnTraceModel.heartbeat_at < stale_before,
                )
            )
        stopped = TurnTraceModel.stop_requested_at.is_not(None)
        async with self.manager.session() as session:
            result = await session.execute(
                update(TurnTraceModel)
                .where(*condition)
                .values(
                    # A person had stopped it: its process died before it could say so.
                    status=case((stopped, TURN_STATUS_CANCELLED), else_=TURN_STATUS_INTERRUPTED),
                    ended_at=int(time.time()),
                    error=case((stopped, None), else_=error),
                )
            )
            return int(cast(CursorResult[Any], result).rowcount or 0)

    async def claim_resumable(
        self,
        instance_id: str,
        *,
        max_attempts: int,
        interrupted_after: int,
        error: str,
        record: Callable[[AsyncSession, ResumableTurn], Awaitable[None]] | None = None,
    ) -> list[ResumableTurn]:
        """Atomically claim interrupted turns this replica should resume (administrative connection).

        Only a turn that was interrupted *by a dead process* (``error``), recently
        (``interrupted_after``), that has not already been resumed ``max_attempts`` times and
        that the user has not since followed up on (no later turn in the session) qualifies. The
        single ``UPDATE ... RETURNING`` is the claim: of several replicas racing, exactly one
        gets each row.
        """
        later = aliased(TurnTraceModel)
        newer_turn_exists = (
            select(1)
            .where(later.session_id == TurnTraceModel.session_id)
            .where(later.started_at > TurnTraceModel.started_at)
            .exists()
        )
        async with self.manager.session() as session:
            result = await session.execute(
                update(TurnTraceModel)
                .where(
                    _status_is(TURN_STATUS_INTERRUPTED),
                    TurnTraceModel.error == error,
                    TurnTraceModel.stop_requested_at.is_(None),
                    TurnTraceModel.continued_by.is_(None),
                    ~_not_begun(),
                    TurnTraceModel.resumed_by.is_(None),
                    TurnTraceModel.resume_attempt < max_attempts,
                    TurnTraceModel.ended_at >= interrupted_after,
                    ~newer_turn_exists,
                    # A turn that was waiting on a person is not replayed blindly: the question
                    # stays visible and the answer starts the continuation.
                    TurnTraceModel.pending_decision.is_(None),
                )
                .values(resumed_by=instance_id)
                .returning(
                    TurnTraceModel.id,
                    TurnTraceModel.session_id,
                    TurnTraceModel.org_id,
                    TurnTraceModel.resume_attempt,
                )
            )
            claimed = [
                ResumableTurn(
                    trace_id=row.id,
                    session_id=row.session_id,
                    org_id=row.org_id,
                    resume_attempt=row.resume_attempt,
                )
                for row in result.all()
            ]
            if record is not None:
                # With the claim: were this replica to stop here, a peer finds the turn to run.
                for turn in claimed:
                    await record(session, turn)
            return claimed

    async def awaiting_resume(
        self,
        session_id: str,
        tenant_org_id: str,
        *,
        max_attempts: int,
        interrupted_after: int,
        error: str,
    ) -> bool:
        """Whether the session's latest turn was cut off by a dead process and may still be
        resumed: the same conditions as ``claim_resumable``, read for one session. A turn
        already claimed counts, until the resumed turn exists and takes its place."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            result = await session.execute(
                select(TurnTraceModel)
                .where(TurnTraceModel.session_id == session_id)
                .order_by(TurnTraceModel.started_at.desc())
                .limit(1)
            )
            latest = result.scalars().first()
        return (
            latest is not None
            and latest.status == TURN_STATUS_INTERRUPTED
            and latest.error == error
            and latest.resume_attempt < max_attempts
            and (latest.ended_at or 0) >= interrupted_after
            and latest.pending_decision is None
            and latest.resumed_by != CARRIED_ON_BY_PERSON
            and may_be_continued(latest)
        )

    async def active_running_sessions(self) -> set[str]:
        """Return the set of session IDs that currently have a turn in RUNNING status."""
        async with self.manager.session() as session:
            result = await session.execute(
                select(TurnTraceModel.session_id).where(_status_is(TURN_STATUS_RUNNING)).distinct()
            )
            return {row[0] for row in result.all()}

    async def latest_turn_activity(self) -> dict[str, float]:
        """The latest turn activity of each session that still has a workspace."""
        latest = (
            select(
                func.max(
                    func.coalesce(
                        TurnTraceModel.ended_at,
                        TurnTraceModel.heartbeat_at,
                        TurnTraceModel.started_at,
                    )
                )
            )
            .where(TurnTraceModel.session_id == SessionModel.id)
            .correlate(SessionModel)
            .scalar_subquery()
        )
        async with self.manager.session() as session:
            rows = await session.execute(select(SessionModel.id, latest).where(has_workspace()))
            return {session_id: float(at) for session_id, at in rows.all() if at is not None}

    async def set_pending_decision(
        self, trace_id: str, tenant_org_id: str, decision: dict[str, Any] | None
    ) -> None:
        """Record (or clear) the question a running turn is waiting on."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            await session.execute(
                update(TurnTraceModel)
                .where(TurnTraceModel.id == trace_id)
                .values(pending_decision=decision)
            )

    async def clear_pending_decisions(self, session_id: str, tenant_org_id: str) -> None:
        """The person answered or moved on: nothing of this session is pending any more. A turn
        already cut off is theirs to carry on; one still running may yet be resumed."""
        cut_off = TurnTraceModel.status == TURN_STATUS_INTERRUPTED
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            await session.execute(
                update(TurnTraceModel)
                .where(
                    TurnTraceModel.session_id == session_id,
                    TurnTraceModel.pending_decision.is_not(None),
                )
                .values(
                    pending_decision=None,
                    resumed_by=case(
                        (cut_off, CARRIED_ON_BY_PERSON), else_=TurnTraceModel.resumed_by
                    ),
                )
            )

    async def latest_pending_decision(
        self, session_id: str, tenant_org_id: str
    ) -> dict[str, Any] | None:
        """The unanswered question of the session's most recent turn, if it still has one."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            row = (
                await session.execute(
                    select(TurnTraceModel.pending_decision)
                    .where(
                        TurnTraceModel.session_id == session_id,
                        TurnTraceModel.pending_decision.is_not(None),
                    )
                    .order_by(TurnTraceModel.started_at.desc())
                    .limit(1)
                )
            ).first()
            return dict(row[0]) if row and row[0] else None

    async def take_pending_decision(
        self, session_id: str, tenant_org_id: str, question_id: str, *, alive_since: int
    ) -> dict[str, Any] | None:
        """Atomically lock, retrieve, and clear the pending decision if matching question_id.

        A turn still running that has shown a sign of life since ``alive_since`` keeps its
        question: ``AnswerNotTakenError``, or the answer would start a second turn beside it.
        """
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            result = await session.execute(
                select(TurnTraceModel)
                .where(
                    TurnTraceModel.session_id == session_id,
                    TurnTraceModel.pending_decision.is_not(None),
                )
                .order_by(TurnTraceModel.started_at.desc())
                .limit(1)
                .with_for_update()
            )
            model = result.scalars().first()
            if model is None or not model.pending_decision:
                return None
            decision = dict(model.pending_decision)
            if str(decision.get("question_id")) != question_id:
                return None
            if model.status == TURN_STATUS_RUNNING and (model.heartbeat_at or 0) >= alive_since:
                raise AnswerNotTakenError(
                    "The turn that asked is still running on another server and did not take "
                    "your answer. The question stays open: send it again in a moment."
                )
            model.pending_decision = None
            # With the question, or the recovery sweep would resume the turn beside the one the
            # answer starts: until now the open question was what kept it away.
            model.resumed_by = CARRIED_ON_BY_PERSON
            await session.commit()
            return decision

    async def record_tool_call(
        self, trace_id: str, tenant_org_id: str, tool_data: Mapping[str, Any]
    ) -> None:
        """Persist a completed tool call on the running trace so reconnecting clients see it."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            await record_call(session, trace_id, tool_data)

    async def get(self, trace_id: str, tenant_org_id: str) -> TurnTraceRecord | None:
        """One trace by id, or ``None``."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = select_traces_with_calls().where(TurnTraceModel.id == trace_id)
            row = (await session.execute(stmt)).first()
            return self._model_to_record(row[0], row[1]) if row else None

    async def interrupted_since(self, since: int, saved_key: str) -> list[TurnTraceRecord]:
        """Turns interrupted at or after ``since`` whose session does not name them under
        ``saved_key`` of its metadata (administrative connection, every tenant)."""
        saved = SessionModel.metadata_json.op("->")(literal(saved_key, literal_execute=True))
        to_save = (
            select(1)
            .where(
                SessionModel.id == TurnTraceModel.session_id,
                saved.bool_op("?")(TurnTraceModel.id).is_not(True),
            )
            .exists()
        )
        async with self.manager.session() as session:
            result = await session.execute(
                select_traces_with_calls()
                .where(
                    TurnTraceModel.ended_at >= since,
                    ~_not_begun(),
                    or_(
                        _status_is(TURN_STATUS_INTERRUPTED),
                        # Stopped, and its process died before it saved what it had done.
                        and_(
                            _status_is(TURN_STATUS_CANCELLED),
                            TurnTraceModel.tokens["outcome"].as_string().is_(None),
                        ),
                    ),
                    to_save,
                )
                .order_by(TurnTraceModel.started_at)
            )
            return [self._model_to_record(row[0], row[1]) for row in result.all()]

    async def sessions_stuck_processing(self, *, older_than: int) -> list[tuple[str, str]]:
        """``(org_id, session_id)`` marked as processing while no turn of theirs runs.

        A turn clears the flag when it ends, so a process that died mid-turn leaves it set: the
        session then looks busy forever and what its owner sends is queued for a turn that does
        not exist. Administrative connection.
        """
        running = (
            select(1)
            .where(
                TurnTraceModel.session_id == SessionModel.id,
                _status_is(TURN_STATUS_RUNNING),
            )
            .exists()
        )
        async with self.manager.session() as session:
            result = await session.execute(
                select(SessionModel.org_id, SessionModel.id).where(
                    SessionModel.is_processing.is_(True),
                    SessionModel.updated_at < older_than,
                    ~running,
                )
            )
            return [(org_id, session_id) for org_id, session_id in result.all()]

    async def running_turn(
        self, session_id: str, tenant_org_id: str, status: str = TURN_STATUS_RUNNING
    ) -> TurnTraceRecord | None:
        """Return the active running turn trace for the session, if any (its latest trace of
        another ``status``, when given)."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select_traces_with_calls()
                .where(
                    TurnTraceModel.session_id == session_id,
                    _status_is(status),
                )
                .order_by(TurnTraceModel.started_at.desc())
                .limit(1)
            )
            row = (await session.execute(stmt)).first()
            return self._model_to_record(row[0], row[1]) if row else None

    async def list_for_session(
        self,
        session_id: str,
        tenant_org_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> list[TurnTraceRecord]:
        """Return a page of traces for one session, oldest turn first."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select_traces_with_calls()
                .where(TurnTraceModel.session_id == session_id)
                .order_by(TurnTraceModel.turn_index, TurnTraceModel.started_at)
                .limit(limit)
                .offset(offset)
            )
            return [
                self._model_to_record(row[0], row[1]) for row in (await session.execute(stmt)).all()
            ]

    async def usage_of_session(
        self, session_id: str, tenant_org_id: str, *, limit: int = 1000
    ) -> list[TurnUsage]:
        """When each turn ran and what it used, oldest first: not what it did, which is most of
        a trace."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(
                    TurnTraceModel.turn_index,
                    TurnTraceModel.started_at,
                    TurnTraceModel.ended_at,
                    TurnTraceModel.status,
                    TurnTraceModel.tokens,
                )
                .where(TurnTraceModel.session_id == session_id)
                .order_by(TurnTraceModel.turn_index, TurnTraceModel.started_at)
                .limit(limit)
            )
            return [
                TurnUsage(index, started, ended, status, dict(tokens or {}))
                for index, started, ended, status, tokens in (await session.execute(stmt)).all()
            ]

    async def count_for_session(self, session_id: str, tenant_org_id: str) -> int:
        """Count the traces of one session so a page can report its total."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(func.count())
                .select_from(TurnTraceModel)
                .where(TurnTraceModel.session_id == session_id)
            )
            return int((await session.execute(stmt)).scalar_one())

    async def next_turn_index(self, session_id: str, tenant_org_id: str, after: int) -> int | None:
        """The number of the first traced turn after turn ``after``, if there is one."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = select(func.min(TurnTraceModel.turn_index)).where(
                TurnTraceModel.session_id == session_id, TurnTraceModel.turn_index > after
            )
            return (await session.execute(stmt)).scalar_one()


class PostgresSessionStore(SessionStoreProtocol):
    """PostgreSQL session repository implementing tenant-isolated persistence."""

    def __init__(self, manager: DatabaseSessionManager) -> None:
        self.manager = manager

    def _chat_message_to_dict(self, msg: ChatMessage) -> dict[str, Any]:
        data: dict[str, Any] = {
            "role": msg.role,
            "content": msg.content,
        }
        if msg.tool_call_id is not None:
            data["tool_call_id"] = msg.tool_call_id
        if msg.tool_calls is not None:
            data["tool_calls"] = msg.tool_calls
        if msg.reasoning:
            data["reasoning"] = msg.reasoning
        if msg.author_user_id:
            data["author_user_id"] = msg.author_user_id
        if msg.created_at is not None:
            data["created_at"] = msg.created_at
        for key in ("name", "agent_id", "agent_name", "model", "files", "message_id"):
            if getattr(msg, key) is not None:
                data[key] = getattr(msg, key)
        return data

    def _dict_to_chat_message(
        self, data: dict[str, Any], fallback_created_at: int | None = None
    ) -> ChatMessage:
        created_at = data.get("created_at")
        kwargs: dict[str, Any] = {}
        if created_at is not None:
            kwargs["created_at"] = int(created_at)
        elif fallback_created_at is not None:
            kwargs["created_at"] = int(fallback_created_at)
        return ChatMessage(
            role=data.get("role", "user"),
            content=data.get("content", ""),
            name=data.get("name"),
            tool_calls=data.get("tool_calls"),
            tool_call_id=data.get("tool_call_id"),
            reasoning=data.get("reasoning"),
            author_user_id=data.get("author_user_id"),
            agent_id=data.get("agent_id"),
            agent_name=data.get("agent_name"),
            model=data.get("model"),
            files=data.get("files"),
            message_id=data.get("message_id"),
            **kwargs,
        )

    def _history_of(self, model: SessionModel) -> list[ChatMessage]:
        return [
            self._dict_to_chat_message(d, fallback_created_at=model.created_at)
            for d in (model.conversation_history or [])
        ]

    def _model_to_record(
        self, model: SessionModel, *, include_history: bool = True
    ) -> SessionRecord:
        history = self._history_of(model) if include_history else []
        try:
            status = SandboxStatus(model.sandbox_status)
        except ValueError:
            status = SandboxStatus.NON_EXISTENT

        try:
            source = SessionSource(model.source)
        except ValueError:
            source = SessionSource.WEB_UI

        meta = model.metadata_json or {}
        return SessionRecord(
            session_id=model.id,
            tenant_org_id=model.org_id,
            tenant_user_id=model.user_id,
            title=model.title,
            source=source,
            created_at=model.created_at,
            updated_at=model.updated_at,
            sandbox_status=status,
            container_image=model.container_image,
            git_repo=model.git_repo,
            git_branch=model.git_branch,
            conversation_history=history,
            metadata=meta,
            is_shared=bool(meta.get("is_shared", False)),
            collaborators=meta.get("collaborators", []),
            checklist=meta.get("checklist", []),
            is_pinned=bool(model.is_pinned),
            is_archived=bool(model.is_archived),
            is_processing=bool(model.is_processing),
            history_read=include_history,
        )

    async def create_session(self, record: SessionRecord) -> None:
        """Persist a new session record into PostgreSQL under the tenant RLS context."""
        async with self.manager.session(tenant_org_id=record.tenant_org_id) as session:
            if auto_provision_tenants_enabled():
                await ensure_tenant_identity(session, record.tenant_org_id, record.tenant_user_id)
            history_data = [self._chat_message_to_dict(m) for m in record.conversation_history]
            model = SessionModel(
                id=record.session_id,
                org_id=record.tenant_org_id,
                user_id=record.tenant_user_id,
                title=record.title,
                source=record.source.value,
                sandbox_status=record.sandbox_status.value,
                container_image=record.container_image,
                git_repo=record.git_repo,
                git_branch=record.git_branch,
                conversation_history=history_data,
                metadata_json=_with_sharing(record),
                created_at=record.created_at,
                updated_at=record.updated_at,
                is_pinned=record.is_pinned,
                is_archived=record.is_archived,
                is_processing=record.is_processing,
            )
            session.add(model)

    async def get_session(
        self,
        session_id: str,
        tenant_org_id: str | None = None,
        *,
        include_history: bool = True,
    ) -> SessionRecord | None:
        """Retrieve a session by its unique ID, filtered by Row-Level Security."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = select(SessionModel).where(SessionModel.id == session_id)
            if not include_history:
                stmt = stmt.options(defer(SessionModel.conversation_history))
            if tenant_org_id and session.bind and session.bind.dialect.name != "postgresql":
                # For SQLite / non-postgres dialects, manually filter by org_id
                stmt = stmt.where(SessionModel.org_id == tenant_org_id)

            result = await session.execute(stmt)
            model = result.scalar_one_or_none()
            if model is None:
                return None
            return self._model_to_record(model, include_history=include_history)

    def _write_record(self, model: SessionModel, record: SessionRecord) -> None:
        model.title = record.title
        model.sandbox_status = record.sandbox_status.value
        model.container_image = record.container_image
        model.git_repo = record.git_repo
        model.git_branch = record.git_branch
        if record.history_read:
            model.conversation_history = [
                self._chat_message_to_dict(m) for m in record.conversation_history
            ]
        model.metadata_json = _with_sharing(record)
        # The record's metadata is the loaded object itself: changed in place, it equals what
        # SQLAlchemy compares it with, and the change would be dropped without an error.
        flag_modified(model, "metadata_json")
        model.is_pinned = record.is_pinned
        model.is_archived = record.is_archived
        model.is_processing = record.is_processing
        model.updated_at = int(time.time())

    async def update_session(self, record: SessionRecord) -> None:
        """Update session conversation history and status."""
        async with self.manager.session(tenant_org_id=record.tenant_org_id) as session:
            stmt = (
                select(SessionModel)
                .options(defer(SessionModel.conversation_history))
                .where(SessionModel.id == record.session_id)
            )
            result = await session.execute(stmt)
            model = result.scalar_one_or_none()
            if model:
                self._write_record(model, record)

    async def mutate_session(
        self,
        session_id: str,
        tenant_org_id: str,
        mutate: Callable[[SessionRecord], None],
    ) -> SessionRecord | None:
        """Read, change and write one session under a row lock, so writers cannot overlap.

        The conversation is read, under the same lock, when ``mutate`` uses it, and written only
        then: a title or a permission mode does not carry megabytes both ways.
        """
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(SessionModel)
                .options(defer(SessionModel.conversation_history))
                .where(SessionModel.id == session_id)
                .with_for_update()
            )
            model = (await session.execute(stmt)).scalar_one_or_none()
            if model is None:
                return None
            light = self._model_to_record(model, include_history=False)
            with reading_on_use(light, lambda: self._history_of(model)) as record:
                # On the greenlet the driver waits in, so that reading an attribute may query.
                await session.run_sync(lambda _: mutate(record))
            self._write_record(model, record)
            return record

    async def list_sessions(
        self,
        tenant_org_id: str,
        tenant_user_id: str | None = None,
        limit: int = 50,
    ) -> list[SessionRecord]:
        """List sessions filtered by tenant organization and optional user ID."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(SessionModel)
                .options(defer(SessionModel.conversation_history))
                .where(SessionModel.org_id == tenant_org_id)
            )
            if tenant_user_id:
                stmt = stmt.where(SessionModel.user_id == tenant_user_id)
            stmt = stmt.order_by(SessionModel.updated_at.desc()).limit(limit)

            result = await session.execute(stmt)
            models = result.scalars().all()
            return [self._model_to_record(m, include_history=False) for m in models]

    async def find_sessions(
        self,
        tenant_org_id: str,
        source: str,
        metadata: Mapping[str, str],
        *,
        is_processing: bool | None = None,
        updated_since: int = 0,
        limit: int = 50,
    ) -> list[SessionRecord]:
        """The latest sessions of ``source`` whose metadata holds each of these texts."""
        stmt = (
            select(SessionModel)
            .options(defer(SessionModel.conversation_history))
            # Written out, not bound: the partial index ``ix_sessions_slack`` is chosen on them.
            .where(
                SessionModel.org_id == tenant_org_id,
                SessionModel.source == literal(source, literal_execute=True),
                *(
                    SessionModel.metadata_json.op("->>")(literal(key, literal_execute=True))
                    == value
                    for key, value in metadata.items()
                ),
            )
        )
        if is_processing is not None:
            stmt = stmt.where(SessionModel.is_processing.is_(is_processing))
        if updated_since:
            stmt = stmt.where(SessionModel.updated_at >= updated_since)
        stmt = stmt.order_by(SessionModel.updated_at.desc()).limit(limit)
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            models = (await session.execute(stmt)).scalars().all()
            return [self._model_to_record(m, include_history=False) for m in models]

    async def list_sessions_page(
        self,
        tenant_org_id: str,
        *,
        tenant_user_id: str | None = None,
        visible_to_user_id: str | None = None,
        include_archived: bool = False,
        query: str | None = None,
        limit: int = 50,
        cursor: SessionCursor | None = None,
        visible_to_teams: Sequence[str] = (),
        administered_teams: Sequence[str] = (),
        view: SessionListView = "all",
    ) -> SessionPage:
        """List one keyset page of sessions, newest ``(updated_at, session_id)`` first.

        The cursor predicate uses the tuple ``(updated_at, session_id)`` rather than
        ``OFFSET``: offsets skip or duplicate rows when sessions are created between
        page fetches, which is exactly the failure a busy sidebar must not have.
        """
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(SessionModel)
                .options(defer(SessionModel.conversation_history))
                .where(SessionModel.org_id == tenant_org_id)
            )
            if tenant_user_id:
                stmt = stmt.where(SessionModel.user_id == tenant_user_id)
            if not include_archived:
                stmt = stmt.where(SessionModel.is_archived.is_(False))
            if query:
                stmt = stmt.where(SessionModel.title.ilike(f"%{query}%"))
            if visible_to_user_id is not None:
                metadata = sql_cast(SessionModel.metadata_json, JSONB)
                stmt = stmt.where(
                    _visible_clause(
                        metadata, visible_to_user_id, visible_to_teams, administered_teams
                    )
                )
                if view != "all":
                    stmt = stmt.where(
                        _list_view_clause(metadata, visible_to_user_id, visible_to_teams, view)
                    )
            if cursor is not None:
                stmt = stmt.where(
                    or_(
                        SessionModel.updated_at < cursor.updated_at,
                        and_(
                            SessionModel.updated_at == cursor.updated_at,
                            SessionModel.id < cursor.session_id,
                        ),
                    )
                )
            stmt = stmt.order_by(SessionModel.updated_at.desc(), SessionModel.id.desc()).limit(
                limit + 1
            )

            models = list((await session.execute(stmt)).scalars().all())

            next_cursor: str | None = None
            if len(models) > limit:
                last = models[limit - 1]
                next_cursor = encode_session_cursor(
                    SessionCursor(updated_at=int(last.updated_at), session_id=last.id)
                )
                models = models[:limit]
            return SessionPage(
                records=[self._model_to_record(m, include_history=False) for m in models],
                next_cursor=next_cursor,
            )

    async def set_session_flags(
        self,
        session_id: str,
        tenant_org_id: str,
        *,
        is_pinned: bool | None = None,
        is_archived: bool | None = None,
    ) -> SessionRecord | None:
        """Update the pin/archive flags of one session in place."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            result = await session.execute(
                select(SessionModel)
                .options(defer(SessionModel.conversation_history))
                .where(SessionModel.id == session_id)
            )
            model = result.scalar_one_or_none()
            if model is None:
                return None
            if is_pinned is not None:
                model.is_pinned = is_pinned
            if is_archived is not None:
                model.is_archived = is_archived
            model.updated_at = int(time.time())
            await session.flush()
            return self._model_to_record(model, include_history=False)

    async def delete_session(self, session_id: str, tenant_org_id: str | None = None) -> bool:
        """Delete a session by its unique ID."""
        async with self.manager.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(SessionModel)
                .options(defer(SessionModel.conversation_history))
                .where(SessionModel.id == session_id)
            )
            result = await session.execute(stmt)
            model = result.scalar_one_or_none()
            if model is None:
                return False
            await session.delete(model)
            return True


def _with_sharing(record: SessionRecord) -> dict[str, Any]:
    """The record's metadata with its sharing, which this store reads from the metadata only.

    A session created with ``is_shared=True`` on the record (Slack, triggers, chat platforms)
    and nothing in its metadata used to be stored private, so only its owner and administrators
    could open it. A writer that changes sharing sets both (``apply_sharing``); the record's
    fields, loaded from the metadata, carry it otherwise.
    """
    metadata = dict(record.metadata) if isinstance(record.metadata, dict) else {}
    metadata["is_shared"] = bool(record.is_shared or metadata.get("is_shared"))
    collaborators = list(record.collaborators or metadata.get("collaborators") or [])
    metadata["collaborators"] = list(dict.fromkeys(collaborators))
    return metadata


def _visible_clause(
    metadata: ColumnElement[Any],
    user_id: str,
    teams: Sequence[str],
    administered: Sequence[str],
) -> ColumnElement[bool]:
    """The sessions listed for a person; a guest only its own and those naming it."""
    named = [SessionModel.user_id == user_id, metadata["collaborators"].contains([user_id])]
    if is_guest_id(user_id):
        return or_(*named)
    return or_(
        *named,
        metadata["is_shared"].as_boolean().is_(True),
        *([metadata[SHARED_TEAMS_KEY].has_any(sql_array(list(teams)))] if teams else []),
        metadata[OWNING_TEAM_KEY].astext.in_(list(administered)),
        metadata[RESTRICTED_KEY]["readers"].contains([user_id]),
    )


def _list_view_clause(
    metadata: Any, user_id: str, teams: Sequence[str], view: SessionListView
) -> Any:
    """``session_list_view`` in SQL, every branch NULL-safe (a missing key is "no")."""
    empty: ColumnElement[Any] = literal_column("'[]'::jsonb")
    shared_run = and_(
        func.coalesce(metadata[MISSION_RUN_KEY].astext, "") != "",
        or_(
            func.coalesce(metadata[SHARED_TEAMS_KEY], empty) != empty,
            func.coalesce(metadata["is_shared"].as_boolean(), False),
            func.coalesce(metadata[OWNING_TEAM_KEY].astext, "") != "",
        ),
    )
    personal = and_(SessionModel.user_id == user_id, not_(shared_run))
    team = (
        or_(
            func.coalesce(metadata[SHARED_TEAMS_KEY].has_any(sql_array(list(teams))), False),
            func.coalesce(metadata[OWNING_TEAM_KEY].astext, "").in_(list(teams)),
        )
        if teams
        else false()
    )
    if view == "personal":
        return personal
    if view == "team":
        return and_(not_(personal), team)
    return and_(not_(personal), not_(team))
