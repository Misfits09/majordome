"""In-memory sandbox driver for tests, CI and E2E runs.

Selected with ``DEFAULT_SANDBOX_DRIVER=fake``. It implements the full
``SandboxDriverProtocol`` with a deterministic, per-session in-memory workspace and
canned command output, so the entire agent/tool surface can be exercised without
Docker, Kubernetes or network access.

Determinism is the point: tests assert on exact stdout, and a turn that touches the
sandbox cannot fail for infrastructure reasons. It refuses what a real sandbox refuses
(``tests/integration/test_sandbox_conformance.py`` runs both): files and commands need a
running sandbox, quotes must balance, ``cd`` needs the folder, and output is bounded.
Commands it does not model return exit code ``127`` with an explicit
``fake driver: unhandled command`` message instead of pretending to succeed.
"""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import itertools
import os
import posixpath
import re
import shlex
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping

from sandbox_driver import file_io
from sandbox_driver.egress import network_id
from sandbox_driver.exceptions import SandboxError, SandboxFilesystemError, SandboxNotFoundError
from sandbox_driver.fake_shell import canned_result, shell_error
from sandbox_driver.file_io import Runner
from sandbox_driver.idle_pause import IdlePauseMixin, latest_use
from sandbox_driver.patcher import apply_unified_diff
from sandbox_driver.process import LocalProcess
from sandbox_driver.replacement import (
    NETWORK,
    SPECIFICATION,
    TOOLS,
    PendingReplacements,
    is_in_use,
    refuse_without_tools,
)
from sandbox_driver.session_env import SessionEnvMixin
from sandbox_driver.spec_identity import specification_identity
from sandbox_driver.tracing import traced_exec
from sandbox_driver.utils import BoundedOutput, slice_lines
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

DEFAULT_WORKSPACE_PREFIX = "/workspace"

# Seeded so repo-intelligence and verification tools have something to chew on.
DEFAULT_SEED_FILES: dict[str, str] = {
    "README.md": "# Sample Workspace\n\nSeeded by the fake sandbox driver.\n",
    "src/app.py": "def greet(name: str) -> str:\n    return f'hello {name}'\n",
    "src/util.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
}


def _mirror(root: str, path: str, content: str) -> None:
    mirrored = os.path.join(root, path.lstrip("/"))
    os.makedirs(os.path.dirname(mirrored), exist_ok=True)
    with open(mirrored, "w", encoding="utf-8") as handle:
        handle.write(content)


# What a local process (``open_process``) keeps of the host's environment.
_HOST_BASICS = frozenset({"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "VIRTUAL_ENV"})


def _changes(made_to: WorkspaceSpec, spec: WorkspaceSpec) -> frozenset[str]:
    """What differs, as the Docker driver tells it: rules are not changed in place here."""
    changes = {
        TOOLS: bool(spec.harness_tools) and not made_to.harness_tools,
        NETWORK: network_id(made_to) != network_id(spec),
        SPECIFICATION: made_to.harness_tools != spec.harness_tools
        or specification_identity(made_to) != specification_identity(spec),
    }
    return frozenset(change for change, differs in changes.items() if differs)


class FakeSandboxDriver(
    SessionEnvMixin, IdlePauseMixin, SandboxDriverProtocol, WorkspaceSnapshotter
):
    """Deterministic, dependency-free sandbox with an in-memory filesystem."""

    def __init__(
        self, seed_files: dict[str, str] | None = None, mirror_root: str | None = None
    ) -> None:
        # Tests that run real local processes (``open_process``) give a folder: every written
        # file is also written under it at its absolute path, so the processes can read it.
        self.mirror_root = mirror_root
        self._files: dict[str, dict[str, str]] = {}
        self._status: dict[str, SandboxStatus] = {}
        self._specs: dict[str, WorkspaceSpec] = {}
        self._scripted: list[tuple[str, ExecResult]] = []
        self._seed = dict(seed_files if seed_files is not None else DEFAULT_SEED_FILES)
        # Audit trail: every command the harness ran, in order.
        self.exec_calls: list[tuple[str, str]] = []
        self.ptys: list[FakePty] = []
        # Every process started with ``open_process``, in order, and each session's local folder.
        self.process_argvs: list[list[str]] = []
        self._process_dirs: dict[str, str] = {}
        self.exec_envs: list[dict[str, str]] = []
        self._holds: dict[str, dict[str, float]] = {}
        self._held_until: dict[str, float] = {}
        self._last_activity: dict[str, float] = {}
        self.inactivity_pause_seconds: float = 1800.0
        self._lifecycle_locks: dict[str, asyncio.Lock] = {}
        # The specification each running sandbox was made to, the newest last.
        self.started: dict[str, list[WorkspaceSpec]] = {}
        self._replacements = PendingReplacements()
        # What runs in each sandbox, as its process table would show; nothing by default.
        self.uses: dict[str, str] = {}
        # Workspace snapshots: location -> the files they hold.
        self._snapshots: dict[str, dict[str, str]] = {}

    # -- workspace snapshots ---------------------------------------------------

    async def snapshot_workspace(self, session_id: str, label: str) -> WorkspaceSnapshot:
        snapshot_id = f"snap_{uuid.uuid4().hex[:10]}"
        files = dict(self._files.get(session_id, {}))
        self._snapshots[snapshot_id] = files
        return WorkspaceSnapshot(
            id=snapshot_id,
            session_id=session_id,
            label=label,
            created_at=int(time.time()),
            location=snapshot_id,
            driver="fake",
            size_bytes=sum(len(content) for content in files.values()),
        )

    async def restore_workspace(self, session_id: str, snapshot: WorkspaceSnapshot) -> None:
        if snapshot.location not in self._snapshots:
            raise SandboxError(f"Snapshot {snapshot.id} no longer exists.")
        self._files[session_id] = dict(self._snapshots[snapshot.location])
        self._status[session_id] = SandboxStatus.HIBERNATED

    async def delete_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        self._snapshots.pop(snapshot.location, None)

    # -- test helpers ---------------------------------------------------------

    def script_command(self, substring: str, result: ExecResult) -> None:
        """Force a specific result for any command containing ``substring``."""
        self._scripted.insert(0, (substring, result))

    def file_snapshot(self, session_id: str) -> dict[str, str]:
        """Return a copy of the session workspace for assertions."""
        return dict(self._files.get(session_id, {}))

    def _running_files(self, session_id: str) -> dict[str, str]:
        """The workspace of a running sandbox; as the real drivers, refuse any other state."""
        if self._status.get(session_id) is not SandboxStatus.RUNNING:
            raise SandboxNotFoundError(f"Active sandbox for session {session_id} not found.")
        return self._files.setdefault(session_id, dict(self._seed))

    # -- lifecycle ------------------------------------------------------------

    async def ensure_workspace(self, spec: WorkspaceSpec) -> None:
        """Create the in-memory workspace (idempotent) and record the spec."""
        self._specs[spec.session_id] = spec
        self._files.setdefault(spec.session_id, dict(self._seed))
        if self._status.get(spec.session_id) is not SandboxStatus.RUNNING:
            self._status[spec.session_id] = SandboxStatus.HIBERNATED

    async def copy_workspace(self, source_session_id: str, spec: WorkspaceSpec) -> CopiedWorkspace:
        """A workspace of its own holding the source's files (a fresh one when it has none)."""
        source = self._files.get(source_session_id)
        if spec.session_id in self._files:
            raise SandboxError(f"Session {spec.session_id} already has a workspace.")
        await self.ensure_workspace(spec)
        if source is None:
            return CopiedWorkspace(files=0, is_repository=False)
        self._files[spec.session_id] = dict(source)
        return CopiedWorkspace(
            files=len(source), is_repository=any(path.startswith(".git/") for path in source)
        )

    async def start_sandbox(self, session_id: str) -> None:
        """Transition the session to RUNNING, creating the workspace if needed."""
        if session_id not in self._specs:
            await self.ensure_workspace(
                WorkspaceSpec(
                    session_id=session_id,
                    tenant_org_id="fake-org",
                    tenant_user_id="fake-user",
                    container_image="fake:latest",
                )
            )
        self._files.setdefault(session_id, dict(self._seed))
        spec, made_to = self._specs[session_id], self.started.setdefault(session_id, [])
        if self._status.get(session_id) is SandboxStatus.RUNNING and made_to:
            if changes := _changes(made_to[-1], spec):
                if await is_in_use(self._file_runner(session_id)):
                    refuse_without_tools(changes)
                    self._replacements.postpone(session_id, repr(spec), changes)
                    return
            else:
                self._replacements.settle(session_id)
                return
        self._replacements.settle(session_id)
        made_to.append(spec)
        self._status[session_id] = SandboxStatus.RUNNING

    def pending_changes(self, session_id: str) -> frozenset[str]:
        return self._replacements.changes(session_id)

    def take_restart_notice(self, session_id: str) -> str | None:
        return self._replacements.take_notice(session_id)

    async def hibernate_sandbox(self, session_id: str) -> None:
        """Halt compute but keep the workspace contents."""
        if session_id in self._status:
            self._status[session_id] = SandboxStatus.HIBERNATED

    async def destroy_workspace(self, session_id: str) -> None:
        """Drop compute and storage for the session."""
        self._files.pop(session_id, None)
        self._specs.pop(session_id, None)
        self._status[session_id] = SandboxStatus.DESTROYED

    async def get_status(self, session_id: str) -> SandboxStatus:
        """Return the current lifecycle state."""
        return self._status.get(session_id, SandboxStatus.NON_EXISTENT)

    async def open_pty(self, session_id: str, cols: int = 80, rows: int = 24) -> PtyChannel:
        """A scripted terminal: echoes keystrokes and runs each completed line as a command."""
        if self._status.get(session_id) != SandboxStatus.RUNNING:
            raise SandboxNotFoundError(f"Sandbox for session {session_id} is not running.")
        pty = FakePty(self, session_id, cols, rows)
        self.ptys.append(pty)
        return pty

    async def open_process(
        self,
        session_id: str,
        argv: list[str],
        env: dict[str, str] | None = None,
        workdir: str = "/workspace",
    ) -> ProcessChannel:
        """A real local subprocess (the files it reads are the host's, not this driver's).

        Tests and the stub stack point the harness tools at local scripts, so a harness turn
        runs the actual supervisor against a scripted CLI.
        """
        if self._status.get(session_id) != SandboxStatus.RUNNING:
            raise SandboxNotFoundError(f"Sandbox for session {session_id} is not running.")
        self.process_argvs.append(list(argv))
        local_dir = self._process_dirs.setdefault(
            session_id, tempfile.mkdtemp(prefix="majordome-fake-")
        )
        # Like a sandbox, the process gets no variable of the host but the basics it needs to
        # run (and the ``MAJORDOME_*`` switches tests set), plus the session's own environment.
        host = {
            name: value
            for name, value in os.environ.items()
            if name in _HOST_BASICS or name.startswith("MAJORDOME_")
        }
        merged = {**host, **self.merged_env(session_id, env)}
        if self.mirror_root:
            merged["MAJORDOME_FAKE_SANDBOX_ROOT"] = self.mirror_root
        return await LocalProcess.start(argv, merged, local_dir)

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

    def _lifecycle_lock(self, session_id: str) -> asyncio.Lock:
        return self._lifecycle_locks.setdefault(session_id, asyncio.Lock())

    def _file_runner(self, session_id: str, *, is_activity: bool = True) -> Runner:
        async def run(command: str, timeout_seconds: int) -> ExecResult:
            return ExecResult(0, self.uses.get(session_id, ""), "", 0)

        return run

    def record_activity(self, session_id: str) -> None:
        self._last_activity[session_id] = time.time()

    async def pause_inactive_sandboxes(
        self,
        threshold_seconds: float | None = None,
        active_sessions: set[str] | None = None,
        session_idleness: Mapping[str, float] | None = None,
    ) -> list[str]:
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
                    if await self._pause_if_idle(session_id, last_time):
                        paused.append(session_id)
        return paused

    async def reconcile_inactivity(
        self,
        is_live: SessionLivenessCheck | None = None,
        active_sessions: set[str] | None = None,
        session_idleness: Mapping[str, float] | None = None,
    ) -> tuple[list[str], list[str]]:
        paused = await self.pause_inactive_sandboxes(
            active_sessions=active_sessions, session_idleness=session_idleness
        )
        return paused, []

    async def cleanup_warm_pool(self) -> None:
        """No warm pool exists; present for lifecycle parity."""
        return None

    @traced_exec
    async def exec_command(
        self,
        session_id: str,
        command: str,
        workdir: str = DEFAULT_WORKSPACE_PREFIX,
        timeout_seconds: int = 120,
        env: dict[str, str] | None = None,
        on_stdout_chunk: Callable[[str], None] | None = None,
    ) -> ExecResult:
        """Execute a modelled command, returning deterministic output."""
        started = time.perf_counter()
        files = self._running_files(session_id)
        self.exec_calls.append((session_id, command))
        self.exec_envs.append(self.merged_env(session_id, env))

        result = self._resolve(command, files)
        if self.mirror_root and (removed := _REMOVE_FOLDER.match(command)):
            mirrored = os.path.join(self.mirror_root, removed["folder"].lstrip("/"))
            await asyncio.to_thread(shutil.rmtree, mirrored, True)
        if on_stdout_chunk:
            for stream in (result.stdout, result.stderr):
                for line in (stream or "").splitlines(keepends=True):
                    on_stdout_chunk(line)
        return ExecResult(
            exit_code=result.exit_code,
            stdout=_bounded(result.stdout),
            stderr=_bounded(result.stderr),
            duration_ms=int((time.perf_counter() - started) * 1000),
        )

    # -- filesystem -----------------------------------------------------------

    async def read_file(
        self,
        session_id: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """Read a workspace file, optionally sliced to a line range."""
        key = _normalise(path)
        files = self._running_files(session_id)
        content = files.get(key)
        if content is None and _is_folder(key, files):
            raise file_io.NotAFileError(f"fake driver: is a folder, not a file: {key}")
        if content is None:
            raise FileNotFoundError(f"fake driver: no such file: {key}")
        if len(content.encode("utf-8", "replace")) > file_io.MAX_FILE_BYTES:
            raise file_io.BlobTooLargeError(f"fake driver: file too large to read: {key}")
        if start_line is None and end_line is None:
            return content
        return slice_lines(content, start_line, end_line)

    async def write_file(
        self,
        session_id: str,
        path: str,
        content: str,
        overwrite: bool = True,
    ) -> None:
        """Create or overwrite a workspace file."""
        key = _normalise(path)
        files = self._running_files(session_id)
        if _is_folder(key, files):
            raise SandboxFilesystemError(f"fake driver: is a folder: {key}")
        parents = key.split("/")[:-1]
        if any("/".join(parents[: depth + 1]) in files for depth in range(len(parents))):
            raise SandboxFilesystemError(f"fake driver: a folder of this path is a file: {key}")
        if key in files and not overwrite:
            raise SandboxFilesystemError(f"fake driver: file exists: {key}")
        files[key] = content
        if self.mirror_root and path.startswith("/"):
            await asyncio.to_thread(_mirror, self.mirror_root, path, content)

    async def list_files(
        self,
        session_id: str,
        directory: str = DEFAULT_WORKSPACE_PREFIX,
        max_depth: int = 3,
    ) -> list[FileStat]:
        """List workspace entries beneath ``directory`` the way the real drivers do.

        Absolute ``/workspace/...`` paths, directories synthesised from the file keys, depth
        counted from the directory (``find -mindepth 1 -maxdepth``), and, for a path that is a
        file, that file's own entry.
        """
        key = _normalise(directory)
        target = (
            f"{DEFAULT_WORKSPACE_PREFIX}/{key}".rstrip("/") if key else DEFAULT_WORKSPACE_PREFIX
        )
        files = self._running_files(session_id)
        if key in files:
            return [
                FileStat(
                    path=target,
                    is_dir=False,
                    size_bytes=len(files[key].encode("utf-8")),
                    modified_at=0,
                )
            ]
        found: dict[str, FileStat] = {}
        for path in sorted(files):
            absolute = f"{DEFAULT_WORKSPACE_PREFIX}/{path}"
            if not absolute.startswith(f"{target}/"):
                continue
            parts = absolute[len(target) + 1 :].split("/")
            for depth in range(1, min(len(parts), max_depth) + 1):
                entry = f"{target}/{'/'.join(parts[:depth])}"
                is_file = depth == len(parts)
                found.setdefault(
                    entry,
                    FileStat(
                        path=entry,
                        is_dir=not is_file,
                        size_bytes=len(files[path].encode("utf-8")) if is_file else 0,
                        modified_at=0,
                    ),
                )
        return [found[path] for path in sorted(found)]

    async def apply_patch(self, session_id: str, path: str, patch_content: str) -> bool:
        """Apply a unified diff, reusing the driver-neutral patch engine."""
        key = _normalise(path)
        if self._status.get(session_id) is not SandboxStatus.RUNNING:
            return False
        files = self._running_files(session_id)
        if key not in files:
            return False
        applied, patched = apply_unified_diff(files[key], patch_content)
        if applied:
            files[key] = patched
        return applied

    # -- command resolution ---------------------------------------------------

    def _resolve(self, command: str, files: dict[str, str]) -> ExecResult:
        """Map a shell command onto deterministic output."""
        refused = shell_error(command, lambda folder: _is_folder(_normalise(folder), files))
        if refused is not None:
            return refused
        for substring, result in self._scripted:
            if substring in command:
                return result
        canned = canned_result(command)
        if canned is not None:
            return canned
        for handler in (
            _handle_git_metadata,
            _handle_echo,
            _handle_cat,
            _handle_rm,
            _handle_remove_folder,
            _handle_leads_outside,
            _handle_file_read,
            _handle_file_write,
            _handle_stat_size,
            _handle_dd_chunk,
            _handle_write_pieces,
            _handle_find,
            _handle_ls,
            _handle_pwd,
        ):
            resolved = handler(command, files)
            if resolved is not None:
                return resolved
        return ExecResult(127, "", f"fake driver: unhandled command: {command}\n", 0)


_GIT_METADATA = re.compile(
    r"^git -C (?P<folder>\S+) (?P<read>config --get remote\.origin\.url|rev-parse --abbrev-ref HEAD)$"
)


def _handle_git_metadata(command: str, files: dict[str, str]) -> ExecResult | None:
    """A clone's origin and branch, from the ``.git`` files a test writes."""
    found = _GIT_METADATA.match(command)
    if found is None:
        return None
    folder = _normalise(found["folder"])
    wanted = "config" if found["read"].startswith("config") else "HEAD"
    content = files.get(f"{folder}/.git/{wanted}".lstrip("/"))
    if content is None:
        return None
    if wanted == "HEAD":
        return ExecResult(0, content.strip().removeprefix("ref: refs/heads/") + "\n", "", 0)
    url = re.search(r"^\s*url\s*=\s*(\S+)", content, re.MULTILINE)
    return ExecResult(0, f"{url[1]}\n" if url else "", "", 0)


def _bounded(output: str) -> str:
    collected = BoundedOutput()
    collected.append(output or "")
    return collected.text()


def _is_folder(key: str, files: dict[str, str]) -> bool:
    return any(path.startswith(f"{key}/") for path in files) or key == ""


def _normalise(path: str) -> str:
    """Reduce any workspace path form to a bare, relative key."""
    trimmed = path.strip().strip("'\"")
    for prefix in ("/workspace/", "/workspace", "./"):
        if trimmed.startswith(prefix):
            trimmed = trimmed[len(prefix) :]
    return trimmed.strip("/")


def _handle_pwd(command: str, files: dict[str, str]) -> ExecResult | None:
    if command == "pwd":
        return ExecResult(0, f"{DEFAULT_WORKSPACE_PREFIX}\n", "", 0)
    return None


def _handle_echo(command: str, files: dict[str, str]) -> ExecResult | None:
    """Support both ``echo <text>`` and ``echo <text> > path`` writes."""
    if not command.startswith("echo "):
        return None
    argument = command[len("echo ") :].strip()
    if " > " in argument:
        content, _, target = argument.partition(" > ")
        files[_normalise(target)] = content.strip().strip("'\"") + "\n"
        return ExecResult(0, "", "", 0)
    text = argument.strip().strip("'\"")
    return ExecResult(0, f"{text}\n", "", 0)


def _handle_rm(command: str, files: dict[str, str]) -> ExecResult | None:
    """Support ``rm -rf <path>``: a file or a whole folder leaves the workspace."""
    if not command.startswith("rm "):
        return None
    for argument in shlex.split(command)[1:]:
        if argument.startswith("-"):
            continue
        # Resolve ``..`` as the shell does: a path that climbs out of a folder deletes there.
        target = _normalise(posixpath.normpath(argument))
        for key in [k for k in files if k == target or k.startswith(f"{target}/")]:
            del files[key]
    return ExecResult(0, "", "", 0)


# ``agent_core.harness.folders``: a folder removed without following links.
_REMOVE_FOLDER = re.compile(r'^for p in .*; rm -rf -- "(?P<folder>[^"]+)"$')


def _handle_remove_folder(command: str, files: dict[str, str]) -> ExecResult | None:
    removed = _REMOVE_FOLDER.match(command)
    return None if removed is None else _handle_rm(f'rm -rf "{removed["folder"]}"', files)


def _handle_cat(command: str, files: dict[str, str]) -> ExecResult | None:
    if not command.startswith("cat "):
        return None
    target = _normalise(command[len("cat ") :].split()[0])
    if target not in files:
        return ExecResult(1, "", f"cat: {target}: No such file or directory\n", 0)
    return ExecResult(0, files[target], "", 0)


_SHELL_WORD = r"('(?:[^']|'\"'\"')*'|[^\s;']+)"
_FILE_READ = re.compile(rf"p={_SHELL_WORD}; \[ -d ")
_FILE_WRITE = re.compile(rf"p={_SHELL_WORD}; .*printf %s '([A-Za-z0-9+/=]*)' \| base64 -d > ")
_FILE_PREPARE = re.compile(rf"p={_SHELL_WORD}; .*printf %s \"\$tmp\" \| base64 ")


def _handle_leads_outside(command: str, files: dict[str, str]) -> ExecResult | None:
    """``workspace.leads_outside``: the fake workspace holds no symbolic link."""
    return ExecResult(0, "", "", 0) if "root=$(readlink -f /workspace)" in command else None


def _handle_file_read(command: str, files: dict[str, str]) -> ExecResult | None:
    """``sandbox_driver.file_io``'s read of a small file: its size, then it in base64."""
    match = _FILE_READ.match(command)
    if match is None:
        return None
    target = _normalise(shlex.split(match.group(1))[0])
    if target not in files:
        return ExecResult(2, "", "", 0)
    content = files[target].encode("utf-8")
    return ExecResult(0, f"{len(content)}\n{base64.b64encode(content).decode()}", "", 0)


def _handle_file_write(command: str, files: dict[str, str]) -> ExecResult | None:
    """``sandbox_driver.file_io``'s write: whole when it fits one command, else the file it
    prepares beside the target, whose pieces ``_handle_write_pieces`` takes."""
    match = _FILE_WRITE.match(command) or _FILE_PREPARE.match(command)
    if match is None:
        return None
    path = shlex.split(match.group(1))[0]
    target = _normalise(path)
    if target in files and "exit 17; fi; " in command:
        return ExecResult(17, "", "", 0)
    if match.re is _FILE_PREPARE:
        partial = f"{path}.partial-{uuid.uuid4().hex}"
        files[_normalise(partial)] = ""
        names = (base64.b64encode(name.encode()).decode() for name in (path, partial))
        return ExecResult(0, "\n".join(names), "", 0)
    files[target] = base64.b64decode(match.group(2)).decode("utf-8", errors="replace")
    return ExecResult(0, "", "", 0)


def _handle_stat_size(command: str, files: dict[str, str]) -> ExecResult | None:
    """``stat -c %s <path>``: the byte size ``sandbox_driver.blobs`` asks for first."""
    match = re.match(r"stat (?:-L )?-c %s '?([^'\s]+)'?$", command.strip())
    if match is None:
        return None
    target = _normalise(match.group(1))
    if target not in files:
        return ExecResult(1, "", f"stat: cannot stat '{target}'\n", 0)
    return ExecResult(0, f"{len(files[target].encode('utf-8'))}\n", "", 0)


def _handle_dd_chunk(command: str, files: dict[str, str]) -> ExecResult | None:
    """``dd if=<path> bs=N skip=K count=1 | base64 -w0``: one base64 chunk of a file."""
    match = re.match(
        r"dd if='?([^'\s]+)'? bs=(\d+) skip=(\d+) count=1 .*base64 -w0$", command.strip()
    )
    if match is None:
        return None
    target = _normalise(match.group(1))
    if target not in files:
        return ExecResult(1, "", f"dd: failed to open '{target}'\n", 0)
    size, skip = int(match.group(2)), int(match.group(3))
    chunk = files[target].encode("utf-8")[skip * size : (skip + 1) * size]
    return ExecResult(0, base64.b64encode(chunk).decode(), "", 0)


def _handle_write_pieces(command: str, files: dict[str, str]) -> ExecResult | None:
    """The pieces of a longer file, then its renaming into place."""
    match = re.match(r"printf %s (\S+) \| base64 -d >> (\S+)$", command)
    if match:
        # A piece may end inside a character, which the rename below puts together again.
        piece = base64.b64decode(match.group(1)).decode("utf-8", "surrogateescape")
        files[_normalise(match.group(2))] += piece
        return ExecResult(0, "", "", 0)
    match = re.match(r"(if \[ -e .*; fi; )?mv -f (\S+) (\S+)$", command)
    if match:
        source, target = _normalise(match.group(2)), _normalise(match.group(3))
        if match.group(1) and target in files:
            return ExecResult(17, "", "", 0)
        # The fake workspace holds text only: what is not is kept as it can be shown.
        written = files.pop(source).encode("utf-8", "surrogateescape")
        files[target] = written.decode("utf-8", "replace")
        return ExecResult(0, "", "", 0)
    return None


def _handle_ls(command: str, files: dict[str, str]) -> ExecResult | None:
    if not (command == "ls" or command.startswith(("ls ", "ls -"))):
        return None
    parts = [part for part in command.split() if not part.startswith("-")]
    prefix = _normalise(parts[1]) if len(parts) > 1 else ""
    entries: set[str] = set()
    for path in files:
        if prefix and not path.startswith(prefix):
            continue
        remainder = path[len(prefix) :].lstrip("/") if prefix else path
        if not remainder:
            continue
        entries.add(remainder.split("/")[0])
    return ExecResult(0, "".join(f"{entry}\n" for entry in sorted(entries)), "", 0)


def _handle_find(command: str, files: dict[str, str]) -> ExecResult | None:
    """Model ``find /workspace ...`` for the repo-intelligence tools."""
    if not command.startswith("find "):
        return None
    tokens = command.split()
    # What follows ``-prune`` selects files; the names before it are the folders left out.
    selected = tokens[tokens.index("-prune") :] if "-prune" in tokens else tokens
    names = [
        value.strip("'\"") for option, value in itertools.pairwise(selected) if option == "-name"
    ]

    matches = [
        path
        for path in sorted(files)
        if not names or any(fnmatch.fnmatch(path, name) for name in names)
    ]
    lines = "".join(f"{DEFAULT_WORKSPACE_PREFIX}/{path}\n" for path in matches)
    return ExecResult(0, lines, "", 0)


class FakePty(PtyChannel):
    """Deterministic terminal for tests: line-buffered, one command per line."""

    PROMPT = b"$ "

    def __init__(self, driver: FakeSandboxDriver, session_id: str, cols: int, rows: int) -> None:
        self._driver = driver
        self._session_id = session_id
        self.size = (cols, rows)
        self.closed = False
        self.running = False  # a test's command that has not finished
        self._line = ""
        self._output: asyncio.Queue[bytes] = asyncio.Queue()
        self._output.put_nowait(self.PROMPT)

    async def read(self) -> bytes:
        return await self._output.get()

    def print(self, data: bytes) -> None:
        """Output of the test's running command."""
        self._output.put_nowait(data)

    async def write(self, data: bytes) -> None:
        for char in data.decode("utf-8", errors="replace"):
            if char in "\r\n":
                command, self._line = self._line.strip(), ""
                self._output.put_nowait(b"\r\n")
                if command == "exit":
                    self._output.put_nowait(b"")
                    return
                if command:
                    result = await self._driver.exec_command(self._session_id, command)
                    text = (result.stdout + result.stderr).replace("\n", "\r\n")
                    self._output.put_nowait(text.encode())
                self._output.put_nowait(self.PROMPT)
            else:
                self._line += char
                self._output.put_nowait(char.encode())

    async def resize(self, cols: int, rows: int) -> None:
        self.size = (cols, rows)

    async def busy(self) -> bool:
        return self.running

    async def close(self) -> None:
        self.closed = True
        self._output.put_nowait(b"")
