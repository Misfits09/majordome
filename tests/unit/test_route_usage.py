"""Every route has a user (the cockpit, a guide, a package or a script), is on its way out, or
is listed here with why it is served all the same."""

from __future__ import annotations

import re
from pathlib import Path

from api.main import app

ROOT = Path(__file__).resolve().parents[2]
CALLERS = ("apps/web/src", "doc", "packages", "scripts")
SUFFIXES = {".ts", ".tsx", ".md", ".mdx", ".py", ".sh"}

_CALLED_FROM_OUTSIDE = "a provider or a forge calls it"
_BUILT_FROM_PARTS = "the cockpit builds its address from parts"
_API_ONLY = "part of the public API beside the routes the cockpit uses"

UNREFERENCED = {
    "/api/auth/providers": _BUILT_FROM_PARTS,
    "/v1/admin/api-tokens/{token_id}": _BUILT_FROM_PARTS,
    "/v1/admin/credentials/{credential_id}/rotate": _BUILT_FROM_PARTS,
    "/v1/admin/former-members/{user_id}/transfer": _BUILT_FROM_PARTS,
    "/v1/admin/github/install": "the API hands its address to the cockpit",
    "/v1/admin/identity-provider/group-mappings": _BUILT_FROM_PARTS,
    "/v1/admin/identity-provider/group-mappings/{mapping_id}": _BUILT_FROM_PARTS,
    "/v1/admin/identity-provider/scim-tokens": _BUILT_FROM_PARTS,
    "/v1/admin/identity-provider/scim-tokens/{token_id}": _BUILT_FROM_PARTS,
    "/v1/admin/spend-limits/{limit_id}": _BUILT_FROM_PARTS,
    "/v1/admin/webhooks/{webhook_id}/deliveries": _BUILT_FROM_PARTS,
    "/v1/admin/webhooks/{webhook_id}/deliveries/{delivery_id}/resend": _BUILT_FROM_PARTS,
    "/v1/admin/webhooks/{webhook_id}/test": _BUILT_FROM_PARTS,
    "/v1/credentials/oauth/{provider}/callback": _CALLED_FROM_OUTSIDE,
    "/v1/live/missions/{org_id}/{mission_id}/{url_secret}": _CALLED_FROM_OUTSIDE,
    "/v1/mcp/oauth/client-metadata.json": _CALLED_FROM_OUTSIDE,
    "/v1/scim/v2/Groups": _CALLED_FROM_OUTSIDE,
    "/v1/scim/v2/Groups/{group_id}": _CALLED_FROM_OUTSIDE,
    "/v1/scim/v2/ResourceTypes": _CALLED_FROM_OUTSIDE,
    "/v1/scim/v2/ServiceProviderConfig": _CALLED_FROM_OUTSIDE,
    "/v1/scim/v2/Users": _CALLED_FROM_OUTSIDE,
    "/v1/scim/v2/Users/{user_id}": _CALLED_FROM_OUTSIDE,
    "/v1/sessions/cleanup": "an administrator's script (the reference describes it)",
    "/v1/sessions/{session_id}/artifacts/{artifact_id}/raw": _BUILT_FROM_PARTS,
    "/v1/sessions/{session_id}/attachments/{attachment_id}": _BUILT_FROM_PARTS,
    "/v1/sessions/{session_id}/goals": _API_ONLY,
    "/v1/sessions/{session_id}/snapshots/{snapshot_id}": _BUILT_FROM_PARTS,
    "/v1/sessions/{session_id}/snapshots/{snapshot_id}/restore": _BUILT_FROM_PARTS,
    "/v1/teams/{team_id}/candidates": _BUILT_FROM_PARTS,
    "/v1/teams/{team_id}/credentials/{credential_id}/rotate": _BUILT_FROM_PARTS,
    "/v1/teams/{team_id}/members": _BUILT_FROM_PARTS,
    "/v1/teams/{team_id}/members/{user_id}": _BUILT_FROM_PARTS,
    "/v1/teams/{team_id}/sandboxes/{sandbox_id}": _BUILT_FROM_PARTS,
    "/v1/teams/{team_id}/spend-limits/{limit_id}": _BUILT_FROM_PARTS,
    "/v1/user/credentials/bitbucket": _BUILT_FROM_PARTS,
    "/v1/user/credentials/gitlab": _BUILT_FROM_PARTS,
    "/v1/user/credentials/{credential_id}/rotate": _BUILT_FROM_PARTS,
    "/v1/webhooks/missions/{org_id}/{mission_id}/{url_secret}": _CALLED_FROM_OUTSIDE,
}


def _callers() -> str:
    return "\n".join(
        path.read_text(errors="ignore")
        for folder in CALLERS
        for path in (ROOT / folder).rglob("*")
        if path.suffix in SUFFIXES
        and "node_modules" not in path.parts
        # The generated reference lists every route: it is not a use of one.
        and path.name != "rest.md"
    )


def _used(route: str, text: str) -> bool:
    value = r"(?:\$\{(?:[^{}]|\{[^{}]*\})*\}|\{[^{}/]*\}|<[^<>/]*>|[A-Za-z0-9_-]+)"
    pattern = "/".join(value if s.startswith("{") else re.escape(s) for s in route.split("/"))
    return re.search(pattern + r"(?![A-Za-z0-9_/-])", text) is not None


def test_no_route_is_served_that_nothing_uses() -> None:
    text = _callers()
    unused = {
        route
        for route, operations in app.openapi()["paths"].items()
        if not all(op.get("deprecated") for op in operations.values()) and not _used(route, text)
    }

    assert unused - set(UNREFERENCED) == set(), "use it, deprecate it, or say why it is served"
    assert set(UNREFERENCED) - unused == set(), "no longer true: remove from the list"
