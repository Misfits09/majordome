"""Reaching the dedicated MCP runner that hosts command (stdio) servers.

Command servers are arbitrary programs, so they run neither in the API process (next to the
database credentials and the master key) nor in an agent's sandbox (whose image may lack the
tooling, and where the agent could read the server's credentials). They run in the runner pod,
which holds only the secret it shares with the control plane.

A runner serves one organization (``mcp_runner.tenancy``). ``MCP_RUNNER_URL`` is the runner of the
organization that uses it first (or ``MCP_RUNNER_ORG_ID`` on the runner); every further one needs
its own, listed in ``MCP_RUNNERS``.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

import httpx
from mcp import Client
from mcp_runner.client import ExitReport, runner_stdio_transport
from mcp_runner.protocol import is_valid_env_name

from api.services.mcp_connection import client_options
from api.services.mcp_runtime import McpConnector, McpServerTarget

HEALTH_TIMEOUT_SECONDS = 3.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunnerConfig:
    url: str
    token: str


@dataclass(frozen=True)
class RunnerStatus:
    configured: bool
    available: bool
    detail: str


class _InvalidRunners(ValueError):
    """``MCP_RUNNERS`` cannot be used; its message never carries a token."""


def _parse_runners(raw: str) -> dict[str, RunnerConfig]:
    """``{"<organization id>": {"url": ..., "token": ...}}``."""
    try:
        listed = json.loads(raw)
        runners = {
            str(org_id): RunnerConfig(str(entry["url"]).rstrip("/"), str(entry["token"]))
            for org_id, entry in listed.items()
        }
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        raise _InvalidRunners('expected {"<org id>": {"url": "...", "token": "..."}}') from err
    # A server can learn its own runner's token; a shared one would open the other runner too.
    tokens = [runner.token for runner in runners.values()]
    default = os.getenv("MCP_RUNNER_TOKEN", "").strip()
    if len(set(tokens)) != len(tokens) or (default and default in tokens):
        raise _InvalidRunners("every runner needs a token of its own")
    return runners


def _default_runner() -> RunnerConfig | None:
    url, token = os.getenv("MCP_RUNNER_URL", "").strip(), os.getenv("MCP_RUNNER_TOKEN", "").strip()
    return RunnerConfig(url.rstrip("/"), token) if url and token else None


def runner_config(org_id: str) -> RunnerConfig | None:
    """The runner of this organization, or ``None`` when command servers are not provided."""
    raw = os.getenv("MCP_RUNNERS", "").strip()
    if raw:
        try:
            own = _parse_runners(raw).get(org_id)
        except _InvalidRunners as err:
            logger.error("MCP_RUNNERS is ignored and command servers are off: %s", err)
            return None
        if own is not None:
            return own
    return _default_runner()


def environment_for(headers: Mapping[str, str]) -> dict[str, str]:
    """The environment of a command server: the stored pairs whose names a shell can export."""
    return {name: value for name, value in headers.items() if is_valid_env_name(name)}


def connect_stdio(
    config: RunnerConfig, org_id: str, report: ExitReport | None = None
) -> McpConnector:
    def connector(target: McpServerTarget) -> AbstractAsyncContextManager[Client]:
        return Client(
            runner_stdio_transport(
                config.url,
                config.token,
                target.url,
                environment_for(target.headers),
                org_id=org_id,
                server_id=target.server_id,
                setup=target.setup or None,
                exit_report=report,
            ),
            **client_options(),
        )

    return connector


async def runner_status(org_id: str) -> RunnerStatus:
    """Whether this organization's command servers can run now."""
    config = runner_config(org_id)
    if config is None:
        return RunnerStatus(False, False, "The MCP runner is not deployed for this installation.")
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{config.url}/v1/serves",
                params={"org_id": org_id},
                headers={"Authorization": f"Bearer {config.token}"},
            )
        response.raise_for_status()
        answer = response.json()
    except (httpx.HTTPError, ValueError) as err:
        return RunnerStatus(True, False, f"The MCP runner is not answering: {err}")
    if not answer.get("serves"):
        return RunnerStatus(True, False, str(answer.get("detail") or "Not available."))
    return RunnerStatus(True, True, "The MCP runner is running.")
