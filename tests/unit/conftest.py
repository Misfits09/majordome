"""Fixtures shared by the unit tests."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from api.bootstrap.core import _bind_spend_tracking
from api.main import app
from api.services.github_watches import GithubWatchStore
from api.services.missions import MissionStore
from api.services.process_tracker import ProcessStore
from api.services.sandbox_catalogue import SandboxCatalogue
from api.services.session_templates import TemplateStore
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _fresh_process_wide_memory_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stores that fall back to a class-level dict without a database must not leak between tests."""
    monkeypatch.setattr(ProcessStore, "_MEMORY", {})
    monkeypatch.setattr(SandboxCatalogue, "_MEMORY", {})
    monkeypatch.setattr(GithubWatchStore, "_MEMORY", {})


@pytest.fixture
def client() -> Iterator[TestClient]:
    """The API with in-memory stores: no database, every store fresh."""
    with TestClient(app) as test_client:
        app.state.db_manager = None
        app.state.mission_store = MissionStore(None)
        app.state.template_store = TemplateStore(None)
        # Keys, spend limits and usage too: with a test database configured the app starts on
        # it, and a key or limit written there would name an organization that exists only here.
        _bind_spend_tracking(app, app.state.llm_gateway, None)
        yield test_client
