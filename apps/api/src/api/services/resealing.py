"""Re-sealing stored secrets under the current ``ENCRYPTION_MASTER_KEY``.

One pass serves both occasions: start-up moves what releases up to 0.18 sealed with another key,
and ``scripts/rotate_master_key.py`` also moves what a rotation retired. It covers every column
declared in ``api.db.sealed``. Rows are locked and committed a batch at a time, and a value that is
already current is left alone, so it can be interrupted, repeated, or run by several replicas.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from config_engine.crypto import CredentialCipher, KeyOrigin
from config_engine.exceptions import CredentialDecryptionError
from sqlalchemy import Column, Table, select, tuple_

from api.db.models import Base
from api.db.sealed import rewrite_of, sealed_columns
from api.db.session import DatabaseSessionManager

logger = logging.getLogger(__name__)

BATCH_ROWS = 100
RESEAL_AT_START_ENV = "MAJORDOME_RESEAL_AT_START"
_LISTED = 20


@dataclass
class ResealReport:
    """``unreadable`` names each column and row whose value no configured key opens."""

    scanned: int = 0
    resealed: int = 0
    unreadable: list[str] = field(default_factory=list)


async def reseal(
    owner_db: DatabaseSessionManager,
    cipher: CredentialCipher,
    origins: tuple[KeyOrigin, ...] = ("previous", "legacy"),
    *,
    apply: bool = True,
) -> ResealReport:
    """Seal again, with the current key, every stored value that a key of ``origins`` opens.

    A value that nothing opens is kept as it is and reported: the key it needs may come back.
    """
    report = ResealReport()
    for table, columns in sealed_columns(Base.metadata).items():
        after: tuple[Any, ...] | None = None
        while True:
            after = await _reseal_batch(
                owner_db, table, columns, after, _Resealer(cipher, origins, report), apply
            )
            if after is None:
                break
    return report


class _Resealer:
    """Rewrites one column of one row at a time, keeping count."""

    def __init__(
        self, cipher: CredentialCipher, origins: tuple[KeyOrigin, ...], report: ResealReport
    ) -> None:
        self._cipher = cipher
        self._origins = origins
        self._report = report

    def changed(self, column: Column[Any], value: Any, where: str) -> Any:
        """The column's new value, or ``None`` when it stays as it is."""
        before = self._report.resealed

        def again(sealed: str) -> str:
            self._report.scanned += 1
            try:
                origin, plain = self._cipher.open(sealed)
            except CredentialDecryptionError:
                self._report.unreadable.append(where)
                return sealed
            if origin not in self._origins:
                return sealed
            self._report.resealed += 1
            return self._cipher.encrypt(plain)

        try:
            rewritten = rewrite_of(column)(value, again)
        except (AttributeError, TypeError):  # not the shape the column should have
            self._report.resealed = before
            self._report.unreadable.append(where)
            return None
        return rewritten if self._report.resealed > before else None


async def _reseal_batch(
    owner_db: DatabaseSessionManager,
    table: Table,
    columns: list[Column[Any]],
    after: tuple[Any, ...] | None,
    resealer: _Resealer,
    apply: bool,
) -> tuple[Any, ...] | None:
    """Handle the rows that follow ``after``; the last one's key, or ``None`` at the end."""
    primary = list(table.primary_key.columns)
    query = select(*primary, *columns).order_by(*primary).limit(BATCH_ROWS)
    if after is not None:
        query = query.where(tuple_(*primary) > tuple_(*after))
    if apply:
        # The application rewrites these JSON columns whole: without the lock one of the two
        # writes would be lost.
        query = query.with_for_update()
    last: tuple[Any, ...] | None = None
    async with owner_db.session() as session:
        for row in (await session.execute(query)).all():
            last = tuple(row[: len(primary)])
            where = "/".join(str(part) for part in last)
            values = {
                column.name: rewritten
                for column, value in zip(columns, row[len(primary) :], strict=True)
                if (rewritten := resealer.changed(column, value, f"{column} of {where}"))
                is not None
            }
            if values and apply:
                matches = (column == part for column, part in zip(primary, last, strict=True))
                await session.execute(table.update().where(*matches).values(**values))
    return last


def _warn_published_key() -> None:
    logger.warning(
        "ENCRYPTION_MASTER_KEY is not set to a key of your own: stored secrets are sealed with a "
        "key that anyone can read in the source."
    )
    if os.getenv("CREDENTIALS_ENCRYPTION_KEY"):
        logger.warning(
            "CREDENTIALS_ENCRYPTION_KEY only opens what it sealed, and members' new tokens are "
            "not sealed with it: set ENCRYPTION_MASTER_KEY (the same value will do)."
        )


async def reseal_at_start(owner_db: DatabaseSessionManager) -> None:
    """Move what earlier releases sealed with another key than the master key. Never stops the
    start: every value stays readable where it is."""
    cipher = CredentialCipher()
    if cipher.seals_with_published_key:
        # Nothing is moved: it would take a value from under a private key to a public one.
        _warn_published_key()
        return
    if os.getenv(RESEAL_AT_START_ENV, "true").strip().lower() in ("0", "false", "no"):
        return
    try:
        report = await reseal(owner_db, cipher, ("legacy",))
    except Exception:
        logger.exception("Stored secrets could not be sealed again; the next start tries again")
        return
    if report.resealed:
        logger.info("Sealed %d stored secrets with ENCRYPTION_MASTER_KEY", report.resealed)
    if report.unreadable:
        shown = ", ".join(report.unreadable[:_LISTED])
        logger.warning(
            "%d stored secrets open with no configured key and were kept as they are "
            "(is a retired key missing from ENCRYPTION_PREVIOUS_KEYS?): %s%s",
            len(report.unreadable),
            shown,
            "" if len(report.unreadable) <= _LISTED else ", ...",
        )
