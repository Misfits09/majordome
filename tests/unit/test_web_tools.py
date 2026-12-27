"""What the agent reads of a fetched page, and of a search that was refused."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx
import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.dispatcher import ToolDispatcher
from agent_core.tools import tier1
from agent_core.tools.registry import ToolRegistry

from specifications.interfaces.agent import TurnPolicy


def _serving(monkeypatch: pytest.MonkeyPatch, content_type: str, body: bytes) -> None:
    async def fake_safe_get(url: str, **_: object) -> tuple[httpx.Response, bytes]:
        response = httpx.Response(
            200, headers={"content-type": content_type}, request=httpx.Request("GET", url)
        )
        return response, body

    monkeypatch.setattr(tier1, "safe_get", fake_safe_get)


def _pdf(text: str) -> bytes:
    """A one-page PDF that writes ``text``."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, obj)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        start,
    )
    return bytes(out)


SOURCE = "class A:\n    def f(self, y_name):\n        return List<T>(x * 2)\n"


@pytest.mark.parametrize("content_type", ["text/plain; charset=utf-8", "text/markdown", ""])
async def test_code_and_text_are_returned_as_they_are(
    monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    _serving(monkeypatch, content_type, SOURCE.encode())

    assert await tier1.web_fetch("https://x.test/a.py") == SOURCE


async def test_html_becomes_markdown_and_a_pdf_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    _serving(monkeypatch, "text/html", b"<h1>Title</h1><script>no()</script><p>Body</p>")
    assert (await tier1.web_fetch("https://x.test/a")).split() == ["#", "Title", "Body"]

    _serving(monkeypatch, "application/pdf", _pdf("Retention is thirty days"))
    assert await tier1.web_fetch("https://x.test/a.pdf") == "Retention is thirty days"

    _serving(monkeypatch, "application/octet-stream", b"\x00\x01\x02binary")
    refused = await tier1.web_fetch("https://x.test/a.bin")
    assert refused.startswith("Error:") and "binary content" in refused


@pytest.mark.parametrize("office", ["wordprocessingml.document", "spreadsheetml.sheet"])
async def test_an_office_file_is_named_unreadable_not_returned_as_bytes(
    monkeypatch: pytest.MonkeyPatch, office: str
) -> None:
    kind = f"application/vnd.openxmlformats-officedocument.{office}"
    _serving(monkeypatch, kind, b"PK\x03\x04\x14\x00\x06\x00[Content_Types].xml")

    refused = await tier1.web_fetch("https://x.test/a")

    assert refused.startswith("Error:") and f"binary content ({kind})" in refused

    _serving(monkeypatch, "image/svg+xml", SOURCE.encode())
    assert await tier1.web_fetch("https://x.test/a.svg") == SOURCE


@pytest.mark.parametrize("threshold", [6_000, 20_000])
async def test_following_the_footers_reads_the_whole_page(
    monkeypatch: pytest.MonkeyPatch, threshold: int
) -> None:
    page = "".join(f"word{n:05d} " for n in range(9_000))
    _serving(monkeypatch, "text/plain", page.encode())
    registry = ToolRegistry(driver=None, session_id="s_web")
    queue: asyncio.Queue[Any] = asyncio.Queue()
    token = current_execution_ctx.set(
        ExecutionContext(
            session_id="s_web",
            event_queue=queue,
            parent_model="m",
            policy=TurnPolicy(output_offload_threshold=threshold),
        )
    )
    read, start = "", 0
    try:
        while start is not None:
            arguments = json.dumps({"url": "https://x.test/" + "p" * 3_000, "start": start})
            call = {"id": f"c{start}", "name": "web_fetch", "arguments": arguments}
            _, _, shown, _ = await ToolDispatcher(registry).execute_single_tool(
                "s_web", call, queue
            )
            assert len(shown) <= threshold
            body, _, footer = shown.rpartition("\n\n[")
            read += body
            following = re.search(r"start=(\d+) to continue", footer)
            start = int(following[1]) if following else None
    finally:
        current_execution_ctx.reset(token)

    assert read == page
