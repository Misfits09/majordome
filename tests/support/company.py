"""An organization whose people sign in through its own identity provider (the in-process fake),
on the real application and PostgreSQL."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from api.auth import oidc
from api.auth.roles import clear_role_cache
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.db.models import (
    AuditEventModel,
    FormerMemberModel,
    MembershipModel,
    OrganizationModel,
    UserModel,
)
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.main import app
from api.services.memberships import ensure_membership
from api.services.teams import create_team, teams_of
from fake_oidc_provider import CLIENT_ID, CLIENT_SECRET, ISSUER, FakeProvider
from sqlalchemy import select

from tests.support.missions import MissionDeployment

ORIGIN = "https://majordome.example"


@dataclass
class Company:
    db: DatabaseSessionManager
    idp: FakeProvider
    transport: httpx.ASGITransport
    token: str = ""
    id: str = field(default_factory=lambda: f"org_idp_{uuid.uuid4().hex[:8]}")

    @property
    def owner(self) -> str:
        return f"own_{self.id}"

    def address(self, name: str) -> str:
        return f"{name}@{self.id.replace('_', '-')}.test"

    async def found(self) -> None:
        async with self.db.session(tenant_org_id=self.id) as session:
            slug = self.id.replace("_", "-")
            session.add(OrganizationModel(id=self.id, name="Company", slug=slug))
        await self.person(self.owner, "owner")

    async def person(self, user_id: str, role: str, email: str = "", **columns: Any) -> None:
        """A member an administrator put there by hand."""
        async with self.db.session(tenant_org_id=self.id) as session:
            session.add(
                UserModel(
                    id=user_id,
                    org_id=self.id,
                    email=email or f"{user_id}@x.test",
                    name=user_id,
                    role=role,
                    **columns,
                )
            )
            await session.flush()
            await ensure_membership(session, user_id, self.id, role)

    async def team(self, name: str) -> str:
        return (await create_team(self.db, self.id, name, "", self.owner)).id

    async def role(self, user_id: str) -> str | None:
        async with self.db.session(tenant_org_id=self.id) as session:
            role: str | None = await session.scalar(
                select(MembershipModel.role).where(
                    MembershipModel.org_id == self.id, MembershipModel.user_id == user_id
                )
            )
            return role

    async def teams(self, user_id: str) -> dict[str, str]:
        return await teams_of(self.db, self.id, user_id)

    async def removed_by(self, user_id: str) -> str | None:
        async with self.db.session(tenant_org_id=self.id) as session:
            former = await session.get(FormerMemberModel, (self.id, user_id))
            return former.removed_by if former else None

    async def audited(self) -> list[str]:
        async with self.db.session(tenant_org_id=self.id) as session:
            rows = await session.scalars(
                select(AuditEventModel.result_summary).where(AuditEventModel.org_id == self.id)
            )
            return [str(row) for row in rows]

    @asynccontextmanager
    async def browser(self) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(transport=self.transport, base_url=ORIGIN) as client:
            yield client

    async def call(
        self, method: str, path: str, body: Any = None, *, user: str = "", role: str = "owner"
    ) -> httpx.Response:
        """A request of a signed-in member (the owner)."""
        user = user or self.owner
        token = create_session_token(user, self.id, f"{user}@x.test", roles=[role])
        async with self.browser() as client:
            headers = {"Authorization": f"Bearer {token}"}
            return await client.request(method, path, json=body, headers=headers)

    async def sign_in(self, subject: str, email: str, **claims: Any) -> httpx.Response:
        """Sign in through the provider; the answer of ``/api/auth/me`` (401: not let in)."""
        async with self.browser() as client:
            begun = await client.get("/api/auth/oidc/login")
            code, query = self.idp.approve(
                begun.headers["location"],
                subject,
                **{"email": email, "org_id": self.id, "name": subject, **claims},
            )
            params = {"code": code, "state": query["state"][0]}
            done = await client.get("/api/auth/oidc/callback", params=params)
            if SESSION_COOKIE_NAME not in client.cookies:
                refusal = parse_qs(urlparse(done.headers["location"]).query)
                return httpx.Response(401, json=refusal)
            return await client.get("/api/auth/me")

    async def scim_token(self) -> str:
        path = "/v1/admin/identity-provider/scim-tokens"
        return str((await self.call("POST", path, {"name": "Okta"})).json()["token"])

    async def scim(
        self, method: str, path: str, body: Any = None, *, token: str = ""
    ) -> httpx.Response:
        """A request of the identity provider, with the organization's own token by default."""
        self.token = self.token or await self.scim_token()
        headers = {
            "Authorization": f"Bearer {token or self.token}",
            "Content-Type": "application/scim+json",
        }
        async with self.browser() as client:
            content = None if body is None else json.dumps(body)
            url = f"/v1/scim/v2{path}"
            return await client.request(method, url, content=content, headers=headers)

    async def provision(self, name: str, **attributes: Any) -> str:
        """Provision ``name`` as Okta does; the SCIM id."""
        mail = self.address(name)
        said = {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
            "userName": mail,
            "name": {"givenName": name.title(), "familyName": "Test"},
            "emails": [{"primary": True, "value": mail, "type": "work"}],
            "active": True,
            **attributes,
        }
        made = await self.scim("POST", "/Users", said)
        assert made.status_code == 201, made.text
        return str(made.json()["id"])

    async def set_active(self, person_id: str, active: object) -> httpx.Response:
        """As Okta: a replacement without a path."""
        operation = {"op": "replace", "value": {"active": active}}
        return await self.scim("PATCH", f"/Users/{person_id}", {"Operations": [operation]})

    async def gives(self, group: str, **target: Any) -> httpx.Response:
        """The owner says what a group gives."""
        path = "/v1/admin/identity-provider/group-mappings"
        return await self.call("PUT", path, {"group": group, **target})


@asynccontextmanager
async def company(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Company]:
    provider = FakeProvider()
    oidc.reset_caches()
    monkeypatch.setattr(oidc, "_transport_override", httpx.ASGITransport(app=provider.app()))
    monkeypatch.setattr(oidc, "_oauth_transport_override", provider.oauth_transport())
    for name, value in {
        "OIDC_ISSUER": ISSUER,
        "OIDC_CLIENT_ID": CLIENT_ID,
        "OIDC_CLIENT_SECRET": CLIENT_SECRET,
        "NEXTAUTH_URL": ORIGIN,
        "DEV_AUTH_BYPASS": "false",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OIDC_DISCOVERY_URL", raising=False)
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    made = Company(db, provider, httpx.ASGITransport(app=app))
    await made.found()
    monkeypatch.setattr(app.state, "db_manager", db, raising=False)
    monkeypatch.setattr(app.state, "session_store", PostgresSessionStore(db), raising=False)
    deployment = MissionDeployment(db, org=made.id)
    for name in ("orchestrator", "event_bus", "wait_store", "mission_store"):
        monkeypatch.setattr(app.state, name, getattr(deployment.state, name), raising=False)
    clear_role_cache()
    yield made
    await deployment.quiet()
    await db.close()
    oidc.reset_caches()
