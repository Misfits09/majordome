"""A session's command environment: its sandbox type's variables and the ones the agent set.

Drivers keep both layers in memory only, so every turn hands them over again: a restart or
another API replica then runs the session's commands with the same variables.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from config_engine.crypto import CredentialCipher

from api.db.session import DatabaseSessionManager
from api.services.sandbox_catalogue import SandboxCatalogue, SandboxEntry, entry_environment
from specifications.interfaces.sandbox import (
    SESSION_ENV_AGENT,
    SESSION_ENV_SANDBOX_TYPE,
    SandboxDriverProtocol,
)
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol

logger = logging.getLogger(__name__)

AGENT_ENV_KEY = "agent_env"
# The sandbox type the session's sandbox was last given the variables of.
APPLIED_TYPE_KEY = "sandbox_type_applied"


def agent_env_of(metadata: Mapping[str, Any]) -> dict[str, str]:
    """The variables the agent set with ``env_set`` in earlier turns."""
    stored = metadata.get(AGENT_ENV_KEY)
    if not isinstance(stored, dict):
        return {}
    return {str(name): str(value) for name, value in stored.items()}


def sandbox_type_env(entry: SandboxEntry | None) -> dict[str, str]:
    """The sandbox type's variables, secrets decrypted; none when they cannot be opened."""
    if entry is None or not entry.env:
        return {}
    try:
        return entry_environment(entry, CredentialCipher())
    except Exception:
        # A rotated master key without re-sealing: commands run without the type's variables
        # rather than the turn failing, and the operator sees why.
        logger.warning("Cannot decrypt the variables of sandbox type %s", entry.id)
        return {}


def secret_values(entry: SandboxEntry | None) -> tuple[str, ...]:
    """The values of the sandbox type's secret variables: what redaction removes exactly."""
    if entry is None:
        return ()
    names = {str(v.get("name")) for v in entry.env if v.get("secret")}
    return tuple(value for name, value in sandbox_type_env(entry).items() if name in names)


def apply_session_env(
    driver: SandboxDriverProtocol | None,
    session_id: str,
    entry: SandboxEntry | None,
    metadata: Mapping[str, Any],
) -> None:
    """Hand the session's two variable layers to the driver for this turn's commands."""
    if driver is None:
        return
    driver.set_session_env_layer(session_id, SESSION_ENV_SANDBOX_TYPE, sandbox_type_env(entry))
    driver.set_session_env_layer(session_id, SESSION_ENV_AGENT, agent_env_of(metadata))


async def restore_session_env(
    driver: SandboxDriverProtocol, db_mgr: DatabaseSessionManager | None, record: SessionRecord
) -> None:
    """The variables of a running sandbox, for a shell opened outside any turn: this process may
    never have been given them, or hold those of an earlier turn."""
    if record.is_processing and driver.has_session_env(record.session_id):
        return  # a turn at work here sets them itself
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    catalogue, org = SandboxCatalogue(db_mgr), record.tenant_org_id
    chosen = metadata.get(APPLIED_TYPE_KEY) or metadata.get("sandbox_id")
    # Every team's type: the sandbox already runs with it.
    entry = await catalogue.resolve(org, sandbox_id=chosen, teams=None) if chosen else None
    entry = entry or await catalogue.resolve(org, image=record.container_image or None)
    apply_session_env(driver, record.session_id, entry, metadata)


async def remember_agent_env(
    store: SessionStoreProtocol, session_id: str, org_id: str, env: dict[str, str]
) -> None:
    """Record the agent's variables on the session so later turns' commands get them."""

    def record(session: SessionRecord) -> None:
        metadata = dict(session.metadata) if isinstance(session.metadata, dict) else {}
        if env:
            metadata[AGENT_ENV_KEY] = dict(env)
        else:
            metadata.pop(AGENT_ENV_KEY, None)
        session.metadata = metadata

    await store.mutate_session(session_id, org_id, record)
