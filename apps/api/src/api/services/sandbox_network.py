"""What one session's sandbox may connect to: the organization's choice, narrowed by a mission's.

Open Internet access is the default. The *trusted* preset, chosen for the whole organization
(``governance.network_access``) or for one mission, leaves package registries, the organization's
forges and, for an agent that runs a coding CLI, that vendor's endpoints (``provisioning``'s
``HARNESS_EGRESS``). Internal ranges are closed by the sandbox drivers whatever is chosen here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlparse

from sandbox_driver.network_rules import operator_opened
from sandbox_driver.spec_identity import specification_identity

from api.services.audit import EgressPolicy
from api.services.git_gateway_env import forge_web_urls, github_api_url_of
from specifications.interfaces.git_host import github_web_url
from specifications.interfaces.sandbox import WorkspaceSpec

TRUSTED = "trusted"
# A mission's own choice: empty takes the organization's. A mission only ever narrows it.
MISSION_NETWORK_ACCESS = ("", TRUSTED)
# The session metadata a mission's choice travels in (never written by a client).
NETWORK_ACCESS_KEY = "network_access"
# The network policy the session's running sandbox was provisioned with.
APPLIED_NETWORK_KEY = "sandbox_network"
# What that sandbox was made with (``specification_fingerprint``).
APPLIED_SPECIFICATION_KEY = "sandbox_specification"
# An allowlist of nothing (RFC 6761: it never resolves); an empty one means open access.
NOTHING_ALLOWED = "nothing.invalid"

# Exact names, no patterns: a Kubernetes NetworkPolicy can only express names that resolve.
TRUSTED_REGISTRIES: tuple[str, ...] = (
    # Python, JavaScript
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "registry.yarnpkg.com",
    "repo.yarnpkg.com",
    "nodejs.org",
    # Go, Rust, Ruby, Java
    "proxy.golang.org",
    "sum.golang.org",
    "index.crates.io",
    "crates.io",
    "static.crates.io",
    "static.rust-lang.org",
    "rubygems.org",
    "index.rubygems.org",
    "repo.maven.apache.org",
    "repo1.maven.org",
    "plugins.gradle.org",
    "services.gradle.org",
    "downloads.gradle.org",
    # System packages
    "deb.debian.org",
    "security.debian.org",
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "dl-cdn.alpinelinux.org",
)

# What a clone, a release download or a raw file of github.com is served from.
_GITHUB_HOSTS = (
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
)


def forge_hosts(git_engine: Any) -> list[str]:
    """The hosts of the forges this deployment works with."""
    api_url = github_api_url_of(git_engine)
    urls = [github_web_url(api_url), api_url]
    if git_engine is not None and hasattr(git_engine, "forges"):
        urls += forge_web_urls(git_engine).values()
    hosts = [host for url in urls if (host := urlparse(url).hostname)]
    if "github.com" in hosts:
        hosts += _GITHUB_HOSTS
    return list(dict.fromkeys(hosts))


def session_allowlist(egress: EgressPolicy, metadata: object, git_engine: Any) -> list[str]:
    """The only destinations the session's sandbox may reach; empty for open Internet access.

    A mission's preset under an organization's own list keeps what is on both: the preset's
    hosts that a name or ``*.suffix`` of the list matches.
    """
    asked = metadata.get(NETWORK_ACCESS_KEY) if isinstance(metadata, Mapping) else None
    listed = list(egress.allowed_cidrs)
    trusted_organization = egress.network_access == TRUSTED
    if not trusted_organization and asked != TRUSTED:
        return listed
    preset = [*TRUSTED_REGISTRIES, *forge_hosts(git_engine)]
    if trusted_organization or not listed:
        return list(dict.fromkeys([*preset, *listed]))
    patterns = [entry.lower().rstrip(".") for entry in listed]
    both = [host for host in preset if any(fnmatchcase(host, pattern) for pattern in patterns)]
    return list(dict.fromkeys(both)) or [NOTHING_ALLOWED]


def network_fingerprint(allowlist: list[str], block_internal: bool) -> str:
    """Identifies a network policy, so a sandbox running under another one is provisioned again:
    the session's choices and the internal ranges the operator opened."""
    opened = ",".join(sorted(str(network) for network in operator_opened()))
    canonical = ",".join(sorted(allowlist)) + f"#{int(block_internal)}#{opened}"
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def specification_fingerprint(spec: WorkspaceSpec) -> str:
    """Identifies everything a running sandbox was made with, the hosts it may reach included."""
    network = network_fingerprint(spec.egress_allowlist, spec.block_internal_subnets)
    return f"{specification_identity(spec)}-{network}"
