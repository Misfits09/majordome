"""Documents imported from outside: whole when they fit, cut with a word when they do not, and
never at the price of the API that reads them."""

from __future__ import annotations

import asyncio
import base64
import time
import zlib

import httpx
import pytest
from api.services import knowledge_import, pdf_text
from api.services.knowledge_import import KnowledgeImportError, import_site, import_url


def _pdf(contents: list[bytes], *, padding: int = 0) -> bytes:
    """A PDF with one page per content stream, and ``padding`` bytes no page refers to."""
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    kids = b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(len(contents)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(contents)),
        font,
    ]
    for number, content in enumerate(contents):
        packed = zlib.compress(content)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (5 + 2 * number)
        )
        objects.append(
            b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream" % (len(packed), packed)
        )
    objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (padding, b"0" * padding))
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    return bytes(out + b"startxref\n%d\n%%%%EOF" % table)


def _said(text: str) -> bytes:
    return b"BT /F1 12 Tf 10 100 Td (%s) Tj ET" % text.encode()


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, bytes]]:
    """What each address serves, cut where the caller asks, as the real client does."""
    served: dict[str, tuple[str, bytes]] = {}

    async def get(url: str, *, max_bytes: int) -> tuple[httpx.Response, bytes]:
        kind, body = served[url]
        return httpx.Response(200, headers={"content-type": kind}), body[:max_bytes]

    monkeypatch.setattr(knowledge_import, "safe_get", get)
    return served


@pytest.mark.parametrize("kind", ["application/pdf", "application/octet-stream"])
async def test_a_linked_pdf_over_two_megabytes_is_read_whole(
    web: dict[str, tuple[str, bytes]], kind: str
) -> None:
    web["https://x.example/get?id=1"] = (
        kind,
        _pdf([_said("First page"), _said("Last page")], padding=5_000_000),
    )
    (document,) = await import_url("https://x.example/get?id=1")
    assert document.content == "First page\n\nLast page" and document.notice == ""


async def test_what_was_left_out_is_said(
    web: dict[str, tuple[str, bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(knowledge_import, "MAX_PDF_PAGES", 2)
    web["https://x.example/a.pdf"] = ("application/pdf", _pdf([_said(str(n)) for n in range(3)]))
    (document,) = await import_url("https://x.example/a.pdf")
    assert document.content == "0\n\n1" and "first 2 pages" in document.notice

    web["https://x.example/long"] = ("text/html", b"<p>start</p>" + b"x" * 3_000_000)
    (page,) = await import_url("https://x.example/long")
    assert page.content.startswith("start") and "larger than 2 MB" in page.notice

    web["https://x.example/d/"] = ("text/html", b"<p>A</p><a href='b'>B</a><a href='c'>C</a>")
    web["https://x.example/d/b"] = web["https://x.example/d/c"] = ("text/html", b"<p>B</p>")
    assert "after 2 pages" in (await import_site("https://x.example/d/", 2))[-1].notice
    assert not any(d.notice for d in await import_site("https://x.example/d/"))


async def test_a_pdf_made_to_take_minutes_ends_its_own_import_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pdf_text, "TIMEOUT_SECONDS", 2)
    bomb = _pdf([b"BT /F1 12 Tf " + b"(a) Tj " * 6_000_000 + b"ET"])
    assert len(bomb) < 200_000
    longest = 0.0

    async def heartbeat() -> None:
        nonlocal longest
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.02)
            longest = max(longest, time.monotonic() - before)

    beating = asyncio.create_task(heartbeat())
    with pytest.raises(KnowledgeImportError, match="took more than 2 seconds"):
        await knowledge_import.pdf_from_base64(base64.b64encode(bomb).decode(), "bomb.pdf")
    beating.cancel()
    assert longest < 1, "the API went on answering"


@pytest.mark.parametrize(
    ("data", "reason"),
    [(_pdf([b""]), "no text"), (b"%PDF-1.4 nothing", "Not a readable PDF"), (b"", "Not a read")],
)
async def test_a_pdf_that_holds_nothing_says_why(data: bytes, reason: str) -> None:
    with pytest.raises(KnowledgeImportError, match=reason):
        await knowledge_import.pdf_from_base64(base64.b64encode(data).decode(), "a.pdf")
    with pytest.raises(KnowledgeImportError, match="base64"):
        await knowledge_import.pdf_from_base64("not base64!", "a.pdf")
