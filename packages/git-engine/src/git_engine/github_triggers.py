"""GitHub webhooks as ``TriggerEvent`` values, for the organization's triggers to match.

Only what the platform may act on is returned: comments and pull requests from repository
insiders are ``trusted``; a stranger's comment on a public repository is parsed (so it can be
logged) but never starts work. Labels are added by people with triage access, and a failed run
is trusted when it ran on the repository itself (not a fork).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from git_engine.mentions import addresses_agent
from specifications.interfaces.automation import BASE_CHANGED, TriggerEvent

TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_PULL_REQUEST_ACTIONS = ("opened", "reopened", "synchronize", "labeled", "ready_for_review")


def parse_github_trigger(raw_body: bytes, headers: dict[str, Any]) -> TriggerEvent | None:
    """The trigger event of a verified GitHub webhook, or None when it is not one."""
    header_map = {k.lower(): v for k, v in headers.items()}
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    parser = _PARSERS.get(str(header_map.get("x-github-event") or ""))
    event = parser(payload) if parser else None
    if event is None:
        return None
    repository = payload.get("repository") or {}
    return replace(
        event,
        delivery_id=str(header_map.get("x-github-delivery") or ""),
        repository=str(repository.get("full_name") or "").lower(),
        topics=tuple(str(topic).lower() for topic in repository.get("topics") or () if topic),
        actor=str((payload.get("sender") or {}).get("login") or ""),
        installation_id=payload_installation(payload),
    )


def _issue_labeled(payload: dict[str, Any]) -> TriggerEvent | None:
    if payload.get("action") != "labeled":
        return None
    issue = payload.get("issue") or {}
    added = str((payload.get("label") or {}).get("name") or "")
    return TriggerEvent(
        source="github_issue_label",
        number=int(issue.get("number") or 0),
        title=str(issue.get("title") or ""),
        body=str(issue.get("body") or ""),
        # The label just added: an issue that already carried it must not start work again
        # when another label is added.
        labels=(added,) if added else (),
        url=str(issue.get("html_url") or ""),
        action="labeled",
        # Labelling needs triage access to the repository.
        trusted=True,
    )


def _issue_comment(payload: dict[str, Any]) -> TriggerEvent | None:
    if payload.get("action") != "created":
        return None
    issue, comment = payload.get("issue") or {}, payload.get("comment") or {}
    body = str(comment.get("body") or "")
    return TriggerEvent(
        source="github_issue_comment",
        number=int(issue.get("number") or 0),
        title=str(issue.get("title") or ""),
        body=body,
        labels=_labels(issue),
        url=str(comment.get("html_url") or ""),
        action="created",
        trusted=comment.get("author_association") in TRUSTED_ASSOCIATIONS,
        mentions_agent=addresses_agent(body),
    )


def _pull_request(payload: dict[str, Any]) -> TriggerEvent | None:
    action = str(payload.get("action") or "")
    if action == "edited" and (payload.get("changes") or {}).get("base"):
        action = BASE_CHANGED
    elif action not in _PULL_REQUEST_ACTIONS:
        return None
    pr = payload.get("pull_request") or {}
    if pr.get("draft") and action != "ready_for_review":
        return None
    from_repository = _from_the_repository(payload)
    return TriggerEvent(
        source="github_pr",
        number=int(pr.get("number") or 0),
        title=str(pr.get("title") or ""),
        body=str(pr.get("body") or ""),
        labels=_labels(pr),
        branch=str((pr.get("head") or {}).get("ref") or ""),
        base_branch=str((pr.get("base") or {}).get("ref") or ""),
        head_sha=str((pr.get("head") or {}).get("sha") or ""),
        base_sha=str((pr.get("base") or {}).get("sha") or ""),
        url=str(pr.get("html_url") or ""),
        action=action,
        trusted=pr.get("author_association") in TRUSTED_ASSOCIATIONS
        or (from_repository and (pr.get("user") or {}).get("type") == "User"),
        from_repository=from_repository,
    )


def _from_the_repository(payload: dict[str, Any]) -> bool:
    """Whether the pull request comes from a branch of the repository itself, which takes write
    access: a person who opened one is trusted. GitHub hides a private organization membership from the App: a member
    whose access comes from a team reads as ``CONTRIBUTOR`` or ``NONE``."""
    pr = payload.get("pull_request") or {}
    head = str(((pr.get("head") or {}).get("repo") or {}).get("full_name") or "")
    repository = str((payload.get("repository") or {}).get("full_name") or "")
    return bool(head) and head.lower() == repository.lower()


def _review_comment(payload: dict[str, Any]) -> TriggerEvent | None:
    if payload.get("action") != "created":
        return None
    pr, comment = payload.get("pull_request") or {}, payload.get("comment") or {}
    body = str(comment.get("body") or "")
    location = f"`{comment.get('path')}` line {comment.get('line') or comment.get('original_line')}"
    return TriggerEvent(
        source="github_pr_review_comment",
        number=int(pr.get("number") or 0),
        title=str(pr.get("title") or ""),
        body=f"Review comment on {location}:\n{body}",
        labels=_labels(pr),
        branch=str((pr.get("head") or {}).get("ref") or ""),
        head_sha=str(comment.get("commit_id") or ""),
        url=str(comment.get("html_url") or ""),
        action="created",
        trusted=comment.get("author_association") in TRUSTED_ASSOCIATIONS,
        mentions_agent=addresses_agent(body),
    )


def _workflow_run(payload: dict[str, Any]) -> TriggerEvent | None:
    run = payload.get("workflow_run") or {}
    if payload.get("action") != "completed" or run.get("conclusion") != "failure":
        return None
    pulls = run.get("pull_requests") or []
    repository = str((payload.get("repository") or {}).get("full_name") or "")
    head_repository = str((run.get("head_repository") or {}).get("full_name") or "")
    return TriggerEvent(
        source="github_workflow_failed",
        number=int(pulls[0].get("number") or 0) if pulls else 0,
        title=f"{run.get('name') or 'Workflow'} failed on {run.get('head_branch') or 'a branch'}",
        body=str(run.get("display_title") or ""),
        branch=str(run.get("head_branch") or ""),
        head_sha=str(run.get("head_sha") or ""),
        url=str(run.get("html_url") or ""),
        action="completed",
        # A run of a fork's code reports on code nobody in the repository wrote.
        trusted=bool(head_repository) and head_repository == repository,
    )


_PARSERS: dict[str, Callable[[dict[str, Any]], TriggerEvent | None]] = {
    "issues": _issue_labeled,
    "issue_comment": _issue_comment,
    "pull_request": _pull_request,
    "pull_request_review_comment": _review_comment,
    "workflow_run": _workflow_run,
}


def _labels(item: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(label.get("name") or "")
        for label in item.get("labels") or []
        if isinstance(label, dict)
    )


def payload_installation(payload: dict[str, Any]) -> int | None:
    """The GitHub App installation a payload came through (GitHub sends a JSON integer)."""
    installation = payload.get("installation")
    raw = installation.get("id") if isinstance(installation, dict) else None
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def delivery_installation(raw_body: bytes) -> int | None:
    """``payload_installation`` of a verified delivery that is not parsed yet."""
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except ValueError:
        return None
    return payload_installation(payload) if isinstance(payload, dict) else None
