"""Tier 1 in-process tools for web retrieval and search."""

import anyio
import httpx

from agent_core.context import current_execution_ctx
from agent_core.tools.offload import DEFAULT_OFFLOAD_THRESHOLD
from agent_core.tools.safe_http import UnsafeURLError, safe_get
from agent_core.tools.search_providers import SearchProviderError, provider_from_env
from agent_core.tools.web_content import UnreadableContentError, readable_text

WEB_PAGE_CHARS = 20_000
# Room for the line under a page that names it and says how to read on.
_FOOTER_CHARS = 400
_FOOTER_URL_CHARS = 200


def _page_chars(asked: int) -> int:
    """How long a page may be: what one result holds without being cut to an excerpt, so that
    reading on from each footer reads the whole document."""
    ctx = current_execution_ctx.get()
    result = ctx.policy.output_offload_threshold if ctx else DEFAULT_OFFLOAD_THRESHOLD
    return max(1, min(max(1_000, asked), WEB_PAGE_CHARS, result - _FOOTER_CHARS))


def _page(text: str, url: str, start: int, max_chars: int) -> str:
    """One window of a page's text, saying where it is and how to read on."""
    size = _page_chars(max_chars)
    begin = max(0, start)
    window = text[begin : begin + size]
    end = begin + len(window)
    if begin == 0 and end >= len(text):
        return window
    more = f"call web_fetch with start={end} to continue" if end < len(text) else "end of page"
    return f"{window}\n\n[{url[:_FOOTER_URL_CHARS]}: characters {begin:,}-{end:,} of {len(text):,}; {more}]"


async def web_fetch(
    url: str, timeout_seconds: float = 15.0, start: int = 0, max_chars: int = WEB_PAGE_CHARS
) -> str:
    """Fetch a URL as text: HTML becomes Markdown, other text stays as it is, PDFs are read."""
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        return f"Error: Invalid URL scheme for '{url}'. Only http and https are supported."

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }

    try:
        response, body = await safe_get(clean_url, headers=headers, timeout_seconds=timeout_seconds)
        response.raise_for_status()
    except UnsafeURLError as err:
        return f"Error: refusing to fetch {url}: {err}"
    except httpx.HTTPError as err:
        return f"Error fetching {url}: {err}"

    try:
        # A large page or PDF takes seconds to convert: off the event loop.
        text = await anyio.to_thread.run_sync(
            readable_text,
            body,
            response.headers.get("content-type", ""),
            response.encoding or "utf-8",
        )
    except UnreadableContentError as err:
        return f"Error: {url[:_FOOTER_URL_CHARS]} cannot be read as text: {err}"
    return _page(text, clean_url, start, max_chars)


async def web_search(query: str, max_results: int = 5) -> str:
    """Perform a web search and return structured title, URL, and snippet results."""
    clean_query = query.strip()
    if not clean_query:
        return "Error: Search query cannot be empty."

    try:
        results = await provider_from_env().search(clean_query, max_results)
    except SearchProviderError as err:
        return f"Search unavailable: {err}"
    except httpx.HTTPError as err:
        return f"Search provider unavailable: {err}"

    if not results:
        return f"No search results found for query: '{clean_query}'"

    lines: list[str] = [f"Search results for: '{clean_query}'\n"]
    for i, res in enumerate(results, start=1):
        lines.append(f"{i}. [{res.title}]({res.url})\n   {res.snippet}")

    return "\n\n".join(lines)
