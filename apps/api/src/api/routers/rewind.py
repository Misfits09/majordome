"""Taking a session back to an earlier turn (rewind, *Edit and resend* and *Regenerate*)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import session_for_caller
from api.routers.sessions_list import (
    SessionListItem,
    _publish_session_updated,
    session_list_item,
)
from api.services.metrics import SessionWriteLocks
from api.services.session_rewind import SandboxNotRunning, restore_files, rewind_conversation
from api.services.session_support import user_turns_in

router = APIRouter(prefix="/v1", tags=["Sessions"])


class RewindSessionRequest(BaseModel):
    """Payload for rewinding a session to an earlier turn."""

    target_turn: int = Field(
        ...,
        ge=1,
        description="The turn index (1-indexed user turn) to rewind back to.",
    )
    expected_turns: int | None = Field(
        default=None,
        ge=1,
        description="How many turns the conversation had when the person decided. When it has "
        "another number by now (someone else went on, or back), nothing is changed.",
    )
    restore_files: bool = Field(
        default=False,
        description="Also put each repository's files back as they were after that turn. Their "
        "current state is saved as a checkpoint first, and branches never move. Needs a running "
        "sandbox.",
    )


class RestoredRepository(BaseModel):
    repository: str = Field(
        ..., description="The repository's folder; `/workspace` when there is no repository"
    )
    restored: bool = Field(..., description="Whether its files were put back")
    detail: str = Field(..., description="What was done, or why its files were left as they are")
    checkpoint: str = Field(default="", description="The checkpoint its files come from")
    saved_as: str = Field(default="", description="The checkpoint holding the state before")


class RewoundSession(SessionListItem):
    """The session after the rewind, and what became of its files."""

    files: list[RestoredRepository] = Field(
        default_factory=list,
        description="What became of the files, when they were asked for: one entry per repository, "
        "or one for the workspace when it holds none",
    )


@asynccontextmanager
async def between_turns(state: Any, session_id: str) -> AsyncIterator[None]:
    """Keep every replica from starting a turn meanwhile; 409 while one runs."""
    locks: SessionWriteLocks | None = getattr(state, "session_write_locks", None)
    if locks is None:
        yield
        return
    async with locks.lock_if_free(session_id) as free:
        if not free:
            raise HTTPException(
                status_code=409,
                detail="A turn is running in this session. Stop it, or wait for it to end, first.",
            )
        yield


@router.post("/sessions/{session_id}/rewind", response_model=RewoundSession)
async def rewind_session(
    session_id: str, req: RewindSessionRequest, request: Request
) -> RewoundSession:
    """Remove every turn after ``target_turn`` from the conversation. Files, branches and
    artifacts stay as they are, unless ``restore_files`` asks for the files too."""
    state = request.app.state
    await session_for_caller(request, session_id, write=True)
    async with between_turns(state, session_id):
        # Read again: a turn may have ended between the check above and the lock.
        record, _ = await session_for_caller(request, session_id, write=True, include_history=True)
        turns = user_turns_in(record.conversation_history)
        if req.expected_turns is not None and req.expected_turns != turns:
            raise HTTPException(
                status_code=409,
                detail=f"The conversation has changed: it now has {turns} turn(s). Nothing was "
                "removed. Read it again before you go back.",
            )
        files = []
        if req.restore_files:
            try:
                driver = getattr(state, "sandbox_driver", None)
                files = await restore_files(driver, record, req.target_turn)
            except SandboxNotRunning as err:
                raise HTTPException(
                    status_code=409,
                    detail="The files cannot be restored: the sandbox is not running. Nothing was "
                    "changed. Rewind the conversation only, or start the sandbox first.",
                ) from err
        updated = await rewind_conversation(state, record, req.target_turn)
        if updated is None:
            raise HTTPException(status_code=404, detail="Session not found")
        await _publish_session_updated(request, updated)
    return RewoundSession(
        **session_list_item(updated, whole=True).model_dump(),
        files=[RestoredRepository(**vars(outcome)) for outcome in files],
    )
