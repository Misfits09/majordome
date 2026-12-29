"""Where CI stands on one commit: what a CI wait and a CI webhook both act on."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any, Literal

from agent_core.tools.github_checks import STATUSES_UNREAD, CommitChecks, commit_checks
from agent_core.tools.github_client import GithubError

from api.services.git_credentials import forge_access, resolve_session_git_credentials
from api.services.github_read_access import github_read_access
from api.services.settings import effective_settings
from specifications.interfaces.agent import GithubAccess
from specifications.interfaces.git_host import CiJob, ForgeError
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CiVerdict:
    # "pending" until everything finished, unless something already failed.
    state: Literal["passed", "failed", "pending", "none"]
    failed: tuple[str, ...] = ()
    total: int = 0
    # What could not be read, to say beside the result.
    note: str = ""

    @property
    def settled(self) -> bool:
        return self.state in ("passed", "failed")


def _verdict(failed: list[str], pending: bool, total: int) -> CiVerdict:
    if failed:
        return CiVerdict("failed", tuple(dict.fromkeys(failed)), total)
    if pending:
        return CiVerdict("pending", total=total)
    return CiVerdict("passed" if total else "none", total=total)


def github_verdict(checks: CommitChecks) -> CiVerdict:
    verdict = _verdict(checks.failed, checks.pending, len(checks.checks))
    return verdict if checks.statuses_read else replace(verdict, note=f" {STATUSES_UNREAD}")


def forge_verdict(jobs: list[CiJob]) -> CiVerdict:
    return _verdict(
        [job.name for job in jobs if job.state == "failure"],
        any(job.state == "pending" for job in jobs),
        len(jobs),
    )


async def github_access_of(
    state: Any, record: SessionRecord, repository: str
) -> GithubAccess | None:
    """How to read ``repository`` on GitHub as the session's owner, outside a turn."""
    engine, db_mgr = getattr(state, "git_engine", None), getattr(state, "db_manager", None)
    org, user = record.tenant_org_id, record.tenant_user_id
    if engine is None:
        return None
    preferences = await effective_settings(db_mgr, org, "user_preferences", user)
    bundle = await resolve_session_git_credentials(
        user_id=user,
        org_id=org,
        git_engine=engine,
        db_mgr=db_mgr,
        user_overrides=preferences,
        repo=repository,
    )
    access = await github_read_access(engine, db_mgr, org, bundle, repository)
    return access if access.token else None


async def read_commit_ci(
    state: Any, record: SessionRecord, forge: str, repository: str, sha: str
) -> CiVerdict | None:
    """CI on ``sha``, read as the session's owner; ``None`` when it cannot be read."""
    engine, db_mgr = getattr(state, "git_engine", None), getattr(state, "db_manager", None)
    org, user = record.tenant_org_id, record.tenant_user_id
    if engine is None or not sha:
        return None
    try:
        if forge != "github":
            api = engine.forges.get(forge)
            token, _ = await forge_access(db_mgr, api, forge, user, org)
            if api is None or not token:
                return None
            return forge_verdict(await api.jobs(repository, sha, token))
        access = await github_access_of(state, record, repository)
        if access is None:
            return None
        return github_verdict(await commit_checks(access, repository, sha))
    except (GithubError, ForgeError) as err:
        logger.warning("Could not read the CI of %s at %s: %s", repository, sha[:8], err)
        return None
    except Exception:
        logger.exception("Could not read the CI of %s at %s", repository, sha[:8])
        return None
