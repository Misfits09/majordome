"""An installation keeps its name over restarts, and shares it with no other one."""

from __future__ import annotations

import os

import pytest
from api.db.session import DatabaseSessionManager
from api.services.installation import INSTALLATION_ENV, installation_id

needs_database = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs TEST_DATABASE_URL"
)


@needs_database
async def test_the_database_names_the_installation_to_an_ordinary_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(INSTALLATION_ENV, raising=False)
    app_url, owner_url = os.environ["TEST_DATABASE_URL"], os.environ["ADMIN_DATABASE_URL"]
    names = []
    for url in (app_url, owner_url, owner_url.rpartition("/")[0] + "/postgres"):
        manager = DatabaseSessionManager(url)
        try:
            names.append(await installation_id(manager, url))
        finally:
            await manager.close()
    # Each role and replica reads the same name; another database of the server has its own.
    assert names[0] == names[1] != names[2]
    assert names[0] != await installation_id(None, None)


async def test_a_database_that_keeps_its_identity_and_the_operators_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Refusing:
        def session(self) -> None:
            raise PermissionError("pg_control_system")

    monkeypatch.delenv(INSTALLATION_ENV, raising=False)
    first = await installation_id(Refusing(), "postgresql://app:one@db:5432/a?ssl=on")
    assert first == await installation_id(Refusing(), "postgresql://app:two@db:5432/a")
    assert first != await installation_id(Refusing(), "postgresql://app:one@db:5432/b")
    monkeypatch.setenv(INSTALLATION_ENV, " staging ")
    assert await installation_id(Refusing(), None) == "staging"
