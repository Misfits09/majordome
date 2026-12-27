"""A member's runner as a harness host: the CLI runs on their machine, reached over the
runner's own WebSocket (``runner_hub``)."""

from __future__ import annotations

from typing import Any

from config_engine.sandbox_images import DEFAULT_SANDBOX_IMAGE, HARNESS_TOOLS_IMAGE

from api.services.harness.runner_hub import RUNNER_HUB, RunnerHost
from api.services.harness.runners import online_runners


async def runner_host_for(
    db_mgr: Any, org_id: str, user_id: str, login: str = ""
) -> RunnerHost | None:
    """The member's connected runner as a host, if this replica can reach one.

    A runner connected to another replica cannot be driven from this one, so it is no host
    here, whatever the database says of it.
    """
    for runner in await online_runners(db_mgr, org_id, user_id):
        host = RUNNER_HUB.host_for(runner.id, DEFAULT_SANDBOX_IMAGE, HARNESS_TOOLS_IMAGE, login)
        if host is not None:
            return host
    return None
