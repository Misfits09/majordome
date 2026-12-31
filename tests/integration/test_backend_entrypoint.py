"""The backend image's entrypoint leaves root without losing what root wrote."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/docker/entrypoint.backend.sh"
# Debian bookworm, like the image: it has setpriv.
IMAGE = "python:3.12-slim"
DATA = "/var/lib/majordome/attachments"


def _docker(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, check=False, timeout=120
    )


@pytest.fixture
def volume() -> Iterator[str]:
    if shutil.which("docker") is None or _docker("image", "inspect", IMAGE).returncode != 0:
        pytest.skip(f"needs Docker and the {IMAGE} image")
    name = f"majordome-test-{uuid.uuid4().hex[:12]}"
    assert _docker("volume", "create", name).returncode == 0
    yield name
    _docker("volume", "rm", "-f", name)


def _run(volume: str, shell: str, *options: str) -> str:
    """``shell`` through the entrypoint, the volume holding what a root process left there."""
    seeded = _docker(
        "run",
        "--rm",
        "-v",
        f"{volume}:{DATA}",
        IMAGE,
        "sh",
        "-c",
        f"[ -e {DATA}/abc ] || {{ mkdir -p {DATA}/abc && echo kept > {DATA}/abc/file.txt; }}",
    )
    assert seeded.returncode == 0, seeded.stderr
    command = ["docker", "run", "--rm", "-i", "-v", f"{volume}:{DATA}"]
    command += ["-e", f"MAJORDOME_ATTACHMENTS_DIR={DATA}", "-e", "MAJORDOME_RUN_MIGRATIONS=false"]
    command += [*options, IMAGE, "bash", "-c"]
    command += [
        'cat > /tmp/entry.sh && chmod 755 /tmp/entry.sh && exec /tmp/entry.sh sh -c "$0"',
        shell,
    ]
    ran = subprocess.run(
        command, input=SCRIPT.read_text(), capture_output=True, text=True, check=False, timeout=120
    )
    assert ran.returncode == 0, ran.stderr
    return ran.stdout


def test_files_written_as_root_can_be_changed_by_the_unprivileged_user(volume: str) -> None:
    out = _run(
        volume,
        f"id -u; cat {DATA}/abc/file.txt; echo new > {DATA}/abc/second.txt && rm {DATA}/abc/file.txt"
        " && echo changed",
    )

    assert out.splitlines()[-3:] == ["10001", "kept", "changed"]


def test_the_api_stays_root_when_asked_to(volume: str) -> None:
    out = _run(volume, f"id -u; stat -c %u {DATA}/abc", "-e", "MAJORDOME_RUN_AS_ROOT=true")

    assert out.splitlines()[-2:] == ["0", "0"]


def test_the_docker_socket_stays_usable(volume: str) -> None:
    socket = "/var/run/docker.sock"
    out = _run(
        volume,
        f"id -u; [ -w {socket} ] && echo usable",
        "-v",
        f"{socket}:{socket}",
    )

    assert out.splitlines()[-2:] == ["10001", "usable"]


def test_it_stays_root_rather_than_lose_its_files(volume: str) -> None:
    # A filesystem that refuses chown: here, the container may not do it.
    out = _run(volume, "id -u", "--cap-drop", "CHOWN")

    assert out.splitlines()[-1] == "0"
