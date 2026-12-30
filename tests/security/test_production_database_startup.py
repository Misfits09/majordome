"""In production the API never silently runs without its database."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from api.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def production_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "k" * 40)
    for flag in (
        "DEV_AUTH_BYPASS",
        "MAJORDOME_DEV_LOGIN",
        "ALLOW_DEV_LOGIN",
        "MAJORDOME_AUTO_CREATE_SCHEMA",
    ):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)


def test_an_unreachable_database_stops_production_startup(
    monkeypatch: pytest.MonkeyPatch, production_env: None
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody:nope@127.0.0.1:9/none")

    with pytest.raises(Exception) as failure, TestClient(app):
        pass

    assert "insecure production configuration" not in str(failure.value)


def test_production_does_not_start_without_a_database_url(
    monkeypatch: pytest.MonkeyPatch, production_env: None
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("MAJORDOME_ALLOW_IN_MEMORY_STORE", raising=False)

    with pytest.raises(RuntimeError, match="DATABASE_URL"), TestClient(app):
        pass


def test_production_without_a_database_can_be_asked_for(
    monkeypatch: pytest.MonkeyPatch, production_env: None
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MAJORDOME_ALLOW_IN_MEMORY_STORE", "true")

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"ENVIRONMENT": "production"}, 1),
        ({"ENVIRONMENT": " Production "}, 1),
        ({"ENVIRONMENT": "production", "MAJORDOME_ALLOW_IN_MEMORY_STORE": "true"}, 0),
        ({}, 0),
    ],
)
def test_the_migration_step_fails_when_production_has_no_database(
    environment: dict[str, str], expected: int
) -> None:
    script = Path(__file__).resolve().parents[2] / "deploy/docker/migrate.sh"

    ran = subprocess.run(
        ["bash", str(script)],
        env={"PATH": os.environ["PATH"], **environment},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert ran.returncode == expected, ran.stdout + ran.stderr


def test_development_still_falls_back_to_memory_when_the_database_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody:nope@127.0.0.1:9/none")

    from api.store import InMemorySessionStore

    with TestClient(app):
        assert isinstance(app.state.session_store, InMemorySessionStore)
