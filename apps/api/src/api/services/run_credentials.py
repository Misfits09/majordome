"""The values a mission run's caller supplies for its MCP servers (``mission_run_credentials``).

An administrator marks a header (or a command server's variable) as provided by the caller; the
platform then holds no value for it and offers the server only to a run whose caller gave one. The
values are sealed as they arrive, kept beside the run and never on it: not in the event, the prompt,
the session or a log. They are deleted as the run ends; a sweep deletes what a crash left behind.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, ClassVar

from config_engine.crypto import CredentialCipher
from sqlalchemy import delete, or_, select, update

from api.db.models import MissionDelayedRunModel, MissionRunCredentialModel, MissionRunModel

_cipher = CredentialCipher()

# Nothing is swept this soon: the values are stored just before the run they are for.
SWEEP_GRACE_SECONDS = 15 * 60
# No run needs its values longer, whatever its state says.
MAX_AGE_SECONDS = 7 * 24 * 3600
MAX_VALUES_CHARS = 32_000

# {server id: {"endpoint": where the server was when the caller gave them, "values": {name: sealed}}}
Sealed = dict[str, dict[str, Any]]


def caller_value_names(auth: Mapping[str, Any]) -> list[str]:
    """The headers (or variables) of a server that a run's caller provides."""
    return [h["name"] for h in auth.get("headers") or [] if h.get("caller_provided")]


def seal(endpoint: str, values: Mapping[str, str]) -> dict[str, Any]:
    return {"endpoint": endpoint, "values": {k: _cipher.encrypt(v) for k, v in values.items()}}


def apply_caller_values(
    auth: dict[str, Any], endpoint: str, given: dict[str, Any] | None
) -> dict[str, Any] | None:
    """``auth`` with the caller's values, or ``None`` when one is missing, or when the server moved
    since: a value given for one host is never sent to another."""
    if given is None or given.get("endpoint") != endpoint:
        return None
    values = given.get("values") or {}
    headers: list[dict[str, Any]] = []
    for header in auth.get("headers") or []:
        if not header.get("caller_provided"):
            headers.append(header)
        elif header["name"] in values:
            headers.append({**header, "value": values[header["name"]], "is_secret": True})
        else:
            return None
    return {**auth, "headers": headers}


def plain_values(given: dict[str, Any]) -> tuple[str, ...]:
    """The caller's values in clear, for masking them in what the server answers."""
    return tuple(_cipher.decrypt(v) for v in (given.get("values") or {}).values())


class RunCredentialStore:
    """Sealed values in PostgreSQL (tenant-scoped); a process-local dict without a database."""

    # run id -> (organization, mission, sealed values, stored at)
    _MEMORY: ClassVar[dict[str, tuple[str, str, Sealed, int]]] = {}

    def __init__(self, db_mgr: Any) -> None:
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )

    def _holds(self, org_id: str, run_id: str) -> bool:
        held = self._MEMORY.get(run_id)
        return held is not None and held[0] == org_id

    async def put(self, org_id: str, mission_id: str, run_id: str, sealed: Sealed) -> None:
        now = int(time.time())
        if self._db is None:
            self._MEMORY[run_id] = (org_id, mission_id, deepcopy(sealed), now)
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.merge(
                MissionRunCredentialModel(
                    run_id=run_id,
                    org_id=org_id,
                    mission_id=mission_id,
                    sealed=sealed,
                    created_at=now,
                )
            )

    async def get(self, org_id: str, run_id: str) -> Sealed:
        if self._db is None:
            held = self._MEMORY.get(run_id)
            return deepcopy(held[2]) if held is not None and held[0] == org_id else {}
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(MissionRunCredentialModel, run_id)
            return dict(row.sealed) if row is not None and row.org_id == org_id else {}

    async def move(self, org_id: str, run_id: str, to_run_id: str) -> None:
        """Hand the values to the run that takes this one's place (a postponed run)."""
        if self._db is None:
            if self._holds(org_id, run_id):
                self._MEMORY[to_run_id] = self._MEMORY.pop(run_id)
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(MissionRunCredentialModel)
                .where(
                    MissionRunCredentialModel.run_id == run_id,
                    MissionRunCredentialModel.org_id == org_id,
                )
                .values(run_id=to_run_id)
            )

    async def delete(self, org_id: str, run_id: str) -> None:
        if self._db is None:
            if self._holds(org_id, run_id):
                del self._MEMORY[run_id]
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                delete(MissionRunCredentialModel).where(
                    MissionRunCredentialModel.run_id == run_id,
                    MissionRunCredentialModel.org_id == org_id,
                )
            )

    async def sweep(self, admin_db: Any, now: float | None = None) -> None:
        """Delete the values whose run neither waits nor runs, on the schema-owner connection."""
        if self._db is None or admin_db is None:
            return
        moment = int(now if now is not None else time.time())
        row = MissionRunCredentialModel
        running = select(MissionRunModel.id).where(
            MissionRunModel.status.in_(("running", "paused"))
        )
        async with admin_db.session() as session:
            await session.execute(
                delete(row).where(
                    or_(
                        row.created_at < moment - MAX_AGE_SECONDS,
                        (row.created_at < moment - SWEEP_GRACE_SECONDS)
                        & row.run_id.not_in(running)
                        & row.run_id.not_in(select(MissionDelayedRunModel.id)),
                    )
                )
            )
