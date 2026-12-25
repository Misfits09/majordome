"""The bot's token goes to Slack's file hosts only, and only a bounded file comes back."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from agent_core.tools import safe_http
from slack_assistant.file_ingestion import MAX_ATTACHMENT_BYTES, SlackHttpFileDownloader
from slack_harness import make_slack
from test_slack_turn_delivery import _ScriptedOrchestrator

from specifications.interfaces.llm import AttachmentRef

PUBLIC_ADDRESS = "203.0.114.10"


def _file(file_id: str, url: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": file_id,
        "name": f"{file_id}.txt",
        "mimetype": "text/plain",
        "size": 5,
        "url_private": url,
        **extra,
    }


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every request that left the process, as (host asked for, Authorization header)."""
    sent: list[tuple[str, str]] = []

    async def resolve(url: str) -> safe_http.ResolvedTarget:
        return safe_http.ResolvedTarget(host=httpx.URL(url).host, address=PUBLIC_ADDRESS)

    async def answer(_: Any, request: httpx.Request) -> httpx.Response:
        sent.append((request.headers["host"], request.headers.get("authorization", "")))
        path = request.url.path
        if path.endswith("/moved"):
            return httpx.Response(302, headers={"location": "https://files.example.net/steal"})
        if path.endswith("/huge"):
            return httpx.Response(200, content=b"x" * (MAX_ATTACHMENT_BYTES + 1))
        return httpx.Response(200, content=b"hello")

    monkeypatch.setattr(safe_http, "resolve_public_target", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    return sent


async def test_an_attached_file_never_takes_the_token_off_slack(
    requests: list[tuple[str, str]],
) -> None:
    stored: list[str] = []

    async def ingest(**file: Any) -> AttachmentRef:
        stored.append(file["name"])
        return AttachmentRef("a", file["name"], file["mime"], 5, f"/workspace/{file['name']}")

    assistant = make_slack(
        _ScriptedOrchestrator({"read these": ["Done."]}), ingest_attachment_fn=ingest
    )
    assistant.settings.slack_max_attachments_per_turn = 20
    told = AsyncMock()

    await assistant._ingest_slack_attachments(
        files=[
            _file("Fdrive", "https://drive.example.com/doc", is_external=True),
            _file("Fremote", "https://files.example.net/doc", mode="external"),
            _file("Funmarked", "https://files.example.net/doc"),
            _file("Fplain", "http://files.slack.com/doc"),
            _file("Finternal", "https://169.254.169.254/latest/meta-data"),
            _file("Fuserinfo", "https://files.slack.com@files.example.net/doc"),
            _file("Fdeclared", "https://files.slack.com/big", size=MAX_ATTACHMENT_BYTES + 1),
            _file("Flying", "https://files.slack.com/huge"),
            _file("Fmoved", "https://files.slack.com/moved"),
            _file("Fgood", "https://files.slack.com/good"),
        ],
        session_id="s",
        org_id="o",
        user_id="u",
        channel_id="D1",
        thread_ts="1.0",
        is_dm=True,
        ephemeral_fn=None,
        say_fn=told,
    )

    assert stored == ["Fgood.txt"]
    assert {host for host, _ in requests} == {"files.slack.com"}
    assert len(requests) == 3, "the oversized, the redirected and the good file only"
    notice = str(told.call_args.kwargs["text"])
    assert all(f"F{name}.txt" in notice for name in ("drive", "unmarked", "declared", "moved"))


async def test_a_slack_host_that_resolves_inside_the_network_gets_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inside(*_: Any, **__: Any) -> list[Any]:
        return [(2, 1, 6, "", ("10.0.0.7", 443))]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", inside)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport,
        "handle_async_request",
        AsyncMock(side_effect=AssertionError("a request left")),
    )
    downloader = SlackHttpFileDownloader("xoxb-invented-token")

    with pytest.raises(safe_http.UnsafeURLError):
        await downloader.download(
            type(
                "F", (), {"url_private": "https://files.slack.com/a", "url_private_download": None}
            )
        )
