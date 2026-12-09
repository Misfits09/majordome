"""Skills are tenant data: one organization must never see or delete another's, and the files a
skill carries follow the access of the skill itself."""

from __future__ import annotations

import pytest
from api.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client() -> TestClient:
    with TestClient(app) as c:
        app.state.db_manager = None  # exercise the process-local store
        yield c


def _headers(org: str, user: str, role: str = "developer") -> dict[str, str]:
    return {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": user, "X-User-Role": role}


def test_skills_do_not_cross_organizations(client: TestClient) -> None:
    created = client.post(
        "/v1/skills",
        json={"name": "secret-playbook", "body": "internal steps", "scope": "org"},
        headers=_headers("test_org", "admin_user", "admin"),
    )
    assert created.status_code == 200
    skill_id = created.json()["id"]

    other = client.get("/v1/skills", headers=_headers("usage_org", "usage_user"))
    assert other.status_code == 200
    assert "secret-playbook" not in [s["name"] for s in other.json()]
    assert (
        client.delete(
            f"/v1/skills/{skill_id}", headers=_headers("usage_org", "usage_user", "admin")
        ).status_code
        == 404
    )

    own = client.get("/v1/skills", headers=_headers("test_org", "member_user"))
    assert "secret-playbook" in [s["name"] for s in own.json()]


def test_a_members_personal_skill_is_private_to_them(client: TestClient) -> None:
    client.post(
        "/v1/skills",
        json={"name": "my-notes", "body": "mine", "scope": "user"},
        headers=_headers("test_org", "user_1"),
    )
    assert "my-notes" in [
        s["name"] for s in client.get("/v1/skills", headers=_headers("test_org", "user_1")).json()
    ]
    assert "my-notes" not in [
        s["name"] for s in client.get("/v1/skills", headers=_headers("test_org", "user_2")).json()
    ]


def test_the_files_of_a_skill_follow_the_access_of_that_skill(client: TestClient) -> None:
    created = client.post(
        "/v1/skills",
        json={
            "title": "private-notes",
            "body": "internal steps",
            "scope": "user",
            "files": [{"path": "references/notes.md", "content": "only mine"}],
        },
        headers=_headers("test_org", "user_1"),
    )
    skill_id = created.json()["id"]

    own = client.get(f"/v1/skills/{skill_id}/files", headers=_headers("test_org", "user_1"))
    assert own.status_code == 200
    assert own.json() == [
        {"path": "references/notes.md", "content": "only mine", "executable": False}
    ]
    assert (
        client.get(
            f"/v1/skills/{skill_id}/files", headers=_headers("test_org", "user_2")
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/v1/skills/{skill_id}/files", headers=_headers("usage_org", "usage_user")
        ).status_code
        == 404
    )


def test_a_member_who_cannot_manage_a_skill_cannot_change_its_files(client: TestClient) -> None:
    created = client.post(
        "/v1/skills",
        json={
            "title": "shared-playbook",
            "body": "steps",
            "scope": "org",
            "files": [{"path": "a.md", "content": "the organization's"}],
        },
        headers=_headers("test_org", "admin_user", "admin"),
    )
    skill_id = created.json()["id"]

    refused = client.post(
        "/v1/skills",
        json={
            "id": skill_id,
            "title": "shared-playbook",
            "body": "steps",
            "scope": "org",
            "files": [{"path": "a.md", "content": "changed"}],
        },
        headers=_headers("test_org", "member_user"),
    )

    assert refused.status_code == 403
    kept = client.get(f"/v1/skills/{skill_id}/files", headers=_headers("test_org", "member_user"))
    assert kept.json() == [{"path": "a.md", "content": "the organization's", "executable": False}]
