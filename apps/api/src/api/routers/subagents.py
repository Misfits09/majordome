"""Subagent delegation transcripts and execution history (Item D2)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import _check_session_access, _get_request_identity, session_for_caller
from api.services.background_subagents import cancel_running_subagents, running_subagents
from api.services.subagent_transcripts import get_subagent_transcript_store
from specifications.interfaces.agent import SubagentTranscriptRecord
from specifications.interfaces.session import SessionStoreProtocol

router = APIRouter(prefix="/v1", tags=["Subagents"])


class SubagentTranscriptSummary(BaseModel):
    id: str = Field(..., description="Unique transcript record identifier")
    session_id: str = Field(..., description="Parent session identifier")
    subagent_id: str = Field(..., description="Subagent delegation identifier")
    role: str = Field(..., description="Role title or role key of the subagent")
    task: str = Field(..., description="Task objective delegated to the subagent")
    summary: str = Field(..., description="Final synthesized report summary")
    status: str = Field(..., description="Outcome status (completed, partial, failed, etc.)")
    turns_taken: int = Field(..., description="Number of execution turns consumed")
    tool_calls_count: int = Field(..., description="Number of tool calls executed")
    duration_ms: int = Field(..., description="Total elapsed execution time in milliseconds")
    tokens: int = Field(..., description="Total prompt and completion tokens consumed")
    cost_usd: float = Field(..., description="Estimated cost in USD")
    changed_files: list[str] = Field(
        default_factory=list, description="Files modified by this delegate"
    )
    artefacts: list[str] = Field(
        default_factory=list, description="Artefacts produced by this delegate"
    )
    created_at: int = Field(..., description="Epoch timestamp in seconds")
    model: str = Field("", description="The model the subagent ran on")
    report: dict[str, Any] | None = Field(
        None,
        description=(
            "The structured report it ended with: status, summary, findings (file, line, "
            "severity, evidence), changes (branch, diff_stat, files), open_questions, "
            "next_steps and data"
        ),
    )


class SubagentTranscriptDetail(SubagentTranscriptSummary):
    messages: list[dict[str, Any]] = Field(
        default_factory=list, description="Full conversation transcript of the subagent execution"
    )


def _to_summary(r: SubagentTranscriptRecord) -> SubagentTranscriptSummary:
    return SubagentTranscriptSummary.model_validate(
        {name: getattr(r, name) for name in SubagentTranscriptSummary.model_fields}
    )


def _to_detail(r: SubagentTranscriptRecord) -> SubagentTranscriptDetail:
    return SubagentTranscriptDetail.model_validate(
        {name: getattr(r, name) for name in SubagentTranscriptDetail.model_fields}
    )


class RunningSubagentModel(BaseModel):
    subagent_id: str = Field(..., description="Subagent delegation identifier")
    role: str = Field(..., description="Role key of the subagent")
    task: str = Field(..., description="The start of the task it was given")
    status: str = Field(..., description="running, or queued until one of the others ends")


class CancelledSubagentsResponse(BaseModel):
    cancelled: list[str] = Field(..., description="The subagents asked to stop")


TASK_PREVIEW_CHARS = 200


@router.get(
    "/sessions/{session_id}/background-subagents",
    response_model=list[RunningSubagentModel],
    summary="List the background subagents still running for a session",
)
async def list_background_subagents(
    session_id: str, request: Request
) -> list[RunningSubagentModel]:
    """The background subagents of the session that have not ended. Stopping a turn leaves them
    running."""
    record, _ = await session_for_caller(request, session_id)
    db_mgr = getattr(request.app.state, "db_manager", None)
    runs = await running_subagents(db_mgr, record.tenant_org_id, session_id)
    return [
        RunningSubagentModel(
            subagent_id=run.subagent_id,
            role=run.role,
            task=run.task[:TASK_PREVIEW_CHARS],
            status=run.status,
        )
        for run in runs
    ]


@router.delete(
    "/sessions/{session_id}/background-subagents",
    response_model=CancelledSubagentsResponse,
    summary="Cancel every background subagent of a session",
)
async def cancel_background_subagents(
    session_id: str, request: Request
) -> CancelledSubagentsResponse:
    """Stop every background subagent of the session ("Cancel all"), keeping what each had found
    in its transcript. The turn, if one runs, goes on."""
    record, _ = await session_for_caller(request, session_id, write=True, steers=False)
    cancelled = await cancel_running_subagents(request.app.state, record.tenant_org_id, session_id)
    return CancelledSubagentsResponse(cancelled=cancelled)


@router.get(
    "/sessions/{session_id}/subagents",
    response_model=list[SubagentTranscriptSummary],
    summary="List delegated subagent executions for a session",
)
async def list_session_subagents(
    session_id: str, request: Request
) -> list[SubagentTranscriptSummary]:
    store: SessionStoreProtocol = request.app.state.session_store
    record = await store.get_session(session_id, include_history=False)
    if record is None:
        raise HTTPException(status_code=404, detail="Session not found")
    _, user_id, roles = _get_request_identity(request)
    _check_session_access(record, user_id, roles)

    db_mgr = getattr(request.app.state, "db_manager", None)
    transcript_store = get_subagent_transcript_store(db_mgr)
    rows = await transcript_store.list_transcripts(session_id, record.tenant_org_id)
    return [_to_summary(r) for r in rows]


@router.get(
    "/sessions/{session_id}/subagents/{subagent_id}",
    response_model=SubagentTranscriptDetail,
    summary="Get detailed transcript and messages for a delegated subagent",
)
async def get_session_subagent_transcript(
    session_id: str, subagent_id: str, request: Request
) -> SubagentTranscriptDetail:
    store: SessionStoreProtocol = request.app.state.session_store
    record = await store.get_session(session_id, include_history=False)
    if record is None:
        raise HTTPException(status_code=404, detail="Session not found")
    _, user_id, roles = _get_request_identity(request)
    _check_session_access(record, user_id, roles)

    db_mgr = getattr(request.app.state, "db_manager", None)
    transcript_store = get_subagent_transcript_store(db_mgr)
    subagent_record = await transcript_store.get_transcript(
        session_id, subagent_id, record.tenant_org_id
    )
    if subagent_record is None:
        raise HTTPException(status_code=404, detail="Subagent transcript not found")
    return _to_detail(subagent_record)
