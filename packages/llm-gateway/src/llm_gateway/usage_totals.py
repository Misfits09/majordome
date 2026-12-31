"""What this process spent on each model since it started, for ``/metrics``.

Only running sums are kept, for a bounded number of models: each call is stored in the usage
ledger of the database, and a list of them here would grow until the next restart.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, get_args

TokenKind = Literal["prompt", "completion", "cache_read", "cache_creation"]
TOKEN_KINDS: tuple[TokenKind, ...] = get_args(TokenKind)

FailureReason = Literal[
    "credentials", "not_found", "rate_limit", "timeout", "context_window", "refused",
    "incomplete", "unavailable",
]  # fmt: skip
# The deployment's key, or one that a member, an agent or an organization entered.
KeyOwner = Literal["platform", "own"]

MAX_MODELS = 50
OTHER_MODELS = "other"


@dataclass
class ModelTotals:
    tokens: dict[TokenKind, int] = field(default_factory=lambda: dict.fromkeys(TOKEN_KINDS, 0))
    cost_usd: float = 0.0


class UsageTotals:
    """Running sums per model; models past the first ``MAX_MODELS`` share one entry."""

    def __init__(self) -> None:
        self._models: dict[str, ModelTotals] = {}
        self._failures: dict[tuple[str, FailureReason, KeyOwner], int] = {}

    @property
    def models(self) -> Mapping[str, ModelTotals]:
        return self._models

    @property
    def failures(self) -> Mapping[tuple[str, FailureReason, KeyOwner], int]:
        """Failed calls per model, reason and owner of the key; each try counts."""
        return self._failures

    def add_failure(self, model: str, reason: FailureReason, key: KeyOwner) -> None:
        known = {failed for failed, _, _ in self._failures}
        if model not in known and len(known) >= MAX_MODELS:
            model = OTHER_MODELS
        self._failures[model, reason, key] = self._failures.get((model, reason, key), 0) + 1

    def add(
        self,
        model: str,
        *,
        prompt: int,
        completion: int,
        cache_read: int = 0,
        cache_creation: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        if model not in self._models and len(self._models) >= MAX_MODELS:
            model = OTHER_MODELS
        totals = self._models.setdefault(model, ModelTotals())
        totals.tokens["prompt"] += prompt
        totals.tokens["completion"] += completion
        totals.tokens["cache_read"] += cache_read
        totals.tokens["cache_creation"] += cache_creation
        totals.cost_usd += cost_usd
