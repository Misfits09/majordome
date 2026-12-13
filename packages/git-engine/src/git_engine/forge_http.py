"""HTTP access to the forges besides GitHub, with failures phrased for the agent."""

from __future__ import annotations

from typing import Any

import httpx

from specifications.interfaces.git_host import ForgeError

TIMEOUT_SECONDS = 20.0
PAGE_SIZE = 50
MAX_PAGES = 5


def _missing_scopes(response: httpx.Response) -> list[str]:
    """What the token would need, where the forge says it (Bitbucket does)."""
    try:
        detail = response.json()["error"]["detail"]
        granted = set(detail.get("granted") or ())
        return [str(scope) for scope in detail["required"] if scope not in granted][:10]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def explain(label: str, response: httpx.Response) -> str:
    status = response.status_code
    if status == 404:
        return f"Not found on {label}, or not visible to the credential this session has."
    if status in (401, 403):
        missing = ", ".join(_missing_scopes(response))
        why = (
            f"the token lacks {missing}"
            if missing
            else "the credential is missing, expired or not allowed to do this"
        )
        return (
            f"{label} refused: {why}. Do not retry or hunt for tokens; say what you could not do."
        )
    if status == 429:
        return f"{label}'s rate limit is exhausted; wait or narrow the work."
    return f"{label} answered HTTP {status}: {response.text.strip()[:300]}"


async def call(
    label: str,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    body: Any = None,
) -> httpx.Response:
    """One request; ``ForgeError`` when the forge cannot be reached or refuses it.

    A redirect is followed (logs and diffs are served from storage hosts); httpx drops the
    Authorization header when one leaves the forge's origin.
    """
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=True) as client:
            response = await client.request(
                method,
                url,
                headers={"User-Agent": "majordome-agent", **headers},
                params=params,
                json=body,
            )
    except httpx.HTTPError as err:
        raise ForgeError(f"Could not reach {label} ({type(err).__name__}).") from err
    if response.status_code >= 400:
        raise ForgeError(explain(label, response))
    return response


def json_of(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError as err:
        raise ForgeError("The forge answered something that is not JSON.") from err
