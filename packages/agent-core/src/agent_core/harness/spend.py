"""The organization's spend limits, held around a harness turn's API-key calls.

The CLI calls the provider itself, so the platform cannot reserve each call before it is made.
It reserves the next step's likely cost instead: before the turn, and again after each step the
CLI reports, when the real cost of the step just made is settled on the limit's counters.
"""

from __future__ import annotations

from llm_gateway.pricing import estimate_cost_usd

from specifications.interfaces.llm import (
    BudgetExceededError,
    BudgetGuardProtocol,
    ModelScope,
    Reservation,
)

# The first call's likely size: the CLI's own system prompt and tool definitions come on top
# of what the platform sends.
CLI_PROMPT_TOKENS = 15_000
FIRST_REPLY_TOKENS = 4_096
CHARS_PER_TOKEN = 4


def first_step_estimate(model: str, sent_chars: int) -> float:
    return estimate_cost_usd(
        model, CLI_PROMPT_TOKENS + sent_chars // CHARS_PER_TOKEN, FIRST_REPLY_TOKENS, 0, 0
    )


class HarnessSpend:
    """One harness turn's reservation on the limits that apply to it."""

    def __init__(self, guard: BudgetGuardProtocol, scope: ModelScope, key_source: str) -> None:
        self._guard = guard
        self._scope = scope
        self._key_source = key_source
        self._held: Reservation | None = None
        self._limited = False

    async def reserve(self, estimate_usd: float) -> None:
        """Set ``estimate_usd`` aside; ``BudgetExceededError`` when a limit has no room."""
        self._held = await self._guard.reserve(
            self._scope, estimate_usd=estimate_usd, key_source=self._key_source
        )
        self._limited = self._limited or self._held is not None

    async def step(self, cost_usd: float) -> BudgetExceededError | None:
        """Count a step the CLI made; the refusal when a limit has no room for another."""
        if not self._limited:
            return None
        await self._count(cost_usd)
        try:
            await self.reserve(cost_usd)
        except BudgetExceededError as err:
            return err
        return None

    async def _count(self, cost_usd: float) -> None:
        # A step can outlast the sweeper's patience (a long command, an approval), and
        # settling a released reservation counts nothing: the cost goes on one taken now.
        held, self._held = self._held, None
        try:
            fresh = await self._guard.reserve(
                self._scope, estimate_usd=0.0, key_source=self._key_source
            )
        except BudgetExceededError:
            fresh = None  # already over: only the held one can still take the cost
        if held is not None:
            await self._guard.settle(held, actual_usd=cost_usd if fresh is None else 0.0)
        if fresh is not None:
            await self._guard.settle(fresh, actual_usd=cost_usd)

    async def close(self) -> None:
        """Give back what is held for a step never made."""
        held, self._held = self._held, None
        if held is not None:
            await self._guard.settle(held, actual_usd=0.0)
