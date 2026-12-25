"""What the agent wrote and what somebody uploaded never runs on the cockpit's origin."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from api.main import app
from api.services.artifacts import get_artifact_store
from fastapi.testclient import TestClient

from specifications.interfaces.session import SessionArtifact

HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "member_user",
    "X-User-Role": "member",
}
SCRIPT = "<script>fetch('/v1/me/api-tokens',{method:'POST'})</script>"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app, headers=HEADERS) as c:
        yield c


def _session(client: TestClient) -> str:
    return str(client.post("/v1/sessions", json={"title": "t"}).json()["session_id"])


def _cannot_run(response: Any) -> None:
    assert response.status_code == 200, response.text
    assert response.headers["content-security-policy"] == "sandbox"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("kind", ["html", "markdown", "json", "code"])
def test_an_artifact_downloads_instead_of_opening(client: TestClient, kind: str) -> None:
    session_id = _session(client)
    artifact = SessionArtifact(
        id=f"art_{kind}_{session_id[-8:]}",
        session_id=session_id,
        tenant_org_id="test_org",
        title="Report",
        filename='re"port\r\n.html',
        artifact_type=kind,
        content=SCRIPT,
    )
    store = get_artifact_store(getattr(app.state, "db_manager", None))
    client.portal.call(store.create_artifact, artifact)  # type: ignore[union-attr]

    raw = client.get(f"/v1/sessions/{session_id}/artifacts/{artifact.id}/raw")

    _cannot_run(raw)
    disposition = raw.headers["content-disposition"]
    assert disposition == "attachment; filename*=utf-8''re%22port%0D%0A.html"
    assert raw.text == SCRIPT


@pytest.mark.parametrize(
    ("name", "mime", "shown"),
    [
        ("page.html", "text/html", False),
        ("notes.md", "application/xhtml+xml", False),
        ("page.txt", "TEXT/HTML; charset=utf-8", False),
        ("shot.png", "image/png", True),
    ],
)
def test_an_upload_is_shown_only_when_it_is_an_image(
    client: TestClient, name: str, mime: str, shown: bool
) -> None:
    session_id = _session(client)
    uploaded = client.post(
        f"/v1/sessions/{session_id}/attachments", files={"file": (name, SCRIPT, mime)}
    )
    assert uploaded.status_code == 200, uploaded.text
    stored = uploaded.json()

    got = client.get(
        f"/v1/sessions/{session_id}/attachments/{stored['attachment_id']}",
        params={"token": stored["retrieval_token"]},
    )

    _cannot_run(got)
    assert ("content-disposition" not in got.headers) is shown
