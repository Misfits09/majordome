"""Retry policy for LLM provider errors and mid-stream disconnects (Item A4).

A model call is retried quickly, then the fail-over models are tried. A model that failed rests
for a while, so later steps of the turn do not pay for its failure again. When none answers, the
turn waits out the outage (about ten minutes by default, ``MAJORDOME_PROVIDER_WAIT_SECONDS``),
saying so, and Stop ends it at once.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import random
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from typing import Any

from llm_gateway.errors import is_quota_exhausted, is_retryable_provider_error

from agent_core.tool_slot import current_tool_slot
from specifications.interfaces.agent import AgentEvent
from specifications.interfaces.llm import (
    CONTEXT_WINDOW_EXCEEDED,
    SILENT_TIMEOUT,
    LLMGatewayProtocol,
    ModelExecutionError,
    ModelRequest,
    StreamChunk,
)

logger = logging.getLogger(__name__)

DEFAULT_RETRY_DELAYS: tuple[float, ...] = (1.0, 4.0, 15.0)
DEFAULT_PROVIDER_WAIT_SECONDS = 600.0
# Pauses between passes over the models once none answers; the last one repeats.
_OUTAGE_DELAYS: tuple[float, ...] = (30.0, 60.0)
# How long a model that failed is tried last, before it is given one attempt first again.
PRIMARY_REST_SECONDS = 300.0
# A provider asking for longer than this is not asked again quickly: the next model is tried.
_LONGEST_QUICK_DELAY = 30.0
_JITTER = 0.2
# A stop asked without cancelling the task (a background subagent) is noticed this often.
_STOP_CHECK_SECONDS = 5.0
_now = time.monotonic


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def provider_wait_seconds() -> float:
    raw = os.getenv("MAJORDOME_PROVIDER_WAIT_SECONDS", "").strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_PROVIDER_WAIT_SECONDS
    except ValueError:
        return DEFAULT_PROVIDER_WAIT_SECONDS


class ProviderHealth:
    """Which models failed lately, shared by the steps (and subagents) of one turn."""

    def __init__(self) -> None:
        self._failed_at: dict[str, float] = {}

    def failed(self, model: str) -> None:
        self._failed_at[model] = _now()

    def answered(self, model: str) -> None:
        self._failed_at.pop(model, None)

    def failed_before(self, model: str) -> bool:
        return model in self._failed_at

    def order(self, models: Sequence[str]) -> list[str]:
        """``models`` as configured, those still resting last."""
        now = _now()
        return sorted(
            models,
            key=lambda m: (
                now - self._failed_at.get(m, -PRIMARY_REST_SECONDS) < PRIMARY_REST_SECONDS
            ),
        )


class RetryNoticeEmitter:
    """Emits user-visible retry notices to the session event queue."""

    def __init__(
        self,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None] | None = None,
    ) -> None:
        self.session_id = session_id
        self.event_queue = event_queue

    async def emit_retry(
        self,
        attempt: int,
        max_attempts: int,
        delay: float,
        model: str,
        error: Exception | str,
    ) -> None:
        logger.warning(
            "Provider error on model %s (attempt %d/%d, retrying in %.1fs): %s",
            model,
            attempt,
            max_attempts,
            delay,
            error,
        )
        if self.event_queue is None:
            return
        notice = (
            f"\n\n[Provider connection disrupted ({error}). "
            f"Retrying attempt {attempt + 1}/{max_attempts} with {model} in {delay:.1f}s...]\n\n"
        )
        await self.event_queue.put(
            AgentEvent(
                event_type="status",
                session_id=self.session_id,
                payload={
                    "status": "retrying",
                    "message": f"Retrying with {model} (attempt {attempt + 1}/{max_attempts})...",
                    "discard_partial": True,
                },
            )
        )
        await self.event_queue.put(
            AgentEvent(
                event_type="thought",
                session_id=self.session_id,
                payload={"delta": notice, "is_reasoning": True},
            )
        )

    async def emit_fallback(
        self,
        failed_model: str,
        fallback_model: str,
        error: Exception | str,
    ) -> None:
        logger.warning(
            "Retries exhausted on %s (%s). Switching to fallback model %s.",
            failed_model,
            error,
            fallback_model,
        )
        if self.event_queue is None:
            return
        notice = (
            f"\n\n[Provider retries exhausted on {failed_model}. "
            f"Switching to fallback model {fallback_model}...]\n\n"
        )
        await self.event_queue.put(
            AgentEvent(
                event_type="status",
                session_id=self.session_id,
                payload={
                    "status": "retrying",
                    "message": f"Retries exhausted on {failed_model}. Switching to {fallback_model}...",
                    "discard_partial": True,
                },
            )
        )
        await self.event_queue.put(
            AgentEvent(
                event_type="thought",
                session_id=self.session_id,
                payload={"delta": notice, "is_reasoning": True},
            )
        )

    async def emit_outage(self, delay: float, waited: float, limit: float) -> None:
        logger.warning("No model answers; retrying in %.0fs (%.0fs waited)", delay, waited)
        if self.event_queue is None:
            return
        await self.event_queue.put(
            AgentEvent(
                event_type="status",
                session_id=self.session_id,
                payload={
                    "status": "retrying",
                    "message": (
                        f"The model provider is unavailable. Retrying in {delay:.0f}s "
                        f"({waited / 60:.0f} of {limit / 60:.0f} minutes waited). Stop ends the turn."
                    ),
                    "discard_partial": True,
                },
            )
        )


def _judged_the_request(chunk: StreamChunk) -> bool:
    """Whether the model took the call: it sent output, or found the request too large."""
    return not chunk.error or chunk.finish_reason == CONTEXT_WINDOW_EXCEEDED


def _jittered(seconds: float) -> float:
    """``seconds``, more or less, so turns cut off together do not come back together."""
    return seconds * random.uniform(1 - _JITTER, 1 + _JITTER)


def _retry_after(err: Exception) -> float:
    return float(getattr(err, "retry_after", None) or 0.0)


def _passes(err: Exception) -> bool:
    """Whether waiting can help: an outage or a rate limit, not a refusal or a spent quota."""
    if isinstance(err, ModelExecutionError) and err.refusal is not None:
        return False
    return is_retryable_provider_error(err) and not is_quota_exhausted(err)


async def _wait(seconds: float, stopped: Callable[[], Awaitable[bool]] | None) -> bool:
    """Pause; False when a stop was asked meanwhile. A tool's time budget does not run."""
    slot = current_tool_slot.get()
    if slot is not None:
        async with slot.paused():
            return await _sleep(seconds, stopped)
    return await _sleep(seconds, stopped)


async def _sleep(seconds: float, stopped: Callable[[], Awaitable[bool]] | None) -> bool:
    if stopped is None:
        await _pause(seconds)
        return True
    while seconds > 0:
        step = min(seconds, _STOP_CHECK_SECONDS)
        await _pause(step)
        seconds -= step
        if await stopped():
            return False
    return True


class _Call[T]:
    """One step's model call, over the models that may answer it."""

    def __init__(
        self,
        gateway: LLMGatewayProtocol,
        request: ModelRequest,
        collector_factory: Callable[[], T],
        feed_chunk: Callable[[T, StreamChunk], Any],
        emitter: RetryNoticeEmitter,
        health: ProviderHealth,
    ) -> None:
        self.gateway = gateway
        self.request = request
        self.collector_factory = collector_factory
        self.feed_chunk = feed_chunk
        self.emitter = emitter
        self.health = health
        self.models = [request.model, *(request.fallback_models or [])]
        # What the person has to know when nothing answers: why the chosen model failed.
        self.errors: dict[str, Exception] = {}

    @property
    def error(self) -> Exception | None:
        return self.errors.get(self.request.model) or next(iter(self.errors.values()), None)

    def _forget_attempt(self) -> None:
        """The notice that follows discards what the failed attempt streamed: a fresh collector
        takes its place, so that a Stop during the pause does not bring that text back."""
        self.collector_factory()

    async def first_pass(self, delays: Sequence[float]) -> tuple[T, str] | None:
        order = self.health.order(self.models)
        for index, model in enumerate(order):
            # A model that failed earlier in the turn gets one attempt, not the whole series.
            quick = () if self.health.failed_before(model) else delays
            if (answer := await self.attempt(model, quick)) is not None:
                return answer
            if index + 1 < len(order):
                self._forget_attempt()
                await self.emitter.emit_fallback(model, order[index + 1], self.errors[model])
        return None

    async def attempt(self, model: str, delays: Sequence[float]) -> tuple[T, str] | None:
        """Call ``model``, retrying after each of ``delays``; ``None`` when it did not answer."""
        # One model per call: the gateway picks that provider's key and applies the data rules.
        # Retries are decided here alone: LiteLLM's own would multiply them.
        request = dataclasses.replace(self.request, model=model, max_retries=0)
        for attempt in range(1, len(delays) + 2):
            collector = self.collector_factory()
            taken = False
            silent = False
            stream = self.gateway.chat_stream(request)
            try:
                async for chunk in stream:
                    # Once output came, a stall is a stream cut mid-answer: retried as any other.
                    silent = silent or (chunk.finish_reason == SILENT_TIMEOUT and not taken)
                    taken = taken or _judged_the_request(chunk)
                    res = self.feed_chunk(collector, chunk)
                    if asyncio.iscoroutine(res):
                        await res
                self.health.answered(model)
                return collector, model
            except Exception as err:
                # A model that sent nothing was already given a long while, and each try is
                # billed: it is not asked again, the next model is.
                if silent:
                    self.health.failed(model)
                    self.errors[model] = err
                    return None
                retryable = is_retryable_provider_error(err)
                # A fail-over that cannot be used (no key, a data rule it cannot follow) is
                # skipped: what the person has to know is why the chosen model failed. Once it
                # took the call, its error is the caller's to act on (compact, ask to decide).
                if (model == self.request.model or taken) and not retryable:
                    raise
                self.errors[model] = err
                if not retryable:
                    return None
                asked = _retry_after(err)
                if attempt <= len(delays) and asked <= _LONGEST_QUICK_DELAY:
                    delay = max(_jittered(delays[attempt - 1]), asked)
                    self._forget_attempt()
                    await self.emitter.emit_retry(attempt, len(delays) + 1, delay, model, err)
                    await _pause(delay)
                    continue
                self.health.failed(model)
                return None
            finally:
                # Closed at once: the gateway books the call and frees its reserved money.
                if isinstance(stream, AsyncGenerator):
                    await stream.aclose()
        return None

    async def wait_out(
        self, limit: float, stopped: Callable[[], Awaitable[bool]] | None
    ) -> tuple[T, str] | None:
        """Pause and try every model once, again and again, until ``limit`` seconds passed."""
        started = _now()
        passes = 0
        while (err := self.error) is not None and _passes(err):
            left = limit - (_now() - started)
            if left <= 0:
                break
            delay = _jittered(_OUTAGE_DELAYS[min(passes, len(_OUTAGE_DELAYS) - 1)])
            delay = min(max(delay, _retry_after(err)), left)
            passes += 1
            self._forget_attempt()
            await self.emitter.emit_outage(delay, limit - left, limit)
            if not await _wait(delay, stopped):
                break
            for model in self.models:
                if (answer := await self.attempt(model, ())) is not None:
                    return answer
        return None


async def execute_stream_with_retry[T](
    gateway: LLMGatewayProtocol,
    request: ModelRequest,
    collector_factory: Callable[[], T],
    feed_chunk: Callable[[T, StreamChunk], Any],
    session_id: str,
    event_queue: asyncio.Queue[AgentEvent | None] | None = None,
    delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
    health: ProviderHealth | None = None,
    stopped: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[T, str]:
    """Execute streaming completion with transient error retries and model fallbacks.

    Returns:
        tuple[T, str]: The successfully populated collector and the model that succeeded.
    """
    call = _Call(
        gateway,
        request,
        collector_factory,
        feed_chunk,
        RetryNoticeEmitter(session_id, event_queue),
        health or ProviderHealth(),
    )
    answer = await call.first_pass(delays)
    if answer is None:
        answer = await call.wait_out(provider_wait_seconds(), stopped)
    if answer is not None:
        return answer
    if call.error is not None:
        raise call.error
    raise RuntimeError("No candidate models to execute")
