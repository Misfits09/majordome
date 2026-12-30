"""A workspace that refuses the kept plan: the failure is logged, the agent is told and the
copy stays with the session."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from api.services.repository_skills import REPOSITORY_SKILLS_KEY
from sandbox_driver.exceptions import SandboxError
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import SandboxStatus
from tests.turn_harness import run_turn

pytestmark = pytest.mark.asyncio

PLAN = "- [ ] Port the parser, then the printer"


class RefusingDriver(FakeSandboxDriver):
    """Takes every file but the plan."""

    async def write_file(
        self, session_id: str, path: str, content: str, overwrite: bool = True
    ) -> None:
        if path.endswith("PLAN.md"):
            raise SandboxError("No space left on device")
        await super().write_file(session_id, path, content, overwrite)


@pytest.mark.parametrize("already_running", [True, False], ids=["running", "started by a tool"])
async def test_a_plan_that_cannot_be_restored_is_said_and_kept(
    already_running: bool, caplog: pytest.LogCaptureFixture
) -> None:
    org = f"plan_{already_running}".lower()
    driver = RefusingDriver()
    if already_running:
        await driver.start_sandbox(f"session_{org}")
        assert await driver.get_status(f"session_{org}") == SandboxStatus.RUNNING

    with caplog.at_level(logging.WARNING):
        outcome = await run_turn(
            org,
            driver=driver,
            metadata={"plan_md": PLAN},
            script=[("bash_exec", {"command": "true"})],
        )

    assert f"Could not restore .majordome/PLAN.md of session session_{org}" in caplog.text
    told = "\n".join(str(request.messages) for request in outcome.model.requests)
    assert "could not be written back to the workspace" in told
    assert "Port the parser" in told
    assert outcome.session.metadata["plan_md"] == PLAN


async def test_a_repository_skill_the_sandbox_cannot_read_is_not_called_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Unreadable(FakeSandboxDriver):
        async def read_file(self, session_id: str, path: str, *args: Any, **kwargs: Any) -> str:
            if path.endswith("SKILL.md"):
                raise SandboxError("the daemon did not answer")
            return await super().read_file(session_id, path, *args, **kwargs)

    skill = {"path": "app/.majordome/skills/release/SKILL.md", "description": "Cut a release"}
    outcome = await run_turn(
        "unreadable_skill",
        driver=Unreadable(),
        metadata={REPOSITORY_SKILLS_KEY: {"release": skill}},
        script=[("execute_skill", {"skill_name": "release", "arguments": {}})],
    )

    results = "\n".join(str(request.messages) for request in outcome.model.requests)
    assert "could not be read from the repository" in results
    assert "Skill 'release' not found" not in results
    assert "session_unreadable_skill" in caplog.text
