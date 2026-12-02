"""A member's runner as a harness host: the CLI runs on their machine, reached over the
runner's own WebSocket (``runner_hub``)."""

from __future__ import annotations

from typing import Any

from config_engine.sandbox_images import DEFAULT_SANDBOX_IMAGE, HARNESS_TOOLS_IMAGE

from api.services.harness.runner_hub import RUNNER_HUB, RunnerHost
from api.services.harness.runners import online_runner


async def runner_host_for(db_mgr: Any, org_id: str, user_id: str) -> RunnerHost | None:
    """The member's connected runner as a host, if this replica can reach one."""
    runner = await online_runner(db_mgr, org_id, user_id)
    if runner is None:
        return None
    return RUNNER_HUB.host_for(runner.id, DEFAULT_SANDBOX_IMAGE, HARNESS_TOOLS_IMAGE)
