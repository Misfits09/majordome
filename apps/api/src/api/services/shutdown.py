"""Whether this process is on its way out, for work that must not look like it finished.

A turn cancelled because the pod is being replaced is not a turn the user stopped: if it was
waiting on a question, the question and the interrupted turn are kept so the person can still
answer after the restart.

Likewise a turn stopped because another process took its session over.
"""

from __future__ import annotations

import asyncio
import weakref

DRAIN_CHECK_SECONDS = 1.0

_shutting_down = False
# The tasks cancelled because this process lost their session to another one.
_taken_over: weakref.WeakSet[asyncio.Task[object]] = weakref.WeakSet()


def mark_taken_over(task: asyncio.Task[object]) -> None:
    _taken_over.add(task)


def was_taken_over(task: asyncio.Task[object] | None = None) -> bool:
    """Whether ``task`` (else the running one) is stopped because another process has its session."""
    task = task or asyncio.current_task()
    return task is not None and task in _taken_over


def begin_shutdown() -> None:
    global _shutting_down
    _shutting_down = True


def is_draining() -> bool:
    """Whether this process should take no new work: it is about to stop, and what it began now
    would be cut off. Draining (``POST /v1/drain``) and shutting down are one decision."""
    return _shutting_down


def is_shutting_down() -> bool:
    return _shutting_down


async def until_draining() -> None:
    # Polled: one process may serve several event loops in turn, which an event would bind to one.
    while not is_draining():  # noqa: ASYNC110
        await asyncio.sleep(DRAIN_CHECK_SECONDS)


def begin_serving() -> None:
    """A process that starts (again, in one interpreter: the tests) takes work."""
    reset_for_tests()


def reset_for_tests() -> None:
    global _shutting_down
    _shutting_down = False
