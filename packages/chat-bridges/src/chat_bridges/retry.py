"""Calls to a chat platform that survive a rate limit or a brief failure of the platform."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

ATTEMPTS = 4
MAX_WAIT_SECONDS = 60.0
_RETRIED_STATUSES = frozenset({429, 500, 502, 503, 504})
_sleep = asyncio.sleep


async def send(request: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
    """``request``'s response, asked again while the platform says to wait or has failed, at most
    ``ATTEMPTS`` times; the last response is returned whatever it says.

    Only what certainly did not arrive (no connection) or what the platform refused is sent
    again: after a read timeout the message may well have been posted.
    """
    for attempt in range(1, ATTEMPTS):
        backoff = float(2 ** (attempt - 1))
        try:
            response = await request()
        except (httpx.ConnectError, httpx.ConnectTimeout) as err:
            logger.info("Chat platform unreachable (%s); trying again", type(err).__name__)
            await _sleep(backoff)
            continue
        if response.status_code not in _RETRIED_STATUSES:
            return response
        await _sleep(min(_asked_wait(response) or backoff, MAX_WAIT_SECONDS))
    return await request()


def _asked_wait(response: httpx.Response) -> float | None:
    """The seconds the platform asks to wait: ``Retry-After``, Discord's ``retry_after`` in the
    body, or Mattermost's ``X-Ratelimit-Reset``."""
    values = [response.headers.get("retry-after")]
    if response.status_code == 429:
        try:
            body = response.json()
        except ValueError:
            body = None
        values.append(body.get("retry_after") if isinstance(body, dict) else None)
        values.append(response.headers.get("x-ratelimit-reset"))
    for value in values:
        if value is None:
            continue
        try:
            return max(float(value), 0.0)
        except ValueError:
            continue  # A date: the backoff does.
    return None
