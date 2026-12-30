"""A member's stored credentials on a real database: per organization, and never from memory."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.services import credentials
from api.services.credentials import (
    delete_user_credential,
    get_user_credential,
    store_user_credential,
)
from sqlalchemy.exc import SQLAlchemyError

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs a disposable PostgreSQL"
)


@pytest.fixture
async def database() -> AsyncIterator[DatabaseSessionManager]:
    manager = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    yield manager
    await manager.close()


@pytest.fixture
async def member() -> AsyncIterator[tuple[str, str, str]]:
    """One person and the two organizations they belong to."""
    run = uuid.uuid4().hex[:8]
    first, second, person = f"cred_a_{run}", f"cred_b_{run}", f"cred_u_{run}"
    admin = DatabaseSessionManager(os.environ["ADMIN_DATABASE_URL"])
    async with admin.session() as session:
        for org in (first, second):
            session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        session.add(UserModel(id=person, org_id=first, email=f"{person}@example.test", name="P"))
    yield person, first, second
    async with admin.session() as session:
        for model, key in (
            (UserModel, person),
            (OrganizationModel, first),
            (OrganizationModel, second),
        ):
            if (row := await session.get(model, key)) is not None:
                await session.delete(row)
    await admin.close()


async def _secret(database: DatabaseSessionManager, person: str, org: str) -> str | None:
    found = await get_user_credential(database, person, "github", org)
    return found.secret if found else None


async def test_an_account_is_linked_in_each_organization_and_unlinked_in_one(
    database: DatabaseSessionManager, member: tuple[str, str, str]
) -> None:
    person, first, second = member
    await store_user_credential(database, person, first, "github", "invented-first")
    await store_user_credential(database, person, second, "github", "invented-second")
    assert await _secret(database, person, first) == "invented-first"
    assert await _secret(database, person, second) == "invented-second"

    # What another process (or an earlier release of this one) kept in memory counts for nothing.
    credentials._in_memory_credentials[(first, person, "github")] = {
        "encrypted_secret": credentials.encrypt_secret("invented-stale")
    }
    try:
        assert await delete_user_credential(database, person, "github", first) is True
        assert await _secret(database, person, first) is None
        assert await _secret(database, person, second) == "invented-second"
    finally:
        credentials._in_memory_credentials.pop((first, person, "github"), None)


async def test_two_first_links_at_once_leave_one_and_fail_neither(
    database: DatabaseSessionManager, member: tuple[str, str, str]
) -> None:
    person, org, _ = member
    await asyncio.gather(
        *(store_user_credential(database, person, org, "github", f"invented-{n}") for n in range(6))
    )
    assert (await _secret(database, person, org) or "").startswith("invented-")


async def test_a_save_and_a_removal_that_failed_say_so() -> None:
    nowhere = DatabaseSessionManager("postgresql+asyncpg://nobody:x@127.0.0.1:1/none")
    try:
        for call in (
            store_user_credential(nowhere, "u", "o", "github", "invented"),
            delete_user_credential(nowhere, "u", "github", "o"),
            get_user_credential(nowhere, "u", "github", "o"),
        ):
            with pytest.raises((OSError, SQLAlchemyError)):
                await call
    finally:
        await nowhere.close()
    assert ("o", "u", "github") not in credentials._in_memory_credentials
