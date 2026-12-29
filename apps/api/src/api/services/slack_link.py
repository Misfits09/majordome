"""Slack account linking and workspace binding.

* **Workspace binding** maps a Slack workspace (team) to the organization that owns it, so
  Slack events are processed under the right tenant and policy instead of ``default_org``.
* **Account linking** records which Slack user a Majordome member is. It is made only by the
  member connecting their Slack account through Slack's OAuth (``slack_connection``), so Slack
  vouches for the identity and typing someone's e-mail address in Slack claims nothing.
* **Guests** own what Slack users who are not linked start: one read-only member per Slack
  user (``slack:<team>:<user>``) and one per workspace for shared channel threads
  (``slack:<team>``). They are created only here, never by the generic tenant provisioning,
  and cannot sign in. When the Slack user pairs, their guest's sessions move to the member.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import func, literal, select, update
from sqlalchemy.dialects.postgresql import insert

from api.auth.roles import can_write
from api.db.models import SessionModel, SlackWorkspaceModel, UserModel
from api.services.memberships import belongs_to, role_in

_memory_workspaces: dict[str, str] = {}


def reset_memory_workspaces() -> None:
    _memory_workspaces.clear()


def _has_database(db_mgr: Any) -> bool:
    return db_mgr is not None and getattr(db_mgr, "session_factory", None) is not None


async def workspace_org(db_mgr: Any, team_id: str) -> str | None:
    """The organization bound to ``team_id``, if any."""
    if not team_id:
        return None
    if not _has_database(db_mgr):
        return _memory_workspaces.get(team_id)
    async with db_mgr.session() as session:
        row = (
            await session.execute(
                select(SlackWorkspaceModel.org_id).where(SlackWorkspaceModel.team_id == team_id)
            )
        ).scalar_one_or_none()
        return str(row) if row is not None else None


async def bind_workspace(db_mgr: Any, team_id: str, org_id: str, bound_by: str) -> None:
    """Bind ``team_id`` to ``org_id``; raises ``ValueError`` if another org already owns it."""
    current = await workspace_org(db_mgr, team_id)
    if current is not None and current != org_id:
        raise ValueError(f"Slack workspace {team_id} is already bound to another organization")
    if not _has_database(db_mgr):
        _memory_workspaces[team_id] = org_id
        return
    async with db_mgr.session() as session:
        if current is None:
            session.add(
                SlackWorkspaceModel(
                    team_id=team_id, org_id=org_id, bound_by=bound_by, created_at=int(time.time())
                )
            )


async def unbind_workspace(db_mgr: Any, team_id: str, org_id: str) -> bool:
    """Remove the binding if ``org_id`` owns it."""
    if await workspace_org(db_mgr, team_id) != org_id:
        return False
    if not _has_database(db_mgr):
        _memory_workspaces.pop(team_id, None)
        return True
    async with db_mgr.session() as session:
        row = await session.get(SlackWorkspaceModel, team_id)
        if row is not None:
            await session.delete(row)
    return True


async def member_may_write(db_mgr: Any, org_id: str, member_id: str) -> bool:
    """Whether the member's role lets them change anything (a viewer only reads). Without a
    database there are no roles."""
    if not _has_database(db_mgr):
        return True
    async with db_mgr.session(tenant_org_id=org_id) as session:
        role = await role_in(session, member_id, org_id)
    return role is not None and can_write([role])


async def find_member(
    db_mgr: Any, slack_user_id: str, org_id: str, email: str | None = None
) -> tuple[str, str] | None:
    """The Majordome member linked to ``slack_user_id`` *inside* ``org_id``.

    Matching by e-mail is only used when the caller explicitly allows it, and never
    crosses organizations: another tenant's member with the same address is not a match.
    """
    if not _has_database(db_mgr):
        return None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        # Written out, not bound: the index ``ix_users_slack_user`` is on this key.
        linked = UserModel.settings.op("->>")(literal("slack_user_id", literal_execute=True))
        # The account they connected comes before an address that happens to match.
        rules = [linked == slack_user_id]
        if email:
            rules.append(func.lower(UserModel.email) == email.lower())
        for rule in rules:
            member = await session.scalar(
                select(UserModel.id).where(rule, belongs_to(org_id)).order_by(UserModel.id).limit(1)
            )
            if member is not None:
                return str(member), org_id
    return None


async def link_member(db_mgr: Any, member_id: str, org_id: str, slack_user_id: str) -> bool:
    """Record ``slack_user_id`` on the member (the confirmed half of the pairing)."""
    if not _has_database(db_mgr):
        return False
    async with db_mgr.session(tenant_org_id=org_id) as session:
        member = await session.get(UserModel, member_id)
        if member is None or await role_in(session, member_id, org_id) is None:
            return False
        updated = dict(member.settings) if isinstance(member.settings, dict) else {}
        updated["slack_user_id"] = slack_user_id
        member.settings = updated
    return True


async def unlink_member(db_mgr: Any, member_id: str, org_id: str) -> bool:
    """Forget which Slack user the member is; their Slack messages then run as a guest."""
    if not _has_database(db_mgr):
        return False
    async with db_mgr.session(tenant_org_id=org_id) as session:
        member = await session.get(UserModel, member_id)
        settings = member.settings if member is not None else None
        if not isinstance(settings, dict) or "slack_user_id" not in settings:
            return False
        member.settings = {k: v for k, v in settings.items() if k != "slack_user_id"}
    return True


GUEST_ROLE = "viewer"
GUEST_SETTINGS_KEY = "slack_guest"


def slack_guest_id(team_id: str, slack_user_id: str | None) -> str:
    """The guest member behind an unlinked Slack user, or behind a workspace's shared threads."""
    team = team_id or "workspace"
    return f"slack:{team}:{slack_user_id}" if slack_user_id else f"slack:{team}"


async def ensure_slack_guest(
    db_mgr: Any, org_id: str, team_id: str, slack_user_id: str | None
) -> str:
    """The guest member for ``slack_user_id`` (or the workspace), created on first contact."""
    guest_id = slack_guest_id(team_id, slack_user_id)
    if not _has_database(db_mgr):
        return guest_id
    name = f"Slack user {slack_user_id}" if slack_user_id else "Slack workspace"
    async with db_mgr.session(tenant_org_id=org_id) as session:
        # Two first messages can arrive together; the second insert is a no-op.
        await session.execute(
            insert(UserModel)
            .values(
                id=guest_id,
                org_id=org_id,
                email=f"{guest_id.replace(':', '.')}@slack-guest.invalid",
                name=name,
                role=GUEST_ROLE,
                settings={GUEST_SETTINGS_KEY: {"team_id": team_id, "slack_user_id": slack_user_id}},
                created_at=int(time.time()),
            )
            .on_conflict_do_nothing(index_elements=[UserModel.id])
        )
    return guest_id


def chat_guest_id(platform: str, tenant_id: str, user_id: str) -> str:
    return f"{platform}:{tenant_id or 'default'}:{user_id}"[:64]


async def ensure_chat_guest(
    db_mgr: Any, org_id: str, platform: str, tenant_id: str, user_id: str, name: str
) -> str:
    """The guest member behind a Teams or Mattermost user, created on first contact: a
    ``viewer`` with no password and no credentials, like a Slack guest."""
    guest_id = chat_guest_id(platform, tenant_id, user_id)
    if not _has_database(db_mgr):
        return guest_id
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await session.execute(
            insert(UserModel)
            .values(
                id=guest_id,
                org_id=org_id,
                email=f"{guest_id.replace(':', '.')}@{platform}-guest.invalid",
                name=f"{name} ({platform.capitalize()})"[:255],
                role=GUEST_ROLE,
                settings={
                    "chat_guest": {"platform": platform, "tenant_id": tenant_id, "user_id": user_id}
                },
                created_at=int(time.time()),
            )
            .on_conflict_do_nothing(index_elements=[UserModel.id])
        )
    return guest_id


async def adopt_guest_sessions(
    db_mgr: Any, org_id: str, team_id: str, slack_user_id: str, member_id: str
) -> int:
    """Give the member the sessions their Slack guest started; returns how many moved."""
    if not _has_database(db_mgr):
        return 0
    guest_id = slack_guest_id(team_id, slack_user_id)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        result = await session.execute(
            update(SessionModel)
            .where(SessionModel.org_id == org_id, SessionModel.user_id == guest_id)
            .values(user_id=member_id)
        )
    return int(getattr(result, "rowcount", 0) or 0)


async def slack_guest_of(db_mgr: Any, org_id: str, member_id: str) -> tuple[str, str] | None:
    """``(team_id, slack_user_id)`` when ``member_id`` is the guest of one Slack user."""
    if not _has_database(db_mgr):
        return None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        member = await session.get(UserModel, member_id)
    settings = member.settings if member is not None and isinstance(member.settings, dict) else {}
    guest = settings.get(GUEST_SETTINGS_KEY)
    if not isinstance(guest, dict) or not guest.get("slack_user_id"):
        return None
    return str(guest.get("team_id") or ""), str(guest["slack_user_id"])


async def linked_slack_user(db_mgr: Any, org_id: str, member_id: str) -> str | None:
    """The Slack user this member is already paired with, if any."""
    if not _has_database(db_mgr):
        return None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        member = await session.get(UserModel, member_id)
    settings = member.settings if member is not None and isinstance(member.settings, dict) else {}
    return str(settings["slack_user_id"]) if settings.get("slack_user_id") else None
