"""Which idle sandboxes the reaper may purge: only those whose session is known to be gone."""

from __future__ import annotations

import logging

from specifications.interfaces.sandbox import SessionLivenessCheck

logger = logging.getLogger(__name__)


async def without_live(
    idle: dict[str, float], is_live: SessionLivenessCheck | None
) -> dict[str, float]:
    """``idle`` without the sessions that exist; empty when that cannot be known."""
    if is_live is None or not idle:
        return idle
    try:
        live = await is_live(list(idle))
    except Exception:
        logger.exception("Could not check which sessions still exist: no workspace is purged")
        return {}
    return {session_id: since for session_id, since in idle.items() if session_id not in live}
