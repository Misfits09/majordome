"""Secrets sealed with a key of an earlier release or a retired master key are sealed again with
the current one, in every column that holds any, and none is ever lost."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from api.bootstrap.persistence import open_persistence
from api.db.models import Base
from api.db.sealed import sealed_columns
from api.db.session import DatabaseSessionManager
from api.services.resealing import reseal, reseal_at_start
from config_engine.crypto import CredentialCipher
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.engine import make_url

ADMIN_URL = os.getenv("ADMIN_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")

ORG = "reseal_org"
OLD, NEW = "old-master-key-0123456789abcdef", "new-master-key-0123456789abcdef"
ROTATE = Path(__file__).resolve().parents[2] / "scripts" / "rotate_master_key.py"
MEMBER_KEY = "members-own-key"
TRIAL_COMPOSE_MASTER = "0123456789abcdef0123456789abcdef"
# The constants published in the source of releases up to 0.18.
PUBLISHED_MASTER = "rocket-chat-default-development-encryption-key-32bytes!!"
PUBLISHED_MEMBER = "rocket-chat-development-symmetric-encryption-seed-2026"

# What each sealed column holds: "%s" stands for a sealed value, and "plain" text must survive.
SHAPES: dict[str, Any] = {
    "user_credentials.encrypted_secret": "%s",
    "user_credentials.metadata_json": {"login": "plain", "refresh_token_enc": "%s"},
    "provider_credentials.encrypted_secret": "%s",
    "mcp_servers.encrypted_auth": {
        "api_key": "%s", "oauth_client_secret": "%s", "access_token_enc": "%s",
        "refresh_token_enc": "%s", "oauth_client_id": "plain",
        "headers": [
            {"name": "A", "value": "%s", "is_secret": True},
            {"name": "B", "value": "plain", "is_secret": False},
            {"name": "C", "value": "", "is_secret": True},
        ],
    },
    "mcp_member_tokens.tokens": {
        "access_token_enc": "%s", "refresh_token_enc": "%s", "token_type": "plain",
        "env": {"KEY": "%s"},
    },
    "slack_bots.bot_token_encrypted": "%s",
    "slack_bots.app_token_encrypted": "%s",
    "slack_bots.oauth_client_secret_encrypted": "%s",
    "missions.secrets": {"inbound": "%s", "webhook": "%s", "inbound_url": "plain"},
    "mission_run_credentials.sealed": {"srv": {"endpoint": "plain", "values": {"T": "%s"}}},
    "sandbox_catalogue.env": [
        {"name": "S", "value": "%s", "secret": True},
        {"name": "P", "value": "plain", "secret": False},
    ],
    "outbound_webhooks.secret_encrypted": "%s",
    "webhook_secrets.encrypted_secret": "%s",
}  # fmt: skip


def _fernet(key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(sha256(key.encode()).digest()))


def _sealed_by(key: str) -> str:
    """A value as an earlier release stored it, whose plaintext names its key."""
    if key in (MEMBER_KEY, PUBLISHED_MEMBER):
        return _fernet(key).encrypt(f"secret of {key}".encode()).decode()
    return CredentialCipher(key).encrypt(f"secret of {key}")


def _filled(shape: Any, sealed: str) -> Any:
    if isinstance(shape, dict):
        return {k: _filled(v, sealed) for k, v in shape.items()}
    if isinstance(shape, list):
        return [_filled(v, sealed) for v in shape]
    return sealed if shape == "%s" else shape


async def _insert(owner: DatabaseSessionManager, table: str, row: dict[str, Any]) -> None:
    """Insert a row, filling the mandatory columns the test does not care about."""
    async with owner.session() as session:
        columns = await session.execute(
            text(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = "
                ":t AND table_schema = 'public' AND is_nullable = 'NO' AND column_default IS NULL"
            ),
            {"t": table},
        )
        blank = {"bigint": 0, "integer": 0, "boolean": False, "json": {}, "jsonb": {}}
        row = {name: blank.get(kind, "") for name, kind in columns} | row
        names = ", ".join(row)
        await session.execute(
            text(
                f"INSERT INTO {table} ({names}) "
                f"SELECT {names} FROM json_populate_record(NULL::{table}, :row)"
            ),
            {"row": json.dumps(row)},
        )


PARENTS = ("organizations", "users", "mcp_servers", "missions")


async def _store(owner: DatabaseSessionManager, suffix: str, sealed: str) -> None:
    """One row in every table that holds sealed values, each of its columns filled."""
    await _insert(owner, "users", {"id": f"rs_u{suffix}", "org_id": ORG, "email": suffix})
    # For the tables that hold one row per organization.
    await _insert(owner, "organizations", {"id": f"rs_{suffix}", "slug": f"rs_{suffix}"})
    links = {"user_id": f"rs_u{suffix}", "server_id": f"rs_{suffix}", "mission_id": f"rs_{suffix}"}
    tables = sealed_columns(Base.metadata)
    for table in sorted(tables, key=lambda t: t.name not in PARENTS):
        row: dict[str, Any] = {"org_id": ORG, "name": suffix, "provider": suffix}
        row |= {"id": f"rs_{suffix}", "run_id": f"rs_{suffix}", **links}
        if [c.name for c in table.primary_key.columns] == ["org_id"]:
            row["org_id"] = f"rs_{suffix}"
        row = {name: value for name, value in row.items() if name in table.columns}
        row |= {c.name: _filled(SHAPES[str(c)], sealed) for c in tables[table]}
        await _insert(owner, table.name, row)


async def _stored(owner: DatabaseSessionManager, suffix: str) -> dict[str, Any]:
    found = {}
    async with owner.session() as session:
        for table, columns in sealed_columns(Base.metadata).items():
            for column in columns:
                key = table.columns.get("id", next(iter(table.primary_key.columns)))
                query = f"SELECT {column.name} FROM {table.name} WHERE {key.name} = :id"
                found[str(column)] = await session.scalar(text(query), {"id": f"rs_{suffix}"})
    return found


def _opened(value: Any, cipher: CredentialCipher) -> Any:
    """``value`` with each sealed string replaced by its plaintext."""
    if isinstance(value, dict):
        return {k: _opened(v, cipher) for k, v in value.items()}
    if isinstance(value, list):
        return [_opened(v, cipher) for v in value]
    if not isinstance(value, str) or len(value) < 30:
        return value
    origin, plain = cipher.open(value)
    assert origin == "current"
    return plain


@pytest.fixture
async def owner(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DatabaseSessionManager]:
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", NEW)
    for name in ("ENCRYPTION_PREVIOUS_KEYS", "CREDENTIALS_ENCRYPTION_KEY", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    # Its own database: a pass covers every row, those other tests leave behind included.
    name = f"mj_reseal_{uuid.uuid4().hex[:8]}"
    base = make_url(ADMIN_URL)
    server = DatabaseSessionManager(base.set(database="postgres").render_as_string(False))
    assert server.engine is not None

    async def run(statement: str) -> None:
        assert server.engine is not None
        async with server.engine.connect() as conn:
            autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit.execute(text(statement))

    await run(f"CREATE DATABASE {name}")
    url = base.set(database=name).render_as_string(False)
    monkeypatch.setenv("ADMIN_DATABASE_URL", url)
    manager = DatabaseSessionManager(url, maintenance=True)
    await manager.create_tables()
    await _insert(manager, "organizations", {"id": ORG, "slug": ORG})
    yield manager
    await manager.close()
    await run(f"DROP DATABASE {name} WITH (FORCE)")
    await server.close()


def _expected(key: str) -> dict[str, Any]:
    return {column: _filled(shape, f"secret of {key}") for column, shape in SHAPES.items()}


@pytest.mark.asyncio
async def test_upgrading_replicas_move_what_earlier_releases_sealed_and_lose_nothing(
    owner: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert set(SHAPES) == {
        str(c) for columns in sealed_columns(Base.metadata).values() for c in columns
    }, "a sealed column has no sample here"
    legacy = {"a": PUBLISHED_MASTER, "b": PUBLISHED_MEMBER, "c": MEMBER_KEY}
    for suffix, key in legacy.items():
        await _store(owner, suffix, _sealed_by(key))
    lost = _sealed_by("a key nobody has")
    await _store(owner, "lost", lost)
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", MEMBER_KEY)

    monkeypatch.setenv("MAJORDOME_AUTO_CREATE_SCHEMA", "false")

    async def start_replica() -> None:
        started = await open_persistence(owner.db_url)
        assert started.db_manager is not None
        await started.db_manager.close()

    before = await _stored(owner, "a")
    monkeypatch.setenv("MAJORDOME_RESEAL_AT_START", "false")
    await start_replica()
    assert await _stored(owner, "a") == before
    monkeypatch.delenv("MAJORDOME_RESEAL_AT_START")
    await asyncio.gather(*(start_replica() for _ in range(4)))

    monkeypatch.delenv("CREDENTIALS_ENCRYPTION_KEY")
    for suffix, key in legacy.items():
        assert _opened(await _stored(owner, suffix), CredentialCipher()) == _expected(key)
    assert await _stored(owner, "lost") == {c: _filled(s, lost) for c, s in SHAPES.items()}

    settled = {suffix: await _stored(owner, suffix) for suffix in legacy}
    await reseal_at_start(owner)
    assert {suffix: await _stored(owner, suffix) for suffix in legacy} == settled


@pytest.mark.asyncio
async def test_nothing_is_moved_under_a_key_published_in_the_source(
    owner: DatabaseSessionManager,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _store(owner, "a", _sealed_by(MEMBER_KEY))
    before = await _stored(owner, "a")
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", MEMBER_KEY)
    for master in (None, TRIAL_COMPOSE_MASTER):
        if master:
            monkeypatch.setenv("ENCRYPTION_MASTER_KEY", master)
        else:
            monkeypatch.delenv("ENCRYPTION_MASTER_KEY")
        caplog.clear()
        await reseal_at_start(owner)
        assert await _stored(owner, "a") == before
        assert "set ENCRYPTION_MASTER_KEY" in caplog.text


@pytest.mark.asyncio
async def test_the_command_refuses_to_move_secrets_under_a_published_key(
    owner: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(owner, "a", _sealed_by(OLD))
    before = await _stored(owner, "a")
    monkeypatch.setenv("ENCRYPTION_PREVIOUS_KEYS", OLD)
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", TRIAL_COMPOSE_MASTER)

    code, output = await _rotate("--apply")
    assert code == 2, output
    assert "published in the source" in output
    assert await _stored(owner, "a") == before


@pytest.mark.asyncio
async def test_a_change_saved_while_secrets_are_sealed_again_is_kept(
    owner: DatabaseSessionManager,
) -> None:
    await _store(owner, "a", _sealed_by(PUBLISHED_MASTER))
    async with owner.session() as session:
        await session.execute(
            text('UPDATE missions SET secrets = secrets || \'{"inbound_url": "saved"}\'::jsonb')
        )
        pass_over_rows = asyncio.create_task(reseal_at_start(owner))
        await asyncio.sleep(0.5)
    await pass_over_rows
    secrets = (await _stored(owner, "a"))["missions.secrets"]
    assert secrets["inbound_url"] == "saved"
    assert CredentialCipher().open(secrets["inbound"])[0] == "current"


async def _rotate(*args: str) -> tuple[int, str]:
    """Run the operator's command: its exit code and what it printed."""
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(ROTATE), *args],
        cwd="/",
        capture_output=True,
        text=True,
    )
    return done.returncode, done.stdout + done.stderr


@pytest.mark.asyncio
async def test_rotation_covers_every_column_and_resumes_after_a_crash(
    owner: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(3):
        await _store(owner, str(number), _sealed_by(OLD))
    before = await _stored(owner, "0")
    monkeypatch.setenv("ENCRYPTION_PREVIOUS_KEYS", OLD)

    await reseal_at_start(owner)
    code, output = await _rotate()
    assert code == 0, output
    assert await _stored(owner, "0") == before, "only --apply writes what a rotation retired"

    class Crashing(CredentialCipher):
        sealed = 0

        def encrypt(self, plaintext: str) -> str:
            type(self).sealed += 1
            if self.sealed > 20:
                raise ConnectionError("the process was killed")
            return super().encrypt(plaintext)

    monkeypatch.setattr("api.services.resealing.BATCH_ROWS", 2)
    with pytest.raises(ConnectionError):
        await reseal(owner, Crashing())
    values = [json.dumps(await _stored(owner, str(n))) for n in range(3)]
    assert any(value != json.dumps(before) for value in values), "nothing was kept of the work"

    code, output = await _rotate("--apply")
    assert code == 0, output
    monkeypatch.delenv("ENCRYPTION_PREVIOUS_KEYS")
    for number in range(3):
        opened = _opened(await _stored(owner, str(number)), CredentialCipher())
        assert opened == _expected(OLD)

    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "a third key without the second")
    code, output = await _rotate("--apply")
    assert code == 1
    assert "slack_bots.bot_token_encrypted of rs_0" in output
