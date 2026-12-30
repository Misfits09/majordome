"""Session forking.

A fork branches a conversation without touching the original: it copies history up to an
optional turn, the task checklist and the bound agent, records its provenance in
``metadata.forked_from``, and gives the child its own workspace seeded from the parent
(never a shared volume). Later turns on either branch stay isolated because each has its
own conversation history and sandbox.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sandbox_driver.seeding import seed_workspace_from

from api.auth.access import _check_session_access, _get_request_identity
from api.routers.attachments import get_attachment_service, with_file_ids
from api.routers.sessions_list import (
    SessionListItem,
    _publish_session_updated,
    session_list_item,
)
from api.services.artifacts import get_artifact_store
from api.services.attachments import AttachmentRecord
from api.services.opened_repositories import OPENED_REPOSITORIES_KEY
from api.services.repository_skills import REPOSITORY_SKILLS_KEY
from api.services.sandbox_network import NETWORK_ACCESS_KEY
from api.services.session_env import AGENT_ENV_KEY
from api.services.session_rewind import truncate_history
from api.services.session_support import ACTIVE_REPOSITORY_KEY
from api.services.tool_loading import GUIDANCE_READ_KEY, LOADED_TOOLS_KEY, SKILLS_READ_KEY
from api.turns.prompt import PROJECT_INSTRUCTIONS_KEY
from api.turns.provisioning import fork_workspace_spec
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import (
    FORKED_FROM_KEY,
    RESTRICTED_KEY,
    REWOUND_TO_KEY,
    SESSION_REASONING_EFFORT_KEY,
    SessionArtifact,
    SessionRecord,
    SessionSource,
    SessionStoreProtocol,
    restriction_of,
    rewinds_of,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Sessions"])


class ForkSessionRequest(BaseModel):
    """Payload for branching a session."""

    up_to_turn: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Copy history through the Nth user turn, inclusive of its assistant response. "
            "Omit to copy the entire conversation."
        ),
    )
    title: str | None = Field(default=None, description="Optional title for the fork")


# The only metadata a fork takes from its parent: how the person set the session up and where the
# work stands. Everything else binds a session to a thread, a mission, a run, people or compute,
# and a key added later stays behind until it is listed here.
FORK_METADATA_KEYS = frozenset(
    {
        "agent_id",
        "inference_mode",
        "selected_model",
        "permission_mode",
        SESSION_REASONING_EFFORT_KEY,
        "title_source",
        "checklist",
        "plan_md",
        "progress_md",
        "git_repo",
        "github_repo",
        ACTIVE_REPOSITORY_KEY,
        OPENED_REPOSITORIES_KEY,
        AGENT_ENV_KEY,
        LOADED_TOOLS_KEY,
        GUIDANCE_READ_KEY,
        SKILLS_READ_KEY,
        REPOSITORY_SKILLS_KEY,
        PROJECT_INSTRUCTIONS_KEY,
        # The copied workspace brings the parent's checkpoints, which name its turns.
        REWOUND_TO_KEY,
        # A mission's limit on the network holds for the copy of its workspace too.
        NETWORK_ACCESS_KEY,
    }
)
# What describes the conversation as it ended: true of a fork that takes all of it.
FORK_WHOLE_CONVERSATION_KEYS = frozenset({"active_context", "suggested_followup"})


COPY_FAILED_NOTICE = (
    "The workspace of the original session could not be copied: this fork starts with an "
    "empty workspace. Fork again to retry."
)


@router.post("/sessions/{session_id}/fork", response_model=SessionListItem)
async def fork_session(
    session_id: str,
    req: ForkSessionRequest,
    request: Request,
) -> SessionListItem:
    """Branch a session into a new one with its own history and workspace."""
    store: SessionStoreProtocol = request.app.state.session_store
    _, user_id, roles = _get_request_identity(request)

    parent = await store.get_session(session_id)
    if parent is None:
        raise HTTPException(status_code=404, detail="Session not found")
    # A fork creates a new owned session, so it is a write action: the read-only role
    # must not be able to branch a session it can only view.
    _check_session_access(parent, user_id, roles, require_write=True)

    child_id = f"session_{uuid.uuid4().hex[:10]}"
    raw_meta = dict(parent.metadata) if isinstance(parent.metadata, dict) else {}
    kept = FORK_METADATA_KEYS
    if req.up_to_turn is None:
        kept |= FORK_WHOLE_CONVERSATION_KEYS
    metadata: dict[str, Any] = {k: v for k, v in raw_meta.items() if k in kept}
    # Provenance is rewritten, never inherited: a fork of a fork points at its direct
    # parent, and sharing/collaboration never silently carries over to the new owner.
    metadata[FORKED_FROM_KEY] = {"session_id": parent.session_id, "turn": req.up_to_turn}
    if req.up_to_turn is not None:
        metadata[REWOUND_TO_KEY] = [*rewinds_of(raw_meta), req.up_to_turn]
    metadata["is_shared"] = False
    metadata["collaborators"] = []
    if restriction_of(raw_meta) is not None:
        # It holds what the caller's credentials gave access to, without holding them.
        metadata[RESTRICTED_KEY] = {"readers": [], "running": False}

    history = await with_file_ids(
        request,
        parent.session_id,
        parent.tenant_org_id,
        truncate_history(parent.conversation_history, req.up_to_turn),
    )
    sent = _sent_file_ids(history)
    attachments = get_attachment_service(request) if sent else None
    copies = (
        await attachments.records_for_fork(parent.session_id, child_id, parent.tenant_org_id, sent)
        if attachments
        else {}
    )

    record = SessionRecord(
        session_id=child_id,
        tenant_org_id=parent.tenant_org_id,
        tenant_user_id=user_id or parent.tenant_user_id,
        title=req.title or f"{parent.title} (fork)",
        # Whoever forks does it here: the fork answers no thread, mission or trigger.
        source=SessionSource.WEB_UI,
        sandbox_status=SandboxStatus.NON_EXISTENT,
        container_image=parent.container_image,
        git_repo=parent.git_repo,
        git_branch=parent.git_branch,
        conversation_history=[_with_fork_files(m, copies) for m in history],
        metadata=metadata,
        checklist=list(parent.checklist or []),
    )

    await _seed_child_workspace(request.app.state, parent, record, user_id)
    await store.create_session(record)
    if attachments:
        await attachments.keep_fork_records(list(copies.values()))

    art_store = get_artifact_store(getattr(request.app.state, "db_manager", None))
    parent_artifacts = await art_store.list_artifacts(parent.session_id, parent.tenant_org_id)
    for art in parent_artifacts:
        new_art = SessionArtifact(
            id=f"art_{uuid.uuid4().hex[:12]}",
            session_id=child_id,
            tenant_org_id=parent.tenant_org_id,
            title=art.title,
            filename=art.filename,
            artifact_type=art.artifact_type,
            version=1,
            content=art.content,
            metadata=dict(art.metadata),
            created_at=int(time.time()),
            updated_at=int(time.time()),
        )
        await art_store.create_artifact(new_art)

    # The agent's own memory of the conversation (tool calls and results) follows the fork,
    # so the child's next model request carries the parent's context.
    transcripts = getattr(request.app.state, "transcript_store", None)
    if transcripts is not None:
        await transcripts.copy_prefix(
            parent.session_id,
            record.session_id,
            record.tenant_org_id,
            req.up_to_turn,
        )
    await _publish_session_updated(request, record)
    return session_list_item(record, whole=True)


def _sent_file_ids(history: Sequence[ChatMessage]) -> set[str]:
    return {
        str(file["id"]) for message in history for file in message.files or [] if file.get("id")
    }


def _with_fork_files(message: ChatMessage, copies: Mapping[str, AttachmentRecord]) -> ChatMessage:
    """The files sent with a message, under the fork's own ids. One whose record is gone is
    only named: its id is the parent's."""
    if not message.files:
        return message
    files = [
        {**file, "id": copy.id if (copy := copies.get(str(file.get("id")))) else None}
        for file in message.files
    ]
    return replace(message, files=files)


async def _seed_child_workspace(
    state: Any,
    parent: SessionRecord,
    record: SessionRecord,
    requester_id: str | None,
) -> None:
    """Seed the fork's own workspace and record how it was produced.

    A seeding failure must not lose the fork — the conversation is the valuable part — so
    it degrades to an unseeded workspace with an explicit origin marker rather than
    aborting the request.
    """
    driver = getattr(state, "sandbox_driver", None)
    metadata = record.metadata
    if driver is None:
        metadata["workspace_origin"] = "none"
        return
    try:
        spec = await fork_workspace_spec(
            getattr(state, "db_manager", None),
            record,
            requester_id,
            getattr(state, "git_engine", None),
        )
        seed = await seed_workspace_from(driver, parent.session_id, spec)
    except Exception:
        logger.exception("Fork %s: workspace seeding failed", record.session_id)
        metadata["workspace_origin"] = "none"
        record.conversation_history.append(ChatMessage(role="system", content=COPY_FAILED_NOTICE))
        return
    metadata["workspace_origin"] = seed.origin
    if seed.file_count > 0:
        # The child volume exists but no compute is running for it yet.
        record.sandbox_status = SandboxStatus.HIBERNATED
