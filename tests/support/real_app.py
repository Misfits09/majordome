"""The real application, its lifespan run, with an organization nobody else in the run uses."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import pytest
from api.db.session import current_tenant_org_id
from api.main import app
from fastapi.testclient import TestClient

# Bound at import: tests replace ``httpx.AsyncClient`` itself.
_ASYNC_CLIENT = httpx.AsyncClient


class Tenant:
    """One test's organization and its people (identified by the development headers)."""

    def __init__(self) -> None:
        self._suffix = uuid.uuid4().hex[:8]
        self.org = f"routes_{self._suffix}"

    def user(self, name: str) -> str:
        # Member ids are unique across organizations in the database.
        return f"{name}_{self._suffix}"

    def headers(self, name: str, role: str = "member") -> dict[str, str]:
        return {
            "X-Tenant-Org-Id": self.org,
            "X-Tenant-User-Id": self.user(name),
            "X-User-Role": role,
        }

    @property
    def admin(self) -> dict[str, str]:
        return self.headers("admin", "admin")

    @property
    def owner(self) -> dict[str, str]:
        """The member who owns the sessions of a test."""
        return self.headers("owner")

    @property
    def colleague(self) -> dict[str, str]:
        """A member of the same organization with no part in the owner's things."""
        return self.headers("colleague")

    @property
    def demoted(self) -> dict[str, str]:
        """The owner once their role is read-only: they see their things and change nothing."""
        return self.headers("owner", "viewer")

    @property
    def viewer(self) -> dict[str, str]:
        return self.headers("viewer", "viewer")

    def session(self, client: TestClient, **body: Any) -> str:
        created = client.post(
            "/v1/sessions", json={"title": "Route test", **body}, headers=self.owner
        )
        assert created.status_code in (200, 201), created.text
        session_id: str = created.json()["session_id"]
        return session_id

    def run(self, client: TestClient, work: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
        """Run a store call on the application's own event loop, as this organization."""

        async def bound() -> Any:
            current_tenant_org_id.set(self.org)
            return await work()

        assert client.portal is not None
        return client.portal.call(bound)


def stubbed_client(
    third_party: Callable[[httpx.Request], httpx.Response], **options: Any
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` answered by ``third_party`` instead of the network."""
    options["transport"] = httpx.MockTransport(third_party)
    return _ASYNC_CLIENT(**options)


def database() -> Any:
    """The application's database manager; ``None`` when it runs on the in-memory stores."""
    return getattr(app.state, "db_manager", None)


@pytest.fixture
def client() -> Any:
    with TestClient(app) as running:
        yield running


@pytest.fixture
def tenant() -> Tenant:
    return Tenant()


def anonymous_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, *requests: tuple[str, str]
) -> None:
    """As deployed (no development identity, no trusted headers), nobody gets in unsigned."""
    with monkeypatch.context() as deployed:
        for name in ("DEV_AUTH_BYPASS", "MAJORDOME_TRUST_PROXY_HEADERS", "MAJORDOME_DEV_LOGIN"):
            deployed.delenv(name, raising=False)
        for method, path in requests:
            refused = client.request(method, path, json={} if method != "GET" else None)
            assert refused.status_code == 401, f"{method} {path}: {refused.text}"
