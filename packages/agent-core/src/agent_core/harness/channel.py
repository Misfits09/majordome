"""The stdio channel to the ``majordome-harness`` supervisor, as JSON frames."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import cast

from specifications.interfaces.harness import MAX_FRAME_BYTES, MAX_STDERR_CHARS, SupervisorFrame
from specifications.interfaces.sandbox import ProcessChannel

logger = logging.getLogger(__name__)

# A frame the reader puts on the queue once the supervisor's output has ended.
CLOSED_FRAME: SupervisorFrame = {"t": "closed"}


class SupervisorChannel:
    """Frames to and from one supervisor process.

    A reader task splits the supervisor's stdout into frames and queues them; the turn that
    owns the process consumes the queue, so frames are handled in the turn's own context (its
    gates, tools and events), even when the process outlives the turn that started it.
    """

    def __init__(self, process: ProcessChannel) -> None:
        self._process = process
        self.frames: asyncio.Queue[SupervisorFrame] = asyncio.Queue()
        self.stderr_tail = ""
        self.closed = False
        self._write_lock = asyncio.Lock()
        self._reader: asyncio.Task[None] = asyncio.create_task(self._read())

    async def _read(self) -> None:
        buffer = b""
        try:
            while True:
                stream, data = await self._process.read()
                if not stream:
                    break
                if stream == "stderr":
                    self._keep_stderr(data.decode("utf-8", errors="replace"))
                    continue
                buffer += data
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self._queue_line(line)
                if len(buffer) > MAX_FRAME_BYTES:
                    logger.warning("Dropping an oversized supervisor frame (%d bytes)", len(buffer))
                    buffer = b""
        except Exception as err:  # the process or its connection died
            logger.info("Supervisor channel ended: %s", err)
        finally:
            if buffer.strip():
                self._queue_line(buffer)
            self.closed = True
            self.frames.put_nowait(CLOSED_FRAME)

    def _queue_line(self, line: bytes) -> None:
        if not line.strip():
            return
        try:
            frame = json.loads(line)
        except ValueError:
            # Not a frame: something else printed on the supervisor's stdout. Kept as stderr.
            self._keep_stderr(line.decode("utf-8", errors="replace"))
            return
        if isinstance(frame, dict):
            if frame.get("t") == "stderr":
                self._keep_stderr(str(frame.get("data") or ""))
                return
            if frame.get("t") == "mcp_refused":
                # Something in the session tried to reach the platform's tools.
                logger.warning(
                    "A connection to the platform's tools was refused: %s",
                    str(frame.get("reason") or "")[:200],
                )
                return
            self.frames.put_nowait(cast(SupervisorFrame, frame))

    def _keep_stderr(self, text: str) -> None:
        self.stderr_tail = (self.stderr_tail + text)[-MAX_STDERR_CHARS:]

    async def send(self, frame: SupervisorFrame) -> None:
        """Write one frame; ``ConnectionError`` when the process or its connection is gone."""
        if self.closed:
            raise ConnectionError("The supervisor's connection is closed.")
        line = json.dumps(frame, separators=(",", ":")).encode() + b"\n"
        async with self._write_lock:
            try:
                await self._process.write(line)
            except ConnectionError:
                raise
            except Exception as err:  # each transport words a dead connection its own way
                raise ConnectionError(str(err)) from err

    async def next_frame(self) -> SupervisorFrame:
        return await self.frames.get()

    async def close(self) -> None:
        if not self.closed:
            with contextlib.suppress(Exception):
                await self.send({"t": "close"})
        with contextlib.suppress(Exception):
            await self._process.close_stdin()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(self._reader), 5)
        self._reader.cancel()
        with contextlib.suppress(Exception):
            await self._process.close()
