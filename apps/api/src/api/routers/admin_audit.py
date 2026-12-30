"""Admin audit-trail API.

Exposes the durable governance audit log to organisation administrators, newest first,
with keyset pagination. The retention policy that governs how long rows live is returned
alongside the page so an admin can see the window in force without a second call.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from agent_core.argument_redaction import redact_value
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from api.auth.access import _require_admin as require_admin
from api.db.session import DatabaseSessionManager
from api.services.audit import (
    AUDIT_EVENT_TYPES,
    AuditEvent,
    AuditFilter,
    AuditService,
    GovernancePolicy,
    decode_audit_cursor,
    encode_audit_cursor,
)
from api.services.redaction import Redactor
from api.services.settings import load_org_config

router = APIRouter(prefix="/v1", tags=["Governance & Audit"])

# What one row's metadata may weigh in a page, so that one large record cannot swell it.
_MAX_METADATA_CHARS = 2000


class AuditEventResponse(BaseModel):
    """One durable audit row: who did what, when, and with what result."""

    id: str = Field(..., description="Audit event identifier")
    event_type: str = Field(..., description="Kind of event, one of the page's event_types")
    actor_user_id: str | None = Field(default=None, description="User who caused the event")
    session_id: str | None = Field(default=None, description="Session the event belongs to")
    tool_name: str | None = Field(default=None, description="Tool, action or model involved")
    risk_level: str | None = Field(default=None, description="Risk classification when known")
    approved_by: str | None = Field(
        default=None, description="Approver attribution for an approval decision"
    )
    result_summary: str | None = Field(default=None, description="Short outcome summary")
    created_at: int = Field(..., description="Event time, epoch seconds")
    redacted: bool = Field(..., description="Whether redaction was applied to this event")
    redaction_count: int = Field(..., description="Number of spans redacted")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="What the event is about (ids, field names, settings changes), bounded",
    )


class RetentionWindows(BaseModel):
    """The per-org retention policy in force, in days (null means kept indefinitely)."""

    session_days: int | None = Field(default=None, description="Session retention window")
    trace_days: int | None = Field(default=None, description="Turn-trace retention window")
    memory_days: int | None = Field(default=None, description="Memory retention window")
    attachment_days: int | None = Field(default=None, description="Attachment retention window")
    audit_days: int | None = Field(default=None, description="Audit-row retention window")


class AuditPage(BaseModel):
    """One page of the audit log plus the retention policy governing it."""

    events: list[AuditEventResponse] = Field(default_factory=list, description="Audit rows")
    next_cursor: str | None = Field(
        default=None, description="Pass as ?cursor= to fetch the next, older page"
    )
    retention: RetentionWindows = Field(..., description="Retention windows in force")
    event_types: list[str] = Field(..., description="Every kind of event that can be asked for")


class AuditQuery(BaseModel):
    """What to read of the trail: a page, and optional filters that narrow it."""

    limit: int = Field(default=50, ge=1, le=200, description="Page size")
    cursor: str | None = Field(default=None, description="Opaque cursor from a previous page")
    event_type: str | None = Field(default=None, max_length=64, description="Kind of event")
    actor: str | None = Field(default=None, max_length=64, description="Id of who did it")
    session_id: str | None = Field(default=None, max_length=64, description="Session concerned")
    since: int | None = Field(default=None, ge=0, description="Epoch seconds, inclusive")
    until: int | None = Field(default=None, ge=0, description="Epoch seconds, exclusive")


def _shown_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """``metadata`` without anything that looks like a credential, cut to a bounded size.

    The smallest values come first, so the ids naming the target survive a large one (the
    store does not keep the order the keys were written in).
    """
    redactor = Redactor()
    cleaned = redact_value(metadata, lambda text: redactor.redact_text(text)[0])
    sized = sorted(
        (
            (key, json.dumps(value, ensure_ascii=False, default=str))
            for key, value in cleaned.items()
        ),
        key=lambda item: len(item[1]),
    )
    shown: dict[str, Any] = {}
    room = _MAX_METADATA_CHARS
    for key, text in sized:
        if len(key) + len(text) > room:
            shown[key[:80]] = f"{text[: max(room - len(key), 0)]}… (cut)"
            break
        shown[key] = cleaned[key]
        room -= len(key) + len(text)
    return shown


def _to_response(event: AuditEvent) -> AuditEventResponse:
    return AuditEventResponse(
        id=event.id,
        event_type=event.event_type,
        actor_user_id=event.actor_user_id,
        session_id=event.session_id,
        tool_name=event.tool_name,
        risk_level=event.risk_level,
        approved_by=event.approved_by,
        result_summary=event.result_summary,
        created_at=event.created_at,
        redacted=event.redacted,
        redaction_count=event.redaction_count,
        metadata=_shown_metadata(event.metadata),
    )


def _require_admin(request: Request) -> tuple[str, str, list[str]]:
    return require_admin(request)


@router.get("/admin/audit", response_model=AuditPage)
async def list_audit_events(request: Request, query: Annotated[AuditQuery, Query()]) -> AuditPage:
    """List the caller organisation's audit trail, newest first (admin only)."""
    org_id, _user_id, _roles = _require_admin(request)

    db_manager: DatabaseSessionManager | None = getattr(request.app.state, "db_manager", None)
    if db_manager is None:
        # The audit trail is a durable record; without PostgreSQL there is nothing to
        # audit against, and an empty 200 would falsely read as "no events".
        raise HTTPException(
            status_code=503,
            detail="The audit trail requires the PostgreSQL-backed store",
        )

    parsed_cursor: tuple[int, str] | None = None
    if query.cursor:
        try:
            parsed_cursor = decode_audit_cursor(query.cursor)
        except ValueError as err:
            raise HTTPException(status_code=422, detail=str(err)) from err

    service = AuditService(db_manager)
    where = AuditFilter(
        event_type=query.event_type,
        actor_user_id=query.actor,
        session_id=query.session_id,
        since=query.since,
        until=query.until,
    )
    events = await service.list_page(org_id, limit=query.limit, cursor=parsed_cursor, where=where)
    next_cursor = encode_audit_cursor(events[-1]) if len(events) == query.limit else None

    governance_settings, _ = await load_org_config(db_manager, org_id, "governance")
    retention = GovernancePolicy.from_settings(governance_settings).retention
    return AuditPage(
        events=[_to_response(event) for event in events],
        next_cursor=next_cursor,
        event_types=sorted(AUDIT_EVENT_TYPES),
        retention=RetentionWindows(
            session_days=retention.session_days,
            trace_days=retention.trace_days,
            memory_days=retention.memory_days,
            attachment_days=retention.attachment_days,
            audit_days=retention.audit_days,
        ),
    )
