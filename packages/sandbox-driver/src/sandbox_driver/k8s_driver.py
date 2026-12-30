"""Kubernetes Sandbox Driver implementing SandboxDriverProtocol for production clusters."""

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import inspect
import logging
import os
import re
import shlex
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from datetime import UTC, datetime
from typing import Any

from kubernetes_asyncio import client, config
from kubernetes_asyncio.client.exceptions import ApiException
from kubernetes_asyncio.stream import WsApiClient, ws_client

from sandbox_driver import file_io
from sandbox_driver.channel_processes import ChannelProcesses
from sandbox_driver.command_kill import finish_kill, kill_command_script
from sandbox_driver.egress import (
    EGRESS_LABEL,
    EGRESS_RESTRICTED,
    PlatformPeer,
    blocked_for,
    build_egress_policy,
    destinations,
    host_aliases,
    is_restricted,
    network_id,
    resolve_hosts,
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
    BACKGROUND_GRACE_SECONDS,
    BACKGROUND_NOTE,
    ExecStreams,
    killed_for_memory,
    lost_exec,
    memory_kills,
    new_marker_nonce,
    sandbox_out_of_memory,
)
from sandbox_driver.idle_pause import IdlePauseMixin, latest_use
from sandbox_driver.image_policy import pull_policy_for
from sandbox_driver.k8s_api import BoundedApiClient, api_message, creation_error
from sandbox_driver.k8s_names import (
    SESSION_ID_ANNOTATION,
    SESSION_LABEL,
    annotated_session,
    belongs_to,
    label_value,
    labelled_session,
    object_name,
    shortened_name,
)
from sandbox_driver.liveness import without_live
from sandbox_driver.patcher import apply_unified_diff
from sandbox_driver.process import K8sProcess, shell_command
from sandbox_driver.profiles import PROFILES_ENV, PlacementProfile, configured_profiles
from sandbox_driver.pty import SHELL_LAUNCHER, K8sPty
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
    SANDBOX_UID,
    build_list_files_command,
    hit_deadline,
    normalize_workspace_path,
    parse_list_files_output,
    parse_storage_bytes,
    sandbox_dropped_capabilities,
    slice_lines,
    wrap_with_deadline,
)
from sandbox_driver.volume_copy import VOLUME_COPY_TIMEOUT_SECONDS, copy_script, parse_copy_report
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

# Workspace snapshots are CSI ``VolumeSnapshot`` objects (snapshot.storage.k8s.io/v1); the class
# is the cluster's (``K8S_VOLUME_SNAPSHOT_CLASS``, empty: the cluster default).
SNAPSHOT_GROUP, SNAPSHOT_VERSION, SNAPSHOT_PLURAL = (
    "snapshot.storage.k8s.io",
    "v1",
    "volumesnapshots",
)
SNAPSHOT_READY_TIMEOUT_SECONDS = 300.0
# Kept on the claim: a restore by a process that does not hold the session's spec still has to
# provision the volume where the sandbox is placed.
PROFILE_ANNOTATION = "majordome.fly/profile"
# A claim's name is also a label value (the backup CronJob labels snapshots with it).
CLAIM_NAME_LIMIT = 63
# On a restored claim: the name its session's backups rotate under, whatever the claim's own is.
BACKUP_OF_LABEL = "majordome/backup-of"
# On a claim being restored. Removing it is what makes the claim the workspace.
RESTORING_LABEL = "majordome.fly/restoring"
# On the short-lived pod of a copy or a restore, which its process deletes when it is done.
VOLUME_POD_LABEL = "majordome.fly/volume-pod"
# A copy or a restore check: how long its short-lived pod may take to run, and its copy.
VOLUME_POD_START_SECONDS = 300.0
# A restore older than this was interrupted: another one may take its place.
RESTORE_ABANDONED_SECONDS = VOLUME_POD_START_SECONDS + 120
CLAIM_REMOVAL_SECONDS = 60.0
# A container killed for memory is still listed as running for a moment.
DEATH_REPORT_SECONDS = 5.0

# The exec stdin channel (first byte of a frame), and the prelude that turns the base64
# ``KEY=VALUE`` lines sent on it into the command's environment (see ``_shell_command``).
_STDIN_FRAME = b"\x00"
_ENV_END = "__MAJORDOME_ENV_END__"
_ENV_PRELUDE = (
    'while IFS= read -r __majordome_kv && [ "$__majordome_kv" != "' + _ENV_END + '" ]; do '
    'export "$(printf %s "$__majordome_kv" | base64 -d)"; done; '
    # A stream closed before the environment arrived (a cancelled call) runs nothing.
    '[ "$__majordome_kv" = "' + _ENV_END + '" ] || exit 1;'
)
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

CLOUD_STORAGE_CLASSES: dict[str, str] = {
    "aws": "gp3",
    "eks": "gp3",
    "azure": "managed-csi",
    "aks": "managed-csi",
    "gcp": "pd-balanced",
    "gke": "pd-balanced",
}


def _cut_ids(session_ids: Collection[str]) -> set[str]:
    """What the label left of one of these ids: the same sandbox, read from an object that an
    earlier release made. Its session's own activity is what counts."""
    return {label_value(s) for s in session_ids if label_value(s) != s}


def _exec_failure(err: Exception) -> str:
    """What may be logged of a failed exec request: the client's own message, and a traceback
    that shows it, hold the request's URL, so the whole command and the files it carries."""
    status = getattr(err, "status", None)
    return type(err).__name__ + (f" (HTTP {status})" if status else "")


def _is_restoring(claim: Any) -> bool:
    return RESTORING_LABEL in (claim.metadata.labels or {})


def _is_abandoned(claim: Any) -> bool:
    """The restore that was building this claim did not live to finish."""
    age = datetime.now(UTC) - claim.metadata.creation_timestamp
    return _is_restoring(claim) and age.total_seconds() > RESTORE_ABANDONED_SECONDS


CLUSTER_AUTOSCALER_SAFE_TO_EVICT = "cluster-autoscaler.kubernetes.io/safe-to-evict"
KARPENTER_DO_NOT_DISRUPT = "karpenter.sh/do-not-disrupt"


# Waiting reasons that do not clear by waiting longer: the image or the container config is
# wrong. ``ErrImagePull`` is deliberately absent: it is the first, possibly transient, failure and
# turns into ``ImagePullBackOff`` within seconds if it persists.
_UNRECOVERABLE_WAITING_REASONS = frozenset(
    {"ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull", "CreateContainerConfigError"}
)
_MAX_KUBELET_MESSAGE_CHARS = 300
# How long a sandbox start waits for its pod to run. Generous on purpose: when the pool has no
# room the cluster adds a node, which takes one to two minutes, and the first tool call of a
# session (often a clone) waits on it.
POD_START_TIMEOUT_SECONDS = 120.0


def _raise_if_container_cannot_start(pod: client.V1Pod, pod_name: str) -> None:
    """Fail at once, naming the cause, when a container is stuck for a reason waiting cannot fix."""
    for status in (pod.status.container_statuses if pod.status else None) or []:
        waiting = status.state.waiting if status.state else None
        if waiting is None or waiting.reason not in _UNRECOVERABLE_WAITING_REASONS:
            continue
        detail = (waiting.message or "").strip()[:_MAX_KUBELET_MESSAGE_CHARS]
        raise SandboxStartError(
            f"The sandbox could not start: {waiting.reason} for image '{status.image}' "
            f"(pod {pod_name}). {detail} "
            "Check that the image exists and the cluster can pull it, or choose another "
            "image in Settings > Organization > Sandboxes."
        )


def _required_node(node: str) -> client.V1Affinity:
    """Only ``node``: a volume another pod holds there cannot attach anywhere else. Affinity
    rather than ``nodeName``, so that a new claim is still provisioned for that node."""
    return client.V1Affinity(
        node_affinity=client.V1NodeAffinity(
            required_during_scheduling_ignored_during_execution=client.V1NodeSelector(
                node_selector_terms=[
                    client.V1NodeSelectorTerm(
                        match_expressions=[
                            client.V1NodeSelectorRequirement(
                                key="kubernetes.io/hostname", operator="In", values=[node]
                            )
                        ]
                    )
                ]
            )
        )
    )


def _larger_size(source_claim: Any, wanted: str) -> str:
    """The new volume's size: the sandbox's, unless what it copies is larger."""
    resources = source_claim.spec.resources if source_claim.spec else None
    held = str(((resources.requests if resources else None) or {}).get("storage") or "")
    wanted = wanted or "20Gi"
    return held if (parse_storage_bytes(held) or 0) > (parse_storage_bytes(wanted) or 0) else wanted


def _soft_node_affinity(preferred_node: str | None) -> client.V1Affinity | None:
    """Prefer ``preferred_node`` without requiring it.

    Soft affinity (preferredDuringSchedulingIgnoredDuringExecution) scores the node +100 to
    bypass cloud block-storage re-attach latency (~90s). If the node is cordoned, drained or
    deleted, kube-scheduler places the pod elsewhere instead of leaving it Pending.
    """
    if not preferred_node:
        return None
    return client.V1Affinity(
        node_affinity=client.V1NodeAffinity(
            preferred_during_scheduling_ignored_during_execution=[
                client.V1PreferredSchedulingTerm(
                    weight=100,
                    preference=client.V1NodeSelectorTerm(
                        match_expressions=[
                            client.V1NodeSelectorRequirement(
                                key="kubernetes.io/hostname",
                                operator="In",
                                values=[preferred_node],
                            )
                        ]
                    ),
                )
            ]
        )
    )


class _ExecOutput(ExecStreams):
    """One exec call's output, read from the multiplexed stream."""

    def __init__(self, on_stdout_chunk: Callable[[str], None] | None, nonce: str = "") -> None:
        super().__init__(on_stdout_chunk, nonce)
        self.status_code: int | None = None

    @property
    def exit_code(self) -> int | None:
        """What the wrapper reported, else the status frame; ``None`` when neither arrived."""
        return self.reported_exit if self.reported_exit is not None else self.status_code

    def feed_frame(self, raw: bytes | str | None) -> None:
        """Route one WebSocket frame (first byte is the channel) to the right buffer."""
        if not raw:
            return
        if isinstance(raw, str):
            raw = raw.encode()
        if not isinstance(raw, bytes):
            return
        channel, payload = raw[0], raw[1:]
        if channel == ws_client.STDOUT_CHANNEL:
            self.feed("stdout", payload)
        elif channel == ws_client.STDERR_CHANNEL:
            self.feed("stderr", payload)
        elif channel == ws_client.ERROR_CHANNEL:
            with contextlib.suppress(Exception):
                self.status_code = WsApiClient.parse_error_data(payload.decode(errors="replace"))


_DEATHS = {
    "memory": "ran out of memory",
    "disk": "wrote more outside /workspace than its disk limit allows",
    "evicted": "was evicted from its node",
    "deleted": "was deleted",
    "stopped": "stopped",
}


def _changes_of(pod: Any, spec: WorkspaceSpec) -> frozenset[str]:
    """What the pod was made with that is not what ``spec`` asks for now."""
    annotations = (pod.metadata.annotations or {}) if pod.metadata else {}
    # One made without the identity annotation is taken as made to the specification.
    identity = specification_identity(spec)
    tools = annotations.get(HARNESS_TOOLS_ANNOTATION, "")
    changes = {
        # A pod started before its agent ran a harness lacks the tools.
        TOOLS: bool(spec.harness_tools) and not tools,
        NETWORK: annotations.get(NETWORK_ANNOTATION, "") != network_id(spec),
        SPECIFICATION: tools != spec.harness_tools
        or annotations.get(SPECIFICATION_ANNOTATION, identity) != identity,
    }
    return frozenset(change for change, differs in changes.items() if differs)


def _death_in(pod: Any) -> str | None:
    """Why the pod's sandbox is over, as far as its status says."""
    if pod.metadata is not None and pod.metadata.deletion_timestamp is not None:
        return "deleted"
    status = pod.status
    if status is None:
        return None
    if status.reason == "Evicted":
        # The kubelet's words when it is the sandbox's own doing, not its node's.
        own = re.search(
            r"exceeds the total limit|exceeded its local eph", str(status.message or "")
        )
        return "disk" if own else "evicted"
    for container in status.container_statuses or []:
        terminated = container.state.terminated if container.state else None
        if terminated is not None:
            return "memory" if terminated.reason == "OOMKilled" else "stopped"
    return "stopped" if status.phase in ("Failed", "Succeeded") else None


class K8sSandboxDriver(
    SessionEnvMixin, IdlePauseMixin, SandboxDriverProtocol, WorkspaceSnapshotter
):
    """Manages ephemeral Kubernetes Pods bound to PersistentVolumeClaims."""

    supports_host_patterns = False

    def __init__(
        self,
        namespace: str | None = None,
        storage_class_name: str | None = None,
        cloud_provider: str | None = None,
        default_image: str = "python:3.12-slim",
        grace_period_seconds: int = 5,
        core_v1_api: client.CoreV1Api | None = None,
        ws_core_v1_api: client.CoreV1Api | None = None,
        networking_v1_api: client.NetworkingV1Api | None = None,
    ) -> None:
        self.namespace: str = namespace or os.getenv("K8S_SANDBOX_NAMESPACE") or "agent-sandboxes"
        # The API pods a restricted sandbox must still reach (the git gateway); set by the chart.
        self._platform_peer = PlatformPeer.from_env()
        self.default_image: str = os.getenv("K8S_DEFAULT_IMAGE") or default_image
        self.grace_period_seconds: int = grace_period_seconds

        # Determine storage class based on explicit override or cloud provider mapping
        raw_sc = storage_class_name or os.getenv("K8S_STORAGE_CLASS") or ""
        resolved_sc = raw_sc.strip() or None
        if not resolved_sc:
            raw_provider = (
                cloud_provider
                or os.getenv("K8S_CLOUD_PROVIDER")
                or os.getenv("CLOUD_PROVIDER")
                or ""
            )
            provider = raw_provider.lower()
            resolved_sc = CLOUD_STORAGE_CLASSES.get(provider)
        self.storage_class_name: str | None = resolved_sc

        self._core_v1: client.CoreV1Api | None = core_v1_api
        self._ws_core_v1: client.CoreV1Api | None = ws_core_v1_api
        self._networking_v1: client.NetworkingV1Api | None = networking_v1_api

        # Inactivity lifecycle settings (configured via env or parameters)
        pause_env = os.getenv("SANDBOX_INACTIVITY_PAUSE_SECONDS")
        self.inactivity_pause_seconds: float = (
            float(pause_env) if pause_env is not None else 600.0  # 10m default
        )
        cleanup_env = os.getenv("SANDBOX_INACTIVITY_CLEANUP_SECONDS")
        self.inactivity_cleanup_seconds: float = (
            float(cleanup_env) if cleanup_env is not None else 0.0  # disabled by default
        )

        # Warmed standby pod pool settings
        warmed_env = os.getenv("K8S_WARMED_POOL_SIZE")
        self.warmed_pool_size: int = (
            int(warmed_env) if warmed_env is not None else 0  # Disabled by default
        )
        self.warmed_image: str = os.getenv("K8S_WARMED_IMAGE") or self.default_image

        # Custom registry image pull secrets
        secrets_env = os.getenv("K8S_IMAGE_PULL_SECRETS")
        self.image_pull_secrets: list[str] = (
            [s.strip() for s in secrets_env.split(",") if s.strip()] if secrets_env else []
        )

        # e.g. gvisor / kata-qemu for kernel-level isolation of untrusted agent code.
        # "Always" has every new pod walk the volume and give the group what the user may do.
        self.fs_group_change_policy: str = (
            "Always" if os.getenv("K8S_FS_GROUP_CHANGE_POLICY") == "Always" else "OnRootMismatch"
        )
        self.runtime_class_name: str | None = os.getenv("K8S_SANDBOX_RUNTIME_CLASS") or None
        self.profiles: dict[str, PlacementProfile] = configured_profiles()

        self._specs: dict[str, WorkspaceSpec] = {}
        self._node_affinity_cache: dict[str, str] = {}
        self._destroyed_sessions: set[str] = set()
        self._last_activity: dict[str, float] = {}
        self._held_until: dict[str, float] = {}
        self._holds: dict[str, dict[str, float]] = {}
        self._init_lock = asyncio.Lock()
        # Eviction protection: how many commands are running per session, the state last
        # written to the pod, and a lock so two writes for one pod never cross.
        self._running_commands: dict[str, int] = {}
        self._protection_applied: dict[str, bool] = {}
        self._protection_locks: dict[str, asyncio.Lock] = {}
        self._protection_tasks: set[asyncio.Task[None]] = set()
        # The pod each protection state was written to: a recreated pod starts unprotected.
        self._pod_uids: dict[str, str] = {}
        self._lifecycle_locks: dict[str, asyncio.Lock] = {}
        # Deletions asked for per session: a start that began before one must not outlive it.
        self._deletions: dict[str, int] = {}
        # Sandboxes that ended on their own, and what to tell the agent once they are back.
        self._deaths: dict[str, str] = {}
        self._restart_notices: dict[str, str] = {}
        self._replacements = PendingReplacements()
        self._memory_kills: dict[str, int] = {}

    def _lifecycle_lock(self, session_id: str) -> asyncio.Lock:
        return self._lifecycle_locks.setdefault(session_id, asyncio.Lock())

    def _refuse_deleted(self, session_id: str, deletions: int) -> None:
        if self._deletions.get(session_id, 0) != deletions:
            raise SandboxNotFoundError(f"The sandbox of session {session_id} was deleted.")

    def take_restart_notice(self, session_id: str) -> str | None:
        return self._restart_notices.pop(session_id, None) or self._replacements.take_notice(
            session_id
        )

    def pending_changes(self, session_id: str) -> frozenset[str]:
        return self._replacements.changes(session_id)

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
        # Background processes and turn executions need the pod kept from eviction now.
        with contextlib.suppress(RuntimeError):  # no running loop: the next command syncs it
            task = asyncio.get_running_loop().create_task(self._sync_protection(session_id))
            self._protection_tasks.add(task)
            task.add_done_callback(self._protection_tasks.discard)

    def is_held(self, session_id: str) -> bool:
        """Return True if the sandbox is held awake by an active lease."""
        return self._held_until.get(session_id, 0) > time.time()

    def record_activity(self, session_id: str) -> None:
        """Record interaction timestamp to calculate idle duration for pause and cleanup."""
        self._last_activity[session_id] = time.time()

    async def _ensure_clients(self) -> tuple[client.CoreV1Api, client.CoreV1Api]:
        """Lazily initialize Kubernetes API and WebSocket clients within an active event loop."""
        if self._core_v1 is not None and self._ws_core_v1 is not None:
            return self._core_v1, self._ws_core_v1

        async with self._init_lock:
            if self._core_v1 is None:
                try:
                    # Synchronous in kubernetes_asyncio: awaiting its ``None`` raised and sent
                    # every in-cluster pod down the kubeconfig fallback with a spurious warning.
                    config.load_incluster_config()
                except config.ConfigException:
                    try:
                        await config.load_kube_config()
                    except Exception as err:
                        logger.warning("Failed loading Kubernetes config: %s", err)
                self._core_v1 = client.CoreV1Api(api_client=BoundedApiClient())

            if self._ws_core_v1 is None:
                api_client = getattr(self._core_v1, "api_client", None)
                conf = api_client.configuration if api_client is not None else None
                # Pings keep an idle exec stream open: a load balancer or the control plane drops
                # a silent one after minutes, and a warm harness CLI waits between turns on it.
                ws_api_client = WsApiClient(configuration=conf, heartbeat=EXEC_HEARTBEAT_SECONDS)
                self._ws_core_v1 = client.CoreV1Api(api_client=ws_api_client)

        return self._core_v1, self._ws_core_v1

    async def _networking(self) -> client.NetworkingV1Api:
        if self._networking_v1 is None:
            core_v1, _ = await self._ensure_clients()
            self._networking_v1 = client.NetworkingV1Api(
                api_client=getattr(core_v1, "api_client", None)
            )
        return self._networking_v1

    def _egress_policy_name(self, session_id: str) -> str:
        return f"np-session-{object_name(session_id)}"

    async def _apply_egress_policy(self, spec: WorkspaceSpec) -> list[client.V1HostAlias]:
        """Give a restricted sandbox its own policy (create, or replace on conflict); returns
        the host entries that keep the pod on the addresses the policy allows."""
        networking = await self._networking()
        hosts = await resolve_hosts(spec.egress_allowlist)
        blocked = blocked_for(spec)
        aliases = host_aliases(hosts, blocked)
        policy = build_egress_policy(
            name=self._egress_policy_name(spec.session_id),
            namespace=self.namespace,
            session_label=label_value(spec.session_id),
            cidrs=destinations(spec.egress_allowlist, hosts),
            blocked=blocked,
            labels=self._build_labels(spec),
            internet_except_internal=not spec.egress_allowlist,
            platform_peer=self._platform_peer,
        )
        try:
            await networking.create_namespaced_network_policy(namespace=self.namespace, body=policy)
        except ApiException as err:
            if err.status != 409:
                raise SandboxExecutionError(
                    f"Could not apply the egress policy for {spec.session_id}: {err}"
                ) from err
            await networking.replace_namespaced_network_policy(
                name=policy.metadata.name, namespace=self.namespace, body=policy
            )
        # Policies add up: what an earlier release's opened would stay open.
        await self._delete_earlier_policy(networking, spec.session_id)
        return aliases

    async def _apply_network_in_place(self, core_v1: Any, spec: WorkspaceSpec, pod: str) -> None:
        """Bring a running pod under its present rules. Its host entries cannot change: a listed
        host whose address moved since is out of reach until the pod is replaced."""
        restricted = is_restricted(spec)
        if restricted:
            # Before the label that takes the pod out of the namespace's open policy.
            await self._apply_egress_policy(spec)
        marks = {
            "labels": {EGRESS_LABEL: EGRESS_RESTRICTED if restricted else None},
            "annotations": {NETWORK_ANNOTATION: network_id(spec) if restricted else None},
        }
        try:
            await core_v1.patch_namespaced_pod(
                name=pod, namespace=self.namespace, body={"metadata": marks}
            )
        except ApiException as err:
            raise SandboxError(
                f"The sandbox's new network rules could not be applied: {api_message(err)}"
            ) from err
        if not restricted:
            await self._delete_egress_policy(spec.session_id)

    async def _delete_earlier_policy(self, networking: Any, session_id: str) -> None:
        """Delete the session's policy under the shortened name, unless it is another one's."""
        earlier = f"np-session-{shortened_name(session_id)}"
        if earlier == self._egress_policy_name(session_id):
            return
        try:
            policy = await networking.read_namespaced_network_policy(
                name=earlier, namespace=self.namespace
            )
            if belongs_to(policy, session_id):
                await networking.delete_namespaced_network_policy(
                    name=earlier, namespace=self.namespace
                )
        except ApiException as err:
            if err.status != 404:
                logger.warning("Could not remove the network policy %s: %s", earlier, err)

    async def _delete_egress_policy(self, session_id: str) -> None:
        """Remove the sandbox's policy, whatever this process knows of the session: one left
        from a restricted past outlives it otherwise. Best effort: a missing policy (or an older
        chart whose role cannot touch policies) must never block destroying the workspace."""
        try:
            networking = await self._networking()
            await self._delete_earlier_policy(networking, session_id)
            await networking.delete_namespaced_network_policy(
                name=self._egress_policy_name(session_id), namespace=self.namespace
            )
        except ApiException as err:
            if err.status not in (403, 404):
                logger.warning("Egress policy deletion error during destroy: %s", err)
        except Exception as err:
            logger.debug("Egress policy deletion skipped: %s", err)

    def _pvc_name(self, session_id: str) -> str:
        return f"pvc-session-{object_name(session_id)}"

    def _restored_name(self, session_id: str, generation: int | str = "") -> str:
        """``<claim>-r<generation>``, the claim shortened so the whole fits a label value.
        Without a generation, the start every restored claim of the session has."""
        base, room = self._pvc_name(session_id), CLAIM_NAME_LIMIT - len("-r9999")
        if len(base) > room:
            digest = hashlib.sha256(session_id.encode()).hexdigest()[:6]
            base = f"{base[: room - 7]}-{digest}"
        return f"{base}-r{generation}"

    def _generation(self, session_id: str, claim: Any) -> int | None:
        """How many restores led to this claim; None when it is not one of the session's."""
        name = claim.metadata.name
        if name == self._pvc_name(session_id):
            return 0
        # An earlier release's name, which sessions with long ids may have in common.
        if name == f"pvc-session-{shortened_name(session_id)}" and belongs_to(claim, session_id):
            return 0
        number = name.removeprefix(self._restored_name(session_id))
        return int(number) if number != name and number.isdecimal() else None

    def _pod_name(self, session_id: str) -> str:
        return f"pod-session-{object_name(session_id)}"

    async def _pod_name_of(self, session_id: str) -> str:
        """The name of the session's pod: its own, or the shortened one an earlier release gave
        the pod that is still there."""
        name, earlier = self._pod_name(session_id), f"pod-session-{shortened_name(session_id)}"
        if earlier == name:
            return name
        core_v1, _ = await self._ensure_clients()
        try:
            pod = await core_v1.read_namespaced_pod(name=earlier, namespace=self.namespace)
        except ApiException as err:
            if err.status == 404:
                return name
            raise SandboxError(f"Failed looking for pod {earlier}: {api_message(err)}") from err
        return earlier if belongs_to(pod, session_id) else name

    def _pod_security_context(self, spec: WorkspaceSpec) -> client.V1PodSecurityContext | None:
        # fs_group makes the PVC writable by the unprivileged user. It is set even when the
        # organization does not *require* non-root: the default devbox image runs as uid 1000
        # on its own, and a root-owned volume would be read-only to it. Applied to a new volume
        # only: at each pod it would undo the modes the files were given (a private key's 0600).
        context = client.V1PodSecurityContext(
            fs_group=SANDBOX_UID, fs_group_change_policy=self.fs_group_change_policy
        )
        if spec.require_non_root:
            context.run_as_non_root = True
            context.run_as_user = SANDBOX_UID
        return context

    def _build_labels(self, spec: WorkspaceSpec) -> dict[str, str]:
        labels = {
            SESSION_LABEL: label_value(spec.session_id),
            "tenant.org.id": label_value(spec.tenant_org_id),
            "tenant.user.id": label_value(spec.tenant_user_id),
            "app.kubernetes.io/managed-by": "majordome",
        }
        if is_restricted(spec):
            # Excluded from the namespace-wide internet policy; the per-sandbox one governs it.
            labels[EGRESS_LABEL] = EGRESS_RESTRICTED
        return labels

    async def _claims(self, core_v1: Any, session_id: str) -> list[Any]:
        """The session's claims, one still being restored included, the newest first."""
        listed = await core_v1.list_namespaced_persistent_volume_claim(
            namespace=self.namespace,
            label_selector=f"{SESSION_LABEL}={label_value(session_id)}",
        )
        claims = [
            (generation, claim)
            for claim in listed.items
            if (generation := self._generation(session_id, claim)) is not None
            and claim.metadata.deletion_timestamp is None
        ]
        return [claim for _, claim in sorted(claims, key=lambda c: c[0], reverse=True)]

    async def _current_claim(self, session_id: str) -> Any | None:
        core_v1, _ = await self._ensure_clients()
        for claim in await self._claims(core_v1, session_id):
            if not _is_restoring(claim):
                return claim
        return await self._read_claim(core_v1, self._pvc_name(session_id))

    async def _read_claim(self, core_v1: Any, name: str) -> Any | None:
        try:
            return await core_v1.read_namespaced_persistent_volume_claim(
                name=name, namespace=self.namespace
            )
        except ApiException as err:
            if err.status == 404:
                return None
            raise

    async def _claim_name(self, session_id: str) -> str:
        claim = await self._current_claim(session_id)
        name = claim.metadata.name if claim is not None and claim.metadata else None
        return name if isinstance(name, str) else self._pvc_name(session_id)

    async def ensure_workspace(self, spec: WorkspaceSpec) -> None:
        """Provision PersistentVolumeClaim for the session if it does not already exist."""
        self._specs[spec.session_id] = spec
        self._destroyed_sessions.discard(spec.session_id)
        deletions = self._deletions.get(spec.session_id, 0)
        async with self._lifecycle_lock(spec.session_id):
            self._refuse_deleted(spec.session_id, deletions)
            await self._ensure_claim(spec)

    async def _ensure_claim(self, spec: WorkspaceSpec, size: str = "") -> None:
        core_v1, _ = await self._ensure_clients()
        pvc_name = self._pvc_name(spec.session_id)
        try:
            if (current := await self._current_claim(spec.session_id)) is not None:
                await self._sign_claim(core_v1, current, spec.session_id)
                return
        except ApiException as err:
            raise SandboxError(f"Error checking PVC {pvc_name}: {err}") from err

        storage_size = size or spec.resources.disk_size or "20Gi"
        profile = self._profile_of(spec)
        pvc_manifest = client.V1PersistentVolumeClaim(
            metadata=client.V1ObjectMeta(
                name=pvc_name,
                namespace=self.namespace,
                labels=self._build_labels(spec),
                annotations={
                    SESSION_ID_ANNOTATION: spec.session_id,
                    **({PROFILE_ANNOTATION: spec.profile} if spec.profile else {}),
                },
            ),
            spec=client.V1PersistentVolumeClaimSpec(
                access_modes=["ReadWriteOnce"],
                resources=client.V1VolumeResourceRequirements(requests={"storage": storage_size}),
                storage_class_name=(profile.storage_class_name if profile else None)
                or self.storage_class_name,
            ),
        )

        try:
            await core_v1.create_namespaced_persistent_volume_claim(
                namespace=self.namespace,
                body=pvc_manifest,
            )
        except ApiException as err:
            if err.status != 409:
                raise creation_error(f"PVC {pvc_name}", err) from err

    async def _sign_claim(self, core_v1: Any, claim: Any, session_id: str) -> None:
        """Write the session's id on a claim an earlier release made without it."""
        if annotated_session(claim):
            return
        try:
            await core_v1.patch_namespaced_persistent_volume_claim(
                name=claim.metadata.name,
                namespace=self.namespace,
                body={"metadata": {"annotations": {SESSION_ID_ANNOTATION: session_id}}},
            )
        except ApiException as err:
            logger.warning("Could not write its session on %s: %s", claim.metadata.name, err)

    async def _wait_for_pod_running(
        self,
        core_v1: client.CoreV1Api,
        pod_name: str,
        session_id: str,
        timeout_seconds: float = 60.0,
    ) -> client.V1Pod:
        """Poll until pod transitions into Running state, recording scheduled nodeName."""
        start_time = time.monotonic()
        deletions = self._deletions.get(session_id, 0)
        while time.monotonic() - start_time < timeout_seconds:
            self._refuse_deleted(session_id, deletions)
            try:
                pod = await core_v1.read_namespaced_pod(
                    name=pod_name,
                    namespace=self.namespace,
                )
                phase = pod.status.phase if pod.status else None

                if phase == "Running":
                    if pod.spec and pod.spec.node_name:
                        self._node_affinity_cache[session_id] = pod.spec.node_name
                    return pod

                if phase in ("Failed", "Unknown"):
                    reason = pod.status.reason if pod.status else "Unknown"
                    raise SandboxExecutionError(
                        f"Pod {pod_name} entered failed phase '{phase}' ({reason})"
                    )
                _raise_if_container_cannot_start(pod, pod_name)

            except ApiException as err:
                if err.status != 404:
                    raise SandboxError(f"Failed querying pod {pod_name}: {err}") from err
                # Gone while we waited: another replica deleted the session, or the pod only.
                if await self._current_claim(session_id) is None:
                    raise SandboxNotFoundError(
                        f"The sandbox of session {session_id} was deleted."
                    ) from err

            await asyncio.sleep(0.1)

        raise SandboxTimeoutError(f"Timed out waiting for Pod {pod_name} to enter Running state")

    async def _await_start(self, core_v1: client.CoreV1Api, pod_name: str, session_id: str) -> None:
        """Wait for the pod to run; a pod that cannot start is removed, a slow one is kept."""
        try:
            await self._wait_for_pod_running(
                core_v1, pod_name, session_id, timeout_seconds=POD_START_TIMEOUT_SECONDS
            )
        except SandboxTimeoutError as err:
            # Still Pending: usually a node being added or a large image being pulled. The pod
            # is kept so the next start resumes the wait instead of queueing a new pod.
            raise SandboxTimeoutError(
                f"The sandbox is still starting after {POD_START_TIMEOUT_SECONDS:.0f}s (pod "
                f"{pod_name} is waiting for a node or its image); it keeps starting, so retry "
                "the same command in a minute."
            ) from err
        except SandboxError:
            # A pod that never started keeps its image: remove it so the next attempt (after
            # the image or catalogue is fixed) creates a fresh one instead of reusing it.
            await self._delete_pod_quietly(core_v1, pod_name)
            raise
        # A new pod carries no eviction protection yet: write what the session needs now.
        self._protection_applied[session_id] = False
        if self._wants_protection(session_id):
            await self._sync_protection(session_id)
        self.record_activity(session_id)

    async def start_sandbox(self, session_id: str) -> None:
        """Spin up ephemeral pod mounting the session PVC with node-affinity pinning."""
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

        core_v1, _ = await self._ensure_clients()
        async with self._lifecycle_lock(session_id):
            self._refuse_deleted(session_id, deletions)
            await self._ensure_claim(spec)
            pod_name = await self._pod_name_of(session_id)
            waits = await self._create_pod_if_needed(core_v1, spec, pod_name)
            # Under the lock: a sweep about to pause this sandbox sees that it is wanted.
            self.record_activity(session_id)
        if waits:
            self._refuse_deleted(session_id, deletions)
            await self._await_start(core_v1, pod_name, session_id)
            if self._deletions.get(session_id, 0) != deletions:
                await self._delete_pod_quietly(core_v1, pod_name)
                self._refuse_deleted(session_id, deletions)
            if reason := self._deaths.pop(session_id, None):
                self._restart_notices[session_id] = (
                    f"[majordome] The sandbox was restarted: the previous one {_DEATHS[reason]}. "
                    "Background processes and files in /tmp are gone; start again what you need."
                )

    async def _create_pod_if_needed(self, core_v1: Any, spec: WorkspaceSpec, pod_name: str) -> bool:
        """Create the sandbox's pod; False when the running one is current."""
        session_id = spec.session_id
        try:
            existing_pod = await core_v1.read_namespaced_pod(
                name=pod_name,
                namespace=self.namespace,
            )
            phase = existing_pod.status.phase if existing_pod.status else None
            reason = existing_pod.status.reason if existing_pod.status else None
            is_evicted = reason == "Evicted" or phase in ("Failed", "Unknown")
            is_terminating = (
                existing_pod.metadata is not None
                and existing_pod.metadata.deletion_timestamp is not None
            )

            changed = _changes_of(existing_pod, spec)
            current = not changed
            if phase == "Running" and not is_evicted and not is_terminating:
                if current:
                    self._replacements.settle(session_id)
                if current or await self._is_kept(core_v1, spec, pod_name, changed):
                    if existing_pod.spec and existing_pod.spec.node_name:
                        self._node_affinity_cache[session_id] = existing_pod.spec.node_name
                    return False
            if phase == "Pending" and not is_terminating and current:
                # An earlier start ran out of time while the pod waited for a node or its image:
                # keep waiting on it, since recreating it would start scheduling over.
                return True

            if is_evicted and not is_terminating:
                self._deaths.setdefault(session_id, _death_in(existing_pod) or "stopped")
            # Force purge dead, evicted, or failed pod before recreating
            await core_v1.delete_namespaced_pod(
                name=pod_name,
                namespace=self.namespace,
                grace_period_seconds=0,
            )
            await asyncio.sleep(0.2)
        except ApiException as err:
            if err.status != 404:
                raise SandboxError(f"Error checking existing Pod {pod_name}: {err}") from err

        preferred_node = await self._preferred_node(core_v1, session_id)
        aliases: list[client.V1HostAlias] = []
        if is_restricted(spec):
            # The policy must exist before the pod, or it would briefly run unrestricted.
            aliases = await self._apply_egress_policy(spec)
        else:
            # Policies add up: one left from a stricter past would still open what it listed.
            await self._delete_egress_policy(session_id)
        pod_manifest = self._build_pod(
            spec,
            pod_name,
            _soft_node_affinity(preferred_node),
            await self._claim_name(session_id),
        )
        if aliases:
            pod_manifest.spec.host_aliases = aliases

        self._memory_kills.pop(session_id, None)
        self._replacements.settle(session_id)
        try:
            await core_v1.create_namespaced_pod(
                namespace=self.namespace,
                body=pod_manifest,
            )
        except ApiException as err:
            if err.status != 409:
                raise creation_error(f"Pod {pod_name}", err) from err
        return True

    async def _is_kept(
        self, core_v1: Any, spec: WorkspaceSpec, pod_name: str, changed: frozenset[str]
    ) -> bool:
        """Whether a running pod made otherwise stays for now, because something runs in it. Its
        network then follows the present rules all the same."""
        if not await is_in_use(self._file_runner(spec.session_id, is_activity=False)):
            return False
        if NETWORK in changed:
            await self._apply_network_in_place(core_v1, spec, pod_name)
        refuse_without_tools(changed)
        self._replacements.postpone(
            spec.session_id, specification_identity(spec), changed - {NETWORK}
        )
        return True

    async def _preferred_node(self, core_v1: client.CoreV1Api, session_id: str) -> str | None:
        """The node whose volume attachment or warm pods make it the cheapest place to resume."""
        if session_id in self._node_affinity_cache:
            return self._node_affinity_cache[session_id]
        if self.warmed_pool_size <= 0:
            return None
        # When warm pods are enabled, prefer worker nodes that already have warm pods running
        for i in range(self.warmed_pool_size):
            try:
                warm_pod = await core_v1.read_namespaced_pod(
                    name=self._warm_pod_name(i),
                    namespace=self.namespace,
                )
            except Exception:
                continue
            if (
                warm_pod.status
                and warm_pod.status.phase == "Running"
                and warm_pod.spec
                and warm_pod.spec.node_name
            ):
                return warm_pod.spec.node_name
        return None

    def _build_pod(
        self,
        spec: WorkspaceSpec,
        pod_name: str,
        affinity: client.V1Affinity | None,
        claim_name: str = "",
    ) -> client.V1Pod:
        """The pod manifest for a session's sandbox."""
        pvc_name = claim_name or self._pvc_name(spec.session_id)
        profile = self._profile_of(spec)
        limits, requests = _sizing(spec, profile)

        combined_env = {**DEFAULT_SANDBOX_CACHE_ENV, **spec.env_vars}
        env_vars = [client.V1EnvVar(name=k, value=str(v)) for k, v in combined_env.items()]

        # Respect custom container image from WorkspaceSpec or fall back to default
        target_image = spec.container_image or self.default_image

        image_pull_refs = [
            client.V1LocalObjectReference(name=s) for s in self.image_pull_secrets
        ] or None

        # Unmanaged pods are annotated safe-to-evict by default so Cluster Autoscaler
        # and Karpenter can downscale nodes or drain nodes during upgrades when idle.
        annotations = {
            CLUSTER_AUTOSCALER_SAFE_TO_EVICT: "true",
            KARPENTER_DO_NOT_DISRUPT: "false",
            **(profile.annotations if profile else {}),
            SESSION_ID_ANNOTATION: spec.session_id,
            SPECIFICATION_ANNOTATION: specification_identity(spec),
            **({HARNESS_TOOLS_ANNOTATION: spec.harness_tools} if spec.harness_tools else {}),
            **({NETWORK_ANNOTATION: network_id(spec)} if is_restricted(spec) else {}),
        }
        # The platform's own labels win: they are how it finds and isolates its pods.
        labels = {**(profile.labels if profile else {}), **self._build_labels(spec)}

        return client.V1Pod(
            metadata=client.V1ObjectMeta(
                name=pod_name,
                namespace=self.namespace,
                labels=labels,
                annotations=annotations,
            ),
            spec=client.V1PodSpec(
                affinity=affinity,
                node_selector=dict(profile.node_selector)
                if profile and profile.node_selector
                else None,
                tolerations=_tolerations(profile),
                priority_class_name=profile.priority_class_name if profile else None,
                restart_policy="Never",
                termination_grace_period_seconds=self.grace_period_seconds,
                automount_service_account_token=False,
                # The container's own PID 1 is `tail`, which never reaps children, so every killed or
                # finished process would linger as a zombie. With a shared process namespace the
                # pause container is PID 1 and reaps them (Docker sandboxes use `init` for this).
                share_process_namespace=True,
                image_pull_secrets=image_pull_refs,
                runtime_class_name=(profile.runtime_class_name if profile else None)
                or self.runtime_class_name,
                security_context=self._pod_security_context(spec),
                containers=[
                    client.V1Container(
                        name="sandbox",
                        image=target_image,
                        command=["tail", "-f", "/dev/null"],
                        working_dir="/workspace",
                        env=env_vars,
                        resources=client.V1ResourceRequirements(limits=limits, requests=requests),
                        security_context=client.V1SecurityContext(
                            allow_privilege_escalation=False,
                            capabilities=client.V1Capabilities(
                                drop=sandbox_dropped_capabilities(spec.require_non_root)
                            ),
                            seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
                        ),
                        volume_mounts=[
                            client.V1VolumeMount(
                                name="workspace-storage",
                                mount_path="/workspace",
                            ),
                            *_harness_tools_mounts(spec),
                        ],
                    )
                ],
                init_containers=_harness_tools_init(spec),
                volumes=[
                    client.V1Volume(
                        name="workspace-storage",
                        persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                            claim_name=pvc_name,
                        ),
                    ),
                    *_harness_tools_volumes(spec),
                ],
            ),
        )

    def _profile_of(self, spec: WorkspaceSpec) -> PlacementProfile | None:
        if not spec.profile:
            return None
        profile = self.profiles.get(spec.profile)
        if profile is None:
            raise SandboxError(
                f"Sandbox profile '{spec.profile}' is not defined by this deployment "
                f"({PROFILES_ENV}); an administrator must choose another one for this sandbox."
            )
        return profile

    async def _delete_pod_quietly(self, core_v1: client.CoreV1Api, pod_name: str) -> None:
        try:
            await core_v1.delete_namespaced_pod(
                name=pod_name, namespace=self.namespace, grace_period_seconds=0
            )
        except ApiException as err:
            if err.status != 404:
                logger.warning(
                    "Could not remove the pod %s that failed to start: %s", pod_name, err
                )

    async def hibernate_sandbox(self, session_id: str) -> None:
        """Scale compute to zero by deleting the Pod while retaining the PVC volume."""
        core_v1, _ = await self._ensure_clients()
        # Both, should a replica of the earlier release have started one during an upgrade.
        for pod_name in sorted({self._pod_name(session_id), await self._pod_name_of(session_id)}):
            try:
                await core_v1.delete_namespaced_pod(
                    name=pod_name,
                    namespace=self.namespace,
                    grace_period_seconds=self.grace_period_seconds,
                )
            except ApiException as err:
                if err.status != 404:
                    raise SandboxError(f"Failed hibernating Pod {pod_name}: {err}") from err

    # -- workspace snapshots -------------------------------------------------------------------

    async def _snapshots_api(self) -> client.CustomObjectsApi:
        core_v1, _ = await self._ensure_clients()
        return client.CustomObjectsApi(api_client=getattr(core_v1, "api_client", None))

    async def snapshot_workspace(self, session_id: str, label: str) -> WorkspaceSnapshot:
        """A ``VolumeSnapshot`` of the session's PVC, ready (or failed) before this returns."""
        if await self._current_claim(session_id) is None:
            raise SandboxNotFoundError(f"Session {session_id} has no workspace.")
        snapshot_id = f"snap-{uuid.uuid4().hex[:10]}"
        name = f"{self._pvc_name(session_id)}-{snapshot_id}"[:253]
        snapshot_class = os.getenv("K8S_VOLUME_SNAPSHOT_CLASS") or None
        body = {
            "apiVersion": f"{SNAPSHOT_GROUP}/{SNAPSHOT_VERSION}",
            "kind": "VolumeSnapshot",
            "metadata": {
                "name": name,
                "labels": {
                    SESSION_LABEL: label_value(session_id),
                    "app.kubernetes.io/managed-by": "majordome",
                },
            },
            "spec": {
                **({"volumeSnapshotClassName": snapshot_class} if snapshot_class else {}),
                "source": {"persistentVolumeClaimName": await self._claim_name(session_id)},
            },
        }
        api = await self._snapshots_api()
        try:
            await api.create_namespaced_custom_object(
                SNAPSHOT_GROUP, SNAPSHOT_VERSION, self.namespace, SNAPSHOT_PLURAL, body
            )
        except ApiException as err:
            raise SandboxError(f"Could not snapshot the workspace of {session_id}: {err}") from err
        size = await self._wait_for_snapshot(api, name)
        return WorkspaceSnapshot(
            id=snapshot_id,
            session_id=session_id,
            label=label,
            created_at=int(time.time()),
            location=name,
            driver="k8s",
            size_bytes=size,
        )

    async def _wait_for_snapshot(self, api: client.CustomObjectsApi, name: str) -> int | None:
        deadline = time.monotonic() + SNAPSHOT_READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            found = await api.get_namespaced_custom_object(
                SNAPSHOT_GROUP, SNAPSHOT_VERSION, self.namespace, SNAPSHOT_PLURAL, name
            )
            status = (found or {}).get("status") or {}
            if status.get("error"):
                raise SandboxError(f"Snapshot {name} failed: {status['error'].get('message')}")
            if status.get("readyToUse"):
                return parse_storage_bytes(str(status.get("restoreSize") or ""))
            await asyncio.sleep(2.0)
        raise SandboxError(
            f"Snapshot {name} was not ready after {SNAPSHOT_READY_TIMEOUT_SECONDS:.0f}s"
        )

    async def restore_workspace(self, session_id: str, snapshot: WorkspaceSnapshot) -> None:
        """Replace the session's PVC with one provisioned from the snapshot (same size and class).

        The new claim is built beside the current one under the next generation's name, which
        lets one restore run at a time whichever replica it is on. It becomes the workspace when
        its label is removed; the old claim is deleted only after that.
        """
        async with self._lifecycle_lock(session_id):
            core_v1, _ = await self._ensure_clients()
            current = await self._current_claim(session_id)
            if current is None:
                raise SandboxError(f"The workspace of {session_id} is gone.")
            await self._require_snapshot(snapshot)
            spec = self._restore_spec(session_id, current)
            generation = (self._generation(session_id, current) or 0) + 1
            manifest = self._restored_claim(session_id, spec, current, generation, snapshot)
            outdated = {current.metadata.name}
            for claim in await self._claims(core_v1, session_id):
                if (self._generation(session_id, claim) or 0) < generation:
                    outdated.add(claim.metadata.name)
            restored = await self._create_restored(core_v1, manifest, snapshot.id)
            try:
                # A claim is only provisioned once a pod uses it: run one, so that a snapshot
                # the storage cannot restore fails here, with the workspace still in place.
                async with self._volume_pod(spec, [(manifest.metadata.name, False)]):
                    pass
                await self.hibernate_sandbox(session_id)
                await self._finish_restore(core_v1, restored)
            except BaseException as err:
                await asyncio.shield(
                    self._delete_claim(core_v1, manifest.metadata.name, uid=restored.metadata.uid)
                )
                if not isinstance(err, Exception):
                    raise
                raise SandboxError(
                    f"Snapshot {snapshot.id} could not be restored, and the workspace was left "
                    f"as it was: {err}"
                ) from err
            self._node_affinity_cache.pop(session_id, None)
            # One that stays is no longer the workspace, and the next restore removes it.
            for name in sorted(outdated):
                await self._delete_claim(core_v1, name)

    def _restored_claim(
        self,
        session_id: str,
        spec: WorkspaceSpec,
        current: Any,
        generation: int,
        snapshot: WorkspaceSnapshot,
    ) -> client.V1PersistentVolumeClaim:
        return client.V1PersistentVolumeClaim(
            metadata=client.V1ObjectMeta(
                name=self._restored_name(session_id, generation),
                namespace=self.namespace,
                labels={
                    **current.metadata.labels,
                    BACKUP_OF_LABEL: current.metadata.labels.get(
                        BACKUP_OF_LABEL, current.metadata.name
                    ),
                    RESTORING_LABEL: "true",
                },
                annotations={
                    SESSION_ID_ANNOTATION: session_id,
                    **({PROFILE_ANNOTATION: spec.profile} if spec.profile else {}),
                },
            ),
            spec=client.V1PersistentVolumeClaimSpec(
                access_modes=current.spec.access_modes,
                resources=current.spec.resources,
                storage_class_name=current.spec.storage_class_name,
                data_source=client.V1TypedLocalObjectReference(
                    api_group=SNAPSHOT_GROUP, kind="VolumeSnapshot", name=snapshot.location
                ),
            ),
        )

    async def _create_restored(self, core_v1: Any, manifest: Any, snapshot_id: str) -> Any:
        """Create the claim, whose name another restore of the session holds while it runs."""
        name = manifest.metadata.name
        unchanged = (
            f"Snapshot {snapshot_id} could not be restored, and the workspace was left as it was"
        )
        deadline = time.monotonic() + CLAIM_REMOVAL_SECONDS
        while time.monotonic() < deadline:
            # Read before creating: a full quota would otherwise hide what holds the name.
            holder = await self._read_claim(core_v1, name)
            if holder is not None and holder.metadata.deletion_timestamp is not None:
                await self._release_claim(core_v1, name)
            if holder is None:
                try:
                    return await core_v1.create_namespaced_persistent_volume_claim(
                        self.namespace, manifest
                    )
                except ApiException as err:
                    if err.status != 409:
                        raise SandboxError(
                            f"{unchanged}: the cluster refused the volume the restored copy is "
                            f"built in ({api_message(err)}). A restore needs room for one more "
                            "volume in the sandbox namespace's quota."
                        ) from err
            elif holder.metadata.deletion_timestamp is None:
                if not _is_abandoned(holder):
                    raise SandboxError(
                        f"{unchanged}: another restore of it is running or has just finished. "
                        "Try again in a few minutes."
                    )
                # Only as it was read: its restore may be finishing this very moment.
                await self._delete_claim(
                    core_v1,
                    name,
                    uid=holder.metadata.uid,
                    resource_version=holder.metadata.resource_version,
                )
            await asyncio.sleep(0.5)
        raise SandboxError(f"{unchanged}: an earlier restore's volume is still being removed.")

    async def _release_claim(self, core_v1: Any, name: str) -> None:
        """Delete the volume pods that keep a deleted claim from going: the process that would
        have deleted them is gone, and they would only end at their own deadline."""
        try:
            pods = await self._volume_pods(core_v1)
        except ApiException as err:
            logger.warning("Could not look for the pods that hold %s: %s", name, err)
            return
        for pod in pods:
            mounted = [volume.persistent_volume_claim for volume in pod.spec.volumes or []]
            if name in {claim.claim_name for claim in mounted if claim is not None}:
                await self._delete_pod_quietly(core_v1, pod.metadata.name)

    async def _volume_pods(self, core_v1: Any) -> list[Any]:
        pods = await core_v1.list_namespaced_pod(
            namespace=self.namespace, label_selector=f"{VOLUME_POD_LABEL}=true"
        )
        return list(pods.items)

    async def _remove_finished_volume_pods(self) -> None:
        """Those past their deadline: the process that ran them ended before it deleted them."""
        core_v1, _ = await self._ensure_clients()
        for pod in await self._volume_pods(core_v1):
            if pod.status is not None and pod.status.phase in ("Failed", "Succeeded"):
                await self._delete_pod_quietly(core_v1, pod.metadata.name)

    async def _finish_restore(self, core_v1: Any, restored: Any) -> None:
        """Make ``restored`` the workspace, unless another replica deleted it meanwhile."""
        done = await core_v1.patch_namespaced_persistent_volume_claim(
            name=restored.metadata.name,
            namespace=self.namespace,
            body={"metadata": {"uid": restored.metadata.uid, "labels": {RESTORING_LABEL: None}}},
        )
        # A claim deleted while a pod still held it accepts the change, then goes.
        if done.metadata.deletion_timestamp is not None:
            raise SandboxError("the restored volume was deleted before it could be used.")

    async def _require_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        api = await self._snapshots_api()
        try:
            found = await api.get_namespaced_custom_object(
                SNAPSHOT_GROUP, SNAPSHOT_VERSION, self.namespace, SNAPSHOT_PLURAL, snapshot.location
            )
        except ApiException as err:
            missing = "no longer exists" if err.status == 404 else f"cannot be read ({err.reason})"
            raise SandboxError(f"Snapshot {snapshot.id} {missing}.") from err
        if not ((found or {}).get("status") or {}).get("readyToUse"):
            raise SandboxError(f"Snapshot {snapshot.id} is not ready to be restored.")

    async def _delete_claim(
        self, core_v1: Any, name: str, *, uid: str = "", resource_version: str | None = None
    ) -> str:
        """Delete the claim; with ``uid``, only if it is still that one. Why it could not, or
        nothing."""
        only: dict[str, Any] = {}
        if uid:
            preconditions = client.V1Preconditions(uid=uid, resource_version=resource_version)
            only["body"] = client.V1DeleteOptions(preconditions=preconditions)
        try:
            await core_v1.delete_namespaced_persistent_volume_claim(
                name=name, namespace=self.namespace, **only
            )
        except ApiException as err:
            if err.status != 404:
                logger.warning("Could not delete the volume claim %s: %s", name, err)
                return api_message(err)
        return ""

    def _restore_spec(self, session_id: str, claim: Any) -> WorkspaceSpec:
        """The session's spec, or after a restart of the API one placed as its claim says."""
        if spec := self._specs.get(session_id):
            return spec
        annotations = claim.metadata.annotations
        profile = annotations.get(PROFILE_ANNOTATION) if isinstance(annotations, dict) else None
        return WorkspaceSpec(
            session_id=session_id,
            tenant_org_id="default",
            tenant_user_id="default",
            container_image=self.default_image,
            profile=profile or "",
        )

    @contextlib.asynccontextmanager
    async def _volume_pod(
        self, spec: WorkspaceSpec, claims: list[tuple[str, bool]], node: str = ""
    ) -> AsyncIterator[str]:
        """A short-lived pod of the sandbox's image, user and network rules that mounts
        ``claims`` (name, read only) at ``/volumes/<index>``; yields its name once it runs."""
        core_v1, _ = await self._ensure_clients()
        name = f"pod-vol-{shortened_name(spec.session_id)[:40]}-{uuid.uuid4().hex[:8]}"
        aliases = await self._apply_egress_policy(spec) if is_restricted(spec) else []
        affinity = _required_node(node) if node else None
        pod = self._build_pod(dataclasses.replace(spec, harness_tools=""), name, affinity)
        pod.metadata.labels[VOLUME_POD_LABEL] = "true"
        pod.spec.active_deadline_seconds = VOLUME_COPY_TIMEOUT_SECONDS + 60
        if aliases:
            pod.spec.host_aliases = aliases
        container = pod.spec.containers[0]
        container.working_dir = "/"
        container.resources = client.V1ResourceRequirements(
            requests={"cpu": "100m", "memory": "128Mi"}, limits={"cpu": "1", "memory": "1Gi"}
        )
        container.volume_mounts = [
            client.V1VolumeMount(
                name=f"volume-{i}", mount_path=f"/volumes/{i}", read_only=read_only
            )
            for i, (_, read_only) in enumerate(claims)
        ]
        pod.spec.volumes = [
            client.V1Volume(
                name=f"volume-{i}",
                persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                    claim_name=claim, read_only=read_only
                ),
            )
            for i, (claim, read_only) in enumerate(claims)
        ]
        await core_v1.create_namespaced_pod(namespace=self.namespace, body=pod)
        try:
            await self._wait_for_volume_pod(core_v1, name)
            yield name
        finally:
            await asyncio.shield(self._delete_pod_quietly(core_v1, name))

    async def _wait_for_volume_pod(self, core_v1: Any, pod_name: str) -> None:
        deadline = time.monotonic() + VOLUME_POD_START_SECONDS
        while time.monotonic() < deadline:
            pod = await core_v1.read_namespaced_pod(name=pod_name, namespace=self.namespace)
            if pod.status and pod.status.phase == "Running":
                return
            if pod.status and pod.status.phase in ("Failed", "Succeeded"):
                raise SandboxError(f"Pod {pod_name} stopped before the volume could be used.")
            _raise_if_container_cannot_start(pod, pod_name)
            await asyncio.sleep(0.5)
        raise SandboxTimeoutError(
            f"The volume was not provisioned within {VOLUME_POD_START_SECONDS:.0f}s."
        )

    async def copy_workspace(self, source_session_id: str, spec: WorkspaceSpec) -> CopiedWorkspace:
        """Give ``spec``'s session a volume holding a copy of the source's, through a pod that
        mounts both (no CSI cloning needed)."""
        if await self._current_claim(source_session_id) is None:
            await self.ensure_workspace(spec)
            return CopiedWorkspace(files=0, is_repository=False)
        session_id = spec.session_id
        self._specs[session_id] = spec
        self._destroyed_sessions.discard(session_id)
        core_v1, _ = await self._ensure_clients()
        # The source's lock too: its pod, started on another node during the copy, could not
        # attach a volume the copy holds, and a restore would delete the claim being read.
        async with self._lifecycle_lock(source_session_id), self._lifecycle_lock(session_id):
            source = await self._current_claim(source_session_id)
            if source is None:
                raise SandboxNotFoundError(f"The workspace of {source_session_id} is gone.")
            if await self._current_claim(session_id) is not None:
                raise SandboxError(f"Session {session_id} already has a workspace.")
            await self._ensure_claim(spec, _larger_size(source, spec.resources.disk_size))
            target = await self._claim_name(session_id)
            try:
                report, node = await self._copy_between(
                    spec, source.metadata.name, target, await self._node_of(source_session_id)
                )
            except BaseException as err:
                await asyncio.shield(self._delete_claim(core_v1, target))
                await asyncio.shield(self._delete_egress_policy(session_id))
                if not isinstance(err, Exception):
                    raise
                raise SandboxFilesystemError(f"The workspace could not be copied: {err}") from err
        if node:
            self._node_affinity_cache[session_id] = node
        return report

    async def _node_of(self, session_id: str) -> str:
        """The node the session's pod holds its volume on, or ``""``."""
        core_v1, _ = await self._ensure_clients()
        try:
            pod = await core_v1.read_namespaced_pod(
                name=await self._pod_name_of(session_id), namespace=self.namespace
            )
        except ApiException as err:
            if err.status == 404:
                return ""
            raise
        # A pod still pulling its image already holds the volume on the node it was given.
        holds = pod.status is not None and pod.status.phase in ("Pending", "Running")
        return str(pod.spec.node_name or "") if holds and pod.spec else ""

    async def _copy_between(
        self, spec: WorkspaceSpec, source: str, target: str, node: str
    ) -> tuple[CopiedWorkspace, str]:
        core_v1, ws_core_v1 = await self._ensure_clients()
        async with self._volume_pod(spec, [(source, True), (target, False)], node) as pod_name:
            pod = await core_v1.read_namespaced_pod(name=pod_name, namespace=self.namespace)
            nonce = new_marker_nonce()
            output = _ExecOutput(None, nonce)
            script = copy_script("/volumes/0", "/volumes/1")
            command = wrap_with_deadline(script, VOLUME_COPY_TIMEOUT_SECONDS, nonce)
            await asyncio.wait_for(
                self._stream_exec(ws_core_v1, pod_name, ["/bin/sh", "-c", command], output),
                timeout=VOLUME_COPY_TIMEOUT_SECONDS + CLIENT_DEADLINE_MARGIN_SECONDS,
            )
            if output.exit_code != 0:
                raise SandboxFilesystemError(output.stderr.text().strip()[-500:] or "copy failed")
            return parse_copy_report(output.stdout.text()), str(pod.spec.node_name or "")

    async def delete_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        api = await self._snapshots_api()
        try:
            await api.delete_namespaced_custom_object(
                SNAPSHOT_GROUP, SNAPSHOT_VERSION, self.namespace, SNAPSHOT_PLURAL, snapshot.location
            )
        except ApiException as err:
            if err.status != 404:
                raise SandboxError(f"Could not delete snapshot {snapshot.location}: {err}") from err

    async def destroy_workspace(self, session_id: str) -> None:
        """Purge both the ephemeral compute Pod and the persistent storage PVC. Raises when one of
        them may still be there, once the rest is deleted: the caller is to try again."""
        # Counted before the lock: a start waiting for it must see that it was overtaken.
        self._deletions[session_id] = self._deletions.get(session_id, 0) + 1
        self._replacements.settle(session_id)
        async with self._lifecycle_lock(session_id):
            core_v1, _ = await self._ensure_clients()
            failed: list[str] = []
            for pod_name in {self._pod_name(session_id), await self._pod_name_of(session_id)}:
                try:
                    await core_v1.delete_namespaced_pod(
                        name=pod_name,
                        namespace=self.namespace,
                        grace_period_seconds=0,
                    )
                except ApiException as err:
                    if err.status != 404:
                        failed.append(f"pod {pod_name}: {api_message(err)}")

            names = {self._pvc_name(session_id)}
            try:
                names.update(c.metadata.name for c in await self._claims(core_v1, session_id))
            except ApiException as err:
                failed.append(f"listing its volumes: {api_message(err)}")
            for name in sorted(names):
                if problem := await self._delete_claim(core_v1, name):
                    failed.append(f"volume {name}: {problem}")

            await self._delete_egress_policy(session_id)
            if failed:
                raise SandboxError(
                    f"The workspace of {session_id} is not wholly deleted ({'; '.join(failed)})."
                )

            self._destroyed_sessions.add(session_id)
            self._specs.pop(session_id, None)
            self._node_affinity_cache.pop(session_id, None)
            self._deaths.pop(session_id, None)
            self._restart_notices.pop(session_id, None)

    async def get_status(self, session_id: str) -> SandboxStatus:
        """Resolve current lifecycle status from Kubernetes Pod and PVC states."""
        if session_id in self._destroyed_sessions:
            return SandboxStatus.DESTROYED

        core_v1, _ = await self._ensure_clients()
        try:
            pod_name = await self._pod_name_of(session_id)
            pod = await core_v1.read_namespaced_pod(name=pod_name, namespace=self.namespace)
            if pod.metadata and pod.metadata.deletion_timestamp is not None:
                return SandboxStatus.HIBERNATED

            phase = pod.status.phase if pod.status else None
            reason = pod.status.reason if pod.status else None
            if reason == "Evicted" or (phase == "Failed" and reason == "Evicted"):
                # If evicted during node drain/downscale, PVC is intact -> treat as hibernated
                return SandboxStatus.HIBERNATED

            if phase == "Running":
                return SandboxStatus.RUNNING
            if phase == "Pending":
                return SandboxStatus.STARTING
            if phase in ("Failed", "Unknown"):
                return SandboxStatus.ERROR
        except SandboxError:
            return SandboxStatus.ERROR
        except ApiException as err:
            if err.status != 404:
                return SandboxStatus.ERROR

        try:
            if await self._current_claim(session_id) is None:
                return SandboxStatus.NON_EXISTENT
        except ApiException:
            return SandboxStatus.ERROR
        return SandboxStatus.HIBERNATED

    def _wants_protection(self, session_id: str) -> bool:
        """A command is running, or background processes hold the sandbox awake."""
        held = self._held_until.get(session_id, 0) > time.time()
        return self._running_commands.get(session_id, 0) > 0 or held

    async def _sync_protection(self, session_id: str) -> None:
        """Bring the pod's eviction annotations in line with what the session needs now.

        Commands overlap (parallel tool calls, a background process with a shell): toggling per
        command let the first to finish mark the pod evictable while others still ran. The pod
        is written only when the needed state differs from the last one written.
        """
        lock = self._protection_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            wanted = self._wants_protection(session_id)
            if self._protection_applied.get(session_id) == wanted:
                return
            await self.set_eviction_protection(session_id, protected=wanted)
            self._protection_applied[session_id] = wanted

    async def set_eviction_protection(self, session_id: str, protected: bool) -> None:
        """Dynamically toggle eviction protection for Cluster Autoscaler and Karpenter.

        When protected=True (during active command/tool execution):
          - cluster-autoscaler.kubernetes.io/safe-to-evict: "false"
          - karpenter.sh/do-not-disrupt: "true"
        When protected=False (idle, awaiting user prompt):
          - cluster-autoscaler.kubernetes.io/safe-to-evict: "true"
          - karpenter.sh/do-not-disrupt: "false"

        This ensures unmanaged (naked) sandbox pods do not block nodepool autoscaling,
        drains, or node upgrades when idle, while protecting active computations from disruption.
        """
        core_v1, _ = await self._ensure_clients()
        pod_name = await self._pod_name_of(session_id)
        held_until = self._held_until.get(session_id, 0)
        active_execs = self._running_commands.get(session_id, 0)
        patch = {
            "metadata": {
                "annotations": {
                    CLUSTER_AUTOSCALER_SAFE_TO_EVICT: "false" if protected else "true",
                    KARPENTER_DO_NOT_DISRUPT: "true" if protected else "false",
                    "majordome.fly/hold-until": str(int(held_until)),
                    "majordome.fly/protected-until": str(int(held_until)),
                    "majordome.fly/active-execs": str(active_execs),
                }
            }
        }
        try:
            await core_v1.patch_namespaced_pod(
                name=pod_name,
                namespace=self.namespace,
                body=patch,
            )
        except ApiException as err:
            # 404 is normal if the pod was hibernated, evicted, or deleted
            if err.status != 404:
                logger.warning("Failed updating eviction protection for pod %s: %s", pod_name, err)

    async def _assert_pod_running(self, core_v1: Any, pod_name: str) -> None:
        try:
            res = core_v1.read_namespaced_pod(name=pod_name, namespace=self.namespace)
            pod = await res if inspect.isawaitable(res) else res
            if not pod.status or pod.status.phase != "Running":
                raise SandboxNotFoundError(f"Active sandbox pod {pod_name} is not running.")
            self._note_pod(pod)
        except ApiException as err:
            if err.status == 404:
                raise SandboxNotFoundError(f"Sandbox pod {pod_name} not found.") from err
            raise SandboxError(f"Failed verifying pod {pod_name}: {err}") from err

    def _note_pod(self, pod: Any) -> None:
        """Forget the protection written on an earlier pod (another replica may recreate one)."""
        metadata = getattr(pod, "metadata", None)
        uid, session_id = getattr(metadata, "uid", None), ""
        if isinstance(annotations := getattr(metadata, "annotations", None), dict):
            session_id = annotations.get(SESSION_ID_ANNOTATION, "")
        if isinstance(uid, str) and session_id and self._pod_uids.get(session_id) != uid:
            self._pod_uids[session_id] = uid
            self._protection_applied.pop(session_id, None)

    def _shell_command(
        self,
        session_id: str,
        command: str,
        workdir: str,
        timeout_seconds: int,
        env: dict[str, str] | None,
        nonce: str = "",
    ) -> tuple[list[str], bytes | None]:
        """The ``/bin/sh -c`` argv that runs ``command`` in ``workdir``, and its stdin.

        The environment (the git gateway capability among it) never goes on the command line,
        which anything in the pod can read in ``/proc/*/cmdline`` and the API server records in
        its audit log of exec requests. It is sent on stdin as base64 ``KEY=VALUE`` lines read by
        a short prelude; the command itself then reads ``/dev/null``, as without stdin.
        """
        deadline_command = wrap_with_deadline(command, timeout_seconds, nonce)
        enter = f"cd {shlex.quote(workdir)} || exit $?; "
        # The cache defaults are in the pod spec already; anything else, or a changed value,
        # travels with the command.
        dynamic_env = self._dynamic_env(session_id, env)
        if not dynamic_env:
            return ["/bin/sh", "-c", f"{enter}{deadline_command}"], None
        payload = "".join(
            base64.b64encode(f"{key}={value}".encode()).decode() + "\n"
            for key, value in dynamic_env.items()
            if _ENV_KEY.match(key)
        )
        script = f"{_ENV_PRELUDE} {enter}{{ {deadline_command}; }} </dev/null"
        return ["/bin/sh", "-c", script], f"{payload}{_ENV_END}\n".encode()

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
        """Execute command inside running pod using Kubernetes Exec WebSocket API."""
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
        is_activity: bool = True,
    ) -> ExecResult:
        core_v1, ws_core_v1 = await self._ensure_clients()
        pod_name = await self._pod_name_of(session_id)
        await self._assert_pod_running(core_v1, pod_name)
        nonce = new_marker_nonce()
        exec_cmd, stdin_payload = self._shell_command(
            session_id, command, workdir, timeout_seconds, env, nonce
        )

        start_time = time.monotonic()
        output = _ExecOutput(on_stdout_chunk, nonce)
        self._running_commands[session_id] = self._running_commands.get(session_id, 0) + 1
        await self._sync_protection(session_id)
        try:
            await asyncio.wait_for(
                self._stream_exec(ws_core_v1, pod_name, exec_cmd, output, stdin_payload),
                timeout=timeout_seconds + CLIENT_DEADLINE_MARGIN_SECONDS,
            )
        except asyncio.CancelledError:
            await self._end_command(ws_core_v1, pod_name, nonce, output)
            raise
        except TimeoutError as err:
            await self._end_command(ws_core_v1, pod_name, nonce, output)
            raise SandboxTimeoutError(
                f"Command timed out after {timeout_seconds} seconds: {asked}",
                output.stdout.text(),
                output.stderr.text(),
            ) from err
        except SandboxError:
            raise
        except Exception as err:
            logger.warning("Exec stream failure in pod %s: %s", pod_name, _exec_failure(err))
            output.close()  # without an exit status, it is reported as lost below
        finally:
            self._running_commands[session_id] -= 1
            if not self._running_commands[session_id]:
                self._running_commands.pop(session_id)
            await self._sync_protection(session_id)

        if is_activity:
            self.record_activity(session_id)
        elapsed = time.monotonic() - start_time
        if (exit_code := output.exit_code) is None:
            await self._raise_if_dead(session_id, output, DEATH_REPORT_SECONDS)
            raise lost_exec(output, "The connection to the sandbox was lost.")
        if hit_deadline(exit_code, elapsed, timeout_seconds):
            raise SandboxTimeoutError(
                f"Command timed out after {timeout_seconds} seconds: {asked}",
                output.stdout.text(),
                output.stderr.text(),
            )
        if exit_code == KILLED_EXIT_CODE:
            await self._explain_kill(session_id, output)
        return ExecResult(
            exit_code=exit_code,
            stdout=output.stdout.text(),
            stderr=output.stderr.text(),
            duration_ms=int(elapsed * 1000),
        )

    async def _end_command(
        self, ws_core_v1: Any, pod_name: str, marker: str, output: ExecStreams
    ) -> None:
        """Stop, or a budget spent: end the command still running in the pod."""
        if output.reported_exit is None:
            kill = ["/bin/sh", "-c", kill_command_script(marker)]
            await finish_kill(self._stream_exec(ws_core_v1, pod_name, kill, _ExecOutput(None)))

    async def _raise_if_dead(self, session_id: str, output: ExecStreams, wait: float) -> None:
        """Raise, saying why, when the sandbox itself ended under the command."""
        death = await self._death_of(session_id, wait)
        if death is None:
            return
        self._deaths[session_id] = death
        spec = self._specs.get(session_id)
        if death == "memory":
            message = sandbox_out_of_memory(spec.resources.memory_limit if spec else "unknown")
        else:
            message = (
                f"The sandbox {_DEATHS[death]} while this command ran. Background processes and "
                "the files in /tmp were lost; /workspace is kept. It starts again with the next "
                "command."
            )
        raise SandboxExecutionError(message, output.stdout.text(), output.stderr.text())

    async def _death_of(self, session_id: str, wait: float) -> str | None:
        """Why the sandbox is over, waiting up to ``wait`` seconds for the cluster to say so."""
        core_v1, _ = await self._ensure_clients()
        deadline = time.monotonic() + wait
        while True:
            try:
                pod_name = await self._pod_name_of(session_id)
                pod = await core_v1.read_namespaced_pod(name=pod_name, namespace=self.namespace)
            except ApiException as err:
                return "deleted" if err.status == 404 else None
            except Exception:
                return None
            if (death := _death_in(pod)) is not None or time.monotonic() >= deadline:
                return death
            await asyncio.sleep(0.25)

    async def _explain_kill(self, session_id: str, output: ExecStreams) -> None:
        """A command was killed: say why when it was the sandbox's end or its memory limit."""
        await self._raise_if_dead(session_id, output, 0)
        try:
            kills = await memory_kills(self._file_runner(session_id))
        except SandboxError:
            # The container no longer takes commands: it is on its way out.
            await self._raise_if_dead(session_id, output, DEATH_REPORT_SECONDS)
            return
        if kills and kills > self._memory_kills.get(session_id, 0):
            self._memory_kills[session_id] = kills
            spec = self._specs.get(session_id)
            output.note(killed_for_memory(spec.resources.memory_limit if spec else "unknown"))

    async def _stream_exec(
        self,
        ws_core_v1: Any,
        pod_name: str,
        exec_cmd: list[str],
        output: _ExecOutput,
        stdin_payload: bytes | None = None,
    ) -> None:
        ws_conn: Any = await ws_core_v1.connect_get_namespaced_pod_exec(
            name=pod_name,
            namespace=self.namespace,
            command=exec_cmd,
            stderr=True,
            stdin=stdin_payload is not None,
            stdout=True,
            tty=False,
            _preload_content=False,
        )
        loop = asyncio.get_running_loop()
        async with ws_conn as ws:
            if stdin_payload is not None:
                await ws.send_bytes(_STDIN_FRAME + stdin_payload)
            messages = ws.__aiter__()
            until: float | None = None
            try:
                while True:
                    # Once the command has ended, what still holds the stream open is something
                    # it left in the background: read a little longer, then leave it running.
                    if until is None and output.command_finished:
                        until = loop.time() + BACKGROUND_GRACE_SECONDS
                    left = None if until is None else until - loop.time()
                    try:
                        message = await asyncio.wait_for(messages.__anext__(), left)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        output.note(BACKGROUND_NOTE)
                        break
                    output.feed_frame(message.data)
            finally:
                output.close()

    def _file_runner(self, session_id: str, *, is_activity: bool = True) -> file_io.Runner:
        """The platform's own commands: file reads and writes, as the sandbox's user."""

        async def run(command: str, timeout_seconds: int) -> ExecResult:
            return await self._exec(
                session_id, command, command, "/", timeout_seconds, is_activity=is_activity
            )

        return run

    async def read_file(
        self,
        session_id: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """Read text file contents from the pod filesystem."""
        run, target = self._file_runner(session_id), normalize_workspace_path(path)
        try:
            data = await file_io.read_bytes(run, target)
            return slice_lines(data.decode("utf-8", errors="replace"), start_line, end_line)
        except file_io.BlobTooLargeError:
            if start_line is None and end_line is None:
                raise
        data = await file_io.read_lines(run, target, start_line, end_line)
        return data.decode("utf-8", errors="replace")

    async def write_file(
        self,
        session_id: str,
        path: str,
        content: str,
        overwrite: bool = True,
    ) -> None:
        """Write content to file within the pod workspace."""
        await file_io.write_bytes(
            self._file_runner(session_id),
            normalize_workspace_path(path),
            content.encode("utf-8"),
            overwrite=overwrite,
        )

    async def list_files(
        self,
        session_id: str,
        directory: str = "/workspace",
        max_depth: int = 3,
    ) -> list[FileStat]:
        """List files and directories recursively up to max_depth."""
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
        """Apply unified diff patch directly to a file in the workspace."""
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

    def _dynamic_env(self, session_id: str, env: dict[str, str] | None) -> dict[str, str]:
        """The session's variables the pod spec does not already hold (the cache defaults)."""
        merged = self.merged_env(session_id, env)
        return {k: v for k, v in merged.items() if DEFAULT_SANDBOX_CACHE_ENV.get(k) != v}

    async def _terminal_environment(self, session_id: str) -> str:
        """Shell text that loads the session environment into a terminal, or ``""``.

        A terminal's stdin is a TTY that echoes what it receives, so the environment cannot be
        sent there as for a command. A plain exec (which gets it on stdin) writes it to a
        private file instead; the terminal's shell reads and deletes it before it starts.
        """
        if not self._dynamic_env(session_id, None):
            return ""
        path = f"/tmp/.majordome-env-{uuid.uuid4().hex}"
        # Written by ``sh``, which also reads it: the command's own bash writes ``declare -x``,
        # which dash does not know.
        written = await self.exec_command(
            session_id, f"umask 077 && sh -c 'export -p' > {path}", timeout_seconds=30
        )
        if written.exit_code != 0:
            logger.warning("Could not prepare the terminal environment: %s", written.stderr)
            return ""
        return f". {path} 2>/dev/null; rm -f {path}; "

    async def _open_exec(self, ws_core_v1: Any, pod_name: str, script: str, *, tty: bool) -> Any:
        """The WebSocket of an exec whose stdin stays open."""
        try:
            ws_conn = await ws_core_v1.connect_get_namespaced_pod_exec(
                name=pod_name,
                namespace=self.namespace,
                command=["/bin/sh", "-c", script],
                stderr=True,
                stdin=True,
                stdout=True,
                tty=tty,
                _preload_content=False,
            )
            # The generated client returns aiohttp's un-awaited ``ws_connect`` context manager when
            # the response is not preloaded; a real cluster needs the second await for the socket.
            return ws_conn if hasattr(ws_conn, "receive") else await ws_conn
        except Exception as err:
            raise SandboxExecutionError(
                f"No connection to pod {pod_name} could be opened: {_exec_failure(err)}"
            ) from None

    async def open_pty(self, session_id: str, cols: int = 80, rows: int = 24) -> PtyChannel:
        """Start a login shell in the pod with a real TTY over the exec WebSocket."""
        pod_name = await self._pod_name_of(session_id)
        status = await self.get_status(session_id)
        if status != SandboxStatus.RUNNING:
            raise SandboxNotFoundError(
                f"Pod {pod_name} is in status {status}, not {SandboxStatus.RUNNING}."
            )
        _, ws_core_v1 = await self._ensure_clients()
        env_prefix = await self._terminal_environment(session_id)
        processes = ChannelProcesses(self._file_runner(session_id, is_activity=False))
        script = f"cd /workspace && {env_prefix}{processes.tag_prefix}{SHELL_LAUNCHER}"
        ws_conn = await self._open_exec(ws_core_v1, pod_name, script, tty=True)
        pty = K8sPty(ws_conn, processes)
        await pty.resize(cols, rows)
        return pty

    async def open_process(
        self,
        session_id: str,
        argv: list[str],
        env: dict[str, str] | None = None,
        workdir: str = "/workspace",
    ) -> ProcessChannel:
        """Start ``argv`` in the pod with stdin open and no TTY, over the exec WebSocket."""
        pod_name = await self._pod_name_of(session_id)
        status = await self.get_status(session_id)
        if status != SandboxStatus.RUNNING:
            raise SandboxNotFoundError(
                f"Pod {pod_name} is in status {status}, not {SandboxStatus.RUNNING}."
            )
        _, ws_core_v1 = await self._ensure_clients()
        # The session's environment cannot travel on stdin (the process owns it): it is written
        # to a private file the command reads and deletes, as for the terminal.
        processes = ChannelProcesses(self._file_runner(session_id, is_activity=False))
        prelude = await self._terminal_environment(session_id) + processes.tag_prefix
        script = shell_command(argv, workdir, env or {}, prelude)
        ws_conn = await self._open_exec(ws_core_v1, pod_name, script, tty=False)
        return K8sProcess(ws_conn, processes)

    def _warm_pod_name(self, index: int) -> str:
        return f"pod-warm-{index}"

    async def reconcile_warm_pool(self) -> list[str]:
        """
        Maintain pool of pre-warmed running standby pods with target container image.

        Pre-warming pods on worker nodes eliminates container image pull delays
        (30-90s) on initial session launch.
        """
        if self.warmed_pool_size <= 0:
            return []

        core_v1, _ = await self._ensure_clients()
        active_warm_pods: list[str] = []

        for i in range(self.warmed_pool_size):
            pod_name = self._warm_pod_name(i)
            try:
                pod = await core_v1.read_namespaced_pod(
                    name=pod_name,
                    namespace=self.namespace,
                )
                phase = pod.status.phase if pod.status else None
                if phase == "Running":
                    active_warm_pods.append(pod_name)
                    continue

                # Delete dead/failed warm pod to replace it
                await core_v1.delete_namespaced_pod(
                    name=pod_name,
                    namespace=self.namespace,
                    grace_period_seconds=0,
                )
                await asyncio.sleep(0.1)
            except ApiException as err:
                if err.status != 404:
                    logger.warning("Error checking warm pod %s: %s", pod_name, err)
                    continue

            image_pull_refs = [
                client.V1LocalObjectReference(name=s) for s in self.image_pull_secrets
            ] or None

            warm_manifest = client.V1Pod(
                metadata=client.V1ObjectMeta(
                    name=pod_name,
                    namespace=self.namespace,
                    labels={
                        "majordome.sandbox.pool": "warm",
                        "app.kubernetes.io/managed-by": "majordome",
                    },
                    annotations={
                        CLUSTER_AUTOSCALER_SAFE_TO_EVICT: "true",
                        KARPENTER_DO_NOT_DISRUPT: "false",
                    },
                ),
                spec=client.V1PodSpec(
                    restart_policy="Always",
                    termination_grace_period_seconds=10,
                    automount_service_account_token=False,
                    share_process_namespace=True,
                    image_pull_secrets=image_pull_refs,
                    containers=[
                        client.V1Container(
                            name="warm-sandbox",
                            image=self.warmed_image,
                            command=["tail", "-f", "/dev/null"],
                            resources=client.V1ResourceRequirements(
                                requests={"cpu": "100m", "memory": "128Mi"},
                                limits={"cpu": "500m", "memory": "512Mi"},
                            ),
                            security_context=client.V1SecurityContext(
                                allow_privilege_escalation=False,
                                capabilities=client.V1Capabilities(
                                    drop=["NET_RAW", "SYS_ADMIN", "SYS_PTRACE", "DAC_READ_SEARCH"]
                                ),
                                seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
                            ),
                        )
                    ],
                ),
            )

            try:
                await core_v1.create_namespaced_pod(
                    namespace=self.namespace,
                    body=warm_manifest,
                )
                active_warm_pods.append(pod_name)
            except ApiException as err:
                if err.status == 409:
                    active_warm_pods.append(pod_name)
                else:
                    logger.warning("Failed creating warm pod %s: %s", pod_name, err)

        return active_warm_pods

    async def cleanup_warm_pool(self) -> None:
        """Purge all standby pre-warmed pods."""
        core_v1, _ = await self._ensure_clients()
        for i in range(max(10, self.warmed_pool_size)):
            pod_name = self._warm_pod_name(i)
            try:
                await core_v1.delete_namespaced_pod(
                    name=pod_name,
                    namespace=self.namespace,
                    grace_period_seconds=0,
                )
            except ApiException as err:
                if err.status != 404:
                    logger.debug("Failed deleting warm pod %s: %s", pod_name, err)

    async def adopt_existing_sandboxes(self) -> None:
        """Start idle tracking for managed pods and workspaces created before this process.

        Activity is held in memory, so after an API restart a running pod would otherwise
        never be paused and a hibernated workspace (a PVC with no pod) of a session deleted in
        the meantime would never be reaped. Adopted sandboxes count as active *now*: nothing
        is paused or purged before one full threshold has passed.

        An object made by an earlier release carries only a label, which may have lost part of
        the id: it goes by the label until its session is known.
        """
        core_v1, _ = await self._ensure_clients()
        selector = "app.kubernetes.io/managed-by=majordome"
        pods = await core_v1.list_namespaced_pod(namespace=self.namespace, label_selector=selector)
        claims = await core_v1.list_namespaced_persistent_volume_claim(
            namespace=self.namespace, label_selector=selector
        )
        resources: list[Any] = [*pods.items, *claims.items]
        found = {
            annotated_session(resource) or labelled_session(resource) for resource in resources
        }
        for session_id in found - _cut_ids({*found, *self._last_activity}) - {""}:
            if session_id not in self._last_activity:
                self.record_activity(session_id)

    async def _pod_is_cluster_protected(self, session_id: str, now: float) -> bool:
        """Check if annotations on Kubernetes indicate another replica is actively using the pod."""
        try:
            core_v1, _ = await self._ensure_clients()
            res = core_v1.read_namespaced_pod(
                name=await self._pod_name_of(session_id), namespace=self.namespace
            )
            pod = await res if inspect.isawaitable(res) else res
            raw_ann = getattr(getattr(pod, "metadata", None), "annotations", None)
            ann = raw_ann if isinstance(raw_ann, dict) else {}
            if ann.get(CLUSTER_AUTOSCALER_SAFE_TO_EVICT) == "false":
                return True
            if ann.get(KARPENTER_DO_NOT_DISRUPT) == "true":
                return True
            if float(ann.get("majordome.fly/hold-until", 0)) > now:
                return True
            if int(ann.get("majordome.fly/active-execs", 0)) > 0:
                return True
        except Exception:
            pass
        return False

    async def _is_used_elsewhere(self, session_id: str) -> bool:
        return await self._pod_is_cluster_protected(session_id, time.time())

    async def pause_inactive_sandboxes(
        self,
        threshold_seconds: float | None = None,
        active_sessions: set[str] | None = None,
        session_idleness: Mapping[str, float] | None = None,
    ) -> list[str]:
        """Hibernate running sandboxes that exceeded configured idle duration."""
        threshold = (
            threshold_seconds if threshold_seconds is not None else self.inactivity_pause_seconds
        )
        now = time.time()
        paused: list[str] = []

        activity = latest_use(self._last_activity, session_idleness)

        for session_id in _cut_ids({*activity, *(active_sessions or ())}):
            activity.pop(session_id, None)
        for session_id, last_time in list(activity.items()):
            if active_sessions and session_id in active_sessions:
                continue
            # A hold that ran out (its background processes ended) releases the pod.
            if self._protection_applied.get(session_id):
                await self._sync_protection(session_id)
            if self._held_until.get(session_id, 0) > now:
                continue
            if now - last_time >= threshold:
                status = await self.get_status(session_id)
                if status == SandboxStatus.RUNNING:
                    if await self._pod_is_cluster_protected(session_id, now):
                        continue
                    logger.info(
                        "Pausing inactive sandbox %s (idle for %.1fs, threshold %.1fs)",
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
        cut = _cut_ids(self._last_activity)
        idle = {
            session_id: since
            for session_id, since in self._last_activity.items()
            if now - since >= threshold and session_id not in cut
        }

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
        await self.adopt_existing_sandboxes()
        await self._remove_finished_volume_pods()
        paused = await self.pause_inactive_sandboxes(
            active_sessions=active_sessions, session_idleness=session_idleness
        )
        cleaned = await self.cleanup_inactive_sandboxes(is_live=is_live)
        return paused, cleaned


def _sizing(
    spec: WorkspaceSpec, profile: PlacementProfile | None
) -> tuple[dict[str, str], dict[str, str]]:
    """(limits, requests) of the sandbox container: the profile's sizing, else the session's
    resources and the deployment's defaults."""
    # The session's own resources (organization, sandbox type and agent already merged) come
    # first; the deployment's variables only fill in what none of them set.
    limits = {
        "cpu": str(spec.resources.cpu_cores)
        if spec.resources.cpu_cores
        else os.getenv("SANDBOX_CPU_LIMIT", "500m"),
        "memory": spec.resources.memory_limit or os.getenv("SANDBOX_MEMORY_LIMIT", "512Mi"),
    }
    requests = {
        "cpu": os.getenv("SANDBOX_CPU_REQUEST", "50m"),
        "memory": os.getenv("SANDBOX_MEMORY_REQUEST", "128Mi"),
    }
    sized_by_profile = False
    if profile is not None:
        limits.update(profile.limits)
        requests.update(profile.requests)
        sized_by_profile = "ephemeral-storage" in {*profile.limits, *profile.requests}
    if not sized_by_profile:
        _bound_node_disk(limits, requests)
    return limits, requests


def _bound_node_disk(limits: dict[str, str], requests: dict[str, str]) -> None:
    """What a build writes outside /workspace is on the node's own disk, which it shares with every
    other sandbox there: past the limit this one is evicted, instead of all of them."""
    limit = os.getenv("SANDBOX_EPHEMERAL_STORAGE_LIMIT", "10Gi").strip()
    request = os.getenv("SANDBOX_EPHEMERAL_STORAGE_REQUEST", "512Mi").strip()
    if limit not in ("", "0"):
        limits["ephemeral-storage"] = limit
    # The cluster refuses a pod that asks for more than its limit.
    over = (parse_storage_bytes(request) or 0) > (parse_storage_bytes(limit) or 0) > 0
    if request not in ("", "0") and not over:
        requests["ephemeral-storage"] = request


def _tolerations(profile: PlacementProfile | None) -> list[client.V1Toleration] | None:
    if profile is None or not profile.tolerations:
        return None
    return [
        client.V1Toleration(
            key=t.get("key"),
            operator=t.get("operator"),
            value=t.get("value"),
            effect=t.get("effect"),
            toleration_seconds=t.get("tolerationSeconds"),
        )
        for t in profile.tolerations
    ]


# External-harness tools: copied from their image into an emptyDir by an init container (it works
# on every cluster; the node caches the image), mounted read-only at /opt/majordome-harness.
EXEC_HEARTBEAT_SECONDS = 30.0
HARNESS_TOOLS_MOUNT = "/opt/majordome-harness"
HARNESS_TOOLS_ANNOTATION = "majordome.fly/harness-tools"
SPECIFICATION_ANNOTATION = "majordome.fly/specification"
NETWORK_ANNOTATION = "majordome.fly/network"
_HARNESS_TOOLS_VOLUME = "harness-tools"


def _harness_tools_volumes(spec: WorkspaceSpec) -> list[client.V1Volume]:
    if not spec.harness_tools:
        return []
    return [client.V1Volume(name=_HARNESS_TOOLS_VOLUME, empty_dir=client.V1EmptyDirVolumeSource())]


def _harness_tools_mounts(spec: WorkspaceSpec) -> list[client.V1VolumeMount]:
    if not spec.harness_tools:
        return []
    return [
        client.V1VolumeMount(
            name=_HARNESS_TOOLS_VOLUME, mount_path=HARNESS_TOOLS_MOUNT, read_only=True
        )
    ]


def _harness_tools_init(spec: WorkspaceSpec) -> list[client.V1Container] | None:
    if not spec.harness_tools:
        return None
    return [
        client.V1Container(
            name="harness-tools",
            image=spec.harness_tools,
            image_pull_policy=pull_policy_for(spec.harness_tools),
            command=["sh", "-c", f"cp -a {HARNESS_TOOLS_MOUNT}/. /target/"],
            volume_mounts=[client.V1VolumeMount(name=_HARNESS_TOOLS_VOLUME, mount_path="/target")],
            security_context=client.V1SecurityContext(
                allow_privilege_escalation=False,
                capabilities=client.V1Capabilities(drop=["ALL"]),
                seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
            ),
        )
    ]
