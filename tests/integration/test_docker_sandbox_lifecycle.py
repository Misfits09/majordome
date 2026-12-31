"""Integration test for DockerSandboxDriver verifying container lifecycle and volume persistence."""

import time
import uuid

import pytest
from agent_core.tools import tier2
from agent_core.tools.patch_files import apply_patch_files
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.workspace import workspace_path

from specifications.interfaces.sandbox import (
    ResourceLimits,
    SandboxStatus,
    WorkspaceSpec,
)


@pytest.mark.asyncio
async def test_docker_sandbox_lifecycle_and_volume_persistence() -> None:
    session_id = f"test_{uuid.uuid4().hex[:8]}"
    driver = DockerSandboxDriver(default_image="python:3.12-slim")

    spec = WorkspaceSpec(
        session_id=session_id,
        tenant_org_id="org_test",
        tenant_user_id="user_test",
        container_image="python:3.12-slim",
        resources=ResourceLimits(cpu_cores=1.0, memory_limit="1Gi"),
    )

    try:
        # 1. Ensure workspace creates volume and starts in hibernated state
        await driver.ensure_workspace(spec)
        status = await driver.get_status(session_id)
        assert status == SandboxStatus.HIBERNATED

        # 2. Start sandbox container
        await driver.start_sandbox(session_id)
        status = await driver.get_status(session_id)
        assert status == SandboxStatus.RUNNING

        # 3. Command execution verification
        cmd_result = await driver.exec_command(
            session_id=session_id,
            command="python3 -c \"print('hello from sandbox')\"",
        )
        assert cmd_result.exit_code == 0
        assert cmd_result.stdout == "hello from sandbox\n"
        assert cmd_result.duration_ms > 0

        # 4. Write data to volume via exec and write_file API
        exec_write = await driver.exec_command(
            session_id=session_id,
            command='echo "majordome-v1" > /workspace/session_data.txt',
        )
        assert exec_write.exit_code == 0

        await driver.write_file(
            session_id=session_id,
            path="config.py",
            content="API_VERSION = 1\nDEBUG = True\n",
        )

        read_config = await driver.read_file(session_id=session_id, path="config.py")
        assert read_config == "API_VERSION = 1\nDEBUG = True\n"

        # Sliced read verification
        line1 = await driver.read_file(
            session_id=session_id, path="config.py", start_line=1, end_line=1
        )
        assert line1 == "API_VERSION = 1\n"

        # 5. Hibernate container (compute = 0, container destroyed, volume retained)
        await driver.hibernate_sandbox(session_id)
        status = await driver.get_status(session_id)
        assert status == SandboxStatus.HIBERNATED

        # 6. Resume sandbox container and verify volume persistence
        await driver.start_sandbox(session_id)
        status = await driver.get_status(session_id)
        assert status == SandboxStatus.RUNNING

        persisted_content = await driver.read_file(session_id=session_id, path="session_data.txt")
        assert persisted_content.strip() == "majordome-v1"

        persisted_config = await driver.read_file(session_id=session_id, path="config.py")
        assert persisted_config == "API_VERSION = 1\nDEBUG = True\n"

        # 7. Apply patch test
        patch = (
            "--- config.py\n"
            "+++ config.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-API_VERSION = 1\n"
            "+API_VERSION = 2\n"
            " DEBUG = True\n"
        )
        patch_applied = await driver.apply_patch(
            session_id=session_id,
            path="config.py",
            patch_content=patch,
        )
        assert patch_applied is True

        patched_config = await driver.read_file(session_id=session_id, path="config.py")
        assert "API_VERSION = 2\n" in patched_config

        # 8. Directory tree listing
        file_tree = await driver.list_files(session_id=session_id, directory="/workspace")
        file_paths = [f.path for f in file_tree]
        assert any("session_data.txt" in p for p in file_paths)
        assert any("config.py" in p for p in file_paths)

    finally:
        # 9. Clean up workspace and volume
        await driver.destroy_workspace(session_id)
        final_status = await driver.get_status(session_id)
        assert final_status == SandboxStatus.DESTROYED


@pytest.mark.asyncio
async def test_an_edit_through_a_link_changes_the_file_it_names() -> None:
    session_id = f"test_{uuid.uuid4().hex[:8]}"
    driver = DockerSandboxDriver(default_image="python:3.12-slim")
    try:
        await driver.ensure_workspace(
            WorkspaceSpec(
                session_id=session_id,
                tenant_org_id="org_test",
                tenant_user_id="user_test",
                container_image="python:3.12-slim",
                resources=ResourceLimits(cpu_cores=1.0, memory_limit="512Mi"),
            )
        )
        await driver.start_sandbox(session_id)
        await driver.exec_command(
            session_id,
            "echo one > AGENTS.md && chmod 640 AGENTS.md && ln -s AGENTS.md CLAUDE.md && "
            "mkdir docs && echo kept > docs/a.md && ln -s docs guide",
        )

        edited, _ = await tier2.file_edit(driver, session_id, "CLAUDE.md", "one", "two")
        patched, _ = await apply_patch_files(
            driver, session_id, "@@ -1 +1 @@\n-two\n+three\n", "CLAUDE.md", workspace_path
        )

        over_folder, _ = await tier2.file_write(driver, session_id, "guide", "text")

        assert "Successfully" in edited and "successfully" in patched, (edited, patched)
        assert "it is a folder" in over_folder, over_folder
        state = await driver.exec_command(
            session_id, "readlink CLAUDE.md; stat -c %a AGENTS.md; cat AGENTS.md docs/a.md"
        )
        assert state.stdout == "AGENTS.md\n640\nthree\nkept\n"
    finally:
        await driver.destroy_workspace(session_id)


async def test_an_idle_sandbox_is_paused_unless_someone_still_uses_it() -> None:
    idle, held, working = (f"test_{uuid.uuid4().hex[:8]}" for _ in range(3))
    driver = DockerSandboxDriver(default_image="python:3.12-slim")
    sessions = (idle, held, working)
    try:
        for session_id in sessions:
            await driver.ensure_workspace(
                WorkspaceSpec(
                    session_id=session_id,
                    tenant_org_id="org_test",
                    tenant_user_id="user_test",
                    container_image="python:3.12-slim",
                    resources=ResourceLimits(cpu_cores=0.5, memory_limit="256Mi"),
                )
            )
            await driver.start_sandbox(session_id)
            await driver.write_file(session_id, "kept.txt", session_id)

        assert await driver.pause_inactive_sandboxes(3600) == []
        # Used on another replica a moment ago, which this one only knows from the database.
        now = time.time()
        for session_id in sessions:
            driver._last_activity[session_id] = now - 7200
        elsewhere = dict.fromkeys(sessions, now)
        assert await driver.pause_inactive_sandboxes(3600, session_idleness=elsewhere) == []

        driver.hold_awake(held, 600)
        paused = await driver.pause_inactive_sandboxes(3600, active_sessions={working})

        assert paused == [idle]
        states = {s: await driver.get_status(s) for s in sessions}
        assert states == {
            idle: SandboxStatus.HIBERNATED,
            held: SandboxStatus.RUNNING,
            working: SandboxStatus.RUNNING,
        }
        await driver.start_sandbox(idle)
        assert await driver.read_file(idle, "kept.txt") == idle
    finally:
        for session_id in sessions:
            await driver.destroy_workspace(session_id)
