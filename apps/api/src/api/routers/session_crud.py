"""Create, read, update, share and delete sessions."""

import hashlib
import logging
import time
import uuid
from typing import Any

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from api.auth.access import (
    _get_request_identity,
    _require_admin,
    owns_or_administers_session,
    require_shareable,
    session_for_caller,
)
from api.auth.roles import can_write, require_writer
from api.models import (
    CleanupSessionsRequest,
    CleanupSessionsResponse,
    CreateSessionRequest,
    ResetSessionsResponse,
    SessionResponse,
    ShareSessionRequest,
    UpdateSessionRequest,
)
from api.routers.attachments import with_file_ids
from api.services.agent_access import AgentAccessDenied, require_usable_agent
from api.services.audit import AuditService
from api.services.default_agent import resolve_default_agent
from api.services.ownership import request_viewer
from api.services.sandbox_catalogue import SandboxCatalogue
from api.services.session_expiry import expire_sessions
from api.services.session_purge import purge_session
from api.services.session_support import (
    _CLIENT_PATCHABLE_METADATA,
    _new_message_id,
    _to_response,
    apply_sharing,
    slice_history_tail,
    user_turns_in,
    without_conversation,
)
from api.services.session_updates import publish_sharing_change
from api.services.settings import (
    effective_settings,
)
from api.services.title import TITLE_SOURCE_AUTO, TITLE_SOURCE_USER
from api.turns.context import TurnSelection
from api.turns.shared import admit_turn
from api.turns.tasks import start_turn
from specifications.interfaces.agent import (
    PERMISSION_MODES,
)
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import (
    SandboxStatus,
)
from specifications.interfaces.session import (
    SESSION_REASONING_EFFORT_KEY,
    SESSION_REASONING_EFFORTS,
    SessionRecord,
    SessionSource,
    SessionStoreProtocol,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Sessions & Telemetry"])

RESET_BATCH = 200
CLEANUP_BATCH = 200


async def _choose_sandbox(
    request: Request, org_id: str, req: CreateSessionRequest, metadata: dict[str, Any]
) -> str | None:
    """The image a new session starts from, validated against the organization's catalogue.

    Nothing chosen means the catalogue's default at provisioning time. Naming an image that
    the organization does not offer is refused here, at creation, not when the sandbox starts.
    """
    if not (req.sandbox_id or req.container_image):
        return None
    db_mgr = getattr(request.app.state, "db_manager", None)
    catalogue = SandboxCatalogue(db_mgr)
    if req.sandbox_id:
        _, viewer = await request_viewer(request)
        entry = await catalogue.resolve(org_id, sandbox_id=req.sandbox_id, teams=viewer.teams)
        if entry is None:
            raise HTTPException(status_code=422, detail="That sandbox is not in the catalogue.")
        metadata["sandbox_id"] = entry.id
        return entry.image
    image = str(req.container_image)
    sandboxes = await effective_settings(db_mgr, org_id, "sandboxes")
    if not await catalogue.image_is_offered(
        org_id, image, [str(p) for p in sandboxes.get("allowed_images") or ()]
    ):
        raise HTTPException(
            status_code=422, detail="That image is not in the organization's sandbox catalogue."
        )
    if entry := await catalogue.resolve(org_id, image=image):
        metadata["sandbox_id"] = entry.id
    return image


def _session_id_for(org_id: str, user_id: str, message_id: str | None) -> str:
    """A new session's id. The one of a message with an id follows from it, so that however many
    times and wherever the request arrives, it can only ever make one session."""
    if message_id is None:
        return f"session_{uuid.uuid4().hex[:10]}"
    named = "\n".join((org_id, user_id, message_id)).encode()
    return f"session_{hashlib.sha256(named).hexdigest()[:16]}"


async def _create(store: SessionStoreProtocol, record: SessionRecord) -> SessionRecord:
    """Store the session; the stored one when the same request makes it at this moment."""
    try:
        await store.create_session(record)
    except IntegrityError:
        known = await store.get_session(record.session_id, record.tenant_org_id)
        if known is None:
            raise
        return known
    return record


@router.post("/sessions", response_model=SessionResponse)
async def create_session(req: CreateSessionRequest, request: Request) -> SessionResponse:
    """Create a new agent session with optional sandbox provisioning."""
    store: SessionStoreProtocol = request.app.state.session_store

    req_org, req_user, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(status_code=403, detail="Forbidden: viewers cannot create sessions")

    # Tenancy comes from the authenticated identity only; body fields are never trusted.
    effective_org = req_org
    effective_user = req_user

    # Only the keys a client may set later by PATCH: the rest (toolsets, fork and Slack
    # provenance, title provenance) is written by the server and would otherwise let a caller
    # enable server-only capabilities on its own session.
    metadata = {k: v for k, v in req.metadata.items() if k in _CLIENT_PATCHABLE_METADATA}
    _check_reasoning_effort(metadata)
    if req.permission_mode is not None:
        if req.permission_mode not in PERMISSION_MODES:
            raise HTTPException(
                status_code=422,
                detail=f"permission_mode must be one of: {', '.join(PERMISSION_MODES)}",
            )
        metadata["permission_mode"] = req.permission_mode
    elif metadata.get("permission_mode") not in (None, *PERMISSION_MODES):
        raise HTTPException(
            status_code=422,
            detail=f"permission_mode must be one of: {', '.join(PERMISSION_MODES)}",
        )
    await _bind_agent(request, effective_org, req_user, roles, req, metadata)
    chosen_image = await _choose_sandbox(request, effective_org, req, metadata)
    # An explicit choice wins; otherwise the organization's privacy default applies.
    is_shared = req.is_shared
    if "is_shared" not in req.model_fields_set:
        general = await effective_settings(
            getattr(request.app.state, "db_manager", None), effective_org, "general"
        )
        is_shared = general["session_privacy_default"] == "shared_org"
    metadata["is_shared"] = is_shared
    metadata["collaborators"] = req.collaborators

    session_id = _session_id_for(effective_org, effective_user, req.message_id)

    title = req.title
    title_is_placeholder = (
        not title
        or title in ("New Session", "Mission Control Session")
        or title.startswith("Mission ")
    )
    if title_is_placeholder and req.initial_prompt:
        clean_prompt = " ".join(req.initial_prompt.strip().split())
        title = clean_prompt[:45].strip() + ("..." if len(clean_prompt) > 45 else "")
        # A prompt-derived title is a placeholder too: mark its provenance so the AI titler
        # replaces it on the first turn instead of treating it as a user-chosen title.
        metadata["title_source"] = TITLE_SOURCE_AUTO
    elif not title:
        title = "New Session"

    record = SessionRecord(
        session_id=session_id,
        tenant_org_id=effective_org,
        tenant_user_id=effective_user,
        title=title,
        source=SessionSource.WEB_UI,
        sandbox_status=SandboxStatus.NON_EXISTENT,
        container_image=chosen_image,
        is_shared=is_shared,
        collaborators=req.collaborators,
        metadata=metadata,
    )
    message_id = req.message_id or _new_message_id()
    if req.initial_prompt:
        record.conversation_history.append(
            ChatMessage(
                role="user",
                content=req.initial_prompt,
                author_user_id=effective_user,
                message_id=message_id,
            )
        )
    known = await store.get_session(record.session_id, record.tenant_org_id)
    if known is None:
        if req.initial_prompt:
            # Before anything is stored: a refused creation leaves no session without its turn.
            admit_turn(effective_org, effective_user)
        known = await _create(store, record)
        if known is record and (req.is_shared or req.collaborators):
            await _record_shared_from_the_start(request, record)
    record = known

    if req.initial_prompt:
        await start_turn(
            request.app.state,
            session_id,
            req.initial_prompt,
            model=req.model,
            message_id=message_id,
            author_user_id=effective_user,
            selection=TurnSelection(agent_id=req.agent_id, raw=req.mode == "direct"),
        )

    return _to_response(record)


async def _record_shared_from_the_start(request: Request, record: SessionRecord) -> None:
    """A session its creator shares at once is audited like one shared afterwards."""
    await AuditService(getattr(request.app.state, "db_manager", None)).record(
        "session.shared",
        org_id=record.tenant_org_id,
        actor_user_id=record.tenant_user_id,
        session_id=record.session_id,
        result_summary="session created shared",
    )


class SessionMessagesPage(BaseModel):
    """A page of conversation history messages with keyset position."""

    messages: list[dict[str, Any]]
    has_more: bool
    start_index: int
    total: int
    user_turns_before: int = Field(
        description="Messages the person sent before this page, so a client numbers its turns "
        "from the start of the conversation"
    )


@router.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: str,
    request: Request,
    tail: int | None = Query(
        default=None,
        ge=1,
        le=500,
        description="Return only the newest N messages from conversation history",
    ),
) -> SessionResponse:
    """Retrieve session record and metadata."""
    record, _ = await session_for_caller(request, session_id, include_history=True)

    history = record.conversation_history or []
    total = len(history)
    sliced, has_older = (
        slice_history_tail(history, tail=tail) if tail is not None else (history, False)
    )
    return _to_response(
        record,
        history_override=await with_file_ids(
            request, session_id, record.tenant_org_id, sliced if has_older else history
        ),
        has_older_history=has_older,
        total_messages=total,
        user_turns_before=user_turns_in(history[: total - len(sliced)]) if has_older else 0,
    )


@router.get("/sessions/{session_id}/messages", response_model=SessionMessagesPage)
async def get_session_messages(
    session_id: str,
    request: Request,
    before_index: int | None = Query(
        default=None,
        description="Exclusive upper bound index in conversation history",
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=100,
        description="Number of earlier messages to return",
    ),
) -> SessionMessagesPage:
    """Fetch a page of earlier messages from a session's conversation history."""
    record, _ = await session_for_caller(request, session_id, include_history=True)

    history = record.conversation_history or []
    total = len(history)
    end = before_index if before_index is not None else total
    end = max(0, min(end, total))
    start = max(0, end - limit)
    slice_items = await with_file_ids(request, session_id, record.tenant_org_id, history[start:end])
    formatted = [
        {
            "role": m.role,
            "content": m.content or "",
            "reasoning": getattr(m, "reasoning", None),
            "tool_calls": getattr(m, "tool_calls", None),
            "author_user_id": getattr(m, "author_user_id", None),
            "agent_id": getattr(m, "agent_id", None),
            "agent_name": getattr(m, "agent_name", None),
            "model": getattr(m, "model", None),
            "files": getattr(m, "files", None),
            "created_at": getattr(m, "created_at", None),
        }
        for m in slice_items
    ]
    return SessionMessagesPage(
        messages=formatted,
        has_more=start > 0,
        start_index=start,
        total=total,
        user_turns_before=user_turns_in(history[:start]),
    )


@router.patch("/sessions/{session_id}", response_model=SessionResponse)
async def update_session(
    session_id: str, req: UpdateSessionRequest, request: Request
) -> SessionResponse:
    """Update an existing session's bound agent persona, title, sharing status, or metadata.

    The answer leaves the conversation out; read it with `GET /v1/sessions/{session_id}`.
    """
    store: SessionStoreProtocol = request.app.state.session_store
    record, req_user = await session_for_caller(request, session_id, write=True)
    _, _, roles = _get_request_identity(request)

    _check_patch_rights(req, owns_or_administers_session(record, req_user, roles))
    if req.is_shared is not None or req.collaborators is not None:
        require_shareable(record)
    await _usable_agent(request, record.tenant_org_id, req_user, roles, req.agent_id)
    # Applied to the stored record under its row lock: a turn may be recording its answer or
    # its active repository at the same moment, and a whole-record write would erase them.
    updated = await store.mutate_session(
        session_id, record.tenant_org_id, lambda current: _apply_patch(current, req)
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if req.is_shared is not None or req.collaborators is not None:
        await publish_sharing_change(request.app.state.event_bus, updated)
    return without_conversation(updated)


def _check_reasoning_effort(metadata: dict[str, Any] | None) -> None:
    """422 for a reasoning effort a session cannot hold; null clears the session's choice."""
    effort = (metadata or {}).get(SESSION_REASONING_EFFORT_KEY)
    if effort is not None and effort not in SESSION_REASONING_EFFORTS:
        raise HTTPException(
            status_code=422,
            detail=f"reasoning_effort must be one of: {', '.join(SESSION_REASONING_EFFORTS)}",
        )


def _check_patch_rights(req: UpdateSessionRequest, is_owner_or_admin: bool) -> None:
    if (req.is_shared is not None or req.collaborators is not None) and not is_owner_or_admin:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Only session owner or admin can configure sharing",
        )
    _check_reasoning_effort(req.metadata)
    if "permission_mode" not in (req.metadata or {}):
        return
    # Clearing the choice (null) loosens supervision as much as choosing another mode.
    requested_mode = (req.metadata or {})["permission_mode"]
    if requested_mode not in (None, *PERMISSION_MODES):
        raise HTTPException(
            status_code=422,
            detail=f"permission_mode must be one of: {', '.join(PERMISSION_MODES)}",
        )
    if not is_owner_or_admin:
        # A collaborator may use the session but not loosen the owner's supervision.
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Only the session owner or an admin can change the permission mode",
        )


async def _bind_agent(
    request: Request,
    org_id: str,
    user_id: str,
    roles: list[str],
    req: CreateSessionRequest,
    metadata: dict[str, Any],
) -> None:
    """The new session's agent: the one asked for (403 if the caller may not use it), else the
    caller's default agent (``default_agent``), else none (the platform's). A raw session has
    no agent to default to."""
    if req.agent_id:
        await _usable_agent(request, org_id, user_id, roles, req.agent_id)
        metadata["agent_id"] = req.agent_id
        return
    if req.mode == "direct" or metadata.get("agent_id"):
        return
    db_mgr = getattr(request.app.state, "db_manager", None)
    choice = await resolve_default_agent(db_mgr, org_id, user_id, roles)
    if choice.agent_id:
        metadata["agent_id"] = choice.agent_id


async def _usable_agent(
    request: Request, org_id: str, user_id: str, roles: list[str], agent_id: str | None
) -> None:
    """403 for an agent the caller may not use (``agent_access``)."""
    try:
        await require_usable_agent(
            getattr(request.app.state, "db_manager", None), org_id, user_id, roles, agent_id
        )
    except AgentAccessDenied as err:
        raise HTTPException(status_code=403, detail=str(err)) from err


def _apply_patch(record: SessionRecord, req: UpdateSessionRequest) -> None:
    meta = dict(record.metadata) if isinstance(record.metadata, dict) else {}
    if req.title is not None:
        record.title = req.title
        # A manual rename is authoritative: the AI titler must never overwrite it.
        meta["title_source"] = TITLE_SOURCE_USER
    if req.agent_id is not None:
        meta["agent_id"] = req.agent_id
    if req.is_shared is not None:
        record.is_shared = req.is_shared
        meta["is_shared"] = req.is_shared
    if req.collaborators is not None:
        record.collaborators = req.collaborators
        meta["collaborators"] = req.collaborators
    if req.checklist is not None:
        record.checklist = req.checklist
        meta["checklist"] = req.checklist
    # The transcript is server-owned (it is the agent's memory); clients cannot rewrite it.
    if req.metadata is not None:
        meta.update({k: v for k, v in req.metadata.items() if k in _CLIENT_PATCHABLE_METADATA})
    if meta.get("permission_mode") is None:
        meta.pop("permission_mode", None)
    record.metadata = meta


@router.post("/sessions/{session_id}/share", response_model=SessionResponse, deprecated=True)
async def share_session(
    session_id: str, req: ShareSessionRequest, request: Request
) -> SessionResponse:
    """Share session across organization members or configure specific collaborators.

    Use `PUT /v1/sessions/{session_id}/sharing`.

    The answer leaves the conversation out; read it with `GET /v1/sessions/{session_id}`.
    """
    store: SessionStoreProtocol = request.app.state.session_store
    req_org, req_user, roles = _get_request_identity(request)
    record = await store.get_session(session_id, tenant_org_id=req_org, include_history=False)
    if not record:
        raise HTTPException(status_code=404, detail="Session not found")
    if not owns_or_administers_session(record, req_user, roles):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Only session owner or admin can configure sharing",
        )
    require_shareable(record)

    updated = await store.mutate_session(
        session_id,
        record.tenant_org_id,
        lambda current: apply_sharing(current, req.is_shared, req.collaborators),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Session not found")
    await publish_sharing_change(request.app.state.event_bus, updated)
    return without_conversation(updated)


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, request: Request) -> dict[str, Any]:
    """Delete a session record and tear down any associated sandbox workspace."""
    store: SessionStoreProtocol = request.app.state.session_store

    req_org, req_user, roles = _get_request_identity(request)
    record = await store.get_session(session_id, tenant_org_id=req_org, include_history=False)
    if not record:
        raise HTTPException(status_code=404, detail="Session not found")

    if not owns_or_administers_session(record, req_user, roles):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Only session owner or admin can delete session",
        )

    deleted = await purge_session(request.app.state, record)
    return {"deleted": deleted, "session_id": session_id}


@router.post("/sessions/cleanup", response_model=CleanupSessionsResponse)
async def clean_up_sessions(
    req: CleanupSessionsRequest, request: Request
) -> CleanupSessionsResponse:
    """Delete the organization's sessions that nobody has used for `idle_days` days, with their
    workspaces, snapshots and files (administrators only).

    One that is working or waiting for something is kept however old it is, and a shared one
    unless `include_shared` says otherwise. A call deletes at most 200: call again until
    `cleaned_sessions` is 0.
    """
    org_id, _, _ = _require_admin(request)
    cleaned = await expire_sessions(
        request.app.state,
        org_id,
        int(time.time()) - req.idle_days * 86_400,
        include_shared=req.include_shared,
        limit=CLEANUP_BATCH,
    )
    return CleanupSessionsResponse(status="ok", cleaned_sessions=cleaned)


@router.post("/sessions/reset", response_model=ResetSessionsResponse)
async def reset_all_sessions(request: Request) -> ResetSessionsResponse:
    """Delete every session the caller owns and seat them in a fresh blank session.

    Only the caller's own sessions go, administrators included: sessions shared with them
    and other members' sessions are kept.
    """
    store: SessionStoreProtocol = request.app.state.session_store
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "reset their sessions")

    deleted_count = 0
    attempted: set[str] = set()
    while True:
        # Re-list after each batch so an owner with more sessions than one page loses them all;
        # `attempted` stops the loop on a session the store refused to delete.
        owned = await store.list_sessions(
            tenant_org_id=org_id, tenant_user_id=user_id, limit=RESET_BATCH
        )
        batch = [record for record in owned if record.session_id not in attempted]
        if not batch:
            break
        for record in batch:
            attempted.add(record.session_id)
            if await purge_session(request.app.state, record):
                deleted_count += 1

    new_session_id = f"session_{uuid.uuid4().hex[:10]}"
    new_record = SessionRecord(
        session_id=new_session_id,
        tenant_org_id=org_id,
        tenant_user_id=user_id,
        title="New Mission",
        source=SessionSource.WEB_UI,
        sandbox_status=SandboxStatus.NON_EXISTENT,
        metadata={"created_via": "session_reset", "checklist": []},
    )
    await store.create_session(new_record)
    return ResetSessionsResponse(
        status="ok",
        deleted_count=deleted_count,
        new_session=_to_response(new_record),
    )
