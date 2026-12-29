"""HTTP access to GitHub for the agent's GitHub tools, with failures phrased for the agent.

Every call runs on the platform with a credential the tools hold (``GithubAccess``): the token
never appears in an argument, a result or an event. Results are compact text the model reads.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from specifications.interfaces.agent import GithubAccess
from specifications.interfaces.automation import marked_comment

TIMEOUT_SECONDS = 20.0
MAX_PAGES = 5


class GithubError(Exception):
    """A failure already phrased for the agent."""

    def __init__(self, message: str, *, denied: bool = False) -> None:
        super().__init__(message)
        # The credential may not read this at all, as opposed to a failure that may pass.
        self.denied = denied


def headers(access: GithubAccess, accept: str = "application/vnd.github+json") -> dict[str, str]:
    result = {
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "majordome-agent",
    }
    if access.token:
        result["Authorization"] = f"Bearer {access.token}"
    return result


def _explain(response: httpx.Response, access: GithubAccess) -> str:
    status = response.status_code
    if status == 404:
        return (
            "Not found, or not visible to the credential this session has"
            + ("" if access.token else " (no GitHub credential: public data only)")
            + "."
        )
    if status in (401, 403):
        if response.headers.get("x-ratelimit-remaining") == "0":
            reset = response.headers.get("x-ratelimit-reset", "")
            return f"GitHub's rate limit is exhausted (resets at epoch {reset}); wait or narrow the work."
        if "retry-after" in response.headers:
            return f"GitHub asked to slow down (secondary rate limit); retry after {response.headers['retry-after']}s."
        return (
            "GitHub refused: the credential is missing or not allowed to do this "
            f"({access.actor or 'no credential'}). Do not retry or hunt for tokens; say what you "
            "could not do."
        )
    detail = response.text.strip()[:400]
    return f"GitHub answered HTTP {status}: {detail}"


def _is_denial(response: httpx.Response) -> bool:
    limited = (
        "retry-after" in response.headers or response.headers.get("x-ratelimit-remaining") == "0"
    )
    return response.status_code in (403, 404) and not limited


# Where a comment or a review is posted: every one carries the platform's mark, whichever tool
# posts it, so that it starts no mission (``marked_comment``).
_COMMENTS = re.compile(
    r"^/repos/[^/]+/[^/]+/(issues/\d+/comments|commits/[^/]+/comments|"
    r"pulls/\d+/(comments(/\d+/replies)?|reviews(/\d+/events)?))$",
    re.IGNORECASE,
)


def _as_the_platform(body: Any) -> Any:
    if not isinstance(body, dict):
        return body
    sent = dict(body)
    if isinstance(sent.get("body"), str):
        sent["body"] = marked_comment(sent["body"])
    if isinstance(sent.get("comments"), list):
        sent["comments"] = [_as_the_platform(comment) for comment in sent["comments"]]
    return sent


async def request(
    access: GithubAccess,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: Any = None,
    accept: str = "application/vnd.github+json",
) -> Any:
    """One REST call; the decoded JSON (or text for non-JSON media types), or ``GithubError``."""
    url = f"{access.api_url.rstrip('/')}{path}"
    if method.upper() == "POST" and _COMMENTS.match(path.split("?", 1)[0].rstrip("/")):
        body = _as_the_platform(body)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=True) as client:
            response = await client.request(
                method, url, headers=headers(access, accept), params=params, json=body
            )
    except httpx.HTTPError as err:
        raise GithubError(f"Could not reach GitHub ({type(err).__name__}).") from err
    if response.status_code >= 400:
        raise GithubError(_explain(response, access), denied=_is_denial(response))
    if not response.content:
        return None
    if "json" in response.headers.get("content-type", ""):
        return response.json()
    return response.text


async def paginate(
    access: GithubAccess, path: str, params: dict[str, Any] | None = None, pages: int = MAX_PAGES
) -> list[Any]:
    """Up to ``pages`` pages of a list endpoint (100 items each)."""
    items: list[Any] = []
    for page in range(1, max(1, min(pages, MAX_PAGES)) + 1):
        batch = await request(
            access, "GET", path, params={**(params or {}), "per_page": 100, "page": page}
        )
        if not isinstance(batch, list):
            return [batch]
        items.extend(batch)
        if len(batch) < 100:
            break
    return items


async def latest_comments(
    access: GithubAccess, path: str, total: int | None, count: int = 5
) -> tuple[list[Any], int]:
    """The newest ``count`` comments of a discussion GitHub lists oldest first, and how many
    there are: read from its last page, which ``total`` names."""
    if total is None:
        found = await paginate(access, path)
        return found[-count:], len(found)
    last = max(1, -(-total // 100))
    found = []
    for page in range(last, 0, -1):
        params = {"per_page": 100, "page": page}
        found = (await request(access, "GET", path, params=params) or []) + found
        if len(found) >= count:
            break
    return found[-count:], max(total, len(found))


def page_footer(noun: str, page: int, per_page: int, shown: int, total: int | None) -> str:
    """Where a page sits, and how to read the next one when there is more."""
    first = (page - 1) * per_page + 1
    if total is None:
        more = f"; page={page + 1} for more" if shown == per_page else ""
        return f"[{noun} {first}-{first + shown - 1}; page {page}{more}]"
    pages = max(1, -(-total // per_page))
    more = f"; page={page + 1} for more" if page < pages else ""
    return f"[{noun} {first}-{first + shown - 1} of {total}; page {page} of {pages}{more}]"


def graphql_url(api_url: str) -> str:
    base = api_url.rstrip("/")
    return base[: -len("/v3")] + "/graphql" if base.endswith("/api/v3") else f"{base}/graphql"


async def graphql(access: GithubAccess, query: str, variables: dict[str, Any] | None = None) -> Any:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.post(
                graphql_url(access.api_url),
                headers=headers(access),
                json={"query": query, "variables": variables or {}},
            )
    except httpx.HTTPError as err:
        raise GithubError(f"Could not reach GitHub ({type(err).__name__}).") from err
    if response.status_code >= 400:
        raise GithubError(_explain(response, access))
    payload = response.json()
    if payload.get("errors"):
        raise GithubError(
            "GitHub refused: " + "; ".join(e.get("message", "") for e in payload["errors"])
        )
    return payload.get("data")


def acted_as(access: GithubAccess) -> str:
    return f" (as {access.actor})" if access.actor else ""
