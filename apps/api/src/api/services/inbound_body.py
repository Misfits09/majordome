"""Reading what an unauthenticated caller sends, without holding more of it than is allowed.

A signature is checked over the whole body, so it is read before the caller is known: the limit
is applied while it arrives, not once it is all in memory.
"""

from __future__ import annotations

from fastapi import HTTPException, Request

# GitHub sends no webhook over 25 MB; the other forges and trackers stay far under it.
MAX_FORGE_WEBHOOK_BYTES = 25 * 1024 * 1024


def _too_large(limit: int) -> HTTPException:
    return HTTPException(status_code=413, detail=f"The body is over {limit // 1000:,} KB.")


async def bounded_body(request: Request, limit: int) -> bytes:
    """The request's body, or ``413`` as soon as it is over ``limit`` bytes."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _too_large(limit)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise _too_large(limit)
    return bytes(body)
