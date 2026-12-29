"""Followed pull requests that a push to their base branch may have made conflict.

No forge sends an event for a conflict: after a push, each followed pull request on that base is
read once the forge has had time to work out whether it still merges.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from agent_core.tools import github_client
from fastapi import FastAPI

from api.db.session import current_tenant_org_id
from api.services.ci_state import github_access_of
from api.services.git_credentials import forge_access
from api.services.github_events import deliver_to_watch
from api.services.github_watches import GithubWatch, GithubWatchStore
from api.turns.shared import _background_tasks
from specifications.interfaces.git import RepoEvent
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

# Forges compute mergeability after a push, not with it.
CHECK_DELAYS_SECONDS: tuple[float, ...] = (20.0, 60.0, 180.0)


@dataclass(frozen=True)
class _Change:
    base: str
    head: str
    head_sha: str
    is_open: bool
    conflicted: bool | None
    url: str


def check_after_push(app: FastAPI, org_id: str, forge: str, repository: str, branch: str) -> None:
    """Check, in the background, the followed pull requests a push to ``branch`` concerns."""
    task = asyncio.create_task(_check(app, org_id, forge, repository.lower(), branch))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _check(app: FastAPI, org_id: str, forge: str, repository: str, branch: str) -> None:
    current_tenant_org_id.set(org_id)
    store = GithubWatchStore(getattr(app.state, "db_manager", None))
    try:
        watches = [w for w in await store.on(org_id, repository) if w.pr_number is not None]
        for delay in CHECK_DELAYS_SECONDS:
            if not watches:
                return
            await asyncio.sleep(delay)
            watches = [
                watch for watch in watches if not await _checked(app, store, watch, forge, branch)
            ]
    except Exception:
        logger.exception("Could not check for conflicts after a push to %s", repository)


async def _checked(
    app: FastAPI, store: GithubWatchStore, watch: GithubWatch, forge: str, branch: str
) -> bool:
    """Deal with one followed pull request; False when the forge has not decided yet."""
    record = await app.state.session_store.get_session(watch.session_id, include_history=False)
    if record is None or record.is_archived:
        return True
    try:
        change = await _read(app.state, record, forge, watch)
    except Exception as err:
        logger.warning("Could not read %s: %s", watch.target, err)
        return False
    if change is None or change.base != branch or not change.is_open:
        return True
    if change.conflicted is None:
        return False
    if not change.conflicted:
        await store.clear_conflict(watch)
    elif await store.claim_conflict(watch, change.head_sha):
        await deliver_to_watch(app, store, watch, _conflict(watch, forge, change))
    return True


def _conflict(watch: GithubWatch, forge: str, change: _Change) -> RepoEvent:
    assert watch.pr_number is not None
    return RepoEvent(
        kind="pull_request.conflict",
        repo_full_name=watch.repo,
        summary=(
            f"Pull request #{watch.pr_number} now conflicts with `{change.base[:200]}`, "
            "which moved."
        ),
        pr_numbers=(watch.pr_number,),
        branch=change.head,
        url=change.url,
        outcome="conflict",
        trusted=True,
        forge=forge,
    )


async def _read(
    state: Any, record: SessionRecord, forge: str, watch: GithubWatch
) -> _Change | None:
    """The pull request as the session's owner sees it; ``None`` when it cannot be read."""
    assert watch.pr_number is not None
    engine = getattr(state, "git_engine", None)
    if forge != "github":
        api = engine.forges.get(forge) if engine is not None else None
        token, _ = await forge_access(
            getattr(state, "db_manager", None),
            api,
            forge,
            record.tenant_user_id,
            record.tenant_org_id,
        )
        if api is None or not token:
            return None
        found = await api.change(watch.repo, watch.pr_number, token)
        conflicted = await api.conflicted(watch.repo, watch.pr_number, token)
        return _Change(
            found.target_branch,
            found.source_branch,
            found.head_sha,
            found.state in ("open", "opened"),
            conflicted,
            found.url,
        )
    access = await github_access_of(state, record, watch.repo)
    if access is None:
        return None
    pull = await github_client.request(
        access, "GET", f"/repos/{watch.repo}/pulls/{watch.pr_number}"
    )
    mergeable = pull.get("mergeable")
    return _Change(
        str((pull.get("base") or {}).get("ref") or ""),
        str((pull.get("head") or {}).get("ref") or ""),
        str((pull.get("head") or {}).get("sha") or ""),
        pull.get("state") == "open",
        None if mergeable is None else not mergeable,
        str(pull.get("html_url") or ""),
    )
