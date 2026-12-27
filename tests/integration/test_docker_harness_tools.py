"""On a real Docker, the harness tools volume is complete when a sandbox mounts it: two sessions
filling it at once, or a copy cut short, must not leave a sandbox without its CLIs."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import docker
import pytest
from majordome_runner.hosts import HARNESS_TOOLS_FILL as RUNNER_FILL
from sandbox_driver.docker_driver import HARNESS_TOOLS_FILL, DockerSandboxDriver

# Any image with ``sh``, ``flock`` and ``find``.
IMAGE = os.getenv("MAJORDOME_DOCKER_TOOLS_IMAGE", "python:3.12-slim")
_HAS_IMAGE = bool(shutil.which("docker")) and (
    subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0
)


def test_the_runner_fills_its_volume_as_the_platform_does() -> None:
    assert RUNNER_FILL == HARNESS_TOOLS_FILL


@pytest.fixture
def tools_image() -> Iterator[str]:
    client = docker.from_env()
    repository = f"majordome-test-tools-{uuid.uuid4().hex[:8]}"
    # Large enough that a second start arrives while the first still copies.
    builder = client.containers.run(
        IMAGE,
        [
            "sh",
            "-c",
            "mkdir -p /opt/majordome-harness/bin && cd /opt/majordome-harness && "
            "dd if=/dev/urandom of=bin/cli bs=1M count=120 2>/dev/null && ln -s cli bin/link",
        ],
        detach=True,
    )
    try:
        builder.wait()
        builder.commit(repository, "1")
        yield f"{repository}:1"
    finally:
        builder.remove(force=True)
        for volume in client.volumes.list(filters={"label": "majordome.managed=true"}):
            image_id = client.images.get(f"{repository}:1").id.split(":")[-1][:32]
            if volume.name.endswith(image_id):
                volume.remove(force=True)
        client.images.remove(f"{repository}:1", force=True)


def _seen(client: docker.DockerClient, volume: str) -> str:
    """What a sandbox that mounts the volume now finds."""
    output = client.containers.run(
        IMAGE,
        ["sh", "-c", "wc -c < /tools/bin/link"],
        volumes={volume: {"bind": "/tools", "mode": "ro"}},
        remove=True,
        network_mode="none",
    )
    return str(output.decode().strip())


@pytest.mark.skipif(not _HAS_IMAGE, reason=f"needs Docker and {IMAGE}")
def test_a_sandbox_never_mounts_a_half_filled_tools_volume(tools_image: str) -> None:
    client = docker.from_env()
    driver = DockerSandboxDriver(client=client)
    complete = str(120 * 1024 * 1024)

    def start(_: int) -> str:
        return _seen(client, driver._sync_harness_tools(tools_image))

    with ThreadPoolExecutor(3) as sessions:
        assert list(sessions.map(start, range(3))) == [complete] * 3

    # A copy cut short (the host stopped): the files are partly there and nothing marks them.
    volume = driver._sync_harness_tools(tools_image)
    client.containers.run(
        IMAGE,
        ["sh", "-c", "rm /tools/.complete && : > /tools/bin/cli"],
        volumes={volume: {"bind": "/tools", "mode": "rw"}},
        remove=True,
        network_mode="none",
    )
    assert start(0) == complete
