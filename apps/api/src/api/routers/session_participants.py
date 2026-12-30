"""Who wrote in a session, by name: the web app shows each author above their message when
more than one person took part."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import select

from api.auth.session_lookup import session_for_request
from api.db.models import UserModel
from api.turns.limits import guest_platform
from specifications.interfaces.llm import author_of

router = APIRouter(prefix="/v1", tags=["Sessions"])

MAX_PARTICIPANTS = 100


class Participant(BaseModel):
    user_id: str
    name: str
    # The chat platform of a guest (not linked to a member account); None for a member.
    guest_of: str | None = None


class ParticipantList(BaseModel):
    participants: list[Participant]


async def _names(db_mgr: Any, org_id: str, user_ids: list[str]) -> dict[str, str]:
    if db_mgr is None or not getattr(db_mgr, "session_factory", None) or not user_ids:
        return {}
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.execute(
            select(UserModel.id, UserModel.name, UserModel.email).where(UserModel.id.in_(user_ids))
        )
        return {row.id: row.name or row.email for row in rows}


@router.get("/sessions/{session_id}/participants", response_model=ParticipantList)
async def session_participants(session_id: str, request: Request) -> ParticipantList:
    """The authors of the session's messages with their names (a guest's name is its platform's
    placeholder: the web app shows the name the platform gave with each message instead)."""
    caller = await session_for_request(
        request, session_id, require_write=False, include_history=True
    )
    authors = list(
        dict.fromkeys(
            author
            for m in caller.record.conversation_history
            if m.role == "user" and (author := author_of(m, caller.record.tenant_user_id))
        )
    )[:MAX_PARTICIPANTS]
    names = await _names(getattr(request.app.state, "db_manager", None), caller.org_id, authors)
    return ParticipantList(
        participants=[
            Participant(user_id=uid, name=names.get(uid) or uid, guest_of=guest_platform(uid))
            for uid in authors
        ]
    )
