"""Several sandboxes on real folders, for tests where one session's sandbox seeds another."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult, SandboxStatus, WorkspaceSpec
from tests.support.local_git_driver import LocalGitDriver


class LocalSandboxes(FakeSandboxDriver):
    """One folder per session: commands and files are real, the life cycle is the fake driver's."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self._root = root
        self._folders: dict[str, LocalGitDriver] = {}

    def of(self, session_id: str) -> LocalGitDriver:
        if session_id not in self._folders:
            folder = self._root / session_id
            folder.mkdir(parents=True)
            self._folders[session_id] = LocalGitDriver(folder, self._root / "shims")
        return self._folders[session_id]

    def folder(self, session_id: str) -> Path:
        return self.of(session_id).workdir

    async def seed(
        self, _driver: Any, parent: str, child: str, spec: WorkspaceSpec, **_: Any
    ) -> None:
        """What copying the volume does (``seed_workspace_from``)."""
        await self.ensure_workspace(spec)
        shutil.copytree(self.folder(parent), self.folder(child), dirs_exist_ok=True, symlinks=True)

    async def destroy_workspace(self, session_id: str) -> None:
        await super().destroy_workspace(session_id)
        if (gone := self._folders.pop(session_id, None)) is not None:
            shutil.rmtree(gone.workdir)

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> ExecResult:
        if await self.get_status(session_id) != SandboxStatus.RUNNING:
            return ExecResult(1, "", "the sandbox is not running", 0)
        return await self.of(session_id).exec_command(session_id, command, *a, **k)

    async def read_file(self, session_id: str, path: str, *a: Any, **k: Any) -> str:
        return await self.of(session_id).read_file(session_id, path, *a, **k)

    async def write_file(self, session_id: str, path: str, *a: Any, **k: Any) -> None:
        await self.of(session_id).write_file(session_id, path, *a, **k)
