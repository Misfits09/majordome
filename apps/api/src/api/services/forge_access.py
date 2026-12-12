"""The credential the platform uses on a forge besides GitHub, in a turn or for a mission."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from git_engine.engine import GitEngine

from api.services.credentials import get_user_credential
from api.services.git_credentials import GitCredentialBundle, deployment_forge_token
from specifications.interfaces.git_host import FORGE_LABELS, ForgeAccess, ForgeError


def forge_access_of(
    bundle: GitCredentialBundle,
) -> Callable[[str], Awaitable[ForgeAccess]] | None:
    """Who a turn's ``forge_*`` tools act as on each forge: whoever it publishes as. ``None``
    without a credential on any, which keeps those tools out of the turn."""
    if not bundle.forge_tokens:
        return None

    async def access(kind: str) -> ForgeAccess:
        token = bundle.forge_tokens.get(kind)
        if not token:
            label = FORGE_LABELS.get(kind, kind)
            raise ForgeError(
                f"This session has no {label} credential. Say that the user should add a {label} "
                "token in Settings > Git identity."
            )
        return ForgeAccess(token, bundle.forge_actors.get(kind, ""))

    return access


async def mission_forge_access(
    db_mgr: Any, engine: GitEngine, org_id: str, owner: str, kind: str
) -> ForgeAccess:
    """Who the platform posts a run's result as: a personal mission's owner with their own token,
    else the deployment's token when the organization may use it."""
    own = await get_user_credential(db_mgr, owner, kind, org_id=org_id) if owner else None
    if own is not None and own.secret:
        return ForgeAccess(own.secret, f"@{own.metadata.get('username') or owner}")
    label = FORGE_LABELS.get(kind, kind)
    if token := deployment_forge_token(engine.forges.get(kind), org_id):
        return ForgeAccess(token, f"the deployment's {label} token")
    raise ForgeError(f"No {label} token may post this: the deployment has none for it.")
