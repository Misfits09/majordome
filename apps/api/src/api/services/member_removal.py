"""Ending a person's access to an organization: what they could reach it with goes at once, what
they made there stays (``former_members``).

Everything that opens something is withdrawn in one transaction, with the ``former_members`` row
that keeps them out until somebody invites them again. What works for them is stopped after it:
no turn begins for a former member any more (``require_access``), so what a failure leaves running
is the turn under way, and asking again stops it.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any, cast

from fastapi import FastAPI
from sqlalchemy import CursorResult, and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.api_tokens import GUEST_ID_PREFIX
from api.auth.api_tokens import GUEST_SETTINGS_KEY as TOKEN_GUEST_KEY
from api.auth.roles import ADMIN, OWNER, invalidate_role
from api.auth.user_ids import SERVICE_MEMBER_PREFIX
from api.db.models import (
    AgentGrantModel,
    ApiTokenModel,
    ApprovalRuleModel,
    ChatLinkCodeModel,
    ChatLinkModel,
    FormerMemberModel,
    HarnessRunnerModel,
    McpMemberTokenModel,
    McpServerEntityModel,
    MissionModel,
    OrganizationModel,
    OrgInviteModel,
    ProviderCredentialModel,
    ScimTokenModel,
    SessionGoalModel,
    SessionModel,
    SessionQueuedMessageModel,
    SessionWaitModel,
    TeamMembershipModel,
    UserCredentialModel,
    UserModel,
)
from api.db.session import current_tenant_org_id
from api.services.background_subagents import cancel_running_subagents
from api.services.guest_ids import guest_platform
from api.services.harness.runner_hub import RUNNER_HUB
from api.services.memberships import (
    AccessEnded,
    admin_count,
    ensure_membership,
    may_act_on,
    role_in,
    was_removed,
)
from api.services.mission_calls import SECRET_OF_MODE, new_secret
from api.services.mission_control import cancel_run
from api.services.mission_delayed import DelayedRunStore
from api.services.mission_delivery import mission_store
from api.services.mission_records import RunStore
from api.services.mission_sessions import stop_session
from api.services.provisioned_people import SCIM_ACTOR
from api.services.queued_messages import QueuedMessageStore
from specifications.interfaces.session import TURN_LIMITS_KEY, GoalStatus

logger = logging.getLogger(__name__)

OWNER_LEFT_STATUS = "paused: its owner was removed"
_OWNER_LEFT = "The mission's owner was removed from the organization."


class RemovalRefused(Exception):
    """Why the person cannot be removed, with the HTTP status that says so."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


@dataclass(frozen=True)
class Removal:
    user_id: str
    email: str
    role: str
    # How many of each were revoked.
    revoked: dict[str, int]
    # The names of the guest API tokens they had made for others, which stopped working.
    guest_tokens: list[str]
    paused_missions: list[str]
    runners: list[str]
    stopped_sessions: list[str] = field(default_factory=list)
    # What could not be stopped now; removing the person again tries again.
    still_working: list[str] = field(default_factory=list)


async def lock_members(session: AsyncSession, org_id: str) -> None:
    """Changes of who administers an organization go one at a time: two owners removing (or
    demoting) each other at once would each still count the other."""
    await session.execute(
        select(OrganizationModel.id)
        .where(OrganizationModel.id == org_id)
        .with_for_update(key_share=True)
    )


async def require_leadership_without(
    session: AsyncSession, org_id: str, role: str, *, still_admin: bool = False
) -> None:
    """An organization keeps an owner, once it has one, and an administrator: refused when the
    person losing ``role`` (to be an administrator, ``still_admin``) is the last."""
    if role == OWNER and await admin_count(session, org_id, (OWNER,)) <= 1:
        raise RemovalRefused(409, "Cannot remove the last owner of the organization.")
    if role in (OWNER, ADMIN) and not still_admin and await admin_count(session, org_id) <= 1:
        raise RemovalRefused(409, "Cannot remove the last administrator of the organization.")


def _is_person(user_id: str) -> bool:
    return guest_platform(user_id) is None and not user_id.startswith(
        (GUEST_ID_PREFIX, SERVICE_MEMBER_PREFIX)
    )


async def _count(session: AsyncSession, statement: Any) -> int:
    return cast(CursorResult[Any], await session.execute(statement)).rowcount


async def _end_membership(
    session: AsyncSession, org_id: str, person: UserModel, by: str, roles: list[str]
) -> str:
    """Take the membership away, under the organization's lock; the role they held."""
    role = await role_in(session, person.id, org_id)
    if role is None:
        former = await session.get(FormerMemberModel, (org_id, person.id))
        if former is None:
            raise RemovalRefused(404, "User not found in this organization")
        if former.removed_by == SCIM_ACTOR and by != SCIM_ACTOR:
            # An administrator's removal now, which the provider does not undo.
            if not await may_act_on(session, org_id, roles, former.role):
                raise RemovalRefused(403, "Only an owner can remove an owner")
            former.removed_by = by
        return former.role
    # A member from before memberships has only their home organization: counted like the others.
    membership = await ensure_membership(session, person.id, org_id, role)
    if not await may_act_on(session, org_id, roles, role):
        raise RemovalRefused(403, "Only an owner can remove an owner")
    await require_leadership_without(session, org_id, role)
    await session.delete(membership)
    session.add(
        FormerMemberModel(
            org_id=org_id, user_id=person.id, role=role, removed_by=by, removed_at=int(time.time())
        )
    )
    await session.flush()
    return role


async def _revoke_guest_tokens(session: AsyncSession, org_id: str, user_id: str) -> list[str]:
    """Delete the guest tokens the person made: they know those secrets too."""
    maker = UserModel.settings[TOKEN_GUEST_KEY]["created_by"].as_string()
    made = select(UserModel.id).where(UserModel.id.startswith(GUEST_ID_PREFIX), maker == user_id)
    deleted = await session.scalars(
        delete(ApiTokenModel)
        .where(ApiTokenModel.org_id == org_id, ApiTokenModel.user_id.in_(made))
        .returning(ApiTokenModel.name)
    )
    return sorted(deleted)


async def revoke_scim_tokens(session: AsyncSession, org_id: str, user_id: str) -> int:
    """Delete the provisioning tokens of who is no longer an owner: they know the secrets, which
    remove anyone and, where a group gives it, make an owner. How many."""
    made = delete(ScimTokenModel).where(
        ScimTokenModel.org_id == org_id, ScimTokenModel.created_by == user_id
    )
    return await _count(session, made)


async def _revoke(session: AsyncSession, org_id: str, person: UserModel) -> dict[str, int]:
    """Delete every key and token of the person in this organization; how many of each."""
    who = person.id

    def owned(model: Any, column: Any) -> Any:
        return delete(model).where(model.org_id == org_id, column == who)

    revoked = {
        "api_tokens": owned(ApiTokenModel, ApiTokenModel.user_id),
        "connected_accounts": owned(UserCredentialModel, UserCredentialModel.user_id),
        "model_keys": owned(ProviderCredentialModel, ProviderCredentialModel.owner_user_id).where(
            ProviderCredentialModel.owner_kind == "member"
        ),
        "mcp_accounts": owned(McpMemberTokenModel, McpMemberTokenModel.user_id),
        "chat_accounts": owned(ChatLinkModel, ChatLinkModel.member_id),
        "teams": owned(TeamMembershipModel, TeamMembershipModel.user_id),
        "agent_grants": owned(AgentGrantModel, AgentGrantModel.principal_id).where(
            AgentGrantModel.principal_kind == "member"
        ),
        "invitations": delete(OrgInviteModel).where(
            OrgInviteModel.org_id == org_id,
            OrgInviteModel.accepted_at.is_(None),
            or_(OrgInviteModel.email == person.email.lower(), OrgInviteModel.created_by == who),
        ),
    }
    counts = {name: await _count(session, statement) for name, statement in revoked.items()}
    counts["scim_tokens"] = await revoke_scim_tokens(session, org_id, who)
    await session.execute(owned(ChatLinkCodeModel, ChatLinkCodeModel.member_id))
    await session.execute(owned(ApprovalRuleModel, ApprovalRuleModel.user_id))
    await session.execute(
        update(McpServerEntityModel)
        .where(
            McpServerEntityModel.org_id == org_id,
            McpServerEntityModel.scope == "user",
            McpServerEntityModel.user_id == who,
        )
        .values(encrypted_auth={})
    )
    return counts


async def _pause_missions(
    session: AsyncSession, org_id: str, user_id: str
) -> tuple[list[str], list[str]]:
    """Pause their personal missions, and change the secrets that start them from outside, which
    they know: whoever takes a mission over makes a new one. ``(all of them, those paused)``."""
    missions = await session.scalars(
        select(MissionModel)
        .where(
            MissionModel.org_id == org_id,
            MissionModel.scope == "user",
            MissionModel.user_id == user_id,
        )
        .with_for_update()
    )
    every, paused = [], []
    for mission in missions:
        every.append(mission.id)
        kept = dict(mission.secrets or {})
        for which in SECRET_OF_MODE.values():
            if which in kept:
                kept[which] = new_secret(which)[0]
        mission.secrets = kept
        if mission.enabled:
            mission.enabled, mission.next_run_at = False, None
            mission.last_status = OWNER_LEFT_STATUS
            paused.append(mission.id)
    return every, paused


async def _end_access(
    db_mgr: Any,
    org_id: str,
    user_id: str,
    *,
    by: str,
    roles: list[str],
    first: Callable[[AsyncSession], Awaitable[None]] | None,
) -> tuple[Removal, list[str]]:
    """The one transaction; what it did, and their personal missions."""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await lock_members(session, org_id)
        if await was_removed(session, by, org_id):
            raise RemovalRefused(403, str(AccessEnded()))
        person = await session.get(UserModel, user_id, with_for_update=True)
        if person is None or not _is_person(user_id):
            raise RemovalRefused(404, "User not found in this organization")
        if first is not None:
            await first(session)
        role = await _end_membership(session, org_id, person, by, roles)
        revoked = await _revoke(session, org_id, person)
        runners = await session.scalars(
            update(HarnessRunnerModel)
            .where(
                HarnessRunnerModel.org_id == org_id,
                HarnessRunnerModel.user_id == user_id,
                HarnessRunnerModel.revoked_at.is_(None),
            )
            .values(revoked_at=int(time.time()))
            .returning(HarnessRunnerModel.id)
        )
        missions, paused = await _pause_missions(session, org_id, user_id)
        removal = Removal(
            user_id=user_id,
            email=person.email,
            role=role,
            revoked=revoked,
            guest_tokens=await _revoke_guest_tokens(session, org_id, user_id),
            paused_missions=paused,
            runners=list(runners),
        )
        person.session_version += 1
    invalidate_role(user_id)
    return removal, missions


async def _cancel_goals(db_mgr: Any, org_id: str, user_id: str) -> None:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await session.execute(
            update(SessionGoalModel)
            .where(
                SessionGoalModel.org_id == org_id,
                SessionGoalModel.status == GoalStatus.ACTIVE.value,
                SessionGoalModel.session_id.in_(
                    select(SessionModel.id).where(SessionModel.user_id == user_id)
                ),
            )
            .values(status=GoalStatus.CANCELLED.value, updated_at=int(time.time()))
        )


async def _working_sessions(db_mgr: Any, org_id: str, user_id: str) -> list[str]:
    """The sessions where something works for the person, or would start again: their own, and
    those of others where their message is being answered."""
    asked_last = SessionModel.metadata_json[TURN_LIMITS_KEY]["last"].as_string() == user_id

    def waiting_in(model: Any, status: Any) -> Any:
        return SessionModel.id.in_(select(model.session_id).where(model.org_id == org_id, status))

    async with db_mgr.session(tenant_org_id=org_id) as session:
        busy = or_(
            SessionModel.is_processing,
            waiting_in(SessionWaitModel, SessionWaitModel.status == "waiting"),
            waiting_in(
                SessionQueuedMessageModel,
                SessionQueuedMessageModel.status.in_(("pending", "accepted")),
            ),
        )
        found = await session.scalars(
            select(SessionModel.id).where(
                SessionModel.org_id == org_id,
                or_(
                    and_(SessionModel.user_id == user_id, busy),
                    and_(SessionModel.is_processing, asked_last),
                ),
            )
        )
        return list(found)


async def _withdraw_messages(db_mgr: Any, org_id: str, user_id: str) -> None:
    """Withdraw what they wrote in other people's sessions and no turn has taken yet."""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        found = await session.execute(
            select(SessionQueuedMessageModel.session_id, SessionQueuedMessageModel.id).where(
                SessionQueuedMessageModel.org_id == org_id,
                SessionQueuedMessageModel.author_user_id == user_id,
                SessionQueuedMessageModel.status == "pending",
            )
        )
        held = [(str(session_id), str(message_id)) for session_id, message_id in found]
    for session_id, message_id in held:
        await QueuedMessageStore(db_mgr).cancel(org_id, session_id, message_id)


async def _stop_work(
    app: FastAPI, org_id: str, user_id: str, missions: list[str]
) -> tuple[list[str], list[str]]:
    """End the runs and turns under way; ``(stopped sessions, what could not be stopped)``."""
    db_mgr = app.state.db_manager
    failed: list[str] = []

    async def attempt(what: str, work: Any) -> bool:
        try:
            await work()
        except Exception:
            logger.warning("Could not stop %s of a removed member", what, exc_info=True)
            failed.append(what)
            return False
        return True

    async def end_runs(mission_id: str) -> None:
        mission = await mission_store(app).get(org_id, mission_id)
        if mission is None:
            return
        waiting = await DelayedRunStore(db_mgr).of_mission(org_id, mission_id)
        for run_id in [
            *(run.id for run in waiting),
            *await RunStore(db_mgr).open_of(org_id, mission_id),
        ]:
            await cancel_run(app, mission, run_id, _OWNER_LEFT)
            # The mission says why it is paused, not how its last run ended.
            await mission_store(app).block(org_id, mission_id, OWNER_LEFT_STATUS)

    async def end_session(session_id: str) -> None:
        await stop_session(app, org_id, session_id)
        await cancel_running_subagents(app.state, org_id, session_id)

    for mission_id in missions:
        await attempt(f"mission {mission_id}", partial(end_runs, mission_id))
    await attempt("goals", partial(_cancel_goals, db_mgr, org_id, user_id))
    await attempt("queued messages", partial(_withdraw_messages, db_mgr, org_id, user_id))
    stopped = [
        session_id
        for session_id in await _working_sessions(db_mgr, org_id, user_id)
        if await attempt(f"session {session_id}", partial(end_session, session_id))
    ]
    return stopped, failed


async def remove_member(
    app: FastAPI,
    org_id: str,
    user_id: str,
    *,
    by: str,
    roles: list[str],
    first: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> Removal:
    """End the person's access to ``org_id``; again for one who was removed, to stop what a
    failure left running. ``roles`` are those of the administrator ``by`` who asks. ``first`` is
    done in the same transaction, before anything of theirs goes."""
    if user_id == by:
        raise RemovalRefused(409, "Ask another administrator to remove you.")
    removal, missions = await _end_access(
        app.state.db_manager, org_id, user_id, by=by, roles=roles, first=first
    )
    token = current_tenant_org_id.set(org_id)
    try:
        for runner_id in removal.runners:
            await RUNNER_HUB.remove_everywhere(runner_id, getattr(app.state, "event_bus", None))
        stopped, failed = await _stop_work(app, org_id, user_id, missions)
    finally:
        current_tenant_org_id.reset(token)
    removal.stopped_sessions.extend(stopped)
    removal.still_working.extend(failed)
    return removal
