"""Saying outside the session that its turn waits for a person: to the organization's webhooks,
and to the person themselves when they have no page open (``services/input_requests.py``)."""

from __future__ import annotations

from typing import Any

from api.auth.origin import public_base_url
from api.services import outbound_webhooks
from api.services.input_requests import note_outcome, note_request
from api.turns.context import TurnContext, requester_of

SUMMARY_CHARS = 500


def _summary(kind: str, payload: dict[str, Any]) -> str:
    if kind == "question":
        return str(payload.get("question_text") or "A question")[:SUMMARY_CHARS]
    action = str(payload.get("action_type") or "action")
    return f"{action}: {payload.get('command_or_path') or ''}"[:SUMMARY_CHARS].rstrip(": ")


async def announce_request(
    ctx: TurnContext, gate_id: str, kind: str, payload: dict[str, Any]
) -> None:
    """``payload`` as it is published: redacted. It names the one person whose answer counts,
    if there is one; else the turn is its requester's."""
    db_mgr, org_id = ctx.req.db_mgr, ctx.session.tenant_org_id
    summary = _summary(kind, payload)
    person = payload.get("approver_user_id") or payload.get("answerer_user_id")
    await note_request(
        db_mgr,
        org_id=org_id,
        session_id=ctx.session_id,
        gate_id=gate_id,
        user_id=str(person or requester_of(ctx)),
        title=summary,
    )
    base = public_base_url()
    await outbound_webhooks.emit(
        db_mgr,
        org_id,
        "turn.needs_input",
        {
            "session_id": ctx.session_id,
            "title": ctx.session.title,
            "kind": kind,
            "summary": summary,
            "url": f"{base}/chat/{ctx.session_id}" if base else "",
        },
    )


async def announce_settled(
    ctx: TurnContext, gate_id: str, kind: str, event: dict[str, Any]
) -> None:
    """``event`` is the settled gate's: whether a person answered, and how."""
    outcome = ""
    if event.get("answered"):
        outcome = "answered"
        if kind == "approval":
            outcome = "approved" if event.get("approved") else "rejected"
    await note_outcome(
        ctx.req.db_mgr,
        org_id=ctx.session.tenant_org_id,
        session_id=ctx.session_id,
        gate_id=gate_id,
        outcome=outcome,
    )
