"""The approvals and questions that wait for a person who has no page open.

A turn that waits notes its request here. Every replica looks for one whose person is away: one
of them claims it and sends the card to the person's linked Slack account, once. Once the request
is over (answered anywhere, given up, its turn or its session gone), the message says so and loses
its buttons, and the row goes.

Slack accounts are linked in the database, so an installation without one keeps nothing here.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert

from api.auth.access import _check_session_access
from api.db.models import InputRequestModel
from api.db.session import current_tenant_org_id
from api.services.memberships import role_in
from api.services.open_pages import GONE_AFTER_SECONDS
from api.services.settings import effective_settings
from api.services.slack_link import linked_slack_user
from api.services.teams import bind_caller_teams
from specifications.interfaces.session import SessionRecord
from specifications.interfaces.turn_marks import open_gates

logger = logging.getLogger(__name__)

COURIER_SECONDS = 10.0
PREFERENCE = "slack_when_away"
# Someone at their desk answers first; a reload is over.
SEND_AFTER_SECONDS = 60
# A claim whose replica stopped, or a message Slack refused, is taken again after this.
RETRY_SECONDS = 120
MAX_ATTEMPTS = 3
_BATCH = 20
_ABANDONED_SECONDS = 7 * 24 * 3600
_MAX_TITLE = 300

# An approval whose server stopped is answered by nobody; a question's answer starts a new turn.
_GONE = """NOT EXISTS (
    SELECT 1 FROM sessions s
     WHERE s.id = r.session_id
       AND jsonb_exists(COALESCE(s.metadata_json -> 'open_gates', '{}'::jsonb), r.gate_id)
       AND (s.is_processing
            OR s.metadata_json -> 'open_gates' -> r.gate_id ->> 'kind' = 'question')
)"""

_DUE = text(
    """
    SELECT r.* FROM input_requests r JOIN users u ON u.id = r.user_id
     WHERE r.state = 'waiting' AND r.outcome = '' AND r.org_id = ANY(:orgs)
       AND r.opened_at <= :opened_before
       AND (r.tried_at IS NULL OR r.tried_at <= :tried_before)
       AND COALESCE(u.settings ->> 'slack_user_id', '') <> ''
       AND NOT EXISTS (
           SELECT 1 FROM open_pages p
            WHERE p.org_id = r.org_id AND p.user_id = r.user_id AND p.seen_at > :seen_after
       )
     ORDER BY r.opened_at LIMIT :batch
    """
)
_OVER = text(
    f"""
    SELECT r.* FROM input_requests r
     WHERE r.state = 'sent' AND r.org_id = ANY(:orgs)
       AND (r.tried_at IS NULL OR r.tried_at <= :tried_before)
       AND {_GONE}
     ORDER BY r.opened_at LIMIT :batch
    """
)
# A row claimed a moment ago may be a message on its way: it is closed once it is sent.
_FORGET = text(
    f"""
    DELETE FROM input_requests r
     WHERE (r.state <> 'sent' AND (r.tried_at IS NULL OR r.tried_at <= :tried_before)
            OR r.opened_at <= :abandoned_before)
       AND {_GONE}
    """
)


@dataclass(frozen=True)
class InputRequest:
    org_id: str
    session_id: str
    gate_id: str
    user_id: str
    title: str
    outcome: str = ""
    tried_at: int | None = None
    attempts: int = 0
    channel: str = ""
    message_ts: str = ""


async def note_request(
    db_mgr: Any, *, org_id: str, session_id: str, gate_id: str, user_id: str, title: str
) -> None:
    """The turn starts to wait for ``user_id``. Never raises: the request is on their page."""
    if db_mgr is None or not gate_id:
        return
    statement = insert(InputRequestModel).values(
        org_id=org_id,
        session_id=session_id,
        gate_id=gate_id,
        user_id=user_id,
        title=title[:_MAX_TITLE],
        opened_at=int(time.time()),
    )
    try:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(statement.on_conflict_do_nothing())
    except Exception as err:
        logger.warning("Could not note what %s waits for: %s", session_id, err)


async def note_outcome(
    db_mgr: Any, *, org_id: str, session_id: str, gate_id: str, outcome: str
) -> None:
    """How the request ended, said before the session's record lets go of it. Never raises."""
    if db_mgr is None:
        return
    row = InputRequestModel
    try:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(row)
                .where(row.org_id == org_id, row.session_id == session_id, row.gate_id == gate_id)
                .values(outcome=outcome)
            )
    except Exception as err:
        logger.warning("Could not note the outcome of %s: %s", gate_id, err)


async def _may_write(db_mgr: Any, record: SessionRecord, user_id: str) -> bool:
    """Whether the member may write in the conversation as things stand now."""
    org_id = record.tenant_org_id
    async with db_mgr.session(tenant_org_id=org_id) as session:
        role = await role_in(session, user_id, org_id)
    if role is None:
        return False
    await bind_caller_teams(db_mgr, org_id, user_id)
    try:
        _check_session_access(record, user_id, [role], require_write=True)
    except HTTPException:
        return False
    return True


class DirectInputRequests:
    """The clicks on those messages (``slack_assistant.direct_requests.DirectRequests``)."""

    def __init__(self, state: Any) -> None:
        self._state = state

    async def may_answer(self, session_id: str, gate_id: str, member_id: str | None) -> bool | None:
        db_mgr = getattr(self._state, "db_manager", None)
        org_id = current_tenant_org_id.get()
        if db_mgr is None or not org_id:
            return None
        async with db_mgr.session(tenant_org_id=org_id) as session:
            row = await session.get(InputRequestModel, (org_id, session_id, gate_id))
        if row is None or row.state != "sent":
            return None  # their page, or the thread that asked, shows it
        if member_id != row.user_id:
            return False
        record = await self._state.session_store.get_session(
            session_id, org_id, include_history=False
        )
        return record is not None and await _may_write(db_mgr, record, row.user_id)

    async def answer_question(
        self,
        session_id: str,
        question_id: str,
        options: Sequence[str],
        text: str | None,
        member_id: str,
    ) -> None:
        from api.turns.gates import answer_question

        await answer_question(
            self._state,
            str(current_tenant_org_id.get()),
            session_id,
            question_id,
            options,
            text,
            member_id,
        )


class InputRequestCourier:
    """Sends what waits to who is away, and closes what is over. Every replica runs one."""

    def __init__(self, state: Any, admin_manager: Any) -> None:
        self._state = state
        self._db: Any = state.db_manager
        self._admin = admin_manager

    async def run_once(self) -> None:
        now = int(time.time())
        retried = {"tried_before": now - RETRY_SECONDS}
        async with self._admin.session() as session:
            await session.execute(
                _FORGET, {**retried, "abandoned_before": now - _ABANDONED_SECONDS}
            )
        if not (orgs := self._orgs_with_slack()):
            return
        batch = {**retried, "orgs": orgs, "batch": _BATCH}
        due = {"opened_before": now - SEND_AFTER_SECONDS, "seen_after": now - GONE_AFTER_SECONDS}
        for request in await self._read(_DUE, {**batch, **due}):
            await self._as_claimed(request, self._send)
        for request in await self._read(_OVER, batch):
            await self._as_claimed(request, self._close)

    def _orgs_with_slack(self) -> list[str]:
        """The organizations this replica can write to in Slack."""
        manager = getattr(self._state, "slack_bot_manager", None)
        assistants = manager.all() if manager is not None else []
        return sorted({a.bot.org_id for a in assistants if a.bot is not None and a.can_post})

    async def _read(self, statement: Any, values: dict[str, Any]) -> list[InputRequest]:
        async with self._admin.session() as session:
            rows = (await session.execute(statement, values)).mappings().all()
        return [InputRequest(**{k: row[k] for k in InputRequest.__annotations__}) for row in rows]

    async def _as_claimed(self, request: InputRequest, act: Any) -> None:
        """Do ``act`` for the organization, on one replica only."""
        token = current_tenant_org_id.set(request.org_id)
        try:
            if await self._change(
                request,
                InputRequestModel.tried_at.is_not_distinct_from(request.tried_at),
                tried_at=int(time.time()),
                attempts=request.attempts + 1,
            ):
                await act(request)
        except Exception as err:
            logger.warning("Input request %s not handled: %s", request.gate_id, err)
        finally:
            current_tenant_org_id.reset(token)

    async def _change(self, request: InputRequest, *only_if: Any, **values: Any) -> bool:
        row = InputRequestModel
        async with self._db.session(tenant_org_id=request.org_id) as session:
            changed = await session.execute(
                update(row)
                .where(
                    row.org_id == request.org_id,
                    row.session_id == request.session_id,
                    row.gate_id == request.gate_id,
                    *only_if,
                )
                .values(**values)
                .returning(row.gate_id)
            )
            return changed.scalar_one_or_none() is not None

    async def _send(self, request: InputRequest) -> None:
        record = await self._state.session_store.get_session(
            request.session_id, request.org_id, include_history=False
        )
        gate = open_gates(record).get(request.gate_id) if record is not None else None
        if record is None or gate is None:
            return  # over: forgotten on a later round
        if gate.get("kind") != "question" and not record.is_processing:
            return
        slack_user = await linked_slack_user(self._db, request.org_id, request.user_id)
        if not slack_user or not await self._wanted(request, record):
            await self._change(request, state="skipped")
            return
        for assistant in self._assistants(request.org_id):
            posted = await assistant.post_request_card(
                slack_user_id=slack_user,
                session_id=request.session_id,
                conversation=record.title,
                kind=str(gate.get("kind") or ""),
                payload=dict(gate.get("payload") or {}),
            )
            if posted is not None:
                channel, ts = posted
                await self._change(
                    request, state="sent", channel=channel, message_ts=ts, tried_at=None, attempts=0
                )
                return
        if request.attempts + 1 >= MAX_ATTEMPTS:
            await self._change(request, state="skipped")

    async def _wanted(self, request: InputRequest, record: SessionRecord) -> bool:
        """Whether this person is to be told in a direct message: their preference, their access
        to the conversation as it stands now, and nothing where a chat already shows it."""
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        if metadata.get("slack_channel_id") or metadata.get("chat_platform"):
            return False
        preferences = await effective_settings(
            self._db, request.org_id, "user_preferences", request.user_id
        )
        if not preferences.get(PREFERENCE, True):
            return False
        return await _may_write(self._db, record, request.user_id)

    async def _close(self, request: InputRequest) -> None:
        for assistant in self._assistants(request.org_id):
            if await assistant.close_request_card(
                channel=request.channel,
                message_ts=request.message_ts,
                title=request.title,
                outcome=request.outcome,
            ):
                break
        else:
            if request.attempts + 1 < MAX_ATTEMPTS:
                return
        async with self._db.session(tenant_org_id=request.org_id) as session:
            row = await session.get(
                InputRequestModel, (request.org_id, request.session_id, request.gate_id)
            )
            if row is not None:
                await session.delete(row)

    def _assistants(self, org_id: str) -> list[Any]:
        return list(self._state.slack_bot_manager.for_org(org_id))
