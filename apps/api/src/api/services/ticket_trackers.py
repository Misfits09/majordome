"""Jira and Linear: their signed webhooks as trigger events, and the session's outcome posted back
to the ticket as a comment.

Both are configured by the operator (``JIRA_WEBHOOK_SECRET``, ``JIRA_BASE_URL``, ``JIRA_EMAIL``,
``JIRA_API_TOKEN``; ``LINEAR_WEBHOOK_SECRET``, ``LINEAR_API_KEY``). A webhook without a configured
secret is refused, never accepted unsigned. Comments are best effort: a tracker that is down never
fails a turn.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any

import httpx

from api.services.webhook_secrets import has_other_organizations
from specifications.interfaces.automation import TriggerEvent

logger = logging.getLogger(__name__)

TRACKER_TIMEOUT_SECONDS = 10.0
# Longer than a tracker retries a delivery, shorter than it is remembered (a day).
MAX_DELIVERY_AGE_SECONDS = 7 * 3600
# A comment is a summary with a link, never the whole answer.
MAX_COMMENT_CHARS = 3000
TICKET_SOURCE_KEY = "trigger_source"
TICKET_KEY = "ticket_key"
TICKET_ID_KEY = "ticket_id"


class TrackerSignatureError(ValueError):
    """A tracker webhook without a valid signature (or with no secret configured)."""


def _verify(
    secret_env: str, body: bytes, signature: str | None, *, prefix: str = "", own: str | None = None
) -> None:
    """Against ``own`` (an organization's secret) when given, else the deployment's."""
    secret = os.getenv(secret_env, "") if own is None else own
    if not secret:
        raise TrackerSignatureError(f"{secret_env} is not configured; the webhook is refused")
    expected = prefix + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(expected, signature.strip()):
        raise TrackerSignatureError("Invalid webhook signature")


def linear_event(
    body: bytes, headers: dict[str, str], secret: str | None = None
) -> TriggerEvent | None:
    """A Linear issue created, or a label added to one (``Linear-Signature``: hex HMAC-SHA256 of
    the body, whose ``webhookTimestamp`` says when it was sent)."""
    lowered = {k.lower(): v for k, v in headers.items()}
    _verify("LINEAR_WEBHOOK_SECRET", body, lowered.get("linear-signature"), own=secret)
    payload = _json(body)
    _check_age(payload)
    data = payload.get("data") or {}
    if payload.get("type") != "Issue" or payload.get("action") not in ("create", "update"):
        return None
    labels = _linear_labels(payload, data)
    if labels is None:
        return None
    return TriggerEvent(
        source="linear_issue",
        delivery_id=str(lowered.get("linear-delivery") or ""),
        key=str(data.get("identifier") or ""),
        title=str(data.get("title") or ""),
        body=str(data.get("description") or ""),
        labels=labels,
        url=str(data.get("url") or payload.get("url") or ""),
        action=str(payload.get("action") or ""),
        actor=str((payload.get("actor") or {}).get("name") or "linear"),
        # The workspace's own members create and label its issues.
        trusted=True,
        installation_id=None,
    )


def jira_event(
    body: bytes, headers: dict[str, str], secret: str | None = None
) -> TriggerEvent | None:
    """A Jira issue created, or a label added to one (``X-Hub-Signature: sha256=<hex>`` of the
    body)."""
    lowered = {k.lower(): v for k, v in headers.items()}
    _verify(
        "JIRA_WEBHOOK_SECRET",
        body,
        lowered.get("x-hub-signature"),
        prefix="sha256=",
        own=secret,
    )
    payload = _json(body)
    if payload.get("webhookEvent") not in ("jira:issue_created", "jira:issue_updated"):
        return None
    issue = payload.get("issue") or {}
    fields = issue.get("fields") or {}
    if payload.get("webhookEvent") == "jira:issue_created":
        labels = tuple(str(label) for label in fields.get("labels") or [])
    elif not (labels := _jira_added_labels(payload)):
        return None  # an assignee, a comment or a description: nobody asked for another run
    base = os.getenv("JIRA_BASE_URL", "").rstrip("/")
    key = str(issue.get("key") or "")
    return TriggerEvent(
        source="jira_issue",
        delivery_id=str(lowered.get("x-atlassian-webhook-identifier") or ""),
        key=key,
        title=str(fields.get("summary") or ""),
        body=_jira_text(fields.get("description")),
        labels=labels,
        url=f"{base}/browse/{key}" if base and key else "",
        action=str(payload.get("webhookEvent") or "").split(":")[-1],
        actor=str((payload.get("user") or {}).get("displayName") or "jira"),
        trusted=True,
    )


def _check_age(payload: dict[str, Any]) -> None:
    """Refuse a signed delivery sent long ago: a captured one stays valid for ever otherwise,
    and the record of the deliveries already taken lasts a day."""
    sent = payload.get("webhookTimestamp")
    if isinstance(sent, int | float) and abs(time.time() - sent / 1000) > MAX_DELIVERY_AGE_SECONDS:
        raise TrackerSignatureError("The webhook is too old.")


def _linear_labels(payload: dict[str, Any], data: dict[str, Any]) -> tuple[str, ...] | None:
    """The labels a new issue has, or those an update added; ``None`` for any other update."""
    labels = data.get("labels") or []
    if payload.get("action") == "create":
        return tuple(str(label.get("name") or "") for label in labels)
    before = (payload.get("updatedFrom") or {}).get("labelIds")
    if before is None:
        return None
    added = tuple(str(x.get("name") or "") for x in labels if x.get("id") not in before)
    return added or None


def _jira_added_labels(payload: dict[str, Any]) -> tuple[str, ...]:
    """The labels an update added, from its changelog (Jira labels hold no space)."""
    added: list[str] = []
    for change in (payload.get("changelog") or {}).get("items") or []:
        if change.get("field") == "labels":
            before = set(str(change.get("fromString") or "").split())
            added += [x for x in str(change.get("toString") or "").split() if x not in before]
    return tuple(added)


def _jira_text(description: Any) -> str:
    """Jira Cloud sends Atlassian Document Format; the plain text is enough for a prompt."""
    if isinstance(description, str):
        return description
    parts: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "text":
                parts.append(str(node.get("text") or ""))
            for child in node.get("content") or []:
                walk(child)
            if node.get("type") == "paragraph":
                parts.append("\n")

    walk(description)
    return "".join(parts).strip()


def _json(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


async def _may_comment(org_id: str, db_mgr: Any) -> bool:
    """One set of tracker credentials reaches every ticket, whichever organization asks: an
    instance with several organizations names the one they belong to."""
    owner = os.getenv("TRACKER_TOKENS_ORG_ID", "").strip()
    if owner:
        return owner == org_id
    if getattr(db_mgr, "session_factory", None) is None:
        return True
    async with db_mgr.session() as session:
        return not await has_other_organizations(session, org_id)


async def post_outcome(
    org_id: str, db_mgr: Any, metadata: dict[str, Any], text: str, link: str = ""
) -> bool:
    """Comment the session's outcome on the ticket that started it, with the session's address
    when there is one; False when it could not."""
    source, key = str(metadata.get(TICKET_SOURCE_KEY) or ""), str(metadata.get(TICKET_KEY) or "")
    if not key or source not in ("jira_issue", "linear_issue"):
        return False
    if not await _may_comment(org_id, db_mgr):
        logger.warning(
            "No comment on %s: set TRACKER_TOKENS_ORG_ID to the organization it belongs to", key
        )
        return False
    summary = text.strip()[:MAX_COMMENT_CHARS]
    try:
        if source == "jira_issue":
            return await _jira_comment(key, summary, link)
        # Linear reads Markdown: an address on its own line is a link there.
        return await _linear_comment(key, "\n\n".join(part for part in (summary, link) if part))
    except httpx.HTTPError as err:
        logger.warning("Could not comment on %s: %s", key, err)
        return False


def _paragraph(text: str, *marks: dict[str, Any]) -> dict[str, Any]:
    node = {"type": "text", "text": text, **({"marks": list(marks)} if marks else {})}
    return {"type": "paragraph", "content": [node]}


async def _jira_comment(key: str, text: str, link: str) -> bool:
    base, email, token = (
        os.getenv("JIRA_BASE_URL", "").rstrip("/"),
        os.getenv("JIRA_EMAIL", ""),
        os.getenv("JIRA_API_TOKEN", ""),
    )
    if not (base and email and token):
        return False
    content = [_paragraph(text)] if text else []
    if link:
        # Jira shows a bare address as plain text: the mark makes it a link.
        content.append(_paragraph(link, {"type": "link", "attrs": {"href": link}}))
    document = {"type": "doc", "version": 1, "content": content}
    async with httpx.AsyncClient(timeout=TRACKER_TIMEOUT_SECONDS) as client:
        response = await client.post(
            f"{base}/rest/api/3/issue/{key}/comment", json={"body": document}, auth=(email, token)
        )
    return response.is_success


async def _linear_comment(identifier: str, text: str) -> bool:
    token = os.getenv("LINEAR_API_KEY", "")
    if not token:
        return False
    query = (
        "mutation($issue: String!, $body: String!) "
        "{ commentCreate(input: {issueId: $issue, body: $body}) { success } }"
    )
    async with httpx.AsyncClient(timeout=TRACKER_TIMEOUT_SECONDS) as client:
        response = await client.post(
            "https://api.linear.app/graphql",
            json={"query": query, "variables": {"issue": identifier, "body": text}},
            headers={"Authorization": token},
        )
    return response.is_success and bool(
        ((response.json().get("data") or {}).get("commentCreate") or {}).get("success")
    )
