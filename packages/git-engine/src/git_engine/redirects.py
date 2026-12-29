"""GitHub answers a renamed or transferred repository's old name with a redirect. It is
followed on the same server only: the request carries what is being published."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypedDict

import httpx


async def _same_server(response: httpx.Response) -> None:
    if not response.has_redirect_location:
        return
    target = response.url.join(response.headers["location"])
    if (target.scheme, target.netloc) != (response.url.scheme, response.url.netloc):
        raise httpx.TooManyRedirects(
            "The redirect leaves the server, so it was not followed.", request=response.request
        )


class _FollowRenames(TypedDict):
    follow_redirects: bool
    event_hooks: dict[str, list[Callable[[httpx.Response], Awaitable[None]]]]


def follow_renames() -> _FollowRenames:
    """``httpx.AsyncClient`` options that follow a repository's rename."""
    return {"follow_redirects": True, "event_hooks": {"response": [_same_server]}}
