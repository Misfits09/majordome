"""The public address of the web app, for URLs a browser or a provider must reach."""

from __future__ import annotations

import os

from fastapi import Request

MAX_RETURN_PATH = 512
# Set by the Helm chart (MAJORDOME_PUBLIC_URL, derived like NEXTAUTH_URL) or by the operator.
_ORIGIN_VARIABLES = ("MAJORDOME_PUBLIC_URL", "NEXTAUTH_URL", "APP_URL", "FRONTEND_URL")


def public_origin(request: Request) -> str:
    """Scheme and host people reach the app on, never the backend's internal address.

    The web app proxies ``/v1`` to the backend, so ``request.base_url`` is the backend's
    service address: an OAuth callback built from it sends the browser somewhere it cannot
    reach. The configured address wins, then the proxy's forwarded host.
    """
    for name in _ORIGIN_VARIABLES:
        if explicit := (os.getenv(name) or "").strip():
            return explicit.rstrip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def public_base_url() -> str:
    """The configured public address, for text written without a request (prompts)."""
    for name in _ORIGIN_VARIABLES:
        if explicit := (os.getenv(name) or "").strip():
            return explicit.rstrip("/")
    return ""


def safe_return_path(path: str | None, default: str = "/") -> str:
    """A page of this site to come back to, else ``default``.

    It is appended to the public origin, so only a path may follow: ``@evil.example`` or
    ``.evil.example`` would change the host, and ``//`` or a backslash is read as another site.
    """
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return default
    if any(ord(char) < 0x20 for char in path):
        return default  # browsers drop tabs and newlines: "/\t/evil.example" becomes "//..."
    return path[:MAX_RETURN_PATH]


def mcp_oauth_callback_url(request: Request) -> str:
    """Where an MCP server's authorization server sends the browser back."""
    return f"{public_origin(request)}/v1/mcp/oauth/callback"
