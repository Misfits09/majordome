"""Bitbucket Cloud as a ``ForgeApiProtocol``: pull requests, pipelines, and its webhooks as
trigger and repository events.

Configured by ``BITBUCKET_WEBHOOK_SECRET`` (webhooks are signed with it; without it every one is
refused) and ``BITBUCKET_TOKEN`` (the deployment's credential, used when the member has none of
their own): a workspace or repository access token, or ``e-mail:API token``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlparse

from git_engine.bitbucket_api import STATUS_STATES, BitbucketApi, split_token
from git_engine.mentions import addresses_agent
from git_engine.publish import repository_of
from specifications.interfaces.automation import TriggerEvent
from specifications.interfaces.git import PushEvent, RepoEvent
from specifications.interfaces.git_host import ChangeRequest


@dataclass(frozen=True)
class BitbucketSettings:
    url: str = "https://bitbucket.org"
    api_url: str = "https://api.bitbucket.org/2.0"
    webhook_secret: str = field(default="", repr=False)
    token: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> BitbucketSettings:
        return cls(
            url=(os.getenv("BITBUCKET_URL") or cls.url).rstrip("/"),
            api_url=(os.getenv("BITBUCKET_API_URL") or cls.api_url).rstrip("/"),
            webhook_secret=os.getenv("BITBUCKET_WEBHOOK_SECRET", ""),
            token=os.getenv("BITBUCKET_TOKEN", ""),
        )


class BitbucketHost(BitbucketApi):
    kind = "bitbucket"

    def __init__(self, settings: BitbucketSettings | None = None) -> None:
        self.settings = settings or BitbucketSettings.from_env()
        self.web_url = self.settings.url
        self.api_url = self.settings.api_url
        self._host = (urlparse(self.web_url).hostname or "bitbucket.org").lower()

    @property
    def deployment_token(self) -> str:
        return self.settings.token

    def git_login(self, token: str) -> tuple[str, str]:
        email, secret = split_token(token)
        return ("x-bitbucket-api-token-auth" if email else "x-token-auth"), secret

    def owns(self, remote_url: str) -> bool:
        text = remote_url.strip()
        scp = re.match(r"^git@([^:/]+):", text)
        host = scp.group(1) if scp else urlparse(text).hostname or ""
        return host.lower() == self._host

    def repository_of(self, remote_url: str) -> str:
        return repository_of(remote_url, self._host)

    async def open_change_request(
        self, repository: str, *, head: str, base: str, title: str, body: str, token: str
    ) -> ChangeRequest:
        made = await self._request(
            "POST",
            f"/repositories/{repository}/pullrequests",
            token,
            {
                "title": title,
                "description": body,
                "source": {"branch": {"name": head}},
                "destination": {"branch": {"name": base}},
            },
        )
        number = int(made["id"])
        return ChangeRequest(
            repository, number, f"{self.web_url}/{repository}/pull-requests/{number}"
        )

    # -- webhooks --------------------------------------------------------------------------

    def verify_webhook(self, raw_body: bytes, headers: dict[str, str]) -> None:
        secret = self.settings.webhook_secret
        if not secret:
            raise ValueError(
                "BITBUCKET_WEBHOOK_SECRET is not configured; Bitbucket webhooks are refused"
            )
        sent = _lowered(headers).get("x-hub-signature", "")
        expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), sent.encode()):
            raise ValueError("Invalid Bitbucket webhook signature")

    def with_webhook_secret(self, secret: str) -> BitbucketHost:
        return BitbucketHost(replace(self.settings, webhook_secret=secret))

    def trigger_event(self, raw_body: bytes, headers: dict[str, str]) -> TriggerEvent | None:
        self.verify_webhook(raw_body, headers)
        kind, payload = _parsed(raw_body, headers)
        delivery = _lowered(headers).get("x-request-uuid", "")
        event: TriggerEvent | None = None
        if kind in ("pullrequest:created", "pullrequest:updated"):
            event = _pull_request(payload, opened=kind.endswith("created"))
        elif kind == "pullrequest:comment_created":
            event = _comment(payload, delivery)
        elif kind in ("repo:commit_status_created", "repo:commit_status_updated"):
            event = _failed_build(payload, delivery)
        if event is None:
            return None
        return replace(event, repository_url=f"{self.web_url}/{event.repository}")

    def pushed_branches(self, raw_body: bytes, headers: dict[str, str]) -> tuple[PushEvent, ...]:
        kind, payload = _parsed(raw_body, headers)
        if kind != "repo:push":
            return ()
        moved = [
            change.get("new") or {} for change in (payload.get("push") or {}).get("changes", [])
        ]
        return tuple(
            PushEvent(
                _repository(payload),
                str(new.get("name") or ""),
                str((new.get("target") or {}).get("hash") or ""),
            )
            for new in moved
            if new.get("type") == "branch"
        )

    def repo_event(self, raw_body: bytes, headers: dict[str, str]) -> RepoEvent | None:
        self.verify_webhook(raw_body, headers)
        kind, payload = _parsed(raw_body, headers)
        parser = _REPO_PARSERS.get(kind)
        return parser(payload) if parser else None


def _lowered(headers: dict[str, str]) -> dict[str, str]:
    return {name.lower(): value for name, value in headers.items()}


def _parsed(raw_body: bytes, headers: dict[str, str]) -> tuple[str, dict[str, Any]]:
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except ValueError:
        payload = {}
    return (
        str(_lowered(headers).get("x-event-key") or ""),
        payload if isinstance(payload, dict) else {},
    )


def _repository(payload: dict[str, Any]) -> str:
    return str((payload.get("repository") or {}).get("full_name") or "").lower()


def _actor(payload: dict[str, Any]) -> str:
    actor = payload.get("actor") or {}
    return str(actor.get("nickname") or actor.get("display_name") or "")


def _branch(side: dict[str, Any] | None) -> str:
    return str(((side or {}).get("branch") or {}).get("name") or "")


def _url(item: dict[str, Any]) -> str:
    return str(((item.get("links") or {}).get("html") or {}).get("href") or "")


def _from_the_repository(payload: dict[str, Any]) -> bool:
    """The pull request's branch is in the repository itself: only people who can write to it
    could push it, where anyone can open one from a fork."""
    source = ((payload.get("pullrequest") or {}).get("source") or {}).get("repository") or {}
    return str(source.get("full_name") or "").lower() == _repository(payload)


def _insider(payload: dict[str, Any]) -> bool:
    """Bitbucket does not say what a comment's author may do. On a private repository only people
    who were given access can comment; on a public one anyone can, so nobody is trusted."""
    private = bool((payload.get("repository") or {}).get("is_private"))
    return private and _from_the_repository(payload)


def _pull_request(payload: dict[str, Any], *, opened: bool) -> TriggerEvent | None:
    pull = payload.get("pullrequest") or {}
    if not pull or pull.get("draft"):
        return None
    number, head = int(pull.get("id") or 0), _head(pull)
    return TriggerEvent(
        source="bitbucket_pr",
        # "updated" is sent for a new title too and does not say what changed: one delivery per
        # head commit, so only new commits start another run.
        delivery_id=f"{_repository(payload)}#{number}@{head}",
        repository=_repository(payload),
        number=number,
        title=str(pull.get("title") or ""),
        body=str(pull.get("description") or ""),
        branch=_branch(pull.get("source")),
        base_branch=_branch(pull.get("destination")),
        head_sha=head,
        actor=_actor(payload),
        url=_url(pull),
        action="opened" if opened else "synchronize",
        trusted=_from_the_repository(payload),
    )


def _head(pull: dict[str, Any]) -> str:
    return str(((pull.get("source") or {}).get("commit") or {}).get("hash") or "")


def _comment(payload: dict[str, Any], delivery: str) -> TriggerEvent:
    pull, comment = payload.get("pullrequest") or {}, payload.get("comment") or {}
    body = str((comment.get("content") or {}).get("raw") or "")
    return TriggerEvent(
        source="bitbucket_comment",
        delivery_id=delivery,
        repository=_repository(payload),
        number=int(pull.get("id") or 0),
        title=str(pull.get("title") or ""),
        body=body,
        branch=_branch(pull.get("source")),
        actor=_actor(payload),
        url=_url(comment),
        action="created",
        trusted=_insider(payload),
        mentions_agent=addresses_agent(body),
    )


def _failed_build(payload: dict[str, Any], delivery: str) -> TriggerEvent | None:
    status = payload.get("commit_status") or {}
    if status.get("state") != "FAILED":
        return None
    return TriggerEvent(
        source="bitbucket_pipeline_failed",
        delivery_id=delivery,
        repository=_repository(payload),
        title=f"{status.get('name') or 'A build'} failed on {status.get('refname') or 'a branch'}",
        branch=str(status.get("refname") or ""),
        head_sha=str((status.get("commit") or {}).get("hash") or ""),
        actor=_actor(payload),
        url=str(status.get("url") or ""),
        action="completed",
        trusted=True,
    )


def _repo_closed(payload: dict[str, Any], *, merged: bool) -> RepoEvent:
    pull = payload.get("pullrequest") or {}
    number = int(pull.get("id") or 0)
    return RepoEvent(
        kind="pull_request.closed",
        repo_full_name=_repository(payload),
        summary=f"Pull request #{number} was {'merged' if merged else 'declined'}.",
        pr_numbers=(number,),
        branch=_branch(pull.get("source")),
        actor=_actor(payload),
        url=_url(pull),
        outcome="merged" if merged else "closed",
        ends_watch=True,
        trusted=True,
        forge="bitbucket",
    )


def _repo_comment(payload: dict[str, Any]) -> RepoEvent:
    pull, comment = payload.get("pullrequest") or {}, payload.get("comment") or {}
    number, author = int(pull.get("id") or 0), _actor(payload)
    text = str((comment.get("content") or {}).get("raw") or "")
    return RepoEvent(
        kind="comment.created",
        repo_full_name=_repository(payload),
        summary=f"{author} commented on pull request #{number}: {text[:500]}",
        pr_numbers=(number,),
        actor=author,
        url=_url(comment),
        trusted=_insider(payload),
        mentions_agent=addresses_agent(text),
        text=text,
        forge="bitbucket",
    )


def _repo_verdict(payload: dict[str, Any], *, approved: bool) -> RepoEvent:
    pull = payload.get("pullrequest") or {}
    number, reviewer = int(pull.get("id") or 0), _actor(payload)
    verdict = "approved" if approved else "requested changes on"
    return RepoEvent(
        kind="review.submitted",
        repo_full_name=_repository(payload),
        summary=f"{reviewer} {verdict} pull request #{number}.",
        pr_numbers=(number,),
        actor=reviewer,
        url=_url(pull),
        outcome="approved" if approved else "changes_requested",
        trusted=_insider(payload),
        forge="bitbucket",
    )


def _repo_status(payload: dict[str, Any]) -> RepoEvent | None:
    status = payload.get("commit_status") or {}
    outcome = STATUS_STATES.get(str(status.get("state")))
    if outcome is None:
        return None
    sha = str((status.get("commit") or {}).get("hash") or "")
    return RepoEvent(
        kind="check_suite.completed",
        repo_full_name=_repository(payload),
        summary=f"{status.get('name') or 'CI'} finished: {outcome} (commit {sha[:7]}).",
        # The payload names the branch, not its pull requests.
        branch=str(status.get("refname") or ""),
        actor=_actor(payload),
        url=str(status.get("url") or ""),
        outcome=outcome,
        trusted=True,
        head_sha=sha,
        forge="bitbucket",
    )


def _repo_updated(payload: dict[str, Any]) -> RepoEvent | None:
    """An edited pull request; with a new source commit, that is a push to it."""
    pull = payload.get("pullrequest") or {}
    source = pull.get("source") or {}
    sha = str((source.get("commit") or {}).get("hash") or "")
    number = int(pull.get("id") or 0)
    if not sha:
        return None
    return RepoEvent(
        kind="pull_request.synchronized",
        repo_full_name=_repository(payload),
        summary=f"New commits on pull request #{number}.",
        pr_numbers=(number,),
        branch=str((source.get("branch") or {}).get("name") or ""),
        head_sha=sha,
        trusted=True,
        forge="bitbucket",
    )


_REPO_PARSERS = {
    "pullrequest:updated": _repo_updated,
    "pullrequest:fulfilled": lambda payload: _repo_closed(payload, merged=True),
    "pullrequest:rejected": lambda payload: _repo_closed(payload, merged=False),
    "pullrequest:comment_created": _repo_comment,
    "pullrequest:approved": lambda payload: _repo_verdict(payload, approved=True),
    "pullrequest:changes_request_created": lambda payload: _repo_verdict(payload, approved=False),
    "repo:commit_status_created": _repo_status,
    "repo:commit_status_updated": _repo_status,
}
