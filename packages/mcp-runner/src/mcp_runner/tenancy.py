"""Which organization a runner serves, and where that organization's files live.

Every server of a runner runs as the same user in the same container, so it can read the
environment of the others and every file on the volume. Organizations are therefore kept apart
by giving each its own runner: a runner serves one organization and refuses the rest, unless the
operator declares it shared.
"""

from __future__ import annotations

from pathlib import Path

from mcp_runner.settings import RunnerSettings

ORGANIZATIONS = "orgs"
# What earlier versions kept at the root of the volume, shared by every organization.
_SHARED_BY_EARLIER_VERSIONS = ("npm", "uv", "xdg", "tools")

SERVES_ANOTHER = (
    "This MCP runner serves another organization. Ask your operator to give this organization "
    "its own runner."
)
HOLDS_ANOTHERS_FILES = (
    "This MCP runner's volume holds another organization's files. Ask your operator to empty it."
)
HOLDS_SHARED_FILES = (
    "This MCP runner's volume holds files an earlier version shared between organizations. Ask "
    "your operator to mount an empty volume (or a sub-directory of this one)."
)


class OrganizationRefused(RuntimeError):
    """This runner does not serve the organization (the message says why)."""


def organization_root(settings: RunnerSettings, org_id: str) -> Path:
    return settings.cache_dir / ORGANIZATIONS / org_id


class Tenancy:
    """Which organization a running runner serves.

    Without ``MCP_RUNNER_ORG_ID`` the first organization served owns the runner. The volume records
    it across restarts, and the process remembers it too: its servers can delete that record.
    """

    def __init__(self, settings: RunnerSettings) -> None:
        self._settings = settings
        self._served = ""

    def refusal(self, org_id: str) -> str | None:
        """Why this runner will not serve ``org_id``, or ``None`` when it will."""
        settings = self._settings
        if settings.shared:
            return None
        owner = settings.org_id or self._served
        if owner and org_id != owner:
            return SERVES_ANOTHER
        if any((settings.cache_dir / name).exists() for name in _SHARED_BY_EARLIER_VERSIONS):
            return HOLDS_SHARED_FILES
        root = settings.cache_dir / ORGANIZATIONS
        if root.is_dir() and any(entry.name != org_id for entry in root.iterdir()):
            return HOLDS_ANOTHERS_FILES if settings.org_id else SERVES_ANOTHER
        return None

    def admit(self, org_id: str) -> None:
        """Accept ``org_id`` on this runner and create its directory, or raise."""
        if reason := self.refusal(org_id):
            raise OrganizationRefused(reason)
        self._served = org_id
        organization_root(self._settings, org_id).mkdir(parents=True, exist_ok=True)
