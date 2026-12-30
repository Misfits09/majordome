"""Long-term-memory inspection API.

The cockpit memory inspector needs to *view* what the agent has deliberately stored and
*forget* an entry. Memory is a durability feature, so without PostgreSQL there is nothing
to inspect: the route returns 503 rather than an empty 200 that would read as "no memories".
Reads and deletes are tenant-scoped by the service, which opens its session under the RLS
context, so one organisation can never see or delete another's memories. An organization memory
an agent wrote waits here until an administrator approves or rejects it.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity, _require_admin
from api.auth.roles import can_write, is_admin
from api.db.session import DatabaseSessionManager
from api.services.audit import AuditService
from api.services.memory import (
    MEMORY_SCOPES,
    PENDING,
    MemoryRecord,
    MemoryService,
    OrganizationMemoryKept,
    may_forget,
)

router = APIRouter(prefix="/v1", tags=["Memory"])


class MemoryResponse(BaseModel):
    """One durable memory the agent wrote, as shown in the cockpit inspector."""

    memory_id: str = Field(..., description="Memory identifier")
    scope: str = Field(..., description="'user', 'org' or 'session'")
    kind: str = Field(..., description="'fact', 'preference', 'decision' or 'convention'")
    content: str = Field(..., description="The remembered statement")
    confidence: float = Field(..., description="Writer-assigned confidence, 0..1")
    source_session_id: str | None = Field(
        default=None, description="Session the memory was learned in, when known"
    )
    created_at: int = Field(..., description="Creation time, epoch seconds")
    last_used_at: int | None = Field(
        default=None, description="Last recall time, epoch seconds (drives decay ranking)"
    )
    replaced_content: str | None = Field(
        default=None,
        description="The text this memory replaced, or would replace once approved",
    )
    can_forget: bool = Field(
        default=True,
        description="Whether the caller may remove it: an organization memory is removed by "
        "its author or an administrator",
    )


class MemoryListResponse(BaseModel):
    """A user's visible memories, newest first, and the proposals awaiting approval."""

    memories: list[MemoryResponse] = Field(default_factory=list, description="Visible memories")
    total: int = Field(..., description="Number of memories returned")
    pending: list[MemoryResponse] = Field(
        default_factory=list,
        description="Organization memories nobody recalls until approved: every one for an "
        "administrator, else the caller's own",
    )
    can_approve: bool = Field(default=False, description="Whether the caller may approve them")


class ForgetResponse(BaseModel):
    """Confirmation that a memory was removed."""

    forgotten: bool = Field(..., description="True once the memory no longer exists")
    memory_id: str = Field(..., description="Memory identifier that was forgotten")


def _to_response(record: MemoryRecord, user_id: str, roles: list[str]) -> MemoryResponse:
    return MemoryResponse(
        can_forget=can_write(roles) and may_forget(record, user_id, approver=is_admin(roles)),
        memory_id=record.id,
        scope=record.scope,
        kind=record.kind,
        content=record.content,
        confidence=record.confidence,
        source_session_id=record.source_session_id,
        created_at=record.created_at,
        last_used_at=record.last_used_at,
        replaced_content=record.replaced_content,
    )


def _require_service(request: Request) -> MemoryService:
    db_manager: DatabaseSessionManager | None = getattr(request.app.state, "db_manager", None)
    if db_manager is None:
        # Memory rows are durable; an empty 200 without a database would be misleading.
        raise HTTPException(
            status_code=503,
            detail="Long-term memory requires the PostgreSQL-backed session store",
        )
    return MemoryService(db_manager)


@router.get("/memories", response_model=MemoryListResponse)
async def list_memories(
    request: Request,
    scope: str | None = Query(default=None, description="Optional scope filter"),
    limit: int = Query(default=50, ge=1, le=200, description="Maximum memories to return"),
) -> MemoryListResponse:
    """List the caller's visible long-term memories for the cockpit inspector."""
    if scope is not None and scope not in MEMORY_SCOPES:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown scope '{scope}'. Expected one of: {', '.join(MEMORY_SCOPES)}.",
        )
    org_id, user_id, roles = _get_request_identity(request)
    service = _require_service(request)
    records = await service.list_memories(org_id=org_id, user_id=user_id, scope=scope, limit=limit)
    admin = is_admin(roles)
    pending = (
        await service.list_pending(org_id, None if admin else user_id)
        if scope in (None, "org")
        else []
    )
    return MemoryListResponse(
        memories=[_to_response(record, user_id, roles) for record in records],
        total=len(records),
        pending=[_to_response(record, user_id, roles) for record in pending],
        can_approve=admin,
    )


@router.post("/memories/{memory_id}/approve", response_model=MemoryResponse)
async def approve_memory(memory_id: str, request: Request) -> MemoryResponse:
    """Approve a proposed organization memory (administrators): everyone's agents may then
    recall it. It takes the place of the memory it replaces, whose text it keeps."""
    org_id, user_id, roles = _require_admin(request)
    record = await _require_service(request).approve(org_id=org_id, memory_id=memory_id)
    if record is None:
        raise HTTPException(status_code=404, detail="No memory awaits approval under this id")
    await AuditService(getattr(request.app.state, "db_manager", None)).record(
        "approval_decision",
        org_id=org_id,
        actor_user_id=user_id,
        session_id=record.source_session_id,
        approved_by=user_id,
        result_summary=(
            "organization memory replaced" if record.replaces_id else "organization memory approved"
        ),
        # Who wrote it and which memory it took the place of; never the text.
        metadata={
            "memory_id": record.id,
            "author": record.user_id,
            **({"replaced_memory_id": record.replaces_id} if record.replaces_id else {}),
        },
    )
    return _to_response(record, user_id, roles)


@router.delete("/memories/{memory_id}", response_model=ForgetResponse)
async def forget_memory(memory_id: str, request: Request) -> ForgetResponse:
    """Delete one memory the caller can see (the inspector's "forget" action), or reject a
    pending one. A pending or an organization memory is its author's or an administrator's to
    remove."""
    org_id, user_id, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: viewers cannot forget memories",
        )
    service = _require_service(request)
    record = await service.visible(org_id=org_id, user_id=user_id, memory_id=memory_id)
    try:
        forgotten = record is not None and await service.forget(
            org_id=org_id, user_id=user_id, memory_id=memory_id, approver=is_admin(roles)
        )
    except OrganizationMemoryKept as err:
        raise HTTPException(
            status_code=403,
            detail="Only its author or an administrator removes an organization memory",
        ) from err
    if record is None or not forgotten:
        raise HTTPException(status_code=404, detail="Memory not found")
    if record.scope == "org":
        await AuditService(getattr(request.app.state, "db_manager", None)).record(
            "memory.deleted",
            org_id=org_id,
            actor_user_id=user_id,
            session_id=record.source_session_id,
            result_summary=(
                "organization memory rejected"
                if record.status == PENDING
                else "organization memory removed"
            ),
            metadata={"memory_id": memory_id, "author": record.user_id},
        )
    return ForgetResponse(forgotten=True, memory_id=memory_id)
