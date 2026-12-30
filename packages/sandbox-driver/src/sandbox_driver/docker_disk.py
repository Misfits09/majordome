"""What each Docker sandbox takes of the host's disk, and which one has to be stopped for it.

Docker limits neither a container's own files nor a volume on most storage drivers, so a build that
writes without end fills the disk the platform's database is on as well.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import docker

from sandbox_driver.utils import parse_storage_bytes

logger = logging.getLogger(__name__)

DISK_LIMIT_ENV = "SANDBOX_DOCKER_DISK_LIMIT"
DEFAULT_DISK_LIMIT = "50Gi"
# A workspace over the limit starts again, to be cleaned up: how much more it may take meanwhile.
HEADROOM_BYTES = 1024**3
_GIB = 1024**3
_ENGINE_TIMEOUT_SECONDS = 120
# The engine reads every file of every volume to answer: at most a twentieth of its time.
_REST_PER_SECOND = 20
_REST_SECONDS = 60.0
# The answer's shape changes with later versions of the engine's API.
_API_VERSION = (1, 44)


@dataclass(frozen=True)
class DiskUse:
    # Gone with the container.
    outside: int
    workspace: int
    made_at: float

    @property
    def total(self) -> int:
        return self.outside + self.workspace


def disk_limit() -> int:
    """Bytes a sandbox may take, its workspace included; 0 for no limit."""
    configured = os.getenv(DISK_LIMIT_ENV, "").strip()
    limit = parse_storage_bytes(configured or DEFAULT_DISK_LIMIT)
    if limit is None:
        logger.warning(
            "%s=%r is not a size: using %s", DISK_LIMIT_ENV, configured, DEFAULT_DISK_LIMIT
        )
        limit = parse_storage_bytes(DEFAULT_DISK_LIMIT) or 0
    return limit


def disk_use(client: docker.DockerClient) -> dict[str, DiskUse]:
    """What the running sandboxes take, by session."""
    api = client.api
    own = tuple(int(part) for part in str(api.api_version).split("."))
    version = ".".join(str(part) for part in min(own, _API_VERSION))
    response = api.get(
        f"{api.base_url}/v{version}/system/df",
        params=[("type", "container"), ("type", "volume")],
        timeout=_ENGINE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    measured = response.json()
    volumes = {
        volume["Name"]: max(0, (volume.get("UsageData") or {}).get("Size") or 0)
        for volume in measured.get("Volumes") or ()
    }
    return {
        container["Labels"]["majordome.session.id"]: DiskUse(
            outside=container.get("SizeRw") or 0,
            workspace=sum(volumes.get(name, 0) for name in _workspaces(container)),
            made_at=float(container.get("Created") or 0),
        )
        for container in measured.get("Containers") or ()
        if container.get("State") == "running"
        and (container.get("Labels") or {}).get("majordome.session.id")
    }


def _workspaces(container: dict[str, Any]) -> Iterable[str]:
    for mount in container.get("Mounts") or ():
        if mount.get("Type") == "volume" and mount.get("Destination") == "/workspace":
            yield mount.get("Name", "")


class DiskWatch:
    """Which sandboxes to stop. One is stopped again only after it has grown by the headroom, or
    a workspace over the limit could never be cleaned up; one already over it when this process
    started counts from there, or each restart (and an upgrade) would stop it."""

    def __init__(self) -> None:
        # Whole seconds, as the engine dates containers.
        self._since = int(time.time())
        self._next = 0.0
        self._ceilings: dict[str, int] = {}
        self._seen: set[str] = set()

    def is_due(self) -> bool:
        return time.monotonic() >= self._next

    def measured_in(self, seconds: float) -> None:
        self._next = time.monotonic() + max(_REST_SECONDS, seconds * _REST_PER_SECOND)

    def over(self, uses: dict[str, DiskUse], limit: int) -> dict[str, DiskUse]:
        found: dict[str, DiskUse] = {}
        for session_id, use in uses.items():
            if use.total <= limit:
                self._ceilings.pop(session_id, None)
            elif session_id not in self._seen and use.made_at < self._since:
                self._ceilings[session_id] = use.total + HEADROOM_BYTES
            elif use.total > self._ceilings.get(session_id, limit):
                found[session_id] = use
            self._seen.add(session_id)
        return found

    def stopped(self, session_id: str, use: DiskUse, limit: int) -> None:
        self._ceilings[session_id] = max(limit, use.workspace + HEADROOM_BYTES)


def stopped_notice(use: DiskUse, limit: int) -> str:
    return (
        f"[majordome] The sandbox was stopped to protect its host's disk: it had written "
        f"{use.workspace / _GIB:.1f} GiB in /workspace and {use.outside / _GIB:.1f} GiB elsewhere, "
        f"over the limit of {limit / _GIB:.1f} GiB. /workspace is kept; other files and running "
        "processes are gone. Do not repeat what filled it, and delete what you no longer need "
        "from /workspace."
    )
