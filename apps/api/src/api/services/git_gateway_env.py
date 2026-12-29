"""How a sandbox's git is pointed at the platform's git gateway (``services/git_gateway.py``)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import urlparse

from git_engine.engine import GitEngine

from specifications.interfaces.git_host import github_api_url, github_web_url

ROUTE_PREFIX = "/v1/git"
CAPABILITY_HEADER = "X-Majordome-Git-Capability"
DEFAULT_GATEWAY_URL = "http://host.docker.internal:8000"


def github_api_url_of(git_engine: object | None) -> str:
    """The GitHub API URL a git engine is configured for (github.com without one)."""
    settings = getattr(git_engine, "settings", None)
    return str(getattr(settings, "github_api_url", "") or github_api_url())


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


def forge_web_urls(git_engine: GitEngine | None = None) -> dict[str, str]:
    """Forge kind -> its web address, for the forges besides GitHub."""
    forges = (git_engine or GitEngine()).forges
    return {kind: forge.web_url for kind, forge in forges.items()}


def _rewritten_addresses(web_url: str) -> list[str]:
    """The prefixes a repository of one forge can be written with. Git matches them literally,
    so the https one carries the web address's port; SSH has its own."""
    parsed = urlparse(web_url)
    address = parsed.netloc.rsplit("@", 1)[-1]
    host = parsed.hostname
    return [f"{parsed.scheme}://{address}/", f"git@{host}:", f"ssh://git@{host}/"]


def _gateway_entries(
    capability: str, api_url: str, forges: Mapping[str, str]
) -> list[tuple[str, str, str]]:
    base = f"{gateway_url()}{ROUTE_PREFIX}/"
    sections = {f'url "{base}"': github_web_url(api_url)}
    sections.update({f'url "{base}{kind}/"': web_url for kind, web_url in forges.items()})
    entries = [
        (section, "insteadOf", address)
        for section, web_url in sections.items()
        for address in _rewritten_addresses(web_url)
    ]
    entries.append((f'http "{base}"', "extraHeader", f"{CAPABILITY_HEADER}: {capability}"))
    return entries


def sandbox_git_config(
    capability: str, api_url: str, forges: Mapping[str, str] | None = None
) -> str:
    """The git configuration (file syntax) that sends the URLs of GitHub and of every forge of
    ``forges`` (kind -> web address) through the gateway with the session's capability."""
    lines: list[str] = []
    section = ""
    for name, key, value in _gateway_entries(capability, api_url, forges or {}):
        if name != section:
            lines.append(f"[{name}]")
            section = name
        lines.append(f'\t{key} = "{value}"')
    return "\n".join(lines) + "\n"
