"""How a sandbox's git is pointed at the platform's git gateway (``services/git_gateway.py``)."""

from __future__ import annotations

import os
from urllib.parse import urlparse

from git_engine.config import github_web_url

ROUTE_PREFIX = "/v1/git"
CAPABILITY_HEADER = "X-Majordome-Git-Capability"
DEFAULT_GATEWAY_URL = "http://host.docker.internal:8000"
DEFAULT_GITHUB_API_URL = "https://api.github.com"


def github_api_url_of(git_engine: object | None) -> str:
    """The GitHub API URL a git engine is configured for (github.com without one)."""
    settings = getattr(git_engine, "settings", None)
    return str(getattr(settings, "github_api_url", "") or DEFAULT_GITHUB_API_URL)


def gateway_url() -> str:
    """The gateway's base URL as a sandbox reaches it (not as a browser does)."""
    return (os.getenv("MAJORDOME_GIT_GATEWAY_URL") or DEFAULT_GATEWAY_URL).rstrip("/")


def gateway_endpoint() -> str:
    """``host:port`` of the gateway, for egress policies that must always let it through."""
    parsed = urlparse(gateway_url())
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.hostname}:{port}"


# Where a sandbox's git finds the gateway: a file of the sandbox user's home, outside the
# workspace, included from the global git configuration. A file and not ``GIT_CONFIG_*``
# variables because coding CLIs strip those from the commands they run (Claude Code's subprocess
# scrub, Codex's ``shell_environment_policy``), and a CLI that runs for hours keeps the
# environment it started with; every git process reads the file afresh.
GATEWAY_CONFIG_DIR = "$HOME/.majordome"
GATEWAY_CONFIG_PATH = f"{GATEWAY_CONFIG_DIR}/git-gateway.conf"


def _gateway_entries(capability: str, api_url: str, gitlab_url: str) -> list[tuple[str, str, str]]:
    base = f"{gateway_url()}{ROUTE_PREFIX}/"
    host = urlparse(github_web_url(api_url)).hostname or "github.com"
    gitlab_base = f"{base}gitlab/"
    gitlab_host = urlparse(gitlab_url).hostname if gitlab_url else None
    entries = [
        (f'url "{base}"', "insteadOf", f"https://{host}/"),
        (f'url "{base}"', "insteadOf", f"git@{host}:"),
        (f'url "{base}"', "insteadOf", f"ssh://git@{host}/"),
    ]
    if gitlab_host:
        # GitLab repositories (gitlab.com or the deployment's own) through the same gateway.
        entries += [
            (f'url "{gitlab_base}"', "insteadOf", f"https://{gitlab_host}/"),
            (f'url "{gitlab_base}"', "insteadOf", f"git@{gitlab_host}:"),
            (f'url "{gitlab_base}"', "insteadOf", f"ssh://git@{gitlab_host}/"),
        ]
    entries.append((f'http "{base}"', "extraHeader", f"{CAPABILITY_HEADER}: {capability}"))
    return entries


def sandbox_git_config(capability: str, api_url: str, gitlab_url: str = "") -> str:
    """The git configuration (file syntax) that sends every GitHub and GitLab URL through the
    gateway with the session's capability."""
    lines: list[str] = []
    section = ""
    for name, key, value in _gateway_entries(capability, api_url, gitlab_url):
        if name != section:
            lines.append(f"[{name}]")
            section = name
        lines.append(f'\t{key} = "{value}"')
    return "\n".join(lines) + "\n"
