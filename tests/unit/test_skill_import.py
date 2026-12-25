"""SKILL.md import: portable prompt skills, and the files a skill carries."""

from __future__ import annotations

import tracemalloc
import uuid

import httpx2
import pytest
from api.main import app
from api.services.skill_import import (
    MAX_SKILL_DESCRIPTION_CHARS,
    SkillImportError,
    parse_skill_markdown,
)
from api.services.skills_lookup import _memory_skill_files
from fastapi.testclient import TestClient

from tests.support.fake_source import FakeRepository, install, skill_md

ADMIN = {"X-Tenant-Org-Id": "test_org", "X-Tenant-User-Id": "admin_user", "X-User-Role": "admin"}
MEMBER = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "member_user",
    "X-User-Role": "developer",
}
OTHER_ORG = {
    "X-Tenant-Org-Id": "usage_org",
    "X-Tenant-User-Id": "usage_user",
    "X-User-Role": "admin",
}

DOCUMENT = """---
name: release-notes
description: Draft release notes from merged pull requests
---

# Release notes

1. List merged PRs since the last tag.
2. Group them by label.
"""


def test_front_matter_and_body_are_split() -> None:
    skill = parse_skill_markdown(DOCUMENT)
    assert skill.name == "release-notes"
    assert skill.description == "Draft release notes from merged pull requests"
    assert skill.body.startswith("# Release notes")
    assert "---" not in skill.body.splitlines()[0]


def test_crlf_and_bom_documents_parse() -> None:
    skill = parse_skill_markdown("﻿" + DOCUMENT.replace("\n", "\r\n"))
    assert skill.name == "release-notes"


@pytest.mark.parametrize(
    "document, message",
    [
        ("no front matter", "front matter"),
        ("---\nname: ok\n---\n", "no instructions"),
        ("---\ndescription: x\n---\nbody", "'name'"),
        ("---\nname: has spaces\n---\nbody", "'name'"),
        ("---\nname: [unclosed\n---\nbody", "valid YAML"),
        ("---\n- a\n- b\n---\nbody", "mapping"),
        ("---\nname: big\n---\n" + "x" * 70_000, "larger than"),
    ],
)
def test_invalid_documents_are_rejected_with_a_reason(document: str, message: str) -> None:
    with pytest.raises(SkillImportError, match=message):
        parse_skill_markdown(document)


def test_import_creates_a_skill_the_member_can_list(client: TestClient) -> None:
    created = client.post(
        "/v1/skills/import", json={"markdown": DOCUMENT, "scope": "user"}, headers=MEMBER
    )
    assert created.status_code == 200, created.text
    assert created.json()["body"].startswith("# Release notes")

    assert "release-notes" in {s["name"] for s in client.get("/v1/skills", headers=MEMBER).json()}
    assert "release-notes" not in {
        s["name"] for s in client.get("/v1/skills", headers=OTHER_ORG).json()
    }


def test_only_administrators_import_organization_skills(client: TestClient) -> None:
    refused = client.post(
        "/v1/skills/import", json={"markdown": DOCUMENT, "scope": "org"}, headers=MEMBER
    )
    assert refused.status_code == 403
    allowed = client.post(
        "/v1/skills/import", json={"markdown": DOCUMENT, "scope": "org"}, headers=ADMIN
    )
    assert allowed.status_code == 200


def test_a_malformed_document_is_a_422_not_a_500(client: TestClient) -> None:
    response = client.post("/v1/skills/import", json={"markdown": "nope"}, headers=MEMBER)
    assert response.status_code == 422
    assert "front matter" in response.json()["detail"]


def test_a_skill_with_only_a_title_is_created_as_the_cockpit_and_agents_send_it(
    client: TestClient,
) -> None:
    body = {"title": "signoz-logs-traces", "description": "d", "body": "# Steps", "scope": "user"}

    created = client.post("/v1/skills", json=body, headers=MEMBER)

    assert created.status_code == 200, created.text
    assert created.json()["name"] == "signoz-logs-traces"


def test_a_skill_with_neither_name_nor_title_is_refused_with_the_reason(client: TestClient) -> None:
    response = client.post("/v1/skills", json={"body": "x", "scope": "user"}, headers=MEMBER)

    assert response.status_code == 422 and "name or a title" in response.text


# -- the files a skill written here carries ----------------------------------------------------


def _save(
    client: TestClient, org: str, user: str = "member_user", role: str = "developer", **body: object
) -> httpx2.Response:
    payload = {"title": "refunds", "description": "Refunds", "body": "# Steps", "scope": "user"}
    return client.post("/v1/skills", json={**payload, **body}, headers=_headers(org, user, role))


def _headers(org: str, user: str, role: str = "developer") -> dict[str, str]:
    return {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": user, "X-User-Role": role}


def test_a_save_writes_the_files_and_the_endpoint_returns_them(client: TestClient) -> None:
    org = f"imp_{uuid.uuid4().hex[:8]}"
    saved = _save(
        client,
        org,
        files=[
            {"path": "references/refund-policy.md", "content": "30 days."},
            {"path": "scripts/run.sh", "content": "#!/bin/sh\necho hi", "executable": True},
        ],
    )
    assert saved.status_code == 200, saved.text
    skill_id = saved.json()["id"]
    assert saved.json()["files"] == ["references/refund-policy.md", "scripts/run.sh"]

    listed = client.get("/v1/skills", headers=_headers(org, "member_user")).json()
    assert next(s for s in listed if s["id"] == skill_id)["files"] == [
        "references/refund-policy.md",
        "scripts/run.sh",
    ]
    files = client.get(f"/v1/skills/{skill_id}/files", headers=_headers(org, "member_user"))
    assert files.status_code == 200
    assert files.json() == [
        {"path": "references/refund-policy.md", "content": "30 days.", "executable": False},
        {"path": "scripts/run.sh", "content": "#!/bin/sh\necho hi", "executable": True},
    ]


def test_a_save_without_files_keeps_them_and_an_empty_list_clears_them(client: TestClient) -> None:
    org = f"imp_{uuid.uuid4().hex[:8]}"
    files = [{"path": "a.md", "content": "one"}, {"path": "b.md", "content": "two"}]
    skill_id = _save(client, org, files=files).json()["id"]

    kept = _save(client, org, id=skill_id, body="# Edited")
    assert kept.status_code == 200, kept.text
    assert kept.json()["files"] == ["a.md", "b.md"]

    replaced = _save(client, org, id=skill_id, files=[{"path": "a.md", "content": "one"}])
    assert replaced.json()["files"] == ["a.md"]

    cleared = _save(client, org, id=skill_id, files=[])
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["files"] == []
    assert (
        client.get(f"/v1/skills/{skill_id}/files", headers=_headers(org, "member_user")).json()
        == []
    )


def test_a_refused_file_is_a_422_that_names_it(client: TestClient) -> None:
    org = f"imp_{uuid.uuid4().hex[:8]}"

    for files, reason in (
        ([{"path": "../secrets.md", "content": "x"}], "leaves the skill's folder"),
        ([{"path": "SKILL.md", "content": "x"}], "holds the skill's instructions"),
        ([{"path": "big.md", "content": "x" * 1_000_001}], "a file carries at most"),
    ):
        refused = _save(client, org, files=files)
        assert refused.status_code == 422, refused.text
        assert reason in refused.json()["detail"]


def test_a_save_that_changes_the_files_of_a_source_skill_is_refused(client: TestClient) -> None:
    org = f"imp_{uuid.uuid4().hex[:8]}"
    repo = FakeRepository()
    repo.commit(
        {
            "logs/SKILL.md": skill_md("logs", "Read logs"),
            "logs/references/fields.md": "# Fields",
        }
    )
    install(app, repo, linked=("root",))
    admin = _headers(org, "root", "admin")
    source = client.post(
        "/v1/external-sources", json={"repository": repo.repository}, headers=admin
    ).json()
    imported = client.post(
        f"/v1/external-sources/{source['id']}/import",
        json={"paths": ["logs"], "scope": "org"},
        headers=admin,
    ).json()["imported"][0]

    unchanged = _save(
        client,
        org,
        user="root",
        role="admin",
        id=imported["id"],
        title="logs",
        description="Read logs",
        body=imported["body"],
        scope="org",
        files=[{"path": "references/fields.md", "content": "# Fields"}],
    )
    assert unchanged.status_code == 200, unchanged.text

    changed = _save(
        client,
        org,
        user="root",
        role="admin",
        id=imported["id"],
        title="logs",
        description="Read logs",
        body=imported["body"],
        scope="org",
        files=[{"path": "references/fields.md", "content": "# Other fields"}],
    )
    assert changed.status_code == 409, changed.text
    assert repo.repository in changed.json()["detail"]
    assert "pull request" in changed.json()["detail"]


def test_deleting_the_skill_deletes_its_files(client: TestClient) -> None:
    org = f"imp_{uuid.uuid4().hex[:8]}"
    skill_id = _save(client, org, files=[{"path": "a.md", "content": "one"}]).json()["id"]

    deleted = client.delete(f"/v1/skills/{skill_id}", headers=_headers(org, "member_user"))

    assert deleted.status_code == 200, deleted.text
    assert _memory_skill_files.get(org, {}).get(skill_id) is None


def _expanding(levels: int) -> str:
    """A front matter whose aliases multiply its description by ten per level."""
    lines = ["a0: &a0 xxxxxxxxxx"]
    for level in range(1, levels + 1):
        refs = ",".join([f"*a{level - 1}"] * 10)
        lines.append(f"a{level}: &a{level} [{refs}]")
    lines += ["name: bomb", f"description: *a{levels}"]
    return "---\n" + "\n".join(lines) + "\n---\nbody\n"


@pytest.mark.parametrize("path", ["/v1/skills/parse", "/v1/skills/import"])
def test_a_document_that_expands_is_refused_before_it_is_built(
    client: TestClient, path: str
) -> None:
    tracemalloc.start()
    try:
        document = _expanding(9)
        response = (
            client.post(path, files={"file": ("SKILL.md", document)}, headers=MEMBER)
            if path.endswith("parse")
            else client.post(path, json={"markdown": document}, headers=MEMBER)
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert response.status_code == 422 and "aliases" in response.json()["detail"]
    assert peak < 5_000_000, "nine levels would have built gigabytes"


@pytest.mark.parametrize(
    ("front_matter", "message"),
    [
        ("name: x\ndescription: [a, b]", "'description' must be text"),
        ("name: {a: b}\ndescription: d", "'name' must be text"),
        ("name: x\nwhen: 2020-13-45", "not valid YAML"),
        ("name: x\ndeep: " + "[" * 5000, "not valid YAML"),
        # Explicit tags and huge numbers fail in the conversion, not as YAML errors.
        ("name: x\ndescription: !!bool foo", "not valid YAML"),
        ('name: x\ndescription: !!int ""', "not valid YAML"),
        ("name: x\nwhen: !!timestamp x", "not valid YAML"),
        ("name: x\nscale: " + "1:" * 200 + "1.5", "not valid YAML"),
    ],
)
def test_front_matter_that_cannot_be_read_as_text_is_refused_not_crashed(
    front_matter: str, message: str
) -> None:
    with pytest.raises(SkillImportError, match=message):
        parse_skill_markdown(f"---\n{front_matter}\n---\nbody\n")


def test_a_long_description_is_cut() -> None:
    document = f"---\nname: x\ndescription: {'d' * 60_000}\n---\nbody\n"
    assert len(parse_skill_markdown(document).description) == MAX_SKILL_DESCRIPTION_CHARS
