"""A warm CLI whose connection dropped while idle is never reused, and a write that finds it
gone starts a new CLI instead of failing the turn."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.harness import engine as engine_module
from agent_core.harness.channel import SupervisorChannel
from agent_core.harness.engine import HarnessEngine, _Process, _Run

from specifications.interfaces.harness import HarnessSpec


class _Stream:
    """A process channel that never speaks and fails every write like a closing transport."""

    def __init__(self, fail_writes: bool = False) -> None:
        self.fail_writes = fail_writes
        self.ended = asyncio.Event()

    async def read(self) -> tuple[str, bytes]:
        await self.ended.wait()
        return "", b""

    async def write(self, data: bytes) -> None:
        if self.fail_writes:
            self.ended.set()  # a closing transport ends its reads too
            raise RuntimeError("Cannot write to closing transport")

    async def close_stdin(self) -> None:
        return None

    async def close(self) -> None:
        self.ended.set()


class _Adapter:
    def __init__(self, channel: SupervisorChannel) -> None:
        self.channel = channel
        self.sent: list[str] = []

    def rebind(self, launch: Any, sink: Any) -> None:
        return None

    async def start_turn(self, message: str, images: tuple[object, ...] = ()) -> None:
        await self.channel.send({"t": "stdin", "data": message})
        self.sent.append(message)


def _process(stream: _Stream) -> _Process:
    channel = SupervisorChannel(stream)  # type: ignore[arg-type]
    return _Process(
        channel=channel,
        adapter=_Adapter(channel),  # type: ignore[arg-type]
        host=SimpleNamespace(name="sandbox"),  # type: ignore[arg-type]
        digest="d1",
        kind="claude_code",
    )


def _engine() -> HarnessEngine:
    return HarnessEngine(registry=SimpleNamespace(), run_tool=None)  # type: ignore[arg-type]


async def _settled() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_process_whose_connection_ended_while_idle_is_not_reused() -> None:
    engine = _engine()
    stream = _Stream()
    process = _process(stream)
    engine._processes["s1"] = process
    launch = SimpleNamespace(digest="d1")

    assert engine.warm_process("s1", launch, "sandbox") is process  # type: ignore[arg-type]
    engine._processes["s1"] = process
    stream.ended.set()  # the exec stream dropped between turns
    await _settled()

    assert process.channel.closed
    assert engine.warm_process("s1", launch, "sandbox") is None  # type: ignore[arg-type]
    assert "s1" not in engine._processes


@pytest.mark.asyncio
async def test_a_send_on_a_dead_connection_is_a_connection_error() -> None:
    channel = SupervisorChannel(_Stream(fail_writes=True))  # type: ignore[arg-type]
    with pytest.raises(ConnectionError, match="closing transport"):
        await channel.send({"t": "stdin", "data": "x"})
    await _settled()
    with pytest.raises(ConnectionError, match="closed"):
        await channel.send({"t": "stdin", "data": "x"})


@pytest.mark.asyncio
async def test_a_turn_that_finds_the_warm_cli_gone_starts_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _engine()
    stale = _process(_Stream(fail_writes=True))
    engine._processes["s1"] = stale
    fresh = _process(_Stream())

    async def start(self: _Run, launch: Any, host: Any) -> _Process:
        return fresh

    monkeypatch.setattr(engine_module._Run, "_start", start)
    run = _Run(
        engine,
        HarnessSpec(kind="claude_code"),
        SimpleNamespace(session_id="s1"),  # type: ignore[arg-type]
    )

    used = await run._begin(
        SimpleNamespace(digest="d1", thread_id=None, thread_turns=0),
        SimpleNamespace(name="sandbox"),
        "hi",
    )  # type: ignore[arg-type]

    assert used is fresh and run.process is fresh
    assert fresh.adapter.sent == ["hi"]  # type: ignore[attr-defined]
    assert "s1" not in engine._processes
