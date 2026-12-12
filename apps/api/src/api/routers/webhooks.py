"""Incoming forge webhooks: verified here, handed to the services that act on them.

A delivery may report on a pull request a session follows (``deliver_repo_event``), may
start or wake the runs of the missions that take them (``services/trigger_intake.py``), and a
push brings the external sources following that branch forward (``source_management.py``).
"""

import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, FastAPI, Header, HTTPException, Request, status
from git_engine.engine import GitEngine

from api.services.github_events import Delivered, deliver_repo_event
from api.services.mission_runs import RunOutcome
from api.services.source_management import bring_forward
from api.services.ticket_trackers import TrackerSignatureError, jira_event, linear_event
from api.services.trigger_intake import receive_trigger_event, webhook_identity
from specifications.interfaces.automation import COMMENT_SOURCES, TriggerEvent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["GitHub Webhooks"])


def _git_engine(request: Request) -> GitEngine:
    return getattr(request.app.state, "git_engine", None) or GitEngine(
        driver=getattr(request.app.state, "sandbox_driver", None)
    )


async def _deliver_to_followers(
    request: Request, git_engine: GitEngine, raw_body: bytes, headers: dict[str, Any]
) -> Delivered:
    """Pass a repository event on to the sessions that follow that pull request or branch."""
    event = git_engine.parse_repo_event(raw_body, headers)
    if event is None:
        return Delivered()
    org_id, _ = await webhook_identity(request.app, event.actor, event.installation_id)
    return await deliver_repo_event(request.app, org_id, event)


async def _start_missions(
    app: FastAPI, event: TriggerEvent | None, delivered: Delivered, org_id: str | None = None
) -> RunOutcome | None:
    """The missions that take ``event``. A comment on a pull request whose session takes it up is
    that session's: a mission would put a second agent on the same branch."""
    if event is None:
        return None
    if event.source in COMMENT_SOURCES and delivered.taken_by:
        return RunOutcome("ignored", reason="The session that follows this pull request has it")
    return await receive_trigger_event(app, event, org_id=org_id)


async def _bring_sources_forward(
    request: Request, git_engine: GitEngine, raw_body: bytes, headers: dict[str, Any]
) -> list[str]:
    """A push: the sources following that branch are read at the next sweep. The webhook only
    schedules a read; the source is read with its own credential, never trusting the payload."""
    push = git_engine.parse_push_event(raw_body, headers)
    if push is None:
        return []
    org_id, _ = await webhook_identity(request.app, "", push.installation_id)
    db_mgr = getattr(request.app.state, "db_manager", None)
    return await bring_forward(db_mgr, org_id, push.repo_full_name, push.branch)


@router.post("/github", status_code=status.HTTP_200_OK)
async def github_webhook_endpoint(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: str | None = Header(None, alias="X-GitHub-Event"),
    x_github_delivery: str | None = Header(None, alias="X-GitHub-Delivery"),
) -> dict[str, Any]:
    """Signed GitHub webhooks: reports for the sessions that follow a pull request, and events
    for the organization's missions (issues, comments, pull requests, review comments, failed
    workflow runs). Each delivery starts each mission's run once, whatever the number of
    replicas."""
    raw_body = await request.body()
    headers = dict(request.headers)
    git_engine = _git_engine(request)
    try:
        event = git_engine.trigger_event(raw_body, headers)
    except ValueError as err:
        logger.warning("Rejected invalid GitHub webhook signature: %s", err)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Webhook authentication failed: {err}",
        ) from err

    delivered = await _deliver_to_followers(request, git_engine, raw_body, headers)
    sources = await _bring_sources_forward(request, git_engine, raw_body, headers)
    outcome = await _start_missions(request.app, event, delivered)
    if outcome is None or outcome.status == "ignored":
        if delivered.sessions:
            return {"status": "delivered", "sessions": list(delivered.sessions)}
        if sources:
            return {"status": "scheduled", "sources": sources}
        return {
            "status": "ignored",
            "reason": outcome.reason if outcome else "No mission takes this webhook event",
        }
    if outcome.status == "duplicate":
        logger.info("Dropping duplicate GitHub webhook delivery: %s", x_github_delivery)
        return {"status": "ignored", "reason": "Duplicate webhook delivery"}
    return {
        "status": outcome.status,
        "session_id": outcome.session_id,
        "mission_id": outcome.mission_id,
        "issue_or_pr_number": event.number if event else 0,
        "repo": event.repository if event else "",
    }


@router.post("/gitlab", status_code=status.HTTP_200_OK)
async def gitlab_webhook_endpoint(request: Request) -> dict[str, Any]:
    """GitLab webhooks (``X-Gitlab-Token`` = ``GITLAB_WEBHOOK_SECRET``): merge requests,
    pipelines and notes for the sessions that follow a merge request, and issues, merge
    requests, notes and failed pipelines for the missions on ``gitlab_*`` events. The
    organization is ``?org=`` (as the operator connected the project), else the default."""
    return await _forge_webhook(request, "gitlab")


@router.post("/bitbucket", status_code=status.HTTP_200_OK)
async def bitbucket_webhook_endpoint(request: Request) -> dict[str, Any]:
    """Bitbucket Cloud webhooks, signed with ``BITBUCKET_WEBHOOK_SECRET``: pull requests,
    comments, reviews and build results, for the sessions that follow a pull request and for the
    missions on ``bitbucket_*`` events. The organization is ``?org=``, else the default."""
    return await _forge_webhook(request, "bitbucket")


async def _forge_webhook(request: Request, kind: str) -> dict[str, Any]:
    """A verified event of a forge besides GitHub, for followers and missions."""
    raw_body = await request.body()
    headers = dict(request.headers)
    host = _git_engine(request).forges[kind]
    try:
        event = host.trigger_event(raw_body, headers)
        repo_event = host.repo_event(raw_body, headers)
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(err)) from err
    org_id = request.query_params.get("org") or (await webhook_identity(request.app, "", None))[0]
    delivered = (
        await deliver_repo_event(request.app, org_id, repo_event) if repo_event else Delivered()
    )
    outcome = await _start_missions(request.app, event, delivered, org_id)
    if outcome is not None and outcome.status not in ("ignored", "duplicate"):
        return {"status": outcome.status, "session_id": outcome.session_id}
    if delivered.sessions:
        return {"status": "delivered", "sessions": list(delivered.sessions)}
    return {"status": "ignored", "reason": outcome.reason if outcome else "No actionable event"}


async def _tracker_webhook(
    request: Request, parse: Callable[[bytes, dict[str, str]], TriggerEvent | None]
) -> dict[str, Any]:
    raw_body = await request.body()
    try:
        event = parse(raw_body, dict(request.headers))
    except TrackerSignatureError as err:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(err)) from err
    if event is None:
        return {"status": "ignored", "reason": "Not an issue event"}
    # The organization the operator connected the tracker for (``?org=``), else the default.
    org_id = request.query_params.get("org") or None
    outcome = await receive_trigger_event(request.app, event, org_id=org_id)
    return {"status": outcome.status, "session_id": outcome.session_id, "reason": outcome.reason}


@router.post("/jira", status_code=status.HTTP_200_OK)
async def jira_webhook_endpoint(request: Request) -> dict[str, Any]:
    """Signed Jira issue webhooks (``JIRA_WEBHOOK_SECRET``) for missions on ``jira_issue`` events."""
    return await _tracker_webhook(request, jira_event)


@router.post("/linear", status_code=status.HTTP_200_OK)
async def linear_webhook_endpoint(request: Request) -> dict[str, Any]:
    """Signed Linear issue webhooks (``LINEAR_WEBHOOK_SECRET``) for missions on ``linear_issue`` events."""
    return await _tracker_webhook(request, linear_event)
