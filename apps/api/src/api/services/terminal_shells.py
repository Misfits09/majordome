"""The shells behind the cockpit's terminal, which outlive the WebSocket showing them.

Closing a terminal ends what runs in it. A page reload closes the socket too, so a shell whose
viewer left is kept for a short while: the same person asking for the same terminal gets it
back, with its recent output; otherwise it is closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass

from specifications.interfaces.sandbox import PtyChannel

logger = logging.getLogger(__name__)

RECONNECT_ENV = "MAJORDOME_TERMINAL_RECONNECT_SECONDS"
DEFAULT_RECONNECT_SECONDS = 30
# What a reconnecting terminal is shown again.
REPLAY_BYTES = 64 * 1024
# Chunks a slow viewer may be behind before the shell is made to wait.
_BACKLOG_CHUNKS = 64

# What a viewer reads besides output: the shell exited (b"") or another viewer took it (None).
Output = asyncio.Queue[bytes | None]


def reconnect_seconds() -> float:
    return float(os.getenv(RECONNECT_ENV, str(DEFAULT_RECONNECT_SECONDS)))


@dataclass(frozen=True)
class TerminalKey:
    """Only the person who opened a terminal gets it back."""

    session_id: str
    org_id: str
    user_id: str
    terminal_id: str


class Shell:
    """One shell, read by one task for as long as it lives: cancelling a read closes the
    channel of some drivers, so a viewer leaving must not cancel it."""

    def __init__(self, pty: PtyChannel) -> None:
        self.pty = pty
        self.failed = False
        self.exited = False
        self._recent = bytearray()
        self._viewer: Output | None = None
        self._expiry: asyncio.Task[None] | None = None
        self._pump = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            while data := await self.pty.read():
                self._recent += data
                del self._recent[:-REPLAY_BYTES]
                if self._viewer is not None:
                    await self._viewer.put(data)
        except Exception as err:
            logger.warning("A terminal stopped: %s", err)
            self.failed = True
        self.exited = True
        if self._viewer is not None:
            await self._viewer.put(b"")

    @property
    def parked(self) -> bool:
        return self._viewer is None

    def attach(self) -> tuple[bytes, Output]:
        """The recent output and the queue of what follows; an earlier viewer is told to go."""
        self.keep()
        self.dismiss_viewer()
        viewer: Output = asyncio.Queue(maxsize=_BACKLOG_CHUNKS)
        if self.exited:
            viewer.put_nowait(b"")
        self._viewer = viewer
        return bytes(self._recent), viewer

    def dismiss_viewer(self) -> None:
        """Tell who is watching that the terminal was taken over."""
        if self._viewer is not None:
            _empty(self._viewer)
            self._viewer.put_nowait(None)
            self._viewer = None

    def detach(self, viewer: Output) -> bool:
        """False when the shell already belongs to another viewer."""
        if self._viewer is not viewer:
            return False
        self._viewer = None
        # Frees a read waiting for room in the queue.
        _empty(viewer)
        return True

    def expire_with(self, discard: asyncio.Task[None]) -> None:
        self.keep()
        self._expiry = discard

    def keep(self) -> None:
        """Forget the delay after which the shell would be closed."""
        if self._expiry is not None and self._expiry is not asyncio.current_task():
            self._expiry.cancel()
        self._expiry = None

    async def close(self) -> None:
        self.keep()
        self.exited = True
        try:
            await self.pty.close()
        finally:
            await self._stop_reading()

    async def leave(self) -> None:
        """Stop following the shell without ending what runs in it."""
        self.keep()
        await self._stop_reading()

    async def _stop_reading(self) -> None:
        self._pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._pump


def _empty(viewer: Output) -> None:
    while not viewer.empty():
        viewer.get_nowait()


class TerminalShells:
    """This replica's shells: a session's terminals live on the replica holding their socket."""

    def __init__(self) -> None:
        self._shells: dict[TerminalKey, Shell] = {}

    def count(self, session_id: str) -> int:
        return sum(1 for key in self._shells if key.session_id == session_id)

    async def reclaim(self, key: TerminalKey) -> Shell | None:
        """The live shell of ``key``, if it was kept."""
        shell = self._shells.get(key)
        if shell is not None and shell.exited:
            await self.discard(key, shell)
            return None
        return shell

    async def make_room(self, session_id: str, limit: int) -> bool:
        """Whether one more shell fits, closing shells nobody is looking at if need be."""
        for key, shell in list(self._shells.items()):
            if self.count(session_id) < limit:
                break
            if key.session_id == session_id and shell.parked:
                await self.discard(key, shell)
        return self.count(session_id) < limit

    async def add(self, key: TerminalKey, pty: PtyChannel) -> Shell:
        earlier = self._shells.get(key)
        shell = self._shells[key] = Shell(pty)
        if earlier is not None:
            earlier.dismiss_viewer()
            await earlier.close()
        return shell

    async def release(
        self, key: TerminalKey, shell: Shell, viewer: Output, keep: float, *, stopping: bool = False
    ) -> None:
        """The viewer left: keep the shell ``keep`` seconds for it, or close it now. When it is
        the API that is ``stopping``, nobody can come back to this shell."""
        if not shell.detach(viewer):
            return
        if stopping:
            await self._let_go(key, shell)
            return
        if keep <= 0 or shell.exited or self._shells.get(key) is not shell:
            await self.discard(key, shell)
            return
        shell.expire_with(asyncio.create_task(self._discard_later(key, shell, keep)))

    async def _discard_later(self, key: TerminalKey, shell: Shell, seconds: float) -> None:
        await asyncio.sleep(seconds)
        await self.discard(key, shell)

    async def discard(self, key: TerminalKey, shell: Shell) -> None:
        if self._shells.get(key) is shell:
            del self._shells[key]
        try:
            await shell.close()
        except Exception as err:
            logger.warning("Could not close a terminal of %s: %s", key.session_id, err)

    async def shut_down(self) -> None:
        """Let every shell go; to be called before waiting for anything else, because a shell
        kept for a reconnect is ended, with what runs in it, when its delay is over."""
        await asyncio.gather(*(self._let_go(key, shell) for key, shell in self._shells.items()))

    async def _let_go(self, key: TerminalKey, shell: Shell) -> None:
        """The API stops, not the person: a command still running in the shell goes on."""
        shell.keep()
        if shell.exited or not await shell.pty.busy():
            await self.discard(key, shell)
            return
        if self._shells.get(key) is shell:
            del self._shells[key]
        await shell.leave()
