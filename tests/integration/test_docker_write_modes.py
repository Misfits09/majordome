"""Writing a file through the Docker driver keeps what the file was, and a new one is usable.

A write builds the new content beside the file and renames it over, so the mode has to be
carried across: an edited script once lost its executable bit, and the non-root agent could not
change a file it had just written.
"""

from __future__ import annotations

import shutil
import subprocess
import uuid

import pytest
from agent_core.tools import tier2
from sandbox_driver.docker_driver import DockerSandboxDriver

from specifications.interfaces.sandbox import WorkspaceSpec

IMAGE = "majordome-sandbox:dev"
pytestmark = pytest.mark.skipif(
    not shutil.which("docker")
    or subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0,
    reason=f"needs Docker and {IMAGE}",
)


async def test_an_edit_keeps_the_executable_bit_and_a_new_file_belongs_to_the_agent() -> None:
    driver = DockerSandboxDriver(default_image=IMAGE)
    session = f"modes-{uuid.uuid4().hex[:8]}"
    await driver.ensure_workspace(
        WorkspaceSpec(session, "o", "u", container_image=IMAGE, require_non_root=True)
    )
    try:
        await driver.start_sandbox(session)
        await driver.exec_command(
            session, "printf '#!/bin/sh\\necho v1\\n' > run.sh && chmod 755 run.sh"
        )

        await driver.write_file(session, "run.sh", "#!/bin/sh\necho v2\n")
        await driver.write_file(session, "nested/new.txt", "hello\n")
        checks = await driver.exec_command(
            session,
            "stat -c '%a %u' run.sh nested/new.txt && ./run.sh && echo more >> nested/new.txt "
            "&& id -u",
        )
    finally:
        await driver.destroy_workspace(session)

    lines = checks.stdout.split()
    assert checks.exit_code == 0, checks.stderr
    uid = lines[-1]
    assert lines[0:2] == ["755", uid], "the script keeps its mode and owner"
    assert lines[2:4] == ["644", uid], "a new file belongs to the sandbox user"
    assert "v2" in checks.stdout, "the edited script still runs"


async def test_a_link_opens_no_file_of_root_to_the_agent() -> None:
    driver = DockerSandboxDriver(default_image=IMAGE)
    session = f"links-{uuid.uuid4().hex[:8]}"
    await driver.ensure_workspace(
        WorkspaceSpec(session, "o", "u", container_image=IMAGE, require_non_root=True)
    )
    try:
        await driver.start_sandbox(session)
        await driver.exec_command(
            session, "echo old > notes && ln -s notes own && ln -s /etc/passwd accounts"
        )

        own, _ = await tier2.file_write(driver, session, "own", "new")
        roots, _ = await tier2.file_write(driver, session, "accounts", "new")
        state = await driver.exec_command(session, "cat notes; readlink accounts; cat /etc/passwd")
    finally:
        await driver.destroy_workspace(session)

    assert "Successfully" in own and "ermission denied" in roots, (own, roots)
    assert state.stdout.startswith("new/etc/passwd\nroot:"), state.stdout
