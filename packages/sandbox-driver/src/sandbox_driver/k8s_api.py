"""Talking to the Kubernetes API: a bound on every call, and refusals said in plain words."""

from __future__ import annotations

import json
import re
from typing import Any

from kubernetes_asyncio import client
from kubernetes_asyncio.client.exceptions import ApiException

from sandbox_driver.exceptions import SandboxError, SandboxStartError

REQUEST_TIMEOUT_SECONDS = 30.0

_QUOTA_ITEMS = {
    "persistentvolumeclaims": "workspace volumes",
    "requests.storage": "workspace storage",
    "pods": "sandboxes running at once",
}


class BoundedApiClient(client.ApiClient):
    """An API client whose calls end: a control plane that accepts a connection and never answers
    would otherwise hold the caller, and the session's lock with it, for five minutes. Commands
    and terminals go through the WebSocket client, which has deadlines of its own."""

    async def request(self, *args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("_request_timeout"):
            kwargs["_request_timeout"] = REQUEST_TIMEOUT_SECONDS
        try:
            return await super().request(*args, **kwargs)
        except TimeoutError as err:
            failure = ApiException(status=504, reason="the Kubernetes API did not answer in time")
            failure.body = b""  # The generated client decodes the body of what it re-raises.
            raise failure from err


def api_message(err: ApiException) -> str:
    """What the API server said (``exceeded quota: ...``), or its status line."""
    try:
        message = json.loads(err.body or "")["message"]
    except (ValueError, KeyError, TypeError):
        message = ""
    return str(message or err.reason or err.status)[:500]


def creation_error(what: str, err: ApiException) -> SandboxError:
    """The error for an object of a sandbox the cluster refused to create."""
    message = api_message(err)
    if err.status != 403 or "exceeded quota" not in message:
        return SandboxError(f"Failed creating {what}: {err}")
    limited = message.partition("limited: ")[2] or message
    full = [
        f"{label} ({found.group(1)} at most)"
        for item, label in _QUOTA_ITEMS.items()
        if (found := re.search(rf"(?:^|[ ,]){re.escape(item)}=([^, ]+)", limited))
    ]
    return SandboxStartError(
        "The sandbox could not start: this installation has reached its limit of "
        f"{' and '.join(full) or message}. No work was lost. Try again once another session's "
        "sandbox sleeps or its workspace is released, delete sessions that are no longer needed, "
        "or ask the operator to raise the sandbox quota (sandbox.quota in the Helm chart)."
    )
