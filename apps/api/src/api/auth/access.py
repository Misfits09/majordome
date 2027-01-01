"""Identity and session-access helpers shared by every router."""

import logging
import os

from fastapi import (
    HTTPException,
    Request,
)

from api.auth.context import caller_admin_teams, caller_teams
from api.auth.identity import resolve_identity
from api.auth.roles import can_write, is_admin
from api.services.guest_ids import is_guest_id
from specifications.interfaces.session import (
    PUBLIC_THREAD_KEY,
    SessionRecord,
    owning_team_of,
    restriction_of,
    shared_teams_of,
)

logger = logging.getLogger(__name__)


def _get_request_identity(request: Request) -> tuple[str, str, list[str]]:
    """Extract (org_id, user_id, roles) from the single identity resolver, or raise 401."""
    ctx = resolve_identity(request)
    # Nobody without a role is a member: a session shared with the organization is not theirs.
    if ctx is None or not ctx.roles:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return ctx.org_id, ctx.user_id, list(ctx.roles)


def _require_admin(request: Request) -> tuple[str, str, list[str]]:
    """Identity of a caller holding the ``admin`` or ``owner`` role, else 403."""
    org_id, user_id, roles = _get_request_identity(request)
    if not is_admin(roles):
        raise HTTPException(status_code=403, detail="Forbidden: Admin or owner role required")
    return org_id, user_id, roles


def administered_teams(user_id: str, roles: list[str]) -> frozenset[str]:
    """The teams the caller administers. A viewer (read-only role) administers none."""
    return caller_admin_teams(user_id) if can_write(roles) else frozenset()


def administers_session(record: SessionRecord, user_id: str, roles: list[str]) -> bool:
    """Whether the caller has an administrator's rights on the session: the organization's
    administrators on any, a team's on those its missions run."""
    return is_admin(roles) or owning_team_of(record.metadata) in administered_teams(user_id, roles)


def owns_or_administers_session(record: SessionRecord, user_id: str, roles: list[str]) -> bool:
    """Who may share, delete and change the supervision of a session."""
    return record.tenant_user_id == user_id or administers_session(record, user_id, roles)


def _check_session_access(
    record: SessionRecord,
    user_id: str,
    roles: list[str],
    require_write: bool = False,
    steers: bool = True,
) -> None:
    """Enforce role permissions and user-specific isolation with sharing access. ``steers``: the
    write tells the agent something or changes what it works on (stopping it does not)."""
    restriction = restriction_of(record.metadata)
    if restriction is not None and restriction.running and require_write and steers:
        _check_session_access(record, user_id, roles)
        raise HTTPException(
            status_code=403,
            detail="Forbidden: this run works with its caller's credentials, so nobody steers it "
            "until it ends (it can be cancelled)",
        )
    if administers_session(record, user_id, roles):
        return
    if not can_write(roles) and require_write:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: viewers cannot perform write actions on session",
        )
    is_owner = record.tenant_user_id == user_id
    collabs = getattr(record, "collaborators", []) or (
        record.metadata.get("collaborators", []) if isinstance(record.metadata, dict) else []
    )
    if is_owner or user_id in collabs:
        return
    if not is_guest_id(user_id) and _opened_to_member(record, user_id, require_write):
        return
    raise HTTPException(
        status_code=403,
        detail="Forbidden: You do not have permission to access this session",
    )


def _opened_to_member(record: SessionRecord, user_id: str, require_write: bool) -> bool:
    """Whether a session that neither belongs to nor names a member is open to them."""
    is_shared = getattr(record, "is_shared", False) or bool(
        isinstance(record.metadata, dict) and record.metadata.get("is_shared", False)
    )
    # Shared with a team: its members, for as long as they are in it (bound per request).
    if is_shared or set(shared_teams_of(record.metadata)) & caller_teams(user_id):
        return True
    restriction = restriction_of(record.metadata)
    if restriction is not None and user_id in restriction.readers and not require_write:
        return True
    # A chat thread's session (a public Slack thread): every member of the organization may read
    # it from its link, but it joins their list, and they may write in it, only once they take
    # part in the thread (they are then a collaborator).
    return has_link_access(record) and not require_write


async def session_for_caller(
    request: Request,
    session_id: str,
    *,
    write: bool = False,
    steers: bool = True,
    include_history: bool = False,
) -> tuple[SessionRecord, str]:
    """The session and the caller's id: 404 when the caller's organization has no such session,
    403 when they may not read it (or, with ``write``, work in it). Its conversation is left
    out unless ``include_history`` asks for it: most requests only need to know who may."""
    org_id, user_id, roles = _get_request_identity(request)
    record = await request.app.state.session_store.get_session(
        session_id, tenant_org_id=org_id, include_history=include_history
    )
    # The in-memory store does not hide other organizations' sessions as row-level security does.
    if record is None or record.tenant_org_id != org_id:
        raise HTTPException(status_code=404, detail="Session not found")
    _check_session_access(record, user_id, roles, require_write=write, steers=steers)
    return record, user_id


def require_shareable(record: SessionRecord) -> None:
    """A session that worked with its caller's credentials is never opened to more people."""
    if restriction_of(record.metadata) is not None:
        raise HTTPException(
            status_code=409,
            detail="This run worked with its caller's credentials: its session cannot be shared",
        )


LINK_ACCESS_KEY = "link_access"


# ``threads`` restores the earlier rule: every shared thread is readable from its link, a
# private channel's too.
CHAT_LINK_ACCESS_ENV = "MAJORDOME_CHAT_LINK_ACCESS"


def has_link_access(record: SessionRecord) -> bool:
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    if metadata.get(PUBLIC_THREAD_KEY):
        return True
    every_thread = os.getenv(CHAT_LINK_ACCESS_ENV, "").strip().lower() == "threads"
    return every_thread and bool(metadata.get(LINK_ACCESS_KEY))
