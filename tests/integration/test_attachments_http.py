"""HTTP integration test for the attachment endpoints.

Exercises the real ASGI surface with the in-memory store: a multipart upload returns the
metadata the cockpit needs, signed retrieval serves the stored bytes, a rejected type is
a visible 422, and another tenant cannot download the session's attachment.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.main import app
from api.routers.attachments import router as attachments_router
from api.services.attachments import AttachmentService
from api.store import InMemorySessionStore
from httpx import ASGITransport, AsyncClient

from specifications.interfaces.llm import ChatMessage

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082"
)

HEADERS = {
    "X-Tenant-Org-Id": "default_org",
    "X-Tenant-User-Id": "dev_user",
    "X-User-Role": "developer",
}
OTHER_TENANT = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "test_user",
    "X-User-Role": "developer",
}


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> AsyncIterator[AsyncClient]:
    monkeypatch.setenv("MAJORDOME_ATTACHMENTS_DIR", str(tmp_path))
    app.state.session_store = InMemorySessionStore()
    app.state.attachment_service = AttachmentService(None)
    if not any(
        getattr(route, "path", "") == "/v1/sessions/{session_id}/attachments"
        for route in app.routes
    ):
        # api.main wires this router separately; until that lands the endpoint would 404.
        app.include_router(attachments_router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def _create_session(client: AsyncClient, headers: dict[str, str]) -> str:
    res = await client.post(
        "/v1/sessions", json={"title": "Attachment HTTP Mission"}, headers=headers
    )
    assert res.status_code in (200, 201), res.text
    return str(res.json()["session_id"])


@pytest.mark.asyncio
async def test_upload_returns_metadata_and_preview(client: AsyncClient) -> None:
    session_id = await _create_session(client, HEADERS)

    res = await client.post(
        f"/v1/sessions/{session_id}/attachments",
        files={"file": ("screenshot.png", PNG_BYTES, "image/png")},
        headers=HEADERS,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["name"] == "screenshot.png"
    assert body["mime"] == "image/png"
    assert body["size"] == len(PNG_BYTES)
    assert body["workspace_path"].startswith("/workspace/.attachments/")
    assert body["preview"].startswith("data:image/png;base64,")

    # Signed retrieval serves the exact bytes back.
    download = await client.get(
        f"/v1/sessions/{session_id}/attachments/{body['attachment_id']}",
        params={"token": body["retrieval_token"]},
        headers=HEADERS,
    )
    assert download.status_code == 200
    assert download.content == PNG_BYTES

    # A wrong token is rejected.
    bad = await client.get(
        f"/v1/sessions/{session_id}/attachments/{body['attachment_id']}",
        params={"token": "forged"},
        headers=HEADERS,
    )
    assert bad.status_code == 403


@pytest.mark.asyncio
async def test_rejected_upload_is_a_visible_422(client: AsyncClient) -> None:
    session_id = await _create_session(client, HEADERS)
    res = await client.post(
        f"/v1/sessions/{session_id}/attachments",
        files={"file": ("payload.exe", b"MZ", "application/x-msdownload")},
        headers=HEADERS,
    )
    assert res.status_code == 422
    assert "Unsupported attachment type" in res.text


@pytest.mark.asyncio
async def test_other_tenant_cannot_download(client: AsyncClient) -> None:
    session_id = await _create_session(client, HEADERS)
    upload = await client.post(
        f"/v1/sessions/{session_id}/attachments",
        files={"file": ("screenshot.png", PNG_BYTES, "image/png")},
        headers=HEADERS,
    )
    body = upload.json()

    res = await client.get(
        f"/v1/sessions/{session_id}/attachments/{body['attachment_id']}",
        params={"token": body["retrieval_token"]},
        headers=OTHER_TENANT,
    )
    assert res.status_code in (403, 404)


@pytest.mark.asyncio
async def test_attachment_on_missing_session_returns_404(client: AsyncClient) -> None:
    res = await client.post(
        "/v1/sessions/sess_does_not_exist/attachments",
        files={"file": ("a.log", b"x", "text/plain")},
        headers=HEADERS,
    )
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_a_reloaded_conversation_and_its_fork_open_the_files_their_messages_name(
    client: AsyncClient,
) -> None:
    session_id = await _create_session(client, HEADERS)
    sent = {}
    for name, mime, content in (
        ("pic.png", "image/png", PNG_BYTES),
        ("report.pdf", "application/pdf", b"%PDF-1.4 not really"),
    ):
        uploaded = await client.post(
            f"/v1/sessions/{session_id}/attachments",
            files={"file": (name, content, mime)},
            headers=HEADERS,
        )
        sent[uploaded.json()["attachment_id"]] = content

    def remember(record: Any) -> None:
        record.conversation_history = [
            ChatMessage(
                role="user",
                content="look at these",
                files=[{"id": i, "name": "f", "mime": "m", "size": 1} for i in sent],
            )
        ]

    await app.state.session_store.mutate_session(session_id, "default_org", remember)
    forked = await client.post(f"/v1/sessions/{session_id}/fork", json={}, headers=HEADERS)
    assert forked.status_code == 200, forked.text

    for conversation in (session_id, forked.json()["session_id"]):
        record = (await client.get(f"/v1/sessions/{conversation}", headers=HEADERS)).json()
        named = [f["id"] for f in record["conversation_history"][0]["files"]]
        listed = await client.get(f"/v1/sessions/{conversation}/attachments", headers=HEADERS)
        tokens = {a["attachment_id"]: a["retrieval_token"] for a in listed.json()["attachments"]}
        opened = []
        for attachment_id in named:
            downloaded = await client.get(
                f"/v1/sessions/{conversation}/attachments/{attachment_id}",
                params={"token": tokens[attachment_id]},
                headers=HEADERS,
            )
            assert downloaded.status_code == 200, downloaded.text
            opened.append(downloaded.content)
        assert opened == list(sent.values())
        stranger = await client.get(
            f"/v1/sessions/{conversation}/attachments", headers=OTHER_TENANT
        )
        assert stranger.status_code in (403, 404)


@pytest.mark.asyncio
async def test_a_document_recorded_without_its_id_opens_after_a_reload_and_in_a_fork(
    client: AsyncClient,
) -> None:
    session_id = await _create_session(client, HEADERS)
    content = b"%PDF-1.4 kept since before"
    uploaded = (
        await client.post(
            f"/v1/sessions/{session_id}/attachments",
            files={"file": ("spec.pdf", content, "application/pdf")},
            headers=HEADERS,
        )
    ).json()

    def remember(record: Any) -> None:
        named = {"id": None, "mime": "application/pdf"}
        record.conversation_history = [
            ChatMessage(
                role="user",
                content="read it",
                files=[
                    {**named, "name": "spec.pdf", "size": uploaded["size"]},
                    {**named, "name": "gone.pdf", "size": 3},
                ],
            )
        ]

    await app.state.session_store.mutate_session(session_id, "default_org", remember)
    forked = await client.post(f"/v1/sessions/{session_id}/fork", json={}, headers=HEADERS)
    assert forked.status_code == 200, forked.text

    for conversation in (session_id, forked.json()["session_id"]):
        url = f"/v1/sessions/{conversation}"
        whole = (await client.get(url, headers=HEADERS)).json()["conversation_history"]
        page = (await client.get(f"{url}/messages", headers=HEADERS)).json()["messages"]
        listed = (await client.get(f"{url}/attachments", headers=HEADERS)).json()["attachments"]
        tokens = {a["attachment_id"]: a["retrieval_token"] for a in listed}
        for messages in (whole, page):
            found, gone = (f["id"] for f in messages[0]["files"])
            assert gone is None
            downloaded = await client.get(
                f"{url}/attachments/{found}", params={"token": tokens[found]}, headers=HEADERS
            )
            assert downloaded.content == content
