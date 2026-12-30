"""Members' runners: their own machine or VM running harness CLIs with their own sign-in."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import select, update

from api.db.models import HarnessRunnerModel
from api.services.memberships import was_removed
from api.services.settings import effective_settings

# A runner that has not been heard from for this long is offline.
PRESENCE_SECONDS = 90


@dataclass(frozen=True)
class RunnerInfo:
    id: str
    user_id: str
    org_id: str
    name: str
    version: str
    isolation: str
    capabilities: dict[str, Any]
    connected_replica: str
    last_seen_at: int
    created_at: int
    # The latest plan usage its CLI reported, per harness kind.
    quota: dict[str, Any] = field(default_factory=dict)

    @property
    def online(self) -> bool:
        return bool(self.connected_replica) and time.time() - self.last_seen_at < PRESENCE_SECONDS


def _info(row: HarnessRunnerModel) -> RunnerInfo:
    return RunnerInfo(
        id=row.id,
        user_id=row.user_id,
        org_id=row.org_id,
        name=row.name,
        version=row.version or "",
        isolation=row.isolation or "container",
        capabilities=dict(row.capabilities or {}),
        connected_replica=row.connected_replica or "",
        last_seen_at=int(row.last_seen_at or 0),
        created_at=int(row.created_at or 0),
        quota=dict(getattr(row, "quota", None) or {}),
    )


# Runners of a deployment without a database (development, the in-memory test stack).
_memory: dict[str, HarnessRunnerModel] = {}


def _has_db(db_mgr: Any) -> bool:
    return db_mgr is not None and getattr(db_mgr, "session_factory", None) is not None


async def member_runners(db_mgr: Any, org_id: str, user_id: str) -> list[RunnerInfo]:
    """The member's runners that were not revoked, newest first."""
    if not _has_db(db_mgr):
        rows = [
            r
            for r in _memory.values()
            if r.org_id == org_id and r.user_id == user_id and r.revoked_at is None
        ]
        return [_info(r) for r in sorted(rows, key=lambda r: r.created_at, reverse=True)]
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.execute(
            select(HarnessRunnerModel)
            .where(
                HarnessRunnerModel.org_id == org_id,
                HarnessRunnerModel.user_id == user_id,
                HarnessRunnerModel.revoked_at.is_(None),
            )
            .order_by(HarnessRunnerModel.created_at.desc())
        )
        return [_info(row) for row in rows.scalars()]


async def online_runners(db_mgr: Any, org_id: str, user_id: str) -> list[RunnerInfo]:
    """The member's runners connected now, to any replica, the most recently seen first."""
    online = [r for r in await member_runners(db_mgr, org_id, user_id) if r.online]
    return sorted(online, key=lambda r: r.last_seen_at, reverse=True)


async def online_runner(db_mgr: Any, org_id: str, user_id: str) -> RunnerInfo | None:
    """The member's runner that is connected now (the most recently seen)."""
    online = await online_runners(db_mgr, org_id, user_id)
    return online[0] if online else None


async def isolation_problem(db_mgr: Any, org_id: str, isolation: str) -> str | None:
    """Why a runner reporting ``isolation`` may not take jobs, or ``None``.

    Without a container an agent's commands run with the member's own permissions on their
    machine, so the organization has to allow it (``harness.runner_native_allowed``).
    """
    if isolation == "container":
        return None
    settings = await effective_settings(db_mgr, org_id, "harness")
    if isolation == "native" and settings.get("runner_native_allowed"):
        return None
    return (
        "This organization only accepts runners that run jobs in a container: start the runner "
        "without --native (Docker or Podman must be installed)."
    )


TOKEN_PREFIX = "rcrun_"


@dataclass(frozen=True)
class RunnerToken:
    org_id: str
    runner_id: str
    secret: str


def format_token(org_id: str, runner_id: str, secret: str) -> str:
    encoded = base64.urlsafe_b64encode(org_id.encode()).decode().rstrip("=")
    return f"{TOKEN_PREFIX}{encoded}.{runner_id}.{secret}"


def parse_token(raw: str) -> RunnerToken | None:
    """The parts of a well-formed runner token (it names its organization), or ``None``."""
    if not raw.startswith(TOKEN_PREFIX):
        return None
    parts = raw[len(TOKEN_PREFIX) :].split(".")
    if len(parts) != 3 or not all(parts):
        return None
    try:
        org_id = base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    return RunnerToken(org_id, parts[1], parts[2]) if org_id else None


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


async def create_runner(
    db_mgr: Any, org_id: str, user_id: str, name: str
) -> tuple[RunnerInfo, str]:
    """A new runner for the member and its token (shown once; only its hash is kept)."""
    runner_id = f"run_{uuid.uuid4().hex[:16]}"
    secret = secrets.token_urlsafe(32)
    row = HarnessRunnerModel(
        id=runner_id,
        org_id=org_id,
        user_id=user_id,
        name=name.strip()[:100] or "My runner",
        secret_hash=_hash(secret),
        version="",
        capabilities={},
        isolation="container",
        connected_replica="",
        last_seen_at=0,
        created_at=int(time.time()),
        revoked_at=None,
    )
    if _has_db(db_mgr):
        async with db_mgr.session(tenant_org_id=org_id) as session:
            session.add(row)
    else:
        _memory[runner_id] = row
    return _info(row), format_token(org_id, runner_id, secret)


async def _row(db_mgr: Any, session: Any, org_id: str, runner_id: str) -> HarnessRunnerModel | None:
    if session is None:
        row = _memory.get(runner_id)
        return row if row is not None and row.org_id == org_id else None
    found = await session.get(HarnessRunnerModel, runner_id)
    return found if isinstance(found, HarnessRunnerModel) and found.org_id == org_id else None


async def revoke_runner(db_mgr: Any, org_id: str, user_id: str, runner_id: str) -> bool:
    """Revoke the member's runner; its token stops working at once."""
    if not _has_db(db_mgr):
        row = await _row(db_mgr, None, org_id, runner_id)
        if row is None or row.user_id != user_id:
            return False
        row.revoked_at = int(time.time())
        return True
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await _row(db_mgr, session, org_id, runner_id)
        if row is None or row.user_id != user_id or row.revoked_at is not None:
            return False
        row.revoked_at = int(time.time())
        return True


async def authenticate(db_mgr: Any, raw: str) -> RunnerInfo | None:
    """The runner a token belongs to, unless it is revoked or does not match."""
    token = parse_token(raw)
    if token is None:
        return None
    if not _has_db(db_mgr):
        row = await _row(db_mgr, None, token.org_id, token.runner_id)
        found = (
            _info(row)
            if row is not None
            and row.revoked_at is None
            and hmac.compare_digest(row.secret_hash, _hash(token.secret))
            else None
        )
        return replace(found, org_id=token.org_id) if found else None
    async with db_mgr.session(tenant_org_id=token.org_id) as session:
        row = await _row(db_mgr, session, token.org_id, token.runner_id)
        if row is None or row.revoked_at is not None:
            return None
        if not hmac.compare_digest(row.secret_hash, _hash(token.secret)):
            return None
        if await was_removed(session, row.user_id, token.org_id):
            return None
        return replace(_info(row), org_id=token.org_id)


async def _update_runner(
    db_mgr: Any, org_id: str, runner_id: str, apply: Callable[[HarnessRunnerModel], None]
) -> None:
    """Apply a change to one runner's row, in the database or the in-memory store."""
    if not _has_db(db_mgr):
        row = await _row(db_mgr, None, org_id, runner_id)
        if row is not None:
            apply(row)
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await _row(db_mgr, session, org_id, runner_id)
        if row is not None:
            apply(row)


async def record_presence(
    db_mgr: Any,
    org_id: str,
    runner_id: str,
    *,
    replica: str,
    version: str | None = None,
    capabilities: dict[str, Any] | None = None,
    isolation: str | None = None,
    leaving: str | None = None,
) -> None:
    """Note that the runner is connected to ``replica`` now ("" once it disconnected, then with
    the replica it is ``leaving``: a runner that connected elsewhere meanwhile stays online)."""
    if leaving is not None and _has_db(db_mgr):
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(HarnessRunnerModel)
                .where(
                    HarnessRunnerModel.id == runner_id,
                    HarnessRunnerModel.org_id == org_id,
                    HarnessRunnerModel.connected_replica == leaving,
                )
                .values(connected_replica="", last_seen_at=int(time.time()))
            )
        return

    def apply(row: HarnessRunnerModel) -> None:
        if leaving is not None and row.connected_replica != leaving:
            return
        row.connected_replica = replica
        row.last_seen_at = int(time.time())
        if version is not None:
            row.version = version[:40]
        if capabilities is not None:
            row.capabilities = capabilities
        if isolation is not None:
            row.isolation = isolation

    await _update_runner(db_mgr, org_id, runner_id, apply)


async def is_removed(db_mgr: Any, org_id: str, runner_id: str) -> bool:
    """Whether the runner was revoked, or its row is gone."""
    if not _has_db(db_mgr):
        row = await _row(db_mgr, None, org_id, runner_id)
        return row is None or row.revoked_at is not None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await _row(db_mgr, session, org_id, runner_id)
        return row is None or row.revoked_at is not None


async def record_runner_quota(
    db_mgr: Any, org_id: str, runner_id: str, kind: str, quota: Mapping[str, Any]
) -> None:
    """Merge what the CLI on the runner reported into its stored plan usage for ``kind``."""

    def apply(row: HarnessRunnerModel) -> None:
        stored = dict(row.quota or {})
        stored[kind] = merge_quota(stored.get(kind), quota)
        row.quota = stored

    await _update_runner(db_mgr, org_id, runner_id, apply)


def merge_quota(stored: Mapping[str, Any] | None, report: Mapping[str, Any]) -> dict[str, Any]:
    """A report's windows over the stored ones (a CLI reports one window at a time)."""
    merged: dict[str, Any] = dict(stored or {})
    windows = dict(merged.get("windows") or {})
    windows.update(dict(report.get("windows") or {}))
    merged.update({k: v for k, v in report.items() if k != "windows"})
    merged["windows"] = windows
    merged.setdefault("as_of", int(time.time()))
    return merged
