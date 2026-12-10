"""Slack account linking and workspace binding.

* **Workspace binding** maps a Slack workspace (team) to the organization that owns it, so
  Slack events are processed under the right tenant and policy instead of ``default_org``.
* **Account pairing** links a Slack user to a Majordome member. The Slack side only ever
  *starts* the flow (a bot's ``pair`` command issues a one-time code); the link is completed by the
  member from their authenticated Majordome session, so typing someone's e-mail address in
  Slack can never claim their account.
* **Guests** own what Slack users who are not linked start: one read-only member per Slack
  user (``slack:<team>:<user>``) and one per workspace for shared channel threads
  (``slack:<team>``). They are created only here, never by the generic tenant provisioning,
  and cannot sign in. When the Slack user pairs, their guest's sessions move to the member.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from api.db.models import SessionModel, SlackPairingCodeModel, SlackWorkspaceModel, UserModel
from api.services.memberships import belongs_to, role_in

PAIRING_CODE_TTL_SECONDS = 600
# A code is revoked when the same Slack user asks for another one, so the cooldown is what keeps
# a member who opens someone's session from flooding that person's direct messages.
PAIRING_REQUEST_COOLDOWN_SECONDS = 60
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I lookalikes
_MAX_OUTSTANDING_CODES = 10_000


@dataclass(frozen=True)
class _PendingPairing:
    slack_user_id: str
    team_id: str
    expires_at: float


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


class PairingCodes:
    """Single-use, short-lived pairing codes.

    With a database they are shared by every replica (only a hash is stored); without one
    (development) they live in this process.
    """

    def __init__(
        self,
        db_mgr: Any = None,
        ttl_seconds: int = PAIRING_CODE_TTL_SECONDS,
        clock: Any = time.time,
    ) -> None:
        self._db = db_mgr if _has_database(db_mgr) else None
        self._ttl = ttl_seconds
        self._clock = clock
        self._pending: dict[str, _PendingPairing] = {}

    def _purge_memory(self) -> None:
        now = self._clock()
        for code in [c for c, p in self._pending.items() if p.expires_at <= now]:
            del self._pending[code]
        while len(self._pending) > _MAX_OUTSTANDING_CODES:
            self._pending.pop(next(iter(self._pending)))

    async def begin(self, slack_user_id: str, team_id: str) -> str:
        """Issue a code for ``slack_user_id`` (any earlier code of that user is revoked)."""
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        expires_at = self._clock() + self._ttl
        if self._db is None:
            self._purge_memory()
            for old in [c for c, p in self._pending.items() if p.slack_user_id == slack_user_id]:
                del self._pending[old]
            self._pending[code] = _PendingPairing(slack_user_id, team_id, expires_at)
            return code
        async with self._db.session() as session:
            await session.execute(
                delete(SlackPairingCodeModel).where(
                    (SlackPairingCodeModel.slack_user_id == slack_user_id)
                    | (SlackPairingCodeModel.expires_at <= int(self._clock()))
                )
            )
            session.add(
                SlackPairingCodeModel(
                    code_hash=_hash(code),
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    expires_at=int(expires_at),
                )
            )
        return code

    async def complete(self, code: str) -> tuple[str, str] | None:
        """Consume ``code`` and return ``(slack_user_id, team_id)``, or ``None`` if invalid."""
        if self._db is None:
            self._purge_memory()
            pending = self._pending.pop(code.strip().upper(), None)
            return (pending.slack_user_id, pending.team_id) if pending is not None else None
        async with self._db.session() as session:
            # DELETE ... RETURNING makes consumption atomic: two replicas racing on one code
            # cannot both win it.
            row = (
                await session.execute(
                    delete(SlackPairingCodeModel)
                    .where(
                        SlackPairingCodeModel.code_hash == _hash(code),
                        SlackPairingCodeModel.expires_at > int(self._clock()),
                    )
                    .returning(SlackPairingCodeModel.slack_user_id, SlackPairingCodeModel.team_id)
                )
            ).first()
        return (str(row[0]), str(row[1])) if row is not None else None

    async def peek(self, code: str) -> tuple[str, str] | None:
        """The ``(slack_user_id, team_id)`` a live code belongs to, without consuming it."""
        if self._db is None:
            self._purge_memory()
            pending = self._pending.get(code.strip().upper())
            return (pending.slack_user_id, pending.team_id) if pending is not None else None
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(
                        SlackPairingCodeModel.slack_user_id, SlackPairingCodeModel.team_id
                    ).where(
                        SlackPairingCodeModel.code_hash == _hash(code),
                        SlackPairingCodeModel.expires_at > int(self._clock()),
                    )
                )
            ).first()
        return (str(row[0]), str(row[1])) if row is not None else None

    async def issued_recently(self, slack_user_id: str) -> bool:
        """Whether a code was issued to this Slack user within the request cooldown."""
        newest_allowed = self._clock() + self._ttl - PAIRING_REQUEST_COOLDOWN_SECONDS
        if self._db is None:
            self._purge_memory()
            return any(
                p.slack_user_id == slack_user_id and p.expires_at > newest_allowed
                for p in self._pending.values()
            )
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(SlackPairingCodeModel.code_hash).where(
                        SlackPairingCodeModel.slack_user_id == slack_user_id,
                        SlackPairingCodeModel.expires_at > int(newest_allowed),
                    )
                )
            ).first()
        return row is not None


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
        members = (
            (await session.execute(select(UserModel).where(belongs_to(org_id)))).scalars().all()
        )
        for member in members:
            settings = member.settings if isinstance(member.settings, dict) else {}
            if settings.get("slack_user_id") == slack_user_id:
                return member.id, org_id
            if email and member.email.lower() == email.lower():
                return member.id, org_id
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


async def ensure_chat_guest(
    db_mgr: Any, org_id: str, platform: str, tenant_id: str, user_id: str, name: str
) -> str:
    """The guest member behind a Teams or Mattermost user, created on first contact: a
    ``viewer`` with no password and no credentials, like a Slack guest."""
    guest_id = f"{platform}:{tenant_id or 'default'}:{user_id}"[:64]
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


def pairing_link(base_url: str, code: str, session_id: str | None = None) -> str:
    """The page where a signed-in member confirms a pairing code; ``session_id`` is opened after."""
    link = f"{base_url.rstrip('/')}/link-slack?code={code}"
    return f"{link}&session={quote(session_id, safe='')}" if session_id else link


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
