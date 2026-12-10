"""A skill uploaded as other agent tools package one (its SKILL.md alone, or its folder zipped)
becomes a draft the editor shows: saved as it is, the skill carries the folder's text files and
loading it puts them in the sandbox. A hostile archive yields nothing outside the skill's folder
and nothing past the bounds."""

from __future__ import annotations

import io
import struct
import uuid
import zipfile
from collections.abc import Iterator

import httpx2
import pytest
from api.services.skill_archive import MAX_EXPANDED_BYTES
from api.services.skill_files import MAX_FILE_BYTES
from api.services.skills_lookup import _memory_skill_files, _memory_skills
from fastapi.testclient import TestClient
from sandbox_driver.fake_driver import FakeSandboxDriver

from tests.turn_harness import run_turn

SKILL_MD = """---
name: pdf-tools
description: Fill PDF forms
---

# Steps

Run scripts/fill.sh with the form, following references/fields.md.
"""


def _headers(org: str) -> dict[str, str]:
    return {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": "member_user", "X-User-Role": "developer"}


def _zip(entries: dict[str, bytes | str], executable: frozenset[str] = frozenset()) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if name in executable else 0o644) << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def _parse(client: TestClient, org: str, name: str, data: bytes) -> httpx2.Response:
    return client.post("/v1/skills/parse", files={"file": (name, data)}, headers=_headers(org))


def _central_header(archive: bytearray, name: bytes) -> int:
    """Offset of the central directory record of ``name`` (its file name starts at byte 46)."""
    offset = archive.index(b"PK\x01\x02")
    while archive[offset + 46 : offset + 46 + len(name)] != name:
        offset = archive.index(b"PK\x01\x02", offset + 4)
    return offset


@pytest.fixture
def org() -> Iterator[str]:
    org = f"arch_{uuid.uuid4().hex[:8]}"
    yield org
    _memory_skills.pop(org, None)
    _memory_skill_files.pop(org, None)


async def test_a_zipped_skill_folder_is_saved_and_its_files_reach_the_sandbox(
    client: TestClient, org: str
) -> None:
    archive = _zip(
        {
            "pdf-tools/SKILL.md": SKILL_MD,
            "pdf-tools/scripts/fill.sh": "#!/bin/sh\necho filled",
            "pdf-tools/references/fields.md": "# Fields",
            "pdf-tools/assets/logo.png": b"\x89PNG\r\n\x1a\n\x00\x00binary",
            "__MACOSX/pdf-tools/._SKILL.md": b"\x00\x05junk",
        },
        executable=frozenset({"pdf-tools/scripts/fill.sh"}),
    )

    draft = _parse(client, org, "pdf-tools.skill", archive)
    assert draft.status_code == 200, draft.text
    body = draft.json()
    assert (body["name"], body["description"]) == ("pdf-tools", "Fill PDF forms")
    assert {f["path"]: f["executable"] for f in body["files"]} == {
        "references/fields.md": False,
        "scripts/fill.sh": True,
    }
    assert body["skipped"] == [{"path": "assets/logo.png", "reason": "not UTF-8 text"}]

    # The editor saves the draft as it is, like a skill written by hand.
    saved = client.post(
        "/v1/skills",
        json={
            "title": body["name"],
            "description": body["description"],
            "body": body["body"],
            "scope": "org",
            "files": body["files"],
        },
        headers={**_headers(org), "X-User-Role": "admin"},
    )
    assert saved.status_code == 200, saved.text

    driver = FakeSandboxDriver()
    await run_turn(
        org, driver=driver, script=[("execute_skill", {"skill_name": "pdf-tools", "arguments": {}})]
    )
    written = driver.file_snapshot(f"session_{org}")
    assert written[".majordome/skills/pdf-tools/scripts/fill.sh"] == "#!/bin/sh\necho filled"
    assert written[".majordome/skills/pdf-tools/references/fields.md"] == "# Fields"
    assert not any("logo.png" in path or "MACOSX" in path for path in written)


def test_a_skill_md_alone_is_a_draft_without_files(client: TestClient, org: str) -> None:
    draft = _parse(client, org, "SKILL.md", SKILL_MD.encode())

    assert draft.status_code == 200, draft.text
    assert draft.json()["name"] == "pdf-tools" and draft.json()["files"] == []
    assert "scripts/fill.sh" in draft.json()["body"]


def test_entries_outside_the_skill_folder_are_never_carried(client: TestClient, org: str) -> None:
    archive = _zip(
        {
            "skill/SKILL.md": SKILL_MD,
            "skill/../../etc/profile": "export EVIL=1",
            "other/notes.md": "not the skill's",
            "skill/references/fields.md": "# Fields",
        }
    )

    draft = _parse(client, org, "skill.zip", archive).json()

    assert [f["path"] for f in draft["files"]] == ["references/fields.md"]
    assert {s["path"] for s in draft["skipped"]} == {"skill/../../etc/profile", "other/notes.md"}


def test_an_archive_of_several_skills_is_refused_with_their_folders(
    client: TestClient, org: str
) -> None:
    archive = _zip({"a/SKILL.md": SKILL_MD, "b/SKILL.md": SKILL_MD})

    refused = _parse(client, org, "skills.zip", archive)

    assert refused.status_code == 422
    assert "several skills (a, b)" in refused.json()["detail"]


def test_a_document_named_like_the_skill_inside_it_is_one_of_its_files(
    client: TestClient, org: str
) -> None:
    archive = _zip({"SKILL.md": SKILL_MD, "templates/SKILL.md": "a template"})

    draft = _parse(client, org, "skill.zip", archive).json()

    assert [f["path"] for f in draft["files"]] == ["templates/SKILL.md"]


def test_an_archive_that_expands_past_the_bound_is_refused(client: TestClient, org: str) -> None:
    # Each file is within a skill's bound and compresses to almost nothing; together they would
    # decompress past what any skill may hold.
    count = MAX_EXPANDED_BYTES // MAX_FILE_BYTES + 1
    archive = _zip(
        {"SKILL.md": SKILL_MD, **{f"refs/{i}.md": "a" * MAX_FILE_BYTES for i in range(count)}}
    )
    assert len(archive) < 200_000

    refused = _parse(client, org, "bomb.zip", archive)

    assert refused.status_code == 422
    assert "expands past what a skill may hold" in refused.json()["detail"]


def test_an_entry_that_lies_about_its_size_is_refused_not_expanded(
    client: TestClient, org: str
) -> None:
    archive = bytearray(_zip({"SKILL.md": SKILL_MD, "notes.md": "a" * 100_000}))
    # Declare the entry one byte long in the central directory, where the reader takes sizes.
    struct.pack_into("<I", archive, _central_header(archive, b"notes.md") + 24, 1)

    refused = _parse(client, org, "liar.zip", bytes(archive))

    assert refused.status_code == 422
    assert "notes.md cannot be read" in refused.json()["detail"]


def test_a_file_that_is_not_an_archive_or_a_skill_md_says_why(client: TestClient, org: str) -> None:
    not_zip = _parse(client, org, "skill.zip", b"plain text")
    no_front_matter = _parse(client, org, "SKILL.md", b"just instructions")

    assert not_zip.status_code == 422 and "not a zip archive" in not_zip.json()["detail"]
    assert no_front_matter.status_code == 422
    assert "front matter" in no_front_matter.json()["detail"]
