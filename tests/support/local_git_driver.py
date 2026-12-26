"""A sandbox driver that runs commands in a real directory, for tests that need real git."""

from __future__ import annotations

import asyncio
import os
import pathlib
import stat
from typing import Any

from sandbox_driver import file_io
from sandbox_driver.k8s_driver import K8sSandboxDriver

from specifications.interfaces.sandbox import ExecResult, SandboxStatus

# ``base64 -w0`` is what the Debian sandbox runs; this makes it work on any developer machine.
_BASE64_SHIM = (
    "#!/bin/sh\n"
    "exec python3 -c 'import sys,base64\n"
    "data=sys.stdin.buffer.read()\n"
    'if "-d" in sys.argv[1:]:\n'
    "    sys.stdout.buffer.write(base64.b64decode(data))\n"
    "else:\n"
    '    sys.stdout.write(base64.b64encode(data).decode())\' "$@"\n'
)


# GNU ``stat [-L] -c <format> <path>`` with the fields the platform's commands ask for; BSD stat
# on a developer's Mac spells it differently.
_STAT_SHIM = """#!/bin/sh
exec python3 -c 'import os,stat,sys
*options, path = sys.argv[1:]
s=os.stat(path) if "-L" in options else os.lstat(path)
kind="directory" if stat.S_ISDIR(s.st_mode) else "regular file"
shown=options[options.index("-c")+1]
for field, value in (("%s",s.st_size),("%u",s.st_uid),("%g",s.st_gid),("%Y",int(s.st_mtime)),
                     ("%a",oct(stat.S_IMODE(s.st_mode))[2:]),("%F",kind)):
    shown=shown.replace(field,str(value))
print(shown)' "$@"
"""


class LocalGitDriver:
    """Just enough of the sandbox driver: ``exec_command`` in a working directory.

    ``workdir`` stands for ``/workspace``: that path and anything under it map into it.
    """

    def __init__(self, workdir: pathlib.Path, shim_dir: pathlib.Path) -> None:
        self.workdir = workdir
        shim_dir.mkdir(parents=True, exist_ok=True)
        for name, script in (("base64", _BASE64_SHIM), ("stat", _STAT_SHIM)):
            shim = shim_dir / name
            shim.write_text(script)
            shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
        self._path = f"{shim_dir}:{os.environ['PATH']}"
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.session_env: dict[str, str] = {}
        # Never the developer's own: a turn configures git in its sandbox (`git config --global`,
        # a hook that refuses pushes) and removes stored credentials there.
        self.home = shim_dir / "home"
        self.home.mkdir(exist_ok=True)
        self.status = SandboxStatus.RUNNING

    async def get_status(self, session_id: str) -> SandboxStatus:
        return self.status

    def take_restart_notice(self, session_id: str) -> str | None:
        return None

    def set_session_env(self, session_id: str, env: dict[str, str]) -> None:
        self.session_env = dict(env)

    async def exec_command(
        self,
        session_id: str,
        command: str,
        workdir: str = "",
        timeout_seconds: int = 120,
        env: dict[str, str] | None = None,
        on_stdout_chunk: Any = None,
    ) -> ExecResult:
        # Commands name /workspace literally (clone_repository does); it is this directory here.
        command = command.replace("/workspace", str(self.workdir))
        self.calls.append((command, dict(env or {})))
        cwd = self.workdir
        if workdir.startswith("/workspace/"):
            cwd = self.workdir / workdir.removeprefix("/workspace/")
        elif workdir and workdir != "/workspace":
            cwd = pathlib.Path(workdir)
        # As in a sandbox, nothing of the developer's git: GIT_CONFIG_GLOBAL and XDG_CONFIG_HOME would
        # send ``git config --global`` to their file whatever HOME is, GIT_DIR (set in a hook) every
        # command to their repository.
        inherited = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("GIT_") and name != "XDG_CONFIG_HOME"
        }
        environment = {
            **inherited,
            "PATH": self._path,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            **self.session_env,
            **(env or {}),
        }
        process = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd,
            env=environment,
            executable="/bin/bash",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_seconds)
        # Paths printed from inside read as the sandbox's own (`git rev-parse --show-toplevel`).
        real = str(self.workdir.resolve())
        return ExecResult(
            exit_code=process.returncode or 0,
            stdout=stdout.decode(errors="replace").replace(real, "/workspace"),
            stderr=stderr.decode(errors="replace").replace(real, "/workspace"),
            duration_ms=0,
        )

    def _local(self, path: str) -> pathlib.Path:
        if path.startswith("/tmp/"):
            return pathlib.Path(path)  # the sandbox's /tmp is one its commands read too
        relative = path.removeprefix("/workspace").lstrip("/") if path.startswith("/") else path
        return self.workdir / relative

    async def read_file(
        self, session_id: str, path: str, start_line: int | None = None, end_line: int | None = None
    ) -> str:
        target = self._local(path)
        if not target.is_file():
            raise FileNotFoundError(path)
        return target.read_text()

    async def write_file(
        self, session_id: str, path: str, content: str, overwrite: bool = True
    ) -> None:
        target = self._local(path)
        if target.exists() and not overwrite:
            raise FileExistsError(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    async def apply_patch(self, session_id: str, path: str, patch_content: str) -> bool:
        from sandbox_driver.patcher import apply_unified_diff

        target = self._local(path)
        if not target.is_file():
            return False
        applied, patched = apply_unified_diff(target.read_text(), patch_content)
        if applied:
            target.write_text(patched)
        return applied


class LocalShellDriver(LocalGitDriver):
    """A running sandbox on a real shell and real files: the file methods are the Kubernetes
    driver's own."""

    read_file = K8sSandboxDriver.read_file
    write_file = K8sSandboxDriver.write_file
    list_files = K8sSandboxDriver.list_files

    def _file_runner(self, session_id: str, *, is_activity: bool = True) -> file_io.Runner:
        async def run(command: str, timeout_seconds: int) -> ExecResult:
            return await self.exec_command(session_id, command, timeout_seconds=timeout_seconds)

        return run
