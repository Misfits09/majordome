"""How the application's connection pools to PostgreSQL behave."""

from __future__ import annotations

import logging
import os
from typing import Any

from sqlalchemy import make_url

logger = logging.getLogger(__name__)

POOL_SIZE_ENV = "MAJORDOME_DB_POOL_SIZE"
MAX_OVERFLOW_ENV = "MAJORDOME_DB_MAX_OVERFLOW"
COMMAND_TIMEOUT_ENV = "MAJORDOME_DB_COMMAND_TIMEOUT_SECONDS"
DEFAULT_POOL_SIZE = 5
DEFAULT_MAX_OVERFLOW = 10
DEFAULT_COMMAND_TIMEOUT_SECONDS = 120
# A maintenance statement may read or delete the rows of every organization.
MAINTENANCE_TIMEOUT_FACTOR = 10


def _whole_number(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("%s=%r is not a whole number; using %d.", name, raw, default)
        return default


def engine_options(db_url: str, *, maintenance: bool = False) -> dict[str, Any]:
    """Arguments of ``create_async_engine`` for a PostgreSQL URL; none for another database."""
    url = make_url(db_url)
    if url.get_backend_name() != "postgresql":
        return {}
    options: dict[str, Any] = {
        # A failover closes the pooled connections: without the check, the next request of each
        # one fails, and it may be the one that stores an answer.
        "pool_pre_ping": True,
        "pool_size": _whole_number(POOL_SIZE_ENV, DEFAULT_POOL_SIZE, 1),
        "max_overflow": _whole_number(MAX_OVERFLOW_ENV, DEFAULT_MAX_OVERFLOW, 0),
    }
    seconds = _whole_number(COMMAND_TIMEOUT_ENV, DEFAULT_COMMAND_TIMEOUT_SECONDS, 0)
    if seconds and "command_timeout" not in url.query:
        # A server that stops answering without closing the connection would hold it for ever.
        factor = MAINTENANCE_TIMEOUT_FACTOR if maintenance else 1
        options["connect_args"] = {"command_timeout": seconds * factor}
    return options
