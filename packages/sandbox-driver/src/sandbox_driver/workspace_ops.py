"""What the Docker and Kubernetes drivers do the same way, over their own primitives."""

from __future__ import annotations

import logging
import time
from collections.abc import Collection

from sandbox_driver.exceptions import SandboxError, SandboxExecutionError, SandboxFilesystemError
from sandbox_driver.liveness import without_live
from sandbox_driver.patcher import apply_unified_diff
from sandbox_driver.utils import (
    build_list_files_command,
    normalize_workspace_path,
    parse_list_files_output,
)
from specifications.interfaces.sandbox import (
    FileStat,
    SandboxDriverProtocol,
    SandboxStatus,
    SessionLivenessCheck,
)

logger = logging.getLogger(__name__)


class WorkspaceOps(SandboxDriverProtocol):
    """Listing, patching and purging workspaces."""

    inactivity_cleanup_seconds: float
    _last_activity: dict[str, float]

    def _not_sessions(self, known: Collection[str]) -> set[str]:
        """Which of the ids this process knows sandboxes by are not whole session ids."""
        return set()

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
        skipped = self._not_sessions(self._last_activity)
        idle = {
            session_id: since
            for session_id, since in self._last_activity.items()
            if now - since >= threshold and session_id not in skipped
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
