#!/usr/bin/env python3
"""Rehearse disaster recovery on a PostgreSQL server where you are a superuser.

    uv run python scripts/dr_drill.py --admin-url postgresql://postgres:<password>@<host>:5432

1. **Backup and restore**, with the commands of the documentation: a scratch database at the
   current schema with one organization, session and stored secret is dumped, restored into a second
   one, and made ready for the API by ``scripts/finish_restore.py``, which checks it as the API's
   role.
2. **Reversible migrations**: a third one goes up to the current schema, back to an empty database
   one migration at a time, and up again.

Every database and role has a name of its own per run, is refused if it exists, and is dropped at
the end (``--keep`` leaves them); nothing else on the server is touched. Needs ``psql``,
``pg_dump`` and ``pg_restore``.
"""

from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
ORG = "drill_org"


class Server:
    """The server under test. Remembers what the drill created: only that is ever dropped."""

    def __init__(self, admin_url: str) -> None:
        parts = urlsplit(admin_url)
        if not parts.hostname or not parts.username:
            raise SystemExit(
                "--admin-url needs a host and a user: postgresql://user:pass@host:5432"
            )
        self.address = f"{parts.hostname}:{parts.port or 5432}"
        self.owner = parts.username
        self._owner_login = parts.netloc.rsplit("@", 1)[0]
        # In the environment, never on a command line another user of the machine can list.
        self.env = os.environ | {
            "PGHOST": parts.hostname,
            "PGPORT": str(parts.port or 5432),
            "PGUSER": unquote(parts.username),
            "PGPASSWORD": unquote(parts.password or ""),
        }
        run = secrets.token_hex(4)
        self.prefix = f"majordome_drill_{run}"
        self.api_role = f"{self.prefix}_api"
        self.api_password = secrets.token_hex(16)
        self._databases: list[str] = []
        self._has_role = False

    def run(self, command: list[str], *, typed: str | None = None, **env: str) -> str:
        done = subprocess.run(
            command, cwd=REPO_ROOT, env=self.env | env, input=typed, capture_output=True, text=True
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"{command[0]} failed:\n{done.stdout[-2000:]}\n{done.stderr[-4000:]}"
            )
        return done.stdout.strip()

    def sql(self, statement: str, database: str = "postgres") -> str:
        command = ["psql", "-qtA", "-v", "ON_ERROR_STOP=1", "-d", database, "-f", "-"]
        return self.run(command, typed=statement)

    def create_database(self, purpose: str) -> str:
        name = f"{self.prefix}_{purpose}"
        self.sql(f'CREATE DATABASE "{name}"')
        self._databases.append(name)
        return name

    def create_api_role(self) -> None:
        self.sql(f"CREATE ROLE {self.api_role} LOGIN PASSWORD '{self.api_password}'")
        self._has_role = True

    def clean_up(self) -> None:
        for name in self._databases:
            self.sql(f'DROP DATABASE "{name}" WITH (FORCE)')
        if self._has_role:
            self.sql(f"DROP ROLE {self.api_role}")

    def owner_url(self, database: str) -> str:
        return f"postgresql+asyncpg://{self._owner_login}@{self.address}/{database}"

    def api_url(self, database: str) -> str:
        login = f"{self.api_role}:{self.api_password}"
        return f"postgresql+asyncpg://{login}@{self.address}/{database}"

    def alembic(self, database: str, *arguments: str) -> str:
        return self.run(
            [sys.executable, "-m", "alembic", *arguments], DATABASE_URL=self.owner_url(database)
        )

    def major_version(self) -> int:
        return int(self.sql("SHOW server_version_num")) // 10000


def _timed(label: str, started: float) -> None:
    print(f"  [{(time.perf_counter() - started) * 1000:8.1f} ms] {label}")


def _seed(server: Server, database: str, master_key: str) -> None:
    sys.path[:0] = [str(REPO_ROOT)]
    from config_engine.crypto import CredentialCipher

    sealed = CredentialCipher(master_key).encrypt("an invented secret")
    server.sql(
        f"""
        INSERT INTO organizations (id, name, slug, settings, created_at)
             VALUES ('{ORG}', 'Drill', 'drill', '{{}}', 0);
        INSERT INTO users (id, org_id, email, name, role, settings, created_at)
             VALUES ('drill_user', '{ORG}', 'drill@example.com', 'Drill', 'member', '{{}}', 0);
        INSERT INTO sessions (id, org_id, user_id, title, source, sandbox_status,
                              conversation_history, metadata_json, is_pinned, is_archived,
                              is_processing, created_at, updated_at)
             VALUES ('drill_session', '{ORG}', 'drill_user', 'Drill', 'web', 'non_existent',
                     '[]', '{{}}', false, false, false, 0, 0);
        INSERT INTO webhook_secrets (org_id, encrypted_secret, fingerprint, created_at)
             VALUES ('{ORG}', '{sealed}', 'drill', 0);
        """,
        database,
    )


def _is_plain(server: Server) -> bool:
    """Whether the client is newer than the server, and so writes what that one refuses."""
    client = int(server.run(["pg_dump", "--version"]).split()[2].split(".")[0])
    return client > server.major_version()


def dump(server: Server, source: str, folder: Path) -> Path:
    """The documented command, or plain SQL that :func:`restore` can edit."""
    file = folder / "majordome.dump"
    started = time.perf_counter()
    options = ["--no-owner", "--no-privileges"] if _is_plain(server) else ["--format=custom"]
    server.run(["pg_dump", "-d", source, *options, f"--file={file}"])
    _timed(f"backup, {file.stat().st_size} bytes", started)
    return file


def restore(server: Server, file: Path, restored: str) -> None:
    """The documented commands, into a database that has the ``vector`` extension already.

    The dump's own lines about it are left out: only a superuser may run them. So is, in plain SQL,
    the ``SET transaction_timeout`` of ``pg_dump`` 17 and later, which an older server refuses.
    """
    started = time.perf_counter()
    if _is_plain(server):
        unwanted = ("SET transaction_timeout", "CREATE EXTENSION", "COMMENT ON EXTENSION")
        lines = file.read_text(encoding="utf-8").splitlines(keepends=True)
        kept = file.with_suffix(".sql")
        kept.write_text("".join(x for x in lines if not x.startswith(unwanted)), encoding="utf-8")
        server.run(["psql", "-q", "-v", "ON_ERROR_STOP=1", "-d", restored, "-f", str(kept)])
    else:
        contents = server.run(["pg_restore", "--list", str(file)]).splitlines(keepends=True)
        kept = file.with_suffix(".list")
        kept.write_text("".join(x for x in contents if " EXTENSION " not in x), encoding="utf-8")
        options = ["--no-owner", "--no-privileges", "--exit-on-error", f"--use-list={kept}"]
        server.run(["pg_restore", *options, "-d", restored, str(file)])
    _timed("restore", started)


def rehearse_restore(server: Server) -> None:
    print("\n== 1. Backup and restore ==")
    source, restored = server.create_database("source"), server.create_database("restored")
    server.create_api_role()
    master_key = secrets.token_hex(32)
    started = time.perf_counter()
    server.alembic(source, "upgrade", "head")
    _timed("a database at the current schema", started)
    _seed(server, source, master_key)
    with tempfile.TemporaryDirectory() as folder:
        saved = dump(server, source, Path(folder))
        server.sql("CREATE EXTENSION vector", restored)
        restore(server, saved, restored)
    started = time.perf_counter()
    report = server.run(
        [sys.executable, "scripts/finish_restore.py", restored],
        # Of the running installation, as in the runbook: only the database name differs.
        DATABASE_URL=server.api_url(source),
        ADMIN_DATABASE_URL=server.owner_url(source),
        ENCRYPTION_MASTER_KEY=master_key,
        ENCRYPTION_PREVIOUS_KEYS="",
        CREDENTIALS_ENCRYPTION_KEY="",
    )
    _timed("made ready for the API, and checked as its role", started)
    print("    " + report.replace("\n", "\n    "))
    if "1 of 1" not in report or "stored secrets: 1, of which unreadable: 0" not in report:
        raise RuntimeError("the restored database does not hold what the source held")


def rehearse_migrations(server: Server) -> None:
    print("\n== 2. Every migration, up, back and up again ==")
    database = server.create_database("migrations")
    for direction, target in (("upgrade", "head"), ("downgrade", "base"), ("upgrade", "head")):
        started = time.perf_counter()
        server.alembic(database, direction, target)
        _timed(f"{direction} {target}", started)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--admin-url",
        required=True,
        help="of a superuser (it installs the vector extension), without a database name",
    )
    parser.add_argument("--keep", action="store_true", help="leave the scratch databases")
    args = parser.parse_args(argv)
    server = Server(args.admin_url)
    try:
        rehearse_restore(server)
        rehearse_migrations(server)
    finally:
        if args.keep:
            print(f"\nKept: the databases and the role named {server.prefix}_*")
        else:
            server.clean_up()
    print("\nThe drill passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
