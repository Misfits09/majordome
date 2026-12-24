"""Identity and session-access helpers shared by every router."""

import logging

from fastapi import (
    HTTPException,
    Request,
)

from api.auth.context import caller_admin_teams, caller_teams
from api.auth.identity import resolve_identity
from api.auth.roles import can_write, is_admin
from specifications.interfaces.session import (
    SessionRecord,
    owning_team_of,
    shared_teams_of,
)

logger = logging.getLogger(__name__)


def _get_request_identity(request: Request) -> tuple[str, str, list[str]]:
    """Extract (org_id, user_id, roles) from the single identity resolver, or raise 401."""
    ctx = resolve_identity(request)
    if ctx is None:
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
) -> None:
    """Enforce role permissions and user-specific isolation with sharing access."""
    if administers_session(record, user_id, roles):
        return
    if not can_write(roles) and require_write:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: viewers cannot perform write actions on session",
        )
    is_owner = record.tenant_user_id == user_id
    is_shared = getattr(record, "is_shared", False) or bool(
        isinstance(record.metadata, dict) and record.metadata.get("is_shared", False)
    )
    collabs = getattr(record, "collaborators", []) or (
        record.metadata.get("collaborators", []) if isinstance(record.metadata, dict) else []
    )
    is_collab = user_id in collabs
    if is_owner or is_shared or is_collab:
        return
    # Shared with a team: its members, for as long as they are in it (bound per request).
    if set(shared_teams_of(record.metadata)) & caller_teams(user_id):
        return
    # A chat thread's session (a public Slack thread): every member of the organization may read
    # it from its link, but it joins their list, and they may write in it, only once they take
    # part in the thread (they are then a collaborator).
    if has_link_access(record) and not require_write:
        return
    raise HTTPException(
        status_code=403,
        detail="Forbidden: You do not have permission to access this session",
    )


async def session_for_caller(
    request: Request, session_id: str, *, write: bool = False
) -> tuple[SessionRecord, str]:
    """The session and the caller's id: 404 when the caller's organization has no such session,
    403 when they may not read it (or, with ``write``, work in it)."""
    org_id, user_id, roles = _get_request_identity(request)
    record = await request.app.state.session_store.get_session(session_id, tenant_org_id=org_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Session not found")
    _check_session_access(record, user_id, roles, require_write=write)
    return record, user_id


LINK_ACCESS_KEY = "link_access"


def has_link_access(record: SessionRecord) -> bool:
    return isinstance(record.metadata, dict) and bool(record.metadata.get(LINK_ACCESS_KEY))
