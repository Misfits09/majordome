"""Docker Sandbox Driver implementing SandboxDriverProtocol for local execution."""

import asyncio
import contextlib
import functools
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import docker
import docker.errors
import docker.models.containers
import requests
import urllib3

from sandbox_driver import file_io, root_files
from sandbox_driver.blocking import run_blocking, run_to_completion
from sandbox_driver.channel_processes import ChannelProcesses
from sandbox_driver.command_kill import finish_kill, kill_command_script
from sandbox_driver.docker_disk import DiskWatch, disk_limit, disk_use, stopped_notice
from sandbox_driver.docker_egress import (
    EGRESS_STARTS,
    HOST_GATEWAY,
    INSTALLATION_LABEL,
    NETWORK_LABEL,
    POLICY_LABEL,
    NetworkPlan,
    container_age,
    ensure_gate,
    gate_is_current,
    installation_label,
    plan_network,
    policy_id,
    proxy_name,
    remove_container,
    remove_unused_proxies,
    restrict_in_place,
)
from sandbox_driver.exceptions import (
    SandboxError,
    SandboxExecutionError,
    SandboxFilesystemError,
    SandboxNotFoundError,
    SandboxStartError,
    SandboxTimeoutError,
)
from sandbox_driver.exec_stream import (
    BACKGROUND_NOTE,
    ExecStreams,
    killed_for_memory,
    lost_exec,
    memory_kills,
    new_marker_nonce,
)
from sandbox_driver.idle_pause import IdlePauseMixin, latest_use
from sandbox_driver.image_policy import pull_policy_for
from sandbox_driver.liveness import without_live
from sandbox_driver.patcher import apply_unified_diff
from sandbox_driver.process import DockerProcess, shell_command
from sandbox_driver.pty import SHELL_LAUNCHER, DockerPty
from sandbox_driver.replacement import (
    NETWORK,
    SPECIFICATION,
    TOOLS,
    PendingReplacements,
    is_in_use,
    refuse_without_tools,
)
from sandbox_driver.session_env import DEFAULT_SANDBOX_CACHE_ENV, SessionEnvMixin
from sandbox_driver.spec_identity import specification_identity
from sandbox_driver.tracing import traced_exec
from sandbox_driver.utils import (
    CLIENT_DEADLINE_MARGIN_SECONDS,
    KILLED_EXIT_CODE,
    SANDBOX_UID_GID,
    build_list_files_command,
    hit_deadline,
    normalize_workspace_path,
    parse_list_files_output,
    parse_memory_to_bytes,
    sandbox_dropped_capabilities,
    slice_lines,
    wrap_with_deadline,
)
from sandbox_driver.volume_copy import (
    VOLUME_COPY_TIMEOUT_SECONDS,
    archive_script,
    copy_script,
    parse_copy_report,
)
from specifications.interfaces.sandbox import (
    CopiedWorkspace,
    ExecResult,
    FileStat,
    ProcessChannel,
    PtyChannel,
    SandboxDriverProtocol,
    SandboxStatus,
    SessionLivenessCheck,
    WorkspaceSnapshot,
    WorkspaceSnapshotter,
    WorkspaceSpec,
)

logger = logging.getLogger(__name__)

# Where the harness tools are mounted, and the label recording which tools image a container has.
HARNESS_TOOLS_MOUNT = "/opt/majordome-harness"
HARNESS_TOOLS_LABEL = "majordome.harness_tools"
SPECIFICATION_LABEL = "majordome.specification"
# Fills the tools volume once, whoever asks first: the lock serialises those asking at once, and
# the marker is written last, so a copy that was cut short is made again. The runner fills its
# volume with the same script (``majordome_runner.hosts``).
HARNESS_TOOLS_FILL = (
    "flock /target/.lock sh -c '[ -f /target/.complete ] || "
    "{ find /target -mindepth 1 -maxdepth 1 ! -name .lock -exec rm -rf {} + && "
    f"cp -a {HARNESS_TOOLS_MOUNT}/. /target/ && sync && touch /target/.complete; }}'"
)
# The switch back to file tools writing as root, whatever user the sandbox runs as.
FILE_TOOLS_AS_ROOT = "SANDBOX_FILE_TOOLS_AS_ROOT"
# Docker itself ends the stream of a command that left a process behind, two seconds after the
# command. A stream that ends sooner ended because nothing holds it any more.
_DOCKER_DRAIN_SECONDS = 1.9
_STREAM_ERRORS = (
    OSError,
    docker.errors.APIError,
    requests.exceptions.RequestException,
    urllib3.exceptions.HTTPError,
)


class DockerSandboxDriver(
    SessionEnvMixin, IdlePauseMixin, SandboxDriverProtocol, WorkspaceSnapshotter
):
    """Manages ephemeral Docker containers attached to persistent named volumes."""

    def __init__(
        self,
        client: docker.DockerClient | None = None,
        default_image: str = "python:3.12-slim",
    ) -> None:
        self._client: docker.DockerClient = client or docker.from_env()
        self.default_image: str = default_image
        # Which of the installations sharing this Docker host this is; set by the platform.
        self.installation_id: str = ""
        self._specs: dict[str, WorkspaceSpec] = {}
        self._destroyed_sessions: set[str] = set()
        self.inactivity_pause_seconds: float = float(
            os.getenv("SANDBOX_INACTIVITY_PAUSE_SECONDS") or 1800
        )
        self.inactivity_cleanup_seconds: float = float(
            os.getenv("SANDBOX_INACTIVITY_CLEANUP_SECONDS") or 0
        )
        self._last_activity: dict[str, float] = {}
        self._held_until: dict[str, float] = {}
        self._holds: dict[str, dict[str, float]] = {}
        # Serialises container lifecycle operations per session. Without it, two
        # concurrent turns on the same session can both observe "container absent"
        # and race into `containers.run(name=...)`, where the loser gets a 409.
        self._lifecycle_locks: dict[str, asyncio.Lock] = {}
        # Deletions asked for per session: a start that began before one must not outlive it.
        self._deletions: dict[str, int] = {}
        # Memory kills already reported, per session.
        self._memory_kills: dict[str, int] = {}
        self._replacements = PendingReplacements()
        self._disk = DiskWatch()
        # Sandboxes stopped for the disk they took, whose agent has not been told yet.
        self._disk_stops: dict[str, str] = {}

    def _lifecycle_lock(self, session_id: str) -> asyncio.Lock:
        """Return the per-session lifecycle lock, creating it on first use."""
        lock = self._lifecycle_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._lifecycle_locks[session_id] = lock
        return lock

    def hold_awake(self, session_id: str, seconds: float, reason: str = "process") -> None:
        if seconds <= 0:
            if session_id in self._holds:
                self._holds[session_id].pop(reason, None)
                if not self._holds[session_id]:
                    self._holds.pop(session_id, None)
                    self._held_until.pop(session_id, None)
                else:
                    self._held_until[session_id] = max(self._holds[session_id].values())
            else:
                self._held_until.pop(session_id, None)
        else:
            now = time.time()
            self._holds.setdefault(session_id, {})[reason] = now + seconds
            self._held_until[session_id] = max(self._holds[session_id].values())

    def is_held(self, session_id: str) -> bool:
        """Return True if the sandbox is held awake by an active lease."""
        return self._held_until.get(session_id, 0) > time.time()

    def record_activity(self, session_id: str) -> None:
        """Mark recent interaction timestamp to reset inactivity countdown."""
        self._last_activity[session_id] = time.time()

    def _get_volume_name(self, session_id: str) -> str:
        return f"sandbox_vol_{session_id}"

    def _get_container_name(self, session_id: str) -> str:
        return f"sandbox_ctr_{session_id}"

    def _get_gate_name(self, session_id: str) -> str:
        return f"sandbox_net_{session_id}"

    def _sync_get_container(self, session_id: str) -> docker.models.containers.Container | None:
        name = self._get_container_name(session_id)
        try:
            return self._client.containers.get(name)
        except docker.errors.NotFound:
            return None

    async def ensure_workspace(self, spec: WorkspaceSpec) -> None:
        self._specs[spec.session_id] = spec
        self._destroyed_sessions.discard(spec.session_id)
        deletions = self._deletions.get(spec.session_id, 0)
        async with self._lifecycle_lock(spec.session_id):
            self._refuse_deleted(spec.session_id, deletions)
            await run_to_completion(lambda: self._sync_create_volume(spec))

    def _refuse_deleted(self, session_id: str, deletions: int) -> None:
        """Raise when the workspace was deleted since ``deletions`` was read."""
        if self._deletions.get(session_id, 0) != deletions:
            raise SandboxNotFoundError(f"The sandbox of session {session_id} was deleted.")

    def _sync_create_volume(self, spec: WorkspaceSpec) -> None:
        name = self._get_volume_name(spec.session_id)
        try:
            self._client.volumes.get(name)
        except docker.errors.NotFound:
            labels = {
                "majordome.session.id": spec.session_id,
                "majordome.tenant.org": spec.tenant_org_id,
                "majordome.tenant.user": spec.tenant_user_id,
                "majordome.managed": "true",
                **installation_label(self.installation_id),
            }
            self._client.volumes.create(name=name, labels=labels)

    def _sync_start(self, session_id: str, spec: WorkspaceSpec) -> bool:
        """True when a sandbox was (re)created, False when the running one is current."""
        container_name = self._get_container_name(session_id)
        gate_name = self._get_gate_name(session_id)
        volume_name = self._get_volume_name(session_id)
        plan = plan_network(self._client, spec, self.installation_id)

        existing = self._sync_get_container(session_id)
        if existing is not None:
            if existing.status == "running" and not self._sync_changes(existing, spec, plan):
                return False
            # The workspace volume, and so everything in it, stays.
            existing.remove(force=True)

        self._sync_pull_missing(spec.container_image)

        nano_cpus = int(spec.resources.cpu_cores * 1_000_000_000)
        mem_bytes = parse_memory_to_bytes(spec.resources.memory_limit)
        labels = {
            "majordome.session.id": session_id,
            "majordome.tenant.org": spec.tenant_org_id,
            "majordome.tenant.user": spec.tenant_user_id,
            "majordome.managed": "true",
            **installation_label(self.installation_id),
            SPECIFICATION_LABEL: specification_identity(spec),
        }
        environment = {**DEFAULT_SANDBOX_CACHE_ENV, **dict(spec.env_vars)}
        volumes = {volume_name: {"bind": "/workspace", "mode": "rw"}}
        if spec.harness_tools:
            tools = self._sync_harness_tools(spec.harness_tools)
            volumes[tools] = {"bind": HARNESS_TOOLS_MOUNT, "mode": "ro"}
            labels[HARNESS_TOOLS_LABEL] = spec.harness_tools
        networking: dict[str, Any] = {"extra_hosts": HOST_GATEWAY}
        if plan is not None:
            if plan.proxy is not None:
                # No route out except through the organization's allow-listing proxy.
                environment.update(plan.proxy.environment)
                labels[POLICY_LABEL] = plan.proxy.policy_id
            labels[NETWORK_LABEL] = plan.policy_id
            ensure_gate(self._client, gate_name, session_id, plan, self.installation_id)
            # The gate's network, so its firewall (and its host entries) are this one's.
            networking = {"network_mode": f"container:{gate_name}"}

        try:
            self._client.containers.run(
                image=spec.container_image,
                name=container_name,
                command=["tail", "-f", "/dev/null"],
                detach=True,
                working_dir="/workspace",
                volumes=volumes,
                environment=environment,
                labels=labels,
                nano_cpus=nano_cpus,
                mem_limit=mem_bytes,
                # No swap: Docker otherwise adds as much again on a host that has some.
                memswap_limit=mem_bytes,
                pids_limit=256,
                # A real PID 1 that reaps orphans: processes agents (and MCP servers) start
                # and stop would otherwise linger as zombies for the life of the container.
                init=True,
                cap_drop=sandbox_dropped_capabilities(spec.require_non_root),
                user=SANDBOX_UID_GID if spec.require_non_root else None,
                security_opt=["no-new-privileges:true"],
                **networking,
            )
        except docker.errors.APIError as err:
            # A concurrent creator (another worker, or a container left over from a
            # previous process) already holds the name. Reusing it is correct: the
            # name is derived from the session id, and the workspace volume is shared.
            if getattr(err.response, "status_code", None) != 409:
                raise
            logger.info(
                "Sandbox container %s already exists; reusing it for session %s",
                container_name,
                session_id,
            )
        return True

    def _sync_changes(
        self,
        sandbox: docker.models.containers.Container,
        spec: WorkspaceSpec,
        plan: NetworkPlan | None,
    ) -> frozenset[str]:
        """What a running sandbox was made with that is not what ``spec`` asks for now."""
        labels = sandbox.labels if isinstance(sandbox.labels, dict) else {}
        tools = labels.get(HARNESS_TOOLS_LABEL, "")
        # One made without the identity label is taken as made to the specification.
        identity = specification_identity(spec)
        if plan is None:
            # Its network was closed while something ran in it, and is wanted open again.
            as_ruled = sandbox.attrs.get("NetworkSettings", {}).get("Networks") != {}
        else:
            started = sandbox.attrs.get("State", {}).get("StartedAt", "")
            gate = self._get_gate_name(spec.session_id)
            as_ruled = gate_is_current(self._client, gate, plan, started)
        changes = {
            # A sandbox started before its agent ran a harness lacks the tools.
            TOOLS: bool(spec.harness_tools) and not tools,
            NETWORK: labels.get(NETWORK_LABEL) != (plan.policy_id if plan else None)
            or not as_ruled,
            SPECIFICATION: tools != spec.harness_tools
            or labels.get(SPECIFICATION_LABEL, identity) != identity,
        }
        return frozenset(change for change, differs in changes.items() if differs)

    async def _is_kept(self, session_id: str, spec: WorkspaceSpec) -> bool:
        """Whether a running sandbox made otherwise stays for now, because something runs in it.
        Stricter network rules are put in force in it all the same."""

        def _sync_compare() -> tuple[Any, NetworkPlan | None, frozenset[str]]:
            sandbox = self._sync_get_container(session_id)
            if sandbox is None or sandbox.status != "running":
                return None, None, frozenset()
            with EGRESS_STARTS.starting():
                plan = plan_network(self._client, spec, self.installation_id)
            return sandbox, plan, self._sync_changes(sandbox, spec, plan)

        wanted = f"{specification_identity(spec)}-{policy_id(spec)}"
        run = self._file_runner(session_id, is_activity=False)
        if self._replacements.is_waiting_for(session_id, wanted):
            # Its rules were seen to when it was first kept: only what runs in it can change.
            if await self.get_status(session_id) == SandboxStatus.RUNNING and await is_in_use(run):
                return True
        sandbox, plan, changed = await run_blocking(_sync_compare)
        if sandbox is None:
            return False
        if not changed:
            self._replacements.settle(session_id)
            return True
        if not await is_in_use(run):
            return False
        if NETWORK in changed and await run_to_completion(
            lambda: restrict_in_place(
                self._client, self._get_gate_name(session_id), sandbox, spec, plan
            )
        ):
            changed -= {NETWORK}
        refuse_without_tools(changed)
        self._replacements.postpone(session_id, wanted, changed)
        return True

    def take_restart_notice(self, session_id: str) -> str | None:
        stopped = self._disk_stops.pop(session_id, None)
        return stopped or self._replacements.take_notice(session_id)

    def pending_changes(self, session_id: str) -> frozenset[str]:
        return self._replacements.changes(session_id)

    def _sync_pull_missing(self, image: str) -> None:
        try:
            self._client.images.get(image)
        except docker.errors.ImageNotFound:
            self._client.images.pull(image)

    def _sync_pull_for_start(self, session_id: str, spec: WorkspaceSpec) -> None:
        """Fetch what a new sandbox needs; a running one is left to ``_sync_start``."""
        current = self._sync_get_container(session_id)
        labels = current.labels if current is not None else None
        made_as = labels.get(SPECIFICATION_LABEL) if isinstance(labels, dict) else None
        replaced = made_as not in (None, specification_identity(spec))
        if current is None or current.status != "running" or replaced:
            for image in filter(None, (spec.container_image, spec.harness_tools)):
                self._sync_pull_missing(image)

    async def start_sandbox(self, session_id: str) -> None:
        if session_id in self._destroyed_sessions:
            raise SandboxNotFoundError(f"The sandbox of session {session_id} was deleted.")
        deletions = self._deletions.get(session_id, 0)
        spec = self._specs.get(session_id)
        if spec is None:
            spec = WorkspaceSpec(
                session_id=session_id,
                tenant_org_id="default",
                tenant_user_id="default",
                container_image=self.default_image,
            )
            self._specs[session_id] = spec

        def _sync_start_guarded() -> None:
            self._sync_create_volume(spec)
            with EGRESS_STARTS.starting():
                created = self._sync_start(session_id, spec)
                # Another process's sweep may have removed the proxy before this sandbox
                # existed to hold it: start once more, which puts a proxy back.
                if created and self._proxy_is_gone(session_id):
                    self._sync_start(session_id, spec)
            if created:
                self._memory_kills.pop(session_id, None)
                self._replacements.settle(session_id)

        # Serialise the whole check-then-create sequence: the 409 branch above is the
        # safety net, this lock keeps us from needing it in the first place.
        async with self._lifecycle_lock(session_id):
            self._refuse_deleted(session_id, deletions)
            try:
                if await self._is_kept(session_id, spec):
                    self.record_activity(session_id)
                    return
                # Outside run_to_completion: a pull creates nothing a delete could miss, so
                # stopping the turn does not wait for gigabytes to arrive.
                await run_blocking(self._sync_pull_for_start, session_id, spec)
                self._refuse_deleted(session_id, deletions)
                await run_to_completion(_sync_start_guarded)
            except (docker.errors.DockerException, requests.exceptions.RequestException) as err:
                raise _start_error(spec.container_image, err) from err
            self._refuse_deleted(session_id, deletions)
            self.record_activity(session_id)

    def _proxy_is_gone(self, session_id: str) -> bool:
        """Whether a restricted sandbox's proxy is missing, in which case both are removed."""
        container = self._sync_get_container(session_id)
        labels = container.labels if container is not None else None
        policy = labels.get(POLICY_LABEL) if isinstance(labels, dict) else None
        if container is None or not policy:
            return False
        try:
            self._client.containers.get(proxy_name(policy))
        except docker.errors.NotFound:
            container.remove(force=True)
            remove_container(self._client, self._get_gate_name(session_id))
            return True
        return False

    def _sync_harness_tools(self, image: str) -> str:
        """The volume holding ``image``'s harness tools, filled once per host and image.

        Mounted read-only into every harness sandbox, so no sandbox image carries the CLIs and
        a new release's CLIs are a new tools image, never a new sandbox image.
        """
        # Named after the image's id, not its tag: a new build of a moving tag (``:dev``)
        # gets a new volume instead of the one filled from the previous build. The ``2-``
        # keeps apart the volumes filled before there was a marker.
        image_id = self._harness_tools_image(image).split(":")[-1][:32]
        name = f"majordome-harness-tools-2-{image_id}"
        try:
            self._client.volumes.get(name)
        except docker.errors.NotFound:
            self._client.volumes.create(name=name, labels={"majordome.managed": "true"})
        self._client.containers.run(
            image,
            command=["sh", "-c", HARNESS_TOOLS_FILL],
            volumes={name: {"bind": "/target", "mode": "rw"}},
            remove=True,
            network_mode="none",
        )
        return name

    def _harness_tools_image(self, image: str) -> str:
        """The id of ``image``, pulled again first when its tag moves."""
        if pull_policy_for(image) == "Always":
            try:
                return str(self._client.images.pull(image).id)
            except docker.errors.APIError:
                # Offline or the registry is down: the copy already here still works.
                logger.warning("Could not pull %s; using the local copy", image)
        try:
            return str(self._client.images.get(image).id)
        except docker.errors.ImageNotFound:
            return str(self._client.images.pull(image).id)

    async def hibernate_sandbox(self, session_id: str) -> None:
        def _sync_hibernate() -> None:
            for name in (self._get_container_name(session_id), self._get_gate_name(session_id)):
                try:
                    remove_container(self._client, name)
                except docker.errors.APIError as err:
                    # Another process is already removing it.
                    if getattr(err.response, "status_code", None) != 409:
                        raise

        await run_blocking(_sync_hibernate)

    async def copy_workspace(self, source_session_id: str, spec: WorkspaceSpec) -> CopiedWorkspace:
        """A volume of its own for ``spec``'s session, filled from the source's by a helper that
        mounts both. The network limits are the spec's: they apply when the sandbox starts."""
        try:
            await self._require_volume(source_session_id)
        except SandboxNotFoundError:
            await self.ensure_workspace(spec)
            return CopiedWorkspace(files=0, is_repository=False)
        session_id = spec.session_id
        self._specs[session_id] = spec
        self._destroyed_sessions.discard(session_id)
        deletions = self._deletions.get(session_id, 0)
        # The source's lock too: a volume a helper is reading cannot be removed.
        async with self._lifecycle_lock(source_session_id), self._lifecycle_lock(session_id):
            self._refuse_deleted(session_id, deletions)
            return await run_to_completion(lambda: self._sync_copy_volume(source_session_id, spec))

    def _sync_copy_volume(self, source_session_id: str, spec: WorkspaceSpec) -> CopiedWorkspace:
        name = self._get_volume_name(spec.session_id)
        try:
            self._client.volumes.get(name)
        except docker.errors.NotFound:
            pass
        else:
            raise SandboxError(f"Session {spec.session_id} already has a workspace.")
        self._sync_create_volume(spec)
        try:
            return self._run_copy(self._get_volume_name(source_session_id), name)
        except Exception as err:
            self._client.volumes.get(name).remove(force=True)
            raise SandboxFilesystemError(f"The workspace could not be copied: {err}") from err

    def _run_copy(self, source: str, target: str) -> CopiedWorkspace:
        helper = self._client.containers.run(
            SNAPSHOT_HELPER_IMAGE,
            command=["sh", "-c", copy_script("/from", "/to")],
            volumes={
                source: {"bind": "/from", "mode": "ro"},
                target: {"bind": "/to", "mode": "rw"},
            },
            detach=True,
            network_mode="none",
            labels=HELPER_LABELS,
        )
        try:
            status = helper.wait(timeout=VOLUME_COPY_TIMEOUT_SECONDS)["StatusCode"]
            if status != 0:
                why = helper.logs(stdout=False, stderr=True)[-1_500:].decode(errors="replace")
                raise SandboxError(f"the copy exited with status {status}: {why}")
            return parse_copy_report(helper.logs(stdout=True, stderr=False).decode())
        finally:
            helper.remove(force=True)

    # -- workspace snapshots: a compressed archive of the volume, in a volume of its own --------

    def _snapshot_run(self, command: list[str], volumes: dict[str, dict[str, str]]) -> None:
        """Run a short helper container on the workspace and snapshot volumes, then remove it."""
        self._client.containers.run(
            SNAPSHOT_HELPER_IMAGE,
            command=command,
            volumes=volumes,
            remove=True,
            network_mode="none",
            labels=HELPER_LABELS,
        )

    async def _require_volume(self, session_id: str) -> None:
        """Docker creates a missing volume when one is mounted: check before mounting it."""
        try:
            await run_blocking(self._client.volumes.get, self._get_volume_name(session_id))
        except docker.errors.NotFound as err:
            raise SandboxNotFoundError(f"Session {session_id} has no workspace.") from err

    async def snapshot_workspace(self, session_id: str, label: str) -> WorkspaceSnapshot:
        snapshot_id = f"snap_{uuid.uuid4().hex[:10]}"
        archive = f"{_safe_name(session_id)}-{snapshot_id}.tgz"

        def _sync_snapshot() -> None:
            self._snapshot_run(
                ["sh", "-c", archive_script("/workspace", f"/snapshots/{archive}")],
                {
                    self._get_volume_name(session_id): {"bind": "/workspace", "mode": "ro"},
                    SNAPSHOT_VOLUME: {"bind": "/snapshots", "mode": "rw"},
                },
            )

        async with self._lifecycle_lock(session_id):
            await self._require_volume(session_id)
            try:
                await run_to_completion(_sync_snapshot)
            except docker.errors.DockerException as err:
                raise SandboxError(
                    f"Could not snapshot the workspace of {session_id}: {_engine_message(err)}"
                ) from err
        return WorkspaceSnapshot(
            id=snapshot_id,
            session_id=session_id,
            label=label,
            created_at=int(time.time()),
            location=archive,
            driver="docker",
        )

    async def restore_workspace(self, session_id: str, snapshot: WorkspaceSnapshot) -> None:
        archive = _validated_archive(snapshot.location)
        spec = self._specs.get(session_id) or WorkspaceSpec(
            session_id=session_id,
            tenant_org_id="default",
            tenant_user_id="default",
            container_image=self.default_image,
        )

        def _sync_restore() -> None:
            self._sync_create_volume(spec)
            self._snapshot_run(
                ["sh", "-c", _restore_script(archive, uuid.uuid4().hex[:12])],
                {
                    self._get_volume_name(session_id): {"bind": "/workspace", "mode": "rw"},
                    SNAPSHOT_VOLUME: {"bind": "/snapshots", "mode": "ro"},
                },
            )

        async with self._lifecycle_lock(session_id):
            try:
                await self.hibernate_sandbox(session_id)
                await run_to_completion(_sync_restore)
            except docker.errors.ContainerError as err:
                raise SandboxError(
                    f"Snapshot {snapshot.id} could not be restored, and the workspace was left "
                    f"as it was: {_engine_message(err)}"
                ) from err
            except (docker.errors.DockerException, requests.exceptions.RequestException) as err:
                raise SandboxError(
                    f"Snapshot {snapshot.id} could not be restored: {_engine_message(err)}"
                ) from err

    async def delete_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        archive = _validated_archive(snapshot.location)

        def _sync_delete() -> None:
            self._snapshot_run(
                ["rm", "-f", f"/snapshots/{archive}"],
                {SNAPSHOT_VOLUME: {"bind": "/snapshots", "mode": "rw"}},
            )

        await run_blocking(_sync_delete)

    async def destroy_workspace(self, session_id: str) -> None:
        # Counted before the lock: a start waiting for it must see that it was overtaken.
        self._deletions[session_id] = self._deletions.get(session_id, 0) + 1
        self._replacements.settle(session_id)
        self._disk_stops.pop(session_id, None)

        def _sync_destroy() -> None:
            container_name = self._get_container_name(session_id)
            volume_name = self._get_volume_name(session_id)
            try:
                ctr = self._client.containers.get(container_name)
                ctr.remove(force=True)
            except docker.errors.NotFound:
                pass
            remove_container(self._client, self._get_gate_name(session_id))

            try:
                vol = self._client.volumes.get(volume_name)
                vol.remove(force=True)
            except docker.errors.NotFound:
                pass

        async with self._lifecycle_lock(session_id):
            await run_to_completion(_sync_destroy)
            self._destroyed_sessions.add(session_id)
            self._specs.pop(session_id, None)

    async def image_available(self, image: str) -> bool:
        """Whether ``image`` is already on this host (a session started on it waits for no pull)."""

        def _present() -> bool:
            try:
                self._client.images.get(image)
            except docker.errors.ImageNotFound:
                return False
            return True

        return await run_blocking(_present)

    async def get_status(self, session_id: str) -> SandboxStatus:
        if session_id in self._destroyed_sessions:
            return SandboxStatus.DESTROYED

        def _sync_status() -> SandboxStatus:
            container_name = self._get_container_name(session_id)
            volume_name = self._get_volume_name(session_id)

            try:
                ctr = self._client.containers.get(container_name)
                if ctr.status == "running":
                    return SandboxStatus.RUNNING
                if ctr.status in ("created", "restarting"):
                    return SandboxStatus.STARTING
            except docker.errors.NotFound:
                pass
            except Exception:
                return SandboxStatus.ERROR

            try:
                self._client.volumes.get(volume_name)
                return SandboxStatus.HIBERNATED
            except docker.errors.NotFound:
                return SandboxStatus.NON_EXISTENT
            except Exception:
                return SandboxStatus.ERROR

        return await run_blocking(_sync_status)

    def _sync_stream_exec(
        self,
        container_id: str,
        command: str,
        workdir: str,
        env: dict[str, str] | None,
        streams: ExecStreams,
        user: str,
        abandoned: threading.Event,
        end: Callable[[], None],
    ) -> int:
        if abandoned.is_set():
            return KILLED_EXIT_CODE
        exec_instance = self._client.api.exec_create(
            container_id,
            cmd=["/bin/sh", "-c", command],
            workdir=workdir,
            environment=env or None,
            user=user,
        )
        exec_id: str = exec_instance["Id"]
        finished_at: float | None = None
        try:
            stream = self._client.api.exec_start(exec_id, stream=True, demux=True)
            # The caller gave up while the command was being started: its kill found nothing.
            if abandoned.is_set():
                end()
            # Always read to its end: a stream left unread while a background process prints
            # stalls the engine, and every later command of the container with it.
            for stdout_bytes, stderr_bytes in stream:
                if stdout_bytes:
                    streams.feed("stdout", stdout_bytes)
                if stderr_bytes:
                    streams.feed("stderr", stderr_bytes)
                if finished_at is None and streams.command_finished:
                    finished_at = time.monotonic()
        except _STREAM_ERRORS as err:
            logger.warning("Exec stream of container %s broke: %s", container_id, err)
        finally:
            streams.close()
        if finished_at and time.monotonic() - finished_at > _DOCKER_DRAIN_SECONDS:
            streams.note(BACKGROUND_NOTE)
        if (status := streams.reported_exit) is not None:
            return status
        return self._sync_exec_status(exec_id, streams)

    def _sync_end_command(self, container_id: str, marker: str, user: str) -> None:
        exec_instance = self._client.api.exec_create(
            container_id, cmd=["/bin/sh", "-c", kill_command_script(marker)], user=user
        )
        self._client.api.exec_start(exec_instance["Id"])

    def _sync_exec_status(self, exec_id: str, streams: ExecStreams) -> int:
        """The exit status Docker holds, for a command whose wrapper reported none."""
        try:
            inspected = self._client.api.exec_inspect(exec_id)
        except _STREAM_ERRORS as err:
            raise lost_exec(streams, "The connection to the sandbox was lost.") from err
        if inspected.get("Running") is True or inspected.get("ExitCode") is None:
            raise lost_exec(streams, "The connection to the sandbox was lost.")
        return int(inspected["ExitCode"])

    async def _running_container(self, session_id: str) -> str:
        try:
            container = await run_blocking(self._sync_get_container, session_id)
        except _STREAM_ERRORS as err:
            raise SandboxExecutionError(
                f"Docker could not be reached: {_engine_message(err)}"
            ) from err
        if container is None or container.status != "running":
            raise SandboxNotFoundError(
                f"Active sandbox container for session {session_id} not found."
            )
        if container.id is None:
            raise SandboxExecutionError(f"Container for session {session_id} has invalid ID.")
        return str(container.id)

    @traced_exec
    async def exec_command(
        self,
        session_id: str,
        command: str,
        workdir: str = "/workspace",
        timeout_seconds: int = 120,
        env: dict[str, str] | None = None,
        on_stdout_chunk: Callable[[str], None] | None = None,
    ) -> ExecResult:
        run = command
        if file_io.is_too_long(command):
            run = await file_io.stage_command(self._file_runner(session_id), command)
        return await self._exec(
            session_id, command, run, workdir, timeout_seconds, env, on_stdout_chunk
        )

    async def _exec(
        self,
        session_id: str,
        asked: str,
        command: str,
        workdir: str,
        timeout_seconds: int,
        env: dict[str, str] | None = None,
        on_stdout_chunk: Callable[[str], None] | None = None,
        user: str = "",
        is_activity: bool = True,
    ) -> ExecResult:
        if is_activity:
            self.record_activity(session_id)
        container_id = await self._running_container(session_id)
        start_time = time.monotonic()
        nonce = new_marker_nonce()
        # Owned here, not in the worker thread, so a timeout can still report what was printed.
        streams = ExecStreams(on_stdout_chunk, nonce)
        abandoned = threading.Event()
        end = functools.partial(self._sync_end_command, container_id, nonce, user)

        async def give_up() -> None:
            """Stop, or a budget spent: end the command still running in the sandbox."""
            abandoned.set()
            if streams.reported_exit is None:
                # Not on the Docker pool: the commands to end may be holding all of it.
                await finish_kill(asyncio.to_thread(end))

        try:
            exit_code = await asyncio.wait_for(
                run_blocking(
                    self._sync_stream_exec,
                    container_id,
                    wrap_with_deadline(command, timeout_seconds, nonce),
                    workdir,
                    self.merged_env(session_id, env),
                    streams,
                    user,
                    abandoned,
                    end,
                ),
                timeout=timeout_seconds + CLIENT_DEADLINE_MARGIN_SECONDS,
            )
        except asyncio.CancelledError:
            await give_up()
            raise
        except TimeoutError as err:
            await give_up()
            raise SandboxTimeoutError(
                f"Command timed out after {timeout_seconds} seconds: {asked}",
                streams.stdout.text(),
                streams.stderr.text(),
            ) from err
        except docker.errors.APIError as err:
            raise SandboxExecutionError(
                f"The command could not be run in the sandbox: {_engine_message(err)}"
            ) from err

        if hit_deadline(exit_code, time.monotonic() - start_time, timeout_seconds):
            raise SandboxTimeoutError(
                f"Command timed out after {timeout_seconds} seconds: {asked}",
                streams.stdout.text(),
                streams.stderr.text(),
            )
        if exit_code == KILLED_EXIT_CODE:
            await self._explain_memory_kill(session_id, streams)

        return ExecResult(
            exit_code=exit_code,
            stdout=streams.stdout.text(),
            stderr=streams.stderr.text(),
            duration_ms=int((time.monotonic() - start_time) * 1000),
        )

    async def _explain_memory_kill(self, session_id: str, streams: ExecStreams) -> None:
        """Say so when the memory limit is what killed the command."""
        with contextlib.suppress(SandboxError):
            kills = await memory_kills(self._file_runner(session_id))
            if kills and kills > self._memory_kills.get(session_id, 0):
                self._memory_kills[session_id] = kills
                spec = self._specs.get(session_id)
                limit = spec.resources.memory_limit if spec else "unknown"
                streams.note(killed_for_memory(limit))

    def _file_runner(self, session_id: str, *, is_activity: bool = True) -> file_io.Runner:
        """The platform's own commands, as the sandbox's user: a root without capabilities
        could neither write the workspace nor signal the processes in it."""

        async def run(command: str, timeout_seconds: int) -> ExecResult:
            return await self._exec(
                session_id, command, command, "/", timeout_seconds, is_activity=is_activity
            )

        return run

    def _file_tools_as_root(self) -> bool:
        return os.getenv(FILE_TOOLS_AS_ROOT, "").strip().lower() in {"1", "true", "yes"}

    async def _through_daemon[T](self, session_id: str, path: str, action: Callable[[Any], T]) -> T:
        """Run one of ``root_files``' operations on the sandbox's container."""
        await self._running_container(session_id)

        def _run() -> T:
            container = self._sync_get_container(session_id)
            if container is None:
                raise SandboxNotFoundError(f"Container for session {session_id} is not running.")
            return action(container)

        try:
            return await run_blocking(_run)
        except (FileExistsError, FileNotFoundError):
            raise  # what the file tools answer, though both are also OSErrors
        except _STREAM_ERRORS as err:
            raise SandboxFilesystemError(f"Cannot access {path}: {_engine_message(err)}") from err

    async def read_file_bytes(self, session_id: str, path: str, max_bytes: int) -> bytes:
        """The file whole, as the file tools read it: as root when they are switched to it."""
        self.record_activity(session_id)
        target = normalize_workspace_path(path)
        if self._file_tools_as_root():
            return await self._through_daemon(
                session_id,
                target,
                lambda ctr: root_files.read_bytes(ctr, target, max_bytes=max_bytes),
            )
        return await file_io.read_bytes(self._file_runner(session_id), target, max_bytes=max_bytes)

    async def read_file(
        self,
        session_id: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        target = normalize_workspace_path(path)
        as_root = self._file_tools_as_root()
        try:
            data = await self.read_file_bytes(session_id, target, file_io.MAX_FILE_BYTES)
            return slice_lines(data.decode("utf-8", errors="replace"), start_line, end_line)
        except file_io.BlobTooLargeError:
            if start_line is None and end_line is None:
                raise
        if as_root:
            data = await self._through_daemon(
                session_id,
                target,
                lambda ctr: root_files.read_lines(ctr, target, start_line, end_line),
            )
        else:
            data = await file_io.read_lines(
                self._file_runner(session_id), target, start_line, end_line
            )
        return data.decode("utf-8", errors="replace")

    async def write_file(
        self,
        session_id: str,
        path: str,
        content: str,
        overwrite: bool = True,
    ) -> None:
        self.record_activity(session_id)
        target = normalize_workspace_path(path)
        data = content.encode("utf-8")
        if self._file_tools_as_root():
            await self._through_daemon(
                session_id,
                target,
                lambda ctr: root_files.write_bytes(ctr, target, data, overwrite=overwrite),
            )
        else:
            await file_io.write_bytes(
                self._file_runner(session_id), target, data, overwrite=overwrite
            )

    async def list_files(
        self,
        session_id: str,
        directory: str = "/workspace",
        max_depth: int = 3,
    ) -> list[FileStat]:
        target_dir = normalize_workspace_path(directory)
        cmd = build_list_files_command(target_dir, max_depth)
        res = await self.exec_command(session_id, cmd)
        if res.exit_code != 0:
            raise SandboxExecutionError(f"Failed to list directory {directory}: {res.stderr}")

        try:
            return parse_list_files_output(res.stdout)
        except ValueError as err:
            raise SandboxFilesystemError(f"Failed parsing file listing: {err}") from err

    async def apply_patch(
        self,
        session_id: str,
        path: str,
        patch_content: str,
    ) -> bool:
        target_path = normalize_workspace_path(path)
        try:
            current_content = await self.read_file(session_id, target_path)
        except (FileNotFoundError, SandboxError):
            return False

        clean, patched_content = apply_unified_diff(current_content, patch_content)
        if not clean:
            return False

        await self.write_file(session_id, target_path, patched_content, overwrite=True)
        return True

    async def open_pty(self, session_id: str, cols: int = 80, rows: int = 24) -> PtyChannel:
        """Start a login shell in the container with a real TTY."""
        self.record_activity(session_id)
        container_id = await self._running_container(session_id)
        processes = ChannelProcesses(self._file_runner(session_id, is_activity=False))

        def _start() -> tuple[str, Any]:
            exec_instance = self._client.api.exec_create(
                container_id,
                cmd=["/bin/sh", "-c", processes.tag_prefix + SHELL_LAUNCHER],
                workdir="/workspace",
                environment=self.merged_env(session_id, None) or None,
                stdin=True,
                tty=True,
            )
            exec_id = str(exec_instance["Id"])
            stream = self._client.api.exec_start(exec_id, detach=False, tty=True, socket=True)
            raw = getattr(stream, "_sock", stream)
            if hasattr(raw, "setblocking"):
                raw.setblocking(False)
            # Docker rejects a resize ("timeout waiting for exec session ready") until the exec
            # has started, so the initial size is applied after the start, not before.
            with contextlib.suppress(Exception):
                self._client.api.exec_resize(exec_id, height=rows, width=cols)
            return exec_id, raw

        exec_id, raw_socket = await run_blocking(_start)
        return DockerPty(self._client, exec_id, raw_socket, processes)

    async def open_process(
        self,
        session_id: str,
        argv: list[str],
        env: dict[str, str] | None = None,
        workdir: str = "/workspace",
    ) -> ProcessChannel:
        """Start ``argv`` in the container with stdin attached and no TTY."""
        self.record_activity(session_id)
        container_id = await self._running_container(session_id)
        processes = ChannelProcesses(self._file_runner(session_id, is_activity=False))
        return await DockerProcess.start(
            self._client,
            container_id,
            shell_command(argv, workdir, {}, processes.tag_prefix),
            self.merged_env(session_id, env),
            processes,
        )

    async def adopt_existing_sandboxes(self, is_live: SessionLivenessCheck | None = None) -> None:
        """Start idle tracking for managed containers and workspaces created before this process.

        Activity is held in memory, so after an API restart a running container would
        otherwise never be paused and a hibernated workspace (a volume with no container) of a
        session deleted in the meantime would never be reaped. Adopted sandboxes count as
        active *now*: nothing is paused or purged before one full threshold has passed.

        Another installation may share the host. What carries another name, or none (made by an
        earlier release), is taken up only when ``is_live`` finds its session here; the rest is
        left alone.
        """

        def _list() -> list[dict[str, str]]:
            managed: dict[str, str | list[str] | bool] = {"label": "majordome.managed=true"}
            containers = self._client.containers.list(all=True, filters=managed)
            volumes = self._client.volumes.list(filters=managed)
            return [
                *(c.labels for c in containers),
                *((v.attrs.get("Labels") or {}) for v in volumes),
            ]

        own: set[str] = set()
        unproven: set[str] = set()
        for labels in await run_blocking(_list):
            session_id = labels.get("majordome.session.id", "")
            if not session_id or session_id in self._last_activity:
                continue
            made_by = labels.get(INSTALLATION_LABEL, "")
            (own if made_by == self.installation_id else unproven).add(session_id)
        for session_id in own | await self._live_here(unproven - own, is_live):
            self.record_activity(session_id)

    async def _live_here(
        self, session_ids: set[str], is_live: SessionLivenessCheck | None
    ) -> set[str]:
        if is_live is None or not session_ids:
            return set()
        try:
            return await is_live(sorted(session_ids))
        except Exception:
            logger.exception("Could not check whose sandboxes these are: they are left alone")
            return set()

    async def pause_inactive_sandboxes(
        self,
        threshold_seconds: float | None = None,
        active_sessions: set[str] | None = None,
        session_idleness: Mapping[str, float] | None = None,
    ) -> list[str]:
        """Hibernate running Docker sandboxes that exceeded configured idle duration."""
        threshold = (
            threshold_seconds if threshold_seconds is not None else self.inactivity_pause_seconds
        )
        now = time.time()
        paused: list[str] = []

        activity = latest_use(self._last_activity, session_idleness)

        for session_id, last_time in list(activity.items()):
            if active_sessions and session_id in active_sessions:
                continue
            if self._held_until.get(session_id, 0) > now:
                continue
            if now - last_time >= threshold:
                status = await self.get_status(session_id)
                if status == SandboxStatus.RUNNING:
                    logger.info(
                        "Pausing inactive Docker sandbox %s (idle for %.1fs, threshold %.1fs)",
                        session_id,
                        now - last_time,
                        threshold,
                    )
                    if await self._pause_if_idle(session_id, last_time):
                        paused.append(session_id)
        return paused

    async def cleanup_inactive_sandboxes(
        self,
        threshold_seconds: float | None = None,
        is_live: SessionLivenessCheck | None = None,
    ) -> list[str]:
        """Purge hibernated workspaces of sessions that no longer exist.

        Disabled unless a positive threshold is configured: the workspace is the session's
        working copy, so it is removed with the session, not on a timer. ``is_live`` guards the
        timer path against destroying work a user can still resume.
        """
        threshold = (
            threshold_seconds if threshold_seconds is not None else self.inactivity_cleanup_seconds
        )
        if threshold <= 0:
            return []
        now = time.time()
        cleaned: list[str] = []
        idle = {s: t for s, t in self._last_activity.items() if now - t >= threshold}

        for session_id, last_time in (await without_live(idle, is_live)).items():
            status = await self.get_status(session_id)
            if status in (SandboxStatus.HIBERNATED, SandboxStatus.ERROR):
                logger.info(
                    "Purging orphaned sandbox workspace %s (idle %.1fs, threshold %.1fs)",
                    session_id,
                    now - last_time,
                    threshold,
                )
                try:
                    await self.destroy_workspace(session_id)
                except Exception as err:
                    logger.warning("Orphaned workspace %s is still there: %s", session_id, err)
                    continue
                cleaned.append(session_id)
                self._last_activity.pop(session_id, None)
        return cleaned

    async def reconcile_inactivity(
        self,
        is_live: SessionLivenessCheck | None = None,
        active_sessions: set[str] | None = None,
        session_idleness: Mapping[str, float] | None = None,
    ) -> tuple[list[str], list[str]]:
        """One sweep: adopt sandboxes that outlived a restart, pause idle compute, purge orphans."""
        await self.adopt_existing_sandboxes(is_live)
        paused = await self.pause_inactive_sandboxes(
            active_sessions=active_sessions, session_idleness=session_idleness
        )
        cleaned = await self.cleanup_inactive_sandboxes(is_live=is_live)
        await self._stop_what_fills_the_disk()
        await run_blocking(remove_unused_proxies, self._client, self.installation_id)
        await run_blocking(self._sync_remove_finished_helpers)
        return paused, cleaned

    async def _stop_what_fills_the_disk(self) -> None:
        """Stop the sandboxes of this installation that take more of the host's disk than they
        may. Their workspaces stay, whatever their size."""
        limit = disk_limit()
        if not limit or not self._disk.is_due():
            return
        begun = time.monotonic()
        try:
            uses = await run_blocking(disk_use, self._client)
        except _STREAM_ERRORS as err:
            logger.warning("Could not measure the disk the sandboxes use: %s", err)
            uses = {}
        self._disk.measured_in(time.monotonic() - begun)
        ours = {session: use for session, use in uses.items() if session in self._last_activity}
        for session_id, use in self._disk.over(ours, limit).items():
            try:
                async with self._lifecycle_lock(session_id):
                    await self.hibernate_sandbox(session_id)
            except _STREAM_ERRORS:
                logger.exception("Could not stop the sandbox of session %s", session_id)
                continue
            self._disk.stopped(session_id, use, limit)
            self._disk_stops[session_id] = notice = stopped_notice(use, limit)
            logger.warning("Session %s: %s", session_id, notice)

    def _sync_remove_finished_helpers(self) -> None:
        """A process that ended before its helper left it behind, and an exited container still
        keeps the volumes it mounted from being deleted."""
        finished = self._client.containers.list(
            all=True,
            filters={"label": [f"{k}={v}" for k, v in HELPER_LABELS.items()], "status": "exited"},
        )
        for helper in finished:
            if container_age(helper) > VOLUME_COPY_TIMEOUT_SECONDS + 60:
                with contextlib.suppress(docker.errors.APIError):
                    helper.remove(force=True)


# Workspace snapshots: the archives' volume, and the small image that writes and reads them.
SNAPSHOT_VOLUME = os.getenv("DOCKER_SNAPSHOT_VOLUME", "majordome_workspace_snapshots")
SNAPSHOT_HELPER_IMAGE = os.getenv("DOCKER_SNAPSHOT_HELPER_IMAGE", "alpine:3.20")
HELPER_LABELS = {"app.kubernetes.io/managed-by": "majordome"}
_ARCHIVE = re.compile(r"^[A-Za-z0-9_.-]{1,200}\.tgz$")


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value)[:100]


def _validated_archive(location: str) -> str:
    """An archive name as the driver made it: never a path the helper's shell would follow."""
    if not _ARCHIVE.match(location) or ".." in location:
        raise SandboxError(f"Not a workspace snapshot: {location!r}")
    return location


def _engine_message(err: Exception) -> str:
    """What the engine said, without the request's internal URL."""
    explanation = getattr(err, "explanation", None) or getattr(err, "stderr", None)
    if isinstance(explanation, bytes):
        explanation = explanation.decode(errors="replace")
    return str(explanation or type(err).__name__).strip()[-500:]


def _start_error(image: str, err: Exception) -> SandboxStartError:
    return SandboxStartError(
        f"The sandbox could not start from image '{image}': {_engine_message(err)}. "
        "Check that the image exists and the Docker engine can pull it, or choose another "
        "image in Settings > Organization > Sandboxes."
    )


def _restore_script(archive: str, tag: str) -> str:
    """Unpack beside the current files, and replace them only once that has succeeded."""
    stage = f".majordome-restore-{tag}"
    # Two API processes restoring at once would each delete what the other unpacked. The lock is
    # the folder's own, gone with the container; an image without flock restores without it.
    return (
        "set -e; exec 9</workspace; if command -v flock >/dev/null; then flock -n 9 "
        "|| { echo 'another restore of it is running.' >&2; exit 1; }; fi; "
        f"test -f /snapshots/{archive}; mkdir /workspace/{stage}; "
        f"tar xzf /snapshots/{archive} -C /workspace/{stage} "
        f"|| {{ rm -rf /workspace/{stage}; exit 1; }}; "
        f"find /workspace -mindepth 1 -maxdepth 1 ! -name {stage} -exec rm -rf {{}} +; "
        f"find /workspace/{stage} -mindepth 1 -maxdepth 1 "
        "-exec sh -c 'mv -- \"$@\" /workspace/' sh {} +; "
        f'chown "$(stat -c %u:%g /workspace/{stage})" /workspace; '
        f'chmod "$(stat -c %a /workspace/{stage})" /workspace; '
        f"rmdir /workspace/{stage}"
    )
