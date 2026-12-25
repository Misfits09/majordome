#!/usr/bin/env python3
"""Seal every stored secret again after a change of ``ENCRYPTION_MASTER_KEY``.

Run it where the API runs (``kubectl exec`` or ``docker compose exec`` on the backend), once the
API has been restarted with the new key in ``ENCRYPTION_MASTER_KEY`` and the old one in
``ENCRYPTION_PREVIOUS_KEYS``: it reads the same environment, so no key appears on a command line.

    python scripts/rotate_master_key.py           # count, write nothing
    python scripts/rotate_master_key.py --apply   # seal again

It works in small committed batches: after an interruption, run it again. Exit codes: 0 when every
value opens (with ``--apply``: with the new key alone), 1 when some values open with no configured
key (they are listed and left untouched), 2 when it cannot run.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

# `specifications` is a folder of the repository (and of the image), not an installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.db.maintenance import maintenance_problem
from api.db.session import DatabaseSessionManager
from api.services.resealing import reseal
from config_engine.crypto import CredentialCipher


async def rotate(database_url: str, *, apply: bool) -> int:
    cipher = CredentialCipher()
    if apply and cipher.seals_with_published_key:
        print(
            "Nothing was written: ENCRYPTION_MASTER_KEY is a key published in the source, and "
            "sealing with it would expose what another key protects. Set a key of your own.",
            file=sys.stderr,
        )
        return 2
    owner_db = DatabaseSessionManager(database_url, maintenance=True)
    try:
        async with owner_db.session() as session:
            problem = await maintenance_problem(session)
        if problem:
            print(problem, file=sys.stderr)
            return 2
        report = await reseal(owner_db, cipher, apply=apply)
    finally:
        await owner_db.close()
    print(f"values read: {report.scanned}")
    print(f"values {'sealed again' if apply else 'to seal again (dry run)'}: {report.resealed}")
    if report.unreadable:
        print(f"values that no configured key opens, left as they are: {len(report.unreadable)}")
        for where in report.unreadable:
            print(f"  - {where}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--apply", action="store_true", help="write (the default only counts)")
    args = parser.parse_args(argv)
    database_url = os.getenv("ADMIN_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not database_url or not os.getenv("ENCRYPTION_MASTER_KEY"):
        print("Set ADMIN_DATABASE_URL and ENCRYPTION_MASTER_KEY.", file=sys.stderr)
        return 2
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return asyncio.run(rotate(database_url, apply=args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
