"""The files of a skill written in the cockpit, on PostgreSQL: a save writes the skill and its
files together or not at all, and two saves of one skill at once both succeed."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import httpx
import httpx2
import pytest
from api.main import app
from api.routers import skills as skills_router
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

MEMBER = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "member_user",
    "X-User-Role": "developer",
}


def _save(client: TestClient, **fields: Any) -> httpx2.Response:
    payload = {"title": f"db-files-{uuid.uuid4().hex[:6]}", "body": "# Steps", "scope": "user"}
    return client.post("/v1/skills", json={**payload, **fields}, headers=MEMBER)


def test_a_save_that_fails_midway_changes_neither_the_skill_nor_its_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(app, raise_server_exceptions=False) as client:
        created = _save(client, files=[{"path": "a.md", "content": "kept"}]).json()

        replace = skills_router.replace_files

        async def fail_after_deleting(session: Any, org_id: str, skill_id: str, _: Any) -> None:
            await replace(session, org_id, skill_id, [])
            raise RuntimeError("the database went away")

        monkeypatch.setattr(skills_router, "replace_files", fail_after_deleting)
        failed = _save(
            client,
            id=created["id"],
            title=created["name"],
            body="# Edited",
            files=[{"path": "b.md", "content": "new"}],
        )
        monkeypatch.undo()

        assert failed.status_code == 500
        skill = next(
            s for s in client.get("/v1/skills", headers=MEMBER).json() if s["id"] == created["id"]
        )
        assert skill["body"] == "# Steps", "the edited body was rolled back with the files"
        files = client.get(f"/v1/skills/{created['id']}/files", headers=MEMBER).json()
        assert files == [{"path": "a.md", "content": "kept", "executable": False}]


def test_two_saves_of_one_skill_at_once_both_succeed_and_one_set_wins() -> None:
    with TestClient(app) as client:
        created = _save(client, files=[{"path": "a.md", "content": "0"}]).json()

        async def both() -> list[int]:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                sets = (
                    [{"path": "a.md", "content": "1"}, {"path": "shared.md", "content": "1"}],
                    [{"path": "a.md", "content": "2"}, {"path": "shared.md", "content": "2"}],
                )
                answers = await asyncio.gather(
                    *(
                        http.post(
                            "/v1/skills",
                            json={
                                "id": created["id"],
                                "title": created["name"],
                                "body": "# Steps",
                                "scope": "user",
                                "files": files,
                            },
                            headers=MEMBER,
                        )
                        for files in sets
                    )
                )
            return [answer.status_code for answer in answers]

        assert client.portal.call(both) == [200, 200]
        files = client.get(f"/v1/skills/{created['id']}/files", headers=MEMBER).json()
        assert {f["content"] for f in files} in ({"1"}, {"2"}), "one whole set, never a mix"
