"""Incoming forge webhooks: verified here, handed to the services that act on them.

Each organization posts to ``/webhooks/<kind>/<org>`` with its own secret. The addresses
without an organization take the deployment's secrets (``services/webhook_secrets.py`` says
which organization those may open).

A delivery may report on a pull request a session follows (``deliver_repo_event``), may
start or wake the runs of the missions that take them (``services/trigger_intake.py``), and a
push brings the external sources following that branch forward (``source_management.py``).
"""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Annotated, Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Path, Request, status
from git_engine.engine import GitEngine
from git_engine.github_triggers import delivery_installation

from api.services.github_events import Delivered, deliver_repo_event
from api.services.github_installations import installation_org
from api.services.inbound_body import MAX_FORGE_WEBHOOK_BYTES, bounded_body
from api.services.merge_conflicts import check_after_push
from api.services.mission_runs import RunOutcome
from api.services.source_management import bring_forward
from api.services.ticket_trackers import TrackerSignatureError, jira_event, linear_event
from api.services.trigger_intake import (
    default_webhook_org,
    receive_trigger_event,
)
from api.services.webhook_secrets import check_shared_secret, webhook_secret_store
from specifications.interfaces.automation import COMMENT_SOURCES, TriggerEvent
from specifications.interfaces.git_host import GitHostProtocol

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["GitHub Webhooks"])


def _git_engine(request: Request) -> GitEngine:
    return getattr(request.app.state, "git_engine", None) or GitEngine(
        driver=getattr(request.app.state, "sandbox_driver", None)
    )


async def _deliver_to_followers(
    request: Request,
    git_engine: GitEngine,
    raw_body: bytes,
    headers: dict[str, Any],
    org_id: str,
) -> Delivered:
    """Pass a repository event on to the sessions that follow that pull request or branch."""
    event = git_engine.parse_repo_event(raw_body, headers)
    if event is None:
        return Delivered()
    return await deliver_repo_event(request.app, org_id, event)


def _signed_as(event: TriggerEvent, raw_body: bytes) -> TriggerEvent:
    """``event`` with the digest of the body that was signed: the delivery id is a header anyone
    who holds a copy of a delivery can change."""
    return replace(event, body_digest=hashlib.sha256(raw_body).hexdigest())


async def _start_missions(
    app: FastAPI, event: TriggerEvent | None, delivered: Delivered, org_id: str
) -> RunOutcome | None:
    """The missions that take ``event``. A comment on a pull request whose session takes it up is
    that session's: a mission would put a second agent on the same branch."""
    if event is None:
        return None
    if event.source in COMMENT_SOURCES and delivered.taken_by:
        return RunOutcome("ignored", reason="The session that follows this pull request has it")
    return await receive_trigger_event(app, event, org_id=org_id)


async def _bring_sources_forward(
    request: Request,
    git_engine: GitEngine,
    raw_body: bytes,
    headers: dict[str, Any],
    org_id: str,
) -> list[str]:
    """A push: the sources following that branch are read at the next sweep. The webhook only
    schedules a read; the source is read with its own credential, never trusting the payload."""
    push = git_engine.parse_push_event(raw_body, headers)
    if push is None:
        return []
    db_mgr = getattr(request.app.state, "db_manager", None)
    return await bring_forward(db_mgr, org_id, push.repo_full_name, push.branch)


async def _shared_github_org(app: FastAPI, raw_body: bytes) -> str:
    """The organization a delivery signed with the deployment's secret acts in, or 403.

    The deployment's GitHub App names it by the installation, which the App signs; any other
    delivery is for the default organization. Everything the delivery does takes this answer, so
    what was checked is what is opened.
    """
    installation = delivery_installation(raw_body)
    if installation is not None:
        mapped = await installation_org(getattr(app.state, "db_manager", None), installation)
        if mapped is not None:
            return mapped
    await check_shared_secret(app, default_webhook_org(), default_webhook_org())
    return default_webhook_org()


async def _github(request: Request, git_engine: GitEngine, org_id: str | None) -> dict[str, Any]:
    """A GitHub delivery, signed for ``org_id`` (``None``: with the deployment's secret)."""
    raw_body = await bounded_body(request, MAX_FORGE_WEBHOOK_BYTES)
    headers = dict(request.headers)
    try:
        event = git_engine.trigger_event(raw_body, headers)
    except ValueError as err:
        logger.warning("Rejected invalid GitHub webhook signature: %s", err)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Webhook authentication failed: {err}",
        ) from err
    if org_id is None:
        org_id = await _shared_github_org(request.app, raw_body)

    event = _signed_as(event, raw_body) if event else None
    delivered = await _deliver_to_followers(request, git_engine, raw_body, headers, org_id)
    sources = await _bring_sources_forward(request, git_engine, raw_body, headers, org_id)
    if push := git_engine.parse_push_event(raw_body, headers):
        check_after_push(request.app, org_id, "github", push.repo_full_name, push.branch)
    outcome = await _start_missions(request.app, event, delivered, org_id)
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
        logger.info(
            "Dropping duplicate GitHub webhook delivery: %s", headers.get("x-github-delivery")
        )
        return {"status": "ignored", "reason": "Duplicate webhook delivery"}
    return {
        "status": outcome.status,
        "session_id": outcome.session_id,
        "mission_id": outcome.mission_id,
        "issue_or_pr_number": event.number if event else 0,
        "repo": event.repository if event else "",
    }


async def _forge(request: Request, host: GitHostProtocol, org_id: str | None) -> dict[str, Any]:
    """A delivery of a forge besides GitHub, for followers and missions."""
    raw_body = await bounded_body(request, MAX_FORGE_WEBHOOK_BYTES)
    headers = dict(request.headers)
    try:
        event = host.trigger_event(raw_body, headers)
        repo_event = host.repo_event(raw_body, headers)
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(err)) from err
    if org_id is None:
        org_id = request.query_params.get("org") or default_webhook_org()
        await check_shared_secret(request.app, org_id, default_webhook_org())
    event = _signed_as(event, raw_body) if event else None
    delivered = (
        await deliver_repo_event(request.app, org_id, repo_event) if repo_event else Delivered()
    )
    for push in host.pushed_branches(raw_body, headers):
        check_after_push(request.app, org_id, host.kind, push.repo_full_name, push.branch)
    outcome = await _start_missions(request.app, event, delivered, org_id)
    if outcome is not None and outcome.status not in ("ignored", "duplicate"):
        return {"status": outcome.status, "session_id": outcome.session_id}
    if delivered.sessions:
        return {"status": "delivered", "sessions": list(delivered.sessions)}
    return {"status": "ignored", "reason": outcome.reason if outcome else "No actionable event"}


TrackerParser = Callable[[bytes, dict[str, str], str | None], TriggerEvent | None]


async def _tracker(
    request: Request, parse: TrackerParser, org_id: str | None, secret: str | None
) -> dict[str, Any]:
    raw_body = await bounded_body(request, MAX_FORGE_WEBHOOK_BYTES)
    try:
        event = parse(raw_body, dict(request.headers), secret)
    except TrackerSignatureError as err:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(err)) from err
    if org_id is None:
        org_id = request.query_params.get("org") or default_webhook_org()
        await check_shared_secret(request.app, org_id, default_webhook_org())
    if event is None:
        return {"status": "ignored", "reason": "Not an issue event"}
    outcome = await receive_trigger_event(request.app, _signed_as(event, raw_body), org_id=org_id)
    return {"status": outcome.status, "session_id": outcome.session_id, "reason": outcome.reason}


@router.post("/github", status_code=status.HTTP_200_OK)
async def github_webhook_endpoint(request: Request) -> dict[str, Any]:
    """GitHub webhooks signed with ``GITHUB_WEBHOOK_SECRET`` (the GitHub App's): reports for
    the sessions that follow a pull request, and events for the organization's missions
    (issues, comments, pull requests, review comments, failed workflow runs). The organization
    is the one the installation is mapped to, else the default. Each delivery starts each
    mission's run once, whatever the number of replicas."""
    return await _github(request, _git_engine(request), None)


@router.post("/gitlab", status_code=status.HTTP_200_OK)
async def gitlab_webhook_endpoint(request: Request) -> dict[str, Any]:
    """GitLab webhooks with the deployment's token (``X-Gitlab-Token`` =
    ``GITLAB_WEBHOOK_SECRET``). With several organizations, use
    ``/webhooks/gitlab/{org_id}``."""
    return await _forge(request, _git_engine(request).forges["gitlab"], None)


@router.post("/bitbucket", status_code=status.HTTP_200_OK)
async def bitbucket_webhook_endpoint(request: Request) -> dict[str, Any]:
    """Bitbucket Cloud webhooks signed with ``BITBUCKET_WEBHOOK_SECRET``. With several
    organizations, use ``/webhooks/bitbucket/{org_id}``."""
    return await _forge(request, _git_engine(request).forges["bitbucket"], None)


@router.post("/jira", status_code=status.HTTP_200_OK)
async def jira_webhook_endpoint(request: Request) -> dict[str, Any]:
    """Jira issue webhooks signed with ``JIRA_WEBHOOK_SECRET``. With several organizations,
    use ``/webhooks/jira/{org_id}``."""
    return await _tracker(request, jira_event, None, None)


@router.post("/linear", status_code=status.HTTP_200_OK)
async def linear_webhook_endpoint(request: Request) -> dict[str, Any]:
    """Linear issue webhooks signed with ``LINEAR_WEBHOOK_SECRET``. With several
    organizations, use ``/webhooks/linear/{org_id}``."""
    return await _tracker(request, linear_event, None, None)


@router.post("/{kind}/{org_id}", status_code=status.HTTP_200_OK)
async def organization_webhook_endpoint(
    request: Request,
    kind: Literal["github", "gitlab", "bitbucket", "jira", "linear"],
    org_id: Annotated[str, Path(max_length=64)],
) -> dict[str, Any]:
    """An organization's own webhook address: signed with its webhook secret
    (``/admin/webhook-secret``), a delivery acts in that organization and no other. GitHub and Jira
    sign the body into ``X-Hub-Signature-256`` / ``X-Hub-Signature``, Bitbucket into
    ``X-Hub-Signature``, Linear into ``Linear-Signature``; GitLab sends the secret as
    ``X-Gitlab-Token``."""
    secret = await webhook_secret_store(request.app).secret(org_id)
    if secret is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Webhook authentication failed"
        )
    if kind == "github":
        return await _github(request, _git_engine(request).with_webhook_secret(secret), org_id)
    if kind in ("jira", "linear"):
        parse = jira_event if kind == "jira" else linear_event
        return await _tracker(request, parse, org_id, secret)
    host = _git_engine(request).forges[kind].with_webhook_secret(secret)
    return await _forge(request, host, org_id)
