"""The suite empties a whole database: only ever the one that was declared disposable."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests import conftest

THROWAWAY = "postgresql+asyncpg://majordome_app:majordome_app@127.0.0.1:55432/majordome"
OWNER_OF_THROWAWAY = "postgresql+asyncpg://postgres:postgres@localhost:55432/majordome"
WORKING = "postgresql+asyncpg://postgres:postgres@localhost:5432/majordome"


@pytest.fixture
def emptied(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []

    class RecordingCleaner:
        def __init__(self, url: str) -> None:
            self.url = url

        def empty_everything(self) -> None:
            urls.append(self.url)

    monkeypatch.setattr(conftest, "Cleaner", RecordingCleaner)
    monkeypatch.setenv("MAJORDOME_TEST_DB_IS_DISPOSABLE", "1")
    for name in ("DATABASE_URL", "TEST_DATABASE_URL", "ADMIN_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    return urls


def _start_a_run() -> None:
    config = SimpleNamespace(option=SimpleNamespace(collectonly=False), stash=pytest.Stash())
    conftest.pytest_sessionstart(SimpleNamespace(config=config))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "others",
    [
        {},  # the owner's default is the developer's working database
        {"ADMIN_DATABASE_URL": WORKING},
        {"ADMIN_DATABASE_URL": OWNER_OF_THROWAWAY, "DATABASE_URL": WORKING},
    ],
)
def test_nothing_is_emptied_when_the_urls_name_two_databases(
    emptied: list[str], monkeypatch: pytest.MonkeyPatch, others: dict[str, str]
) -> None:
    monkeypatch.setenv("TEST_DATABASE_URL", THROWAWAY)
    for name, value in others.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(pytest.exit.Exception, match="same database"):
        _start_a_run()

    assert emptied == []


def test_the_declared_database_is_emptied_as_its_owner(
    emptied: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_DATABASE_URL", THROWAWAY)
    monkeypatch.setenv("ADMIN_DATABASE_URL", OWNER_OF_THROWAWAY)

    _start_a_run()

    assert emptied == [OWNER_OF_THROWAWAY]


def test_ci_alone_does_not_empty_the_database(
    emptied: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``CI=1`` on a laptop whose ``.env`` names the working database."""
    monkeypatch.delenv("MAJORDOME_TEST_DB_IS_DISPOSABLE")
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv("DATABASE_URL", WORKING)
    monkeypatch.setenv("ADMIN_DATABASE_URL", WORKING)

    _start_a_run()

    assert emptied == []
