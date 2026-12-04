"""What the platform wrote into a fake sandbox's git gateway file."""

from __future__ import annotations

from api.services.git_gateway_config import CONTENT_VARIABLE
from api.services.git_gateway_env import CAPABILITY_HEADER
from sandbox_driver.fake_driver import FakeSandboxDriver


def gateway_writes(driver: FakeSandboxDriver, session_id: str) -> list[str]:
    """Every gateway file written into ``session_id``'s sandbox, oldest first."""
    return [
        env[CONTENT_VARIABLE]
        for (called, _), env in zip(driver.exec_calls, driver.exec_envs, strict=True)
        if called == session_id and CONTENT_VARIABLE in env
    ]


def capability_in(config: str) -> str:
    return config.split(f"{CAPABILITY_HEADER}: ", 1)[1].split('"', 1)[0]
