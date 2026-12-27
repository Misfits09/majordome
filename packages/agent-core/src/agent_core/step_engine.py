"""What an agent loop does with a model's reply, whichever loop asked: the turn's or a subagent's.

A step is one model call and what its reply asks for. The engine makes the call again when the
request does not fit the window, tells the kinds of reply apart (calls to run, an answer, nothing,
calls written as text, calls cut off) and asks again for one that is no use, a few times in a row
before the loop ends saying why. How a loop asks, runs calls, takes an answer and ends is its own
(``StepLoop``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from agent_core.context import OBSERVED_WINDOW_RATIO
from agent_core.leaked_calls import (
    LEAK_GIVE_UP,
    LEAK_NOTICE,
    MAX_LEAK_RETRIES,
    contains_leaked_calls,
    strip_leaked_calls,
)
from agent_core.model_reply import ModelReply
from agent_core.truncation import (
    MAX_CUT_RETRIES,
    MAX_EMPTY_RETRIES,
    cut_calls_give_up,
    empty_reply_notice,
    split_truncated,
    truncation_notice,
)
from specifications.interfaces.llm import ContextWindowExceededError

logger = logging.getLogger(__name__)


@dataclass
class ReplyRetries:
    """How many replies in a row were no use, by kind."""

    empty: int = 0
    leaked: int = 0
    cut: int = 0


class Ask(Protocol):
    """Makes one request, on a conversation compacted first when asked."""

    def __call__(self, *, force_compaction: bool) -> Awaitable[ModelReply]: ...


class StepLoop(Protocol):
    """What a loop supplies. A method that returns a bool says whether the loop is over."""

    @property
    def model(self) -> str: ...

    @property
    def label(self) -> str:
        """Which loop it is, in the logs."""
        ...

    async def ask(self, *, force_compaction: bool) -> ModelReply: ...

    def estimated_tokens(self) -> int:
        """The size of the request as the platform counts it."""
        ...

    def window_refused(self, refused_at: int, observed_window: int) -> None:
        """A provider refused a request of about ``refused_at`` tokens: keep below the window."""
        ...

    def tell(self, notice: str) -> None:
        """Say something to the model with the next request, after all that came before it."""
        ...

    def steps_left(self) -> int | None:
        """The steps after this one; ``None`` without a limit."""
        ...

    async def run_calls(self, reply: ModelReply) -> bool: ...

    async def take_answer(self, reply: ModelReply) -> bool: ...

    def answer_stands(self) -> bool:
        """Whether it has its answer already, so an empty reply only ends it."""
        ...

    def why_empty(self, finish_reason: str | None) -> str:
        """What it says when the model keeps replying nothing."""
        ...

    async def give_up(self, said: str, explanation: str) -> bool:
        """End on the platform's account of why it stops, after what the last reply said."""
        ...


class StepEngine:
    """The steps of one loop."""

    def __init__(self, loop: StepLoop) -> None:
        self._loop = loop
        self.retries = ReplyRetries()

    async def reply(self) -> ModelReply:
        """The model's reply to the loop's next request."""
        return await self.within_window(self._loop.ask)

    async def within_window(self, ask: Ask) -> ModelReply:
        """``ask``, once more on a compacted conversation when the request did not fit: the
        platform's estimate was short of the provider's count."""
        try:
            return await ask(force_compaction=False)
        except ContextWindowExceededError:
            refused_at = self._loop.estimated_tokens()
            logger.warning(
                "Context window exceeded in %s at about %d tokens; compacting",
                self._loop.label,
                refused_at,
            )
            self._loop.window_refused(refused_at, int(refused_at * OBSERVED_WINDOW_RATIO))
        return await ask(force_compaction=True)

    async def act_on(self, reply: ModelReply) -> bool:
        """Do what a reply asks for; True once the loop is over."""
        calls, cut = split_truncated(reply.tool_calls, reply.finish_reason)
        if cut:
            logger.warning("A reply in %s was cut off at the token limit", self._loop.label)
            if not calls:
                return await self._redo_cut_calls(cut)
            self._loop.tell(truncation_notice(cut))
        self.retries.cut = 0
        leaked = contains_leaked_calls(reply.text)
        if calls:
            self.retries.empty = self.retries.leaked = 0
            # Beside real calls, call markup in the text is a provider's leftover, not something
            # the model said: kept, it showed as a step's intent and reached the answer.
            text = strip_leaked_calls(reply.text) if leaked else reply.text
            return await self._loop.run_calls(replace(reply, text=text, tool_calls=calls))
        if leaked:
            return await self._redo_leaked_calls(reply.text)
        if not reply.text.strip():
            return await self._ask_past_empty(reply.finish_reason)
        return await self._loop.take_answer(replace(reply, tool_calls=calls))

    async def _redo_cut_calls(self, cut: list[dict[str, Any]]) -> bool:
        """Every call of the reply was cut off: say how to do it, or after a few times stop."""
        if self.retries.cut >= MAX_CUT_RETRIES:
            return await self._loop.give_up("", cut_calls_give_up(cut))
        self._loop.tell(truncation_notice(cut, again=self.retries.cut))
        self.retries.cut += 1
        return False

    async def _redo_leaked_calls(self, text: str) -> bool:
        """The model wrote tool calls as text: ask for a real call, or say so and stop.

        The markup is kept out of the conversation, so it neither confuses the next request nor
        reaches a person as an answer.
        """
        if self.retries.leaked >= MAX_LEAK_RETRIES:
            return await self._loop.give_up(strip_leaked_calls(text), LEAK_GIVE_UP)
        self.retries.leaked += 1
        logger.warning(
            "Model %s wrote tool calls as text in %s (retry %d)",
            self._loop.model,
            self._loop.label,
            self.retries.leaked,
        )
        self._loop.tell(LEAK_NOTICE)
        return False

    async def _ask_past_empty(self, finish_reason: str | None) -> bool:
        """No text and no tool call: tell the model and continue, or explain and stop. The empty
        reply is not kept in the conversation."""
        if self._loop.answer_stands():
            return True
        if self.retries.empty >= MAX_EMPTY_RETRIES:
            return await self._loop.give_up("", self._loop.why_empty(finish_reason))
        self.retries.empty += 1
        logger.warning(
            "Model %s returned an empty reply in %s (finish_reason=%s, retry %d)",
            self._loop.model,
            self._loop.label,
            finish_reason,
            self.retries.empty,
        )
        self._loop.tell(empty_reply_notice(finish_reason, remaining_steps=self._loop.steps_left()))
        return False
