"""What tells this installation from another one that shares its Docker host."""

from __future__ import annotations

import hashlib
import logging
import os
import socket
from pathlib import Path
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

INSTALLATION_ENV = "MAJORDOME_INSTALLATION_ID"
_DATABASE = text(
    "SELECT system_identifier::text, (SELECT oid::text FROM pg_database "
    "WHERE datname = current_database()) FROM pg_control_system()"
)


async def installation_id(db_manager: Any, database_url: str | None) -> str:
    """The same on every replica and after every restart: the operator's own name for it, else the
    database's identity (two installations never share one), else the folder it runs from."""
    if configured := os.getenv(INSTALLATION_ENV, "").strip():
        return configured[:63]
    if db_manager is None:
        return _digest(socket.gethostname(), str(Path.cwd()))
    try:
        async with db_manager.session() as session:
            cluster, database = (await session.execute(_DATABASE)).one()
    except Exception as err:
        # Some hosted servers keep this from their users: where the database is will do.
        logger.debug("The database does not tell its identity: %s", err)
        return _digest((database_url or "").rpartition("@")[2].partition("?")[0])
    return _digest(cluster, database)


def _digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
