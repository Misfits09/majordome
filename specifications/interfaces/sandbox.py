"""
Interface definitions for Sandbox Driver Subsystem.
Defines the contract for pluggable execution environments (K8s & Docker).
"""

import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum

# Tells the idle reaper which of these sessions still exist, all in one query; a live session's
# workspace is never purged, and a check that fails purges nothing.
SessionLivenessCheck = Callable[[Sequence[str]], Awaitable[set[str]]]


class PtyChannel(ABC):
    """A live pseudo-terminal: raw bytes in, raw bytes out, plus window resizes."""

    @abstractmethod
    async def read(self) -> bytes:
        """The next chunk of terminal output; empty bytes once the shell has exited."""

    @abstractmethod
    async def write(self, data: bytes) -> None:
        """Send keystrokes to the shell."""

    @abstractmethod
    async def resize(self, cols: int, rows: int) -> None:
        """Tell the shell the terminal window changed size."""

    @abstractmethod
    async def busy(self) -> bool:
        """Whether something other than the shell itself runs in the terminal."""

    @abstractmethod
    async def close(self) -> None:
        """End the shell and what runs in it, and release the connection. What detached itself
        from the terminal (``setsid``, ``tmux``) stays."""


class ProcessChannel(ABC):
    """A long-lived process in the sandbox with its stdin open: bytes in, stdout and stderr out.

    Unlike ``exec_command`` (one command, output collected) the caller talks to the process
    while it runs; unlike ``open_pty`` there is no terminal, so stdout and stderr stay apart
    and nothing is echoed. Closing stdin is how the caller asks the process to end.
    """

    @abstractmethod
    async def read(self) -> tuple[str, bytes]:
        """The next chunk as ``("stdout" | "stderr", data)``; ``("", b"")`` once the process
        has exited and both streams are drained."""

    @abstractmethod
    async def write(self, data: bytes) -> None:
        """Send bytes to the process's stdin."""

    @abstractmethod
    async def close_stdin(self) -> None:
        """Signal end of input; a well-behaved process exits once it has finished."""

    @abstractmethod
    async def close(self) -> None:
        """Release the connection; the process and its descendants are killed if they still run.
        What detached itself from them (``setsid``) stays."""


class SandboxStatus(str, Enum):
    NON_EXISTENT = "non_existent"
    HIBERNATED = "hibernated"  # Volume preserved, zero compute running
    STARTING = "starting"
    RUNNING = "running"
    ERROR = "error"
    DESTROYED = "destroyed"


@dataclass
class ResourceLimits:
    cpu_cores: float = 2.0
    memory_limit: str = "4Gi"
    disk_size: str = "20Gi"


@dataclass
class WorkspaceSpec:
    session_id: str
    tenant_org_id: str
    tenant_user_id: str
    container_image: str  # e.g. "ghcr.io/org/dev-base:latest"
    resources: ResourceLimits = field(default_factory=ResourceLimits)
    env_vars: dict[str, str] = field(default_factory=dict)
    # Data-egress governance: the org's allowlisted egress
    # destinations (hostnames/CIDRs) and whether link-local/internal ranges are blocked.
    # Empty allowlist means "no org-specific restriction"; internal-subnet blocking is a
    # separate switch so an org can keep public egress while refusing metadata endpoints.
    egress_allowlist: list[str] = field(default_factory=list)
    block_internal_subnets: bool = False
    # Run as uid 1000 with every capability dropped instead of the default root-with-reduced-caps.
    require_non_root: bool = False
    # Platform services the sandbox must always reach whatever the egress policy says, as
    # "host:port" (the git gateway). Allowed by exact host and port only.
    platform_endpoints: list[str] = field(default_factory=list)
    # A placement profile the operator defined (node pool, tolerations, sizing); drivers that
    # place nothing (Docker) ignore it. Empty: the deployment's default placement.
    profile: str = ""
    # The external-harness tools image (the pinned Claude Code and Codex CLIs and the supervisor)
    # to mount read-only at ``/opt/majordome-harness``; empty: none. Only sessions whose agent runs a
    # harness ask for it, so every other sandbox is unchanged.
    harness_tools: str = ""


@dataclass(frozen=True)
class CopiedWorkspace:
    """What ``copy_workspace`` put in the new workspace."""

    files: int
    is_repository: bool  # ``.git`` at the root


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int


@dataclass
class FileStat:
    path: str
    is_dir: bool
    size_bytes: int
    modified_at: int


# Layers of a session's command environment, lowest precedence first: the sandbox type's
# variables (set by an administrator), then the ones the agent set with ``env_set``.
SESSION_ENV_SANDBOX_TYPE = "sandbox_type"
SESSION_ENV_AGENT = "agent"
SESSION_ENV_LAYERS: tuple[str, ...] = (SESSION_ENV_SANDBOX_TYPE, SESSION_ENV_AGENT)
MAX_SESSION_ENV_VARS = 50
MAX_SESSION_ENV_VALUE_CHARS = 8192
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# Variables the platform or the shell owns: neither layer may shadow them.
_RESERVED_ENV = frozenset({"PATH", "HOME", "SHELL", "USER", "PWD", "HOSTNAME"})
_RESERVED_ENV_PREFIXES = ("GIT_", "MAJORDOME_", "LD_")


def session_env_name_problem(name: str) -> str | None:
    """Why ``name`` cannot be a session variable, or None when it can."""
    if not _ENV_NAME.match(name):
        return f"'{name}' is not a valid variable name (letters, digits and _)."
    if name in _RESERVED_ENV or name.startswith(_RESERVED_ENV_PREFIXES):
        return f"{name} is set by the platform and cannot be changed."
    return None


class SandboxDriverProtocol(ABC):
    """
    Contract implemented by both DockerSandboxDriver (local)
    and K8sSandboxDriver (production).
    """

    # Whether an egress allowlist may hold ``*.suffix`` patterns: a driver that enforces
    # addresses only cannot apply one, and the entry is then refused when it is saved.
    supports_host_patterns: bool = True

    @abstractmethod
    async def ensure_workspace(self, spec: WorkspaceSpec) -> None:
        """
        Creates the persistent storage (Named Volume in Docker, PVC in K8s)
        if it does not already exist. Idempotent.
        """
        pass

    async def copy_workspace(self, source_session_id: str, spec: WorkspaceSpec) -> CopiedWorkspace:
        """Create ``spec``'s workspace holding a copy of another session's ``/workspace``:
        every file byte for byte, with links, modes and hard links, whether or not the source's
        sandbox is running. The new sandbox is left stopped and follows ``spec``'s own rules.
        A source without a workspace gives an empty one. A failed copy leaves no workspace.
        """
        raise NotImplementedError("This sandbox driver cannot copy workspaces.")

    def take_restart_notice(self, session_id: str) -> str | None:
        """Once: what to tell the agent about a sandbox that ended on its own and was started
        again (background processes and ``/tmp`` are gone), or ``None``."""
        return None

    def pending_changes(self, session_id: str) -> frozenset[str]:
        """What the running sandbox lacks of its specification, because the replacement waits for
        what runs in it: ``network`` (the new rules are not all in force; stricter ones closed it)
        and ``specification`` (image, limits, user). Empty when it is as specified."""
        return frozenset()

    @abstractmethod
    async def start_sandbox(self, session_id: str) -> None:
        """
        Spins up the ephemeral container or pod mounting the existing workspace storage.
        Transitions state from HIBERNATED to RUNNING. A running sandbox made otherwise than its
        workspace's specification is replaced, unless something runs in it
        (``pending_changes``): then it is kept, and a later call replaces it.
        """
        pass

    @abstractmethod
    async def hibernate_sandbox(self, session_id: str) -> None:
        """
        Stops/kills the container or pod to scale compute to 0.
        Preserves the persistent volume completely.
        Transitions state from RUNNING to HIBERNATED.
        """
        pass

    def hold_awake(self, session_id: str, seconds: float, reason: str = "process") -> None:
        """Keep the sandbox out of idle hibernation for ``seconds`` under ``reason`` (0 releases).

        Used while a turn executes (`reason="turn"`) or while background processes run
        (`reason="process"`). Holds are reason-scoped so releasing one does not cancel another.
        """
        return None

    def is_held(self, session_id: str) -> bool:
        """Return True if the sandbox is currently held awake by an active lease."""
        return False

    @abstractmethod
    async def destroy_workspace(self, session_id: str) -> None:
        """
        Kills any running compute AND wipes the underlying persistent storage volume.
        """
        pass

    @abstractmethod
    async def get_status(self, session_id: str) -> SandboxStatus:
        """Returns the current lifecycle state of the sandbox."""
        pass

    @abstractmethod
    async def exec_command(
        self,
        session_id: str,
        command: str,
        workdir: str = "/workspace",
        timeout_seconds: int = 120,
        env: dict[str, str] | None = None,
        on_stdout_chunk: Callable[[str], None] | None = None,
    ) -> ExecResult:
        """
        Executes a shell command inside the running sandbox container.
        Captures exit code, stdout, stderr. Raises rather than reporting a status it never saw
        (a dropped connection, a sandbox that died). Returns when the command ends, even if a
        process it left in the background still holds its output. ``on_stdout_chunk`` receives the output (stdout and
        stderr) as it arrives, possibly from a worker thread; the result still holds each stream
        whole.
        """
        pass

    @abstractmethod
    async def read_file(
        self,
        session_id: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """The text of a file, or its lines ``start_line``..``end_line`` (from 1, both
        included). A file too large to be read whole still gives a range of its lines."""
        pass

    @abstractmethod
    async def write_file(
        self,
        session_id: str,
        path: str,
        content: str,
        overwrite: bool = True,
    ) -> None:
        """Writes or creates a file inside the sandbox workspace."""
        pass

    @abstractmethod
    async def list_files(
        self,
        session_id: str,
        directory: str = "/workspace",
        max_depth: int = 3,
    ) -> list[FileStat]:
        """Lists directory tree structure."""
        pass

    @abstractmethod
    async def apply_patch(
        self,
        session_id: str,
        path: str,
        patch_content: str,
    ) -> bool:
        """
        Applies a unified or AST-diff patch directly to a file in the workspace.
        Returns True if patch applied cleanly.
        """
        pass

    def set_session_env(self, session_id: str, env: dict[str, str]) -> None:  # noqa: B027
        """Set the environment applied to every command of the session (never persisted).

        Used for short-lived credentials; the default is a no-op for drivers that cannot
        honour it.
        """

    def has_session_env(self, session_id: str) -> bool:
        """Whether this process was given the session's variables (``set_session_env_layer``)
        since it started."""
        return False

    def set_session_env_layer(  # noqa: B027
        self, session_id: str, layer: str, env: dict[str, str]
    ) -> None:
        """Set one layer of the session's command environment (see ``SESSION_ENV_LAYERS``).

        Layers are merged in their listed order, the platform's own environment
        (``set_session_env``) last, so neither the sandbox type nor the agent can replace the
        credentials the platform supplies. The default is a no-op.
        """

    async def open_pty(self, session_id: str, cols: int = 80, rows: int = 24) -> "PtyChannel":
        """Open an interactive pseudo-terminal (a login shell in the workspace).

        Optional: drivers that cannot offer one raise ``NotImplementedError``. The caller owns
        the channel and must ``close()`` it.
        """
        raise NotImplementedError("This sandbox driver has no interactive terminal.")

    async def open_process(
        self,
        session_id: str,
        argv: list[str],
        env: dict[str, str] | None = None,
        workdir: str = "/workspace",
    ) -> "ProcessChannel":
        """Start ``argv`` in the running sandbox with stdin open and no terminal.

        The process gets the session's command environment (``set_session_env`` and its
        layers) plus ``env``. Optional: drivers that cannot keep a process's stdin open raise
        ``NotImplementedError``. The caller owns the channel and must ``close()`` it.
        """
        raise NotImplementedError("This sandbox driver cannot run interactive processes.")


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """A saved copy of a session's whole workspace volume (``/workspace``), made by its driver.

    ``location`` is the driver's own reference (a Docker archive name, a Kubernetes
    ``VolumeSnapshot`` name); the platform stores it on the session and hands it back.
    """

    id: str
    session_id: str
    label: str
    created_at: int
    location: str
    driver: str
    size_bytes: int | None = None


class WorkspaceSnapshotter(ABC):
    """What a driver that can save and restore whole workspaces implements, besides
    ``SandboxDriverProtocol``. Restoring replaces the workspace and leaves the sandbox stopped:
    the next command starts it on the restored volume."""

    @abstractmethod
    async def snapshot_workspace(self, session_id: str, label: str) -> WorkspaceSnapshot:
        """Save the workspace as it is now (a running sandbox's files are read as they are)."""

    @abstractmethod
    async def restore_workspace(self, session_id: str, snapshot: WorkspaceSnapshot) -> None:
        """Replace the session's workspace with ``snapshot``."""

    @abstractmethod
    async def delete_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        """Free a snapshot's storage (missing is not an error)."""
