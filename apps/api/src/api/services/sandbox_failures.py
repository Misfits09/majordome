"""Counts the sandboxes that could not be prepared, whichever driver runs them."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable

from api.services.metrics import record_sandbox_failure

# What a turn needs before its first command. A command that fails is the agent's business.
_OPERATIONS = ("ensure_workspace", "start_sandbox")


def count_failures[Driver](driver: Driver) -> Driver:
    """The same driver, whose failures to prepare a sandbox show in ``/metrics``."""
    for operation in _OPERATIONS:
        setattr(driver, operation, _counted(operation, getattr(driver, operation)))
    return driver


def _counted[**P, R](
    operation: str, method: Callable[P, Awaitable[R]]
) -> Callable[P, Awaitable[R]]:
    @functools.wraps(method)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await method(*args, **kwargs)
        except Exception as err:
            # Starting a sandbox prepares it first: one failure, not two.
            if not getattr(err, "_counted", False):
                record_sandbox_failure(operation, err)
                err._counted = True  # type: ignore[attr-defined]
            raise

    return wrapper
