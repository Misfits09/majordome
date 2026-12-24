"""Who a turn reads Slack as, from who can see its session (``SlackAccess``).

A session only its owner sees reads as the owner's connected Slack account: Slack then shows the
agent exactly what that person may see. A session others see (a team's or the organization's
mission, a session shared with people, teams or a link) must not show them what only one person
may read, so it reads through the bot: public channels and the channels its mission is bound to.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from api.services.missions import is_service_member
from api.services.sharing import public_link_of
from specifications.interfaces.agent import SlackAccess
from specifications.interfaces.session import (
    SLACK_BINDINGS_KEY,
    SessionRecord,
    SessionSource,
    is_shared_mission_run,
    restriction_of,
    shared_teams_of,
)


def _only_owner_sees(session: SessionRecord, metadata: dict[str, Any], requester: str) -> bool:
    owner = session.tenant_user_id
    return not (
        requester != owner
        or is_service_member(owner)
        or is_shared_mission_run(metadata)
        or restriction_of(metadata) is not None
        or session.is_shared
        or session.collaborators
        or metadata.get("collaborators")
        or shared_teams_of(metadata)
        or public_link_of(session) is not None
    )


def slack_access_for(session: SessionRecord, requester_id: str) -> SlackAccess:
    """The turn's Slack access, decided when the turn starts."""
    metadata = session.metadata if isinstance(session.metadata, dict) else {}
    if session.source == SessionSource.SLACK:
        return SlackAccess(mode="thread")
    raw = metadata.get(SLACK_BINDINGS_KEY)
    bound = (
        [b for b in raw if isinstance(b, dict) and b.get("channel")]
        if isinstance(raw, list)
        else []
    )
    access = SlackAccess(
        mode="shared",
        bound_channels=frozenset(str(b["channel"]) for b in bound),
        confined=any(b.get("private") for b in bound),
        bot_id=next((str(b.get("bot_id") or "") for b in bound), ""),
    )
    if _only_owner_sees(session, metadata, requester_id or session.tenant_user_id):
        return replace(access, mode="member", member_id=session.tenant_user_id)
    return access
