"""The sandbox's git gateway configuration file, written and renewed by the platform.

Every git process of a sandbox (the native agent's commands, a harness CLI's own shell, the
cockpit terminal) reads ``GATEWAY_CONFIG_PATH`` through ``include.path``: it rewrites forge URLs
to the gateway and sends the session's read-only capability. The file holds no forge credential;
commits still leave only through ``git_push``.

The platform writes it when a turn configures git, and rewrites it once less than
``RENEW_BEFORE_SECONDS`` of the capability's hour is left: from the turn's heartbeat, before a
platform tool call and when a terminal opens. Grants are held in this process's memory, like the
driver's per-session environment they replace; a replica that holds none writes nothing, and the
next turn writes again.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from git_engine.gitlab import GitLabSettings

from api.auth import git_gateway_token
from api.services.git_gateway_env import (
    GATEWAY_CONFIG_DIR,
    GATEWAY_CONFIG_PATH,
    sandbox_git_config,
)
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus

logger = logging.getLogger(__name__)

# The configuration travels in this variable of the one command that writes it, so the
# capability is never part of a command line a driver or a trace could record.
CONTENT_VARIABLE = "MAJORDOME_GIT_GATEWAY_CONFIG"
WRITE = (
    f'umask 077 && mkdir -p "{GATEWAY_CONFIG_DIR}" && '
    f'printf %s "${CONTENT_VARIABLE}" > "{GATEWAY_CONFIG_PATH}.tmp" && '
    f'mv -f "{GATEWAY_CONFIG_PATH}.tmp" "{GATEWAY_CONFIG_PATH}"'
)
# ``include.path`` of a missing file is ignored, so git works (without the gateway) whether or not
# the file is there. Replaced, never added twice.
INCLUDE_SETUP = (
    f"git config --global --replace-all include.path '{GATEWAY_CONFIG_PATH.replace('$HOME', '~')}'"
    " 'git-gateway\\.conf$'"
)
HIDE = f'rm -f "{GATEWAY_CONFIG_PATH}"'
WRITE_TIMEOUT_SECONDS = 15


@dataclass
class _Grant:
    org_id: str
    user_id: str
    api_url: str
    valid_until: float = 0.0


_grants: dict[str, _Grant] = {}


def _due(grant: _Grant) -> bool:
    return grant.valid_until - time.time() <= git_gateway_token.RENEW_BEFORE_SECONDS


async def _write(driver: SandboxDriverProtocol, session_id: str, grant: _Grant) -> bool:
    capability = git_gateway_token.mint(session_id, grant.org_id, grant.user_id)
    content = sandbox_git_config(capability, grant.api_url, GitLabSettings.from_env().url)
    result = await driver.exec_command(
        session_id,
        WRITE,
        timeout_seconds=WRITE_TIMEOUT_SECONDS,
        env={CONTENT_VARIABLE: content},
    )
    if result.exit_code != 0:
        logger.warning("Could not write the git gateway configuration of %s", session_id)
        # Tried again in a minute, not at every heartbeat.
        grant.valid_until = time.time() + git_gateway_token.RENEW_BEFORE_SECONDS + 60
        return False
    grant.valid_until = time.time() + git_gateway_token.GIT_GATEWAY_TTL_SECONDS
    return True


async def write_gateway_config(
    driver: SandboxDriverProtocol, session_id: str, *, org_id: str, user_id: str, api_url: str
) -> bool:
    """Write the file with a fresh capability for ``user_id`` and keep renewing it."""
    grant = _Grant(org_id, user_id, api_url)
    _grants[session_id] = grant
    return await _write(driver, session_id, grant)


async def renew_gateway_config(
    driver: SandboxDriverProtocol | None, session_id: str, *, force: bool = False
) -> None:
    """Rewrite the file when its capability nears its end (or ``force``), for the member the
    session's git was last configured for. Never starts a sandbox and never raises."""
    grant = _grants.get(session_id)
    if driver is None or grant is None or not (force or _due(grant)):
        return
    try:
        if await driver.get_status(session_id) == SandboxStatus.RUNNING:
            await _write(driver, session_id, grant)
    except Exception as err:
        logger.warning("Could not renew the git gateway configuration of %s: %s", session_id, err)


async def ensure_gateway_config(
    driver: SandboxDriverProtocol, session_id: str, *, org_id: str, user_id: str, api_url: str
) -> None:
    """A valid file for a sandbox this process may not have configured (a terminal after a
    restart): written for ``user_id`` when no grant is held here, renewed when due."""
    if session_id not in _grants:
        _grants[session_id] = _Grant(org_id, user_id, api_url)
    await renew_gateway_config(driver, session_id)
