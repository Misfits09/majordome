"""Applying migrations to a database that the previous release is still serving from."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

logger = logging.getLogger(__name__)

# Arbitrary application-wide key; two replicas migrating at once queue on it instead of racing DDL.
MIGRATION_LOCK_KEY = 727_274_001

LOCK_TIMEOUT_ENV = "MAJORDOME_MIGRATION_LOCK_TIMEOUT_SECONDS"
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
ATTEMPTS = 30
PAUSE_SECONDS = 3.0
# lock_not_available, and deadlock_detected (a migration and a turn that lock two tables each).
_BUSY = frozenset({"55P03", "40P01"})


def _lock_timeout_ms() -> int:
    raw = os.getenv(LOCK_TIMEOUT_ENV, "").strip()
    try:
        return max(0, int(float(raw) * 1000)) if raw else int(DEFAULT_LOCK_TIMEOUT_SECONDS * 1000)
    except (ValueError, OverflowError):
        logger.warning(
            "%s=%r is not a number; using %g.", LOCK_TIMEOUT_ENV, raw, DEFAULT_LOCK_TIMEOUT_SECONDS
        )
        return int(DEFAULT_LOCK_TIMEOUT_SECONDS * 1000)


@contextmanager
def one_migration_at_a_time(connection: Connection) -> Iterator[None]:
    """Asked again and again rather than waited for: an index built beside the application waits for
    every statement that began before it, and one waiting here would wait for that build."""
    asked = text(f"SELECT pg_try_advisory_lock({MIGRATION_LOCK_KEY})")
    while True:
        taken = connection.scalar(asked)
        connection.commit()
        if taken:
            break
        time.sleep(0.5)
    try:
        yield
    finally:
        connection.rollback()
        connection.execute(text(f"SELECT pg_advisory_unlock({MIGRATION_LOCK_KEY})"))
        connection.commit()


def giving_way(connection: Connection, run: Callable[[], None]) -> None:
    """Call ``run`` again while a table it changes is in use, leaving the table free in between.

    A change of a table waits for the statements that read it, and every later statement on that
    table queues behind it. ``run`` commits each migration, so a new call goes on from there.
    """
    for attempt in range(1, ATTEMPTS + 1):
        set_lock_timeout(connection, _lock_timeout_ms())
        connection.commit()
        try:
            run()
            return
        except DBAPIError as err:
            if getattr(err.orig, "sqlstate", None) not in _BUSY or attempt == ATTEMPTS:
                raise
            connection.rollback()
            logger.warning(
                "A table to migrate is in use; trying again in %g s (%d/%d).",
                PAUSE_SECONDS,
                attempt,
                ATTEMPTS,
            )
            time.sleep(PAUSE_SECONDS)


def set_lock_timeout(connection: Connection, milliseconds: int) -> None:
    """For the connection, not the transaction: each migration has its own."""
    connection.execute(
        text("SELECT set_config('lock_timeout', :value, false)"), {"value": str(milliseconds)}
    )


@contextmanager
def waiting_for_locks(connection: Connection) -> Iterator[None]:
    """For statements nothing queues behind, such as an index built concurrently."""
    before = connection.scalar(text("SELECT setting FROM pg_settings WHERE name = 'lock_timeout'"))
    set_lock_timeout(connection, 0)
    yield
    set_lock_timeout(connection, int(before or 0))
