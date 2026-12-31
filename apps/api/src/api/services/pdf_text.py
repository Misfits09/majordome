"""The text of a PDF, read in a process of its own.

A small file can hold pages that take minutes to lay out or gigabytes to unpack. In the API's own
process that stops every session of the replica; here it ends one import. Run by its path, with no
environment: this file imports nothing of the platform.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
from dataclasses import dataclass

TIMEOUT_SECONDS = 60
MEMORY_BYTES = 1024 * 1024 * 1024
MAX_AT_ONCE = 2
_slots = asyncio.Semaphore(MAX_AT_ONCE)


class PdfError(ValueError):
    """A PDF that cannot be read; the message says why."""


@dataclass(frozen=True)
class PdfText:
    text: str
    pages: int
    # Pages or text beyond the limits were left out.
    cut: bool


async def read_pdf(data: bytes, *, max_pages: int, max_chars: int) -> PdfText:
    async with _slots:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", __file__, str(max_pages), str(max_chars),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
        )  # fmt: skip
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                output, _ = await process.communicate(data)
        except TimeoutError as err:
            raise PdfError(f"The PDF took more than {TIMEOUT_SECONDS} seconds to read") from err
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    try:
        answer = json.loads(output)
    except ValueError as err:
        # Ended without a word: out of memory, or a crash of the parser.
        raise PdfError("The PDF needs too much memory to read") from err
    if error := answer.get("error"):
        raise PdfError(f"Not a readable PDF: {error}")
    return PdfText(answer["text"], answer["pages"], answer["cut"])


def _limit_resources() -> None:  # pragma: no cover (child process)
    import resource

    for limit, value in (
        (resource.RLIMIT_AS, MEMORY_BYTES),
        (resource.RLIMIT_CPU, TIMEOUT_SECONDS),
        (resource.RLIMIT_CORE, 0),
    ):
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):
            pass  # macOS takes no address-space limit; the time limit still holds.


def _extract(
    data: bytes, max_pages: int, max_chars: int
) -> dict[str, object]:  # pragma: no cover (child process)
    from pypdf import PdfReader

    pages = PdfReader(io.BytesIO(data)).pages
    texts: list[str] = []
    length = read = 0
    for page in pages:
        if read == max_pages or length > max_chars:
            break
        read += 1
        if text := (page.extract_text() or "").strip():
            texts.append(text)
            length += len(text) + 2
    whole = "\n\n".join(texts)
    cut = read < len(pages) or len(whole) > max_chars
    return {"text": whole[:max_chars], "pages": read, "cut": cut}


def _main() -> None:  # pragma: no cover (child process)
    _limit_resources()
    try:
        answer = _extract(sys.stdin.buffer.read(), int(sys.argv[1]), int(sys.argv[2]))
    except MemoryError:
        sys.exit(1)
    except Exception as err:
        answer = {"error": str(err)[:300] or type(err).__name__}
    # A lone surrogate from a damaged font table has no UTF-8 form; JSON escapes it.
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    _main()
