"""A provider outage is waited out, visibly and stoppably, and a dead model is not relearned."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core import retry_policy
from agent_core.orchestrator import AsyncReActOrchestrator, OrchestratorState
from agent_core.retry_policy import execute_stream_with_retry
from agent_core.tools.registry import ToolRegistry
from llm_gateway.errors import retry_after_seconds
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import ScriptedModel, run_turn

from specifications.interfaces.llm import (
    ChatMessage,
    ModelExecutionError,
    ModelRequest,
    StreamChunk,
)

DOWN = "503 Service Unavailable"


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.pauses: list[float] = []

    async def pause(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(retry_policy, "_now", lambda: clock.now)
    monkeypatch.setattr(retry_policy, "_pause", clock.pause)
    monkeypatch.delenv("MAJORDOME_PROVIDER_WAIT_SECONDS", raising=False)
    return clock


class _Outage(ScriptedModel):
    """Refuses with ``error`` while ``down`` says so for the model asked."""

    def __init__(self, down: Any, error: str = DOWN, **script: Any) -> None:
        super().__init__(**script)
        self.down, self.error = down, error
        self.asked: list[str] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.asked.append(request.model)
        if self.down(request.model):
            yield StreamChunk(is_finished=True, finish_reason="error", error=self.error)
            return
        async for chunk in super().chat_stream(request):
            yield chunk


async def test_a_turn_outlives_a_minute_of_outage_and_says_it_waits(clock: _Clock) -> None:
    model = _Outage(lambda _: clock.now < 75, final_text="Back.")
    outcome = await run_turn("outage_survived", model=model)

    assert outcome.session.conversation_history[-1].content == "Back."
    said = [e.payload.get("message", "") for e in outcome.events_of("status_changed")]
    assert any("provider is unavailable" in m and "Stop ends the turn" in m for m in said)


async def test_an_outage_that_lasts_ends_the_turn_as_the_providers_fault(clock: _Clock) -> None:
    outcome = await run_turn("outage_lasts", model=_Outage(lambda _: True))

    assert 600 <= clock.now < 660
    assert outcome.session.metadata["last_turn_error"]["kind"] == "provider"


async def test_a_dead_model_is_not_tried_again_at_every_step(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAJORDOME_FALLBACK_MODELS", "spare")
    model = _Outage(lambda name: name == "primary", script=[("file_read", {"path": "a"})] * 6)
    orchestrator = AsyncReActOrchestrator(
        gateway=model,
        registry=ToolRegistry(driver=FakeSandboxDriver(), session_id="s"),
    )
    async for _ in orchestrator.process_user_turn("s", "read", model="primary"):
        pass

    assert model.asked.count("primary") == 4, "one series of retries, then left alone"
    assert model.asked.count("spare") >= 7


async def _call(model: _Outage) -> None:
    await execute_stream_with_retry(
        gateway=model,
        request=ModelRequest(model="m", messages=[ChatMessage(role="user", content="hi")]),
        collector_factory=list,
        feed_chunk=_refuse_errors,
        session_id="s",
    )


def _refuse_errors(_: list[str], chunk: StreamChunk) -> None:
    if chunk.error:
        raise ModelExecutionError(chunk.error, chunk.refusal, chunk.retry_after)


async def test_a_spent_quota_is_not_waited_for(clock: _Clock) -> None:
    model = _Outage(lambda _: True, error="429 insufficient_quota: exceeded your current quota")
    with pytest.raises(Exception, match="quota"):
        await _call(model)

    assert clock.now < 60


async def test_the_delay_the_provider_asks_for_is_kept(clock: _Clock) -> None:
    class _Asking(_Outage):
        async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
            self.asked.append(request.model)
            if clock.now < 1:
                yield StreamChunk(error="429 rate limit", retry_after=120.0, is_finished=True)
                return
            yield StreamChunk(text_delta="ok", is_finished=True)

    model = _Asking(lambda _: True)
    await _call(model)

    assert clock.pauses == [120.0] and len(model.asked) == 2


def test_retry_after_is_read_from_the_providers_answer() -> None:
    refused = RuntimeError("429")
    refused.response = SimpleNamespace(headers={"retry-after": "42"})  # type: ignore[attr-defined]

    assert retry_after_seconds(refused) == 42.0
    assert retry_after_seconds(RuntimeError("503")) is None


async def test_stop_ends_the_wait_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAJORDOME_PROVIDER_WAIT_SECONDS", raising=False)

    async def pause(seconds: float) -> None:
        # The quick retries pass at once; the pause of an outage lasts until something ends it.
        await asyncio.sleep(3600 if seconds > 20 else 0)

    monkeypatch.setattr(retry_policy, "_pause", pause)
    orchestrator = AsyncReActOrchestrator(
        gateway=_Outage(lambda _: True),
        registry=ToolRegistry(driver=FakeSandboxDriver(), session_id="s"),
    )

    async def turn() -> None:
        async for event in orchestrator.process_user_turn("s", "hi"):
            if "unavailable" in str(event.payload.get("message") or ""):
                await orchestrator.cancel_turn("s")

    await asyncio.wait_for(turn(), 10)

    assert orchestrator.get_session_state("s") == OrchestratorState.CANCELLED.value


async def test_a_stop_asked_without_cancelling_the_task_ends_the_wait(clock: _Clock) -> None:
    model = _Outage(lambda _: True)

    async def asked() -> bool:
        return clock.now >= 40

    with pytest.raises(ModelExecutionError, match="503"):
        await execute_stream_with_retry(
            gateway=model,
            request=ModelRequest(model="m", messages=[ChatMessage(role="user", content="hi")]),
            collector_factory=list,
            feed_chunk=_refuse_errors,
            session_id="s",
            stopped=asked,
        )

    assert clock.now < 60
