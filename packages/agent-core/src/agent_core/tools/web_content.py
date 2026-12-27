"""A fetched body as text: HTML becomes Markdown, text stays as it is, a PDF is extracted."""

import io
import json

from bs4 import BeautifulSoup
from markdownify import markdownify
from pypdf import PdfReader

MAX_PDF_PAGES = 200
MAX_PDF_TEXT_CHARS = 2_000_000
_HTML_TYPES = ("text/html", "application/xhtml+xml")
# Subtypes outside ``text/`` that are text all the same. Matched whole: "xml" is also part of the
# type of every Office file, which is a zip archive.
_TEXT_SUBTYPES = frozenset(
    "json x-ndjson xml javascript x-javascript ecmascript yaml x-yaml toml x-toml x-sh "
    "x-shellscript x-python sql x-sql".split()
)
_TEXT_SUFFIXES = ("+json", "+xml", "+yaml")
_SNIFFED_BYTES = 4_096


class UnreadableContentError(ValueError):
    """The body is not something that can be read as text."""


def _html(text: str) -> str:
    # Strip script and styling noise before markdown transformation
    soup = BeautifulSoup(text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    return markdownify(str(soup), heading_style="ATX").strip() or text


def _pdf(data: bytes) -> str:
    text: list[str] = []
    size = 0
    try:
        for page in PdfReader(io.BytesIO(data)).pages[:MAX_PDF_PAGES]:
            text.append((page.extract_text() or "").strip())
            size += len(text[-1])
            if size >= MAX_PDF_TEXT_CHARS:
                break
    except Exception as err:
        raise UnreadableContentError(f"not a readable PDF ({type(err).__name__})") from err
    joined = "\n\n".join(part for part in text if part)[:MAX_PDF_TEXT_CHARS]
    if not joined:
        raise UnreadableContentError("the PDF holds no text (a scanned PDF needs OCR)")
    return joined


def _looks_like_html(head: str) -> bool:
    return head.lstrip("\ufeff \t\r\n").lower().startswith(("<!doctype html", "<html"))


def _is_text_type(kind: str) -> bool:
    top, _, subtype = kind.partition("/")
    return top == "text" or subtype in _TEXT_SUBTYPES or subtype.endswith(_TEXT_SUFFIXES)


def readable_text(body: bytes, content_type: str, encoding: str) -> str:
    """``body`` as text by its declared type, else by what it starts with."""
    kind = content_type.split(";", 1)[0].strip().lower()
    if kind == "application/pdf" or body.startswith(b"%PDF-"):
        return _pdf(body)
    declared_text = _is_text_type(kind)
    # A UTF-16 text is full of null bytes; anything undeclared holding one is binary.
    if not declared_text and b"\0" in body[:_SNIFFED_BYTES]:
        raise UnreadableContentError(f"binary content ({kind or 'no content type'})")
    text = body.decode(encoding, errors="replace")
    if kind in _HTML_TYPES or (not declared_text and _looks_like_html(text[:_SNIFFED_BYTES])):
        return _html(text)
    if "json" in kind:
        try:
            return json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except json.JSONDecodeError:
            return text
    return text
